from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    cast,
    create_engine,
    inspect,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import SQLAlchemyError


metadata = MetaData()

settings = Table(
    "app_settings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("next_invoice_number", Integer, nullable=False),
)

templates = Table(
    "invoice_templates",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("customer", String(200), nullable=False),
    Column("email", String(320), nullable=False),
    Column("customer_address", String(1000), nullable=False),
    Column("monthly_day", Integer, nullable=False),
    Column("start_date", Date, nullable=False),
    Column("description", String(500), nullable=False),
    Column("quantity", Numeric(10, 2), nullable=False),
    Column("unit_price", Numeric(12, 2), nullable=False),
    Column("vat_percent", Numeric(5, 2), nullable=False),
    Column("email_subject", String(255), nullable=False, default=""),
    Column("email_body", String(2000), nullable=False, default=""),
    Column("attach_invoice_pdf", Boolean, nullable=False, default=True),
    Column("active", Boolean, nullable=False, default=True),
)

invoices = Table(
    "invoices",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("template_id", ForeignKey("invoice_templates.id"), nullable=False),
    Column("period", String(7), nullable=False),
    Column("invoice_number", String(32), nullable=False, unique=True),
    Column("customer", String(200), nullable=False),
    Column("email", String(320), nullable=False),
    Column("customer_address", String(1000), nullable=False),
    Column("invoice_date", Date, nullable=False),
    Column("send_by", Date, nullable=False),
    Column("description", String(500), nullable=False),
    Column("quantity", Numeric(10, 2), nullable=False),
    Column("unit_price", Numeric(12, 2), nullable=False),
    Column("vat_percent", Numeric(5, 2), nullable=False),
    Column("subtotal", Numeric(12, 2), nullable=False),
    Column("vat_amount", Numeric(12, 2), nullable=False),
    Column("total", Numeric(12, 2), nullable=False),
    Column("is_sent", Boolean, nullable=False, default=False),
    Column("last_notified_date", Date),
    Column("pdf_path", String(2000)),
    Column("revision", Integer, nullable=False, default=0),
    Column("email_subject", String(255), nullable=False, default=""),
    Column("email_body", String(2000), nullable=False, default=""),
    Column("attach_invoice_pdf", Boolean, nullable=False, default=True),
    UniqueConstraint("template_id", "period", name="uq_invoice_template_period"),
)


def scheduled_date(year: int, month: int, day: int) -> date:
    """Return a monthly date, clamping days such as 31 to the month's last day."""
    if not 1 <= month <= 12 or day < 1:
        raise ValueError("month must be 1-12 and day must be positive")
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _scaled_amount(value: Decimal | str, maximum: Decimal, label: str) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except InvalidOperation as error:
        raise ValueError(f"{label} must be a valid amount with at most two decimals") from error
    if not amount.is_finite() or abs(amount) > maximum:
        raise ValueError(f"{label} is outside the supported range")
    return amount


def _validate_template_email_settings(
    email_subject: Any,
    email_body: Any,
    attach_invoice_pdf: Any,
    *,
    validate_subject: bool = True,
    validate_body: bool = True,
) -> None:
    if validate_subject and (
        not isinstance(email_subject, str)
        or len(email_subject) > 255
        or "\r" in email_subject
        or "\n" in email_subject
    ):
        raise ValueError(
            "Email subject must be text of at most 255 characters without line breaks"
        )
    if validate_body and (
        not isinstance(email_body, str) or len(email_body) > 2000
    ):
        raise ValueError("Email body must be text of at most 2000 characters")
    if not isinstance(attach_invoice_pdf, bool):
        raise ValueError("Attach invoice PDF must be enabled or disabled")


def _validated_amounts(
    quantity: Decimal | str,
    unit_price: Decimal | str,
    vat_percent: Decimal | str,
) -> tuple[Decimal, Decimal, Decimal]:
    quantity_value = _scaled_amount(
        quantity, Decimal("99999999.99"), "Quantity"
    )
    unit_price_value = _scaled_amount(
        unit_price, Decimal("9999999999.99"), "Unit price"
    )
    vat_value = _scaled_amount(vat_percent, Decimal("100.00"), "VAT percentage")
    if quantity_value <= 0 or unit_price_value < 0 or vat_value < 0:
        raise ValueError("Quantity must be positive; price and VAT cannot be negative")
    return quantity_value, unit_price_value, vat_value


