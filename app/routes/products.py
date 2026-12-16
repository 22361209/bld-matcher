from __future__ import annotations

from app.modules.products import catalog_codes_web, catalog_web, media_web, options_web, records_web, visibility_web


def register(app) -> None:
    for module in (catalog_web, catalog_codes_web, media_web, options_web, records_web, visibility_web):
        module.register(app)
