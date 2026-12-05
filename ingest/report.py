from __future__ import annotations

import fcntl
import hashlib
import html
import json
import logging
import os
import smtplib
import ssl
import tempfile
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid, parseaddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg2
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, PageBreak


LOG = logging.getLogger("dashboard_report")
TZ = ZoneInfo("Europe/Moscow")
NAVY = colors.HexColor("#17324D")
BLUE = colors.HexColor("#176B87")
PALE_BLUE = colors.HexColor("#EAF3F7")
PALE_YELLOW = colors.HexColor("#FFF3C4")
INK = colors.HexColor("#243746")
MUTED = colors.HexColor("#607481")
LINE = colors.HexColor("#D7E1E7")

SUMMARY_FIELD_OPTIONS = {
    "topic_status": "Статус",
    "short_status": "Краткая сводка",
}
DETAIL_FIELDS = (
    ("Статус", "topic_status"),
    ("Краткая сводка", "short_status"),
    ("Основание", "basis"),
    ("Краткое описание", "description"),
)


class ReportError(Exception):
    def __init__(self, code: str, *, delivery_uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.delivery_uncertain = delivery_uncertain


@dataclass
class ReportData:
    report_week: date
    as_of_date: date | None
    revision: int
    published_at: datetime
    objects: list[dict[str, Any]]
    blocks: dict[str, list[dict[str, Any]]]
    previous_week: date | None
    previous_objects: dict[str, dict[str, Any]]
    previous_blocks: dict[str, list[dict[str, Any]]]


def _db_connect() -> psycopg2.extensions.connection:
    password = os.environ.get("DASHBOARD_DB_PASSWORD", "").strip()
    if not password:
        raise ReportError("report_database_config_missing")
    try:
        return psycopg2.connect(
            host=os.environ.get("DASHBOARD_DB_HOST", "postgres"),
            port=int(os.environ.get("DASHBOARD_DB_PORT", "5432")),
            dbname=os.environ.get("DASHBOARD_DB_NAME", "dashboard_data"),
            user=os.environ.get("DASHBOARD_DB_USER", "dashboard_report"),
            password=password,
            connect_timeout=10,
            application_name="manager-dashboard-report",
        )
    except (psycopg2.Error, ValueError) as exc:
        raise ReportError("report_database_unavailable") from exc


def _rows_for_week(
    cursor: psycopg2.extensions.cursor, week: date
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    cursor.execute(
        """
        SELECT object_id, title, topic_status, short_status, basis,
               description, as_of_date
        FROM v_object_by_week
        WHERE report_week = %s
        ORDER BY title, object_id
        """,
        (week,),
    )
    columns = [item.name for item in cursor.description]
    objects = [dict(zip(columns, row)) for row in cursor.fetchall()]
    cursor.execute(
        """
        SELECT object_id, block_key, label, value, position
        FROM v_status_block_by_week
        WHERE report_week = %s
          AND value IS NOT NULL
          AND btrim(value) <> ''
          AND upper(btrim(value)) NOT IN ('N/A', 'NA')
        ORDER BY title, position, block_key
        """,
        (week,),
    )
    blocks: dict[str, list[dict[str, Any]]] = {}
    for object_id, block_key, label, value, position in cursor.fetchall():
        blocks.setdefault(object_id, []).append(
            {"block_key": block_key, "label": label, "value": value, "position": position}
        )
    return objects, blocks


def load_report_data(report_week: date | None) -> ReportData:
    conn = _db_connect()
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn.cursor() as cursor:
            if report_week is None:
                cursor.execute(
                    """
                    SELECT report_week, as_of_date, revision, published_at
                    FROM v_published_weeks
                    ORDER BY report_week DESC
                    LIMIT 1
                    """
                )
            else:
                cursor.execute(
                    """
                    SELECT report_week, as_of_date, revision, published_at
                    FROM v_published_weeks
                    WHERE report_week = %s
                    """,
                    (report_week,),
                )
            current = cursor.fetchone()
            if current is None:
                raise ReportError("report_week_not_published")
            selected_week, as_of_date, revision, published_at = current
            objects, blocks = _rows_for_week(cursor, selected_week)
            if not objects:
                raise ReportError("report_snapshot_empty")

            previous_week = selected_week - timedelta(days=7)
            cursor.execute(
                "SELECT 1 FROM v_published_weeks WHERE report_week = %s",
                (previous_week,),
            )
            if cursor.fetchone() is None:
                previous_week = None
                previous_objects: dict[str, dict[str, Any]] = {}
                previous_blocks: dict[str, list[dict[str, Any]]] = {}
            else:
                previous_list, previous_blocks = _rows_for_week(cursor, previous_week)
                previous_objects = {item["object_id"]: item for item in previous_list}
        return ReportData(
            report_week=selected_week,
            as_of_date=as_of_date,
            revision=revision,
            published_at=published_at,
            objects=objects,
            blocks=blocks,
            previous_week=previous_week,
            previous_objects=previous_objects,
            previous_blocks=previous_blocks,
        )
    except ReportError:
        raise
    except psycopg2.Error as exc:
        raise ReportError("report_snapshot_query_failed") from exc
    finally:
        conn.close()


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


def _paragraph(value: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(value, style)


def _format_msk(value: date | datetime | None) -> str:
    if value is None:
        return "Не указано"
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo("UTC"))
        return value.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def _changed_value(old: Any, new: Any, style: ParagraphStyle) -> Paragraph:
    return _paragraph(
        f"<b>Было:</b> {_escaped(old)}<br/><b>Стало:</b> {_escaped(new)}", style
    )


def _summary_fields() -> tuple[tuple[str, str], ...]:
    configured = os.environ.get("REPORT_SUMMARY_FIELDS", "topic_status,short_status")
    keys = [part.strip() for part in configured.split(",") if part.strip()]
    if not keys or len(set(keys)) != len(keys) or any(key not in SUMMARY_FIELD_OPTIONS for key in keys):
        raise ReportError("report_summary_fields_invalid")
    return tuple((SUMMARY_FIELD_OPTIONS[key], key) for key in keys)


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


def _build_pdf(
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
            f"Отчётная неделя: <b>{_format_msk(data.report_week)}</b>"
            f" &nbsp;&nbsp; Состояние на: <b>{_format_msk(data.as_of_date)}</b>"
            f" &nbsp;&nbsp; Редакция: <b>{data.revision}</b>",
            styles["subtitle"],
        )
    )
    attention = sum(
        1 for item in data.objects
        if "требует внимания" in str(item.get("topic_status") or "").casefold()
        and "не требует внимания" not in str(item.get("topic_status") or "").casefold()
    )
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
                f"{_format_msk(data.report_week - timedelta(days=7))} нет.",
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
                _paragraph(_escaped(change["title"]), styles["cell_bold"]),
                _paragraph(_escaped(change["field"]), styles["cell"]),
                _paragraph(_escaped(change["old"]), styles["cell"]),
                _paragraph(f"<b>{_escaped(change['new'])}</b>", styles["cell_changed"]),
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
                _paragraph(_escaped(item["title"]), styles["table_object"]),
                _paragraph("Основные показатели", styles["small"]),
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
                value_cell = _paragraph(_escaped(current_value), styles["cell"])
            field_rows.append([
                _paragraph(_escaped(label), styles["cell_bold"]), value_cell,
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
                _paragraph(_escaped(item["title"]), styles["table_object"]),
                _paragraph("Разделы статуса", styles["small"]),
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
                value_cell = _paragraph(_escaped(current_value), styles["cell"])
            block_rows.append([
                _paragraph(_escaped(label), styles["cell_bold"]),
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


def _valid_address(value: str, *, allow_invalid: bool = False) -> str:
    address = parseaddr(value)[1]
    if not address or "@" not in address or (address.endswith(".invalid") and not allow_invalid):
        raise ReportError("report_email_address_invalid")
    return address


def _build_email(data: ReportData, pdf_path: Path, simulated: bool, filename: str) -> EmailMessage:
    recipient = _valid_address(os.environ.get("REPORT_RECIPIENT", "pashal19@mail.ru"))
    sender = os.environ.get("REPORT_SENDER", "").strip()
    if not sender and simulated:
        sender = "manager-dashboard@example.invalid"
    if not sender or (not simulated and sender.endswith(".invalid")):
        raise ReportError("report_sender_not_configured")
    sender = _valid_address(sender, allow_invalid=simulated)
    subject = f"Еженедельный отчёт по объектам — {_format_msk(data.report_week)}"
    if simulated:
        subject = "[ДЕМО] " + subject
    message = EmailMessage(policy=SMTP)
    message["From"] = sender
    message["To"] = recipient
    message["Date"] = format_datetime(datetime.now(TZ))
    message["Message-ID"] = make_msgid()
    message["Subject"] = subject
    message["X-Delivery-Mode"] = "simulated" if simulated else "smtp"
    message.set_content(
        "Добрый день!\n\n"
        f"Во вложении еженедельный обзор объектов за неделю {_format_msk(data.report_week)}.\n"
        f"Состояние данных на {_format_msk(data.as_of_date)}; объектов: {len(data.objects)}.\n\n"
        + (
            "Это демонстрационный файл. Письмо сохранено локально и не отправлялось.\n"
            if simulated else ""
        )
    )
    message.add_attachment(
        pdf_path.read_bytes(), maintype="application", subtype="pdf",
        filename=filename,
    )
    return message


def _smtp_send(message: EmailMessage) -> None:
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        raise ReportError("smtp_host_not_configured")
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        timeout = int(os.environ.get("SMTP_TIMEOUT_SECONDS", "20"))
    except ValueError as exc:
        raise ReportError("smtp_config_invalid") from exc
    username = os.environ.get("SMTP_USERNAME", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise ReportError("smtp_auth_incomplete")
    use_ssl = os.environ.get("SMTP_USE_SSL", "false").casefold() == "true"
    starttls = os.environ.get("SMTP_STARTTLS", "true").casefold() == "true"
    if use_ssl and starttls:
        raise ReportError("smtp_tls_options_conflict")
    if not use_ssl and not starttls:
        raise ReportError("smtp_tls_required")
    context = ssl.create_default_context()
    send_started = False
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=context) as server:
                if username:
                    server.login(username, password)
                send_started = True
                refused = server.send_message(message)
                if refused:
                    raise ReportError("smtp_recipient_refused")
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                if username:
                    server.login(username, password)
                send_started = True
                refused = server.send_message(message)
                if refused:
                    raise ReportError("smtp_recipient_refused")
    except ReportError:
        raise
    except smtplib.SMTPRecipientsRefused as exc:
        raise ReportError("smtp_recipient_refused") from exc
    except smtplib.SMTPSenderRefused as exc:
        raise ReportError("smtp_sender_refused") from exc
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        raise ReportError("smtp_delivery_failed", delivery_uncertain=send_started) from exc


def _write_private(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
    finally:
        os.chmod(path, 0o600)


def _append_log(root: Path, record: dict[str, Any]) -> None:
    log_path = root / "log" / "report-deliveries.jsonl"
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(log_path.parent, 0o700)
    descriptor = os.open(log_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        os.chmod(log_path, 0o600)


def _reserve_delivery(root: Path, data: ReportData, message: EmailMessage, run_id: str) -> Path:
    directory = root / "log" / "delivery-reservations"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    recipient_hash = hashlib.sha256(str(message["To"]).encode("utf-8")).hexdigest()
    path = directory / f"{data.report_week.isoformat()}-r{data.revision}-{recipient_hash}.json"
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ReportError("smtp_delivery_already_reserved") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump({"run_id": run_id, "message_id": message["Message-ID"]}, file)
        file.flush()
        os.fsync(file.fileno())
    for parent in (directory, directory.parent, root):
        directory_descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    return path


def run_report(report_week: date | None = None, *, sample: bool = False) -> int:
    run_id = str(uuid.uuid4())
    started_at = datetime.now(TZ)
    output_root = Path(os.environ.get("REPORT_OUTPUT_DIR", "./output")).expanduser()
    smtp_attempted = False
    delivery_unknown = False
    mode = "simulated"
    data = None
    message = None
    try:
        output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(output_root, 0o700)
        mode = "simulated" if sample else os.environ.get("REPORT_DELIVERY_MODE", "simulated").strip().casefold()
        if mode not in {"simulated", "smtp"}:
            raise ReportError("report_delivery_mode_invalid")
        summary_fields = _summary_fields()
        if sample:
            report_week = None
        elif report_week is None:
            today = datetime.now(TZ).date()
            report_week = today - timedelta(days=today.weekday())
        data = load_report_data(report_week)
        is_simulated = mode == "simulated"
        if sample:
            base_name = "sample-weekly-object-report"
        else:
            base_name = f"weekly-object-report-{data.report_week.isoformat()}-r{data.revision}"
        archive_root = output_root if is_simulated else output_root / "smtp" / run_id
        pdf_path = archive_root / "pdf" / f"{base_name}.pdf"
        eml_path = archive_root / "email" / f"{base_name}.eml"
        with tempfile.TemporaryDirectory(dir=output_root) as temporary:
            staging = Path(temporary)
            temporary_pdf = staging / pdf_path.name
            page_count = _build_pdf(data, temporary_pdf, is_simulated, summary_fields)
            message = _build_email(data, temporary_pdf, is_simulated, pdf_path.name)
            temporary_email = staging / eml_path.name
            _write_private(temporary_email, message.as_bytes(policy=SMTP))
            reservation = _reserve_delivery(output_root, data, message, run_id) if mode == "smtp" else None
            try:
                pdf_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                eml_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.replace(temporary_pdf, pdf_path)
                os.replace(temporary_email, eml_path)
            except OSError:
                if reservation is not None:
                    reservation.unlink()
                raise
            if reservation is not None:
                smtp_attempted = True
                try:
                    _smtp_send(message)
                except ReportError as exc:
                    if not exc.delivery_uncertain:
                        reservation.unlink()
                    raise
        status = "simulated" if is_simulated else "accepted_by_relay"
        completed_at = datetime.now(TZ)
        record = {
            "timestamp": completed_at.isoformat(),
            "run_id": run_id,
            "operation": "report_delivery",
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
            "report_week": data.report_week.isoformat(),
            "revision": data.revision,
            "recipient": message["To"],
            "message_id": message["Message-ID"],
            "status": status,
            "smtp_attempted": smtp_attempted,
            "smtp_accepted": status == "accepted_by_relay",
            "delivery_confirmed": False,
            "pdf": str(pdf_path),
            "email": str(eml_path),
            "pages": page_count,
        }
        log_persisted = True
        try:
            _append_log(output_root, record)
        except OSError as exc:
            log_persisted = False
            LOG.error(
                "report_delivery_log_write_failed run_id=%s error_code=%s",
                run_id, type(exc).__name__.casefold(),
            )
        if is_simulated:
            LOG.info(
                "report_delivery run_id=%s status=simulated smtp_attempted=false smtp_accepted=false delivery_confirmed=false week=%s revision=%s recipient=%s pdf=%s eml=%s",
                run_id, data.report_week, data.revision, message["To"], pdf_path, eml_path,
            )
            print(f"Отчёт сформирован, SMTP не вызывался. PDF: {pdf_path}; письмо: {eml_path}")
        else:
            LOG.info(
                "report_delivery run_id=%s status=accepted_by_relay smtp_attempted=true smtp_accepted=true delivery_confirmed=false week=%s revision=%s recipient=%s pdf=%s",
                run_id, data.report_week, data.revision, message["To"], pdf_path,
            )
            print(f"SMTP relay принял сообщение; подтверждения попадания в почтовый ящик нет. PDF: {pdf_path}")
        if not log_persisted:
            print("Не удалось записать JSONL-журнал; подробность сохранена в systemd journal.")
        return 0
    except ReportError as exc:
        error_code = exc.code
        delivery_unknown = exc.delivery_uncertain
    except Exception as exc:
        error_code = type(exc).__name__.casefold()
        delivery_unknown = smtp_attempted
    completed_at = datetime.now(TZ)
    record = {
        "timestamp": completed_at.isoformat(),
        "run_id": run_id,
        "operation": "report_delivery",
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "status": "delivery_unknown" if delivery_unknown else "failed",
        "smtp_attempted": smtp_attempted,
        "smtp_accepted": None if delivery_unknown else False,
        "delivery_confirmed": False,
        "error_code": error_code,
    }
    if data is not None:
        record.update(report_week=data.report_week.isoformat(), revision=data.revision)
    if message is not None:
        record.update(recipient=str(message["To"]), message_id=message["Message-ID"])
    try:
        _append_log(output_root, record)
    except OSError as exc:
        LOG.error(
            "report_delivery_log_write_failed run_id=%s error_code=%s",
            run_id, type(exc).__name__.casefold(),
        )
    LOG.error("report_delivery run_id=%s status=%s error_code=%s", run_id, record["status"], error_code)
    if delivery_unknown:
        print(f"Результат SMTP-передачи неизвестен; проверьте журнал relay до повтора. Код ошибки: {error_code}")
    else:
        print(f"Отчёт не отправлен; код ошибки: {error_code}")
    return 1
