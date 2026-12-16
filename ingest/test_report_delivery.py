import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from email.message import EmailMessage
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from report import ReportError, _build_email, _reserve_delivery, _smtp_settings, check_report_readiness


class ReportDeliveryTests(unittest.TestCase):
    def test_simulated_report_without_delivery_config_uses_demo_addresses(self):
        message = self.build_email({}, simulated=True)
        self.assertEqual(message["To"], "recipient@example.invalid")
        self.assertEqual(message["From"], "manager-dashboard@example.invalid")
        self.assertEqual(message["X-Delivery-Mode"], "simulated")

    def test_smtp_requires_explicit_recipient(self):
        with self.assertRaisesRegex(ReportError, "report_recipient_not_configured"):
            self.build_email({"REPORT_SENDER": "reports@example.org"})

    def test_smtp_rejects_demo_addresses(self):
        settings = {"REPORT_RECIPIENT": "recipient@example.invalid", "REPORT_SENDER": "reports@example.org"}
        with self.assertRaisesRegex(ReportError, "report_email_address_invalid"):
            self.build_email(settings)

    def test_smtp_rejects_multiple_recipients(self):
        settings = {
            "REPORT_RECIPIENT": "recipient@example.org, another@example.org",
            "REPORT_SENDER": "reports@example.org",
        }
        with self.assertRaisesRegex(ReportError, "report_email_address_invalid"):
            self.build_email(settings)

    def test_smtp_keeps_explicit_recipient(self):
        message = self.build_email({
            "REPORT_RECIPIENT": "Manager <recipient@example.org>",
            "REPORT_SENDER": "Reports <reports@example.org>",
        })
        self.assertEqual(message["To"], "recipient@example.org")
        self.assertEqual(message["From"], "reports@example.org")
        self.assertEqual(message["X-Delivery-Mode"], "smtp")

    def build_email(self, settings, *, simulated=False):
        data = SimpleNamespace(report_week=date(2026, 12, 7), as_of_date=None, objects=[])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, settings, clear=True):
            pdf_path = Path(directory) / "report.pdf"
            pdf_path.write_bytes(b"%PDF-1.4")
            return _build_email(data, pdf_path, simulated, pdf_path.name)

    def test_duplicate_delivery_cannot_reserve_same_revision(self):
        data = SimpleNamespace(report_week=date(2026, 12, 7), revision=2)
        message = EmailMessage()
        message["To"] = "recipient@example.org"
        message["Message-ID"] = "<verification@example.org>"
        with tempfile.TemporaryDirectory() as directory:
            path = _reserve_delivery(Path(directory), data, message, "first")
            self.assertTrue(path.is_file())
            with self.assertRaisesRegex(ReportError, "smtp_delivery_already_reserved"):
                _reserve_delivery(Path(directory), data, message, "repeat")
            data.revision = 3
            self.assertNotEqual(path, _reserve_delivery(Path(directory), data, message, "new"))

    def test_smtp_settings_require_tls_and_accept_valid_starttls(self):
        settings = {
            "SMTP_HOST": "relay.example.org",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "dashboard",
            "SMTP_PASSWORD": "temporary-test-password",
            "SMTP_STARTTLS": "true",
            "SMTP_USE_SSL": "false",
        }
        with patch.dict(os.environ, settings, clear=True):
            actual = _smtp_settings()
        self.assertEqual(actual["host"], "relay.example.org")
        self.assertEqual(actual["port"], 587)
        self.assertTrue(actual["username"])
        self.assertFalse(actual["use_ssl"])

    def test_smtp_settings_reject_conflicting_tls_modes(self):
        settings = {
            "SMTP_HOST": "relay.example.org",
            "SMTP_STARTTLS": "true",
            "SMTP_USE_SSL": "true",
        }
        with patch.dict(os.environ, settings, clear=True):
            with self.assertRaisesRegex(ReportError, "smtp_tls_options_conflict"):
                _smtp_settings()

    def test_preflight_validates_without_opening_smtp_connection(self):
        settings = {
            "REPORT_DELIVERY_MODE": "smtp",
            "REPORT_RECIPIENT": "manager@example.org",
            "REPORT_SENDER": "reports@example.org",
            "SMTP_HOST": "relay.example.org",
            "SMTP_PORT": "587",
            "SMTP_STARTTLS": "true",
            "SMTP_USE_SSL": "false",
            "REPORT_OUTPUT_DIR": "/tmp/report-preflight-test",
        }
        readiness = {
            "sources_fresh": True,
            "snapshot_published": True,
            "object_count": 2,
            "revision": 4,
            "Изменились после публикации": 0,
        }
        with patch.dict(os.environ, settings, clear=True), \
             patch("report.load_report_readiness", return_value=readiness), \
             patch("report._append_log"), patch("report._append_db_log"), \
             patch("report._smtp_send") as smtp_send, redirect_stdout(StringIO()):
            result = check_report_readiness()
        self.assertEqual(result, 0)
        smtp_send.assert_not_called()

    def test_preflight_fails_when_sources_are_stale(self):
        settings = {
            "REPORT_DELIVERY_MODE": "simulated",
            "REPORT_OUTPUT_DIR": "/tmp/report-preflight-test",
        }
        readiness = {
            "sources_fresh": False,
            "snapshot_published": True,
            "object_count": 2,
            "revision": 4,
            "Изменились после публикации": 0,
        }
        with patch.dict(os.environ, settings, clear=True), \
             patch("report.load_report_readiness", return_value=readiness), \
             patch("report._append_log"), patch("report._append_db_log") as append_db, \
             redirect_stdout(StringIO()):
            result = check_report_readiness()
        self.assertEqual(result, 1)
        self.assertEqual(append_db.call_args.args[0]["status"], "failed")
        self.assertEqual(append_db.call_args.args[0]["error_code"], "report_sources_not_fresh")

    def test_preflight_records_unexpected_errors_with_a_safe_code(self):
        settings = {
            "REPORT_DELIVERY_MODE": "simulated",
            "REPORT_OUTPUT_DIR": "/tmp/report-preflight-test",
        }
        with patch.dict(os.environ, settings, clear=True), \
             patch("report.load_report_readiness", side_effect=KeyError("private value")), \
             patch("report._append_log"), patch("report._append_db_log") as append_db, \
             redirect_stdout(StringIO()):
            result = check_report_readiness()
        self.assertEqual(result, 1)
        record = append_db.call_args.args[0]
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["error_code"], "keyerror")
        self.assertNotIn("private value", str(record))
