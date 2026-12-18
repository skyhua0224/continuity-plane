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
    return {
        "uri": STATUS_PANEL_URI,
        "name": "Continuity Status Panel",
        "description": (
            "Questions waiting for the owner, work that may be stuck, running tasks "
            "with their latest progress, work finished today, and account quota."
        ),
        "mimeType": STATUS_PANEL_MIME_TYPE,
    }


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
                "_meta": {"ui": {"prefersBorder": False}},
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
