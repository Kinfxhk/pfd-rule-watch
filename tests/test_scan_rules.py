import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scan_rules  # noqa: E402


class TestScanRules(unittest.TestCase):
    def test_clean_html_strips_nav_footer_and_related_articles(self):
        raw = """
        <html><body>
          <header><nav>Sign in | Home</nav></header>
          <article>
            <h1>Payout Policy</h1>
            <p>Updated over a week ago</p>
            <p>Minimum payout is $500 per request.</p>
            <p>Consistency requirement is 40% during Sim-Funded.</p>
            <p>All open positions must be closed before 4:59 PM ET.</p>
            <p>Hedging across accounts is strictly prohibited.</p>
            <p>Buffer requirements apply to first three payouts.</p>
            <p>Account sharing leads to immediate termination.</p>
            <p>Violation forfeits accrued simulated profits.</p>
            <p>Related Articles</p>
            <p>Rapid EOD 50k - A Comprehensive Look</p>
            <p>Did this answer your question?</p>
          </article>
          <footer>Copyright © 2026 Example Prop</footer>
        </body></html>
        """
        cleaned = scan_rules.clean_html_to_text(raw)
        self.assertIn("Minimum payout is $500 per request.", cleaned)
        self.assertIn("Consistency requirement is 40% during Sim-Funded.", cleaned)
        self.assertNotIn("Updated over a week ago", cleaned)
        self.assertNotIn("Rapid EOD 50k", cleaned)
        self.assertNotIn("Copyright", cleaned)
        self.assertNotIn("Sign in", cleaned)

    def test_interstitial_detection(self):
        cf_html = "<html><title>Just a moment...</title><body>Checking your browser before accessing. Cloudflare Ray ID: 1234</body></html>"
        self.assertTrue(scan_rules.is_interstitial(cf_html))
        normal_html = "<html><body><article><p>Trading rules and payout policy for funded traders.</p></article></body></html>"
        self.assertFalse(scan_rules.is_interstitial(normal_html))

    def test_blocked_fetch_preserves_baseline_and_emits_no_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "watchlist.json").write_text(json.dumps({
                "firms": {"acme": {"name": "Acme Prop", "priority": 1}},
                "pages": [{
                    "key": "acme_payout",
                    "firm": "acme",
                    "label": "Acme Payout Policy",
                    "category": "payout",
                    "kind": "html",
                    "url": "https://example.test/payout",
                }],
            }), encoding="utf-8")

            baseline_text = "Payout Policy\nMinimum payout is $500.\nNo lifetime payout cap applies.\nConsistency is 30%."
            with mock.patch.object(scan_rules, "fetch_page", return_value=(True, baseline_text, "ok")):
                feed1 = scan_rules.scan_watchlist(root, init_mode=True)
            self.assertEqual(feed1["stats"]["ok_pages"], 1)
            self.assertEqual(feed1["stats"]["events_today"], 0)

            # Next day Cloudflare blocks fetch -> must preserve snapshot and emit 0 events
            with mock.patch.object(scan_rules, "fetch_page", return_value=(False, "", "HTTP 403")):
                feed2 = scan_rules.scan_watchlist(root, init_mode=False)
            self.assertEqual(feed2["stats"]["blocked_pages"], 1)
            self.assertEqual(feed2["stats"]["events_today"], 0)
            self.assertEqual((root / "snapshots" / "acme_payout.txt").read_text(encoding="utf-8").strip(), baseline_text)

            # Following day real stealth change appears -> must emit high-severity diff
            updated_text = "Payout Policy\nMinimum payout is $1,000.\nA $25,000 daily profit limit applies.\nConsistency is 40%."
            with mock.patch.object(scan_rules, "fetch_page", return_value=(True, updated_text, "ok")):
                feed3 = scan_rules.scan_watchlist(root, init_mode=False)
            self.assertEqual(feed3["stats"]["ok_pages"], 1)
            self.assertEqual(feed3["stats"]["events_today"], 1)
            ev = feed3["events"][0]
            self.assertEqual(ev["severity"], "high")
            self.assertIn("出金規則", ev["topics_zh"])
            self.assertTrue(len(ev["hunks"]) >= 1)
            self.assertIn("Minimum payout is $500.", ev["hunks"][0]["removed"])
            self.assertIn("Minimum payout is $1,000.", ev["hunks"][0]["added"])


    def test_interleave_by_host_and_body_fallback(self):
        items = [
            {"key": "a1", "url": "https://a.example/1"},
            {"key": "a2", "url": "https://a.example/2"},
            {"key": "b1", "url": "https://b.example/1"},
            {"key": "c1", "url": "https://c.example/1"},
        ]
        order = [x["key"] for x in scan_rules.interleave_by_host(items)]
        self.assertEqual(order, ["a1", "b1", "c1", "a2"])

        short_main = """
        <html><body>
          <main><h1>Terms</h1></main>
          <section><p>Section 1: All simulated accounts remain subject to compliance review, consistency thresholds, and prohibited conduct clauses across all regions.</p></section>
        </body></html>
        """
        extracted = scan_rules.clean_html_to_text(short_main)
        self.assertIn("prohibited conduct clauses", extracted)

    def test_public_url_conversion(self):
        self.assertEqual(
            scan_rules.public_url_for({
                "kind": "zendesk",
                "url": "https://takeprofittraderhelp.zendesk.com/api/v2/help_center/en-us/articles/22447557656477.json",
            }),
            "https://takeprofittraderhelp.zendesk.com/hc/en-us/articles/22447557656477",
        )
        self.assertEqual(
            scan_rules.public_url_for({
                "kind": "md",
                "url": "https://docs.vestmarkets.com/vest-capital/loss-limits.md",
            }),
            "https://docs.vestmarkets.com/vest-capital/loss-limits",
        )


if __name__ == "__main__":
    unittest.main()
