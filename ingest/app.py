from __future__ import annotations

import argparse
import logging
import os
import re
import time
from datetime import date

from polling import sync_once
from publication import publish_once


def parse_cli_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from exc


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Read approved Google Sheets ranges and publish weekly snapshots")
    parser.add_argument("command", choices=("once", "serve", "publish", "rollback", "report", "report-check", "report-dispatch", "report-schedule-check", "report-preview", "source-check"), nargs="?", default="serve")
    parser.add_argument("--week", type=parse_cli_date)
    parser.add_argument("--as-of-date", type=parse_cli_date)
    parser.add_argument("--sample", action="store_true", help="Build a saved sample from the latest published week; never contact SMTP")
    parser.add_argument("--confirm-removals", help="Confirm the exact input fingerprint reported by a rejected poll")
    parser.add_argument("--revision", type=int)
    parser.add_argument("--reason")
    parser.add_argument("--job", help="Schedule ID to preview without sending")
    args = parser.parse_args()
    if args.job is not None and args.command != "report-preview":
        parser.error("--job is only valid with report-preview")
    if args.command == "report-preview" and not args.job:
        parser.error("report-preview requires --job")
    if args.command != "rollback" and (args.revision is not None or args.reason is not None):
        parser.error("--revision and --reason are only valid with rollback")
    if args.confirm_removals is not None and (
        args.command != "once" or not re.fullmatch(r"[a-f0-9]{64}", args.confirm_removals)
    ):
        parser.error("--confirm-removals requires once and a SHA-256 fingerprint")
    if args.command in {"report-dispatch", "report-schedule-check", "report-preview"}:
        if args.as_of_date is not None or args.sample or (args.week and args.command != "report-preview"):
            parser.error("only report-preview accepts --week")
        from report_schedule import run_cli

        return run_cli(args.command, args.job, args.week)
    if args.command == "once":
        if args.week is not None or args.as_of_date is not None or args.sample:
            parser.error("once accepts only --confirm-removals")
        return 0 if sync_once(args.confirm_removals) else 1
    if args.command == "rollback":
        if (
            args.week is None or args.revision is None or args.revision <= 0
            or not args.reason or not 1 <= len(args.reason.strip()) <= 200
            or args.as_of_date is not None or args.sample
        ):
            parser.error("rollback requires --week, a positive --revision and --reason up to 200 characters")
        return 0 if publish_once(args.week, None, revision=args.revision, reason=args.reason.strip()) else 1
    if args.command == "publish":
        if args.week is None or args.as_of_date is None or args.sample:
            parser.error("publish requires --week and --as-of-date")
        return 0 if publish_once(args.week, args.as_of_date) else 1
    if args.command == "report":
        if args.as_of_date is not None or (args.sample and args.week is not None):
            parser.error("report accepts --week or --sample, not --as-of-date")
        from report import run_report

        return run_report(report_week=args.week, sample=args.sample)
    if args.command == "source-check":
        if args.week is not None or args.as_of_date is not None or args.sample:
            parser.error("source-check takes no date or sample options")
        from source import check_source

        return check_source()
    if args.command == "report-check":
        if args.week is not None or args.as_of_date is not None or args.sample:
            parser.error("report-check takes no date or sample options")
        from report import check_report_readiness

        return check_report_readiness()
    if args.week is not None or args.as_of_date is not None or args.sample:
        parser.error("--week, --as-of-date and --sample are only valid with publish or report")

    interval = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))
    if interval < 60:
        raise SystemExit("POLL_INTERVAL_SECONDS must be at least 60")
    while True:
        started = time.monotonic()
        sync_once()
        time.sleep(max(1, interval - int(time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
