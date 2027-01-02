import sys
import unittest
from pathlib import Path

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from checks import Check, parse_check_line  # noqa: E402


class ParseCheckLineTests(unittest.TestCase):
    def test_full_line_with_details_and_message(self):
        line = (
            "::bentra-check status=passed,name=Health check,url=https://web.bentra.app,"
            "response_time=342ms::The application is responding and healthy."
        )
        check = parse_check_line(line)
        self.assertEqual(
            check,
            Check(
                name="Health check",
                status="passed",
                message="The application is responding and healthy.",
                details={"url": "https://web.bentra.app", "response_time": "342ms"},
            ),
        )

    def test_message_is_optional(self):
        check = parse_check_line("::bentra-check status=failed,name=Smoke::")
        self.assertEqual(check.status, "failed")
        self.assertEqual(check.message, "")

    def test_name_defaults_when_missing(self):
        self.assertEqual(parse_check_line("::bentra-check status=info::hi").name, "Check")

    def test_escaped_comma_and_double_colon_in_values(self):
        line = "::bentra-check status=warning,name=A%2C B,note=x%3A%3Ay::msg"
        check = parse_check_line(line)
        self.assertEqual(check.name, "A, B")
        self.assertEqual(check.details, {"note": "x::y"})

    def test_whitespace_around_pairs_is_tolerated(self):
        check = parse_check_line("::bentra-check status=passed , name = Ping ::ok")
        self.assertEqual(check.name, "Ping")
        self.assertEqual(check.message, "ok")

    def test_invalid_status_is_rejected(self):
        self.assertIsNone(parse_check_line("::bentra-check status=green,name=x::m"))

    def test_missing_status_is_rejected(self):
        self.assertIsNone(parse_check_line("::bentra-check name=x::m"))

    def test_non_check_lines_return_none(self):
        for line in ("plain output", "::bentra-check", "::notice title=x::y", ""):
            self.assertIsNone(parse_check_line(line), line)

    def test_leading_whitespace_is_ignored(self):
        self.assertIsNotNone(parse_check_line("   ::bentra-check status=passed::ok"))
