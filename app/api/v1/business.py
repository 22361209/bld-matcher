"""Machine adapters for catalog maintenance, cost ledgers and manual contracts."""

from werkzeug.datastructures import MultiDict

from app.config import OUTPUT_DIR
from app.modules.contracts.factory import get_contract_service
from app.modules.products.factory import get_product_service
from app.platform.api_auth import api_actor_name, api_scope_required, current_api_principal
from app.platform.api_errors import success_response
from app.platform.api_schemas import api_schema
from app.platform.artifacts import artifact_store
from app.platform.idempotency import idempotency_required
from app.platform.openapi import OpenApiOperation, register_openapi_operation
from app.platform.record_revision import record_revision

from . import business_schemas as models
from .business_errors import business_blueprint

business_api = business_blueprint("business_api")


@business_api.get("/api/v1/products/<int:product_id>/packaging")
@api_scope_required(
    "packaging:read",
)
def read_packaging(product_id: int):
    return success_response(get_product_service().packaging(product_id))


@business_api.post("/api/v1/products/<int:product_id>/packaging")
@api_scope_required("packaging:read", "packaging:write")
@idempotency_required(atomic=True, with_files=True)
@api_schema(models.PackagingWrite)
def write_packaging(product_id: int, *, payload: models.PackagingWrite, transaction, on_rollback, on_commit):
    on_commit.callback(get_product_service().invalidate_catalog)
    return success_response(
        get_product_service().packaging(
            product_id,
            revision=payload.revision,
            changes=payload.fields.model_dump(exclude_unset=True),
            transaction=transaction,
            actor=api_actor_name(),
        )
    )


@business_api.get("/api/v1/products/<int:product_id>/codes")
@api_scope_required(
    "products:read",
)
def read_codes(product_id: int):
    product = get_product_service().get(product_id)
    return success_response(
        dict(
            bld_no=product.bld_no,
            revision=record_revision(product.web_payload()),
            oe=product.oe_no_1,
            brand_code=product.oe_no_2,
        )
    )


@business_api.post("/api/v1/products/codes")
@api_scope_required("products:read", "codes:append")
@idempotency_required(atomic=True, with_files=True)
@api_schema(models.AppendCode)
def append_code(*, payload: models.AppendCode, transaction, on_rollback, on_commit):
    on_commit.callback(get_product_service().invalidate_catalog)
    added = get_product_service().append_catalog_code(
        payload.bld_no,
        payload.code,
        payload.kind,
        payload.revision,
        actor=api_actor_name(),
        transaction=transaction,
    )
    return success_response({"appended": added})


@business_api.get("/api/v1/product-options")
@api_scope_required(
    "options:read",
)
def read_options():
    return success_response(get_product_service().option_data(managing=True))


@business_api.post("/api/v1/product-options")
@api_scope_required("options:read", "options:write")
@idempotency_required(atomic=True, with_files=True)
@api_schema(models.OptionBatch)
def save_options(*, payload: models.OptionBatch, transaction, on_rollback, on_commit):
    on_commit.callback(get_product_service().invalidate_catalog)
    return success_response(
        get_product_service().save_bilingual_options(
            payload.kind,
            payload.revision,
            [row.model_dump() for row in payload.rows],
            payload.deleted_ids,
            actor=api_actor_name(),
            transaction=transaction,
        )
    )


@business_api.post("/api/v1/contracts/generate")
@api_scope_required("contracts:generate", "contracts:issue")
@idempotency_required(atomic=True, with_files=True)
@api_schema(models.ManualContract)
def generate_contract(*, payload: models.ManualContract, transaction, on_rollback, on_commit):
    principal = current_api_principal()
    assert principal is not None
    form = MultiDict(payload.model_dump(exclude={"items", "kind"}, exclude_unset=True))
    for item in payload.items:
        for key, value in item.model_dump().items():
            form.add(key + "[]", value)
    path = get_contract_service().generate(
        payload.kind,
        form,
        output_root=OUTPUT_DIR,
        actor=api_actor_name(),
        transaction=transaction,
        on_rollback=on_rollback,
    )
    artifact = artifact_store().register(path, owner_id=principal.subject, transaction=transaction)
    return success_response({"artifact": artifact.api_payload()})


register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/products/{product_id}/packaging",
        method="GET",
        operation_id="read_packaging",
        response_model=models.PackagingResult,
        summary="查看重量与包装",
        scopes=("packaging:read",),
        path_parameters=(("product_id", "integer"),),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/products/{product_id}/packaging",
        method="POST",
        operation_id="write_packaging",
        response_model=models.PackagingResult,
        summary="仅更新提交的包装字段，空字符串清除",
        scopes=("packaging:read", "packaging:write"),
        path_parameters=(("product_id", "integer"),),
        request_model=models.PackagingWrite,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/products/{product_id}/codes",
        method="GET",
        operation_id="read_codes",
        response_model=models.CodesResult,
        summary="读取原号及追加版本",
        scopes=("products:read",),
        path_parameters=(("product_id", "integer"),),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/products/codes",
        method="POST",
        operation_id="append_code",
        response_model=models.AppendResult,
        summary="向启用产品追加一个号码",
        scopes=("products:read", "codes:append"),
        request_model=models.AppendCode,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/product-options",
        method="GET",
        operation_id="read_options",
        response_model=models.OptionsResult,
        summary="查看双语选项、引用和译名冲突",
        scopes=("options:read",),
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/product-options",
        method="POST",
        operation_id="save_options",
        response_model=models.OptionsResult,
        summary="按类别提交完整未合并列表和删除清单",
        scopes=("options:read", "options:write"),
        request_model=models.OptionBatch,
    )
)
register_openapi_operation(
    OpenApiOperation(
        path="/api/v1/contracts/generate",
        method="POST",
        operation_id="generate_contract",
        response_model=models.ContractResult,
        summary="生成手工采购或销售合同 PDF",
        scopes=("contracts:generate", "contracts:issue"),
        request_model=models.ManualContract,
    )
)
