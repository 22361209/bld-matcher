"""Read decimal literals before a web framework can convert their digits to floats."""
from decimal import Decimal, InvalidOperation
import json
from typing import Any


def money_json(request: Any) -> Any:
    if not request.is_json:
        return None
    try:
        return json.loads(request.get_data(cache=True), parse_float=Decimal)
    except (ValueError, InvalidOperation, RecursionError):
        return None
