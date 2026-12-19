from __future__ import annotations

import logging
from typing import Any, Callable

from ..templates import SafeString

logger = logging.getLogger("asok.admin")


class WidgetMixin:
    """Mixin for widgets registration and rendering on Asok Admin."""

    def add_widget(
        self,
        title: str,
        render: Callable[[Any], str | dict[str, str]],
        size: str = "medium",
        permission: str | None = None,
    ) -> None:
        """Register a custom dashboard widget.

        - title: display title
        - render: callable(request) -> str (HTML body) or dict
            {"html": str, "footer": str}
        - size: 'small' | 'medium' | 'large' (CSS hint)
        - permission: optional 'slug.verb' string; widget hidden if user lacks it
        """
        self._widgets.append(
            {
                "title": title,
                "render": render,
                "size": size,
                "permission": permission,
            }
        )

    def widget(
        self, title: str, size: str = "medium", permission: str | None = None
    ) -> Callable[[Callable], Callable]:
        """Decorator form: @admin.widget("Title")"""

        def deco(fn: Callable) -> Callable:
            self.add_widget(title, fn, size=size, permission=permission)
            return fn

        return deco

    def _should_skip_widget(self, request: Any, permission: str | None) -> bool:
        if not permission:
            return False
        try:
            slug, verb = permission.split(".", 1)
        except ValueError:
            return True
        return not self._can(request, slug, verb)

    def _run_widget(self, request: Any, w: dict) -> dict:
        try:
            result = w["render"](request)
        except Exception:
            # The message may hold user data: it goes to the log, not to the page.
            logger.exception("Admin widget %r failed", w["title"])
            result = '<div class="muted">Widget error</div>'
        if isinstance(result, dict):
            html = result.get("html", "")
            footer = result.get("footer", "")
        else:
            html = str(result or "")
            footer = ""
        return {
            "title": w["title"],
            "size": w["size"],
            "html": SafeString(html),
            "footer": SafeString(footer),
        }

    def _render_widgets(self, request: Any) -> list[dict[str, Any]]:
        """Run each registered widget; skip ones the user can't see or that error."""
        out = []
        for w in self._widgets:
            if self._should_skip_widget(request, w["permission"]):
                continue
            out.append(self._run_widget(request, w))
        return out
