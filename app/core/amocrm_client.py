"""Клиент для работы с AmoCRM API."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.amocrm_mappings import (
    ALLOWED_PIPELINES,
    EXCLUDED_STATUSES,
    normalize_phone,
)
from app.core.settings import settings

logger = logging.getLogger(__name__)


class _AsyncRateLimiter:
    """
    Простой in-process лимитер запросов на основе минимального интервала.

    Гарантирует, что между последовательными вызовами acquire() пройдёт
    не менее 1/max_per_second секунд. Lock обеспечивает корректность
    при конкурентных корутинах.
    """

    def __init__(self, max_per_second: float) -> None:
        self._interval = 1.0 / max_per_second
        self._lock = asyncio.Lock()
        self._last_call: float = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = self._interval - (now - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()


# Лимит 3 req/sec — один экземпляр на всё приложение
_amo_limiter = _AsyncRateLimiter(max_per_second=3.0)


class AmoCRMClient:
    """Клиент для взаимодействия с AmoCRM API."""

    def __init__(self) -> None:
        """Инициализация клиента AmoCRM."""
        self.base_url = settings.AMO_BASE_URL
        self.access_token = settings.AMO_ACCESS_TOKEN
        self.headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

    async def _make_request(
        self, method: str, endpoint: str, data: dict[str, Any] | list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """
        Выполнить HTTP запрос к AmoCRM API с retry механизмом.

        Args:
            method: HTTP метод (GET, POST, PATCH)
            endpoint: Endpoint API (например, /api/v4/contacts)
            data: Данные для отправки (для POST/PATCH)

        Returns:
            Ответ от API в виде dict

        Raises:
            httpx.HTTPError: При ошибке API
        """
        url = f"{self.base_url}{endpoint}"

        logger.info(f"AmoCRM API request: {method} {url}")
        if data and method in ["POST", "PATCH"]:
            logger.debug(f"Request data: {data}")

        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(settings.RETRY_MAX_ATTEMPTS),
            wait=wait_exponential(multiplier=1, min=settings.RETRY_WAIT_MIN, max=settings.RETRY_WAIT_MAX),
            retry=retry_if_exception(lambda e: (
                isinstance(e, httpx.RequestError) or
                (isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500)
            )),
        ):
            with attempt:
                try:
                    # Проактивный лимит: не более 3 req/sec
                    await _amo_limiter.acquire()

                    async with httpx.AsyncClient(timeout=30.0) as client:
                        if method == "GET":
                            response = await client.get(url, headers=self.headers, params=data)  # type: ignore
                        elif method == "POST":
                            response = await client.post(url, headers=self.headers, json=data)
                        elif method == "PATCH":
                            response = await client.patch(url, headers=self.headers, json=data)
                        else:
                            raise ValueError(f"Unsupported HTTP method: {method}")

                        if response.status_code == 429:
                            try:
                                retry_after = float(response.headers.get("Retry-After", "60"))
                            except (ValueError, TypeError):
                                retry_after = 60.0
                            logger.warning(
                                "AmoCRM rate limit (429): sleeping %.1fs before retry",
                                retry_after,
                            )
                            await asyncio.sleep(retry_after)
                            response.raise_for_status()  # tenacity повторит попытку

                        response.raise_for_status()

                        logger.info(f"AmoCRM API response: {response.status_code}")

                        return response.json() if response.text else {}

                except httpx.HTTPError as e:
                    logger.error(f"AmoCRM API error: {e}")
                    if isinstance(e, httpx.HTTPStatusError):
                        resp = e.response
                        logger.error(f"Status code: {resp.status_code}")
                        logger.error(f"Response text: {resp.text}")

                    raise

        return {}

    async def find_contact_by_custom_field(self, value: str) -> dict[str, Any] | None:
        """
        Найти контакт по кастомному полю через filter[query].

        Args:
            field_id: ID кастомного поля (используется для логирования)
            value: Значение для поиска

        Returns:
            Данные контакта или None если не найден
        """
        logger.info(f"Searching contact by custom value {value} using filter[query]")

        try:
            response = await self._make_request(
                "GET",
                "/api/v4/contacts",
                data={
                    "query": value,
                    "limit": 50,
                },
            )

            contacts = response.get("_embedded", {}).get("contacts", [])

            if not contacts:
                logger.info(f"Contact not found by value: {value}")
                return None

            logger.info(f"Found {len(contacts)} contacts by query={value}")

            if len(contacts) > 1:
                logger.warning(f"Found {len(contacts)} contacts, taking the first one")

            contact = contacts[0]
            logger.info(f"Found contact: {contact['id']}")
            return contact  # type: ignore

        except Exception as e:
            logger.error(f"Error finding contact by custom field: {e}")
            return None

    async def find_contact_by_phone(self, phone: str) -> dict[str, Any] | None:
        """
        Найти контакт по телефону.

        Args:
            phone: Номер телефона

        Returns:
            Данные контакта или None если не найден
        """
        normalized_phone = normalize_phone(phone)
        logger.info(f"Searching contact by phone: {phone} (normalized: {normalized_phone})")

        try:
            response = await self._make_request(
                "GET",
                "/api/v4/contacts",
                data={"query": normalized_phone},
            )

            contacts = response.get("_embedded", {}).get("contacts", [])

            if not contacts:
                logger.info("Contact not found by phone")
                return None

            if len(contacts) > 1:
                logger.warning(f"Found {len(contacts)} contacts by phone, taking the first one")

            contact = contacts[0]
            logger.info(f"Found contact by phone: {contact['id']}")
            return contact  # type: ignore

        except Exception as e:
            logger.error(f"Error finding contact by phone: {e}")
            return None

    async def find_contact_by_email(self, email: str) -> dict[str, Any] | None:
        """
        Найти контакт по email.

        Args:
            email: Email адрес

        Returns:
            Данные контакта или None если не найден
        """
        logger.info(f"Searching contact by email: {email}")

        try:
            response = await self._make_request(
                "GET",
                "/api/v4/contacts",
                data={"query": email},
            )

            contacts = response.get("_embedded", {}).get("contacts", [])

            if not contacts:
                logger.info("Contact not found by email")
                return None

            if len(contacts) > 1:
                logger.warning(f"Found {len(contacts)} contacts by email, taking the first one")

            contact = contacts[0]
            logger.info(f"Found contact by email: {contact['id']}")
            return contact  # type: ignore

        except Exception as e:
            logger.error(f"Error finding contact by email: {e}")
            return None

    async def find_contact(self, tg_id: str | None, phone: str | None, email: str | None) -> dict[str, Any] | None:
        """
        Найти контакт по приоритетам: tg_id -> phone -> email.

        Args:
            tg_id: Telegram ID
            phone: Номер телефона
            email: Email адрес

        Returns:
            Данные контакта или None если не найден
        """
        logger.info(f"Finding contact: tg_id={tg_id}, phone={phone}, email={email}")

        if tg_id:
            contact = await self.find_contact_by_custom_field(tg_id)
            if contact:
                return contact

        if phone:
            contact = await self.find_contact_by_phone(phone)
            if contact:
                return contact

        if email:
            contact = await self.find_contact_by_email(email)
            if contact:
                return contact

        logger.info("Contact not found by any criteria")
        return None

    async def find_active_lead(
        self,
        contact_id: int,
        telegram_id: str | None = None,
        phone: str | None = None,
        email: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Найти активную сделку для контакта.

        Сначала пытается найти через filter[query] по telegram_id, телефону или email,
        затем фильтрует по contact_id для проверки совпадения.

        Args:
            contact_id: ID контакта
            telegram_id: Telegram ID для поиска (приоритет 1)
            phone: Телефон для поиска (приоритет 2)
            email: Email для поиска (приоритет 3)

        Returns:
            Данные сделки или None если не найдена
        """
        logger.info(f"Searching active lead for contact {contact_id}, telegram_id={telegram_id}, phone={phone}, email={email}")

        try:
            leads = []

            if telegram_id:
                logger.info(f"Searching leads by telegram_id: {telegram_id}")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": telegram_id,
                            "limit": 50,
                        },
                    )
                    telegram_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(telegram_leads)} leads by telegram_id")
                    leads.extend(telegram_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by telegram_id: {e}")

            if phone:
                normalized_phone = normalize_phone(phone)
                logger.info(f"Searching leads by phone: {phone} (normalized: {normalized_phone})")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": normalized_phone,
                            "limit": 50,
                        },
                    )
                    phone_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(phone_leads)} leads by phone")
                    leads.extend(phone_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by phone: {e}")

            if email:
                logger.info(f"Searching leads by email: {email}")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": email,
                            "limit": 50,
                        },
                    )
                    email_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(email_leads)} leads by email")
                    leads.extend(email_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by email: {e}")

            if not leads:
                logger.info("No leads found by telegram_id, phone or email")
                return None

            unique_leads = {lead["id"]: lead for lead in leads}.values()
            leads = list(unique_leads)
            logger.info(f"Total unique leads found: {len(leads)}")

            verified_leads = []
            for lead in leads:
                lead_id = lead.get("id")
                try:
                    lead_with_contacts = await self._make_request("GET", f"/api/v4/leads/{lead_id}", data={"with": "contacts"})

                    embedded_contacts = lead_with_contacts.get("_embedded", {}).get("contacts", [])
                    contact_ids = [c.get("id") for c in embedded_contacts]

                    if contact_id in contact_ids:
                        logger.info(f"Lead {lead_id} verified: contains contact {contact_id}")
                        verified_leads.append(lead)
                    else:
                        logger.info(f"Lead {lead_id} skipped: contact {contact_id} not found (contacts: {contact_ids})")

                except Exception as e:
                    logger.warning(f"Error verifying lead {lead_id}: {e}")
                    continue

            if not verified_leads:
                logger.info("No leads matched contact_id after verification")
                return None

            logger.info(f"Verified leads: {len(verified_leads)}")

            found_pipelines = {lead.get("pipeline_id") for lead in verified_leads}
            logger.info(f"Found leads in pipelines: {found_pipelines}")

            active_leads = [
                lead
                for lead in verified_leads
                if not lead.get("is_deleted", False)
                and lead.get("pipeline_id") in ALLOWED_PIPELINES
                and lead.get("status_id") not in EXCLUDED_STATUSES
                and lead.get("updated_at", 0) > 0
            ]

            filtered_out = [lead for lead in verified_leads if lead.get("pipeline_id") not in ALLOWED_PIPELINES]
            if filtered_out:
                filtered_pipelines = {lead.get("pipeline_id") for lead in filtered_out}
                logger.info(f"Filtered out {len(filtered_out)} leads from non-target pipelines: {filtered_pipelines}")

            logger.info(f"Active leads after pipeline and status filtering: {len(active_leads)}")

            if not active_leads:
                logger.info("No active leads found after filtering")
                return None

            active_lead = max(active_leads, key=lambda x: x.get("updated_at", 0))

            logger.info(
                f"Selected active lead: ID={active_lead['id']}, "
                f"Pipeline={active_lead.get('pipeline_id')}, "
                f"Status={active_lead.get('status_id')}, "
                f"Updated_at={active_lead.get('updated_at')}"
            )
            return active_lead  # type: ignore

        except Exception as e:
            logger.error(f"Error finding active lead: {e}")
            return None

    async def create_contact(
        self,
        name: str,
        phone: str | None = None,
        email: str | None = None,
        tg_id: str | None = None,
        tg_username: str | None = None,
    ) -> int:
        """
        Создать новый контакт в AmoCRM.

        Args:
            name: Имя контакта
            phone: Телефон
            email: Email
            tg_id: Telegram ID
            tg_username: Telegram username

        Returns:
            ID созданного контакта
        """
        logger.info(f"Creating contact: {name}")

        contact_data: dict[str, Any] = {
            "name": name,
            "custom_fields_values": [],
        }

        if phone:
            normalized_phone = normalize_phone(phone)
            logger.info(f"Normalizing phone: {phone} → {normalized_phone}")
            contact_data["custom_fields_values"].append(
                {"field_code": "PHONE", "values": [{"value": normalized_phone, "enum_code": "WORK"}]}
            )

        if email:
            contact_data["custom_fields_values"].append(
                {"field_code": "EMAIL", "values": [{"value": email, "enum_code": "WORK"}]}
            )

        if tg_id:
            contact_data["custom_fields_values"].append(
                {"field_id": settings.AMO_CONTACT_FIELD_TG_ID, "values": [{"value": tg_id}]}
            )

        if tg_username:
            contact_data["custom_fields_values"].append(
                {"field_id": settings.AMO_CONTACT_FIELD_TG_USERNAME, "values": [{"value": tg_username}]}
            )

        try:
            response = await self._make_request("POST", "/api/v4/contacts", data=[contact_data])

            contact_id: int = response["_embedded"]["contacts"][0]["id"]
            logger.info(f"Contact created: {contact_id}")
            return contact_id

        except Exception as e:
            logger.error(f"Error creating contact: {e}")
            raise

    async def update_contact_fields(
        self,
        contact_id: int,
        tg_id: str | None = None,
        tg_username: str | None = None,
        email: str | None = None,
    ) -> None:
        """
        Обновить кастомные поля контакта (идемпотентно - только пустые поля).

        Args:
            contact_id: ID контакта
            tg_id: Telegram ID (обновить только если пусто)
            tg_username: Telegram username (обновить только если пусто)
            email: Email (обновить только если пусто)
        """
        logger.info(f"Updating contact {contact_id} fields")

        try:
            response = await self._make_request("GET", f"/api/v4/contacts/{contact_id}", data={"with": "contacts"})
            current_fields = response.get("custom_fields_values", [])

            current_tg_id = None
            current_tg_username = None
            current_email = None

            for field in current_fields:
                if field["field_id"] == settings.AMO_CONTACT_FIELD_TG_ID:
                    current_tg_id = field["values"][0]["value"] if field["values"] else None
                elif field["field_id"] == settings.AMO_CONTACT_FIELD_TG_USERNAME:
                    current_tg_username = field["values"][0]["value"] if field["values"] else None
                elif field.get("field_code") == "EMAIL":
                    current_email = field["values"][0]["value"] if field["values"] else None

            update_data: dict[str, Any] = {"custom_fields_values": []}

            if tg_id and not current_tg_id:
                logger.info(f"Updating tg_id: {tg_id}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_CONTACT_FIELD_TG_ID, "values": [{"value": tg_id}]}
                )

            if tg_username and not current_tg_username:
                logger.info(f"Updating tg_username: {tg_username}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_CONTACT_FIELD_TG_USERNAME, "values": [{"value": tg_username}]}
                )

            if email and not current_email:
                logger.info(f"Updating email: {email}")
                update_data["custom_fields_values"].append(
                    {"field_code": "EMAIL", "values": [{"value": email, "enum_code": "WORK"}]}
                )

            if update_data["custom_fields_values"]:
                await self._make_request("PATCH", f"/api/v4/contacts/{contact_id}", data=update_data)
                logger.info(f"Contact {contact_id} fields updated")
            else:
                logger.info(f"Contact {contact_id} fields are already filled, skipping update")

        except Exception as e:
            logger.error(f"Error updating contact fields: {e}")
            raise

    async def update_contact(
        self,
        contact_id: int,
        name: str | None = None,
        phone: str | None = None,
        email: str | None = None,
        tg_id: str | None = None,
        tg_username: str | None = None,
    ) -> None:
        """
        Полное обновление контакта (имя, телефон, email, telegram).

        Args:
            contact_id: ID контакта
            name: Имя контакта
            phone: Телефон
            email: Email
            tg_id: Telegram ID
            tg_username: Telegram username (без @)
        """
        logger.info(f"Updating contact {contact_id}")

        contact_data: dict[str, Any] = {"id": contact_id}
        custom_fields: list[dict[str, Any]] = []

        if name:
            contact_data["name"] = name

        if phone:
            custom_fields.append({"field_code": "PHONE", "values": [{"value": phone, "enum_code": "WORK"}]})

        if email:
            custom_fields.append({"field_code": "EMAIL", "values": [{"value": email, "enum_code": "WORK"}]})

        if tg_id:
            custom_fields.append({"field_id": settings.AMO_CONTACT_FIELD_TG_ID, "values": [{"value": tg_id}]})

        if tg_username:
            custom_fields.append({"field_id": settings.AMO_CONTACT_FIELD_TG_USERNAME, "values": [{"value": tg_username}]})

        if custom_fields:
            contact_data["custom_fields_values"] = custom_fields

        try:
            logger.debug(f"Contact update data: {contact_data}")
            await self._make_request("PATCH", "/api/v4/contacts", data=[contact_data])
            logger.info(f"Contact {contact_id} updated successfully")

        except Exception as e:
            logger.error(f"Error updating contact: {e}")
            raise

    async def create_lead(
        self,
        name: str,
        contact_id: int,
        price: int = 0,
        pipeline_id: int | None = None,
        status_id: int | None = None,
        utm_source: str | None = None,
        utm_medium: str | None = None,
        utm_campaign: str | None = None,
        utm_content: str | None = None,
        utm_term: str | None = None,
        ym_uid: str | None = None,
        domain: str | None = None,
        user_class: int | None = None,
        is_parent: bool | None = None,
        promo_code: str | None = None,
        traffic_source: str | None = None,
    ) -> int:
        """
        Создать новую сделку в AmoCRM с UTM параметрами.

        Args:
            name: Название сделки
            contact_id: ID контакта
            price: Бюджет сделки
            pipeline_id: ID воронки (если не указан - используется AMO_PIPELINE_ID из настроек)
            status_id: ID этапа (если не указан - используется AMO_DEFAULT_STATUS_ID из настроек)
            utm_source: UTM source
            utm_medium: UTM medium
            utm_campaign: UTM campaign
            utm_content: UTM content
            utm_term: UTM term
            ym_uid: Yandex Metrika UID

        Returns:
            ID созданной сделки
        """
        target_pipeline_id = pipeline_id if pipeline_id is not None else settings.AMO_PIPELINE_ID
        target_status_id = status_id if status_id is not None else settings.AMO_DEFAULT_STATUS_ID

        logger.info(f"Creating lead: {name} for contact {contact_id}")
        logger.info(f"  Pipeline: {target_pipeline_id}, Status: {target_status_id}")

        lead_data: dict[str, Any] = {
            "name": name,
            "price": price,
            "pipeline_id": target_pipeline_id,
            "status_id": target_status_id,
            "_embedded": {
                "contacts": [{"id": contact_id}],
                "tags": [{"id": settings.TAG_PLATFORM_PAYMENT_SYNC}],
            },
            "custom_fields_values": [],
        }

        if utm_source:
            logger.info(f"Adding UTM source: {utm_source}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_UTM_SOURCE, "values": [{"value": utm_source}]}
            )

        if utm_medium:
            logger.info(f"Adding UTM medium: {utm_medium}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_UTM_MEDIUM, "values": [{"value": utm_medium}]}
            )

        if utm_campaign:
            logger.info(f"Adding UTM campaign: {utm_campaign}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_UTM_CAMPAIGN, "values": [{"value": utm_campaign}]}
            )

        if utm_content:
            logger.info(f"Adding UTM content: {utm_content}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_UTM_CONTENT, "values": [{"value": utm_content}]}
            )

        if utm_term:
            logger.info(f"Adding UTM term: {utm_term}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_UTM_TERM, "values": [{"value": utm_term}]}
            )

        if traffic_source:
            logger.info(f"Adding traffic source: {traffic_source}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_TRAFFIC_SOURCE, "values": [{"value": traffic_source}]}
            )

        if ym_uid:
            logger.info(f"Adding Yandex Metrika UID: {ym_uid}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_YM_UID, "values": [{"value": ym_uid}]}
            )

        if domain:
            logger.info(f"Adding referrer (domain): {domain}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_REFERRER, "values": [{"value": domain}]}
            )

        if user_class is not None:
            # Новое поле 806496 - textarea (записываем просто текст: "7", "8", "9", "10", "11")
            logger.info(f"Adding class: {user_class}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_CLASS, "values": [{"value": str(user_class)}]}
            )

        if is_parent is not None:
            role_enum_id = settings.AMO_LEAD_FIELD_ROLE_PARENT if is_parent else settings.AMO_LEAD_FIELD_ROLE_STUDENT
            role_name = "Родитель" if is_parent else "Ученик"
            logger.info(f"Adding role: {role_name} (is_parent={is_parent})")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_ROLE, "values": [{"enum_id": role_enum_id}]}
            )

        if promo_code:
            promo_code_str = str(promo_code)
            logger.info(f"Adding promo code: {promo_code_str}")
            lead_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_PROMO_CODE, "values": [{"value": promo_code_str}]}
            )

        try:
            response = await self._make_request("POST", "/api/v4/leads", data=[lead_data])

            lead_id: int = response["_embedded"]["leads"][0]["id"]
            logger.info(f"Lead created: {lead_id}")
            return lead_id

        except Exception as e:
            logger.error(f"Error creating lead: {e}")
            raise

    async def get_lead_by_id(self, lead_id: int) -> dict[str, Any] | None:
        """
        Получить сделку по ID.

        Args:
            lead_id: ID сделки

        Returns:
            Данные сделки или None если не найдена
        """
        logger.info(f"Getting lead by ID: {lead_id}")

        try:
            response = await self._make_request("GET", f"/api/v4/leads/{lead_id}", data={"with": "contacts"})
            
            # Проверяем что ответ содержит данные сделки
            if not response or "id" not in response:
                logger.warning(f"Lead {lead_id} not found (empty response)")
                return None
            
            logger.info(f"Lead {lead_id} found")
            return response

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.warning(f"Lead {lead_id} not found")
                return None
            raise
        except Exception as e:
            logger.error(f"Error getting lead: {e}")
            raise

    async def update_lead_fields(
        self,
        lead_id: int,
        subjects: list[int] | None = None,
        direction: int | None = None,
        course_type: int | None = None,  # Новое: тип курса (Standart/PRO)
        last_payment_amount: int | None = None,
        payment_status: str | None = None,
        last_payment_date: str | None = None,
        payment_id: str | None = None,
        status_id: int | None = None,
        total_paid: int | None = None,
        utm_source: str | None = None,
        utm_medium: str | None = None,
        utm_campaign: str | None = None,
        utm_content: str | None = None,
        utm_term: str | None = None,
        ym_uid: str | None = None,
        domain: str | None = None,
        purchased_subjects_count: int | None = None,
        user_class: int | None = None,
        grade_class_text: str | None = None,
        is_parent: bool | None = None,
        promo_code: str | None = None,
        traffic_source: str | None = None,
    ) -> None:
        """
        Обновить кастомные поля сделки и бюджет одним запросом.

        Args:
            lead_id: ID сделки
            subjects: Список enum_id предметов (для мультисписка)
            direction: enum_id направления курса (ЕГЭ/ОГЭ)
            course_type: enum_id типа курса (Standart/PRO)
            grade_class_text: текст класса ("10"/"11") для поля 806496 (textarea),
                определённый из названия курса (напр. "Погоня"). Используется только как
                fallback, если user_class не пришёл от платформы (None) —
                user_class как более авторитетный источник всегда в
                приоритете, чтобы не отправлять в одном запросе два разных
                значения для одного field_id.
            last_payment_amount: Сумма последней оплаты
            payment_status: Статус оплаты
            last_payment_date: Дата последней оплаты
            payment_id: Payment ID
            status_id: ID этапа для перевода сделки (если None - не менять)
            total_paid: Общий оплаченный итог (сумма всех курсов в текущей оплате, записывается в "Бюджет")
            utm_source: UTM source
            utm_medium: UTM medium
            utm_campaign: UTM campaign
            utm_content: UTM content
            utm_term: UTM term
            ym_uid: Yandex Metrika UID
        """
        logger.info(f"Updating lead {lead_id} fields" + (f" and budget ({total_paid})" if total_paid else ""))

        try:
            # AmoCRM изредка возвращает 404 сразу после создания сделки (eventual consistency).
            # Делаем до 3 попыток с паузой 1 сек — этого достаточно чтобы лид проиндексировался.
            _get_response: dict[str, Any] | None = None
            for _attempt in range(1, 4):
                try:
                    _get_response = await self._make_request("GET", f"/api/v4/leads/{lead_id}")
                    break
                except httpx.HTTPStatusError as _e:
                    if _e.response.status_code == 404 and _attempt < 3:
                        logger.warning(
                            "Lead %s not found (attempt %s/3), retrying in 1s...",
                            lead_id,
                            _attempt,
                        )
                        await asyncio.sleep(1.0)
                    else:
                        if _e.response.status_code == 404:
                            logger.error(
                                "Lead %s not found после 3 попыток — сделка недоступна в AmoCRM, "
                                "поля не обновлены. Оплата залогирована как error.",
                                lead_id,
                            )
                        raise
            response = _get_response  # type: ignore[assignment]
            current_fields = response.get("custom_fields_values") or []

            current_purchase_count = 0

            for field in current_fields:
                if field["field_id"] == settings.AMO_LEAD_FIELD_PURCHASE_COUNT:
                    current_purchase_count = int(field["values"][0]["value"]) if field["values"] else 0

            update_data: dict[str, Any] = {"custom_fields_values": []}

            if subjects:
                logger.info(f"Updating subjects: {subjects}")
                values = [{"enum_id": enum_id} for enum_id in subjects]
                update_data["custom_fields_values"].append({"field_id": settings.AMO_LEAD_FIELD_SUBJECTS, "values": values})

            if direction:
                logger.info(f"Updating direction: {direction}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_DIRECTION, "values": [{"enum_id": direction}]}
                )

            if course_type:
                logger.info(f"Updating course type: {course_type}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_COURSE_TYPE, "values": [{"enum_id": course_type}]}
                )

            # ВРЕМЕННО ОТКЛЮЧЕНО: field_id 812547 не существует в воронке
            # if last_payment_amount is not None:
            #     logger.info(f"Updating last payment amount: {last_payment_amount}")
            #     update_data["custom_fields_values"].append(
            #         {"field_id": settings.AMO_LEAD_FIELD_LAST_PAYMENT_AMOUNT, "values": [{"value": int(last_payment_amount)}]}
            #     )

            subjects_to_add = purchased_subjects_count if purchased_subjects_count else 1
            new_purchase_count = current_purchase_count + subjects_to_add
            logger.info(f"Updating purchase count: {current_purchase_count} + {subjects_to_add} = {new_purchase_count}")

            # Новое поле 813727 - numeric (записываем просто число)
            update_data["custom_fields_values"].append(
                {"field_id": settings.AMO_LEAD_FIELD_PURCHASE_COUNT, "values": [{"value": new_purchase_count}]}
            )

            # ВРЕМЕННО ОТКЛЮЧЕНО: field_id 812549 не существует в воронке
            # if payment_status:
            #     logger.info(f"Updating payment status: {payment_status}")
            #     status_mapping = {"CONFIRMED": 1, "PENDING": 0, "FAILED": 2, "CANCELLED": 3}
            #     status_value = status_mapping.get(payment_status, 0)
            #     update_data["custom_fields_values"].append(
            #         {"field_id": settings.AMO_LEAD_FIELD_PAYMENT_STATUS, "values": [{"value": status_value}]}
            #     )

            # ВРЕМЕННО ОТКЛЮЧЕНО: field_id 812555 не существует в воронке
            # if last_payment_date:
            #     logger.info(f"Updating last payment date: {last_payment_date}")
            #     try:
            #         if isinstance(last_payment_date, str):
            #             dt = datetime.strptime(last_payment_date, "%Y-%m-%d %H:%M:%S")
            #             timestamp = int(dt.timestamp())
            #         else:
            #             timestamp = int(last_payment_date)
            #         update_data["custom_fields_values"].append(
            #             {"field_id": settings.AMO_LEAD_FIELD_LAST_PAYMENT_DATE, "values": [{"value": timestamp}]}
            #         )
            #     except Exception as e:
            #         logger.warning(f"Failed to convert date to timestamp: {e}")

            if payment_id:
                logger.info(f"Updating payment ID: {payment_id}")
                try:
                    payment_id_numeric = int(payment_id)
                    logger.info(f"Payment ID: '{payment_id}' → {payment_id_numeric}")
                    update_data["custom_fields_values"].append(
                        {"field_id": settings.AMO_LEAD_FIELD_PAYMENT_ID, "values": [{"value": payment_id_numeric}]}
                    )
                except ValueError:
                    logger.warning(f"Payment ID '{payment_id}' is not a number, skipping")

            # UTM метки
            if utm_source:
                logger.info(f"Updating UTM source: {utm_source}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_UTM_SOURCE, "values": [{"value": utm_source}]}
                )

            if utm_medium:
                logger.info(f"Updating UTM medium: {utm_medium}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_UTM_MEDIUM, "values": [{"value": utm_medium}]}
                )

            if utm_campaign:
                logger.info(f"Updating UTM campaign: {utm_campaign}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_UTM_CAMPAIGN, "values": [{"value": utm_campaign}]}
                )

            if utm_content:
                logger.info(f"Updating UTM content: {utm_content}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_UTM_CONTENT, "values": [{"value": utm_content}]}
                )

            if utm_term:
                logger.info(f"Updating UTM term: {utm_term}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_UTM_TERM, "values": [{"value": utm_term}]}
                )

            if traffic_source:
                logger.info(f"Updating traffic source: {traffic_source}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_TRAFFIC_SOURCE, "values": [{"value": traffic_source}]}
                )

            if ym_uid:
                logger.info(f"Updating Yandex Metrika UID: {ym_uid}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_YM_UID, "values": [{"value": ym_uid}]}
                )

            if domain:
                logger.info(f"Updating referrer (domain): {domain}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_REFERRER, "values": [{"value": domain}]}
                )

            if user_class is not None:
                # Новое поле 806496 - textarea (записываем просто текст: "7", "8", "9", "10", "11")
                logger.info(f"Updating class: {user_class}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_CLASS, "values": [{"value": str(user_class)}]}
                )
            elif grade_class_text is not None:
                # Fallback: user_class не пришёл от платформы, но класс можно
                # однозначно определить из названия купленного курса (напр.
                # "Погоня 2к27 ЕГЭ 10 класс"). Поле 806496 — textarea,
                # поэтому отправляем текст "10"/"11", а не enum_id.
                logger.info(f"Updating class via text (fallback from course name): {grade_class_text}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_CLASS, "values": [{"value": grade_class_text}]}
                )

            if is_parent is not None:
                role_enum_id = settings.AMO_LEAD_FIELD_ROLE_PARENT if is_parent else settings.AMO_LEAD_FIELD_ROLE_STUDENT
                role_name = "Родитель" if is_parent else "Ученик"
                logger.info(f"Updating role: {role_name} (is_parent={is_parent})")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_ROLE, "values": [{"enum_id": role_enum_id}]}
                )

            if promo_code:
                promo_code_str = str(promo_code)
                logger.info(f"Updating promo code: {promo_code_str}")
                update_data["custom_fields_values"].append(
                    {"field_id": settings.AMO_LEAD_FIELD_PROMO_CODE, "values": [{"value": promo_code_str}]}
                )

            if status_id is not None:
                logger.info(f"Updating lead status to: {status_id}")
                update_data["status_id"] = status_id

            if total_paid is not None:
                update_data["price"] = total_paid
                logger.info(f"Updating budget (total paid): {total_paid}")

            if update_data["custom_fields_values"] or status_id is not None or total_paid is not None:
                await self._make_request("PATCH", f"/api/v4/leads/{lead_id}", data=update_data)
                logger.info(f"Lead {lead_id} fields" + (f" and budget ({total_paid})" if total_paid else "") + " updated")
            else:
                logger.info(f"No fields to update for lead {lead_id}")

        except Exception as e:
            logger.error(f"Error updating lead fields: {e}")
            raise

    async def update_lead(
        self,
        lead_id: int,
        name: str | None = None,
        price: int | None = None,
        subjects: list[int] | None = None,
        direction: int | None = None,
        purchase_count: int | None = None,
    ) -> None:
        """
        Полное обновление сделки (название, бюджет, кастомные поля).

        Args:
            lead_id: ID сделки
            name: Название сделки
            price: Бюджет сделки
            subjects: Список enum_id предметов (для мультисписка)
            direction: enum_id направления курса (ЕГЭ/ОГЭ)
            purchase_count: Количество купленных курсов (число)
        """
        logger.info(f"Updating lead {lead_id}")

        update_data: dict[str, Any] = {}
        custom_fields: list[dict[str, Any]] = []

        if name:
            update_data["name"] = name

        if price is not None:
            update_data["price"] = price

        if subjects:
            values = [{"enum_id": enum_id} for enum_id in subjects]
            custom_fields.append({"field_id": settings.AMO_LEAD_FIELD_SUBJECTS, "values": values})

        if direction:
            custom_fields.append({"field_id": settings.AMO_LEAD_FIELD_DIRECTION, "values": [{"enum_id": direction}]})

        if purchase_count:
            # Новое поле 813727 - numeric (записываем просто число)
            custom_fields.append({"field_id": settings.AMO_LEAD_FIELD_PURCHASE_COUNT, "values": [{"value": purchase_count}]})

        if custom_fields:
            update_data["custom_fields_values"] = custom_fields

        try:
            await self._make_request("PATCH", f"/api/v4/leads/{lead_id}", data=update_data)
            logger.info(f"Lead {lead_id} updated successfully")

        except Exception as e:
            logger.error(f"Error updating lead: {e}")
            raise

    async def add_lead_note(self, lead_id: int, text: str) -> None:
        """
        Добавить примечание к сделке.

        Args:
            lead_id: ID сделки
            text: Текст примечания
        """
        logger.info(f"Adding note to lead {lead_id}")

        note_data = {
            "entity_id": lead_id,
            "note_type": "common",
            "params": {"text": text},
        }

        try:
            await self._make_request("POST", f"/api/v4/leads/{lead_id}/notes", data=[note_data])
            logger.info(f"Note added to lead {lead_id}")

        except Exception as e:
            logger.error(f"Error adding note to lead: {e}")
            raise

    async def find_op_lead(
        self,
        telegram_id: str | None,
        phone: str | None,
        email: str | None,
        is_utm_op: bool = True,
    ) -> dict[str, Any] | None:
        """
        Найти сделку для OP платежей (utm_source=op) или по названию "Оплата:...".

        Два сценария поиска:
        1. utm_source=op: искать в 13 воронках (без проверки названия)
        2. Название "Оплата: ОГЭ/ЕГЭ/Средняя школа": искать в 2 воронках + проверка названия

        Args:
            telegram_id: Telegram ID
            phone: Телефон
            email: Email
            is_utm_op: True если utm_source=op, False если по названию сделки

        Returns:
            Данные сделки или None если не найдена
        """
        logger.info(f"Lead search: is_utm_op={is_utm_op}")

        # Определить воронки и исключаемые статусы в зависимости от сценария
        if is_utm_op:
            # СЦЕНАРИЙ 1: utm_source=op (широкий поиск в 17 воронках)
            allowed_pipelines = [
                settings.AMO_PIPELINE_SITE,
                settings.PIPELINE_SITE_TG,
                settings.AMO_PIPELINE_YANDEX,
                settings.AMO_PIPELINE_PARTNERS,
                settings.PIPELINE_VK_EGE,
                settings.PIPELINE_VK_OGE,
                settings.PIPELINE_TG_EGE,
                settings.PIPELINE_TG_OGE,
                settings.PIPELINE_TG_BOTS,
                settings.PIPELINE_TG_AI,
                settings.PIPELINE_TG_PARENTS,
                settings.PIPELINE_WEBINARS,
                settings.PIPELINE_7_8_CLASS,
                settings.PIPELINE_TG_COPY,
                settings.PIPELINE_7_8_BRON,
                settings.PIPELINE_GR,
                settings.PIPELINE_CROSS,
            ]

            excluded_statuses = [
                settings.AMO_STATUS_AUTOPAY_SITE,
                settings.PIPELINE_SITE_TG_AUTOPAY,
                settings.AMO_STATUS_AUTOPAY_YANDEX,
                settings.PIPELINE_WEBINARS_AUTOPAY,
                settings.AMO_STATUS_AUTOPAY_PARTNERS,
                settings.PIPELINE_7_8_CLASS_AUTOPAY,
                settings.STATUS_SUCCESS,
                settings.STATUS_CLOSED,
            ]
        else:
            # СЦЕНАРИЙ 2: по названию "Оплата:..." (узкий поиск в 2 воронках)
            allowed_pipelines = [
                settings.AMO_PIPELINE_SITE,
                settings.PIPELINE_7_8_CLASS,

            ]

            excluded_statuses = [
                settings.AMO_STATUS_AUTOPAY_SITE,
                settings.PIPELINE_7_8_CLASS_AUTOPAY,
                settings.STATUS_SUCCESS,
                settings.STATUS_CLOSED,
            ]

        logger.info(f"Searching in {len(allowed_pipelines)} pipelines, excluding {len(excluded_statuses)} statuses")

        # Найти контакт
        contact = await self.find_contact(telegram_id, phone, email)
        if not contact:
            logger.info("Contact not found for lead search")
            return None

        contact_id = contact["id"]
        logger.info(f"Contact found: {contact_id}")

        # Получить все сделки контакта
        try:
            leads = []

            # Поиск по telegram_id
            if telegram_id:
                logger.info(f"Searching leads by telegram_id: {telegram_id}")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": telegram_id,
                            "limit": 50,
                        },
                    )
                    tg_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(tg_leads)} leads by telegram_id")
                    leads.extend(tg_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by telegram_id: {e}")

            # Поиск по телефону
            if phone:
                normalized_phone = normalize_phone(phone)
                logger.info(f"Searching leads by phone: {phone} (normalized: {normalized_phone})")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": normalized_phone,
                            "limit": 50,
                        },
                    )
                    phone_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(phone_leads)} leads by phone")
                    leads.extend(phone_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by phone: {e}")

            # Поиск по email
            if email:
                logger.info(f"Searching leads by email: {email}")
                try:
                    response = await self._make_request(
                        "GET",
                        "/api/v4/leads",
                        data={
                            "filter[query]": email,
                            "limit": 50,
                        },
                    )
                    email_leads = response.get("_embedded", {}).get("leads", [])
                    logger.info(f"Found {len(email_leads)} leads by email")
                    leads.extend(email_leads)
                except Exception as e:
                    logger.warning(f"Error searching leads by email: {e}")

            if not leads:
                logger.info("No leads found by any criteria")
                return None

            unique_leads = {lead["id"]: lead for lead in leads}.values()
            leads = list(unique_leads)
            logger.info(f"Total unique leads found: {len(leads)}")

            verified_leads = []
            for lead in leads:
                lead_id = lead.get("id")
                try:
                    lead_with_contacts = await self._make_request("GET", f"/api/v4/leads/{lead_id}", data={"with": "contacts"})

                    embedded_contacts = lead_with_contacts.get("_embedded", {}).get("contacts", [])
                    contact_ids = [c.get("id") for c in embedded_contacts]

                    if contact_id in contact_ids:
                        logger.info(f"Lead {lead_id} verified: contains contact {contact_id}")
                        verified_leads.append(lead_with_contacts)
                    else:
                        logger.info(f"Lead {lead_id} skipped: contact {contact_id} not found")

                except Exception as e:
                    logger.warning(f"Error verifying lead {lead_id}: {e}")
                    continue

            if not verified_leads:
                logger.info("No leads matched contact_id after verification")
                return None

            filtered_leads = [
                lead
                for lead in verified_leads
                if lead.get("pipeline_id") in allowed_pipelines
                and lead.get("status_id") not in excluded_statuses
                and not lead.get("is_deleted", False)
            ]

            logger.info(f"Leads after pipeline/status filtering: {len(filtered_leads)}")

            if not filtered_leads:
                logger.info("No leads found after filtering")
                return None

            if not is_utm_op:
                target_names = ["Оплата: ОГЭ", "Оплата: ЕГЭ", "Оплата: Средняя школа"]
                name_filtered_leads = []

                for lead in filtered_leads:
                    lead_name = lead.get("name", "")
                    if lead_name in target_names:
                        logger.info(f"Lead {lead['id']} matched by name: {lead_name}")
                        name_filtered_leads.append(lead)

                filtered_leads = name_filtered_leads

            if not filtered_leads:
                logger.info("No leads matched name criteria")
                return None

            latest_lead = max(filtered_leads, key=lambda x: x.get("updated_at", 0))
            logger.info(
                f"Selected latest lead: ID={latest_lead['id']}, "
                f"Name={latest_lead.get('name')}, "
                f"Pipeline={latest_lead.get('pipeline_id')}, "
                f"Status={latest_lead.get('status_id')}"
            )

            return latest_lead  # type: ignore

        except Exception as e:
            logger.error(f"Error finding lead: {e}")
            return None

    async def create_task_for_contact_manager(
        self,
        lead_id: int,
        text: str,
    ) -> int:
        """
        Создать задачу ответственному за сделку менеджеру.

        Args:
            lead_id: ID сделки
            text: Текст задачи

        Returns:
            ID созданной задачи
        """
        logger.info(f"Creating task for lead {lead_id} manager")

        try:
            # Получить сделку чтобы узнать responsible_user_id
            lead_response = await self._make_request("GET", f"/api/v4/leads/{lead_id}")
            responsible_user_id = lead_response.get("responsible_user_id")

            if not responsible_user_id:
                logger.warning(f"Lead {lead_id} has no responsible_user_id, cannot create task")
                raise ValueError(f"Lead {lead_id} has no responsible_user_id")

            logger.info(f"Lead manager: user_id={responsible_user_id}")

            # Создать задачу
            task_data = {
                "text": text,
                "complete_till": int(datetime.now(tz=timezone(timedelta(hours=3))).timestamp()),
                "entity_id": lead_id,
                "entity_type": "leads",
                "responsible_user_id": responsible_user_id,
                "task_type_id": 4242630,
            }

            response = await self._make_request("POST", "/api/v4/tasks", data=[task_data])
            task_id: int = response["_embedded"]["tasks"][0]["id"]
            logger.info(f"Task created: {task_id} for user {responsible_user_id}")

            return task_id

        except Exception as e:
            logger.error(f"Error creating task for contact manager: {e}")
            raise
