"""Product-cost calculation, storage and main application composition."""


def register(app) -> None:
    from app.modules.materials.factory import get_material_service

    from .factory import get_costing_service, get_transfer_previews
    from .formatters import cost_time
    from .grid import format_cost_money
    from .material_price_web import material_prices
    from .parts_web import parts
    from .refresh_web import refresh_routes
    from .web import costing
    from .web_support import template_context
    from .weight_lookup import CostWeightLookup

    app.extensions["costing_service"] = get_costing_service()
    app.extensions["costing_weights"] = CostWeightLookup(app.secret_key, materials=get_material_service())
    app.extensions["costing_transfer_previews"] = get_transfer_previews(str(app.secret_key))
    app.context_processor(template_context)
    app.jinja_env.filters["cost_money"] = format_cost_money
    app.jinja_env.filters["cost_time"] = cost_time
    app.register_blueprint(costing)
    app.register_blueprint(refresh_routes)
    app.register_blueprint(material_prices)
    app.register_blueprint(parts)
