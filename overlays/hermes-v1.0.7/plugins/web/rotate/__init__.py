"""Register OKEngine's opt-in web-search rotation provider (retires carried patch 08)."""

from __future__ import annotations

from plugins.web.rotate.provider import RotatingWebSearchProvider


def register(ctx) -> None:
    ctx.register_web_search_provider(RotatingWebSearchProvider())
