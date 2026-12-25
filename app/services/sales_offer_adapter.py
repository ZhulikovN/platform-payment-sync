"""Перевод вебхука платёжки (sales-offers) в формат, который понимает PaymentProcessor."""

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.models.payment_webhook import PaymentWebhook
from app.models.sales_offer_webhook import SalesOfferWebhook

# Префикс только для внутренней защиты от дублей (payment_events), чтобы ID заказов платёжки не пересеклись
# с payment_id платформы. В сделку и примечание уходит ID заказа без префикса (поле crm_payment_id).
PAYMENT_ID_PREFIX = "so_"

_LEAD_URL_RE = re.compile(r"leads/(?:\w+/)*detail/(\d+)")
_LONG_NUMBER_RE = re.compile(r"\d{6,}")


def parse_amo_lead_id(raw: str | None) -> int | None:
    """
    Достать ID сделки из поля, которое менеджер заполняет вручную.

    Поддерживаются варианты:
    - ссылка: https://egeland.amocrm.ru/leads/detail/40907795 (в том числе с параметрами и #);
    - просто ID: 40907795 (с пробелами по краям тоже);
    - ID с лишним текстом: "сделка 40907795".

    Args:
        raw: Значение поля amo_link

    Returns:
        int | None: ID сделки или None, если достать не удалось
    """
    if not raw:
        return None

    text = raw.strip()
    if not text:
        return None

    if text.isdigit():
        return int(text)

    url_match = _LEAD_URL_RE.search(text)
    if url_match:
        return int(url_match.group(1))

    numbers = _LONG_NUMBER_RE.findall(text)
    if len(numbers) == 1:
        return int(numbers[0])

    return None


def build_payment_webhook(webhook: SalesOfferWebhook, lead_id: int | None) -> PaymentWebhook:
    """
    Собрать PaymentWebhook из вебхука платёжки.

    Платёжка не присылает статус, UTM, Telegram и класс ученика, поэтому они остаются пустыми.
    Дату оплаты берём из created_at (оплата проходит сразу после создания заказа).

    Args:
        webhook: Проверенные данные платёжки
        lead_id: ID сделки из amo_link (None, если менеджер не указал или ссылка не распознана)

    Returns:
        PaymentWebhook: Данные в формате, который обрабатывает PaymentProcessor
    """
    order = webhook.course_order
    offer = order.sales_offer

    items: list[dict[str, Any]] = [
        {
            "cost": item.cost,
            "number_lessons": item.number_lessons,
            "course": {
                "name": item.course.name,
                "subject": {"name": item.course.subject.name, "project": item.course.subject.project},
            },
        }
        for item in order.course_order_items
    ]

    amount = order.amount if order.amount is not None else sum(item.cost for item in order.course_order_items)

    created_at = order.created_at or datetime.now(tz=timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")

    payload: dict[str, Any] = {
        "course_order": {
            "status": "CONFIRMED",
            "amount": amount,
            "created_at": created_at,
            "updated_at": created_at,
            "payment_id": f"{PAYMENT_ID_PREFIX}{order.id}",
            "crm_payment_id": order.id,
            "payment_method": order.payment_type,
            "currency": "RUB",
            "amo_payment_id": lead_id,
            "course_order_items": items,
            "user": {
                "first_name": (offer.client_first_name if offer else None) or "",
                "last_name": (offer.client_last_name if offer else None) or "",
                "phone": (offer.client_phone if offer else None) or "",
                "email": (offer.client_email if offer else None) or "",
            },
            "utm": {},
        }
    }

    return PaymentWebhook(**payload)
