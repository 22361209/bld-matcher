from __future__ import annotations

from flask import Blueprint, jsonify

from app.platform.api_auth import api_scope_required
from app.platform.api_errors import register_api_error_handlers, success_response
from app.platform.api_schemas import OpenApiDocument, PlatformInfoEnvelope
from app.platform.openapi import OpenApiOperation, build_openapi_document, register_openapi_operation


api_v1 = Blueprint("api_v1", __name__)
register_api_error_handlers(api_v1)


@api_v1.get("/api/v1")
@api_scope_required("api:read")
def api_index():
    return success_response(
        {
            "name": "bld-matcher",
            "api_version": "1",
            "capabilities": [
                "principal",
                "scopes",
                "request-id",
                "stable-errors",
                "idempotency",
                "openapi",
                "products",
                "inquiries",
                "artifacts",
                "quotes",
                "customers",
                "product-packaging",
                "product-options",
                "catalog-codes",
                "costs",
                "parts",
                "suppliers",
                "tube-costs",
                "contracts",
                "inquiry-files",
            ],
        }
    )


@api_v1.get("/api/v1/openapi.json")
@api_scope_required("api:read")
def openapi_document():
    return jsonify(build_openapi_document())


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1",
        method="GET",
        operation_id="getApiIndex",
        summary="Read API capabilities",
        scopes=("api:read",),
        response_model=PlatformInfoEnvelope,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/openapi.json",
        method="GET",
        operation_id="getOpenApiDocument",
        summary="Read the OpenAPI document",
        scopes=("api:read",),
        response_model=OpenApiDocument,
    )
)


def register(app) -> None:
    from .artifacts import register as register_artifacts
    from .docs import register as register_docs
    from .business import business_api
    from .costs import business_api as costs_api
    from .pricing import pricing_api
    from .purchasing import business_api as purchasing_api

    app.register_blueprint(api_v1)
    register_artifacts(app)
    register_docs(app)
    app.register_blueprint(business_api)
    app.register_blueprint(costs_api)
    app.register_blueprint(purchasing_api)
    app.register_blueprint(pricing_api)
