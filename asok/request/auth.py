from __future__ import annotations

import logging
import secrets
import time
from typing import Any, Optional

from asok.auth import BearerToken, MagicLink, OAuth
from asok.cache import default_cache
from asok.exceptions import RedirectException
from asok.orm import MODELS_REGISTRY
from asok.orm.tenant import get_tenant_key


def _parse_user_roles(user_roles: Any) -> list[str]:
    if isinstance(user_roles, str):
        return [r.strip() for r in user_roles.split(",")]
    if not user_roles:
        return []
    return list(user_roles)


def _has_matching_role(user_roles: list[str], roles: tuple[str, ...]) -> bool:
    for r in roles:
        if r in user_roles:
            return True
    return False


def session_matches_tenant(app: Any, sess: Any) -> bool:
    """Tell whether a session was opened in the tenant that is active now.

    SECURITY: user ids are only unique inside one tenant database, and the client
    chooses the tenant (header, query, host). Without this check, user 1 of one
    tenant becomes user 1 of any other. Set TENANT_SHARED_SESSIONS=True only when
    every tenant shares the same users table.
    """
    if (getattr(app, "config", None) or {}).get("TENANT_SHARED_SESSIONS"):
        return True
    return sess.get("_tenant") == get_tenant_key()


def session_belongs_to(app: Any, session: Any, uid: int) -> bool:
    """True if a stored session is that user's, in the current tenant."""
    if not session or session.get("user_id") != uid:
        return False
    return session_matches_tenant(app, session)


def _find_account(user_model: Any, **criteria: Any) -> Optional[Any]:
    """Load the account signing in, honouring a ``find`` the model overrides.

    The model's own global scopes are skipped: one that reads ``request.user``
    would call itself while that very user is being loaded.
    """
    from ..orm import Model

    if getattr(user_model.find, "__func__", None) is not Model.find.__func__:
        return user_model.find(**criteria)
    return user_model._find_unscoped(**criteria)


