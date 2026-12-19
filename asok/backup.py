"""
Database backup and disaster recovery manager for the Asok framework.

Provides isolated database backup (cross-engine replication e.g. Postgres -> SQLite)
and restoration capabilities without exposing the backup database to application traffic.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from datetime import date, datetime
from datetime import time as datetime_time
from typing import Any, Dict, List, Optional, Type

from asok.orm.engines import (
    MySQLEngine,
    PostgresEngine,
    SQLiteEngine,
    get_engine,
)
from asok.orm.model import (
    MODELS_REGISTRY,
    Model,
    _create_pivot_table,
    _pivot_names,
)
from asok.orm.utils import _pluralize
from asok.scheduler import ScheduledTask

logger = logging.getLogger("asok.backup")


def _get_model_tablename(model: Any) -> str:
    tbl = getattr(model, "__tablename__", None)
    if tbl:
        return tbl
    return _pluralize(model.__name__)


class _TableCopy:
    """One physical table to back up or restore, with the models that use it."""

    def __init__(self, name: str, pivot: Optional[tuple] = None):
        self.name = name
        self.models: list[Any] = []
        self.pivot = pivot  # (relation, own key, target key)
        self.fields: dict[str, Any] = {}

    def add_model(self, model: Any) -> None:
        self.models.append(model)
        for name, field in model._fields.items():
            self.fields.setdefault(name, field)

    @property
    def is_pivot(self) -> bool:
        return self.pivot is not None

    @property
    def key(self) -> list[str]:
        return list(self.pivot[1:]) if self.pivot else ["id"]

    @property
    def columns(self) -> list[str]:
        return self.key + [name for name in self.fields if name != "id"]

    def columns_of(self, row: dict) -> list[str]:
        """Columns present in ``row``; one added later keeps its default value."""
        return [c for c in self.columns if c in row]

    def column_types(self, engine: Any) -> dict[str, str]:
        """Types of the columns other than the automatic ``id``."""
        if self.pivot:
            return dict.fromkeys(self.key, "INTEGER")
        return {
            name: engine.get_column_type(field)
            for name, field in self.fields.items()
            if name != "id"
        }

    def create_in(self, engine: Any) -> None:
        if self.pivot:
            _create_pivot_table(self.models[0], engine, self.pivot[0])
            return
        for model in self.models:
            model._execute_create_table(engine)
            model._migrate_missing_columns(engine)


def _insert_sql(engine: Any, table: _TableCopy, fields: list[str]) -> str:
    columns = ", ".join(engine.quote_identifier(f) for f in fields)
    marks = ", ".join(["?"] * len(fields))
    return f"INSERT INTO {engine.quote_identifier(table.name)} ({columns}) VALUES ({marks})"


def _assignments(engine: Any, fields: list[str], new_value: str) -> str:
    quoted = [engine.quote_identifier(f) for f in fields]
    return ", ".join(f"{q} = {new_value.format(q)}" for q in quoted)


def _upsert_sql(engine: Any, table: _TableCopy, fields: list[str]) -> str:
    """Insert a row, or overwrite the one that has the same key."""
    insert = _insert_sql(engine, table, fields)
    if isinstance(engine, MySQLEngine):
        updates = _assignments(engine, fields, "VALUES({})")
        return f"{insert} ON DUPLICATE KEY UPDATE {updates}"
    if isinstance(engine, PostgresEngine):
        key = ", ".join(map(engine.quote_identifier, table.key))
        updates = _assignments(engine, fields, "EXCLUDED.{}")
        return f"{insert} ON CONFLICT ({key}) DO UPDATE SET {updates}"
    return insert.replace("INSERT", "INSERT OR REPLACE", 1)


def _sync_id_sequence(engine: Any, table: _TableCopy) -> None:
    """PostgreSQL: restored ids don't advance the sequence that assigns new ones."""
    if table.is_pivot or not isinstance(engine, PostgresEngine):
        return
    name = engine.quote_identifier(table.name)
    engine.execute(
        f"SELECT setval(pg_get_serial_sequence(?, 'id'), MAX(id)) FROM {name}", [name]
    )


