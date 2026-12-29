#!/usr/bin/env python3
"""Optional Telegram alert sender for GitHub Actions.

Gracefully no-ops when TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset, or when
there are no newly detected diff events in `reports/new-events.json`.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path


def send_telegram_alert(root: Path) -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM_SKIP: secrets not configured")
        return 0

    events_file = root / "reports" / "new-events.json"
    if not events_file.exists():
        print("TELEGRAM_SKIP: no new-events.json")
        return 0

    events = json.loads(events_file.read_text(encoding="utf-8"))
    if not events:
        print("TELEGRAM_SKIP: 0 new events")
        return 0

    site_url = os.environ.get("PFD_RULE_WATCH_PAGE_URL", "https://propfirmsdrama.com/rule-watch/")
    lines = [f"🚨 Prop Firm 條款異動雷達：偵測到 {len(events)} 處官方條款／字眼改動", ""]
    for ev in events[:8]:
        sev = ev.get("severity_zh", "條款修訂")
        firm = ev.get("firm_name", ev.get("firm", ""))
        label = ev.get("label", "")
        add_n = ev.get("added_lines", 0)
        rem_n = ev.get("removed_lines", 0)
        topics = "、".join(ev.get("topics_zh") or [])
        lines.append(f"• [{sev}] {firm} — {label} (+{add_n}/-{rem_n})")
        if topics:
            lines.append(f"  範疇：{topics}")
        lines.append(f"  原文：{ev.get('url', '')}")
    if len(events) > 8:
        lines.append(f"…另有 {len(events) - 8} 處變動")
    lines.append("")
    lines.append(f"完整紅綠原文對照：{site_url}")

    payload = json.dumps({
        "chat_id": chat_id,
        "text": "\n".join(lines)[:4000],
        "disable_web_page_preview": True,
    }).encode("utf-8")

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            print(f"TELEGRAM_ERR: HTTP {resp.status}", file=sys.stderr)
            return 1
    print(f"TELEGRAM_SENT: {len(events)} events")
    return 0


if __name__ == "__main__":
    raise SystemExit(send_telegram_alert(Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()))
