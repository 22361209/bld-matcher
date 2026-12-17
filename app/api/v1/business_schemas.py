"""Opt-in catalog, costing and document operations."""

from typing import Annotated, Generic, Literal, Self, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.modules.inquiry.schemas import ArtifactResponse
from app.platform.api_schemas import ExactMoneyRequest, StrictApiModel

Identifier = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
Revision = Annotated[str, Field(min_length=1, max_length=128)]
Amount = Annotated[str, Field(max_length=80, description="十进制字符串，避免客户端浮点转换")]


class Search(StrictApiModel):
    q: str = Field(default="", max_length=240)
    page: int = Field(default=1, ge=1, le=1000000)


class PackagingFields(StrictApiModel):
    product_net_weight: str = ""
    carton_gross_weight: str = ""
    carton_quantity: str = ""
    carton_dimensions: str = ""
    inner_bag_dimensions: str = ""
    piece_volume: str = ""


class PackagingWrite(StrictApiModel):
    revision: Revision
    fields: PackagingFields


class AppendCode(StrictApiModel):
    bld_no: str = Field(min_length=1, max_length=128)
    revision: Revision
    kind: Literal["oe", "brand_code"]
    code: str = Field(min_length=1, max_length=240)


class OptionEdit(StrictApiModel):
    id: Identifier | None
    en: str
    zh: str
    active: StrictBool
    merged_into: Identifier | None = None
    confirm_translation: StrictBool = False


class OptionBatch(StrictApiModel):
    kind: Literal["brand", "item", "product_status"]
    revision: Revision
    rows: list[OptionEdit]
    deleted_ids: list[Identifier] = Field(default_factory=list)


class VersionedEntry(StrictApiModel):
    id: Identifier | None = None
    version: Identifier | None = None

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        if (self.id is None) != (self.version is None):
            raise ValueError("修改须同时提供 id 和 version。")
        return self


class DirectoryWrite(VersionedEntry):
    name: str = Field(min_length=1, max_length=200)
    confirmed_similar: list[str] | None = None


class SupplierWrite(DirectoryWrite):
    contact: str = ""
    phone: str = ""
    email: str = ""


class PurchasePrice(StrictApiModel):
    supplier_id: Identifier
    unit_price: Amount
    effective_date: str = ""


class PartWrite(VersionedEntry):
    code: str
    name: str
    category: str = ""
    category_id: Identifier | None = None
    spec: str = ""
    material: str = ""
    finish: str = ""
    weight_g: Amount = ""
    supplier_id: Identifier | None = None
    price: PurchasePrice | None = None


class TubeWrite(StrictApiModel):
    revision: Revision
    material_attribute: Literal["外购", "委外加工"]
    purchase_price: Amount = ""
    raw_price: Amount = ""
    processing_fee: Amount = ""


class CostLine(StrictApiModel):
    """Only editable inputs cross the boundary. Stored evidence is resolved by the service."""

    id: str = ""
    category: str = ""
    category_key: str = ""
    category_version: Identifier | None = None
    name: str = ""
    estimate_mode: str = ""
    estimate_amount: Amount | None = None
    estimate_scrap_expected: StrictBool = False
    grade_choice: str | None = None
    product_code: str = ""
    material_attribute: str = ""
    spec: str = ""
    units_per_box: Amount | None = None
    grade_price_action: Literal["selected"] | None = None
    supplier: str = ""
    remark: str = ""
    mode: Literal["fixed", "estimate", "unit", "weight", "package", "adjustment", "freight"] = "fixed"
    amount: Amount | None = None
    unit_price: Amount | None = None
    auto_grade_price: StrictBool = False
    quantity: Amount | None = None
    weight: Amount | None = None
    processing_fee: Amount | None = None
    length: Amount | None = None
    width: Amount | None = None
    height: Amount | None = None
    strap_rate: Amount | None = None
    review_note: str = ""
    weight_choice: str | None = None
    scrap_expected: StrictBool = False
    cost_source: dict | None = None
    part_price_mode: Literal["manual", "selected"] | None = None
    picked_price_fraction: str | None = None
    copy_price_from: dict | None = None
    confirm_component_use: StrictBool = False


class CostSheet(ExactMoneyRequest):
    code: str
    kind: Literal["arm", "ball", "bushing"] = "arm"
    name: str = ""
    brand: str = ""
    models: str = ""
    remark: str = ""
    scrap_unit_price: Amount | None = None
    scrap_credit_override: Amount | None = None
    suggested_tax_price_override: Amount | None = None
    scrap_mode: Literal["auto"] = "auto"
    credit_required: StrictBool = True
    items: list[CostLine] = Field(max_length=500, description="完整成本明细，类别、模式、来源和金额按成本单规则校验")


class SheetPreview(CostSheet):
    id: Revision | None = None
    version: Identifier | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if (self.id is None) != (self.version is None):
            raise ValueError("试算已有单据须同时提供 id 和 version。")
        return self


class CostEdit(CostSheet):
    version: Identifier


class RefreshPlan(StrictApiModel):
    scope: Literal["all", "sheet"]
    id: Revision | None = None
    version: Identifier | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if (self.id is not None, self.version is not None) != (self.scope == "sheet",) * 2:
            raise ValueError("单张更新须提供 id 和 version，全部更新不得指定单张。")
        return self


