import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scan_rules as scan  # noqa: E402


PAGE = {"key": "rules", "firm": "example", "label": "Rules", "url": "https://example.test/rules"}
RULES = "Each account must complete at least five trading days before a payout. " * 3
MISSING = "# Page Not Found\nThe URL `vest-capital/rules` does not exist. This page may have been moved, renamed, or deleted.\n## Suggested Pages\nSee the Overview."


class TestFetch(unittest.TestCase):
    def test_markdown_error_pages_and_embedded_html(self):
        session = mock.Mock()
        for body, status in [
            (MISSING, "error"),
            ("<html><title>Just a moment...</title>" + RULES, "blocked"),
            ("<!doctype html><html><body>Sign in" + RULES, "error"),
            ("# Rules\n<figure>Chart</figure>\n" + RULES, "ok"),
        ]:
            with self.subTest(body=body[:30]):
                session.get.return_value = mock.Mock(status_code=200, text=body)
                ok, text, detail = scan.fetch_page(session, dict(PAGE, kind="md"))
                self.assertEqual(scan.classify_fetch_status(ok, detail), status)
                self.assertEqual(bool(text), ok)

    @mock.patch("time.sleep")
    @mock.patch("urllib.request.urlopen")
    def test_urllib_http_errors_preserve_status_and_retry_policy(self, urlopen, sleep):
        for code, expected, attempts in [(403, "blocked", 2), (429, "blocked", 2), (404, "error", 1)]:
            with self.subTest(code=code):
                urlopen.reset_mock()
                urlopen.side_effect = urllib.error.HTTPError(PAGE["url"], code, "error", {}, None)
                ok, _, detail = scan.fetch_page(None, PAGE)
                self.assertEqual(detail, f"HTTP {code}")
                self.assertEqual(scan.classify_fetch_status(ok, detail), expected)
                self.assertEqual(urlopen.call_count, attempts)

    @mock.patch("time.sleep")
    @mock.patch("urllib.request.urlopen")
    def test_declared_charset_and_invalid_bytes(self, urlopen, sleep):
        response = urlopen.return_value.__enter__.return_value
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = "text/html; charset=windows-1252"
        response.read.return_value = ("<p>Fee £10. " + RULES + "</p>").encode("cp1252")
        ok, text, _ = scan.fetch_page(None, PAGE)
        self.assertTrue(ok)
        self.assertIn("£10", text)
        response.headers.replace_header("Content-Type", "text/html; charset=utf-8")
        self.assertFalse(scan.fetch_page(None, PAGE)[0])

    def test_browser_rejects_partial_response(self):
        api = mock.MagicMock()
        browser = api.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        page = browser.new_context.return_value.new_page.return_value
        page.goto.return_value.status = 206
        page.content.return_value = "<p>" + RULES + "</p>"
        with mock.patch.dict(sys.modules, {"playwright.sync_api": api}):
            self.assertEqual(scan.fetch_via_playwright(PAGE["url"]), (False, "", "pw_http_206"))

    @mock.patch("time.sleep")
    def test_timeout_recovery_and_lossy_decode(self, sleep):
        session = mock.Mock()
        session.get.side_effect = [TimeoutError, mock.Mock(status_code=200, text=RULES)]
        self.assertTrue(scan.fetch_page(session, PAGE)[0])
        self.assertEqual(session.get.call_count, 2)
        session.get.side_effect = None
        session.get.return_value = mock.Mock(status_code=200, text=RULES + "Fee \ufffd10")
        self.assertFalse(scan.fetch_page(session, PAGE)[0])


class TestDiff(unittest.TestCase):
    def test_rule_values_survive_html_cleaning(self):
        raw = "<table><tr><td>Max accounts</td><td>3</td><td>10</td><td>5%</td><td>No</td><td>14 days</td></tr></table>"
        text = scan.clean_html_to_text(raw + "<p>Updated 2 days ago</p>")
        self.assertIn("3", text)
        self.assertIn("10", text)
        self.assertIn("5%", text)
        self.assertIn("No", text)
        self.assertIn("14 days", text)
        self.assertNotIn("Updated", text)
        self.assertNotEqual(text, scan.clean_html_to_text(raw.replace(">3<", ">4<")))

    def test_long_terms_excerpt_shows_change_after_common_prefix(self):
        prefix = "Terms apply. " * 75
        old, new = prefix + "Fee $100", prefix + "Fee $500"
        hunks, _, _, added, removed = scan.build_structured_hunks(old, new)
        self.assertEqual((added, removed), ([new], [old]))
        self.assertTrue(hunks[0]["truncated"])
        self.assertIn("$100", hunks[0]["removed"][0])
        self.assertIn("$500", hunks[0]["added"][0])
        self.assertLessEqual(len(hunks[0]["added"][0]), 600)

    def test_keyword_stems_match_complete_words(self):
        for term, topic in [("Hedging is prohibited", "禁止行為"), ("Copy trading", "跟單／多帳戶"),
                            ("Consistency", "一致性規則"), ("Account termination", "禁止行為"),
                            ("Restricted countries", "受限地區"), ("Payouts", "出金規則"),
                            ("Withdrawals", "出金規則"), ("Live accounts", "實盤轉移")]:
            with self.subTest(term=term):
                severity, topics, _ = scan.classify_change(PAGE, [term], ["Old policy"])
                self.assertEqual(severity, "high")
                self.assertIn(topic, topics)
        self.assertEqual(scan.classify_change(PAGE, ["Hedgehog"], ["Banner"])[0], "low")
        self.assertIn("實盤轉移", scan.classify_change(PAGE, ["PRO+ Account"], [])[1])


