class AsokException(Exception):
    """Base class for all Asok-related exceptions."""

    pass


class RedirectException(AsokException):
    """Exception raised by request.redirect() to abort processing and send a redirect."""

    def __init__(self, url: str, status: int = 302):
        self.url: str = url
        self.status: int = status
        super().__init__(f"Redirecting to {url}")


class AbortException(AsokException):
    """Exception raised by request.abort() to stop execution with a specific HTTP status."""

    def __init__(self, status: int, message: str = None):
        self.status: int = status
        self.message: str = message
        super().__init__(message or f"HTTP {status}")


def redirect(url: str, status: int = 302) -> None:
    """Abort request execution and redirect to the specified URL.

    SECURITY: ``//host`` and ``/\\host`` look like paths of this site, but browsers
    read them as another one. They only come from a forged ``next`` parameter.
    """
    from .utils.security import is_safe_url

    if url.startswith(("/", "\\")) and not is_safe_url(url):
        raise ValueError(f"Potentially unsafe redirect blocked: {url!r}")
    raise RedirectException(url, status=status)


def abort(status: int = 404, message: str | None = None) -> None:
    """Abort request execution with an HTTP error code (e.g. 404, 403, 500)."""
    raise AbortException(status, message=message)


# --- Semantic HTTP Exceptions ---


class NotFoundError(AbortException):
    """Shortcut for 404 Not Found."""

    def __init__(self, message: str = "The requested resource was not found"):
        super().__init__(404, message)


class UnauthorizedError(AbortException):
    """Shortcut for 401 Unauthorized."""

    def __init__(
        self, message: str = "Authentication is required to access this resource"
    ):
        super().__init__(401, message)


class ForbiddenError(AbortException):
    """Shortcut for 403 Forbidden."""

    def __init__(
        self, message: str = "You do not have permission to access this resource"
    ):
        super().__init__(403, message)


# --- Logical & Domain Exceptions ---


class SecurityError(AsokException):
    """Raised for security-related issues (CSRF, tampered sessions, etc.)."""

    pass


class TemplateError(AsokException):
    """Raised when an error occurs during template compilation or rendering."""

    def __init__(
        self,
        message: str,
        template_name: str | None = None,
        line_no: int | None = None,
        source_code: str | None = None,
        compiled_code: str | None = None,
        original_exception: Exception | None = None,
    ):
        super().__init__(message)
        self.template_name = template_name
        self.line_no = line_no
        self.source_code = source_code
        self.compiled_code = compiled_code
        self.original_exception = original_exception


class ValidationError(AsokException):
    """Raised when data validation fails."""

    def __init__(self, message: str, errors: dict = None):
        self.errors = errors or {}
        super().__init__(message)


class MailError(AsokException):
    """Raised when an email fails to send."""

    pass


class RateLimitExceeded(AbortException):
    """Raised when a rate limit is exceeded."""

    def __init__(self, message: str = "Too Many Requests", retry_after: int = 60):
        self.retry_after = retry_after
        super().__init__(429, message)
