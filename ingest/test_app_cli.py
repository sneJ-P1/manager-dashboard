from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stderr
from datetime import date
from pathlib import Path
from unittest.mock import Mock, call, patch

import app


WEEK = date(2026, 12, 14)
AS_OF = date(2026, 12, 16)
FINGERPRINT = "a" * 64
HAS_SOURCE_CHECK = Path(__file__).with_name("source.py").is_file()


class AppCliTests(unittest.TestCase):
    def setUp(self):
        self.handlers = Mock()
        self.handlers.once.return_value = True
        self.handlers.publish.return_value = True
        self.handlers.report.return_value = 0
        self.handlers.report_check.return_value = 1
        self.handlers.schedule.return_value = 1
        self.handlers.source_check.return_value = 0
        for path, handler in (
            ("app.sync_once", self.handlers.once),
            ("app.publish_once", self.handlers.publish),
            ("report.run_report", self.handlers.report),
            ("report.check_report_readiness", self.handlers.report_check),
            ("report_schedule.run_cli", self.handlers.schedule),
        ):
            self.enterContext(patch(path, handler))
        if HAS_SOURCE_CHECK:
            self.enterContext(patch("source.check_source", self.handlers.source_check))
        # A parser regression must not leave the test in the serve loop.
        self.enterContext(patch("app.time.sleep", side_effect=AssertionError("unexpected serve loop")))

    def invoke(self, *args):
        with patch("sys.argv", ["app.py", *args]):
            return app.main()

    def assert_rejected(self, args):
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as result:
            self.invoke(*args)
        self.assertEqual(result.exception.code, 2)
        self.assertIn("error:", stderr.getvalue())
        self.assertEqual(self.handlers.mock_calls, [])

    def assert_dispatch(self, args, expected_call, exit_code=0):
        self.handlers.reset_mock()
        self.assertEqual(self.invoke(*args), exit_code)
        self.assertEqual(self.handlers.mock_calls, [expected_call])

    def test_incompatible_arguments_are_rejected_before_handlers(self):
        cases = (
            ("serve", "--sample"),
            ("once", "--week", WEEK.isoformat()),
            ("once", "--confirm-removals", "A" * 64),
            ("publish", "--week", "invalid-date"),
            ("publish", "--week", WEEK.isoformat()),
            ("publish", "--week", WEEK.isoformat(), "--as-of-date", AS_OF.isoformat(), "--confirm-removals", FINGERPRINT),
            ("rollback", "--week", WEEK.isoformat(), "--revision", "0", "--reason", "Сверка"),
            ("rollback", "--week", WEEK.isoformat(), "--revision", "1", "--reason", " "),
            ("report", "--sample", "--week", WEEK.isoformat()),
            ("report-check", "--week", WEEK.isoformat()),
            ("report-preview",),
            ("report-preview", "--job", "fixture", "--sample"),
            ("report-schedule-check", "--job", "fixture"),
            ("report-dispatch", "--week", WEEK.isoformat()),
        )
        for args in cases:
            with self.subTest(args=args):
                self.handlers.reset_mock()
                self.assert_rejected(args)

    def test_once_publish_and_rollback_dispatch_only_to_writer(self):
        self.assert_dispatch(("once", "--confirm-removals", FINGERPRINT), call.once(FINGERPRINT))
        self.assert_dispatch(
            ("publish", "--week", WEEK.isoformat(), "--as-of-date", AS_OF.isoformat()),
            call.publish(WEEK, AS_OF),
        )
        self.assert_dispatch(
            ("rollback", "--week", WEEK.isoformat(), "--revision", "2", "--reason", " Сверка "),
            call.publish(WEEK, None, revision=2, reason="Сверка"),
        )
        self.handlers.once.return_value = False
        self.assert_dispatch(("once",), call.once(None), exit_code=1)

    def test_report_and_schedule_commands_dispatch_only_to_requested_handler(self):
        cases = (
            (("report", "--sample"), call.report(report_week=None, sample=True), 0),
            (("report", "--week", WEEK.isoformat()), call.report(report_week=WEEK, sample=False), 0),
            (("report-check",), call.report_check(), 1),
            (
                ("report-preview", "--job", "fixture", "--week", WEEK.isoformat()),
                call.schedule("report-preview", "fixture", WEEK),
                1,
            ),
            (("report-schedule-check",), call.schedule("report-schedule-check", None, None), 1),
            (("report-dispatch",), call.schedule("report-dispatch", None, None), 1),
        )
        for args, handler, code in cases:
            with self.subTest(args=args):
                self.assert_dispatch(args, handler, exit_code=code)

    def test_serve_rejects_short_interval_without_a_poll(self):
        with patch.dict(os.environ, {"POLL_INTERVAL_SECONDS": "59"}), self.assertRaises(SystemExit) as result:
            self.invoke("serve")
        self.assertIn("at least 60", str(result.exception))
        self.assertEqual(self.handlers.mock_calls, [])

    @unittest.skipUnless(HAS_SOURCE_CHECK, "source-check is available only with the MTP adapter")
    def test_source_check_refuses_options_and_does_not_dispatch_writers(self):
        self.assert_rejected(("source-check", "--week", WEEK.isoformat()))
        self.assert_dispatch(("source-check",), call.source_check())


if __name__ == "__main__":
    unittest.main()
