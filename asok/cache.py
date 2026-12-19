"""
Caching system for the Asok framework.

Implements memory-based and file-backed caching strategies,
with support for key prefixes, expirations, and decorators.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Optional


class Cache:
    """Unified caching interface supporting both in-memory and file-based persistence."""

    def __init__(
        self,
        backend: str = "memory",
        path: str = ".cache",
        prefix: str = "",
        namespace: str = "",
        max_entries: int = 10_000,
    ):
        """Initialize the cache store.

        Args:
            backend: The storage backend to use ('memory', 'file', or 'redis').
            path: The directory for file-based cache storage.
            prefix: Optional global prefix for all keys.
            namespace: Optional subgrouping for keys.
            max_entries: Maximum number of entries in the memory backend before the
                         oldest (LRU) entries are evicted. Defaults to 10,000.
                         Has no effect on 'file' or 'redis' backends.
        """
        self.backend = backend
        self.prefix = prefix
        self.namespace = namespace
        self._path = path
        self._max_entries = max_entries
        # Use OrderedDict for O(1) LRU eviction (move_to_end + popitem(last=False)).
        self._store: OrderedDict[str, tuple[Any, Optional[float]]] = OrderedDict()
        self._lock = threading.Lock()

        if backend == "file":
            os.makedirs(path, exist_ok=True)
        elif backend == "redis":
            self._init_redis()

    def _init_redis(self) -> None:
        try:
            import redis
        except ImportError:
            raise ImportError(
                "The 'redis' library is required to use the Redis cache backend. "
                "Install it using 'pip install asok[redis]'."
            )
        redis_url = (
            os.environ.get("ASOK_REDIS_URL")
            or os.environ.get("REDIS_URL")
            or "redis://localhost:6379/0"
        )
        self._redis = redis.Redis.from_url(
            redis_url, socket_timeout=5.0, socket_connect_timeout=5.0
        )

    def _get_redis_client(self):
        if not hasattr(self, "_redis") or self._redis is None:
            self._init_redis()
        return self._redis

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve an item from the cache. Returns the default if not found or expired."""
        if self.backend == "file":
            return self._file_get(key, default)
        elif self.backend == "redis":
            return self._redis_get(key, default)
        return self._memory_get(key, default)

    def _memory_get(self, key: str, default: Any) -> Any:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return default
            val, expires = entry
            if expires and time.time() > expires:
                del self._store[key]
                return default
            # Move to end to mark as recently used (LRU)
            self._store.move_to_end(key)
            return val

    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        """Store an item in the cache with an optional time-to-live in seconds."""
        expires = (time.time() + ttl) if ttl else None

        if self.backend == "file":
            return self._file_set(key, value, expires)
        elif self.backend == "redis":
            return self._redis_set(key, value, ttl)
        return self._memory_set(key, value, expires)

    def _memory_set(self, key: str, value: Any, expires: Optional[float]) -> None:
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (value, expires)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def incr(self, key: str, amount: int = 1, ttl: Optional[int] = None) -> int:
        """Increment a key's value in the cache by the given amount.

        If the key does not exist, it is initialized to the amount.
        """
        if self.backend == "file":
            return self._file_incr(key, amount, ttl)
        elif self.backend == "redis":
            return self._redis_incr(key, amount, ttl)
        return self._memory_incr(key, amount, ttl)

    def _is_valid_memory_entry(
        self, entry: tuple[Any, Optional[float]] | None, now: float
    ) -> bool:
        if entry is None:
            return False
        return entry[1] is None or now <= entry[1]

    def _memory_incr(self, key: str, amount: int = 1, ttl: Optional[int] = None) -> int:
        with self._lock:
            entry = self._store.get(key)
            now = time.time()
            if self._is_valid_memory_entry(entry, now):
                assert entry is not None
                new_val = int(entry[0]) + amount
                self._store[key] = (new_val, entry[1])
                self._store.move_to_end(key)
                return new_val

            new_val = amount
            expires = (now + ttl) if ttl else None
            self._store[key] = (new_val, expires)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
            return new_val

    def forget(self, key: str) -> None:
        """Remove a specific key from the cache."""
        if self.backend == "file":
            return self._file_forget(key)
        elif self.backend == "redis":
            return self._redis_forget(key)

        with self._lock:
            self._store.pop(key, None)

    def remember(self, key: str, ttl: Optional[int], fn: Any) -> Any:
        """Get a cached value, or compute and store it if missing.

        Args:
            key: The cache key.
            ttl: Time-to-live in seconds (None for no expiry).
            fn: A callable that returns the value to cache.

        Returns:
            The cached or freshly computed value.
        """
        value = self.get(key, _SENTINEL)
        if value is not _SENTINEL:
            return value
        value = fn()
        self.set(key, value, ttl)
        return value

    def has(self, key: str) -> bool:
        """Check if a key exists in the cache and is not expired."""
        return self.get(key, _SENTINEL) is not _SENTINEL

    def flush(self) -> None:
        """Clear all items from the cache."""
        if self.backend == "file":
            return self._file_flush()
        elif self.backend == "redis":
            return self._redis_flush()

        with self._lock:
            self._store.clear()

    # --- Redis backend ---

    def _redis_key(self, key: str) -> str:
        return f"{self.namespace}:{self.prefix}:{key}"

    def _redis_get(self, key: str, default: Any = None) -> Any:
        client = self._get_redis_client()
        rkey = self._redis_key(key)
        try:
            val = client.get(rkey)
            if val is None:
                return default
            if isinstance(val, bytes):
                val = val.decode("utf-8")
            return json.loads(val)
        except Exception:
            return default

    def _redis_set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        client = self._get_redis_client()
        rkey = self._redis_key(key)
        try:
            val_str = json.dumps(value)
            if ttl:
                client.setex(rkey, ttl, val_str)
            else:
                client.set(rkey, val_str)
        except Exception:
            pass

    def _redis_incr(self, key: str, amount: int = 1, ttl: Optional[int] = None) -> int:
        client = self._get_redis_client()
        rkey = self._redis_key(key)
        try:
            if ttl is not None:
                pipe = client.pipeline()
                pipe.incrby(rkey, amount)
                pipe.ttl(rkey)
                val, current_ttl = pipe.execute()
                if val == amount or current_ttl == -1:
                    client.expire(rkey, ttl)
                return val
            return client.incrby(rkey, amount)
        except Exception:
            return amount

    def _redis_forget(self, key: str) -> None:
        client = self._get_redis_client()
        rkey = self._redis_key(key)
        try:
            client.delete(rkey)
        except Exception:
            pass

    def _redis_flush(self) -> None:
        client = self._get_redis_client()
        pattern = self._redis_key("*")
        try:
            chunk = []
            for key in client.scan_iter(match=pattern):
                chunk.append(key)
                if len(chunk) >= 500:
                    client.delete(*chunk)
                    chunk = []
            if chunk:
                client.delete(*chunk)
        except Exception:
            pass

    # --- File backend ---

    def _key_path(self, key: str) -> str:
        """Securely map a cache key to a file path using hashing."""
        # Use namespace and prefix to prevent collisions
        full_key = f"{self.namespace}:{self.prefix}:{key}"
        safe_name = hashlib.sha256(full_key.encode()).hexdigest()
        return os.path.join(self._path, safe_name + ".json")

    def _file_get(self, key, default=None):
        path = self._key_path(key)
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                entry = json.load(f)
            if entry["expires"] and time.time() > entry["expires"]:
                os.remove(path)
                return default
            return entry["value"]
        except (json.JSONDecodeError, KeyError, OSError):
            return default

    def _file_set(self, key, value, expires):
        path = self._key_path(key)
        self._write_cache_file(path, {"value": value, "expires": expires})

    @staticmethod
    def _write_cache_file(path: str, entry: dict) -> None:
        # SECURITY: Restrictive permissions (owner-only read/write) to prevent
        # other system users from reading cached data — same pattern as SessionStore.
        # Write to a temp file then os.replace() so a crash mid-write can never
        # leave a truncated JSON file behind.
        # The name is unique: two workers may write the same key at once.
        tmp_path = f"{path}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(entry, f)
            os.replace(tmp_path, path)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _read_file_incr_val(self, path: str, now: float) -> tuple[int, Optional[float]]:
        if not os.path.exists(path):
            return 0, None
        try:
            with open(path, "r", encoding="utf-8") as f:
                entry = json.load(f)
            exp = entry["expires"]
            if not exp or now <= exp:
                return int(entry["value"]), exp
        except (json.JSONDecodeError, KeyError, OSError, ValueError):
            pass
        return 0, None

    def _file_incr(self, key: str, amount: int = 1, ttl: Optional[int] = None) -> int:
        with self._lock:
            return self._file_incr_locked(key, amount, ttl)

    def _file_incr_locked(self, key: str, amount: int, ttl: Optional[int]) -> int:
        # NOTE: Not cross-process atomic (read-then-write without file lock).
        # Under high concurrency across multiple processes, some increments may be lost.
        # Redis backend is recommended for strict multi-process rate limiting.
        path = self._key_path(key)
        now = time.time()
        val, expires = self._read_file_incr_val(path, now)
        new_val = val + amount
        if expires is None:
            expires = (now + ttl) if ttl else None

        self._write_cache_file(path, {"value": new_val, "expires": expires})
        return new_val

    def _file_forget(self, key):
        path = self._key_path(key)
        if os.path.exists(path):
            os.remove(path)

    def _file_flush(self):
        if os.path.isdir(self._path):
            for fname in os.listdir(self._path):
                if fname.endswith(".json"):
                    os.remove(os.path.join(self._path, fname))


