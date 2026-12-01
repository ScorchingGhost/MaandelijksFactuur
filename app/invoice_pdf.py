from __future__ import annotations

import os
import re
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from config import CONFIG


def _euro(value: Decimal) -> str:
    return f"€ {value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _required_seller_details() -> dict[str, str]:
    seller = {
        "name": os.environ.get("MAANDELIJKSFACTUUR_SELLER_NAME", CONFIG.seller_name).strip(),
        "address": os.environ.get(
            "MAANDELIJKSFACTUUR_SELLER_ADDRESS", CONFIG.seller_address
        ).strip(),
        "kvk": os.environ.get("MAANDELIJKSFACTUUR_KVK", CONFIG.seller_kvk).strip(),
        "vat_id": os.environ.get(
            "MAANDELIJKSFACTUUR_VAT_ID", CONFIG.seller_vat_id
        ).strip(),
        "iban": os.environ.get("MAANDELIJKSFACTUUR_IBAN", CONFIG.seller_iban).strip(),
        "payment_terms": os.environ.get(
            "MAANDELIJKSFACTUUR_PAYMENT_TERMS", CONFIG.payment_terms
        ).strip(),
    }
    name = seller["name"]
    address = seller["address"]
    if not name or not address:
        raise ValueError(
            "Set seller.name and seller.address in config.json, or configure "
            "MAANDELIJKSFACTUUR_SELLER_NAME and "
            "MAANDELIJKSFACTUUR_SELLER_ADDRESS."
        )
    return seller


def generate_invoice_pdf(invoice: dict[str, Any], output_dir: Path) -> Path:
    seller = _required_seller_details()
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_number = re.sub(r"[^A-Za-z0-9_-]", "_", invoice["invoice_number"])
    revision = int(invoice.get("revision", 0))
    pdf_path = output_dir / f"invoice-{safe_number}-v{revision}.pdf"

    styles = getSampleStyleSheet()
    title_style = styles["Title"]
    body_style = styles["BodyText"]
    elements: list[Any] = [
        Paragraph("FACTUUR", title_style),
        Spacer(1, 8 * mm),
    ]

    seller_lines = [escape(seller["name"]), *map(escape, seller["address"].splitlines())]
    for label, key in (("KvK", "kvk"), ("BTW-id", "vat_id"), ("IBAN", "iban")):
        if seller[key]:
            seller_lines.append(f"{label}: {escape(seller[key])}")
    seller_paragraph = Paragraph("<br/>".join(seller_lines), body_style)
    customer_lines = [
        escape(invoice["customer"]),
        *map(escape, invoice["customer_address"].splitlines()),
    ]
    customer_paragraph = Paragraph(
        "<b>Factuur aan</b><br/>" + "<br/>".join(customer_lines), body_style
    )
    heading_table = Table(
        [
            [seller_paragraph, customer_paragraph],
            [
                Paragraph(
                    f"<b>Factuurnummer:</b> {invoice['invoice_number']}<br/>"
                    f"<b>Factuurdatum:</b> {invoice['invoice_date'].strftime('%d-%m-%Y')}",
                    body_style,
                ),
                "",
            ],
        ],
        colWidths=[82 * mm, 82 * mm],
    )
    heading_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    elements.extend([heading_table, Spacer(1, 12 * mm)])

    line_table = Table(
        [
            ["Omschrijving", "Aantal", "Prijs", "BTW", "Bedrag"],
            [
                Paragraph(escape(invoice["description"]), body_style),
                f"{invoice['quantity']:.2f}",
                _euro(Decimal(invoice["unit_price"])),
                f"{Decimal(invoice['vat_percent']):.2f}%",
                _euro(Decimal(invoice["subtotal"])),
            ],
            ["", "", "", "Subtotaal", _euro(Decimal(invoice["subtotal"]))],
            ["", "", "", "BTW", _euro(Decimal(invoice["vat_amount"]))],
            ["", "", "", "Totaal", _euro(Decimal(invoice["total"]))],
        ],
        colWidths=[75 * mm, 18 * mm, 25 * mm, 20 * mm, 26 * mm],
        repeatRows=1,
    )
    line_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e9eef5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1b365d")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.HexColor("#8094ad")),
                ("LINEABOVE", (3, 4), (-1, 4), 0.6, colors.HexColor("#8094ad")),
                ("FONTNAME", (3, 4), (-1, 4), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    elements.extend(
        [
            line_table,
            Spacer(1, 12 * mm),
            Paragraph(escape(seller["payment_terms"]), body_style),
        ]
    )
    with tempfile.NamedTemporaryFile(
        prefix=".invoice-", suffix=".pdf", dir=output_dir, delete=False
    ) as temporary_file:
        temporary_path = Path(temporary_file.name)
    try:
        document = SimpleDocTemplate(
            str(temporary_path),
            pagesize=A4,
            rightMargin=20 * mm,
            leftMargin=20 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
            title=f"Invoice {invoice['invoice_number']}",
            author=seller["name"],
        )
        document.build(elements)
        os.replace(temporary_path, pdf_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    return pdf_path
