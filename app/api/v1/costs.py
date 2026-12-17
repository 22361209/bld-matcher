"""Machine adapters for catalog maintenance, cost ledgers and manual contracts."""

from flask import current_app

from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.factory import costing_writer, get_costing_service, parts_service
from app.platform.api_auth import api_actor_name, api_scope_required
from app.platform.api_errors import success_response
from app.platform.api_schemas import api_schema
from app.platform.idempotency import idempotency_required
from app.platform.openapi import OpenApiOperation, register_openapi_operation

from . import business_schemas as models
from .business_errors import business_blueprint
from .business_support import page_of, require_available, search_query

business_api = business_blueprint("costs_api")


def _inputs(payload: models.CostSheet):
    values = payload.model_dump(exclude={"version", "id"}, exclude_unset=True)
    current_app.extensions["costing_weights"].apply(values["items"])
    return values


@business_api.get("/api/v1/costs")
@api_scope_required(
    "costs:read",
)
def list_costs():
    require_available()
    query = search_query()
    return success_response(get_costing_service().list(q=query.q, page=query.page, summary_only=True))


@business_api.get("/api/v1/costs/<string:record_id>")
@api_scope_required(
    "costs:read",
)
def get_cost(record_id: str):
    require_available()
    return success_response(get_costing_service().get(record_id))


@business_api.get("/api/v1/costs/categories")
@api_scope_required(
    "costs:read",
)
def cost_categories():
    require_available()
    return success_response({"categories": list(get_costing_service().category_catalog().active.values())})


@business_api.post("/api/v1/costs/preview")
@api_scope_required("costs:read", "costs:write")
@idempotency_required(atomic=True)
@api_schema(models.SheetPreview)
def preview_cost(*, payload: models.SheetPreview, transaction):
    require_available()
    previous = {"id": payload.id, "version": payload.version} if payload.id else None
    return success_response(costing_writer(transaction).preview(_inputs(payload), previous=previous))


@business_api.post("/api/v1/costs")
@api_scope_required("costs:read", "costs:write")
@idempotency_required(atomic=True)
@api_schema(models.CostSheet)
def create_cost(*, payload: models.CostSheet, transaction):
    require_available()
    return success_response(
        costing_writer(transaction).create(
            _inputs(payload),
            actor=api_actor_name(),
            source="api",
        )
    )


@business_api.post("/api/v1/costs/<string:record_id>")
@api_scope_required("costs:read", "costs:write")
@idempotency_required(atomic=True)
@api_schema(models.CostEdit)
def update_cost(record_id: str, *, payload: models.CostEdit, transaction):
    require_available()
    return success_response(
        costing_writer(transaction).update(
            record_id,
            _inputs(payload),
            expected_version=payload.version,
            actor=api_actor_name(),
        )
    )


@business_api.post("/api/v1/costs/refresh/preview")
@api_scope_required("costs:read", "costs:write")
@idempotency_required(atomic=True)
@api_schema(models.RefreshPlan)
def preview_refresh(*, payload: models.RefreshPlan, transaction):
    require_available()
    return success_response(
        CostRefreshService(costing_writer(transaction)).preview(
            record_id=payload.id,
            version=payload.version,
        )
    )


@business_api.post("/api/v1/costs/refresh/confirm")
@api_scope_required("costs:read", "costs:write")
@idempotency_required(atomic=True)
@api_schema(models.RefreshConfirm)
def confirm_refresh(*, payload: models.RefreshConfirm, transaction):
    require_available()
    return success_response(
        CostRefreshService(costing_writer(transaction)).confirm(
            payload.token,
            actor=api_actor_name(),
            record_id=payload.id,
            version=payload.version,
        )
    )


@business_api.get("/api/v1/costs/parts")
@api_scope_required(
    "parts:read",
)
def list_parts():
    require_available()
    query = search_query()
    return success_response(parts_service().listing(query.q, "code", str(query.page), {}, options=False))


@business_api.get("/api/v1/costs/parts/<int:part_id>")
@api_scope_required(
    "parts:read",
)
def part_by_id(part_id: int):
    require_available()
    return success_response(parts_service().detail(part_id))


@business_api.get("/api/v1/costs/suppliers")
@api_scope_required(
    "suppliers:read",
)
def list_suppliers():
    require_available()
    query = search_query()
    rows = [row for row in parts_service().suppliers() if query.q.casefold() in row["name"].casefold()]
    return success_response(page_of(rows, query.page))


@business_api.get("/api/v1/costs/parts/supplier-choices")
@api_scope_required(
    "parts:read",
)
def supplier_choices():
    require_available()
    query = search_query()
    rows = [
        {"id": r["id"], "name": r["name"]}
        for r in parts_service().suppliers()
        if query.q.casefold() in r["name"].casefold()
    ]
    return success_response(page_of(rows, query.page))


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs",
        method="GET",
        operation_id="list_costs",
        response_model=models.PageResult,
        summary="查询完整成本列表",
        scopes=("costs:read",),
        query_model=models.Search,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/{record_id}",
        method="GET",
        operation_id="get_cost",
        response_model=models.SheetResult,
        summary="读取成本单及明细",
        scopes=("costs:read",),
        path_parameters=(("record_id", "string"),),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/categories",
        method="GET",
        operation_id="cost_categories",
        response_model=models.CategoryResult,
        summary="读取可用成本类别",
        scopes=("costs:read",),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/preview",
        method="POST",
        operation_id="preview_cost",
        response_model=models.TrialResult,
        summary="按成本规则试算",
        scopes=("costs:read", "costs:write"),
        request_model=models.SheetPreview,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs",
        method="POST",
        operation_id="create_cost",
        response_model=models.SheetResult,
        summary="新建成本单",
        scopes=("costs:read", "costs:write"),
        request_model=models.CostSheet,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/{record_id}",
        method="POST",
        operation_id="update_cost",
        response_model=models.SheetResult,
        summary="按版本修订成本单",
        scopes=("costs:read", "costs:write"),
        path_parameters=(("record_id", "string"),),
        request_model=models.CostEdit,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/refresh/preview",
        method="POST",
        operation_id="preview_refresh",
        response_model=models.RefreshResult,
        summary="预览更新成本来源",
        scopes=("costs:read", "costs:write"),
        request_model=models.RefreshPlan,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/refresh/confirm",
        method="POST",
        operation_id="confirm_refresh",
        response_model=models.RefreshResult,
        summary="确认更新成本来源",
        scopes=("costs:read", "costs:write"),
        request_model=models.RefreshConfirm,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/parts",
        method="GET",
        operation_id="list_parts",
        response_model=models.PageResult,
        summary="查询零件与采购价",
        scopes=("parts:read",),
        query_model=models.Search,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/parts/{part_id}",
        method="GET",
        operation_id="part_by_id",
        response_model=models.PartResult,
        summary="查看零件和历次报价",
        scopes=("parts:read",),
        path_parameters=(("part_id", "integer"),),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/suppliers",
        method="GET",
        operation_id="list_suppliers",
        response_model=models.PageResult,
        summary="查询成本供应商及联系方式",
        scopes=("suppliers:read",),
        query_model=models.Search,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/parts/supplier-choices",
        method="GET",
        operation_id="supplier_choices",
        response_model=models.PageResult,
        summary="选择供应商抬头",
        scopes=("parts:read",),
        query_model=models.Search,
    )
)
