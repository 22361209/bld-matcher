from flask import request

from app.modules.costing.factory import get_costing_service
from app.modules.costing.local_cutover import pending
from app.platform.api_errors import ApiError

from . import business_schemas as models


def require_available():
    if pending(get_costing_service().db_path):
        raise ApiError("costs.pending", "请等待成本账本切换完成。", 503, retryable=True)


def search_query():
    return models.Search.model_validate(request.args.to_dict())


def page_of(rows, page):
    start = (page - 1) * 50
    return dict(total=len(rows), page=page, page_size=50, records=rows[start : start + 50])
