from __future__ import annotations

from functools import lru_cache

from app.config import DB_PATH
from app.database import connect

from .infrastructure import ContractCustomerReader, QuoteCustomerReader
from .service import CustomerService


def _active_owner(username: str, expected_id: str | None) -> bool:
    from app.modules.admin.factory import get_admin_service

    users, _ = get_admin_service().users()
    return any(
        user["username"] == username and user["active"] and (expected_id is None or str(user["id"]) == expected_id)
        for user in users
    )


@lru_cache(maxsize=1)
def get_customer_service() -> CustomerService:
    def connection_factory():
        return connect(DB_PATH)

    return CustomerService(
        connection_factory,
        QuoteCustomerReader(),
        _active_owner,
        ContractCustomerReader(),
    )