class RefreshConfirm(RefreshPlan):
    token: Revision


class ContractItem(StrictApiModel):
    product_code: str = Field(min_length=1, max_length=128)
    product_name: str = ""
    models: str = ""
    oe_no: str = ""
    customer_code: str = ""
    quantity: Amount
    unit_price: Amount
    delivery_date: str = ""
    item_note: str = ""


class ManualContract(StrictApiModel):
    kind: Literal["sales", "purchase"]
    contract_no: str = Field(min_length=1, max_length=100)
    contract_date: str = ""
    customer_name: str = ""
    supplier_name: str = ""
    currency: Literal["CNY", "USD", "EUR"] = "CNY"
    delivery_address: str = ""
    payment_terms: str = ""
    price_note: str = ""
    quality_terms: str = ""
    items: list[ContractItem] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_party(self) -> Self:
        if self.kind == "purchase" and (not self.supplier_name or self.customer_name or self.currency != "CNY"):
            raise ValueError("采购合同须指定供应商，币种为 CNY。")
        if self.kind == "sales" and (not self.customer_name or self.supplier_name):
            raise ValueError("销售合同须指定客户。")
        return self


class TubeRepricing(StrictApiModel):
    q: str = Field(max_length=240)
    raw_price: Amount


class TubeConfirm(TubeRepricing):
    digest: Revision


class GradePrice(StrictApiModel):
    grade: str
    price: Amount


class GradeConfirm(GradePrice):
    digest: Revision


class ReferenceQuery(StrictApiModel):
    q: str = Field(min_length=1, max_length=120)


T = TypeVar("T")


class BusinessResult(StrictApiModel, Generic[T]):
    api_version: str = "1"
    request_id: str
    data: T
    warnings: list[str] = Field(default_factory=list)


class BusinessRecord(BaseModel):
    """Core fields are stable. Domain-specific details may grow compatibly."""

    model_config = ConfigDict(extra="allow")


class PackagingData(StrictApiModel):
    bld_no: str
    fields: PackagingFields
    revision: str


class CatalogCodes(StrictApiModel):
    bld_no: str
    revision: str
    oe: str
    brand_code: str


class CodeChange(StrictApiModel):
    appended: bool


class OptionList(StrictApiModel):
    rows: list[dict]
    revision: str


class RecordPage(BusinessRecord):
    records: list[dict]
    page: int
    page_size: int
    total: int


class SheetData(BusinessRecord):
    code: str
    kind: str
    items: list[dict]


class SavedSheet(SheetData):
    id: str
    version: int


class CostPlan(BusinessRecord):
    token: str
    total: int
    updated_models: int
    updated_rows: int
    details: list[dict]
    blocked: list[dict]


class PartData(BusinessRecord):
    id: int
    version: int
    code: str
    name: str
    prices: list[dict]


class TubeData(BusinessRecord):
    id: int
    code: str
    revision: str
    unit_price: str


class GradePlan(BusinessRecord):
    grade: str
    price: str
    digest: str
    changed: bool


class MaterialDirectory(StrictApiModel):
    grades: list[str]
    rates: dict[str, str]
    history: list[dict]


class TubePlan(StrictApiModel):
    rows: list[dict]
    raw_price: str
    digest: str


class ContractData(StrictApiModel):
    artifact: ArtifactResponse


class CategoryData(StrictApiModel):
    categories: list[dict]


class ReferenceData(StrictApiModel):
    candidates: list[dict]


class SupplierSaveData(StrictApiModel):
    saved: dict


class PartSaveData(StrictApiModel):
    saved: PartData


class CategorySaveData(StrictApiModel):
    saved: str


class TubeChangeData(StrictApiModel):
    updated: int


class PackagingResult(BusinessResult[PackagingData]):
    pass


class CodesResult(BusinessResult[CatalogCodes]):
    pass


class AppendResult(BusinessResult[CodeChange]):
    pass


class OptionsResult(BusinessResult[OptionList]):
    pass


class ContractResult(BusinessResult[ContractData]):
    pass


class PageResult(BusinessResult[RecordPage]):
    pass


class SheetResult(BusinessResult[SavedSheet]):
    pass


class TrialResult(BusinessResult[SheetData]):
    pass


class RefreshResult(BusinessResult[CostPlan]):
    pass


class PartResult(BusinessResult[PartData]):
    pass


class TubeResult(BusinessResult[TubeData]):
    pass


class GradeResult(BusinessResult[GradePlan]):
    pass


class RatesResult(BusinessResult[MaterialDirectory]):
    pass


class TubePreviewResult(BusinessResult[TubePlan]):
    pass


class CategoryResult(BusinessResult[CategoryData]):
    pass


class ReferenceResult(BusinessResult[ReferenceData]):
    pass


class SupplierSaveResult(BusinessResult[SupplierSaveData]):
    pass


class PartSaveResult(BusinessResult[PartSaveData]):
    pass


class CategorySaveResult(BusinessResult[CategorySaveData]):
    pass


class TubeChangeResult(BusinessResult[TubeChangeData]):
    pass
