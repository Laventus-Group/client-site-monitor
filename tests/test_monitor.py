"""Unit tests for the pure helpers in monitor.py. Run: python -m unittest"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import monitor  # noqa: E402


class RegistrableDomain(unittest.TestCase):
    def test_uk_second_level(self):
        self.assertEqual(monitor.get_registrable_domain("www.jacksonelectrical.co.uk"), "jacksonelectrical.co.uk")
        self.assertEqual(monitor.get_registrable_domain("careers.livwarm.co.uk"), "livwarm.co.uk")

    def test_generic(self):
        self.assertEqual(monitor.get_registrable_domain("www.beyond-skin.clinic"), "beyond-skin.clinic")
        self.assertEqual(monitor.get_registrable_domain("thistle.group"), "thistle.group")


class RdapParsing(unittest.TestCase):
    def test_expiration_event(self):
        data = {"events": [
            {"eventAction": "registration", "eventDate": "2010-01-01T00:00:00Z"},
            {"eventAction": "expiration", "eventDate": "2027-05-21T09:15:09.687Z"},
        ]}
        self.assertEqual(monitor.parse_rdap_expiry(data),
                         datetime(2027, 5, 21, 9, 15, 9, 687000, tzinfo=timezone.utc))

    def test_no_expiration(self):
        self.assertIsNone(monitor.parse_rdap_expiry({"events": []}))
        self.assertIsNone(monitor.parse_rdap_expiry({}))


class KeepLastGood(unittest.TestCase):
    def test_fresh_result_wins(self):
        self.assertEqual(monitor.keep_last_good(("2027-01-01", 30), "2026-01-01"), ("2027-01-01", 30))

    def test_error_falls_back_to_previous_date(self):
        future = (datetime.now(timezone.utc) + timedelta(days=40)).strftime("%Y-%m-%d")
        date_str, days = monitor.keep_last_good(("ERROR", None), future)
        self.assertEqual(date_str, future)
        # Stored dates are midnight-based, so it's 39 or 40 depending on the hour.
        self.assertIn(days, (39, 40))

    def test_error_with_no_previous_date(self):
        self.assertEqual(monitor.keep_last_good(("ERROR", None), "ERROR"), ("ERROR", None))
        self.assertEqual(monitor.keep_last_good(("UNKNOWN", None), ""), ("UNKNOWN", None))

    def test_not_https(self):
        self.assertEqual(monitor.keep_last_good((None, None), "2027-01-01"), (None, None))


class FakeResponse:
    def __init__(self, status=200, url="https://example.co.uk/", text="<html>Welcome</html>",
                 content_type="text/html; charset=utf-8"):
        self.status_code, self.url, self.text = status, url, text
        self.headers = {"Content-Type": content_type}


class EvaluateResponse(unittest.TestCase):
    site = {"name": "Example", "url": "https://example.co.uk/", "must_contain": [], "must_not_contain": []}

    def test_ok(self):
        self.assertEqual(monitor.evaluate_response(self.site, FakeResponse()), (True, "HTTP 200", "ok"))

    def test_http_error(self):
        self.assertEqual(monitor.evaluate_response(self.site, FakeResponse(503))[:2], (False, "HTTP 503"))
        self.assertEqual(monitor.evaluate_response(self.site, FakeResponse(503))[2], "http")

    def test_suspended_page(self):
        r = FakeResponse(url="https://example.co.uk/cgi-sys/suspendedpage.cgi")
        self.assertEqual(monitor.evaluate_response(self.site, r)[2], "content")
        r = FakeResponse(text="<h1>This Account has been suspended.</h1>")
        self.assertFalse(monitor.evaluate_response(self.site, r)[0])

    def test_www_redirect_is_fine_other_domain_is_not(self):
        self.assertTrue(monitor.evaluate_response(self.site, FakeResponse(url="https://www.example.co.uk/home"))[0])
        up, detail, kind = monitor.evaluate_response(self.site, FakeResponse(url="https://parked-domains.com/x"))
        self.assertEqual((up, kind), (False, "content"))
        self.assertIn("parked-domains.com", detail)

    def test_keywords_case_insensitive(self):
        site = dict(self.site, must_contain=["welcome"], must_not_contain=["casino"])
        self.assertTrue(monitor.evaluate_response(site, FakeResponse())[0])
        self.assertFalse(monitor.evaluate_response(site, FakeResponse(text="<html>Hello</html>"))[0])
        self.assertFalse(monitor.evaluate_response(site, FakeResponse(text="<html>Welcome to CASINO</html>"))[0])


class CleanAppPassword(unittest.TestCase):
    def test_strips_bom_spaces_newline(self):
        self.assertEqual(monitor.clean_app_password("﻿abcd efgh ijkl mnop\n"), "abcdefghijklmnop")


class FormatDuration(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(monitor.format_duration(timedelta(minutes=45)), "45m")
        self.assertEqual(monitor.format_duration(timedelta(hours=3, minutes=20)), "3h 20m")
        self.assertEqual(monitor.format_duration(timedelta(days=2, hours=4, minutes=5)), "2d 4h")


if __name__ == "__main__":
    unittest.main()