def _convert_value(source: Any, target: Any, field: Any, value: Any) -> Any:
    """Translate a value read from ``source`` into what ``target`` stores."""
    if field is not None and value is not None:
        value = source.deserialize_value(field, value)
        value = target.prepare_value(field, value)
    return _plain_value(value) if isinstance(target, SQLiteEngine) else value


_PLAIN_CONVERTERS: tuple = (
    ((str, int, float, bytes, type(None)), lambda v: v),
    ((date, datetime_time), lambda v: v.isoformat()),
    ((dict, list), json.dumps),
    (memoryview, bytes),
    (object, str),
)


def _plain_value(value: Any) -> Any:
    """SQLite only stores text, numbers and bytes."""
    convert = next(f for types, f in _PLAIN_CONVERTERS if isinstance(value, types))
    return convert(value)


def _pivot_copies(model: Any) -> list[_TableCopy]:
    copies = []
    for rel in getattr(model, "_relations", {}).values():
        if rel.type == "BelongsToMany":
            name, own_key, target_key = _pivot_names(model, rel)
            copy = _TableCopy(name, pivot=(rel, own_key, target_key))
            copy.models.append(model)
            copies.append(copy)
    return copies


def _resolve_app_backup_url(app: Any) -> Optional[str]:
    if app and hasattr(app, "config"):
        val = app.config.get("DATABASE_BACKUP_URL")
        if val:
            return str(val).strip()
    return None


def _resolve_app_backup_path(app: Any) -> Optional[str]:
    if app and hasattr(app, "config"):
        val = app.config.get("DATABASE_BACKUP_PATH")
        if val:
            return str(val).strip()
    return None


def _format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _set_restricted_file_perm(path: Optional[str], mode: int = 0o600) -> None:
    if path:
        try:
            if os.path.exists(path):
                os.chmod(path, mode)
        except Exception:
            pass


def _set_restricted_dir_perm(path: str, mode: int = 0o700) -> None:
    try:
        os.makedirs(path, mode=mode, exist_ok=True)
        os.chmod(path, mode)
    except Exception:
        pass


