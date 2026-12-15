from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import smtplib
import ssl
import tempfile
import uuid
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import Any

from report_data import ReportData, ReportError, load_report_data
from report_pdf import TZ, build_pdf, format_msk


LOG = logging.getLogger("dashboard_report")

SUMMARY_FIELD_OPTIONS = {
    "topic_status": "Статус",
    "short_status": "Краткая сводка",
}


def _summary_fields() -> tuple[tuple[str, str], ...]:
    configured = os.environ.get("REPORT_SUMMARY_FIELDS", "topic_status,short_status")
    keys = [part.strip() for part in configured.split(",") if part.strip()]
    if not keys or len(set(keys)) != len(keys) or any(key not in SUMMARY_FIELD_OPTIONS for key in keys):
        raise ReportError("report_summary_fields_invalid")
    return tuple((SUMMARY_FIELD_OPTIONS[key], key) for key in keys)


def _configured_address(name: str, *, simulated: bool, demo_address: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        if not simulated:
            raise ReportError(f"{name.casefold()}_not_configured")
        value = demo_address

    headers = EmailMessage(policy=SMTP)
    try:
        headers["To"] = value
        header = headers["To"]
    except ValueError as exc:
        raise ReportError("report_email_address_invalid") from exc
    if header.defects or len(header.addresses) != 1:
        raise ReportError("report_email_address_invalid")
    address = header.addresses[0]
    if not address.username or not address.domain or (
        address.domain.casefold().endswith(".invalid") and not simulated
    ):
        raise ReportError("report_email_address_invalid")
    return address.addr_spec


def _build_email(data: ReportData, pdf_path: Path, simulated: bool, filename: str) -> EmailMessage:
    recipient = _configured_address(
        "REPORT_RECIPIENT", simulated=simulated, demo_address="recipient@example.invalid"
    )
    sender = _configured_address(
        "REPORT_SENDER", simulated=simulated, demo_address="manager-dashboard@example.invalid"
    )
    subject = f"Еженедельный отчёт по объектам — {format_msk(data.report_week)}"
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
        f"Во вложении еженедельный обзор объектов за неделю {format_msk(data.report_week)}.\n"
        f"Состояние данных на {format_msk(data.as_of_date)}; объектов: {len(data.objects)}.\n\n"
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
            page_count = build_pdf(data, temporary_pdf, is_simulated, summary_fields)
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
                "report_delivery run_id=%s status=simulated smtp_attempted=false smtp_accepted=false delivery_confirmed=false week=%s revision=%s pdf=%s eml=%s",
                run_id, data.report_week, data.revision, pdf_path, eml_path,
            )
            print(f"Отчёт сформирован, SMTP не вызывался. PDF: {pdf_path}; письмо: {eml_path}")
        else:
            LOG.info(
                "report_delivery run_id=%s status=accepted_by_relay smtp_attempted=true smtp_accepted=true delivery_confirmed=false week=%s revision=%s pdf=%s",
                run_id, data.report_week, data.revision, pdf_path,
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
