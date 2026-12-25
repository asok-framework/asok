"""
Authentication features and passwordless login strategies for Asok.

Includes magic links, two-factor authentication (TOTP/Backup codes),
and user authorization controls.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any, Optional

from .exceptions import AsokException
from .mail import Mail
from .orm.tenant import get_tenant_key

if TYPE_CHECKING:
    from asok.request import Request

logger = logging.getLogger("asok.auth")


class AuthError(AsokException):
    """Authentication exception raised when login or credentials verification fails."""

    pass


def _magic_link_app(request: Request) -> Any:
    return request.environ.get("asok.app")


def _magic_link_app_url(app: Any) -> Optional[str]:
    if not app:
        return None
    return app.config.get("APP_URL")


def _magic_link_is_debug(app: Any) -> bool:
    if not app:
        return True
    return app.config.get("DEBUG", False)


def _resolve_magic_link_base(request: Request) -> str:
    app = _magic_link_app(request)
    app_url = _magic_link_app_url(app)

    if app_url:
        return app_url.rstrip("/")

    if not _magic_link_is_debug(app):
        raise ValueError(
            "SECURITY ERROR: 'APP_URL' is mandatory in production to generate secure Magic Links. "
            "Set it in your .env file: APP_URL=https://yourdomain.com"
        )
    return _resolve_debug_magic_link_base(request)


def _resolve_debug_magic_link_base(request: Request) -> str:
    # Fallback to Host header ONLY in DEBUG mode, but validate to prevent host injection.
    host = _validate_debug_host(request.environ.get("HTTP_HOST", "localhost"))
    scheme = request.environ.get("wsgi.url_scheme", "http")
    return f"{scheme}://{host}"


def _validate_debug_host(host: str) -> str:
    host = host.strip()
    if not host or any(ch.isspace() for ch in host):
        raise ValueError(
            f"SECURITY ERROR: Unrecognized Host header '{host}' in debug mode. "
            "For external access or custom domains, you must set 'APP_URL'."
        )

    parsed = urllib.parse.urlsplit(f"//{host}", scheme="http")
    if not _is_allowed_debug_host(parsed):
        raise ValueError(
            f"SECURITY ERROR: Unrecognized Host header '{host}' in debug mode. "
            "For external access or custom domains, you must set 'APP_URL'."
        )
    return parsed.netloc


def _is_allowed_debug_host(parsed: urllib.parse.SplitResult) -> bool:
    return _has_allowed_debug_hostname(parsed.hostname) and _has_clean_debug_parts(
        parsed
    )


def _has_allowed_debug_hostname(hostname: Optional[str]) -> bool:
    return bool(hostname) and hostname.lower() in {"localhost", "127.0.0.1", "::1"}


def _has_clean_debug_parts(parsed: urllib.parse.SplitResult) -> bool:
    return not any(
        (parsed.username, parsed.password, parsed.path, parsed.query, parsed.fragment)
    )


def _format_expires_in(expires_in: int) -> str:
    if expires_in < 60:
        return _pluralize_duration(expires_in, "second")
    if expires_in % 3600 == 0:
        return _pluralize_duration(expires_in // 3600, "hour")
    return _pluralize_duration(expires_in // 60, "minute")


def _pluralize_duration(value: int, unit: str) -> str:
    return f"{value} {unit}" + ("s" if value != 1 else "")


class MagicLink:
    """Provides secure, passwordless authentication via signed email links."""

    @staticmethod
    def create_token(
        request: Request, email: str, expires_in: Optional[int] = None
    ) -> str:
        """Create a signed magic link token valid for a specific duration.

        SECURITY / ARCHITECTURE DESIGN (Hard Fail-Secure Stop):
        In production with multi-worker deployments, token single-use enforcement requires
        Redis or a shared cache to prevent cross-worker replay attacks.
        Using the in-memory cache in production deliberately raises RuntimeError without
        automatic silent fallback. To run in single-process or non-Redis production,
        explicitly configure `app.config['MAGIC_LINK_ALLOW_IN_MEMORY'] = True`
        or `MAGIC_LINK_ALLOW_IN_MEMORY=1`.
        """
        from .cache import default_cache

        app = request.environ.get("asok.app") if request else None
        # Intentionally unhandled RuntimeError: fail-closed hard stop if cache is unshared in prod
        MagicLink._check_production_cache_warning(default_cache, app=app)

        if expires_in is None:
            expires_in = app.config.get("MAGIC_LINK_TTL", 3600) if app else 3600

        exp = int(time.time()) + expires_in
        payload = f"magic|{email}|{exp}"
        # We use the request helper to sign (uses SECRET_KEY)
        return request._sign(payload)

    @staticmethod
    def _strip_magic_prefix(payload: Optional[str]) -> Optional[str]:
        if not payload or "|" not in payload or payload.startswith("bearer|"):
            return None
        return payload[len("magic|") :] if payload.startswith("magic|") else payload

    @staticmethod
    def _parse_payload(payload: Optional[str]) -> tuple[str, int, bool]:
        clean = MagicLink._strip_magic_prefix(payload)
        if not clean:
            return "", 0, False
        email, exp_str = clean.split("|", 1)
        try:
            return email, int(exp_str), True
        except ValueError:
            return "", 0, False

    @staticmethod
    def _is_production_env(app: Any) -> bool:
        import os

        env_prod = (
            os.environ.get("ASOK_ENV") == "production"
            or os.environ.get("ENV") == "production"
        )
        app_prod = bool(app and getattr(app, "config", {}).get("ENV") == "production")
        return env_prod or app_prod

    @staticmethod
    def _allow_in_memory_cache(app: Any) -> bool:
        import os

        app_allow = getattr(app, "config", {}).get("MAGIC_LINK_ALLOW_IN_MEMORY", False)
        env_allow = os.environ.get("MAGIC_LINK_ALLOW_IN_MEMORY", "").lower() in (
            "1",
            "true",
        )
        return bool(app_allow or env_allow)

    @staticmethod
    def _warn_in_memory_cache(is_production: bool, app: Any) -> None:
        if is_production or (app and not app.config.get("DEBUG", False)):
            logger.warning(
                "SECURITY WARNING: MagicLink is using in-memory cache in production. "
                "In multi-worker deployments, token single-use enforcement requires Redis "
                "or a shared cache backend to prevent cross-worker replay attacks."
            )

    @staticmethod
    def _check_production_cache_warning(
        default_cache: Any, app: Optional[Any] = None
    ) -> None:
        if default_cache.backend != "memory":
            return
        if app is None:
            app = getattr(default_cache, "_app", None)
        is_production = MagicLink._is_production_env(app)
        if is_production and not MagicLink._allow_in_memory_cache(app):
            raise RuntimeError(
                "SECURITY ERROR: MagicLink cannot use in-memory cache in production. "
                "In multi-worker deployments, token single-use enforcement requires Redis "
                "or a shared cache backend to prevent cross-worker replay attacks. "
                "Configure CACHE_BACKEND='redis' or set MAGIC_LINK_ALLOW_IN_MEMORY=True to bypass."
            )
        MagicLink._warn_in_memory_cache(is_production, app)

    @staticmethod
    def _mark_token_used(token: str, exp: int, app: Optional[Any] = None) -> bool:
        """Mark a token as consumed. Returns False if it was already used.

        SECURITY: Single-use enforcement — an intercepted link (mail logs, URL
        previews, Referer) cannot be replayed after the legitimate login.
        NOTE: With the default in-memory cache this is per-process; use the
        redis cache backend for cross-worker enforcement.
        """
        import hashlib

        from .cache import default_cache

        MagicLink._check_production_cache_warning(default_cache, app=app)

        used_key = f"magic_used:{hashlib.sha256(token.encode()).hexdigest()}"
        remaining = max(int(exp - time.time()), 1)
        if default_cache.incr(used_key, ttl=remaining) > 1:
            logger.warning("Magic link replay attempt blocked (token already used).")
            return False
        return True

    @staticmethod
    def verify_token(request: Request, token: str) -> Optional[str]:
        """Verify a magic link token and return the associated email if valid and not expired.

        Tokens are single-use: a second verification of the same token fails.

        SECURITY: Uses constant-time operations to prevent timing attacks.
        """

        # Unsign the token
        payload = request._unsign(token)
        if not payload:
            return None

        email, exp, is_valid = MagicLink._parse_payload(payload)
        is_expired = time.time() > exp
        if not is_valid or is_expired:
            return None

        app = getattr(request, "environ", {}).get("asok.app")
        if not MagicLink._mark_token_used(token, exp, app=app):
            return None

        return email

    @staticmethod
    def send(
        request: Request,
        email: str,
        subject: str = "Login to Asok",
        template: Optional[str] = None,
    ) -> str:
        """Generate a magic link and send it to the specified email address.

        Raises RuntimeError if executed in production with in-memory cache without
        MAGIC_LINK_ALLOW_IN_MEMORY=True (fail-closed security constraint).
        """
        token = MagicLink.create_token(request, email)
        base = _resolve_magic_link_base(request)

        import html as _html
        import urllib.parse

        quoted_token = urllib.parse.quote(token)
        link = f"{base}/auth/magic/callback?token={quoted_token}"

        app = request.environ.get("asok.app")
        expires_in = app.config.get("MAGIC_LINK_TTL", 3600) if app else 3600
        ttl_text = _format_expires_in(expires_in)

        body = f"Click here to log in to your account:\n\n{link}\n\nThis link will expire in {ttl_text}."
        escaped_link = _html.escape(link)
        html = f'<p>Click the link below to log in to your account:</p><p><a href="{escaped_link}">{escaped_link}</a></p><p>This link will expire in {ttl_text}.</p>'

        Mail.send(to=email, subject=subject, body=body, html=html)
        return link


class OAuth:
    """Lightweight OAuth2 helper that does not require additional runtime packages by default."""

    PROVIDERS = {
        "google": {
            "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
            "token_url": "https://oauth2.googleapis.com/token",
            "user_url": "https://www.googleapis.com/oauth2/v3/userinfo",
            "scopes": "openid email profile",
        },
        "github": {
            "auth_url": "https://github.com/login/oauth/authorize",
            "token_url": "https://github.com/login/oauth/access_token",
            "user_url": "https://api.github.com/user",
            "scopes": "user:email",
        },
    }

    @staticmethod
    def get_auth_url(
        provider_name: str,
        client_id: str,
        redirect_uri: str,
        state: Optional[str] = None,
    ) -> str:
        """Generate the initial authorization URL for the specified OAuth provider."""
        config = OAuth.PROVIDERS.get(provider_name.lower())
        if not config:
            raise AuthError(f"Unknown OAuth provider: {provider_name}")

        if not state:
            state = secrets.token_urlsafe(32)

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": config["scopes"],
            "state": state,
        }

        return f"{config['auth_url']}?{urllib.parse.urlencode(params)}"

    @staticmethod
    def _require_web_url(url: str, what: str) -> str:
        """Reject non-http(s) URLs before an outbound OAuth request.

        SECURITY: OAuth endpoint URLs come from provider config; constraining the
        scheme stops a misconfigured/malicious provider from turning the
        token/userinfo fetch into a file read or SSRF via an exotic scheme
        (file:, gopher:, …).
        """
        scheme = urllib.parse.urlparse(url or "").scheme.lower()
        if scheme not in ("http", "https"):
            raise AuthError(f"OAuth {what} must be an http(s) URL")
        return url

    @staticmethod
    def _exchange_code(
        config: dict[str, str],
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
    ) -> str:
        token_data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        headers = {"Accept": "application/json"}
        req = urllib.request.Request(
            OAuth._require_web_url(config["token_url"], "token_url"),
            data=urllib.parse.urlencode(token_data).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                response_data = response.read(100_000)
                res_data = json.loads(response_data.decode())
                access_token = res_data.get("access_token")
                if not access_token:
                    raise AuthError(f"OAuth token exchange failed: {res_data}")
                return access_token
        except Exception as e:
            if isinstance(e, AuthError):
                raise
            raise AuthError(f"OAuth token request failed: {e}")

    @staticmethod
    def _fetch_raw_user_info(
        config: dict[str, str], access_token: str
    ) -> dict[str, Any]:
        user_headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "Asok-Framework",
        }
        user_req = urllib.request.Request(
            OAuth._require_web_url(config["user_url"], "user_url"), headers=user_headers
        )
        with urllib.request.urlopen(user_req, timeout=10) as response:
            response_data = response.read(100_000)
            return json.loads(response_data.decode())

    @staticmethod
    def _normalize_user_info(
        provider_name: str, user_info: dict[str, Any], email: Optional[str]
    ) -> dict[str, Any]:
        return {
            "provider": provider_name,
            "provider_id": str(user_info.get("id") or user_info.get("sub")),
            "email": email,
            "name": user_info.get("name") or user_info.get("login"),
            "picture": user_info.get("picture") or user_info.get("avatar_url"),
            "raw": user_info,
        }

    @staticmethod
    def _fetch_user_info(
        config: dict[str, str],
        provider_name: str,
        access_token: str,
    ) -> dict[str, Any]:
        try:
            user_info = OAuth._fetch_raw_user_info(config, access_token)
            email = user_info.get("email")
            if provider_name == "github" and not email:
                email = OAuth._fetch_github_email(access_token)
            return OAuth._normalize_user_info(provider_name, user_info, email)
        except Exception as e:
            raise AuthError(f"Failed to fetch OAuth user info: {e}")

    @staticmethod
    def callback(
        provider_name: str,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        state: Optional[str] = None,
        expected_state: Optional[str] = None,
    ) -> dict[str, Any]:
        """Exchange an authorization code for a set of normalized user information."""
        config = OAuth.PROVIDERS.get(provider_name.lower())
        if not config:
            raise AuthError(f"Unknown OAuth provider: {provider_name}")

        if expected_state is None:
            raise AuthError("OAuth expected_state is required")

        if not state or not secrets.compare_digest(state, expected_state):
            raise AuthError("OAuth state validation failed")

        access_token = OAuth._exchange_code(
            config, client_id, client_secret, code, redirect_uri
        )
        return OAuth._fetch_user_info(config, provider_name, access_token)

    @staticmethod
    def _fetch_github_email(access_token: str) -> Optional[str]:
        """Fetch the primary verified email from GitHub's custom endpoint.

        SECURITY: Timeout and size limits prevent DoS.
        """
        req = urllib.request.Request(
            "https://api.github.com/user/emails",
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent": "Asok-Framework",
            },
        )
        try:
            # SECURITY: Set timeout to prevent DoS/hang (10 seconds)
            with urllib.request.urlopen(req, timeout=10) as response:
                # SECURITY: Limit response size to prevent DoS (max 100KB)
                response_data = response.read(100_000)
                emails = json.loads(response_data.decode())
                for e in emails:
                    if e.get("primary") and e.get("verified"):
                        return e.get("email")
        except Exception:
            pass
        return None


def _warn_permanent_bearer_token(request: Request) -> None:
    app = request.environ.get("asok.app")
    if app and not app.config.get("DEBUG"):
        logger.warning(
            "BearerToken.create() called without expires_in in production: "
            "the token will never expire and can only be revoked by "
            "rotating SECRET_KEY. Pass expires_in (e.g. 3600) instead."
        )


class BearerToken:
    """Provides stateless API authentication using cryptographically signed tokens."""

    @staticmethod
    def create(request: Request, user_id: Any, expires_in: Optional[int] = None) -> str:
        """Create a signed bearer token for a specific user ID.

        If expires_in is provided (seconds), the token is time-limited.
        Without expires_in the token never expires and can only be
        invalidated by rotating SECRET_KEY — avoid this in production.
        """
        if not expires_in:
            _warn_permanent_bearer_token(request)
        exp = int(time.time() + expires_in) if expires_in else 0
        tenant = get_tenant_key() or ""
        # jti : identifiant aléatoire rendant chaque token unique (deux tokens
        # pour le même user/exp diffèrent), ce qui permet une révocation précise
        # côté application. stdlib uniquement (aucune dépendance).
        jti = secrets.token_urlsafe(8)
        payload = f"bearer|{user_id}|{exp}|{tenant}|{jti}"
        return request._sign(payload)

    @staticmethod
    def _strip_bearer_prefix(payload: Optional[str]) -> Optional[str]:
        if not payload or "|" not in payload or payload.startswith("magic|"):
            return None
        return payload[len("bearer|") :] if payload.startswith("bearer|") else payload

    @staticmethod
    def _tenant_from_parts(parts: list) -> Optional[str]:
        # Legacy (< 0.8.3) : user_id|exp[|tenant].
        # Depuis 0.8.3    : user_id|exp|tenant|jti (tenant peut être vide ;
        #                   le jti n'est pas relu, il rend juste le token unique).
        return (parts[2] or None) if len(parts) >= 3 else None

    @staticmethod
    def _parse_payload(payload: str) -> tuple[Optional[str], int, Optional[str]]:
        clean = BearerToken._strip_bearer_prefix(payload)
        if not clean:
            return None, 0, None
        parts = clean.split("|")
        if len(parts) < 2:
            return None, 0, None
        try:
            return parts[0], int(parts[1]), BearerToken._tenant_from_parts(parts)
        except ValueError:
            return None, 0, None

    @staticmethod
    def _is_tenant_allowed(request: Request, tenant: Optional[str]) -> bool:
        # SECURITY: a user id only means something inside its own tenant.
        app = request.environ.get("asok.app")
        if (getattr(app, "config", None) or {}).get("TENANT_SHARED_SESSIONS"):
            return True
        return tenant == get_tenant_key()

    @staticmethod
    def verify(request: Request, token: str) -> Optional[str]:
        """Verify a bearer token and return the associated user ID if valid and not expired."""
        payload = request._unsign(token)
        if not payload:
            return None
        user_id, exp, tenant = BearerToken._parse_payload(payload)
        if not user_id or not BearerToken._is_tenant_allowed(request, tenant):
            return None

        return None if BearerToken._is_expired(exp) else user_id

    @staticmethod
    def _is_expired(exp: int) -> bool:
        # exp == 0 means a permanent token (should be avoided in production)
        return 0 < exp <= int(time.time())
