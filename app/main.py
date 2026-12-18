from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import messagebox, ttk
from time import monotonic
from typing import Any

import pystray
from PIL import Image, ImageDraw
from sqlalchemy import URL
from sqlalchemy.exc import SQLAlchemyError
from winotify import Notification

from config import CONFIG
from invoice_pdf import generate_invoice_pdf
from store import InvoiceStore, notify_due_invoices


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
STARTUP_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "MaandelijksFactuur"
STARTUP_CONFIGURED_VALUE_NAME = "MaandelijksFactuurStartupConfigured"
BACKGROUND_MUTEX_NAME = "Local\\MaandelijksFactuurBackgroundChecker"


def default_data_directory() -> Path:
    if CONFIG.data_directory is not None:
        return CONFIG.data_directory
    local_app_data = Path(
        os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
    )
    return local_app_data / "MaandelijksFactuur"


def database_url_from_environment() -> URL:
    required = {
        "MAANDELIJKSFACTUUR_DB_USER": os.environ.get(
            "MAANDELIJKSFACTUUR_DB_USER", CONFIG.database_user
        ).strip(),
        "MAANDELIJKSFACTUUR_DB_PASSWORD": os.environ.get(
            "MAANDELIJKSFACTUUR_DB_PASSWORD", ""
        ),
        "MAANDELIJKSFACTUUR_DB_NAME": os.environ.get(
            "MAANDELIJKSFACTUUR_DB_NAME", CONFIG.database_name
        ).strip(),
    }
    missing = []
    if not required["MAANDELIJKSFACTUUR_DB_USER"]:
        missing.append("database.user in app\\config.json")
    if not required["MAANDELIJKSFACTUUR_DB_PASSWORD"]:
        missing.append("MAANDELIJKSFACTUUR_DB_PASSWORD")
    if not required["MAANDELIJKSFACTUUR_DB_NAME"]:
        missing.append("database.name in app\\config.json")
    if missing:
        raise ValueError(
            "Configure these database settings before using the app: "
            + ", ".join(missing)
        )
    port = int(
        os.environ.get("MAANDELIJKSFACTUUR_DB_PORT", str(CONFIG.database_port))
    )
    if not 1 <= port <= 65535:
        raise ValueError("MAANDELIJKSFACTUUR_DB_PORT must be between 1 and 65535.")

    return URL.create(
        "mysql+pymysql",
        username=required["MAANDELIJKSFACTUUR_DB_USER"],
        password=required["MAANDELIJKSFACTUUR_DB_PASSWORD"],
        host=os.environ.get("MAANDELIJKSFACTUUR_DB_HOST", CONFIG.database_host),
        port=port,
        database=required["MAANDELIJKSFACTUUR_DB_NAME"],
    )


def _open_editor_from_tray(_icon: Any, _item: Any) -> None:
    try:
        _launch_editor()
    except OSError as error:
        _report_error("Could not open invoice editor", str(error))


def _pythonw_executable() -> Path:
    executable = Path(sys.executable)
    if executable.name.lower() == "python.exe":
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return executable


def set_startup_enabled(enabled: bool) -> None:
    if sys.platform != "win32":
        return
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY) as key:
        if enabled:
            command = (
                f'"{_pythonw_executable()}" "{Path(__file__).resolve()}" --background'
            )
            winreg.SetValueEx(key, STARTUP_VALUE_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, STARTUP_VALUE_NAME)
            except FileNotFoundError:
                pass
        winreg.SetValueEx(
            key, STARTUP_CONFIGURED_VALUE_NAME, 0, winreg.REG_SZ, "1"
        )


def is_startup_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY, 0, winreg.KEY_READ
        ) as key:
            winreg.QueryValueEx(key, STARTUP_VALUE_NAME)
            return True
    except FileNotFoundError:
        return False


def _startup_was_configured() -> bool:
    if sys.platform != "win32":
        return True
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, STARTUP_REGISTRY_KEY, 0, winreg.KEY_READ
        ) as key:
            winreg.QueryValueEx(key, STARTUP_CONFIGURED_VALUE_NAME)
            return True
    except FileNotFoundError:
        return False