class AuthMixin:
    """Mixin for authentication, authorization and role checks on Request."""

    def login(self: Any, user: Any, remember: bool = False) -> None:
        """Authenticate a user for the current session."""
        app_ref: Optional[Any] = self.environ.get("asok.app")
        if remember:
            max_age = 86400 * 365
        else:
            max_age = (
                app_ref.config.get("SESSION_MAX_AGE", 86400 * 30)
                if app_ref
                else 86400 * 30
            )

        # SECURITY: Rotate the server-side session ID to prevent session fixation
        self.session_regenerate()

        # Clear any stale logged out/revoked flags from previous session state
        now = time.time()
        self.session.pop("_logged_out", None)
        self.session.pop("_revoked", None)
        self.session.pop("_logged_out_at", None)

        self.session["user_id"] = user.id
        self.session["_tenant"] = get_tenant_key()
        self.session["_created_at"] = now
        self.session["_last_seen"] = now

        # Bind the session cookie to the sid for server-side revocation
        signed_id = self._sign(f"{user.id}:{self.session.sid}")
        self.environ["asok.session_cookie"] = self._session_cookie(signed_id, max_age)

        # SECURITY: Rotate CSRF token to prevent CSRF token fixation
        self.csrf_token_value = secrets.token_hex(32)

        self._cache_user(user)

    def has_role(self: Any, *roles: str) -> bool:
        """Check if current user has any of the given roles."""
        u = self.user
        if not u:
            return False
        user_roles = getattr(u, "roles", None) or getattr(u, "role", None)
        parsed_roles = _parse_user_roles(user_roles)
        return _has_matching_role(parsed_roles, roles)

    def require_role(self: Any, *roles: str, redirect_url: str = "/") -> None:
        """Redirect if the user doesn't have the required roles."""
        if not self.has_role(*roles):
            from asok.utils.security import is_safe_url

            allowed_host = getattr(self, "host", None) or self.headers.get("Host")
            safe = (
                redirect_url
                if is_safe_url(redirect_url, allowed_host=allowed_host)
                else "/"
            )
            raise RedirectException(safe)

    def logout(self: Any) -> None:
        """Clear user session and logout.

        SECURITY: Rotates session ID and CSRF token after logout to prevent session fixation.
        """
        self.environ["asok.session_cookie"] = self._session_cookie("", 0)

        # Preserve metadata for active sessions manager before marking as logged out
        try:
            old_sid = getattr(self.session, "sid", None)
            if "user_id" in self.session:
                uid = self.session.pop("user_id")
                self.session["_user_id"] = uid
            self.session["_logged_out"] = True
            store = getattr(self.app, "_session_store", None)
            if store and old_sid:
                store.save(old_sid, self.session)
        except Exception:
            pass

        # SECURITY: Regenerate session ID to prevent session fixation and clear guest session
        self.session_regenerate()
        self.session.clear()

        # SECURITY: Rotate CSRF token after logout
        self.csrf_token_value = secrets.token_hex(32)

        self._user_instance = None
        self._auth_resolved = False

    def _is_blocked_by_rate_limit(self: Any, attempts: int) -> bool:
        if attempts >= 5:
            logging.getLogger(__name__).warning(
                "SECURITY: Authentication blocked for IP %s: too many failed attempts (%d)",
                self.ip,
                attempts,
            )
            return True
        return False

    def _verify_and_login_user(
        self: Any, user: Any, password_field: str, password: str, key: str
    ) -> bool:
        if user and user.check_password(password_field, password):
            default_cache.forget(key)
            self.login(user)
            return True
        default_cache.incr(key, amount=1, ttl=900)
        return False

    def _are_credentials_missing(self: Any, password: Any, credentials: dict) -> bool:
        return not password or not credentials

    def _check_rate_limit_and_incr(self: Any, rate_limit_key: str) -> bool:
        """Verify if the rate limit status is blocked."""
        attempts = default_cache.get(rate_limit_key, 0)
        return self._is_blocked_by_rate_limit(attempts)

    def authenticate(
        self: Any, password_field: str = "password", **credentials: Any
    ) -> Optional[Any]:
        """Verify credentials and login user if successful.

        SECURITY: Implements rate limiting to prevent brute force attacks.
        Maximum 5 failed attempts per IP address within 15 minutes.
        """
        model_name = self._get_auth_model_name()
        user_model = MODELS_REGISTRY.get(model_name)
        if not user_model:
            raise ValueError(
                f"Authentication model '{model_name}' not found. "
                f"Make sure your {model_name} model is imported and registered in MODELS_REGISTRY."
            )

        password = credentials.pop(password_field, None)
        if self._are_credentials_missing(password, credentials):
            return None

        rate_limit_key = f"auth_attempts:{self.ip}"
        if self._check_rate_limit_and_incr(rate_limit_key):
            return None

        user = _find_account(user_model, **credentials)
        if self._verify_and_login_user(user, password_field, password, rate_limit_key):
            return user

        return None

    @property
    def is_authenticated(self: Any) -> bool:
        """True if the current user is logged in."""
        return self.user is not None

    @property
    def auth(self: Any) -> Any:
        """Access advanced auth helpers (Magic Links, OAuth, Tokens)."""

        class AuthProxy:
            magic = MagicLink
            oauth = OAuth
            token = BearerToken

        return AuthProxy

    def _resolve_user_id_from_bearer(self: Any) -> Optional[Any]:
        """Extract user ID from a Bearer token.

        Normally read from the ``Authorization: Bearer <token>`` header. In
        DEBUG mode only, the token may also be passed as an ``access_token``
        query parameter (GET) or JSON body field (POST/PUT/PATCH). This lets
        the interactive API docs ("Try it out") exercise Bearer-protected
        routes, since the docs UI cannot set an ``Authorization`` header.
        Never honored in production.
        """
        auth_header = self.environ.get("HTTP_AUTHORIZATION")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        else:
            token = self._debug_access_token()
        return BearerToken.verify(self, token) if token else None

    def _debug_enabled(self: Any) -> bool:
        """True when the app runs in DEBUG mode."""
        app_ref = self.environ.get("asok.app")
        return bool(app_ref and app_ref.config.get("DEBUG"))

    def _debug_access_token(self: Any) -> Optional[str]:
        """DEBUG-only Bearer token fallback from the query string or JSON body.

        Enables the interactive API docs to authenticate; returns ``None``
        (so it is ignored) whenever ``DEBUG`` is off.
        """
        if not self._debug_enabled():
            return None
        token = self.args.get("access_token")
        if token:
            return token
        body = getattr(self, "json_body", None)
        if isinstance(body, dict):
            return body.get("access_token")
        return None

    def _resolve_user_id_from_session(self: Any) -> Optional[Any]:
        """Extract user ID from the server-side session or signed cookie."""
        try:
            user_id = self.session.get("user_id")
            if user_id:
                app_ref = self.environ.get("asok.app")
                matches = session_matches_tenant(app_ref, self.session)
                return user_id if matches else None
        except Exception:
            pass
        return self._resolve_user_id_from_cookie()

    def _resolve_user_id_from_cookie(self: Any) -> Optional[Any]:
        unsigned = self._unsign(self.cookies_dict.get("asok_session"))
        if not unsigned:
            return None
        if ":" not in unsigned:
            return self._resolve_legacy_cookie(unsigned)
        return self._validate_session_linked_cookie(unsigned)

    def _resolve_legacy_cookie(self: Any, unsigned: str) -> Optional[int]:
        app_ref = self.environ.get("asok.app")
        if app_ref and not app_ref.config.get("DEBUG"):
            return None
        try:
            return int(unsigned)
        except ValueError:
            return None

    def _validate_session_linked_cookie(self: Any, unsigned: str) -> Optional[int]:
        uid_str, sid = unsigned.split(":", 1)
        try:
            uid = int(uid_str)
        except ValueError:
            return None
        return self._check_session_user(uid, sid)

    def _check_session_user(self: Any, uid: int, sid: str) -> Optional[int]:
        app_ref = self.environ.get("asok.app")
        if app_ref and hasattr(app_ref, "_session_store"):
            sess_data = app_ref._session_store.load(sid)
            if session_belongs_to(app_ref, sess_data, uid):
                return uid
        return None

    def _load_user_by_id(self: Any, user_id: Any, user_model: Any) -> Optional[Any]:
        """Load a user from the model by ID, logging security events on failure."""
        import logging as _logging

        _logger = _logging.getLogger("asok.security")
        try:
            uid = int(user_id)
            user = _find_account(user_model, id=uid)
            if not user:
                _logger.warning(
                    "User ID %d found in session but user doesn't exist (deleted?)",
                    uid,
                    extra={"event": "user_not_found_in_db", "user_id": uid},
                )
                return None
            return user
        except (ValueError, TypeError) as e:
            _logger.warning(
                "Invalid user ID in session: %s (error: %s)",
                user_id,
                e,
                extra={
                    "event": "invalid_user_id_in_session",
                    "raw_user_id": str(user_id),
                    "error": str(e),
                },
            )
        except Exception as e:
            _logger.error(
                "Unexpected error loading user from session: %s",
                e,
                extra={
                    "event": "load_user_error",
                    "raw_user_id": str(user_id),
                    "error": str(e),
                },
            )
        return None

    def _get_auth_model_name(self: Any) -> str:
        app_ref = self.environ.get("asok.app")
        if app_ref:
            return app_ref.config.get("AUTH_MODEL", "User")
        return "User"

    def _resolve_user_id(self: Any) -> Optional[Any]:
        user_id = self._resolve_user_id_from_bearer()
        if not user_id:
            return self._resolve_user_id_from_session()
        return user_id

    @property
    def user(self: Any) -> Optional[Any]:
        """Get the authenticated User instance for this request."""
        if self._is_user_cached():
            return self._user_instance

        user_model = MODELS_REGISTRY.get(self._get_auth_model_name())
        user_id = self._resolve_user_id() if user_model else None
        user = self._load_user_by_id(user_id, user_model) if user_id else None
        self._cache_user(user)
        # Resolved from the session, so only valid for the tenant active now
        # (a hook may read request.user before the tenant middleware runs).
        self._user_tenant = (get_tenant_key(),)
        return user

    def _is_user_cached(self: Any) -> bool:
        if not self._auth_resolved:
            return False
        tenant = getattr(self, "_user_tenant", None)
        return tenant is None or tenant == (get_tenant_key(),)

    def _cache_user(self: Any, user: Optional[Any]) -> None:
        self._user_instance = user
        self._user_tenant = None
        self._auth_resolved = True

    @user.setter
    def user(self: Any, value: Optional[Any]) -> None:
        """Set the authenticated user instance."""
        self._cache_user(value)