class TestScanState(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.watchlist = self.root / "watchlist.json"
        self.watchlist.write_text(json.dumps({"pages": [PAGE]}))
        self.snapshot = self.root / "snapshots/rules.txt"
        self.index = self.root / "snapshots/index.json"
        self.now = datetime(2027, 1, 1, 12, tzinfo=scan.HKT)
        self.enterContext(mock.patch.object(scan, "now_hkt", return_value=self.now))
        self.enterContext(mock.patch.object(scan, "cffi_requests", None))

    def scan_text(self, text):
        with mock.patch.object(scan, "fetch_page", return_value=(True, text, "ok")):
            return scan.scan_watchlist(self.root)

    def test_recover_from_saved_gitbook_error_without_false_diff(self):
        self.watchlist.write_text(json.dumps({"pages": [dict(PAGE, kind="md")]}))
        self.snapshot.parent.mkdir()
        self.snapshot.write_text(MISSING + "\n")
        feed = self.scan_text(RULES)
        self.assertEqual(feed["stats"]["new_baselines"], 1)
        self.assertEqual(feed["events"], [])
        self.assertEqual(self.snapshot.read_text(), RULES + "\n")

    def test_missing_page_preserves_good_markdown(self):
        self.watchlist.write_text(json.dumps({"pages": [dict(PAGE, kind="md")]}))
        self.scan_text(RULES)
        before = json.loads(self.index.read_text())["rules"]["sha256"]
        with mock.patch.object(scan, "cffi_requests") as requests:
            requests.Session.return_value.get.return_value = mock.Mock(status_code=200, text=MISSING)
            feed = scan.scan_watchlist(self.root)
        self.assertEqual(feed["stats"]["error_pages"], 1)
        self.assertEqual(feed["events"], [])
        self.assertEqual(self.snapshot.read_text(), RULES + "\n")
        self.assertEqual(json.loads(self.index.read_text())["rules"]["sha256"], before)

    def test_short_values_do_not_trigger_migration_alert(self):
        self.snapshot.parent.mkdir()
        self.snapshot.write_text("Max accounts\nPermitted\n")
        first = self.scan_text("Max accounts\n3\nPermitted\nNo")
        self.assertEqual(first["events"], [])
        second = self.scan_text("Max accounts\n4\nPermitted\nNo")
        self.assertEqual(second["events"][0]["hunks"][0]["removed"], ["3"])

    def test_interruption_does_not_lose_event_on_retry(self):
        self.scan_text("Previous terms")
        self.watchlist.write_text(json.dumps({"pages": [PAGE, dict(PAGE, key="other", url="https://other.test")]}))
        with mock.patch.object(scan, "fetch_page", side_effect=[(True, RULES, "ok"), KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                scan.scan_watchlist(self.root)
        self.assertEqual(self.snapshot.read_text(), "Previous terms\n")
        self.assertEqual(len(self.scan_text(RULES)["events"]), 1)

    def test_stale_index_hash_cannot_hide_a_change(self):
        self.scan_text("Previous terms")
        self.snapshot.write_text("Different recorded terms\n")
        feed = self.scan_text("Previous terms")
        self.assertEqual(self.snapshot.read_text(), "Previous terms\n")
        self.assertEqual(feed["events"][0]["hunks"][0]["removed"], ["Different recorded terms"])

    def test_invalid_or_duplicate_snapshot_keys_fail_before_fetch(self):
        for pages in ([dict(PAGE, key="../outside")], [PAGE, PAGE]):
            self.watchlist.write_text(json.dumps({"pages": pages}))
            with mock.patch.object(scan, "fetch_page") as fetch:
                with self.assertRaisesRegex(ValueError, "snapshot key"):
                    scan.scan_watchlist(self.root)
                fetch.assert_not_called()

    def test_overlapping_scan_cannot_overwrite_archive(self):
        self.scan_text("Initial terms")

        def overlap(*args, **kwargs):
            with self.assertRaisesRegex(RuntimeError, "Another scan"):
                self.scan_text("Other change")
            return True, RULES, "ok"

        with mock.patch.object(scan, "fetch_page", side_effect=overlap):
            scan.scan_watchlist(self.root)
        self.assertEqual(len(self.scan_text(RULES)["events"]), 1)

    def test_archive_write_failure_keeps_previous_state(self):
        self.scan_text("Initial terms")
        with mock.patch.object(scan.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.scan_text(RULES)
        self.assertEqual(self.snapshot.read_text(), "Initial terms\n")
        self.assertEqual(json.loads((self.root / "data/events.json").read_text()), [])
        self.assertEqual(len(self.scan_text(RULES)["events"]), 1)

    def test_calendar_day_counts_and_rerun_alerts(self):
        self.scan_text("Initial terms")
        events = [{"date": (self.now - timedelta(days=n)).date().isoformat(), "firm": PAGE["firm"],
                   "severity": "high"} for n in (6, 7, 29, 30)]
        (self.root / "data/events.json").write_text(json.dumps(events))
        self.scan_text("Changed terms")
        feed = self.scan_text("Changed terms")
        self.assertEqual(feed["stats"]["events_today"], 1)
        self.assertEqual(feed["stats"]["new_events"], 0)
        self.assertTrue(feed["watchlist"][0]["changed_today"])
        self.assertEqual(feed["stats"]["events_7d"], 2)
        self.assertEqual(feed["stats"]["high_7d"], 1)
        self.assertEqual(feed["stats"]["events_30d"], 4)
        self.assertEqual(feed["firms"]["example"]["events_30d"], 4)
        self.assertEqual(json.loads((self.root / "reports/new-events.json").read_text()), [])
        with mock.patch.object(scan, "fetch_page", return_value=(False, "", "HTTP 403")):
            blocked_feed = scan.scan_watchlist(self.root)
        self.assertTrue(blocked_feed["watchlist"][0]["changed_today"])
