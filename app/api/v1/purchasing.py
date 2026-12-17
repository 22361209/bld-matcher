"""Machine adapters for catalog maintenance, cost ledgers and manual contracts."""

from app.modules.costing.factory import parts_service
from app.modules.tubes.factory import get_tube_cost_service
from app.platform.api_auth import api_actor_name, api_scope_required
from app.platform.api_errors import success_response
from app.platform.api_schemas import api_schema
from app.platform.idempotency import idempotency_required
from app.platform.openapi import OpenApiOperation, register_openapi_operation

from . import business_schemas as models
from .business_errors import business_blueprint
from .business_support import page_of, require_available, search_query

business_api = business_blueprint("purchasing_api")


@business_api.post("/api/v1/costs/parts")
@api_scope_required("parts:read", "parts:write")
@idempotency_required(atomic=True)
@api_schema(models.PartWrite)
def save_part(*, payload: models.PartWrite, transaction):
    require_available()
    saved = parts_service(transaction).save(
        payload.model_dump(exclude_unset=True, exclude_none=True), actor=api_actor_name()
    )
    return success_response({"saved": saved})


@business_api.post("/api/v1/costs/parts/categories")
@api_scope_required("parts:read", "parts:write")
@idempotency_required(atomic=True)
@api_schema(models.DirectoryWrite)
def save_category(*, payload: models.DirectoryWrite, transaction):
    require_available()
    saved = parts_service(transaction).save_category(
        payload.model_dump(exclude_unset=True, exclude_none=True), actor=api_actor_name()
    )
    return success_response({"saved": saved})


@business_api.post("/api/v1/costs/suppliers")
@api_scope_required("suppliers:read", "suppliers:write")
@idempotency_required(atomic=True)
@api_schema(models.SupplierWrite)
def save_supplier(*, payload: models.SupplierWrite, transaction):
    require_available()
    saved = parts_service(transaction).save_supplier(
        payload.model_dump(exclude_unset=True, exclude_none=True), actor=api_actor_name()
    )
    return success_response({"saved": saved})


@business_api.get("/api/v1/tube-costs")
@api_scope_required(
    "tubes:read",
)
def list_tube_costs():
    query = search_query()
    return success_response(page_of(get_tube_cost_service().list(query.q), query.page))


@business_api.get("/api/v1/tube-costs/<int:item_id>")
@api_scope_required(
    "tubes:read",
)
def get_tube_cost(item_id: int):
    return success_response(get_tube_cost_service().get(item_id))


@business_api.post("/api/v1/tube-costs/<int:item_id>")
@api_scope_required("tubes:read", "tubes:write")
@idempotency_required(atomic=True)
@api_schema(models.TubeWrite)
def update_tube_cost(item_id: int, *, payload: models.TubeWrite, transaction):
    return success_response(
        get_tube_cost_service().save(
            item_id,
            payload.model_dump(),
            actor=api_actor_name(),
            transaction=transaction,
        )
    )


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/parts",
        method="POST",
        operation_id="save_part",
        response_model=models.PartSaveResult,
        summary="新增或按版本维护零件和采购报价",
        scopes=("parts:read", "parts:write"),
        request_model=models.PartWrite,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/parts/categories",
        method="POST",
        operation_id="save_category",
        response_model=models.CategorySaveResult,
        summary="新增或按版本维护零件类别",
        scopes=("parts:read", "parts:write"),
        request_model=models.DirectoryWrite,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/costs/suppliers",
        method="POST",
        operation_id="save_supplier",
        response_model=models.SupplierSaveResult,
        summary="新增或按版本维护成本供应商",
        scopes=("suppliers:read", "suppliers:write"),
        request_model=models.SupplierWrite,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/tube-costs",
        method="GET",
        operation_id="list_tube_costs",
        response_model=models.PageResult,
        summary="查询管件成本",
        scopes=("tubes:read",),
        query_model=models.Search,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/tube-costs/{item_id}",
        method="GET",
        operation_id="get_tube_cost",
        response_model=models.TubeResult,
        summary="读取单个管件成本和版本",
        scopes=("tubes:read",),
        path_parameters=(("item_id", "integer"),),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/tube-costs/{item_id}",
        method="POST",
        operation_id="update_tube_cost",
        response_model=models.TubeResult,
        summary="按版本维护管件成本",
        scopes=("tubes:read", "tubes:write"),
        path_parameters=(("item_id", "integer"),),
        request_model=models.TubeWrite,
    )
)
