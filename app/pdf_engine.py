"""Deterministic PDF generation engine with pure-Python fallback and optional WeasyPrint backend.

Supports:
1. Structured JSON templates: 'invoice', 'receipt', 'report'.
2. HTML-to-PDF conversion (uses WeasyPrint when available, or built-in HTML parser + PDF 1.4 writer).
"""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import Any


PAGE_SIZES: dict[str, tuple[float, float]] = {
    "A4": (595.28, 841.89),
    "LETTER": (612.0, 792.0),
}

DEFAULT_ACCENT = (0.145, 0.388, 0.922)  # #2563eb


def _parse_hex_color(value: str | None, fallback: tuple[float, float, float] = DEFAULT_ACCENT) -> tuple[float, float, float]:
    """Parse #RRGGBB into normalized (r, g, b) floats in [0, 1]."""
    if not value or not isinstance(value, str):
        return fallback
    cleaned = value.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", cleaned):
        return fallback
    r = int(cleaned[0:2], 16) / 255.0
    g = int(cleaned[2:4], 16) / 255.0
    b = int(cleaned[4:6], 16) / 255.0
    return (round(r, 4), round(g, 4), round(b, 4))


def _encode_pdf_text(text: str) -> bytes:
    """Encode Unicode string into WinAnsi (cp1252) escaped PDF literal string bytes."""
    normalized = (
        text.replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2022", "*")
        .replace("\u00a0", " ")
    )
    raw = normalized.encode("cp1252", errors="replace")
    out = bytearray()
    for byte in raw:
        if byte in (40, 41, 92):  # '(', ')', '\'
            out.append(92)
        out.append(byte)
    return bytes(out)


def _estimate_text_width(text: str, font_size: float, font_key: str = "F1") -> float:
    """Approximate width in points for standard Type1 Helvetica/Courier fonts."""
    if font_key == "F3":  # Courier monospace
        return len(text) * font_size * 0.60
    narrow = set("ijlI1!|.,:;'` ")
    wide = set("mwMWGOQD@%&")
    total = 0.0
    for ch in text:
        if ch in narrow:
            total += 0.30
        elif ch in wide:
            total += 0.78
        elif ch.isupper():
            total += 0.66
        else:
            total += 0.53
    scale = 1.06 if font_key == "F2" else 1.0
    return total * font_size * scale


def _wrap_text(text: str, max_width: float, font_size: float, font_key: str = "F1") -> list[str]:
    """Word-wrap text to fit within max_width points."""
    if not text:
        return [""]
    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if _estimate_text_width(candidate, font_size, font_key) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        # Split an overly long single token if needed
        while _estimate_text_width(current, font_size, font_key) > max_width and len(current) > 4:
            cut = max(4, int(len(current) * max_width / _estimate_text_width(current, font_size, font_key)))
            lines.append(current[:cut])
            current = current[cut:]
        lines.append(current)
    return lines


def _format_money(amount: Any, currency: str = "ARS") -> str:
    """Format numeric amount with currency prefix."""
    try:
        val = float(amount)
    except (TypeError, ValueError):
        val = 0.0
    return f"{currency} {val:,.2f}"


