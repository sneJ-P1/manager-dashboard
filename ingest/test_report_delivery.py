import os
import tempfile
import unittest
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from report import ReportError, _build_email, _reserve_delivery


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
