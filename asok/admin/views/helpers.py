from __future__ import annotations

import mimetypes
import os
import re
from typing import Any
from urllib.parse import urlencode

from ...orm import MODELS_REGISTRY
from ...templates import SafeString
from ..translations import translate
from ..utils import _display

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC_DIR = os.path.join(_PKG_DIR, "static")


class HelperViewsMixin:
    # ── Column display ───────────────────────────────────────

    def _is_sensitive_field(self, col: str, field: Any) -> bool:
        if field and getattr(field, "is_password", False):
            return True
        return col in ("totp_secret", "backup_codes")

    def _col_value_sensitive(self, item: Any, col: str) -> SafeString:
        val = getattr(item, col, None)
        if val:
            return SafeString(
                '<span style="letter-spacing:2px;color:var(--fg-3)">••••••••</span>'
            )
        return SafeString('<span class="muted">—</span>')

    def _col_value_fk(self, item: Any, col: str, field: Any) -> Any:
        val = getattr(item, col, None)
        if not val:
            return SafeString('<span class="muted">—</span>')
        target_model = field.related_model
        if isinstance(target_model, str):
            target_model = MODELS_REGISTRY.get(target_model)
        if target_model:
            rel = target_model.find(id=val)
            return _display(rel) if rel else f"#{val}"
        return f"#{val}"

    def _get_raw_col_value(self, item: Any, col: str, model: Any) -> Any:
        if col not in model._fields and col != "id" and hasattr(item, col):
            attr = getattr(item, col)
            return attr() if callable(attr) else attr
        return getattr(item, col, "")

    def _is_boolean_column_name(self, col: str) -> bool:
        return col.startswith("is_") or col.startswith("has_")

    def _tr(self, key: str, **kwargs: Any) -> str:
        """Translate using the request locale resolved once in dispatch()."""
        return translate(getattr(self, "locale", "en"), key, **kwargs)

    def _col_value_boolean(self, field: Any, col: str, v: Any) -> SafeString | None:
        if field and field.sql_type == "INTEGER" and self._is_boolean_column_name(col):
            if v:
                return SafeString(
                    f'<span class="badge badge-yes">{self._tr("Yes")}</span>'
                )
            return SafeString(f'<span class="badge badge-no">{self._tr("No")}</span>')
        return None

    def _format_col_string(self, field: Any, v: Any) -> str:
        import enum

        if isinstance(v, enum.Enum):
            v = v.value
        if field and getattr(field, "wysiwyg", False):
            s = re.sub(r"<[^>]+>", "", str(v))
        else:
            s = str(v)
        if len(s) <= 60:
            return s
        return s[:60] + "…"

    def _check_special_fields(self, item: Any, col: str, field: Any) -> Any:
        if not field:
            return None
        if getattr(field, "hidden", False):
            return SafeString('<span class="muted">[hidden]</span>')
        if getattr(field, "is_foreign_key", False):
            return self._col_value_fk(item, col, field)
        return None

    def _format_timestamp_col(self, col: str, v: Any) -> SafeString | None:
        if not isinstance(v, (int, float)) or v <= 1000000000:
            return None
        if col in ("last_seen", "revoked_at", "last_active") or col.endswith("_seen"):
            import datetime
            import time

            from ..core import Admin

            now = time.time()
            diff = max(0, int(now - v))
            dt_str = datetime.datetime.fromtimestamp(v).strftime("%d/%m/%Y %H:%M")
            locale = getattr(self, "locale", "en")
            rel_str = Admin._format_last_seen(diff, locale)
            return SafeString(f'<span title="{dt_str}">{rel_str}</span>')
        return None

    def _col_value_fallback(self, field: Any, col: str, v: Any) -> Any:
        if v in (None, ""):
            return SafeString('<span class="muted">—</span>')
        return (
            self._col_value_boolean(field, col, v)
            or self._format_timestamp_col(col, v)
            or self._format_col_string(field, v)
        )

    def _col_value(self, item: Any, col: str, model: Any) -> Any:
        field = model._fields.get(col)
        if self._is_sensitive_field(col, field):
            return self._col_value_sensitive(item, col)

        res = self._check_special_fields(item, col, field)
        if res is not None:
            return res

        v = self._get_raw_col_value(item, col, model)
        return self._col_value_fallback(field, col, v)

    # ── Query string preservation ────────────────────────────

    def _qs(self, request: Any, **overrides: Any) -> str:
        """Helper to generate links preserving filter, sort, search page query state."""
        params = dict(request.args)
        for k, v in overrides.items():
            if v is None:
                params.pop(k, None)
            else:
                params[k] = str(v)
        if not params:
            return request.path

        return request.path + "?" + urlencode(params)

    def _init_query_base(self, model: Any, with_trashed: bool) -> Any:
        if with_trashed:
            return model.only_trashed()
        return model.query()

    def _try_vector_search(self, model: Any, v_field: str, q: str) -> Any:
        embed_fn = getattr(model, "embed_query", None)
        if not callable(embed_fn):
            return None
        try:
            return embed_fn(q)
        except Exception:
            return None

    def _apply_text_search(
        self, query: Any, model: Any, searchable_fields: list[str], q: str
    ) -> Any:
        placeholders = []
        search_args = []
        for f in searchable_fields:
            if model._valid_column(f):
                placeholders.append(f"{f} LIKE ?")
                search_args.append(f"%{q}%")
        if placeholders:
            query._wheres.append("(" + " OR ".join(placeholders) + ")")
            query._args.extend(search_args)
        return query

    def _apply_search_filter(
        self, query: Any, model: Any, entry: dict[str, Any], q: str
    ) -> Any:
        v_field = entry.get("vector_search_field")
        if v_field:
            vector = self._try_vector_search(model, v_field, q)
            if vector:
                return query.nearest(v_field, vector)
        return self._apply_text_search(query, model, entry["searchable"], q)

    @staticmethod
    def _is_date_or_datetime_field(field: Any, name: str) -> bool:
        if field:
            for attr in ("is_date", "is_datetime", "is_timestamp"):
                if getattr(field, attr, False):
                    return True
        return name.endswith(("_at", "_date", "_time"))

    def _build_date_range_filter(self, request: Any, f: str) -> dict[str, Any]:
        return {
            "type": "date_range",
            "name": f,
            "label": f.replace("_", " ").title(),
            "date_from": request.args.get(f"filter_{f}_from", ""),
            "date_to": request.args.get(f"filter_{f}_to", ""),
        }

    def _apply_date_range_filter(
        self, query: Any, request: Any, f: str, field: Any
    ) -> Any:
        val_from = request.args.get(f"filter_{f}_from")
        val_to = request.args.get(f"filter_{f}_to")
        if val_from:
            query = query.where(f, ">=", val_from)
        if val_to:
            query = self._apply_date_upper_bound(query, f, field, val_to)
        return query

    def _apply_date_upper_bound(
        self, query: Any, f: str, field: Any, val_to: str
    ) -> Any:
        # For datetime/timestamp columns use an EXCLUSIVE next-day bound instead of
        # "<= '<date> 23:59:59'": created_at is stored ISO with a 'T' separator, and
        # 'T' sorts after a space, so the old bound dropped same-day rows.
        is_dt = getattr(field, "is_datetime", False) or getattr(
            field, "is_timestamp", False
        )
        if is_dt:
            nxt = self._next_day_str(val_to)
            if nxt:
                return query.where(f, "<", nxt)
        return query.where(f, "<=", val_to)

    @staticmethod
    def _next_day_str(date_str: str) -> "str | None":
        import datetime

        try:
            d = datetime.date.fromisoformat(str(date_str)[:10])
            return (d + datetime.timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            return None

    def _apply_list_filters(
        self, query: Any, request: Any, entry: dict[str, Any]
    ) -> Any:
        model = entry["model"]
        for f in entry["list_filter"]:
            field = model._fields.get(f)
            if self._is_date_or_datetime_field(field, f):
                query = self._apply_date_range_filter(query, request, f, field)
            else:
                val = request.args.get(f"filter_{f}")
                if val not in (None, "", "__all__"):
                    query = query.where(f, val)
        return query

    def _build_query(
        self, request: Any, entry: dict[str, Any], with_trashed: bool = False
    ) -> Any:
        model = entry["model"]
        q = request.args.get("q", "")
        if not q:
            q = ""
        query = self._init_query_base(model, with_trashed)
        query = self._apply_admin_scope(request, query, entry)

        has_searchable = bool(entry.get("searchable"))
        if q and has_searchable:
            query = self._apply_search_filter(query, model, entry, q)

        return self._apply_list_filters(query, request, entry)

    _MAX_FILTER_VALUES = 500

    def _query_distinct_values(
        self, request: Any, entry: dict[str, Any], f: str
    ) -> list[Any]:
        """Distinct values among the rows this user may see, not the whole table."""
        try:
            query = self._apply_admin_scope(request, entry["model"].query(), entry)
            query = query.group_by(f).order_by(f).limit(self._MAX_FILTER_VALUES)
            return [v for v in query.pluck(f) if v is not None]
        except Exception:
            return []

    def _is_boolean_like(self, field: Any, f: str) -> bool:
        if field.sql_type != "INTEGER":
            return False
        return f.startswith("is_") or f.startswith("has_")

    def _build_filter_options(
        self, field: Any, f: str, values: list[Any], current: str
    ) -> list[dict[str, Any]]:
        is_all_selected = bool(current == "")
        options = [{"value": "", "label": self._tr("All"), "selected": is_all_selected}]
        is_bool = self._is_boolean_like(field, f)
        for v in values:
            label = str(v)
            if is_bool:
                label = self._tr("Yes") if v else self._tr("No")
            options.append(
                {
                    "value": str(v),
                    "label": label,
                    "selected": str(v) == current,
                }
            )
        return options

    def _build_filters(
        self, request: Any, entry: dict[str, Any]
    ) -> list[dict[str, Any]]:
        out = []
        model = entry["model"]
        for f in entry["list_filter"]:
            field = model._fields.get(f)
            if not field:
                continue
            if self._is_date_or_datetime_field(field, f):
                out.append(self._build_date_range_filter(request, f))
            else:
                values = self._query_distinct_values(request, entry, f)
                current = request.args.get(f"filter_{f}", "")
                options = self._build_filter_options(field, f, values, current)
                out.append(
                    {
                        "type": "select",
                        "name": f,
                        "label": f.replace("_", " ").title(),
                        "options": options,
                    }
                )
        return out

    def _sort_links(
        self, request: Any, columns: list[str], current_sort: str
    ) -> list[dict[str, Any]]:
        out = []
        for col in columns:
            arrow = ""
            new_sort = col
            if current_sort == col:
                arrow = " ↑"
                new_sort = "-" + col
            elif current_sort == "-" + col:
                arrow = " ↓"
                new_sort = col
            out.append(
                {
                    "col": col,
                    "arrow": arrow,
                    "url": self._qs(request, sort=new_sort, page=None),
                    "sort": new_sort,
                }
            )
        return out

    # ── Static serving ───────────────────────────────────────

    def _resolve_minified_name(self, name: str) -> str:
        base, ext = os.path.splitext(name)
        if base.endswith(".min"):
            return name
        if ext not in [".js", ".css"]:
            return name
        min_name = f"{base}.min{ext}"
        min_path = os.path.abspath(os.path.join(_STATIC_DIR, min_name))
        prefix = _STATIC_DIR + os.sep
        if min_path.startswith(prefix):
            if os.path.isfile(min_path):
                return min_name
        return name

    def _guess_mime_type(self, full_path: str) -> str:
        mime, _ = mimetypes.guess_type(full_path)
        if mime:
            return mime
        if full_path.endswith(".woff2"):
            return "font/woff2"
        if full_path.endswith(".woff"):
            return "font/woff"
        return "application/octet-stream"

    def _serve_file_response(self, request: Any, full_path: str) -> str:
        request.content_type = self._guess_mime_type(full_path)
        with open(full_path, "rb") as f:
            request.environ["asok.binary_response"] = f.read()
        return ""

    def _serve_static(self, request: Any, name: str) -> str:
        # Package only contains minified files, so always try to serve .min versions
        name = self._resolve_minified_name(name)
        full = os.path.abspath(os.path.join(_STATIC_DIR, name))
        prefix = _STATIC_DIR + os.sep

        if not full.startswith(prefix):
            request.status_code(404)
            return "Not found"
        if not os.path.isfile(full):
            request.status_code(404)
            return "Not found"

        return self._serve_file_response(request, full)
