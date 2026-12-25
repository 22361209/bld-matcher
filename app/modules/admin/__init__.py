from __future__ import annotations

from .api_keys_web import register as register_api_keys
from .auth_web import register as register_auth
from .web import register as register_admin


def register(app) -> None:
    register_auth(app)
    register_admin(app)
    register_api_keys(app)


__all__ = ["register"]
