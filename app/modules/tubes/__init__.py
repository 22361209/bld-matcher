from __future__ import annotations


def register(app) -> None:
    from .cost_web import tube_costs
    from .web import register as register_web

    register_web(app)
    app.register_blueprint(tube_costs)


__all__ = ["register"]
