"""Webhook endpoint для приёма оплат из кастомной платёжки (admin.el-dev.ru/sales-offers)."""

import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.api.webhook_payment import get_payment_processor, verify_hmac_signature
from app.core.settings import settings
from app.models.sales_offer_webhook import SalesOfferWebhook
from app.services.payment_processor import PaymentProcessor
from app.services.sales_offer_adapter import build_payment_webhook, parse_amo_lead_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["webhook"])


def _allowed_envs() -> set[str]:
    """Получить список сред, оплаты из которых принимаем."""
    return {env.strip().lower() for env in settings.SALES_OFFER_ALLOWED_ENVS.split(",") if env.strip()}


@router.post("/sales-offer")
async def receive_sales_offer_webhook(
    request: Request,
    x_webhook_secret: str = Header(None, alias="X-WEBHOOK-SECRET", description="HMAC-SHA256 подпись тела запроса"),
    processor: PaymentProcessor = Depends(get_payment_processor),
) -> JSONResponse:
    """
    Принять оплату из кастомной платёжки и записать её в сделку amoCRM.

    Аутентификация такая же, как у /webhook/payment: HMAC-SHA256 подпись тела в заголовке X-WEBHOOK-SECRET.
    Сделка берётся из поля sales_offer.amo_link (ссылка или ID). Если поле пустое или не распознано,
    сделка ищется по телефону и email стандартной логикой.

    Args:
        request: FastAPI Request для получения сырого тела
        x_webhook_secret: HMAC-SHA256 подпись тела запроса (hex)
        processor: PaymentProcessor для обработки оплаты

    Returns:
        JSONResponse: Результат обработки

    Raises:
        HTTPException: 401 при неверной подписи, 400 при некорректных данных, 500 при ошибке обработки
    """
    body = await request.body()

    if not x_webhook_secret:
        logger.error("sales-offer: отсутствует заголовок X-WEBHOOK-SECRET")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing X-WEBHOOK-SECRET header")

    if not verify_hmac_signature(body, x_webhook_secret, settings.WEBHOOK_SECRET):
        logger.warning("sales-offer: неверная HMAC подпись")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid HMAC signature")

    try:
        webhook = SalesOfferWebhook(**json.loads(body.decode("utf-8")))
    except json.JSONDecodeError as e:
        logger.error("sales-offer: некорректный JSON: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid JSON: {e}") from e
    except Exception as e:
        logger.error("sales-offer: ошибка валидации: %s", e)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Validation error: {e}") from e

    order_id = webhook.course_order.id
    env = (webhook.env or "").strip().lower()

    if env not in _allowed_envs():
        logger.info("sales-offer: заказ %s проигнорирован, env=%r не входит в %s", order_id, webhook.env, _allowed_envs())
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ignored", "reason": f"env '{webhook.env}' is not accepted", "order_id": order_id},
        )

    offer = webhook.course_order.sales_offer
    raw_link = offer.amo_link if offer else None
    lead_id = parse_amo_lead_id(raw_link)

    if lead_id:
        logger.info("sales-offer: заказ %s, сделка из amo_link=%r -> %s", order_id, raw_link, lead_id)
    else:
        logger.warning("sales-offer: заказ %s, сделка из amo_link=%r не определена, ищем по телефону и email", order_id, raw_link)

    payment = build_payment_webhook(webhook, lead_id)
    result = await processor.process_payment(payment)
    logger.info("sales-offer: заказ %s обработан, status=%s", order_id, result.status)

    payment_id = payment.crm_payment_id

    if result.status == "success":
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "success",
                "message": result.message,
                "payment_id": payment_id,
                "contact_id": result.contact_id,
                "lead_id": result.lead_id,
            },
        )

    if result.status == "duplicate":
        # Для платёжки отвечаем 200: заказ уже записан, повторять отправку не нужно
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "duplicate", "message": result.message, "payment_id": payment_id},
        )

    if result.status in ("contact_not_found", "lead_not_found"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result.message)

    if result.status == "skipped":
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "skipped", "message": result.message, "payment_id": payment_id},
        )

    logger.error("sales-offer: ошибка обработки заказа %s: %s", order_id, result.error)
    raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=result.error or "Internal server error")
