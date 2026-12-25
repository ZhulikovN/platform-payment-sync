"""Тесты приёма оплат из кастомной платёжки (POST /webhook/sales-offer)."""

import hashlib
import hmac
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api.webhook_payment import get_payment_processor
from app.core.settings import settings
from app.main import app
from app.models.sales_offer_webhook import SalesOfferWebhook
from app.services.sales_offer_adapter import build_payment_webhook, parse_amo_lead_id

URL = "/webhook/sales-offer"


def make_payload(**overrides: Any) -> dict[str, Any]:
    """Пример вебхука платёжки (как прислал Амир), с возможностью переопределить поля."""
    payload: dict[str, Any] = {
        "course_order": {
            "id": 3039153,
            "amount": 2500,
            "created_at": "2026-12-02 13:44:08",
            "payment_type": "card",
            "course_order_items": [
                {
                    "cost": 2500,
                    "months": 1,
                    "number_lessons": 8,
                    "course": {
                        "id": 931,
                        "name": "Годовой 2к27 ЕГЭ 11 класс Стандарт",
                        "subject": {"name": "Английский язык", "project": "ЕГЭ"},
                    },
                }
            ],
            "sales_offer": {
                "id": "01a236ff-06f7-715c-b955-40ec4c845987",
                "amo_link": "https://egeland.amocrm.ru/leads/detail/40907795",
                "client_email": "garik_pogorelov@mail.ru",
                "client_first_name": "Игорь",
                "client_last_name": "Погорелов",
                "client_phone": "79111765893",
            },
        },
        "env": "production",
    }
    payload.update(overrides)
    return payload


def sign(body: bytes) -> str:
    """HMAC-SHA256 подпись тела, как это делает платформа."""
    return hmac.new(settings.WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()


def post(client: TestClient, payload: dict[str, Any], signature: str | None = None) -> Any:
    """Отправить вебхук с (по умолчанию верной) подписью."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-WEBHOOK-SECRET": signature if signature is not None else sign(body)}
    return client.post(URL, content=body, headers=headers)


@pytest.fixture
def processor() -> Iterator[MagicMock]:
    """Подменяем PaymentProcessor, чтобы не ходить в amoCRM."""
    mock = MagicMock()
    mock.process_payment = AsyncMock(
        return_value=MagicMock(status="success", message="ok", contact_id=1, lead_id=40907795, error=None)
    )
    app.dependency_overrides[get_payment_processor] = lambda: mock
    yield mock
    app.dependency_overrides.pop(get_payment_processor, None)


@pytest.fixture
def client() -> TestClient:
    """FastAPI TestClient."""
    return TestClient(app)


class TestParseAmoLeadId:
    """Разбор поля amo_link."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://egeland.amocrm.ru/leads/detail/40907795", 40907795),
            ("https://egeland.amocrm.ru/leads/detail/40907795?tab=1", 40907795),
            ("https://egeland.amocrm.ru/leads/detail/40907795/", 40907795),
            ("egeland.amocrm.ru/leads/detail/40907795", 40907795),
            ("https://egeland.amocrm.ru/leads/pipeline/4423755/detail/40907795", 40907795),
            ("40907795", 40907795),
            ("  41926355 ", 41926355),
            ("41900455\n", 41900455),
            ("сделка 13459654", 13459654),
            ("", None),
            ("   ", None),
            (None, None),
            ("нет ссылки", None),
            ("https://egeland.amocrm.ru/contacts/detail/123", None),
            ("41926355 и 41900455", None),
        ],
    )
    def test_parse(self, raw: str | None, expected: int | None) -> None:
        assert parse_amo_lead_id(raw) == expected


class TestAdapter:
    """Перевод вебхука платёжки в PaymentWebhook."""

    def test_build_payment_webhook(self) -> None:
        webhook = SalesOfferWebhook(**make_payload())
        payment = build_payment_webhook(webhook, 40907795)
        order = payment.course_order

        assert order.payment_id == "so_3039153"
        assert payment.crm_payment_id == "3039153"
        assert order.amo_payment_id == 40907795
        assert order.amount == 2500
        assert payment.total_cost == 2500
        assert order.status == "CONFIRMED"
        assert order.created_at == "2026-12-02 13:44:08"
        assert order.payment_method == "card"
        assert order.currency == "RUB"
        assert order.user.first_name == "Игорь"
        assert order.user.last_name == "Погорелов"
        assert order.user.phone == "79111765893"
        assert order.user.email == "garik_pogorelov@mail.ru"
        assert order.course_order_items[0].course.subject.name == "Английский язык"
        assert order.course_order_items[0].course.subject.project == "ЕГЭ"

    def test_no_sales_offer_and_no_amount(self) -> None:
        payload = make_payload()
        del payload["course_order"]["amount"]
        del payload["course_order"]["sales_offer"]

        payment = build_payment_webhook(SalesOfferWebhook(**payload), None)

        assert payment.course_order.amount == 2500
        assert payment.course_order.amo_payment_id is None
        assert payment.course_order.user.phone == ""

    def test_numbers_as_strings_and_floats(self) -> None:
        payload = make_payload()
        payload["course_order"]["id"] = "3039153"
        payload["course_order"]["amount"] = 2500.0
        payload["course_order"]["course_order_items"][0]["cost"] = 2500.0
        payload["course_order"]["sales_offer"]["amo_link"] = 40907795

        webhook = SalesOfferWebhook(**payload)

        assert webhook.course_order.id == "3039153"
        assert webhook.course_order.amount == 2500
        assert webhook.course_order.sales_offer is not None
        assert webhook.course_order.sales_offer.amo_link == "40907795"