def _launch_background_checker() -> None:
    command = [
        str(_pythonw_executable()),
        str(Path(__file__).resolve()),
        "--background",
    ]
    subprocess.Popen(
        command,
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _launch_editor() -> None:
    subprocess.Popen(
        [str(_pythonw_executable()), str(Path(__file__).resolve())],
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _tray_image() -> Image.Image:
    image = Image.new("RGB", (64, 64), "#19345c")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((13, 9, 51, 55), radius=4, fill="#ffffff")
    draw.line((21, 22, 43, 22), fill="#19345c", width=3)
    draw.line((21, 31, 43, 31), fill="#19345c", width=3)
    draw.line((21, 40, 37, 40), fill="#19345c", width=3)
    return image


def _show_notification(title: str, message: str) -> None:
    Notification(app_id="MaandelijksFactuur", title=title, msg=message).show()


def _report_error(title: str, message: str) -> None:
    logging.error("%s: %s", title, message)
    try:
        _show_notification(title, message)
    except OSError:
        logging.exception("Could not display error notification")


def create_scheduled_invoices(store: InvoiceStore, today: date) -> None:
    store.create_due_invoices(today)
    pdf_directory = default_data_directory() / "invoices"
    for invoice in store.all_invoices():
        existing_path = Path(invoice["pdf_path"]) if invoice["pdf_path"] else None
        if existing_path is None or not existing_path.is_file():
            pdf_path = generate_invoice_pdf(invoice, pdf_directory)
            if not store.set_pdf_path(
                invoice["id"], str(pdf_path), invoice["revision"]
            ):
                pdf_path.unlink(missing_ok=True)


DEFAULT_EMAIL_SUBJECT = "Factuur {invoice_number}"
DEFAULT_EMAIL_BODY = (
    "Hello {customer},\n\n"
    "Please find invoice {invoice_number} attached.\n\n"
    "Kind regards"
)


def _render_email_template(template: str, invoice: dict[str, Any]) -> str:
    for key in ("customer", "invoice_number", "period"):
        template = template.replace("{" + key + "}", str(invoice[key]))
    return template


def _open_classic_outlook_draft(invoice: dict[str, Any]) -> None:
    subject_template = invoice.get("email_subject") or DEFAULT_EMAIL_SUBJECT
    body_template = invoice.get("email_body") or DEFAULT_EMAIL_BODY
    subject = _render_email_template(subject_template, invoice)
    if "\r" in subject or "\n" in subject:
        raise ValueError("Email subject cannot contain line breaks.")

    pdf_path: Path | None = None
    if invoice.get("attach_invoice_pdf", True):
        pdf_path = Path(invoice["pdf_path"]) if invoice.get("pdf_path") else None
        if pdf_path is None or not pdf_path.is_file():
            raise FileNotFoundError(
                "The invoice PDF is missing. Generate the invoice PDF before "
                "drafting an email."
            )

    try:
        import pythoncom
        import pywintypes
        import win32com.client
    except ImportError as error:
        python_executable = Path(sys.executable)
        if python_executable.name.lower() == "pythonw.exe":
            python_executable = python_executable.with_name("python.exe")
        requirements_path = Path(__file__).with_name("requirements.txt")
        raise RuntimeError(
            f"Missing Python module '{error.name}' for {sys.executable}.\n"
            "Install the app dependencies for this interpreter with:\n"
            f'"{python_executable}" -m pip install -r "{requirements_path}"'
        ) from error

    try:
        pythoncom.CoInitialize()
    except pywintypes.com_error as error:
        raise RuntimeError(
            "Could not initialize Classic Outlook. Make sure it is installed "
            "and configured on this computer."
        ) from error
    try:
        try:
            outlook = win32com.client.Dispatch("Outlook.Application")
            message = outlook.CreateItem(0)
            message.To = invoice["email"]
            message.Subject = subject
            message.Body = _render_email_template(body_template, invoice)
            if pdf_path is not None:
                message.Attachments.Add(str(pdf_path))
            message.Display()
        except pywintypes.com_error as error:
            raise RuntimeError(
                "Could not open Classic Outlook. Make sure it is installed "
                "and configured on this computer."
            ) from error
    finally:
        pythoncom.CoUninitialize()


class BackgroundInvoiceChecker:
    def __init__(self) -> None:
        self.store: InvoiceStore | None = None
        self.stop_event = threading.Event()
        self._last_connection_notice = -CONFIG.reminder_interval_seconds

    def _connect(self) -> bool:
        if self.store is not None:
            return True
        try:
            self.store = InvoiceStore(database_url_from_environment())
            return True
        except (SQLAlchemyError, ValueError) as error:
            logging.exception("Invoice checker could not connect to MySQL")
            now = monotonic()
            if now - self._last_connection_notice >= CONFIG.reminder_interval_seconds:
                _report_error("Invoice checker could not connect", str(error))
                self._last_connection_notice = now
            return False

    def _close_store(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None

    def check_once(self) -> None:
        if not self._connect() or self.store is None:
            return
        today = date.today()
        try:
            self.store.create_due_invoices(today)
        except (SQLAlchemyError, ValueError) as error:
            logging.exception("Could not create scheduled invoices")
            _report_error("Invoice database error", str(error))
            self._close_store()
            return

        try:
            all_invoices = self.store.all_invoices()
        except (SQLAlchemyError, ValueError) as error:
            logging.exception("Could not load generated invoices")
            _report_error("Invoice database error", str(error))
            self._close_store()
            return
        for invoice in all_invoices:
            existing_path = Path(invoice["pdf_path"]) if invoice["pdf_path"] else None
            if existing_path is None or not existing_path.is_file():
                try:
                    pdf_path = generate_invoice_pdf(
                        invoice, default_data_directory() / "invoices"
                    )
                    if not self.store.set_pdf_path(
                        invoice["id"], str(pdf_path), invoice["revision"]
                    ):
                        pdf_path.unlink(missing_ok=True)
                except (OSError, SQLAlchemyError, ValueError) as error:
                    logging.exception(
                        "Could not generate invoice PDF %s", invoice["invoice_number"]
                    )
                    _report_error("Invoice PDF could not be created", str(error))
                    if isinstance(error, SQLAlchemyError):
                        self._close_store()
                        return
                    if isinstance(error, ValueError):
                        break

        if self.store is None:
            return
        try:
            notify_due_invoices(self.store, _show_notification, today)
        except SQLAlchemyError as error:
            logging.exception("Could not check due invoice reminders")
            _report_error("Invoice database error", str(error))
            self._close_store()
        except OSError:
            logging.exception("Could not process invoice reminder notification")

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.check_once()
            except (OSError, SQLAlchemyError, ValueError) as error:
                _report_error("Invoice checker failed", str(error))
                if isinstance(error, SQLAlchemyError):
                    self._close_store()
            interval = (
                CONFIG.database_retry_seconds
                if self.store is None
                else CONFIG.reminder_interval_seconds
            )
            if self.stop_event.wait(interval):
                break
        self._close_store()


def _toggle_startup(
    _icon: Any, _item: Any
) -> None:
    try:
        set_startup_enabled(not is_startup_enabled())
    except OSError as error:
        _report_error("Could not update startup settings", str(error))


def _acquire_background_mutex() -> int | None:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    )
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateMutexW(None, True, BACKGROUND_MUTEX_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


class TemplateDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Tk,
        template: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Edit monthly invoice template" if template else "New monthly invoice")
        self.resizable(True, True)
        self.transient(parent)
        self.grab_set()
        self.result: dict[str, Any] | None = None

        values = template or {}
        self.variables = {
            "customer": tk.StringVar(value=values.get("customer", "")),
            "email": tk.StringVar(value=values.get("email", "")),
            "monthly_day": tk.StringVar(
                value=str(values.get("monthly_day", date.today().day))
            ),
            "start_date": tk.StringVar(
                value=values.get("start_date", date.today()).isoformat()
            ),
            "description": tk.StringVar(value=values.get("description", "")),
            "quantity": tk.StringVar(
                value=str(values.get("quantity", Decimal("1.00")))
            ),
            "unit_price": tk.StringVar(
                value=str(values.get("unit_price", Decimal("0.00")))
            ),
            "vat_percent": tk.StringVar(
                value=str(values.get("vat_percent", Decimal("21.00")))
            ),
            "email_subject": tk.StringVar(
                value=values.get("email_subject") or DEFAULT_EMAIL_SUBJECT
            ),
        }
        self.attach_invoice_pdf = tk.BooleanVar(
            value=values.get("attach_invoice_pdf", True)
        )
        self.active = tk.BooleanVar(value=values.get("active", True))

        form = ttk.Frame(self, padding=16)
        form.pack(fill="both", expand=True)
        fields = (
            ("Customer", "customer"),
            ("Recipient email", "email"),
            ("Invoice day each month (1-31)", "monthly_day"),
            ("First invoice date (YYYY-MM-DD)", "start_date"),
            ("Invoice line description", "description"),
            ("Quantity", "quantity"),
            ("Unit price (EUR, excl. VAT)", "unit_price"),
            ("VAT percentage", "vat_percent"),
            ("Email subject", "email_subject"),
        )
        for row, (label, key) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(form, textvariable=self.variables[key], width=38).grid(
                row=row, column=1, sticky="ew", padx=(12, 0), pady=4
            )

        ttk.Label(form, text="Customer billing address").grid(
            row=len(fields), column=0, sticky="nw", pady=4
        )
        self.address = tk.Text(form, width=38, height=4, wrap="word")
        self.address.grid(
            row=len(fields), column=1, sticky="ew", padx=(12, 0), pady=4
        )
        self.address.insert("1.0", values.get("customer_address", ""))
        ttk.Label(form, text="Email body").grid(
            row=len(fields) + 1, column=0, sticky="nw", pady=4
        )
        self.email_body = tk.Text(form, width=38, height=5, wrap="word")
        self.email_body.grid(
            row=len(fields) + 1, column=1, sticky="ew", padx=(12, 0), pady=4
        )
        self.email_body.insert(
            "1.0", values.get("email_body") or DEFAULT_EMAIL_BODY
        )
        ttk.Label(
            form,
            text="Placeholders: {customer}, {invoice_number}, {period}",
        ).grid(row=len(fields) + 2, column=1, sticky="w", padx=(12, 0))
        ttk.Checkbutton(
            form,
            text="Attach generated invoice PDF to email",
            variable=self.attach_invoice_pdf,
        ).grid(row=len(fields) + 3, column=1, sticky="w", pady=5)
        if template:
            ttk.Checkbutton(
                form, text="Active (create invoices each month)", variable=self.active
            ).grid(row=len(fields) + 4, column=1, sticky="w", pady=5)

        buttons = ttk.Frame(form)
        buttons.grid(
            row=len(fields) + 5, column=0, columnspan=2, sticky="e", pady=(12, 0)
        )
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self._save).pack(
            side="right", padx=(0, 8)
        )
        self.bind("<Escape>", lambda _event: self.destroy())
        self.bind("<Control-Return>", lambda _event: self._save())
        self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")

    def _save(self) -> None:
        customer = self.variables["customer"].get().strip()
        email = self.variables["email"].get().strip()
        description = self.variables["description"].get().strip()
        customer_address = self.address.get("1.0", "end").strip()
        email_subject = self.variables["email_subject"].get().strip()
        email_body = self.email_body.get("1.0", "end").strip()
        if not customer or not email or not customer_address or not description:
            messagebox.showwarning(
                "Missing information",
                "Customer, email, billing address, and line description are required.",
                parent=self,
            )
            return
        if len(email_subject) > 255 or len(email_body) > 2000:
            messagebox.showwarning(
                "Email settings are too long",
                "Email subject must be at most 255 characters and body at most 2000 characters.",
                parent=self,
            )
            return
        if "\r" in email_subject or "\n" in email_subject:
            messagebox.showwarning(
                "Invalid email subject",
                "Email subject cannot contain line breaks.",
                parent=self,
            )
            return
        if not EMAIL_PATTERN.fullmatch(email):
            messagebox.showwarning(
                "Invalid email", "Enter a valid recipient email address.", parent=self
            )
            return
        try:
            monthly_day = int(self.variables["monthly_day"].get())
            start_date = date.fromisoformat(self.variables["start_date"].get().strip())
            quantity = Decimal(self.variables["quantity"].get().strip())
            unit_price = Decimal(self.variables["unit_price"].get().strip())
            vat_percent = Decimal(self.variables["vat_percent"].get().strip())
        except (ValueError, InvalidOperation):
            messagebox.showwarning(
                "Invalid invoice details",
                "Check the date, monthly day, quantity, price, and VAT percentage.",
                parent=self,
            )
            return
        if not 1 <= monthly_day <= 31:
            messagebox.showwarning(
                "Invalid monthly day",
                "The invoice day must be between 1 and 31.",
                parent=self,
            )
            return
        if (
            not quantity.is_finite()
            or not unit_price.is_finite()
            or not vat_percent.is_finite()
            or quantity <= 0
            or unit_price < 0
            or not Decimal("0") <= vat_percent <= Decimal("100")
        ):
            messagebox.showwarning(
                "Invalid amounts",
                "Quantity must be positive, price cannot be negative, and VAT must be 0-100%.",
                parent=self,
            )
            return

        self.result = {
            "customer": customer,
            "email": email,
            "customer_address": customer_address,
            "monthly_day": monthly_day,
            "start_date": start_date,
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
            "vat_percent": vat_percent,
            "email_subject": email_subject,
            "email_body": email_body,
            "attach_invoice_pdf": self.attach_invoice_pdf.get(),
            "active": self.active.get(),
        }
        self.destroy()


class InvoiceEditDialog(tk.Toplevel):
    def __init__(self, parent: tk.Tk, invoice: dict[str, Any]) -> None:
        super().__init__(parent)
        self.title(f"Edit invoice {invoice['invoice_number']}")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: dict[str, Any] | None = None
        self.variables = {
            "customer": tk.StringVar(value=invoice["customer"]),
            "email": tk.StringVar(value=invoice["email"]),
            "invoice_date": tk.StringVar(value=invoice["invoice_date"].isoformat()),
            "send_by": tk.StringVar(value=invoice["send_by"].isoformat()),
            "description": tk.StringVar(value=invoice["description"]),
            "quantity": tk.StringVar(value=str(invoice["quantity"])),
            "unit_price": tk.StringVar(value=str(invoice["unit_price"])),
            "vat_percent": tk.StringVar(value=str(invoice["vat_percent"])),
        }

        form = ttk.Frame(self, padding=16)
        form.pack(fill="both", expand=True)
        fields = (
            ("Customer", "customer"),
            ("Recipient email", "email"),
            ("Invoice date (YYYY-MM-DD)", "invoice_date"),
            ("Send by (YYYY-MM-DD)", "send_by"),
            ("Invoice line description", "description"),
            ("Quantity", "quantity"),
            ("Unit price (EUR, excl. VAT)", "unit_price"),
            ("VAT percentage", "vat_percent"),
        )
        for row, (label, key) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(form, textvariable=self.variables[key], width=38).grid(
                row=row, column=1, sticky="ew", padx=(12, 0), pady=4
            )
        ttk.Label(form, text="Customer billing address").grid(
            row=len(fields), column=0, sticky="nw", pady=4
        )
        self.address = tk.Text(form, width=38, height=4, wrap="word")
        self.address.grid(
            row=len(fields), column=1, sticky="ew", padx=(12, 0), pady=4
        )
        self.address.insert("1.0", invoice["customer_address"])
        buttons = ttk.Frame(form)
        buttons.grid(
            row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(12, 0)
        )
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self._save).pack(
            side="right", padx=(0, 8)
        )
        self.bind("<Escape>", lambda _event: self.destroy())
        self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")

    def _save(self) -> None:
        customer = self.variables["customer"].get().strip()
        email = self.variables["email"].get().strip()
        description = self.variables["description"].get().strip()
        customer_address = self.address.get("1.0", "end").strip()
        if not customer or not email or not customer_address or not description:
            messagebox.showwarning(
                "Missing information",
                "Customer, email, billing address, and line description are required.",
                parent=self,
            )
            return
        if not EMAIL_PATTERN.fullmatch(email):
            messagebox.showwarning(
                "Invalid email", "Enter a valid recipient email address.", parent=self
            )
            return
        try:
            invoice_date = date.fromisoformat(
                self.variables["invoice_date"].get().strip()
            )
            send_by = date.fromisoformat(self.variables["send_by"].get().strip())
            quantity = Decimal(self.variables["quantity"].get().strip())
            unit_price = Decimal(self.variables["unit_price"].get().strip())
            vat_percent = Decimal(self.variables["vat_percent"].get().strip())
        except (ValueError, InvalidOperation):
            messagebox.showwarning(
                "Invalid invoice details",
                "Check the dates, quantity, price, and VAT percentage.",
                parent=self,
            )
            return
        if send_by < invoice_date:
            messagebox.showwarning(
                "Invalid send-by date",
                "The send-by date cannot be before the invoice date.",
                parent=self,
            )
            return
        if (
            not quantity.is_finite()
            or not unit_price.is_finite()
            or not vat_percent.is_finite()
            or quantity <= 0
            or unit_price < 0
            or not Decimal("0") <= vat_percent <= Decimal("100")
        ):
            messagebox.showwarning(
                "Invalid amounts",
                "Quantity must be positive, price cannot be negative, and VAT must be 0-100%.",
                parent=self,
            )
            return

        self.result = {
            "customer": customer,
            "email": email,
            "customer_address": customer_address,
            "invoice_date": invoice_date,
            "send_by": send_by,
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
            "vat_percent": vat_percent,
        }
        self.destroy()


class InvoiceReminderApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("MaandelijksFactuur")
        self.root.geometry("1020x620")
        self.root.minsize(820, 500)
        self.store: InvoiceStore | None = None
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        try:
            self.store = InvoiceStore(database_url_from_environment())
        except (SQLAlchemyError, ValueError) as error:
            messagebox.showerror(
                "Database unavailable",
                f"Could not connect to MySQL.\n\n{error}",
                parent=self.root,
            )
            self.root.destroy()
            return
        try:
            create_scheduled_invoices(self.store, date.today())
        except (SQLAlchemyError, OSError, ValueError) as error:
            messagebox.showerror(
                "Could not prepare scheduled invoices", str(error), parent=self.root
            )
        self.refresh_invoices()

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=20)
        outer.pack(fill="both", expand=True)
        ttk.Label(
            outer, text="Monthly invoices", font=("Segoe UI", 22, "bold")
        ).pack(anchor="w")
        ttk.Label(
            outer,
            text="Review each invoice PDF and send it manually from your email app.",
        ).pack(anchor="w", pady=(3, 16))

        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)
        invoices_tab = ttk.Frame(notebook, padding=(0, 10, 0, 0))
        templates_tab = ttk.Frame(notebook, padding=(0, 10, 0, 0))
        notebook.add(invoices_tab, text="Invoices")
        notebook.add(templates_tab, text="Monthly templates")

        invoice_columns = (
            "number",
            "customer",
            "period",
            "email",
            "send_by",
            "total",
            "status",
        )
        self.invoice_table = ttk.Treeview(
            invoices_tab, columns=invoice_columns, show="headings", selectmode="browse"
        )
        for column, title, width in (
            ("number", "Invoice", 90),
            ("customer", "Customer", 160),
            ("period", "Period", 85),
            ("email", "Email", 190),
            ("send_by", "Send by", 100),
            ("total", "Total", 100),
            ("status", "Status", 110),
        ):
            self.invoice_table.heading(column, text=title)
            self.invoice_table.column(column, width=width, anchor="w")
        self.invoice_table.tag_configure("overdue", foreground="#b42318")
        self.invoice_table.pack(fill="both", expand=True)
        self.invoice_table.bind("<Double-1>", lambda _event: self.open_pdf())
        invoice_actions = ttk.Frame(invoices_tab)
        invoice_actions.pack(fill="x", pady=(12, 0))
        ttk.Button(
            invoice_actions, text="Open invoice PDF", command=self.open_pdf
        ).pack(side="right")
        ttk.Button(
            invoice_actions, text="Edit invoice", command=self.edit_invoice
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            invoice_actions, text="Draft email", command=self.draft_email
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            invoice_actions, text="Mark as sent", command=self.mark_sent
        ).pack(side="right", padx=(0, 8))

        template_columns = (
            "customer",
            "email",
            "day",
            "start",
            "description",
            "status",
        )
        self.template_table = ttk.Treeview(
            templates_tab,
            columns=template_columns,
            show="headings",
            selectmode="browse",
        )
        for column, title, width in (
            ("customer", "Customer", 180),
            ("email", "Recipient email", 220),
            ("day", "Monthly day", 100),
            ("start", "First invoice", 120),
            ("description", "Invoice line", 300),
            ("status", "Status", 90),
        ):
            self.template_table.heading(column, text=title)
            self.template_table.column(column, width=width, anchor="w")
        self.template_table.pack(fill="both", expand=True)
        self.template_table.bind("<Double-1>", lambda _event: self.edit_template())
        template_actions = ttk.Frame(templates_tab)
        template_actions.pack(fill="x", pady=(12, 0))
        ttk.Button(
            template_actions, text="New monthly template", command=self.add_template
        ).pack(side="left")
        ttk.Button(
            template_actions, text="Edit selected template", command=self.edit_template
        ).pack(side="left", padx=(8, 0))
        ttk.Label(
            outer,
            text=(
                "The background checker runs in the system tray. "
                "Email drafts are not sent automatically."
            ),
        ).pack(anchor="w", pady=(10, 0))

    def refresh_invoices(self) -> None:
        for row_id in self.invoice_table.get_children():
            self.invoice_table.delete(row_id)
        if self.store is None:
            return

        try:
            invoices = self.store.all_invoices()
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load invoices", str(error), parent=self.root
            )
            return
        today = date.today()
        for invoice in invoices:
            if invoice["is_sent"]:
                status = "Sent"
            elif invoice["send_by"] < today:
                status = "Overdue"
            elif invoice["send_by"] == today:
                status = "Send today"
            else:
                status = "Upcoming"
            self.invoice_table.insert(
                "",
                "end",
                iid=str(invoice["id"]),
                values=(
                    invoice["invoice_number"],
                    invoice["customer"],
                    invoice["period"],
                    invoice["email"],
                    invoice["send_by"].isoformat(),
                    f"€ {invoice['total']:.2f}",
                    status,
                ),
                tags=("overdue",) if status == "Overdue" else (),
            )
        self.refresh_templates()

    def refresh_templates(self) -> None:
        for row_id in self.template_table.get_children():
            self.template_table.delete(row_id)
        if self.store is None:
            return
        try:
            templates = self.store.all_templates()
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load monthly templates", str(error), parent=self.root
            )
            return
        for template in templates:
            self.template_table.insert(
                "",
                "end",
                iid=str(template["id"]),
                values=(
                    template["customer"],
                    template["email"],
                    template["monthly_day"],
                    template["start_date"].isoformat(),
                    template["description"],
                    "Active" if template["active"] else "Paused",
                ),
            )

    def add_template(self) -> None:
        if self.store is None:
            return
        dialog = TemplateDialog(self.root)
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        try:
            self.store.add_template(**dialog.result)
        except (SQLAlchemyError, ValueError) as error:
            messagebox.showerror(
                "Could not save monthly template", str(error), parent=self.root
            )
            return
        self.refresh_templates()
        try:
            create_scheduled_invoices(self.store, date.today())
        except (SQLAlchemyError, OSError, ValueError) as error:
            messagebox.showerror(
                "Template saved; invoice setup failed",
                str(error),
                parent=self.root,
            )
        self.refresh_invoices()

    def edit_template(self) -> None:
        selected = self.template_table.selection()
        if not selected or self.store is None:
            messagebox.showinfo(
                "Select a template", "Select a monthly template first.", parent=self.root
            )
            return
        template_id = int(selected[0])
        try:
            template = next(
                (
                    item
                    for item in self.store.all_templates()
                    if item["id"] == template_id
                ),
                None,
            )
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load monthly template", str(error), parent=self.root
            )
            return
        if template is None:
            messagebox.showerror(
                "Template not found",
                "The selected monthly template is no longer available.",
                parent=self.root,
            )
            return
        dialog = TemplateDialog(self.root, template)
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        try:
            self.store.update_template(template_id, **dialog.result)
        except (SQLAlchemyError, LookupError, ValueError) as error:
            messagebox.showerror(
                "Could not update monthly template", str(error), parent=self.root
            )
            return
        self.refresh_templates()
        try:
            create_scheduled_invoices(self.store, date.today())
        except (SQLAlchemyError, OSError, ValueError) as error:
            messagebox.showerror(
                "Template updated; invoice setup failed",
                str(error),
                parent=self.root,
            )
        messagebox.showinfo(
            "Template updated",
            "Existing invoices are unchanged; updates apply to future invoices.",
            parent=self.root,
        )
        self.refresh_invoices()

    def selected_invoice_id(self) -> int | None:
        selected = self.invoice_table.selection()
        return int(selected[0]) if selected else None

    def mark_sent(self) -> None:
        invoice_id = self.selected_invoice_id()
        if invoice_id is None or self.store is None:
            messagebox.showinfo(
                "Select an invoice", "Select an invoice first.", parent=self.root
            )
            return
        try:
            self.store.mark_sent(invoice_id)
            self.refresh_invoices()
        except (SQLAlchemyError, LookupError) as error:
            messagebox.showerror(
                "Could not update invoice", str(error), parent=self.root
            )

    def edit_invoice(self) -> None:
        invoice_id = self.selected_invoice_id()
        if invoice_id is None or self.store is None:
            messagebox.showinfo(
                "Select an invoice", "Select an invoice first.", parent=self.root
            )
            return
        try:
            invoice = self.store.get_invoice(invoice_id)
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load invoice", str(error), parent=self.root
            )
            return
        if invoice is None:
            messagebox.showerror(
                "Invoice not found",
                "The selected invoice is no longer available.",
                parent=self.root,
            )
            return
        if invoice["is_sent"]:
            messagebox.showinfo(
                "Invoice already sent",
                "Sent invoices are locked. Edit the monthly template for future invoices.",
                parent=self.root,
            )
            return
        dialog = InvoiceEditDialog(self.root, invoice)
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        try:
            self.store.update_invoice(invoice_id, **dialog.result)
        except (SQLAlchemyError, LookupError, ValueError) as error:
            messagebox.showerror(
                "Could not update invoice", str(error), parent=self.root
            )
            return
        try:
            create_scheduled_invoices(self.store, date.today())
        except (SQLAlchemyError, OSError, ValueError) as error:
            messagebox.showerror(
                "Invoice updated; PDF could not be refreshed",
                str(error),
                parent=self.root,
            )
        self.refresh_invoices()

    def open_pdf(self) -> None:
        invoice_id = self.selected_invoice_id()
        if invoice_id is None or self.store is None:
            messagebox.showinfo(
                "Select an invoice", "Select an invoice first.", parent=self.root
            )
            return
        try:
            invoice = self.store.get_invoice(invoice_id)
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load invoice", str(error), parent=self.root
            )
            return
        if invoice is None or not invoice["pdf_path"]:
            messagebox.showerror(
                "Invoice PDF unavailable",
                "The invoice PDF is missing. Check the seller details and background notifications.",
                parent=self.root,
            )
            return
        try:
            os.startfile(invoice["pdf_path"])
        except OSError as error:
            messagebox.showerror(
                "Could not open invoice PDF", str(error), parent=self.root
            )

    def draft_email(self) -> None:
        invoice_id = self.selected_invoice_id()
        if invoice_id is None or self.store is None:
            messagebox.showinfo(
                "Select an invoice", "Select an invoice first.", parent=self.root
            )
            return
        try:
            invoice = self.store.get_invoice(invoice_id)
        except SQLAlchemyError as error:
            messagebox.showerror(
                "Could not load invoice", str(error), parent=self.root
            )
            return
        if invoice is None:
            messagebox.showerror(
                "Invoice not found",
                "The selected invoice is no longer available.",
                parent=self.root,
            )
            return
        try:
            _open_classic_outlook_draft(invoice)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror(
                "Could not open email", str(error), parent=self.root
            )
            return
        messagebox.showinfo(
            "Classic Outlook draft opened",
            (
                "The invoice PDF is attached to the draft."
                if invoice.get("attach_invoice_pdf", True)
                else "The email draft is ready; this template does not attach the invoice PDF."
            )
            + " Review it and send it yourself.",
            parent=self.root,
        )

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None
        self.root.destroy()


