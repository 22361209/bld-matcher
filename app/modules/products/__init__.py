from __future__ import annotations

from werkzeug.routing import PathConverter

from .api import register as register_api
from .domain import catalog_price_text


class ProductCodeConverter(PathConverter):
    """Keep even a leading slash inside the BLD number instead of redirecting."""

    part_isolating = False
    regex = ".+?"

    def to_url(self, value: object) -> str:
        return super().to_url(value).replace("/", "%2F")


def register(app) -> None:
    app.jinja_env.filters["catalog_price"] = catalog_price_text
    register_api(app)


__all__ = ["ProductCodeConverter", "register"]