def _money(value: Decimal) -> Decimal:
    amount = _scaled_amount(value, Decimal("9999999999.99"), "Invoice amount")
    if amount < 0:
        raise ValueError("Invoice amount cannot be negative")
    return amount


class InvoiceStore:
    def __init__(self, database_url: URL | str) -> None:
        self._engine: Engine = create_engine(database_url, pool_pre_ping=True)
        try:
            metadata.create_all(self._engine)
            self._ensure_email_columns("invoice_templates")
            self._ensure_email_columns("invoices")
            with self._engine.begin() as connection:
                if self._engine.dialect.name == "mysql":
                    connection.execute(
                        mysql_insert(settings)
                        .values(id=1, next_invoice_number=1)
                        .on_duplicate_key_update(
                            next_invoice_number=settings.c.next_invoice_number
                        )
                    )
                elif self._engine.dialect.name == "sqlite":
                    connection.execute(
                        sqlite_insert(settings)
                        .values(id=1, next_invoice_number=1)
                        .on_conflict_do_nothing(index_elements=[settings.c.id])
                    )
                else:
                    row = connection.execute(
                        select(settings.c.id).where(settings.c.id == 1)
                    ).first()
                    if row is None:
                        connection.execute(
                            insert(settings).values(id=1, next_invoice_number=1)
                        )
        except SQLAlchemyError:
            self._engine.dispose()
            raise

    def _ensure_email_columns(self, table_name: str) -> None:
        migrations = {
            "email_subject": "VARCHAR(255) NOT NULL DEFAULT ''",
            "email_body": "VARCHAR(2000) NOT NULL DEFAULT ''",
            "attach_invoice_pdf": "BOOLEAN NOT NULL DEFAULT 1",
        }
        existing = {
            column["name"]
            for column in inspect(self._engine).get_columns(table_name)
        }
        for name, definition in migrations.items():
            if name in existing:
                continue
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {table_name} ADD COLUMN {name} {definition}"
                    )
            except SQLAlchemyError:
                if name not in {
                    column["name"]
                    for column in inspect(self._engine).get_columns(table_name)
                }:
                    raise
            existing.add(name)

    def add_template(
        self,
        *,
        customer: str,
        email: str,
        customer_address: str,
        monthly_day: int,
        start_date: date,
        description: str,
        quantity: Decimal,
        unit_price: Decimal,
        vat_percent: Decimal,
        email_subject: str = "",
        email_body: str = "",
        attach_invoice_pdf: bool = True,
        active: bool = True,
    ) -> int:
        quantity, unit_price, vat_percent = _validated_amounts(
            quantity, unit_price, vat_percent
        )
        _validate_template_email_settings(
            email_subject, email_body, attach_invoice_pdf
        )
        with self._engine.begin() as connection:
            result = connection.execute(
                insert(templates).values(
                    customer=customer,
                    email=email,
                    customer_address=customer_address,
                    monthly_day=monthly_day,
                    start_date=start_date,
                    description=description,
                    quantity=quantity,
                    unit_price=unit_price,
                    vat_percent=vat_percent,
                    email_subject=email_subject,
                    email_body=email_body,
                    attach_invoice_pdf=attach_invoice_pdf,
                    active=active,
                )
            )
            return int(result.inserted_primary_key[0])

    def update_template(self, template_id: int, **values: Any) -> None:
        allowed = {
            "customer",
            "email",
            "customer_address",
            "monthly_day",
            "start_date",
            "description",
            "quantity",
            "unit_price",
            "vat_percent",
            "email_subject",
            "email_body",
            "attach_invoice_pdf",
            "active",
        }
        if not values or not values.keys() <= allowed:
            raise ValueError("Template update contains no values or unsupported fields")
        values = dict(values)
        if any(
            key in values
            for key in ("email_subject", "email_body", "attach_invoice_pdf")
        ):
            _validate_template_email_settings(
                values.get("email_subject", ""),
                values.get("email_body", ""),
                values.get("attach_invoice_pdf", True),
                validate_subject="email_subject" in values,
                validate_body="email_body" in values,
            )
        if any(key in values for key in ("quantity", "unit_price", "vat_percent")):
            for key, maximum, label in (
                ("quantity", Decimal("99999999.99"), "Quantity"),
                ("unit_price", Decimal("9999999999.99"), "Unit price"),
                ("vat_percent", Decimal("100.00"), "VAT percentage"),
            ):
                if key in values:
                    values[key] = _scaled_amount(values[key], maximum, label)
            if "quantity" in values and values["quantity"] <= 0:
                raise ValueError("Quantity must be positive")
            if "unit_price" in values and values["unit_price"] < 0:
                raise ValueError("Unit price cannot be negative")
            if "vat_percent" in values and values["vat_percent"] < 0:
                raise ValueError("VAT percentage cannot be negative")
        with self._engine.begin() as connection:
            exists = connection.execute(
                select(templates.c.id).where(templates.c.id == template_id)
            ).first()
            if exists is None:
                raise LookupError(f"Invoice template {template_id} was not found")
            connection.execute(
                update(templates).where(templates.c.id == template_id).values(**values)
            )

    def all_templates(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(templates).order_by(templates.c.customer)
                ).mappings()
            ]

    def create_due_invoices(self, today: date) -> list[dict[str, Any]]:
        created: list[dict[str, Any]] = []
        with self._engine.begin() as connection:
            active_templates = connection.execute(
                select(templates).where(templates.c.active.is_(True))
            ).mappings()
            for template in active_templates:
                year, month = template["start_date"].year, template["start_date"].month
                while (year, month) <= (today.year, today.month):
                    due_date = scheduled_date(year, month, template["monthly_day"])
                    period = f"{year:04d}-{month:02d}"
                    if template["start_date"] <= due_date <= today:
                        exists = connection.execute(
                            select(invoices.c.id).where(
                                invoices.c.template_id == template["id"],
                                invoices.c.period == period,
                            )
                        ).first()
                        if exists is None:
                            next_number = connection.execute(
                                select(settings.c.next_invoice_number)
                                .where(settings.c.id == 1)
                                .with_for_update()
                            ).scalar_one()
                            exists_after_lock = connection.execute(
                                select(invoices.c.id).where(
                                    invoices.c.template_id == template["id"],
                                    invoices.c.period == period,
                                )
                            ).first()
                            if exists_after_lock is None:
                                connection.execute(
                                    update(settings)
                                    .where(settings.c.id == 1)
                                    .values(next_invoice_number=next_number + 1)
                                )
                                quantity = Decimal(template["quantity"])
                                unit_price = Decimal(template["unit_price"])
                                vat_percent = Decimal(template["vat_percent"])
                                subtotal = _money(quantity * unit_price)
                                vat_amount = _money(
                                    subtotal * vat_percent / Decimal("100")
                                )
                                result = connection.execute(
                                    insert(invoices).values(
                                        template_id=template["id"],
                                        period=period,
                                        invoice_number=str(next_number),
                                        customer=template["customer"],
                                        email=template["email"],
                                        customer_address=template["customer_address"],
                                        invoice_date=due_date,
                                        send_by=due_date,
                                        description=template["description"],
                                        quantity=quantity,
                                        unit_price=unit_price,
                                        vat_percent=vat_percent,
                                        subtotal=subtotal,
                                        vat_amount=vat_amount,
                                        total=subtotal + vat_amount,
                                        is_sent=False,
                                        last_notified_date=None,
                                        pdf_path=None,
                                        revision=0,
                                        email_subject=template["email_subject"],
                                        email_body=template["email_body"],
                                        attach_invoice_pdf=template[
                                            "attach_invoice_pdf"
                                        ],
                                    )
                                )
                                invoice_id = int(result.inserted_primary_key[0])
                                created.append(
                                    {
                                        "id": invoice_id,
                                        "invoice_number": str(next_number),
                                        "period": period,
                                        "invoice_date": due_date,
                                    }
                                )
                    if month == 12:
                        year, month = year + 1, 1
                    else:
                        month += 1
        return created

    def all_invoices(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(invoices).order_by(
                        invoices.c.send_by, cast(invoices.c.invoice_number, Integer)
                    )
                ).mappings()
            ]

    def get_invoice(self, invoice_id: int) -> dict[str, Any] | None:
        with self._engine.connect() as connection:
            row = connection.execute(
                select(invoices).where(invoices.c.id == invoice_id)
            ).mappings().first()
            return dict(row) if row is not None else None

    def update_invoice(
        self,
        invoice_id: int,
        *,
        customer: str,
        email: str,
        customer_address: str,
        invoice_date: date,
        send_by: date,
        description: str,
        quantity: Decimal,
        unit_price: Decimal,
        vat_percent: Decimal,
    ) -> None:
        quantity, unit_price, vat_percent = _validated_amounts(
            quantity, unit_price, vat_percent
        )
        if send_by < invoice_date:
            raise ValueError("Invoice send-by date cannot be before its invoice date")
        subtotal = _money(quantity * unit_price)
        vat_amount = _money(subtotal * vat_percent / Decimal("100"))
        with self._engine.begin() as connection:
            current = connection.execute(
                select(invoices.c.is_sent)
                .where(invoices.c.id == invoice_id)
                .with_for_update()
            ).first()
            if current is None:
                raise LookupError(f"Invoice {invoice_id} was not found")
            if current.is_sent:
                raise ValueError("A sent invoice cannot be edited")
            connection.execute(
                update(invoices)
                .where(invoices.c.id == invoice_id)
                .values(
                    customer=customer,
                    email=email,
                    customer_address=customer_address,
                    invoice_date=invoice_date,
                    send_by=send_by,
                    description=description,
                    quantity=quantity,
                    unit_price=unit_price,
                    vat_percent=vat_percent,
                    subtotal=subtotal,
                    vat_amount=vat_amount,
                    total=subtotal + vat_amount,
                    pdf_path=None,
                    revision=invoices.c.revision + 1,
                )
            )

    def set_pdf_path(self, invoice_id: int, pdf_path: str, revision: int) -> bool:
        with self._engine.begin() as connection:
            result = connection.execute(
                update(invoices)
                .where(
                    invoices.c.id == invoice_id,
                    invoices.c.revision == revision,
                )
                .values(pdf_path=pdf_path)
            )
            if result.rowcount:
                return True
            current = connection.execute(
                select(invoices.c.pdf_path, invoices.c.revision).where(
                    invoices.c.id == invoice_id
                )
            ).first()
            return (
                current is not None
                and current.revision == revision
                and current.pdf_path == pdf_path
            )

    def due_for_reminder(self, today: date) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(invoices)
                    .where(
                        invoices.c.is_sent.is_(False),
                        invoices.c.send_by <= today,
                        (
                            invoices.c.last_notified_date.is_(None)
                            | (invoices.c.last_notified_date != today)
                        ),
                    )
                    .order_by(
                        invoices.c.send_by,
                        cast(invoices.c.invoice_number, Integer),
                    )
                ).mappings()
            ]

    def mark_notified(self, invoice_id: int, today: date) -> None:
        with self._engine.begin() as connection:
            connection.execute(
                update(invoices)
                .where(invoices.c.id == invoice_id)
                .values(last_notified_date=today)
            )

    def mark_sent(self, invoice_id: int) -> None:
        with self._engine.begin() as connection:
            exists = connection.execute(
                select(invoices.c.id).where(invoices.c.id == invoice_id)
            ).first()
            if exists is None:
                raise LookupError(f"Invoice {invoice_id} was not found")
            connection.execute(
                update(invoices)
                .where(invoices.c.id == invoice_id)
                .values(is_sent=True)
            )

    def close(self) -> None:
        self._engine.dispose()


def notify_due_invoices(
    store: InvoiceStore,
    notify: Callable[[str, str], None],
    today: date,
) -> int:
    due_invoices = store.due_for_reminder(today)
    for invoice in due_invoices:
        notify(
            f"Invoice {invoice['invoice_number']} needs sending",
            f"{invoice['customer']} · send by {invoice['send_by']}",
        )
        store.mark_notified(invoice["id"], today)
    return len(due_invoices)
