"""The in-chat owner panel as an MCP Apps (SEP-1865) ``ui://`` resource.

The page is one self-contained file. Its data comes from ``owner_panel``.
"""

from __future__ import annotations

import importlib.resources
from typing import Any

STATUS_PANEL_URI = "ui://continuity/status-panel.html"
STATUS_PANEL_MIME_TYPE = "text/html;profile=mcp-app"
MAX_HTML_BYTES = 64 * 1024


def resource_descriptor() -> dict[str, Any]:
    """Return the MCP ``resources/list`` entry for the panel."""
    value = {
        "uri": STATUS_PANEL_URI,
        "name": "Continuity Status Panel",
        "description": (
            "Questions waiting for the owner, work that may be stuck, running tasks "
            "with their latest progress, work finished today, and account quota."
        ),
        "mimeType": STATUS_PANEL_MIME_TYPE,
    }
    domains = _connect_domains()
    if domains:
        value["_meta"] = {"ui": {"csp": {"connectDomains": domains}}}
    return value


def _connect_domains() -> list[str]:
    from urllib.parse import urlsplit

    from . import owner_panel_live, web_server_info
    from .collaboration_registry import default_data_root

    try:
        url = web_server_info.current_url(default_data_root())
        parsed = urlsplit(url or "")
    except (OSError, ValueError):
        return []
    allowed_schemes = {"https"}
    if owner_panel_live.http_trial_enabled():
        allowed_schemes.add("http")
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        return []
    return [f"{parsed.scheme}://{parsed.netloc}"]


def load_panel_html() -> str:
    """Load the self-contained page packaged under web/."""
    resource = importlib.resources.files(__package__).joinpath("web", "status_panel.html")
    return resource.read_text(encoding="utf-8")


def read_resource(uri: str) -> dict[str, Any] | None:
    """Return the MCP ``resources/read`` payload for the panel URI, else None."""
    if uri != STATUS_PANEL_URI:
        return None
    return {
        "contents": [
            {
                "uri": STATUS_PANEL_URI,
                "mimeType": STATUS_PANEL_MIME_TYPE,
                "text": load_panel_html(),
                "_meta": {
                    "ui": {
                        "prefersBorder": False,
                        "csp": {"connectDomains": _connect_domains()},
                    }
                },
            }
        ]
    }


__all__ = [
    "MAX_HTML_BYTES",
    "STATUS_PANEL_MIME_TYPE",
    "STATUS_PANEL_URI",
    "load_panel_html",
    "read_resource",
    "resource_descriptor",
]
