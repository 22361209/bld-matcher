from __future__ import annotations

from app.modules.inquiry import alias_web, download_web, match_web, price_web


def register(app) -> None:
    """Register inquiry previews, price confirmations, exports and alias maintenance."""
    match_web.register(app)
    price_web.register(app)
    download_web.register(app)
    alias_web.register(app)
