"""Preview and confirm changes to shared cost references."""

from flask import current_app, request

from app.modules.costing.factory import get_costing_service
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.tubes.factory import get_tube_cost_service
from app.platform.api_auth import api_actor_name, api_scope_required
from app.platform.api_errors import success_response
from app.platform.api_schemas import api_schema
from app.platform.idempotency import idempotency_required
from app.platform.openapi import OpenApiOperation, register_openapi_operation

from . import business_schemas as models
from .business_errors import business_blueprint
from .business_support import require_available

pricing_api = business_blueprint("pricing_api")


@pricing_api.get("/api/v1/costs/weights")
@api_scope_required("costs:read", "costs:write")
def weights():
    require_available()
    query = models.ReferenceQuery.model_validate(request.args.to_dict())
    candidates = current_app.extensions["costing_weights"].candidates(query.q)
    if candidates:
        get_costing_service().add_stamping_rates(candidates)
    return success_response({"candidates": candidates})


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/weights",
        method="GET",
        operation_id="costWeights",
        response_model=models.ReferenceResult,
        summary="按编码取冲压件候选重量及凭据",
        scopes=("costs:read", "costs:write"),
        query_model=models.ReferenceQuery,
    )
)


@pricing_api.get("/api/v1/costs/references")
@api_scope_required("costs:read", "costs:write")
def references():
    require_available()
    query = models.ReferenceQuery.model_validate(request.args.to_dict())
    return success_response({"candidates": get_costing_service().lookup_prices(query.q)})


@pricing_api.get("/api/v1/costs/material-prices")
@api_scope_required("costs:read", "materials:prices")
def material_prices():
    require_available()
    return success_response(MaterialPriceService(get_costing_service()).catalog())


@pricing_api.post("/api/v1/costs/material-prices/preview")
@api_scope_required("costs:read", "materials:prices")
@idempotency_required
@api_schema(models.GradePrice)
def preview_grade(*, payload: models.GradePrice):
    require_available()
    return success_response(MaterialPriceService(get_costing_service()).preview(payload.model_dump()))


@pricing_api.post("/api/v1/costs/material-prices/confirm")
@api_scope_required("costs:read", "materials:prices")
@idempotency_required(atomic=True)
@api_schema(models.GradeConfirm)
def confirm_grade(*, payload: models.GradeConfirm, transaction):
    require_available()
    return success_response(
        MaterialPriceService(get_costing_service()).apply(
            payload.model_dump(),
            payload.digest,
            actor=api_actor_name(),
            transaction=transaction,
        )
    )


@pricing_api.post("/api/v1/tube-costs/preview")
@api_scope_required("tubes:read", "tubes:write")
@idempotency_required
@api_schema(models.TubeRepricing)
def preview_tubes(*, payload: models.TubeRepricing):
    return success_response(get_tube_cost_service().preview(payload.q, payload.raw_price))


@pricing_api.post("/api/v1/tube-costs/confirm")
@api_scope_required("tubes:read", "tubes:write")
@idempotency_required(atomic=True)
@api_schema(models.TubeConfirm)
def confirm_tubes(*, payload: models.TubeConfirm, transaction):
    count = get_tube_cost_service().apply(
        payload.q, payload.raw_price, payload.digest, actor=api_actor_name(), transaction=transaction
    )
    return success_response({"updated": count})


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/references",
        method="GET",
        operation_id="costReferences",
        response_model=models.ReferenceResult,
        summary="查找零件、管件和组件价格来源",
        scopes=("costs:read", "costs:write"),
        query_model=models.ReferenceQuery,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/material-prices",
        method="GET",
        operation_id="gradeRates",
        response_model=models.RatesResult,
        summary="查看冲压材料单价及历史",
        scopes=("costs:read", "materials:prices"),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/material-prices/preview",
        method="POST",
        operation_id="previewGrade",
        response_model=models.GradeResult,
        summary="预览材料单价",
        scopes=("costs:read", "materials:prices"),
        request_model=models.GradePrice,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/material-prices/confirm",
        method="POST",
        operation_id="confirmGrade",
        response_model=models.GradeResult,
        summary="确认材料单价",
        scopes=("costs:read", "materials:prices"),
        request_model=models.GradeConfirm,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/tube-costs/preview",
        method="POST",
        operation_id="previewTubePrices",
        response_model=models.TubePreviewResult,
        summary="预览管材批量调价",
        scopes=("tubes:read", "tubes:write"),
        request_model=models.TubeRepricing,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/tube-costs/confirm",
        method="POST",
        operation_id="confirmTubePrices",
        response_model=models.TubeChangeResult,
        summary="确认管材批量调价",
        scopes=("tubes:read", "tubes:write"),
        request_model=models.TubeConfirm,
    )
)
