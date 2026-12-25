"""Pydantic модели вебхука кастомной платёжки (admin.el-dev.ru/sales-offers)."""

from typing import Any

from pydantic import BaseModel, Field, field_validator


def _to_text(value: Any) -> Any:
    """Числа превращаем в строки: ID и ссылка могут прийти и числом, и строкой."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    return value


def _to_int(value: Any) -> Any:
    """Дробные суммы приводим к целым рублям, как в основном вебхуке платформы."""
    if isinstance(value, float):
        return int(value)
    return value


class SalesOfferSubject(BaseModel):
    """Предмет курса."""

    name: str = Field(..., description="Название предмета, например 'Английский язык'")
    project: str = Field(default="", description="Проект: 'ЕГЭ' или 'ОГЭ'")


class SalesOfferCourse(BaseModel):
    """Курс в позиции заказа."""

    id: str | None = Field(default=None, description="ID курса на платформе")
    name: str = Field(..., description="Название курса")
    subject: SalesOfferSubject = Field(..., description="Предмет курса")

    normalize_id = field_validator("id", mode="before")(_to_text)


class SalesOfferItem(BaseModel):
    """Позиция заказа."""

    cost: int = Field(..., description="Стоимость позиции в рублях", ge=0)
    number_lessons: int = Field(default=0, description="Количество уроков", ge=0)
    months: int | None = Field(default=None, description="Количество месяцев (нам не нужно)")
    course: SalesOfferCourse = Field(..., description="Курс")

    normalize_cost = field_validator("cost", mode="before")(_to_int)


class SalesOffer(BaseModel):
    """Коммерческое предложение (оплата), из которого пришёл платёж."""

    id: str | None = Field(default=None, description="ID коммерческого предложения")
    amo_link: str | None = Field(default=None, description="Ссылка на сделку amoCRM или её ID (вводит менеджер)")
    client_email: str | None = Field(default=None, description="Email клиента")
    client_first_name: str | None = Field(default=None, description="Имя клиента")
    client_last_name: str | None = Field(default=None, description="Фамилия клиента")
    client_phone: str | None = Field(default=None, description="Телефон клиента")

    normalize_text = field_validator("id", "amo_link", "client_phone", mode="before")(_to_text)


class SalesOfferOrder(BaseModel):
    """Заказ, оплаченный через платёжку."""

    id: str = Field(..., description="ID заказа (используется как ID оплаты)")
    amount: int | None = Field(default=None, description="Сумма заказа в рублях", ge=0)
    created_at: str | None = Field(default=None, description="Дата и время создания заказа")
    payment_type: str | None = Field(default=None, description="Способ оплаты (card, sbp и т.д.)")
    course_order_items: list[SalesOfferItem] = Field(..., description="Список позиций заказа")
    sales_offer: SalesOffer | None = Field(default=None, description="Данные коммерческого предложения")

    normalize_id = field_validator("id", mode="before")(_to_text)
    normalize_amount = field_validator("amount", mode="before")(_to_int)


class SalesOfferWebhook(BaseModel):
    """Главная модель вебхука платёжки."""

    course_order: SalesOfferOrder = Field(..., description="Данные заказа")
    env: str | None = Field(default=None, description="Среда отправки: production, stage, dev, local")
