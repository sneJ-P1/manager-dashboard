from __future__ import annotations

import html
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from report_data import ReportData, ReportError


TZ = ZoneInfo("Europe/Moscow")
NAVY = colors.HexColor("#17324D")
BLUE = colors.HexColor("#176B87")
PALE_BLUE = colors.HexColor("#EAF3F7")
PALE_YELLOW = colors.HexColor("#FFF3C4")
INK = colors.HexColor("#243746")
MUTED = colors.HexColor("#607481")
LINE = colors.HexColor("#D7E1E7")

DETAIL_FIELDS = (
    ("Статус", "topic_status"),
    ("Краткая сводка", "short_status"),
    ("Основание", "basis"),
    ("Краткое описание", "description"),
)


def _text(value: Any) -> str:
    if value is None or str(value).strip() == "":
        return "Не указано"
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    return str(value).strip()


def _same_value(left: Any, right: Any) -> bool:
    return ("" if left is None else str(left).strip()) == (
        "" if right is None else str(right).strip()
    )


def _escaped(value: Any) -> str:
    return html.escape(_text(value)).replace("\n", "<br/>")


def _register_fonts() -> None:
    if "ManagerSans" in pdfmetrics.getRegisteredFontNames():
        return
    font_dir = Path("/usr/share/fonts/truetype/dejavu")
    regular = font_dir / "DejaVuSans.ttf"
    bold = font_dir / "DejaVuSans-Bold.ttf"
    if not regular.is_file() or not bold.is_file():
        raise ReportError("report_font_unavailable")
    pdfmetrics.registerFont(TTFont("ManagerSans", str(regular)))
    pdfmetrics.registerFont(TTFont("ManagerSans-Bold", str(bold)))
    pdfmetrics.registerFontFamily(
        "ManagerSans", normal="ManagerSans", bold="ManagerSans-Bold",
        italic="ManagerSans", boldItalic="ManagerSans-Bold",
    )


def _styles() -> dict[str, ParagraphStyle]:
    body = ParagraphStyle(
        "Body", fontName="ManagerSans", fontSize=8.5, leading=12,
        textColor=INK, spaceAfter=2,
    )
    return {
        "title": ParagraphStyle(
            "Title", parent=body, fontName="ManagerSans-Bold", fontSize=21,
            leading=26, textColor=NAVY, spaceAfter=7,
        ),
        "subtitle": ParagraphStyle(
            "Subtitle", parent=body, fontSize=10, leading=15, textColor=MUTED,
            spaceAfter=8,
        ),
        "section": ParagraphStyle(
            "Section", parent=body, fontName="ManagerSans-Bold", fontSize=13,
            leading=17, textColor=NAVY, spaceBefore=7, spaceAfter=7,
        ),
        "object": ParagraphStyle(
            "Object", parent=body, fontName="ManagerSans-Bold", fontSize=12,
            leading=16, textColor=BLUE, spaceBefore=2, spaceAfter=6,
        ),
        "table_object": ParagraphStyle(
            "TableObject", parent=body, fontName="ManagerSans-Bold", fontSize=9.5,
            leading=12, textColor=BLUE,
        ),
        "cell": body,
        "cell_bold": ParagraphStyle(
            "CellBold", parent=body, fontName="ManagerSans-Bold", textColor=NAVY,
        ),
        "cell_changed": ParagraphStyle(
            "CellChanged", parent=body, fontName="ManagerSans-Bold", textColor=BLUE,
        ),
        "small": ParagraphStyle(
            "Small", parent=body, fontSize=7.5, leading=10, textColor=MUTED,
        ),
        "notice": ParagraphStyle(
            "Notice", parent=body, fontName="ManagerSans-Bold", fontSize=9,
            leading=13, textColor=NAVY,
        ),
        "table_header": ParagraphStyle(
            "TableHeader", parent=body, fontName="ManagerSans-Bold",
            textColor=colors.white, fontSize=8, leading=10,
        ),
        "kpi_label": ParagraphStyle(
            "KpiLabel", parent=body, fontName="ManagerSans-Bold", fontSize=7,
            leading=9, textColor=MUTED, alignment=TA_CENTER,
        ),
        "kpi_value": ParagraphStyle(
            "KpiValue", parent=body, fontName="ManagerSans-Bold", fontSize=15,
            leading=18, textColor=NAVY, alignment=TA_CENTER,
        ),
    }