class BackupManager:
    """Manages database backups, status, and disaster recovery restoration."""

    _scheduled_task: Optional[ScheduledTask] = None

    @classmethod
    def _resolve_custom_path_target(cls, path: str, url: Optional[str]) -> str:
        filename = os.path.basename(url) if url else "backup.sqlite3"
        if not filename or filename.endswith(os.sep):
            filename = "backup.sqlite3"
        target = os.path.join(path, filename)
        _set_restricted_dir_perm(os.path.dirname(target), 0o700)
        return target

    @classmethod
    def _resolve_default_backup_url(cls, url: Optional[str]) -> str:
        if url:
            return url.strip()
        _set_restricted_dir_perm("backups", 0o700)
        return "backups/backup.sqlite3"

    @classmethod
    def get_backup_url(cls, app: Any = None) -> str:
        """Resolve backup database DSN/URL from app config or environment variables."""
        url = _resolve_app_backup_url(app) or os.getenv("DATABASE_BACKUP_URL")
        path = _resolve_app_backup_path(app) or os.getenv("DATABASE_BACKUP_PATH")
        if path and os.path.isabs(path):
            return cls._resolve_custom_path_target(path, url)
        return cls._resolve_default_backup_url(url)

    @classmethod
    def _get_target_file_path(cls, db_url: str) -> Optional[str]:
        if db_url.startswith("sqlite:///"):
            return db_url[len("sqlite:///") :]
        return db_url if "://" not in db_url else None

    @classmethod
    def _collect_registry_models(cls, models: list, seen: set) -> None:
        for m in list(MODELS_REGISTRY.values()):
            if isinstance(m, type) and issubclass(m, Model) and m not in seen:
                models.append(m)
                seen.add(m)

    @classmethod
    def _collect_subclass_models(cls, models: list, seen: set) -> None:
        for m in Model.__subclasses__():
            if m not in seen and getattr(m, "__name__", "") not in (
                "Model",
                "BaseModel",
            ):
                models.append(m)
                seen.add(m)

    @classmethod
    def _ensure_models_loaded(cls) -> None:
        if MODELS_REGISTRY:
            return
        try:
            from asok.cli.database import _find_project_root, _load_models

            root = _find_project_root()
            if root:
                _load_models(root)
        except Exception:
            pass

    @classmethod
    def get_models(cls) -> List[Type[Model]]:
        """Collect all registered Model classes."""
        cls._ensure_models_loaded()
        models: List[Type[Model]] = []
        seen: set = set()
        cls._collect_registry_models(models, seen)
        cls._collect_subclass_models(models, seen)
        return models

    @staticmethod
    def _tables_to_copy(models: list) -> list[_TableCopy]:
        """Group models by physical table, then list the many-to-many pivots.

        Two models may share a table: copying them one by one would let the
        second overwrite the first one's columns. Pivots come last so that
        restoring a parent row cannot cascade over links already restored.
        """
        tables: dict[tuple, _TableCopy] = {}
        for model in models:
            key = (_get_model_tablename(model), model.get_engine(op="write"))
            tables.setdefault(key, _TableCopy(key[0])).add_model(model)
        for model in models:
            for pivot in _pivot_copies(model):
                key = (pivot.name, model.get_engine(op="write"))
                tables.setdefault(key, pivot)
        return list(tables.values())

    @classmethod
    def _create_backup_schema(cls, backup_engine: Any, table: _TableCopy) -> None:
        """Create the copy without constraints.

        A backup must accept the data as it is, even when the table lags behind
        its model. Constraints come back from the models when restoring.
        """
        tbl_q = backup_engine.quote_identifier(table.name)
        types = table.column_types(backup_engine)
        head = [] if table.is_pivot else [backup_engine.primary_key_def]
        columns = head + [
            f"{backup_engine.quote_identifier(c)} {t}" for c, t in types.items()
        ]
        backup_engine.execute(
            f"CREATE TABLE IF NOT EXISTS {tbl_q} ({', '.join(columns)})"
        )
        existing = backup_engine.get_table_columns(table.name)
        for column, col_type in types.items():
            if column not in existing:
                col_q = backup_engine.quote_identifier(column)
                backup_engine.execute(
                    f"ALTER TABLE {tbl_q} ADD COLUMN {col_q} {col_type}"
                )

    @classmethod
    def _write_rows(
        cls, source: Any, engine: Any, table: _TableCopy, rows: list[dict], sql: str
    ) -> None:
        fields = table.columns_of(rows[0])
        with engine.transaction():
            for r in rows:
                values = [
                    _convert_value(source, engine, table.fields.get(f), r.get(f))
                    for f in fields
                ]
                engine.execute(sql, values)

    @staticmethod
    def _table_is_missing(engine: Any, table_name: str) -> bool:
        """True when the table doesn't exist; any other read error is raised."""
        try:
            engine.execute(
                f"SELECT * FROM {engine.quote_identifier(table_name)} LIMIT 1;"
            )
            return False
        except Exception:
            if engine.get_table_columns(table_name):
                raise
            return True

    @classmethod
    def _read_primary_batch(
        cls, primary_engine: Any, table: _TableCopy, batch_size: int, offset: int
    ) -> list[dict]:
        # Ordered: without it, pages may overlap and rows be silently missed.
        tbl_q = primary_engine.quote_identifier(table.name)
        order = ", ".join(primary_engine.quote_identifier(c) for c in table.key)
        return (
            primary_engine.execute(
                f"SELECT * FROM {tbl_q} ORDER BY {order} "
                f"LIMIT {batch_size} OFFSET {offset};"
            )
            or []
        )

    @classmethod
    def _backup_one_table(cls, backup_engine: Any, table: _TableCopy) -> int:
        primary_engine = table.models[0].get_engine(op="read")
        if cls._table_is_missing(primary_engine, table.name):
            return 0

        cls._create_backup_schema(backup_engine, table)
        if table.is_pivot:
            # No primary key in the copy: start clean when a target is reused.
            tbl_q = backup_engine.quote_identifier(table.name)
            backup_engine.execute(f"DELETE FROM {tbl_q}")

        offset, batch_size = 0, 500
        while True:
            rows = cls._read_primary_batch(primary_engine, table, batch_size, offset)
            if not rows:
                return offset
            offset += len(rows)
            sql = cls._backup_sql(backup_engine, table, rows[0])
            cls._write_rows(primary_engine, backup_engine, table, rows, sql)

    @staticmethod
    def _backup_sql(backup_engine: Any, table: _TableCopy, row: dict) -> str:
        # The copy of a pivot has no primary key, and was emptied beforehand.
        build = _insert_sql if table.is_pivot else _upsert_sql
        return build(backup_engine, table, table.columns_of(row))

    @classmethod
    def _backup_all_models(cls, backup_engine: Any, models: list) -> tuple[dict, int]:
        return cls._copy_tables("Backup", cls._backup_one_table, backup_engine, models)

    @classmethod
    def _copy_tables(
        cls, operation: str, copy: Any, backup_engine: Any, models: list
    ) -> tuple[dict, int]:
        table_stats, failed = {}, []
        for table in cls._tables_to_copy(models):
            try:
                table_stats[table.name] = copy(backup_engine, table)
            except Exception as e:
                logger.error("%s of table %s failed: %s", operation, table.name, e)
                failed.append(table.name)
        cls._raise_if_incomplete(operation, failed)
        return table_stats, sum(table_stats.values())

    @staticmethod
    def _raise_if_incomplete(operation: str, failed: list[str]) -> None:
        """An incomplete backup or restore must never be reported as a success."""
        if failed:
            raise RuntimeError(
                f"{operation} incomplete, failed tables: {', '.join(failed)}"
            )

    @classmethod
    def _get_snapshots_dir(cls, base_url: str) -> str:
        target_file = cls._get_target_file_path(base_url)
        if target_file:
            parent = os.path.dirname(os.path.abspath(target_file))
            snapshots_dir = os.path.join(parent, "snapshots")
        else:
            snapshots_dir = os.path.abspath("backups/snapshots")
        _set_restricted_dir_perm(snapshots_dir, 0o700)
        return snapshots_dir

    @classmethod
    def _read_snapshot_meta(cls, snaps_dir: str, fname: str) -> Optional[dict]:
        meta_path = os.path.join(snaps_dir, fname)
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
                db_file = meta_path[: -len(".meta.json")]
                snap_id = meta.get("snapshot_id") or os.path.basename(db_file).replace(
                    ".sqlite3", ""
                )
                size = os.path.getsize(db_file) if os.path.exists(db_file) else 0
                meta["snapshot_id"] = snap_id
                meta["file_path"] = db_file
                meta["file_size_human"] = _format_file_size(size)
                ts = meta.get("timestamp", 0)
                meta["datetime_str"] = (
                    datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                    if ts
                    else "N/A"
                )
                return meta
        except Exception:
            return None

    @classmethod
    def _read_if_meta_file(cls, snaps_dir: str, fname: str) -> Optional[dict]:
        if fname.endswith(".meta.json"):
            return cls._read_snapshot_meta(snaps_dir, fname)
        return None

    @classmethod
    def _collect_snapshot_metas(cls, snaps_dir: str) -> list[dict]:
        if not os.path.exists(snaps_dir):
            return []
        metas = [cls._read_if_meta_file(snaps_dir, f) for f in os.listdir(snaps_dir)]
        return [m for m in metas if m]

    @classmethod
    def list_snapshots(
        cls, app: Any = None, target_url: Optional[str] = None
    ) -> list[dict]:
        """List all point-in-time recovery snapshots sorted by timestamp descending."""
        url = target_url or cls.get_backup_url(app)
        snapshots = cls._collect_snapshot_metas(cls._get_snapshots_dir(url))
        snapshots.sort(key=lambda s: s.get("timestamp", 0), reverse=True)
        return snapshots

    @classmethod
    def _get_config_max_snapshots(cls, app: Any) -> Optional[int]:
        if app and hasattr(app, "config"):
            return app.config.get("DATABASE_BACKUP_MAX_SNAPSHOTS")
        return None

    @classmethod
    def _resolve_max_snapshots(cls, app: Any, max_snapshots: Optional[int]) -> int:
        if max_snapshots is not None:
            return max_snapshots
        conf_val = cls._get_config_max_snapshots(app)
        if conf_val is not None:
            return conf_val
        try:
            return int(os.getenv("DATABASE_BACKUP_MAX_SNAPSHOTS", "10"))
        except ValueError:
            return 10

    @classmethod
    def _delete_file_if_exists(cls, file_path: Optional[str]) -> None:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)

    @classmethod
    def _delete_snapshot_files(cls, old_snap: dict) -> bool:
        db_path = old_snap.get("file_path")
        if not db_path:
            return False
        meta_path = db_path + ".meta.json"
        try:
            cls._delete_file_if_exists(db_path)
            cls._delete_file_if_exists(meta_path)
            cls._delete_file_if_exists(db_path + "-shm")
            cls._delete_file_if_exists(db_path + "-wal")
            return True
        except Exception as e:
            logger.warning(
                "Error deleting old snapshot %s: %s", old_snap.get("snapshot_id"), e
            )
            return False

    @classmethod
    def cleanup_old_snapshots(
        cls,
        app: Any = None,
        target_url: Optional[str] = None,
        max_snapshots: Optional[int] = None,
    ) -> int:
        """Cleanup old snapshots to enforce retention policy."""
        limit = cls._resolve_max_snapshots(app, max_snapshots)
        if limit <= 0:
            return 0

        snapshots = cls.list_snapshots(app, target_url)
        if len(snapshots) <= limit:
            return 0

        return sum(1 for snap in snapshots[limit:] if cls._delete_snapshot_files(snap))

    @classmethod
    def _prepare_backup_target(
        cls, base_url: str
    ) -> tuple[Optional[str], str, Optional[str], str]:
        target_file = cls._get_target_file_path(base_url)
        snap_tag = time.strftime("%Y%m%d_%H%M%S")
        snap_id = f"backup_{snap_tag}"

        if not target_file:
            return None, base_url, None, snap_id

        snaps_dir = cls._get_snapshots_dir(base_url)
        snap_filename = f"{snap_id}.sqlite3"
        snap_file_path = os.path.join(snaps_dir, snap_filename)
        return target_file, f"sqlite:///{snap_file_path}", snap_file_path, snap_id

    @classmethod
    def _sync_latest_backup(
        cls,
        target_file: Optional[str],
        snap_file_path: Optional[str],
        base_url: str,
        result: dict,
    ) -> None:
        if target_file and snap_file_path and os.path.exists(snap_file_path):
            os.makedirs(os.path.dirname(os.path.abspath(target_file)), exist_ok=True)
            shutil.copy2(snap_file_path, target_file)
            _set_restricted_file_perm(target_file, 0o600)
        cls._save_backup_metadata(base_url, result)

    @classmethod
    def perform_backup(
        cls, app: Any = None, target_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """Execute a full database backup with point-in-time snapshot creation."""
        start_time = time.time()
        base_url = target_url or cls.get_backup_url(app)
        target_file, snap_url, snap_file_path, snap_id = cls._prepare_backup_target(
            base_url
        )

        backup_engine = get_engine(snap_url)
        models = cls.get_models()
        result = {}

        try:
            table_stats, total_rows = cls._backup_all_models(backup_engine, models)
            duration = round(time.time() - start_time, 3)
            result = {
                "success": True,
                "timestamp": int(time.time()),
                "snapshot_id": snap_id,
                "target_url": snap_url,
                "duration_seconds": duration,
                "total_tables": len(table_stats),
                "total_rows": total_rows,
                "tables": table_stats,
            }
            cls._save_backup_metadata(snap_url, result)
            _set_restricted_file_perm(snap_file_path, 0o600)
            return result
        except Exception as err:
            return {
                "success": False,
                "error": str(err),
                "timestamp": int(time.time()),
                "target_url": base_url,
            }
        finally:
            backup_engine.close_connections()
            # Old snapshots are only dropped once a new complete one exists.
            if result.get("success"):
                cls._sync_latest_backup(target_file, snap_file_path, base_url, result)
                cls.cleanup_old_snapshots(app, base_url)
            else:
                cls._delete_snapshot_files({"file_path": snap_file_path})

    @classmethod
    def _fetch_backup_rows(cls, backup_engine: Any, table_name: str) -> list[dict]:
        if cls._table_is_missing(backup_engine, table_name):
            return []
        tbl_q = backup_engine.quote_identifier(table_name)
        return backup_engine.execute(f"SELECT * FROM {tbl_q};") or []

    @classmethod
    def _restore_one_table(cls, backup_engine: Any, table: _TableCopy) -> int:
        rows = cls._fetch_backup_rows(backup_engine, table.name)
        if not rows:
            return 0

        primary_engine = table.models[0].get_engine(op="write")
        table.create_in(primary_engine)
        sql = _upsert_sql(primary_engine, table, table.columns_of(rows[0]))
        cls._write_rows(backup_engine, primary_engine, table, rows, sql)
        _sync_id_sequence(primary_engine, table)
        return len(rows)

    @classmethod
    def _validate_restore_file(cls, url: str) -> Optional[dict]:
        target_file = cls._get_target_file_path(url)
        if target_file and not os.path.exists(target_file):
            return {
                "success": False,
                "error": f"Backup file not found at '{target_file}'",
                "timestamp": int(time.time()),
            }
        return None

    @classmethod
    def _restore_all_models(cls, backup_engine: Any, models: list) -> tuple[dict, int]:
        table_stats, total_rows = cls._copy_tables(
            "Restore", cls._restore_one_table, backup_engine, models
        )
        return {name: n for name, n in table_stats.items() if n}, total_rows

    @classmethod
    def _find_snapshot_url_by_id(
        cls, snaps_dir: str, snapshot_id: str
    ) -> Optional[str]:
        cand = os.path.join(snaps_dir, snapshot_id)
        if not cand.endswith(".sqlite3"):
            cand = f"{cand}.sqlite3"
        if os.path.exists(cand):
            return f"sqlite:///{cand}"
        return snapshot_id if os.path.exists(snapshot_id) else None

    @classmethod
    def _get_latest_snapshot_url(cls, app: Any, url: str) -> str:
        snaps = cls.list_snapshots(app, url)
        if (
            snaps
            and snaps[0].get("file_path")
            and os.path.exists(snaps[0]["file_path"])
        ):
            return f"sqlite:///{snaps[0]['file_path']}"
        return url

    @classmethod
    def _resolve_snapshot_restore_url(
        cls, app: Any, url: str, snapshot_id: Optional[str]
    ) -> str:
        if snapshot_id:
            snaps_dir = cls._get_snapshots_dir(url)
            # A missing snapshot must fail: falling back to the latest backup
            # would overwrite the database with data nobody asked for.
            return cls._find_snapshot_url_by_id(snaps_dir, snapshot_id) or (
                f"sqlite:///{os.path.join(snaps_dir, snapshot_id)}"
            )
        return cls._get_latest_snapshot_url(app, url)

    @classmethod
    def perform_restore(
        cls,
        app: Any = None,
        source_url: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Restore data from a backup or specific point-in-time snapshot into primary DB."""
        start_time = time.time()
        base_url = source_url or cls.get_backup_url(app)
        url = cls._resolve_snapshot_restore_url(app, base_url, snapshot_id)

        err_res = cls._validate_restore_file(url)
        if err_res:
            return err_res

        backup_engine = get_engine(url)
        models = cls.get_models()

        try:
            table_stats, total_rows = cls._restore_all_models(backup_engine, models)
            duration = round(time.time() - start_time, 3)
            return {
                "success": True,
                "timestamp": int(time.time()),
                "source_url": url,
                "duration_seconds": duration,
                "total_tables": len(table_stats),
                "total_rows": total_rows,
                "tables": table_stats,
            }
        except Exception as err:
            return {
                "success": False,
                "error": str(err),
                "timestamp": int(time.time()),
                "source_url": url,
            }
        finally:
            backup_engine.close_connections()

    @classmethod
    def _get_file_info(cls, target_file: Optional[str]) -> tuple[bool, int]:
        if not target_file:
            return True, 0
        exists = os.path.exists(target_file)
        size = os.path.getsize(target_file) if exists else 0
        return exists, size

    @classmethod
    def get_backup_status(
        cls, app: Any = None, target_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return status and metadata of the database backup system."""
        url = target_url or cls.get_backup_url(app)
        meta = cls._load_backup_metadata(url)
        snapshots = cls.list_snapshots(app, url)

        file_exists = False
        size = 0
        if snapshots:
            file_exists = True
            latest_path = snapshots[0].get("file_path")
            if latest_path and os.path.exists(latest_path):
                size = os.path.getsize(latest_path)
        else:
            target_file = cls._get_target_file_path(url)
            file_exists, size = cls._get_file_info(target_file)

        return {
            "target_url": url,
            "file_exists": file_exists,
            "file_size_bytes": size,
            "file_size_human": _format_file_size(size),
            "last_backup": meta,
            "total_snapshots": len(snapshots),
            "snapshots": snapshots,
        }

    @classmethod
    def _meta_file_path(cls, db_url: str) -> str:
        target_file = cls._get_target_file_path(db_url)
        return target_file + ".meta.json" if target_file else "backups/backup.meta.json"

    @classmethod
    def _save_backup_metadata(cls, db_url: str, result: Dict[str, Any]) -> None:
        meta_path = cls._meta_file_path(db_url)
        os.makedirs(os.path.dirname(os.path.abspath(meta_path)), exist_ok=True)
        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2)
            _set_restricted_file_perm(meta_path, 0o600)
        except Exception:
            pass

    @classmethod
    def _load_backup_metadata(cls, db_url: str) -> Optional[Dict[str, Any]]:
        meta_path = cls._meta_file_path(db_url)
        if not os.path.exists(meta_path):
            return None
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    @classmethod
    def _get_schedule_interval(cls, app: Any) -> tuple[bool, Optional[str]]:
        enabled = True
        interval = None
        if app and hasattr(app, "config"):
            enabled = bool(app.config.get("DATABASE_BACKUP_ENABLED", True))
            interval = app.config.get("DATABASE_BACKUP_INTERVAL")
        if not interval:
            interval = os.getenv("DATABASE_BACKUP_INTERVAL")
        return enabled, interval

    @classmethod
    def start_scheduled_backups(cls, app: Any = None) -> Optional[ScheduledTask]:
        """Start recurring background backup schedule if configured."""
        if cls._scheduled_task:
            return cls._scheduled_task

        enabled, interval = cls._get_schedule_interval(app)
        if not enabled or not interval:
            return None

        def _job():
            cls.perform_backup(app)

        cls._scheduled_task = ScheduledTask(
            interval=interval, fn=_job, run_initial=True
        )
        return cls._scheduled_task