class _PdfDocument:
    """Minimal, spec-compliant PDF 1.4 generator using standard Type1 fonts."""

    def __init__(self, page_size: str = "A4", title: str = "Document") -> None:
        size_key = (page_size or "A4").upper()
        self.width, self.height = PAGE_SIZES.get(size_key, PAGE_SIZES["A4"])
        self.margin_x = 46.0
        self.margin_top = 48.0
        self.margin_bottom = 52.0
        self.content_width = self.width - 2 * self.margin_x
        self.title = title
        self.pages: list[list[bytes]] = [[]]
        self.y = self.height - self.margin_top

    @property
    def _cmds(self) -> list[bytes]:
        return self.pages[-1]

    def new_page(self) -> None:
        self.pages.append([])
        self.y = self.height - self.margin_top

    def ensure_space(self, needed_height: float) -> None:
        if self.y - needed_height < self.margin_bottom:
            self.new_page()

    def draw_rect(
        self,
        x: float,
        y_bottom: float,
        w: float,
        h: float,
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_width: float = 0.75,
    ) -> None:
        parts: list[str] = ["q"]
        if fill_rgb is not None:
            parts.append(f"{fill_rgb[0]:.4f} {fill_rgb[1]:.4f} {fill_rgb[2]:.4f} rg")
        if stroke_rgb is not None:
            parts.append(f"{line_width:.2f} w {stroke_rgb[0]:.4f} {stroke_rgb[1]:.4f} {stroke_rgb[2]:.4f} RG")
        op = "B" if (fill_rgb and stroke_rgb) else ("f" if fill_rgb else "S")
        parts.append(f"{x:.2f} {y_bottom:.2f} {w:.2f} {h:.2f} re {op} Q")
        self._cmds.append(" ".join(parts).encode("ascii"))

    def draw_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        rgb: tuple[float, float, float] = (0.82, 0.85, 0.89),
        line_width: float = 0.75,
    ) -> None:
        cmd = (
            f"q {line_width:.2f} w {rgb[0]:.4f} {rgb[1]:.4f} {rgb[2]:.4f} RG "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"
        )
        self._cmds.append(cmd.encode("ascii"))

    def draw_text(
        self,
        x: float,
        y: float,
        text: str,
        font_size: float = 10.0,
        font_key: str = "F1",
        rgb: tuple[float, float, float] = (0.10, 0.12, 0.16),
        align: str = "left",
    ) -> None:
        if not text:
            return
        draw_x = x
        if align == "right":
            draw_x = x - _estimate_text_width(text, font_size, font_key)
        elif align == "center":
            draw_x = x - (_estimate_text_width(text, font_size, font_key) / 2.0)
        encoded = _encode_pdf_text(text)
        prefix = (
            f"q {rgb[0]:.4f} {rgb[1]:.4f} {rgb[2]:.4f} rg "
            f"BT /{font_key} {font_size:.2f} Tf 1 0 0 1 {draw_x:.2f} {y:.2f} Tm ("
        ).encode("ascii")
        suffix = b") Tj ET Q"
        self._cmds.append(prefix + encoded + suffix)

    def draw_wrapped(
        self,
        text: str,
        x: float | None = None,
        max_width: float | None = None,
        font_size: float = 10.0,
        leading: float | None = None,
        font_key: str = "F1",
        rgb: tuple[float, float, float] = (0.14, 0.16, 0.21),
        space_after: float = 4.0,
    ) -> None:
        x_pos = self.margin_x if x is None else x
        width = self.content_width if max_width is None else max_width
        step = leading if leading is not None else font_size * 1.42
        lines = _wrap_text(text, width, font_size, font_key)
        for line in lines:
            self.ensure_space(step)
            self.y -= step
            self.draw_text(x_pos, self.y, line, font_size=font_size, font_key=font_key, rgb=rgb)
        self.y -= space_after

    def draw_table(
        self,
        headers: list[str],
        rows: list[list[Any]],
        col_widths: list[float] | None = None,
        alignments: list[str] | None = None,
        accent: tuple[float, float, float] = DEFAULT_ACCENT,
    ) -> None:
        if not headers:
            return
        n_cols = len(headers)
        if col_widths is None:
            col_widths = [self.content_width / n_cols] * n_cols
        if alignments is None:
            alignments = ["left"] * n_cols

        def _render_header() -> None:
            header_h = 24.0
            self.ensure_space(header_h + 22.0)
            self.y -= header_h
            self.draw_rect(self.margin_x, self.y, sum(col_widths), header_h, fill_rgb=accent)
            cx = self.margin_x
            for idx, title in enumerate(headers):
                w = col_widths[idx]
                al = alignments[idx] if idx < len(alignments) else "left"
                tx = cx + w - 8.0 if al == "right" else cx + 8.0
                self.draw_text(
                    tx,
                    self.y + 8.0,
                    str(title),
                    font_size=9.0,
                    font_key="F2",
                    rgb=(1.0, 1.0, 1.0),
                    align=al,
                )
                cx += w

        _render_header()

        for r_idx, row in enumerate(rows):
            wrapped_cells: list[list[str]] = []
            max_lines = 1
            for c_idx in range(n_cols):
                val = str(row[c_idx]) if c_idx < len(row) else ""
                cell_lines = _wrap_text(val, max(20.0, col_widths[c_idx] - 16.0), 9.2, "F1")
                wrapped_cells.append(cell_lines)
                max_lines = max(max_lines, len(cell_lines))

            row_h = max(22.0, max_lines * 13.0 + 9.0)
            if self.y - row_h < self.margin_bottom:
                self.new_page()
                _render_header()

            self.y -= row_h
            bg = (0.97, 0.98, 0.995) if r_idx % 2 == 1 else (1.0, 1.0, 1.0)
            self.draw_rect(
                self.margin_x,
                self.y,
                sum(col_widths),
                row_h,
                fill_rgb=bg,
                stroke_rgb=(0.88, 0.90, 0.94),
                line_width=0.5,
            )

            cx = self.margin_x
            for c_idx in range(n_cols):
                w = col_widths[c_idx]
                al = alignments[c_idx] if c_idx < len(alignments) else "left"
                tx = cx + w - 8.0 if al == "right" else cx + 8.0
                line_y = self.y + row_h - 14.0
                for line in wrapped_cells[c_idx]:
                    self.draw_text(tx, line_y, line, font_size=9.2, font_key="F1", rgb=(0.15, 0.18, 0.24), align=al)
                    line_y -= 13.0
                cx += w
        self.y -= 10.0

    def add_footers(self, footer_note: str = "Generado con DocuForge PDF API") -> None:
        total = len(self.pages)
        for idx, cmds in enumerate(self.pages, start=1):
            # Temporarily append to that page's command stream
            saved_pages = self.pages
            self.pages = [cmds]
            self.draw_line(self.margin_x, 36.0, self.width - self.margin_x, 36.0, rgb=(0.86, 0.88, 0.92), line_width=0.5)
            self.draw_text(self.margin_x, 22.0, footer_note, font_size=8.0, font_key="F1", rgb=(0.45, 0.49, 0.56))
            self.draw_text(
                self.width - self.margin_x,
                22.0,
                f"Página {idx} de {total}",
                font_size=8.0,
                font_key="F1",
                rgb=(0.45, 0.49, 0.56),
                align="right",
            )
            self.pages = saved_pages

    def build_bytes(self) -> bytes:
        self.add_footers()

        objects: list[bytes] = []

        # 1: Catalog, 2: Pages, 3: F1 Helvetica, 4: F2 Helvetica-Bold, 5: F3 Courier
        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        page_obj_ids: list[int] = []
        next_obj_id = 6
        page_entries: list[tuple[int, int, bytes]] = []

        for page_cmds in self.pages:
            stream_data = b"\n".join(page_cmds) + b"\n"
            page_id = next_obj_id
            content_id = next_obj_id + 1
            next_obj_id += 2
            page_obj_ids.append(page_id)
            page_entries.append((page_id, content_id, stream_data))

        kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
        objects.append(f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_obj_ids)} >>".encode("ascii"))
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")

        for page_id, content_id, stream_data in page_entries:
            page_dict = (
                f"<< /Type /Page /Parent 2 0 R "
                f"/MediaBox [0 0 {self.width:.2f} {self.height:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
            objects.append(page_dict)
            content_obj = (
                f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
                + stream_data
                + b"endstream"
            )
            objects.append(content_obj)

        output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for idx, obj_body in enumerate(objects, start=1):
            offsets.append(len(output))
            output.extend(f"{idx} 0 obj\n".encode("ascii"))
            output.extend(obj_body)
            output.extend(b"\nendobj\n")

        xref_offset = len(output)
        output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        output.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            output.extend(f"{off:010d} 00000 n \n".encode("ascii"))

        output.extend(
            (
                f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_offset}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(output)


def _render_invoice(data: dict[str, Any], page_size: str) -> bytes:
    accent = _parse_hex_color(data.get("accent_color"))
    currency = str(data.get("currency") or "ARS")
    company = data.get("company") or {}
    customer = data.get("customer") or {}
    items = data.get("items") or []

    doc = _PdfDocument(page_size=page_size, title=f"Factura {data.get('invoice_number', '')}")

    # Top brand header bar
    bar_h = 64.0
    doc.y -= bar_h
    doc.draw_rect(doc.margin_x, doc.y, doc.content_width, bar_h, fill_rgb=accent)
    doc.draw_text(doc.margin_x + 18, doc.y + 36, str(company.get("name") or "Mi Empresa S.A."), font_size=18, font_key="F2", rgb=(1, 1, 1))
    doc.draw_text(doc.margin_x + 18, doc.y + 18, str(company.get("email") or ""), font_size=9.5, font_key="F1", rgb=(0.9, 0.94, 1.0))
    doc.draw_text(doc.width - doc.margin_x - 18, doc.y + 36, "FACTURA", font_size=18, font_key="F2", rgb=(1, 1, 1), align="right")
    doc.draw_text(
        doc.width - doc.margin_x - 18,
        doc.y + 18,
        f"N° {data.get('invoice_number') or '0001-00000001'}",
        font_size=10,
        font_key="F2",
        rgb=(0.92, 0.96, 1.0),
        align="right",
    )

    doc.y -= 20.0

    # Two-column metadata block: Issuer/Client on left, Dates on right
    block_top = doc.y
    left_w = doc.content_width * 0.56
    right_x = doc.margin_x + left_w + 18.0
    right_w = doc.content_width - left_w - 18.0

    doc.draw_text(doc.margin_x, block_top, "FACTURAR A", font_size=8.5, font_key="F2", rgb=accent)
    doc.draw_text(right_x, block_top, "DETALLES DEL COMPROBANTE", font_size=8.5, font_key="F2", rgb=accent)

    doc.y = block_top - 4.0
    doc.draw_wrapped(str(customer.get("name") or "Cliente Final"), x=doc.margin_x, max_width=left_w, font_size=11, font_key="F2", space_after=1)
    if customer.get("tax_id"):
        doc.draw_wrapped(f"CUIT / ID Fiscal: {customer['tax_id']}", x=doc.margin_x, max_width=left_w, font_size=9.2, rgb=(0.35, 0.39, 0.46), space_after=1)
    if customer.get("address"):
        doc.draw_wrapped(str(customer["address"]), x=doc.margin_x, max_width=left_w, font_size=9.2, rgb=(0.35, 0.39, 0.46), space_after=1)
    if customer.get("email"):
        doc.draw_wrapped(str(customer["email"]), x=doc.margin_x, max_width=left_w, font_size=9.2, rgb=(0.35, 0.39, 0.46), space_after=1)
    left_end_y = doc.y

    doc.y = block_top - 4.0
    doc.draw_wrapped(f"Fecha de emisión: {data.get('date') or '-'}", x=right_x, max_width=right_w, font_size=9.5, space_after=2)
    doc.draw_wrapped(f"Vencimiento: {data.get('due_date') or '-'}", x=right_x, max_width=right_w, font_size=9.5, space_after=2)
    if company.get("tax_id"):
        doc.draw_wrapped(f"CUIT Emisor: {company['tax_id']}", x=right_x, max_width=right_w, font_size=9.5, space_after=2)
    if company.get("address"):
        doc.draw_wrapped(f"Dirección: {company['address']}", x=right_x, max_width=right_w, font_size=9.0, rgb=(0.35, 0.39, 0.46), space_after=2)

    doc.y = min(left_end_y, doc.y) - 14.0

    # Items table
    rows: list[list[Any]] = []
    subtotal = 0.0
    for item in items:
        desc = str(item.get("description") or "Servicio")
        qty = float(item.get("quantity") or 1)
        unit_price = float(item.get("unit_price") or 0)
        line_total = qty * unit_price
        subtotal += line_total
        qty_str = f"{qty:g}"
        rows.append([desc, qty_str, _format_money(unit_price, currency), _format_money(line_total, currency)])

    if not rows:
        rows.append(["Sin ítems declarados", "0", _format_money(0, currency), _format_money(0, currency)])

    w_desc = doc.content_width * 0.48
    w_qty = doc.content_width * 0.12
    w_unit = doc.content_width * 0.20
    w_total = doc.content_width * 0.20
    doc.draw_table(
        headers=["Descripción", "Cant.", "Precio Unit.", "Total"],
        rows=rows,
        col_widths=[w_desc, w_qty, w_unit, w_total],
        alignments=["left", "right", "right", "right"],
        accent=accent,
    )

    # Totals summary box on the right
    discount = float(data.get("discount") or 0.0)
    tax_rate = float(data.get("tax_rate") or 0.0)
    taxable = max(0.0, subtotal - discount)
    tax_amount = taxable * (tax_rate / 100.0)
    grand_total = taxable + tax_amount

    doc.ensure_space(90.0)
    summary_w = 220.0
    sx = doc.width - doc.margin_x - summary_w
    doc.y -= 4.0
    doc.draw_text(sx, doc.y, "Subtotal", font_size=9.5, rgb=(0.35, 0.39, 0.46))
    doc.draw_text(doc.width - doc.margin_x, doc.y, _format_money(subtotal, currency), font_size=9.5, align="right")
    doc.y -= 16.0

    if discount > 0:
        doc.draw_text(sx, doc.y, "Descuento", font_size=9.5, rgb=(0.35, 0.39, 0.46))
        doc.draw_text(doc.width - doc.margin_x, doc.y, f"-{_format_money(discount, currency)}", font_size=9.5, align="right")
        doc.y -= 16.0

    doc.draw_text(sx, doc.y, f"Impuestos ({tax_rate:g}%)", font_size=9.5, rgb=(0.35, 0.39, 0.46))
    doc.draw_text(doc.width - doc.margin_x, doc.y, _format_money(tax_amount, currency), font_size=9.5, align="right")
    doc.y -= 26.0

    doc.draw_rect(sx - 8, doc.y - 6, summary_w + 8, 24, fill_rgb=accent)
    doc.draw_text(sx, doc.y + 2, "TOTAL", font_size=11, font_key="F2", rgb=(1, 1, 1))
    doc.draw_text(doc.width - doc.margin_x - 6, doc.y + 2, _format_money(grand_total, currency), font_size=11, font_key="F2", rgb=(1, 1, 1), align="right")
    doc.y -= 28.0

    notes = data.get("notes")
    if notes:
        doc.draw_line(doc.margin_x, doc.y, doc.width - doc.margin_x, doc.y)
        doc.y -= 14.0
        doc.draw_text(doc.margin_x, doc.y, "NOTAS Y CONDICIONES", font_size=8.5, font_key="F2", rgb=accent)
        doc.draw_wrapped(str(notes), font_size=9.2, rgb=(0.32, 0.36, 0.42))

    return doc.build_bytes()


def _render_receipt(data: dict[str, Any], page_size: str) -> bytes:
    accent = _parse_hex_color(data.get("accent_color"), fallback=(0.06, 0.62, 0.44))
    currency = str(data.get("currency") or "ARS")
    doc = _PdfDocument(page_size=page_size, title=f"Recibo {data.get('receipt_number', '')}")

    doc.y -= 58.0
    doc.draw_rect(doc.margin_x, doc.y, doc.content_width, 58.0, fill_rgb=accent)
    doc.draw_text(doc.margin_x + 18, doc.y + 34, "RECIBO DE PAGO", font_size=18, font_key="F2", rgb=(1, 1, 1))
    doc.draw_text(doc.margin_x + 18, doc.y + 15, str(data.get("issuer_name") or "DocuForge Commerce"), font_size=10, rgb=(0.9, 1.0, 0.96))
    doc.draw_text(
        doc.width - doc.margin_x - 18,
        doc.y + 26,
        f"N° {data.get('receipt_number') or 'REC-0001'}",
        font_size=12,
        font_key="F2",
        rgb=(1, 1, 1),
        align="right",
    )

    doc.y -= 32.0
    box_h = 74.0
    doc.draw_rect(doc.margin_x, doc.y - box_h + 12, doc.content_width, box_h, fill_rgb=(0.95, 0.98, 0.97), stroke_rgb=(0.80, 0.90, 0.86))
    doc.draw_text(doc.margin_x + 18, doc.y - 12, "MONTO RECIBIDO", font_size=9, font_key="F2", rgb=accent)
    doc.draw_text(
        doc.margin_x + 18,
        doc.y - 40,
        _format_money(data.get("amount") or 0, currency),
        font_size=22,
        font_key="F2",
        rgb=(0.08, 0.12, 0.16),
    )
    doc.draw_text(
        doc.width - doc.margin_x - 18,
        doc.y - 26,
        f"Fecha: {data.get('date') or '-'}",
        font_size=10,
        rgb=(0.30, 0.35, 0.40),
        align="right",
    )
    doc.y -= box_h + 16.0

    details = [
        ["Pagador", str(data.get("payer_name") or "-")],
        ["Email", str(data.get("payer_email") or "-")],
        ["Método de pago", str(data.get("payment_method") or "Mercado Pago")],
        ["Referencia", str(data.get("reference") or "-")],
        ["Concepto", str(data.get("concept") or "Pago de servicios")],
    ]
    doc.draw_table(
        headers=["Campo", "Detalle"],
        rows=details,
        col_widths=[doc.content_width * 0.32, doc.content_width * 0.68],
        accent=accent,
    )

    if data.get("notes"):
        doc.y -= 6.0
        doc.draw_text(doc.margin_x, doc.y, "OBSERVACIONES", font_size=8.5, font_key="F2", rgb=accent)
        doc.draw_wrapped(str(data["notes"]), font_size=9.5, rgb=(0.32, 0.36, 0.42))

    return doc.build_bytes()


def _render_report(data: dict[str, Any], page_size: str) -> bytes:
    accent = _parse_hex_color(data.get("accent_color"))
    doc = _PdfDocument(page_size=page_size, title=str(data.get("title") or "Reporte"))

    doc.draw_text(doc.margin_x, doc.y - 22, str(data.get("title") or "Reporte Ejecutivo"), font_size=20, font_key="F2", rgb=(0.09, 0.11, 0.16))
    doc.y -= 30.0
    subtitle = data.get("subtitle") or ""
    meta = " | ".join(part for part in [subtitle, data.get("author"), data.get("date")] if part)
    if meta:
        doc.draw_wrapped(meta, font_size=9.5, rgb=(0.42, 0.46, 0.54), space_after=6)
    doc.draw_line(doc.margin_x, doc.y, doc.width - doc.margin_x, doc.y, rgb=accent, line_width=1.5)
    doc.y -= 16.0

    if data.get("summary"):
        doc.draw_text(doc.margin_x, doc.y, "RESUMEN EJECUTIVO", font_size=9, font_key="F2", rgb=accent)
        doc.draw_wrapped(str(data["summary"]), font_size=10, space_after=10)

    metrics = data.get("metrics") or []
    if metrics:
        doc.ensure_space(68.0)
        count = min(len(metrics), 4)
        gap = 10.0
        card_w = (doc.content_width - gap * (count - 1)) / count
        card_h = 54.0
        doc.y -= card_h
        for i, m in enumerate(metrics[:4]):
            cx = doc.margin_x + i * (card_w + gap)
            doc.draw_rect(cx, doc.y, card_w, card_h, fill_rgb=(0.96, 0.97, 0.99), stroke_rgb=(0.85, 0.88, 0.94))
            doc.draw_text(cx + 10, doc.y + 36, str(m.get("label") or "")[:24], font_size=8.2, font_key="F2", rgb=(0.42, 0.46, 0.54))
            doc.draw_text(cx + 10, doc.y + 14, str(m.get("value") or "-")[:18], font_size=15, font_key="F2", rgb=accent)
        doc.y -= 18.0

    table = data.get("table") or {}
    if table.get("headers"):
        doc.draw_table(headers=table["headers"], rows=table.get("rows") or [], accent=accent)

    for section in data.get("sections") or []:
        doc.ensure_space(40.0)
        doc.draw_text(doc.margin_x, doc.y - 6, str(section.get("heading") or "Sección"), font_size=12, font_key="F2", rgb=(0.12, 0.15, 0.22))
        doc.y -= 12.0
        doc.draw_wrapped(str(section.get("body") or ""), font_size=10, space_after=10)

    return doc.build_bytes()


class _SimpleHtmlCollector(HTMLParser):
    """Lightweight HTML parser that turns basic tags into structured PDF drawing blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, Any]] = []
        self._skip_depth = 0
        self._current_tag = "p"
        self._buf: list[str] = []
        self._in_table = False
        self._table_headers: list[str] = []
        self._table_rows: list[list[str]] = []
        self._current_row: list[str] = []
        self._in_cell = False
        self._cell_is_header = False
        self._cell_buf: list[str] = []
        self._list_counter = 0
        self._list_ordered = False

    def _flush_text(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf.clear()
        if text:
            self.blocks.append((self._current_tag, text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "head"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in ("h1", "h2", "h3", "h4", "p", "pre"):
            self._flush_text()
            self._current_tag = tag
        elif tag == "ul":
            self._flush_text()
            self._list_ordered = False
            self._list_counter = 0
        elif tag == "ol":
            self._flush_text()
            self._list_ordered = True
            self._list_counter = 0
        elif tag == "li":
            self._flush_text()
            self._list_counter += 1
            self._current_tag = f"li:{self._list_counter}" if self._list_ordered else "li:*"
        elif tag == "hr":
            self._flush_text()
            self.blocks.append(("hr", None))
        elif tag == "br":
            self._buf.append("\n")
        elif tag == "table":
            self._flush_text()
            self._in_table = True
            self._table_headers = []
            self._table_rows = []
        elif tag == "tr" and self._in_table:
            self._current_row = []
        elif tag in ("th", "td") and self._in_table:
            self._in_cell = True
            self._cell_is_header = tag == "th"
            self._cell_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "head") and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in ("h1", "h2", "h3", "h4", "p", "li", "pre"):
            self._flush_text()
            self._current_tag = "p"
        elif tag in ("th", "td") and self._in_table and self._in_cell:
            cell_txt = re.sub(r"\s+", " ", "".join(self._cell_buf)).strip()
            self._current_row.append(cell_txt)
            self._in_cell = False
        elif tag == "tr" and self._in_table:
            if self._current_row:
                if self._cell_is_header and not self._table_headers:
                    self._table_headers = self._current_row
                else:
                    self._table_rows.append(self._current_row)
            self._current_row = []
        elif tag == "table" and self._in_table:
            self._in_table = False
            if not self._table_headers and self._table_rows:
                self._table_headers = self._table_rows[0]
                self._table_rows = self._table_rows[1:]
            if self._table_headers:
                self.blocks.append(("table", (self._table_headers, self._table_rows)))

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_cell:
            self._cell_buf.append(data)
        else:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush_text()


def render_template_pdf(template_name: str, data: dict[str, Any], page_size: str = "A4") -> bytes:
    """Render a named JSON template into PDF bytes."""
    tpl = (template_name or "").strip().lower()
    if tpl == "invoice":
        return _render_invoice(data, page_size)
    if tpl == "receipt":
        return _render_receipt(data, page_size)
    if tpl == "report":
        return _render_report(data, page_size)
    raise ValueError(f"Plantilla desconocida: '{template_name}'. Usa: invoice, receipt, report.")


def render_html_pdf(html_content: str, page_size: str = "A4", backend: str = "auto") -> tuple[bytes, str]:
    """Render HTML string into PDF bytes. Returns (pdf_bytes, backend_used)."""
    if not html_content or not html_content.strip():
        raise ValueError("El contenido HTML no puede estar vacío.")

    selected = (backend or "auto").strip().lower()
    if selected in ("auto", "weasyprint"):
        try:
            import weasyprint  # type: ignore

            css_page = f"@page {{ size: {page_size}; margin: 18mm; }}"
            pdf_bytes = weasyprint.HTML(string=html_content).write_pdf(
                stylesheets=[weasyprint.CSS(string=css_page)]
            )
            return pdf_bytes, "weasyprint"
        except ImportError:
            if selected == "weasyprint":
                raise RuntimeError("El backend 'weasyprint' no está instalado en este entorno.")

    collector = _SimpleHtmlCollector()
    collector.feed(html_lib.unescape(html_content) if "<" not in html_content else html_content)
    collector.close()

    doc = _PdfDocument(page_size=page_size, title="HTML Document")
    for kind, payload in collector.blocks:
        if kind == "h1":
            doc.draw_wrapped(payload, font_size=18, font_key="F2", rgb=(0.08, 0.11, 0.17), space_after=8)
        elif kind == "h2":
            doc.draw_wrapped(payload, font_size=14, font_key="F2", rgb=DEFAULT_ACCENT, space_after=6)
        elif kind in ("h3", "h4"):
            doc.draw_wrapped(payload, font_size=11.5, font_key="F2", rgb=(0.18, 0.22, 0.28), space_after=4)
        elif kind == "pre":
            doc.draw_wrapped(payload, font_size=9.0, font_key="F3", rgb=(0.15, 0.18, 0.22), space_after=6)
        elif kind.startswith("li:"):
            marker = "•" if kind == "li:*" else f"{kind.split(':', 1)[1]}."
            doc.draw_wrapped(f"{marker} {payload}", x=doc.margin_x + 12, max_width=doc.content_width - 12, font_size=10, space_after=3)
        elif kind == "hr":
            doc.ensure_space(14)
            doc.y -= 6
            doc.draw_line(doc.margin_x, doc.y, doc.width - doc.margin_x, doc.y)
            doc.y -= 10
        elif kind == "table":
            headers, rows = payload
            doc.draw_table(headers=headers, rows=rows)
        else:
            doc.draw_wrapped(payload, font_size=10, space_after=6)

    if not collector.blocks:
        doc.draw_wrapped(re.sub(r"<[^>]+>", " ", html_content).strip() or "Documento vacío", font_size=10)

    return doc.build_bytes(), "pure_python"
