"""Machine adapters for catalog maintenance, cost ledgers and manual contracts."""

from flask import Blueprint

from app.modules.costing.domain import CostingConflict, CostingNotFound
from app.modules.products.service import ProductNotFoundError
from app.platform.api_errors import ApiError, error_response, register_api_error_handlers
from app.platform.record_revision import EditConflict


def business_blueprint(name):
    business_api = Blueprint(name, __name__)
    register_api_error_handlers(business_api)

    @business_api.errorhandler(OverflowError)
    def numeric_overflow(exc):
        return error_response(ApiError("request.invalid", "数值超出有效范围。", 422))

    @business_api.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @business_api.errorhandler(EditConflict)
    @business_api.errorhandler(CostingConflict)
    def conflict(exc):
        details = {"similar": exc.similar} if hasattr(exc, "similar") else {}
        return error_response(ApiError("business.conflict", str(exc), 409, details))

    @business_api.errorhandler(CostingNotFound)
    @business_api.errorhandler(ProductNotFoundError)
    def missing(exc):
        return error_response(ApiError("business.not_found", str(exc), 404))

    @business_api.errorhandler(ValueError)
    def invalid(exc):
        return error_response(ApiError("business.invalid", str(exc), 422))

    return business_api
