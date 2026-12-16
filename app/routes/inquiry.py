from __future__ import annotations

from app.modules.inquiry import download_web, match_web, price_web


def register(app) -> None:
    """Register inquiry previews, price confirmations, and exports."""
    match_web.register(app)
    price_web.register(app)
    download_web.register(app)