_SENTINEL = object()

# Global default cache instance
_backend = os.environ.get("ASOK_CACHE_BACKEND", "memory").lower()
default_cache = Cache(backend=_backend)


def _page_key(path: str, qs: str) -> str:
    from .orm.tenant import get_tenant_key

    url = f"{path}?{qs}" if qs else path
    if len(url) > 2000:
        url = "sha256:" + hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()
    tenant = get_tenant_key()
    return f"tenant:{tenant}:{url}" if tenant else url


def cache_page(
    ttl: int = 60, key_prefix: str = "page_", cache_instance: Optional[Cache] = None
):
    """
    Decorator to cache the HTTP response of a view function.
    Only caches GET requests.

    WARNING: The cache key is based on the URL (path + query string) only and
    does NOT vary on session or cookies. Never apply this decorator to a view
    that renders user-specific content (dashboards, profiles, carts...): the
    first user's page would be served to every other visitor of the same URL.
    Reserve it for public, identical-for-everyone pages.

    SECURITY: long URLs are hashed to bound the key size without collisions,
    and each tenant has its own entries.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(request, *args, **kwargs):
            if getattr(request, "method", "GET") != "GET":
                return func(request, *args, **kwargs)

            cache = cache_instance or default_cache
            # Provide a safe fallback if request doesn't have path for some reason
            path = getattr(request, "path", "")
            qs = getattr(request, "raw_query_string", "")

            cache_key = f"{key_prefix}{_page_key(path, qs)}"
            meta_key = f"_meta_{cache_key}"

            cached = cache.get(cache_key)
            if cached is not None:
                meta = cache.get(meta_key)
                if isinstance(meta, dict):
                    if "content_type" in meta:
                        request.content_type = meta["content_type"]
                    if "status" in meta:
                        request.status = meta["status"]
                    if "status_code" in meta and hasattr(request, "status_code"):
                        request.status_code(meta["status_code"])
                    if "response_headers" in meta:
                        for h, v in meta["response_headers"]:
                            if (h, v) not in request.response_headers:
                                request.response_headers.append((h, v))
                token = getattr(request, "csrf_token_value", None)
                if isinstance(cached, str) and token:
                    return cached.replace("__ASOK_CSRF_TOKEN_PLACEHOLDER__", token)
                return cached

            response = func(request, *args, **kwargs)

            # Do not cache explicit errors or redirects if possible.
            # In Asok, view functions often return a Response object or just a string.
            status_code = getattr(response, "status", "200")
            if str(status_code).startswith("200"):
                token = getattr(request, "csrf_token_value", None)
                if isinstance(response, str) and token:
                    cached_response = response.replace(
                        token, "__ASOK_CSRF_TOKEN_PLACEHOLDER__"
                    )
                else:
                    cached_response = response
                cache.set(cache_key, cached_response, ttl=ttl)
                meta_data = {
                    "content_type": getattr(
                        request, "content_type", "text/html; charset=utf-8"
                    ),
                    "status": getattr(request, "status", "200 OK"),
                    "status_code": getattr(request, "_status_code", 200),
                    "response_headers": list(getattr(request, "response_headers", [])),
                }
                cache.set(meta_key, meta_data, ttl=ttl)

            return response

        return wrapper

    return decorator
