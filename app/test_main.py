import json
import os
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import Mock, patch

import main
from config import load_config
from invoice_pdf import generate_invoice_pdf
from main import create_scheduled_invoices, database_url_from_environment
from store import InvoiceStore, notify_due_invoices, scheduled_date


class AppConfigTests(unittest.TestCase):
    def test_database_url_uses_config_values_but_keeps_password_external(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "database": {
                            "host": "db.example.test",
                            "port": 3307,
                            "name": "invoice_data",
                            "user": "invoice-user",
                        },
                        "background": {
                            "reminder_interval_seconds": 900,
                            "database_retry_seconds": 45,
                        },
                        "data_directory": "invoice-files",
                    }
                ),
                encoding="utf-8",
            )
            config = load_config(config_path)
            self.assertEqual(config.reminder_interval_seconds, 900)
            self.assertEqual(config.database_retry_seconds, 45)
            self.assertEqual(config.data_directory, Path(directory) / "invoice-files")

            with (
                patch.object(main, "CONFIG", config),
                patch.dict(
                    os.environ,
                    {"MAANDELIJKSFACTUUR_DB_PASSWORD": "safe@password"},
                    clear=True,
                ),
            ):
                url = database_url_from_environment()

        self.assertEqual(url.host, "db.example.test")
        self.assertEqual(url.port, 3307)
        self.assertEqual(url.database, "invoice_data")
        self.assertEqual(url.username, "invoice-user")
        self.assertEqual(url.password, "safe@password")

    def test_invalid_configuration_values_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(
                json.dumps({"background": {"database_retry_seconds": 0}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "positive integer"):
                load_config(config_path)


class InvoiceEmailTests(unittest.TestCase):
    def mock_outlook_modules(self) -> tuple[dict[str, ModuleType], Any, Any]:
        mail_item = Mock()
        outlook = Mock()
        outlook.CreateItem.return_value = mail_item
        client_module = ModuleType("win32com.client")
        client_module.Dispatch = Mock(return_value=outlook)
        win32com_module = ModuleType("win32com")
        win32com_module.__path__ = []
        win32com_module.client = client_module
        pythoncom_module = ModuleType("pythoncom")
        pythoncom_module.CoInitialize = Mock()
        pythoncom_module.CoUninitialize = Mock()

        class ComError(Exception):
            pass

        pywintypes_module = ModuleType("pywintypes")
        pywintypes_module.com_error = ComError
        return (
            {
                "win32com": win32com_module,
                "win32com.client": client_module,
                "pythoncom": pythoncom_module,
                "pywintypes": pywintypes_module,
            },
            outlook,
            mail_item,
        )

    def test_draft_uses_configured_subject_body_and_attaches_invoice_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "invoice-123.pdf"
            pdf_path.write_bytes(b"%PDF-1.4 test")
            invoice = {
                "email": "billing@example.com",
                "invoice_number": "123",
                "customer": "Acme",
                "period": "2026-01",
                "email_subject": "Invoice {invoice_number} for {period}",
                "email_body": "Hello {customer}, number {invoice_number}.",
                "attach_invoice_pdf": True,
                "pdf_path": str(pdf_path),
            }
            modules, outlook, mail_item = self.mock_outlook_modules()
            with patch.dict(sys.modules, modules):
                main._open_classic_outlook_draft(invoice)

            outlook.CreateItem.assert_called_once_with(0)
            self.assertEqual(mail_item.To, "billing@example.com")
            self.assertEqual(mail_item.Subject, "Invoice 123 for 2026-01")
            self.assertEqual(mail_item.Body, "Hello Acme, number 123.")
            mail_item.Attachments.Add.assert_called_once_with(str(pdf_path))
            mail_item.Display.assert_called_once_with()

    def test_draft_can_be_configured_without_invoice_pdf_attachment(self) -> None:
        with tempfile.TemporaryDirectory():
            invoice = {
                "email": "billing@example.com",
                "invoice_number": "123",
                "customer": "Acme",
                "period": "2026-01",
                "email_subject": "Invoice {invoice_number}",
                "email_body": "Custom message",
                "attach_invoice_pdf": False,
                "pdf_path": None,
            }
            modules, _, mail_item = self.mock_outlook_modules()
            with patch.dict(sys.modules, modules):
                main._open_classic_outlook_draft(invoice)

            mail_item.Attachments.Add.assert_not_called()
            mail_item.Display.assert_called_once_with()

    def test_missing_outlook_dependency_shows_interpreter_install_command(self) -> None:
        invoice = {
            "email": "billing@example.com",
            "invoice_number": "123",
            "customer": "Acme",
            "period": "2026-01",
            "attach_invoice_pdf": False,
        }
        with patch.dict(sys.modules, {"pythoncom": None}):
            with self.assertRaisesRegex(RuntimeError, "pythoncom") as error:
                main._open_classic_outlook_draft(invoice)

        self.assertIn(
            f'"{sys.executable}" -m pip install -r',
            str(error.exception),
        )


class InvoiceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "invoices.sqlite3"
        self.store = InvoiceStore(f"sqlite:///{database_path.as_posix()}")

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def add_template(self, **overrides: Any) -> int:
        values: dict[str, Any] = {
            "customer": "Acme",
            "email": "billing@example.com",
            "customer_address": "1 Main Street\nAmsterdam",
            "monthly_day": 31,
            "start_date": date(2026, 1, 31),
            "description": "Monthly service",
            "quantity": Decimal("1.00"),
            "unit_price": Decimal("100.00"),
            "vat_percent": Decimal("21.00"),
        }
        values.update(overrides)
        return self.store.add_template(**values)

    def test_mysql_url_uses_configured_credentials_safely(self) -> None:
        with patch.dict(
            os.environ,
            {
                "MAANDELIJKSFACTUUR_DB_USER": "invoice-user",
                "MAANDELIJKSFACTUUR_DB_PASSWORD": "safe@password",
                "MAANDELIJKSFACTUUR_DB_NAME": "invoice_data",
                "MAANDELIJKSFACTUUR_DB_PORT": "3307",
            },
        ):
            url = database_url_from_environment()

        self.assertEqual(url.drivername, "mysql+pymysql")
        self.assertEqual(url.password, "safe@password")
        self.assertEqual(url.port, 3307)

    def test_mysql_url_requires_credentials(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "database.user"):
                database_url_from_environment()

    def test_schedule_clamps_month_end(self) -> None:
        self.assertEqual(scheduled_date(2026, 2, 31), date(2026, 2, 28))
        self.assertEqual(scheduled_date(2024, 2, 31), date(2024, 2, 29))

    def test_monthly_invoices_are_created_once_with_sequential_numbers(self) -> None:
        self.add_template()

        created = self.store.create_due_invoices(date(2026, 3, 28))
        invoices = self.store.all_invoices()

        self.assertEqual(len(created), 2)
        self.assertEqual([row["invoice_number"] for row in invoices], ["1", "2"])
        self.assertEqual(
            [row["send_by"] for row in invoices],
            [date(2026, 1, 31), date(2026, 2, 28)],
        )
        self.assertEqual(self.store.create_due_invoices(date(2026, 3, 28)), [])

    def test_invoice_list_sorts_sequential_numbers_numerically(self) -> None:
        for index in range(12):
            self.add_template(
                customer=f"Customer {index}",
                monthly_day=1,
                start_date=date(2026, 1, 1),
            )
        self.store.create_due_invoices(date(2026, 1, 1))

        self.assertEqual(
            [row["invoice_number"] for row in self.store.all_invoices()],
            [str(number) for number in range(1, 13)],
        )

    def test_first_invoice_does_not_precede_template_start_date(self) -> None:
        self.add_template(
            monthly_day=5,
            start_date=date(2026, 3, 20),
        )

        self.assertEqual(self.store.create_due_invoices(date(2026, 3, 20)), [])
        self.assertEqual(len(self.store.create_due_invoices(date(2026, 4, 5))), 1)

    def test_template_edits_apply_only_to_future_generated_invoices(self) -> None:
        template_id = self.add_template()
        self.store.create_due_invoices(date(2026, 2, 28))

        self.store.update_template(template_id, unit_price=Decimal("125.00"))
        self.store.create_due_invoices(date(2026, 3, 31))
        invoices = self.store.all_invoices()

        self.assertEqual(invoices[0]["unit_price"], Decimal("100.00"))
        self.assertEqual(invoices[-1]["unit_price"], Decimal("125.00"))
        self.assertEqual(invoices[-1]["invoice_number"], "3")

    def test_invoice_keeps_email_settings_from_its_monthly_template(self) -> None:
        self.add_template(
            start_date=date(2026, 1, 1),
            monthly_day=1,
            email_subject="Invoice {invoice_number}",
            email_body="For {period}",
            attach_invoice_pdf=False,
        )
        self.store.create_due_invoices(date(2026, 1, 1))

        invoice = self.store.all_invoices()[0]
        self.assertEqual(invoice["email_subject"], "Invoice {invoice_number}")
        self.assertEqual(invoice["email_body"], "For {period}")
        self.assertFalse(invoice["attach_invoice_pdf"])

    def test_invoice_amounts_are_rounded_to_stored_precision_before_totals(self) -> None:
        self.add_template(
            start_date=date(2026, 1, 1),
            monthly_day=1,
            quantity=Decimal("1.555"),
            unit_price=Decimal("1.005"),
        )
        self.store.create_due_invoices(date(2026, 1, 1))
        invoice = self.store.all_invoices()[0]

        self.assertEqual(invoice["quantity"], Decimal("1.56"))
        self.assertEqual(invoice["unit_price"], Decimal("1.01"))
        self.assertEqual(invoice["subtotal"], Decimal("1.58"))
        self.assertEqual(invoice["vat_amount"], Decimal("0.33"))
        self.assertEqual(invoice["total"], Decimal("1.91"))

    def test_notifies_due_invoice_only_once_each_day(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))
        notifications: list[tuple[str, str]] = []

        notify = lambda title, message: notifications.append((title, message))
        self.assertEqual(
            notify_due_invoices(self.store, notify, date(2026, 1, 1)), 1
        )
        self.assertEqual(
            notify_due_invoices(self.store, notify, date(2026, 1, 1)), 0
        )
        self.assertEqual(len(notifications), 1)

    def test_failed_notification_is_not_recorded(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))

        def fail_to_notify(_title: str, _message: str) -> None:
            raise OSError("notification failed")

        with self.assertRaises(OSError):
            notify_due_invoices(self.store, fail_to_notify, date(2026, 1, 1))
        self.assertEqual(len(self.store.due_for_reminder(date(2026, 1, 1))), 1)

    def test_sent_invoice_is_not_reminded(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))
        invoice_id = self.store.all_invoices()[0]["id"]
        self.store.mark_sent(invoice_id)

        self.assertEqual(
            notify_due_invoices(
                self.store, lambda *_args: None, date(2026, 1, 1)
            ),
            0,
        )

    def test_unsent_invoice_edit_recalculates_amounts_and_invalidates_pdf(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))
        invoice_id = self.store.all_invoices()[0]["id"]
        self.store.set_pdf_path(invoice_id, "old.pdf", 0)

        self.store.update_invoice(
            invoice_id,
            customer="Acme Updated",
            email="new@example.com",
            customer_address="2 Main Street\nAmsterdam",
            invoice_date=date(2026, 1, 2),
            send_by=date(2026, 1, 5),
            description="Updated service",
            quantity=Decimal("2.00"),
            unit_price=Decimal("50.00"),
            vat_percent=Decimal("21.00"),
        )
        invoice = self.store.get_invoice(invoice_id)

        self.assertEqual(invoice["customer"], "Acme Updated")
        self.assertEqual(invoice["subtotal"], Decimal("100.00"))
        self.assertEqual(invoice["vat_amount"], Decimal("21.00"))
        self.assertEqual(invoice["total"], Decimal("121.00"))
        self.assertIsNone(invoice["pdf_path"])
        self.assertEqual(invoice["revision"], 1)
        self.assertFalse(self.store.set_pdf_path(invoice_id, "stale.pdf", 0))
        self.assertTrue(self.store.set_pdf_path(invoice_id, "updated.pdf", 1))
        self.assertEqual(
            self.store.get_invoice(invoice_id)["pdf_path"], "updated.pdf"
        )

    def test_sent_invoice_cannot_be_edited(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))
        invoice_id = self.store.all_invoices()[0]["id"]
        self.store.mark_sent(invoice_id)

        with self.assertRaises(ValueError):
            self.store.update_invoice(
                invoice_id,
                customer="Acme Updated",
                email="new@example.com",
                customer_address="2 Main Street\nAmsterdam",
                invoice_date=date(2026, 1, 1),
                send_by=date(2026, 1, 1),
                description="Updated service",
                quantity=Decimal("1"),
                unit_price=Decimal("100"),
                vat_percent=Decimal("21"),
            )

    def test_invoice_pdf_is_generated_from_saved_invoice(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        self.store.create_due_invoices(date(2026, 1, 1))
        invoice = self.store.all_invoices()[0]
        output_dir = Path(self.temp_dir.name) / "pdfs"
        with patch.dict(
            os.environ,
            {
                "MAANDELIJKSFACTUUR_SELLER_NAME": "Example Company",
                "MAANDELIJKSFACTUUR_SELLER_ADDRESS": "2 Business Road\nUtrecht",
                "MAANDELIJKSFACTUUR_KVK": "12345678",
                "MAANDELIJKSFACTUUR_VAT_ID": "NL123456789B01",
                "MAANDELIJKSFACTUUR_IBAN": "NL00BANK0123456789",
            },
        ):
            pdf_path = generate_invoice_pdf(invoice, output_dir)

        self.assertTrue(pdf_path.is_file())
        self.assertGreater(pdf_path.stat().st_size, 0)

    def test_scheduled_pdf_path_is_persisted(self) -> None:
        self.add_template(start_date=date(2026, 1, 1), monthly_day=1)
        with (
            patch(
                "main.default_data_directory",
                return_value=Path(self.temp_dir.name),
            ),
            patch.dict(
                os.environ,
                {
                    "MAANDELIJKSFACTUUR_SELLER_NAME": "Example Company",
                    "MAANDELIJKSFACTUUR_SELLER_ADDRESS": "2 Business Road",
                },
            ),
        ):
            create_scheduled_invoices(self.store, date(2026, 1, 1))

        invoice = self.store.all_invoices()[0]
        self.assertTrue(Path(invoice["pdf_path"]).is_file())
        self.assertIn("-v0.pdf", invoice["pdf_path"])


if __name__ == "__main__":
    unittest.main()
