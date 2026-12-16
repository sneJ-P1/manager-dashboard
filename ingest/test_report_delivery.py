import os
import smtplib
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from email.message import EmailMessage
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from report import (
    ReportError, _build_email, _recipient_domains, _require_recipient_domain,
    _reserve_delivery, _smtp_send, _smtp_settings, check_report_readiness, run_report,
)


LIVE_SETTINGS = {
    "REPORT_DELIVERY_MODE": "smtp",
    "REPORT_RECIPIENT": "manager@EXAMPLE.ORG",
    "REPORT_SENDER": "reports@sender.example.net",
    "REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org",
    "SMTP_HOST": "relay.example.org",
}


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

    def test_domain_allowlist_requires_valid_explicit_ascii_domains(self):
        for value, error in (
            ("   ", "required"),
            ("*.example.org", "invalid"),
            ("@example.org", "invalid"),
            ("example.org, ,other.org", "invalid"),
            ("example.org.", "invalid"),
            ("-example.org", "invalid"),
            ("K.example.org", "invalid"),
        ):
            with self.subTest(value=value), patch.dict(
                os.environ, {"REPORT_ALLOWED_RECIPIENT_DOMAINS": value}, clear=True,
            ), self.assertRaisesRegex(ReportError, f"report_recipient_domains_{error}"):
                _recipient_domains()
        with patch.dict(os.environ, {"REPORT_ALLOWED_RECIPIENT_DOMAINS": " ExAMPLE.ORG , corp.example.net "}):
            domains = _recipient_domains()
        _require_recipient_domain("manager@EXAMPLE.org", domains)
        _require_recipient_domain("manager@corp.example.net", domains)
        for recipient in ("a@sub.example.org", "b@example.org.example.net", "c@exarnple.org"):
            with self.subTest(recipient=recipient), self.assertRaisesRegex(ReportError, "report_recipient_domain_denied"):
                _require_recipient_domain(recipient, domains)

    def make_relay(self, settings=LIVE_SETTINGS):
        relay = Mock(spec=smtplib.SMTP)
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        client = self.enterContext(patch("report.smtplib.SMTP"))
        ssl_client = self.enterContext(patch("report.smtplib.SMTP_SSL"))
        relay.send_message.return_value = {}
        relay.quit.return_value = (221, b"closing")
        client.return_value = ssl_client.return_value = relay
        message = EmailMessage()
        message["To"] = "Manager <manager@EXAMPLE.org>"
        return message, relay, client, ssl_client

    def test_starttls_upgrades_before_login_and_uses_only_validated_envelope(self):
        message, relay, client, ssl_client = self.make_relay({
            **LIVE_SETTINGS, "SMTP_USERNAME": "synthetic", "SMTP_PASSWORD": "synthetic",
        })
        message["Bcc"] = "another@unapproved.example.net"
        _smtp_send(message)
        client.assert_called_once_with("relay.example.org", 587, timeout=20)
        ssl_client.assert_not_called()
        self.assertEqual(relay.method_calls, [
            call.ehlo(), call.starttls(context=relay.starttls.call_args.kwargs["context"]),
            call.ehlo(), call.login("synthetic", "synthetic"),
            call.send_message(message, to_addrs=["manager@EXAMPLE.org"]), call.quit(), call.close(),
        ])

    def test_smtps_acceptance_survives_quit_and_close_failures(self):
        message, relay, client, ssl_client = self.make_relay({
            **LIVE_SETTINGS, "SMTP_USE_SSL": "true", "SMTP_STARTTLS": "false", "SMTP_PORT": "465",
        })
        relay.quit.side_effect = smtplib.SMTPResponseException(550, b"private relay detail")
        relay.close.side_effect = OSError("private close detail")
        with self.assertLogs("dashboard_report", "WARNING") as logs:
            _smtp_send(message)
        self.assertEqual(len(logs.output), 2)
        self.assertTrue(all("smtp_cleanup_failed" in line and "private" not in line for line in logs.output))
        client.assert_not_called()
        ssl_client.assert_called_once()
        relay.starttls.assert_not_called()
        relay.send_message.assert_called_once()
        relay.close.assert_called_once()

    def test_data_rejection_is_definitive_and_transport_loss_is_unknown(self):
        message, relay, _, _ = self.make_relay()
        for rejection, code, uncertain in (
            (smtplib.SMTPDataError(451, b"try later"), "smtp_data_rejected_temporary", False),
            (smtplib.SMTPDataError(554, b"not queued"), "smtp_data_rejected_permanent", False),
            (smtplib.SMTPRecipientsRefused({}), "smtp_recipient_refused", False),
            (smtplib.SMTPServerDisconnected("connection lost awaiting reply"), "smtp_delivery_failed", True),
        ):
            with self.subTest(code=code):
                relay.reset_mock()
                relay.send_message.side_effect = rejection
                with self.assertRaises(ReportError) as error:
                    _smtp_send(message)
                self.assertEqual((error.exception.code, error.exception.delivery_uncertain), (code, uncertain))
                relay.close.assert_called_once()
                relay.quit.assert_not_called()

    def test_tls_failure_before_send_is_definitive(self):
        message, relay, _, _ = self.make_relay()
        relay.starttls.side_effect = OSError("no TLS")
        with self.assertRaisesRegex(ReportError, "smtp_delivery_failed") as error:
            _smtp_send(message)
        self.assertFalse(error.exception.delivery_uncertain)
        relay.send_message.assert_not_called()

    def test_final_smtp_boundary_blocks_socket_before_invalid_domain(self):
        message, _, client, ssl_client = self.make_relay()
        message.replace_header("To", "manager@sub.example.org")
        with self.assertRaisesRegex(ReportError, "report_recipient_domain_denied"):
            _smtp_send(message)
        client.assert_not_called()
        ssl_client.assert_not_called()

    def test_preflight_validates_without_opening_smtp_connection(self):
        settings = {
            "REPORT_DELIVERY_MODE": "smtp",
            "REPORT_RECIPIENT": "manager@example.org",
            "REPORT_SENDER": "reports@example.org",
            "REPORT_ALLOWED_RECIPIENT_DOMAINS": "example.org",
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

    def test_legacy_config_and_delivery_fail_closed_before_data_or_smtp(self):
        for domain, code in (("", "report_recipient_domains_required"),
                             ("sub.example.org", "report_recipient_domain_denied")):
            with self.subTest(domain=domain), tempfile.TemporaryDirectory() as output, patch.dict(os.environ, {
                **LIVE_SETTINGS, "REPORT_ALLOWED_RECIPIENT_DOMAINS": domain, "REPORT_OUTPUT_DIR": output,
            }, clear=True), patch("report.load_report_readiness") as readiness, \
                 patch("report.load_report_data") as load, patch("report._smtp_send") as smtp, \
                 patch("report._append_db_log") as database, redirect_stdout(StringIO()):
                self.assertEqual(check_report_readiness(), 1)
                self.assertEqual(run_report(), 1)
                self.assertEqual([c.args[0]["error_code"] for c in database.call_args_list], [code, code])
                readiness.assert_not_called()
                load.assert_not_called()
                smtp.assert_not_called()

    def test_legacy_audit_failure_never_unreserves_an_accepted_or_unaudited_attempt(self):
        def fake_pdf(data, path, *args):
            path.write_bytes(b"%PDF-1.4")
            return 1

        for known_rejected, file_fails, db_fails, status, reserved in (
            (False, True, True, 1, True),
            (False, True, False, 0, True),
            (False, False, True, 0, True),
            (True, True, True, 1, True),
            (True, True, False, 1, False),
        ):
            with self.subTest(rejected=known_rejected, file_fails=file_fails, db_fails=db_fails), \
                 tempfile.TemporaryDirectory() as output, patch.dict(os.environ, {
                     **LIVE_SETTINGS, "REPORT_OUTPUT_DIR": output,
                 }, clear=True), patch("report.build_pdf", side_effect=fake_pdf), \
                 patch("report.load_report_data", return_value=SimpleNamespace(
                     report_week=date(2026, 12, 7), as_of_date=None, objects=[], revision=1,
                 )), patch("report._append_log", side_effect=OSError() if file_fails else None) as json_log, \
                 patch("report._append_db_log", side_effect=OSError() if db_fails else None) as db_log, \
                 patch("report._smtp_send", side_effect=ReportError("smtp_data_rejected_temporary")
                       if known_rejected else None) as smtp, redirect_stdout(StringIO()):
                self.assertEqual(run_report(), status)
                self.assertEqual(bool(list(Path(output).glob("log/delivery-reservations/*.json"))), reserved)
                smtp.assert_called_once()
                json_log.assert_called_once()
                db_log.assert_called_once()
                result = db_log.call_args.args[0]
                self.assertEqual(result["status"], "failed" if known_rejected else "accepted_by_relay")
                self.assertFalse(result["delivery_confirmed"])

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