def format_msk(value: date | datetime | None) -> str:
    if value is None:
        return "Не указано"
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo("UTC"))
        return value.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def _changed_value(old: Any, new: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(
        f"<b>Было:</b> {_escaped(old)}<br/><b>Стало:</b> {_escaped(new)}", style
    )


def _main_changes(
    data: ReportData, summary_fields: tuple[tuple[str, str], ...]
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for item in data.objects:
        previous = data.previous_objects.get(item["object_id"])
        if previous is None and data.previous_week is not None:
            changes.append(
                {"title": item["title"], "field": "Объект добавлен", "old": "—", "new": "В отчёте"}
            )
            continue
        if previous is None:
            continue
        for label, key in summary_fields:
            if not _same_value(previous.get(key), item.get(key)):
                changes.append(
                    {
                        "title": item["title"],
                        "field": label,
                        "old": previous.get(key),
                        "new": item.get(key),
                    }
                )
    return changes


def _header_footer(is_simulated: bool, generated_at: datetime):
    def draw(canvas, doc):
        canvas.saveState()
        width, height = A4
        canvas.setFillColor(NAVY)
        canvas.rect(0, height - 17 * mm, width, 17 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont("ManagerSans-Bold", 8)
        canvas.drawString(17 * mm, height - 10.5 * mm, "ОБЗОР ИНФРАСТРУКТУРНЫХ ОБЪЕКТОВ")
        if is_simulated:
            canvas.setFillColor(colors.HexColor("#FFE08A"))
            canvas.drawRightString(width - 17 * mm, height - 10.5 * mm, "ТЕСТОВАЯ ДОСТАВКА")
        canvas.setStrokeColor(LINE)
        canvas.line(17 * mm, 13 * mm, width - 17 * mm, 13 * mm)
        canvas.setFillColor(MUTED)
        canvas.setFont("ManagerSans", 7)
        footer = "Сформировано " + generated_at.astimezone(TZ).strftime("%d.%m.%Y %H:%M МСК")
        if is_simulated:
            footer += " · Реальное письмо не отправлялось"
        canvas.drawString(17 * mm, 8 * mm, footer)
        canvas.drawRightString(width - 17 * mm, 8 * mm, f"Стр. {doc.page}")
        canvas.restoreState()
    return draw


def build_pdf(
    data: ReportData,
    pdf_path: Path,
    is_simulated: bool,
    summary_fields: tuple[tuple[str, str], ...],
) -> int:
    _register_fonts()
    styles = _styles()
    now = datetime.now(TZ)
    story: list[Any] = []
    story.append(Paragraph("Еженедельный обзор объектов", styles["title"]))
    story.append(
        Paragraph(
            f"Отчётная неделя: <b>{format_msk(data.report_week)}</b>"
            f" &nbsp;&nbsp; Состояние на: <b>{format_msk(data.as_of_date)}</b>"
            f" &nbsp;&nbsp; Редакция: <b>{data.revision}</b>",
            styles["subtitle"],
        )
    )
    def requires_attention(item: dict) -> bool:
        # Match v_attention_current for each contract, never a substring.
        attrs = item.get("source_attributes") or {}
        status = item.get("topic_status") or ""
        if attrs:
            return attrs.get("active") == "Да" and status == "Нужно решение"
        return status.strip(" ").lower() == "требует внимания"

    attention = sum(requires_attention(item) for item in data.objects)
    kpi_data = [[
        Paragraph(str(len(data.objects)), styles["kpi_value"]),
        Paragraph(str(attention), styles["kpi_value"]),
        Paragraph(str(len(_main_changes(data, summary_fields))), styles["kpi_value"]),
    ], [
        Paragraph("ОБЪЕКТОВ", styles["kpi_label"]),
        Paragraph("ТРЕБУЮТ ВНИМАНИЯ", styles["kpi_label"]),
        Paragraph("ИЗМЕНЕНИЙ В СВОДКЕ", styles["kpi_label"]),
    ]]
    kpis = Table(kpi_data, colWidths=[58 * mm, 58 * mm, 58 * mm], rowHeights=[9 * mm, 8 * mm])
    kpis.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PALE_BLUE),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.extend([kpis, Spacer(1, 10), Paragraph("Главное за неделю", styles["section"])])

    changes = _main_changes(data, summary_fields)
    if data.previous_week is None:
        story.append(
            Paragraph(
                "Сравнение с предыдущей неделей недоступно: опубликованного среза за "
                f"{format_msk(data.report_week - timedelta(days=7))} нет.",
                styles["notice"],
            )
        )
    elif not changes:
        story.append(Paragraph("Изменений статуса и краткой сводки не обнаружено.", styles["notice"]))
    else:
        rows = [[
            Paragraph(label, styles["table_header"])
            for label in ("Объект", "Показатель", "Было", "Стало")
        ]]
        for change in changes:
            rows.append([
                Paragraph(_escaped(change["title"]), styles["cell_bold"]),
                Paragraph(_escaped(change["field"]), styles["cell"]),
                Paragraph(_escaped(change["old"]), styles["cell"]),
                Paragraph(f"<b>{_escaped(change['new'])}</b>", styles["cell_changed"]),
            ])
        table = Table(rows, colWidths=[54 * mm, 36 * mm, 44 * mm, 42 * mm], repeatRows=1, splitByRow=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), BLUE),
            ("BACKGROUND", (0, 1), (-1, -1), PALE_YELLOW),
            ("GRID", (0, 0), (-1, -1), 0.4, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        story.extend([table, Spacer(1, 8)])

    story.append(Paragraph("Сводка по объектам", styles["section"]))
    for index, item in enumerate(data.objects):
        if index:
            story.append(PageBreak())
        previous = data.previous_objects.get(item["object_id"])
        field_rows = [
            [
                Paragraph(_escaped(item["title"]), styles["table_object"]),
                Paragraph("Основные показатели", styles["small"]),
            ],
            [
                Paragraph("Показатель", styles["table_header"]),
                Paragraph("Текущее значение", styles["table_header"]),
            ],
        ]
        changed_rows: list[int] = []
        for label, key in DETAIL_FIELDS:
            current_value = item.get(key)
            old_value = previous.get(key) if previous else None
            did_change = previous is not None and not _same_value(old_value, current_value)
            if did_change:
                value_cell = _changed_value(old_value, current_value, styles["cell_changed"])
                changed_rows.append(len(field_rows))
            else:
                value_cell = Paragraph(_escaped(current_value), styles["cell"])
            field_rows.append([
                Paragraph(_escaped(label), styles["cell_bold"]), value_cell,
            ])
        field_table = Table(field_rows, colWidths=[49 * mm, 127 * mm], repeatRows=2, splitByRow=1)
        field_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.white),
            ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
            ("BACKGROUND", (0, 1), (-1, 1), BLUE),
            ("BACKGROUND", (0, 2), (0, -1), PALE_BLUE),
            ("GRID", (0, 0), (-1, -1), 0.4, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]
        field_style.extend(("BACKGROUND", (0, row), (-1, row), PALE_YELLOW) for row in changed_rows)
        field_table.setStyle(TableStyle(field_style))
        story.extend([field_table, Spacer(1, 6)])

        current_blocks = {block["block_key"]: block for block in data.blocks.get(item["object_id"], [])}
        old_blocks = {block["block_key"]: block for block in data.previous_blocks.get(item["object_id"], [])}
        block_keys = sorted(
            set(current_blocks) | set(old_blocks),
            key=lambda key: (current_blocks.get(key) or old_blocks[key])["position"],
        )
        block_rows = [
            [
                Paragraph(_escaped(item["title"]), styles["table_object"]),
                Paragraph("Разделы статуса", styles["small"]),
            ],
            [
                Paragraph("Раздел", styles["table_header"]),
                Paragraph("Содержание", styles["table_header"]),
            ],
        ]
        block_changed_rows: list[int] = []
        for key in block_keys:
            current_block = current_blocks.get(key)
            old_block = old_blocks.get(key)
            label = (current_block or old_block or {}).get("label") or "Раздел объекта"
            current_value = current_block.get("value") if current_block else None
            old_value = old_block.get("value") if old_block else None
            did_change = data.previous_week is not None and (
                old_block is None or current_block is None or not _same_value(old_value, current_value)
            )
            if did_change:
                if current_block is None:
                    value_cell = _changed_value(old_value, "Раздел удалён", styles["cell_changed"])
                elif old_block is None:
                    value_cell = _changed_value("Раздел не был заполнен", current_value, styles["cell_changed"])
                else:
                    value_cell = _changed_value(old_value, current_value, styles["cell_changed"])
                block_changed_rows.append(len(block_rows))
            else:
                value_cell = Paragraph(_escaped(current_value), styles["cell"])
            block_rows.append([
                Paragraph(_escaped(label), styles["cell_bold"]),
                value_cell,
            ])
        block_table = Table(block_rows, colWidths=[49 * mm, 127 * mm], repeatRows=2, splitByRow=1)
        block_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.white),
            ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
            ("BACKGROUND", (0, 1), (-1, 1), NAVY),
            ("BACKGROUND", (0, 2), (0, -1), PALE_BLUE),
            ("GRID", (0, 0), (-1, -1), 0.4, LINE),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]
        block_style.extend(("BACKGROUND", (0, row), (-1, row), PALE_YELLOW) for row in block_changed_rows)
        block_table.setStyle(TableStyle(block_style))
        story.append(block_table)

    pdf_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(pdf_path.parent, 0o700)
    doc = SimpleDocTemplate(
        str(pdf_path), pagesize=A4,
        rightMargin=17 * mm, leftMargin=17 * mm,
        topMargin=23 * mm, bottomMargin=18 * mm,
        title="Еженедельный обзор объектов",
        author="Дашборд руководителя",
    )
    draw_page = _header_footer(is_simulated, now)
    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    os.chmod(pdf_path, 0o600)
    return doc.page
