import contextlib
import csv
import io
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from paperpilot.alpaca import Credentials
from scripts import download_minute_bars as dl

UTC = timezone.utc
CREDS = Credentials("not-a-real-key", "not-a-real-secret")
DAY = date(2025, 11, 28)
OPEN = datetime(2025, 11, 28, 14, 30, tzinfo=UTC)
CLOSE = datetime(2025, 11, 28, 18, 0, tzinfo=UTC)


def bar(t):
    return {"t": dl.iso(t), "o": 100, "h": 101, "l": 99, "c": 100, "v": 123}


class MinuteDownloadTest(unittest.TestCase):
    def test_calendar_honors_half_day_and_skips_in_progress(self):
        def request(url, query, creds):
            self.assertTrue(url.endswith("/v2/calendar"))
            return [{"date": "2025-11-28", "open": "09:30", "close": "13:00"},
                    {"date": "2025-12-01", "open": "09:30", "close": "16:00"}]
        sessions = dl.completed_sessions(
            CREDS, DAY, date(2025, 12, 1), datetime(2025, 12, 1, 15, tzinfo=UTC), request)
        self.assertEqual(sessions, {DAY: (OPEN, CLOSE)})

    def test_paginates_filters_extended_hours_and_writes_contract(self):
        rows = [bar(OPEN + timedelta(minutes=i)) for i in range(-1, 211)]
        calls = []
        def request(url, q, creds):
            self.assertEqual(url, dl.DATA_URL)
            self.assertEqual(q["adjustment"], "split")
            self.assertEqual(q["end"], "2025-11-28T17:59:00Z")
            calls.append(q)
            return {"bars": {"SPY": rows[101:] if q.get("page_token") else rows[:101]},
                    "next_page_token": None if q.get("page_token") else "next"}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "SPY.csv"
            self.assertEqual(dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "sip", path, request), 210)
            with path.open(newline="") as f:
                self.assertTrue(f.readline().startswith("# REAL minute bars. Source: Alpaca"))
                written = list(csv.reader(f))
            self.assertEqual(tuple(written[0]), dl.HEADER)
            self.assertEqual((written[1][0], written[-1][0]), (dl.iso(OPEN), "2025-11-28T17:59:00Z"))
            self.assertEqual(len(written), 211)
        self.assertEqual(len(calls), 2)

    def test_partial_session_is_retained_with_warning(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "SPY.csv"
            warning = io.StringIO()
            with contextlib.redirect_stderr(warning):
                count = dl.download_symbol(
                    CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "iex", path,
                    lambda *_: {"bars": {"SPY": [bar(OPEN), bar(OPEN + timedelta(minutes=2))]}})
            self.assertEqual(count, 2)
            self.assertIn("208 missing minute bar(s) across 1 session(s)", warning.getvalue())
            self.assertNotIn("2025-11-28T14:31:00Z", path.read_text())
            self.assertEqual(len(path.read_text().splitlines()), 4)

    def test_no_bars_do_not_overwrite_prior_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "SPY.csv"
            path.write_text("previous")
            with self.assertRaisesRegex(dl.DownloadError, "no regular-session bars"):
                dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "sip", path,
                                   lambda *_: {"bars": {"SPY": [bar(CLOSE)]}})
            self.assertEqual(path.read_text(), "previous")

    def test_strict_missing_bars_do_not_overwrite_prior_file(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "SPY.csv"
            path.write_text("previous")
            with self.assertRaisesRegex(dl.DownloadError, "missing minute bar"):
                dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "sip", path,
                                   lambda *_: {"bars": {"SPY": [bar(OPEN)]}}, strict=True)
            self.assertEqual(path.read_text(), "previous")
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_cli_failure_does_not_print_credentials(self):
        out = io.StringIO()
        with patch.object(dl, "credentials_from_env", return_value=CREDS), \
                patch.object(dl, "completed_sessions", side_effect=dl.DownloadError("no data")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(dl.main(["--start", "2025-11-28", "--end", "2025-11-28"]), 1)
        self.assertIn("no data", out.getvalue())
        self.assertNotIn(CREDS.key_id, out.getvalue())
        self.assertNotIn(CREDS.secret, out.getvalue())

    def test_repeated_page_token_fails(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(dl.DownloadError, "repeated pagination"):
                dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "sip", Path(tmp) / "SPY.csv",
                                   lambda *_: {"bars": {}, "next_page_token": "same"})

    def test_http_errors_hide_server_message_and_use_get(self):
        with patch.object(dl, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(dl.DATA_URL, 403, CREDS.secret, None, None)
            with self.assertRaisesRegex(dl.DownloadError, "HTTP 403") as err:
                dl.get_json(dl.DATA_URL, {"symbols": "SPY"}, CREDS)
            self.assertNotIn(CREDS.secret, str(err.exception))
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
        self.assertIsNone(dl.NoRedirects().redirect_request(None, None, 302, "", {}, "https://example.com"))

if __name__ == "__main__":
    unittest.main()


class AdjustmentOptionTest(unittest.TestCase):
    def test_adjustment_all_is_requested_and_recorded_in_header(self):
        def request(url, q, creds):
            self.assertEqual(q["adjustment"], "all")
            return {"bars": {"SPY": [bar(OPEN)]}}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "SPY.csv"
            with contextlib.redirect_stderr(io.StringIO()):
                dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "iex", path, request, adjustment="all")
            self.assertIn("(feed=iex, adjustment=all)", path.read_text().splitlines()[0])

    def test_unknown_adjustment_rejected(self):
        with self.assertRaises(dl.DownloadError):
            dl.download_symbol(CREDS, "SPY", {DAY: (OPEN, CLOSE)}, "sip", Path("unused.csv"),
                               lambda *_: {}, adjustment="dividend")
