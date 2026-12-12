from __future__ import annotations

from .api import register as register_api
from .domain import catalog_price_text


def register(app) -> None:
    app.jinja_env.filters["catalog_price"] = catalog_price_text
    register_api(app)


__all__ = ["register"]