class TestEndpoint:
    """Поведение endpoint."""

    def test_success_passes_lead_id_from_link(self, client: TestClient, processor: MagicMock) -> None:
        response = post(client, make_payload())

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"
        assert data["payment_id"] == "3039153"
        assert data["lead_id"] == 40907795

        processor.process_payment.assert_awaited_once()
        sent = processor.process_payment.await_args.args[0]
        assert sent.course_order.amo_payment_id == 40907795
        assert sent.course_order.payment_id == "so_3039153"

    def test_lead_id_when_amo_link_is_plain_id(self, client: TestClient, processor: MagicMock) -> None:
        payload = make_payload()
        payload["course_order"]["sales_offer"]["amo_link"] = "41926355"

        assert post(client, payload).status_code == 200

        assert processor.process_payment.await_args.args[0].course_order.amo_payment_id == 41926355

    def test_empty_amo_link_still_processed(self, client: TestClient, processor: MagicMock) -> None:
        payload = make_payload()
        payload["course_order"]["sales_offer"]["amo_link"] = None

        assert post(client, payload).status_code == 200

        assert processor.process_payment.await_args.args[0].course_order.amo_payment_id is None

    @pytest.mark.parametrize("env", ["local", "dev", "stage", "", "Local"])
    def test_other_envs_ignored(self, client: TestClient, processor: MagicMock, env: str) -> None:
        response = post(client, make_payload(env=env))

        assert response.status_code == 200
        assert response.json()["status"] == "ignored"
        processor.process_payment.assert_not_awaited()

    def test_missing_env_ignored(self, client: TestClient, processor: MagicMock) -> None:
        payload = make_payload()
        del payload["env"]

        assert post(client, payload).json()["status"] == "ignored"
        processor.process_payment.assert_not_awaited()

    def test_production_case_insensitive(self, client: TestClient, processor: MagicMock) -> None:
        assert post(client, make_payload(env="Production")).json()["status"] == "success"

    def test_duplicate_returns_200(self, client: TestClient, processor: MagicMock) -> None:
        processor.process_payment.return_value = MagicMock(status="duplicate", message="dup", error=None)

        response = post(client, make_payload())

        assert response.status_code == 200
        assert response.json()["status"] == "duplicate"

    def test_error_returns_500(self, client: TestClient, processor: MagicMock) -> None:
        processor.process_payment.return_value = MagicMock(status="error", message="boom", error="boom")

        assert post(client, make_payload()).status_code == 500

    def test_invalid_signature(self, client: TestClient, processor: MagicMock) -> None:
        response = post(client, make_payload(), signature="0" * 64)

        assert response.status_code == 401
        processor.process_payment.assert_not_awaited()

    def test_missing_signature(self, client: TestClient, processor: MagicMock) -> None:
        body = json.dumps(make_payload()).encode("utf-8")

        response = client.post(URL, content=body, headers={"Content-Type": "application/json"})

        assert response.status_code == 401
        processor.process_payment.assert_not_awaited()

    def test_invalid_json(self, client: TestClient, processor: MagicMock) -> None:
        body = b"{not json"

        response = client.post(URL, content=body, headers={"X-WEBHOOK-SECRET": sign(body)})

        assert response.status_code == 400

    def test_missing_required_fields(self, client: TestClient, processor: MagicMock) -> None:
        body = json.dumps({"env": "production"}).encode("utf-8")

        response = client.post(URL, content=body, headers={"X-WEBHOOK-SECRET": sign(body)})

        assert response.status_code == 400
        processor.process_payment.assert_not_awaited()


class TestProcessorIntegration:
    """Настоящий PaymentProcessor с подменённым клиентом amoCRM и временной базой."""

    def test_plain_id_in_lead_and_prefixed_dedup(self, tmp_path: Any) -> None:
        import asyncio

        from app.db.event_logger import EventLogger
        from app.services.payment_processor import PaymentProcessor

        client = MagicMock()
        client.get_lead_by_id = AsyncMock(
            return_value={"id": 40907795, "pipeline_id": 4423755, "status_id": 1, "_embedded": {"contacts": [{"id": 555}]}}
        )
        client.update_lead_fields = AsyncMock()
        client.add_lead_note = AsyncMock()
        client.create_task_for_contact_manager = AsyncMock(return_value=77)

        processor = PaymentProcessor(amocrm_client=client, event_logger=EventLogger(db_path=str(tmp_path / "t.sqlite")))
        webhook = SalesOfferWebhook(**make_payload())
        payment = build_payment_webhook(webhook, 40907795)

        first = asyncio.run(processor.process_payment(payment))
        second = asyncio.run(processor.process_payment(payment))

        assert first.status == "success"
        assert first.lead_id == 40907795
        assert client.update_lead_fields.await_args.kwargs["payment_id"] == "3039153"
        note_text = client.add_lead_note.await_args.args[1]
        assert "Payment ID: 3039153" in note_text
        assert "so_" not in note_text
        client.create_task_for_contact_manager.assert_awaited_once()
        assert second.status == "duplicate"
