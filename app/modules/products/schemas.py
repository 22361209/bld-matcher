from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, WithJsonSchema, field_validator

from app.platform.api_schemas import ExactMoneyRequest, StrictApiModel
from app.modules.exact_money import fraction

from .domain import MAX_CATALOG_PRICE


class ProductSearchQuery(StrictApiModel):
    q: str = ""
    bld: str = ""
    oe: str = ""
    series: str = ""
    model: str = ""
    status: Literal["active", "inactive", "all"] = "active"
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class ProductResponse(StrictApiModel):
    id: int
    bld_no: str
    series: str
    item: str
    oe_numbers: list[str]
    brand_numbers: list[str]
    models: str
    price_cny: float | None
    product_status: str
    active: bool
    updated_at: str


class ProductSearchData(StrictApiModel):
    products: list[ProductResponse]
    total: int
    limit: int
    offset: int


class ProductSearchEnvelope(StrictApiModel):
    api_version: str = "1"
    request_id: str
    data: ProductSearchData
    warnings: list[str] = Field(default_factory=list)


class ProductPriceUpdateRequest(ExactMoneyRequest):
    price_cny: Annotated[
        Decimal, WithJsonSchema({"type": "number", "minimum": 0, "maximum": MAX_CATALOG_PRICE}),
    ] = Field(ge=0, le=MAX_CATALOG_PRICE, allow_inf_nan=False)
    expected_updated_at: str = Field(min_length=1, max_length=64)

    @field_validator("price_cny")
    @classmethod
    def validate_price_precision(cls, value: Decimal) -> Decimal:
        fraction(value)  # Reject excessive exponents before writing a price.
        return value


class ProductPriceUpdateData(StrictApiModel):
    product: ProductResponse


class ProductPriceUpdateEnvelope(StrictApiModel):
    api_version: str = "1"
    request_id: str
    data: ProductPriceUpdateData
    warnings: list[str] = Field(default_factory=list)


class ProductRenameRequest(StrictApiModel):
    new_bld_no: str = Field(min_length=1, max_length=128)


class ProductRenameData(StrictApiModel):
    old_bld_no: str
    new_bld_no: str
    counts: dict[str, int]


class ProductRenameEnvelope(StrictApiModel):
    api_version: str = "1"
    request_id: str
    data: ProductRenameData
    warnings: list[str] = Field(default_factory=list)
