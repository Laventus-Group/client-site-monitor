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
