from __future__ import annotations

import logging

from flask import current_app, request
from itsdangerous import BadData, URLSafeTimedSerializer

from app.modules.products.factory import get_product_service
from app.modules.products.inquiry_prices import PricePreviewConflict
from app.security import actor_name, permission_required


logger = logging.getLogger(__name__)


def register(app) -> None:
    @app.post("/match/catalog-price")
    @permission_required("generate_match")
    @permission_required("edit_customer_prices")
    @permission_required("edit_catalog_prices")
    def inquiry_catalog_price():
        secret = current_app.secret_key
        if not secret:
            return {"error": "目录改价服务未配置。"}, 503
        signer = URLSafeTimedSerializer(secret, salt="inquiry-price-v1")
        actor = actor_name()
        service = get_product_service()
        try:
            if request.form.get("action") == "preview":
                preview = service.preview_inquiry_prices(
                    request.form.get("bld_no", ""), request.form.get("price", ""),
                )
                return {**preview, "token": signer.dumps([actor, preview])}
            if request.form.get("action") != "confirm" or request.form.get("paired") not in {"0", "1"}:
                return {"error": "请先核对并确认目录价格。"}, 400
            owner, preview = signer.loads(request.form.get("token", ""), max_age=600)
            if actor != owner:
                return {"error": "请用当前账号重新核对价格。"}, 403
            models = service.confirm_inquiry_prices(preview, paired=request.form["paired"] == "1", actor=actor)
            return {"models": models, "price": preview["price"]}
        except BadData:
            return {"error": "确认信息无效或已过期，请重新核对价格。"}, 400
        except PricePreviewConflict as exc:
            return {"error": str(exc)}, 409
        except ValueError as exc:
            return {"error": str(exc)}, 400
        except Exception:
            logger.exception("Inquiry price operation failed")
            return {"error": "无法更新目录，请核对目录价格后重试。"}, 500