def run_ui() -> None:
    root = tk.Tk()
    try:
        _launch_background_checker()
    except OSError as error:
        messagebox.showwarning(
            "Background checker unavailable",
            f"The editor will open, but the background checker could not start.\n\n{error}",
            parent=root,
        )
    InvoiceReminderApp(root)
    root.mainloop()


def run_background_checker() -> None:
    try:
        mutex_handle = _acquire_background_mutex()
    except OSError as error:
        _report_error("Could not start invoice checker", str(error))
        return
    if mutex_handle is None:
        return

    try:
        if not _startup_was_configured():
            set_startup_enabled(True)
    except OSError as error:
        _report_error("Could not enable Windows startup", str(error))

    checker = BackgroundInvoiceChecker()
    worker = threading.Thread(target=checker.run, name="invoice-checker", daemon=True)
    worker.start()
    menu = pystray.Menu(
        pystray.MenuItem(
            "Open invoices", _open_editor_from_tray, default=True
        ),
        pystray.MenuItem(
            "Start with Windows",
            _toggle_startup,
            checked=lambda _item: is_startup_enabled(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "Exit",
            lambda icon, _item: (checker.stop_event.set(), icon.stop()),
        ),
    )
    icon = pystray.Icon(
        "MaandelijksFactuur", _tray_image(), "MaandelijksFactuur", menu
    )
    try:
        icon.run()
    finally:
        checker.stop_event.set()
        worker.join(timeout=5)
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.ReleaseMutex(mutex_handle)
        kernel32.CloseHandle(mutex_handle)


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("MaandelijksFactuur is a Windows desktop app.")
    if "--background" in sys.argv[1:]:
        run_background_checker()
        return
    run_ui()


if __name__ == "__main__":
    main()
