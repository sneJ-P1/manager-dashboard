from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import yaml

from report import (
    SUMMARY_FIELD_OPTIONS, _build_email, _configured_address, _parse_address,
    _recipient_domains, _record_operation, _require_recipient_domain, _smtp_send,
    _smtp_settings, _write_private, scheduled_delivery_enabled,
)
from report_data import ReportData, ReportError, db_connect, load_report_data
from report_pdf import TZ, build_pdf


LOG = logging.getLogger("dashboard_report")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WINDOW = timedelta(minutes=30)


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    enabled: bool
    day: int
    time: time
    period: str
    recipients: tuple[str, ...]
    object_ids: tuple[str, ...]
    summary_fields: tuple[tuple[str, str], ...]


class ScheduleLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        values = super().construct_mapping(node, deep=deep)
        if len(values) != len(node.value):
            raise ReportError("report_schedule_duplicate_yaml_key")
        return values


def _text_list(value, *, empty=False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not empty and not value):
        raise ValueError
    if any(not isinstance(item, str) or not item or item.strip() != item or not item.isprintable() for item in value):
        raise ValueError
    if len(set(value)) != len(value):
        raise ValueError
    return tuple(value)


def load_jobs(path: Path, *, smtp: bool = False) -> list[Job]:
    domains = _recipient_domains() if smtp else frozenset()
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ReportError("report_schedule_file_too_large")
        config = yaml.load(raw, Loader=ScheduleLoader)
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise ReportError("report_schedule_config_unreadable") from exc
    if (
        not isinstance(config, dict) or set(config) != {"version", "jobs"}
        or type(config["version"]) is not int or config["version"] != 1
        or not isinstance(config["jobs"], list)
    ):
        raise ReportError("report_schedule_config_invalid")
    required = {"id", "name", "enabled", "day", "time", "period", "recipients"}
    optional = {"object_ids", "summary_fields"}
    jobs = []
    seen = set()
    for index, item in enumerate(config["jobs"], 1):
        try:
            if not isinstance(item, dict) or not required <= set(item) <= required | optional:
                raise ValueError
            job_id = item["id"]
            name = item["name"]
            if (
                not isinstance(job_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", job_id)
                or job_id in seen or not isinstance(name, str) or not name.isprintable()
                or not 1 <= len(name.strip()) <= 100 or type(item["enabled"]) is not bool
                or item["period"] not in ("current", "previous")
                or not isinstance(item["time"], str) or not re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", item["time"])
            ):
                raise ValueError
            recipients = tuple(
                _parse_address(value, simulated=not (smtp and item["enabled"]))
                for value in _text_list(item["recipients"])
            )
            if len({addr.casefold() for addr in recipients}) != len(recipients):
                raise ValueError
            fields = _text_list(item.get("summary_fields", list(SUMMARY_FIELD_OPTIONS)))
            job = Job(
                job_id, name.strip(), item["enabled"], DAYS.index(item["day"]),
                time.fromisoformat(item["time"]), item["period"], recipients,
                _text_list(item["object_ids"]) if "object_ids" in item else (),
                tuple((SUMMARY_FIELD_OPTIONS[key], key) for key in fields),
            )
        except (ValueError, KeyError, ReportError) as exc:
            raise ReportError(f"report_schedule_invalid_job_{index}") from exc
        if smtp and job.enabled:
            for recipient in job.recipients:
                try:
                    _require_recipient_domain(recipient, domains)
                except ReportError as exc:
                    raise ReportError(f"{exc.code}_job_{index}") from exc
        jobs.append(job)
        seen.add(job_id)
    return jobs


def _recent_slot(job: Job, now: datetime) -> datetime | None:
    day = now.date() - timedelta(days=(now.weekday() - job.day) % 7)
    slot = datetime.combine(day, job.time, TZ)
    return slot if job.enabled and slot <= now < slot + WINDOW else None


def _report_week(job: Job, day: date) -> date:
    return day - timedelta(days=day.weekday() + (7 if job.period == "previous" else 0))


def _scope(data: ReportData, job: Job) -> ReportData:
    if not job.object_ids:
        return data
    wanted = set(job.object_ids)
    objects = [obj for obj in data.objects if obj["object_id"] in wanted]
    if wanted != {obj["object_id"] for obj in objects}:
        raise ReportError("report_schedule_object_not_in_snapshot")
    return replace(
        data, objects=objects,
        blocks={key: value for key, value in data.blocks.items() if key in wanted},
        previous_objects={key: value for key, value in data.previous_objects.items() if key in wanted},
        previous_blocks={key: value for key, value in data.previous_blocks.items() if key in wanted},
    )


def _slot_is_claimed(job: Job, slot: datetime) -> bool:
    conn = db_connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM report_schedule_slot WHERE schedule_id = %s AND scheduled_for = %s",
                (job.id, slot),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


def _claim(job: Job, slot: datetime, data: ReportData) -> bool:
    conn = db_connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO report_schedule_slot (schedule_id, scheduled_for, report_week, revision)
                VALUES (%s, %s, %s, %s) ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
                """,
                (job.id, slot, data.report_week, data.revision),
            )
            return cur.rowcount == 1
    finally:
        conn.close()


def _deliver(job: Job, slot: datetime | None, data: ReportData, root: Path, *, live: bool) -> int:
    # Private artifacts share one PDF; the slot claim, not the archive path, prevents duplicate sends.
    if live and slot is None:
        raise ValueError("live delivery requires a slot")
    batch_id = str(uuid.uuid4())
    archive = root / ("smtp" if live else "preview") / job.id / batch_id
    archive.mkdir(mode=0o700, parents=True)
    pdf = archive / "report.pdf"
    try:
        # chmod is applied before exposing a real report to any other process.
        _write_private(pdf, b"")
        pages = build_pdf(data, pdf, not live, job.summary_fields)
        messages = [
            _build_email(data, pdf, not live, pdf.name, recipient=recipient, subject_prefix=job.name)
            for recipient in job.recipients
        ]
        for index, message in enumerate(messages, 1):
            _write_private(archive / f"{index}.eml", message.as_bytes())
        if live:
            expired = datetime.now(TZ) >= slot + WINDOW
            if expired or not _claim(job, slot, data):
                for artifact in archive.iterdir():
                    artifact.unlink()
                archive.rmdir()
                if expired:
                    LOG.warning("report_schedule_window_expired schedule_id=%s slot=%s", job.id, slot)
                return 0
    except Exception:
        LOG.error("report_schedule_prepare_failed schedule_id=%s archive=%s", job.id, archive)
        raise

    failed = False
    # A slow database commit can cross the cutoff after the pre-claim check.
    # Keep the claim and archive for audit, but do not start a new SMTP batch.
    late_claim = live and slot is not None and datetime.now(TZ) >= slot + WINDOW
    smtp_attempted = live and not late_claim
    for index, message in enumerate(messages, 1):
        started = datetime.now(TZ)
        accepted = False
        unknown = False
        error = "report_schedule_window_expired_after_claim" if late_claim else None
        if smtp_attempted:
            try:
                _smtp_send(message)
                accepted = True
            except ReportError as exc:
                error, unknown = exc.code, exc.delivery_uncertain
            except Exception as exc:
                error, unknown = type(exc).__name__.casefold(), True
        failed |= error is not None
        completed = datetime.now(TZ)
        status = "delivery_unknown" if unknown else "failed" if error else "accepted_by_relay" if live else "simulated"
        audit_copies = _record_operation(root, {
            "timestamp": completed.isoformat(), "run_id": str(uuid.uuid4()), "batch_id": batch_id,
            "operation": "report_delivery", "status": status,
            "schedule_id": job.id, "scheduled_for": slot.isoformat() if slot else None,
            "recipient": str(message["To"]), "recipient_index": index, "message_id": str(message["Message-ID"]),
            "started_at": started.isoformat(), "completed_at": completed.isoformat(),
            "report_week": data.report_week.isoformat(), "revision": data.revision,
            "smtp_attempted": smtp_attempted, "smtp_accepted": None if unknown else accepted,
            "delivery_confirmed": False, "error_code": error,
            "pdf": str(pdf), "email": str(archive / f"{index}.eml"), "pages": pages,
        })
        failed |= smtp_attempted and audit_copies == 0
        LOG.info("report_schedule_delivery schedule_id=%s batch_id=%s recipient=%s status=%s error=%s",
                 job.id, batch_id, index, status, error)
    if not live:
        print(f"Предпросмотр без SMTP: {archive}")
    return int(failed)


def dispatch(jobs: list[Job], root: Path, *, now: datetime | None = None) -> int:
    failed = False
    for job in jobs:
        slot = _recent_slot(job, now or datetime.now(TZ))
        if slot is None:
            continue
        try:
            if _slot_is_claimed(job, slot):
                continue
            week = _report_week(job, slot.date())
            data = _scope(load_report_data(week, require_ready=job.period == "current"), job)
            if (now or datetime.now(TZ)) >= slot + WINDOW:
                LOG.warning("report_schedule_window_expired schedule_id=%s slot=%s", job.id, slot)
                continue
            failed |= bool(_deliver(job, slot, data, root, live=True))
        except ReportError as exc:
            LOG.warning("report_schedule_deferred schedule_id=%s slot=%s error=%s", job.id, slot, exc.code)
            failed = True
        except Exception as exc:
            LOG.error("report_schedule_failed schedule_id=%s slot=%s error=%s", job.id, slot, type(exc).__name__)
            failed = True
    return int(failed)


def run_cli(command: str, job_id: str | None, week: date | None) -> int:
    try:
        live = command == "report-dispatch"
        configured_live = (
            scheduled_delivery_enabled()
            and os.environ.get("REPORT_DELIVERY_MODE", "simulated").strip().casefold() == "smtp"
        )
        if live and not configured_live:
            raise ReportError("report_schedule_smtp_not_enabled")
        path = Path(os.environ.get("REPORT_SCHEDULE_CONFIG", "/run/config/report-schedules.yml"))
        jobs = load_jobs(path, smtp=configured_live and command != "report-preview")
        if command == "report-schedule-check":
            print(f"Конфигурация рассылок корректна: {len(jobs)} настроено, {sum(job.enabled for job in jobs)} включено.")
            return 0
        root = Path(os.environ.get("REPORT_OUTPUT_DIR", "./output")).expanduser()
        if live:
            _smtp_settings()
            _configured_address("REPORT_SENDER", simulated=False, demo_address="")
            return dispatch(jobs, root)
        job = next((item for item in jobs if item.id == job_id), None)
        if job is None:
            raise ReportError("report_schedule_job_not_found")
        week = week or _report_week(job, datetime.now(TZ).date())
        if week.weekday() != 0:
            raise ReportError("report_schedule_week_must_start_monday")
        return _deliver(job, None, _scope(load_report_data(week), job), root, live=False)
    except ReportError as exc:
        LOG.error("report_schedule error=%s", exc.code)
        return 1
    except Exception as exc:
        LOG.error("report_schedule error=%s", type(exc).__name__)
        return 1
