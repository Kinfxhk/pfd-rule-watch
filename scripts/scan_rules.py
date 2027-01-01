#!/usr/bin/env python3
"""
Propfirms Drama — Cloud Rule & Hidden-Clause Diff Scanner (pfd-rule-watch)

Designed to run unattended on GitHub Actions (zero local-machine dependency).
Fetches official Prop Firm Terms of Service, Help Center rules, Prohibited
Conduct, Payout Policies, and Restricted Country pages, strips dynamic UI noise,
compares normalized text against versioned snapshots in `snapshots/`, and emits:

  - `data/rule-watch.json`   (public CDN/WordPress feed: stats, watchlist, diffs)
  - `data/events.json`       (rolling archive of up to 300 detected diff events)
  - `reports/latest.md`      (Markdown report for GitHub Step Summary / alerts)
  - `reports/new-events.json` (events detected in THIS run only, for Telegram)

Strict honesty discipline:
  - Blocked / HTTP error / Cloudflare interstitial pages NEVER overwrite the
    baseline snapshot and NEVER emit false "deletion" diffs.
  - Missing or unverified pages are transparently reported as `blocked`/`error`.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html as html_lib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover
    cffi_requests = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

HKT = timezone(timedelta(hours=8))
REPO_DEFAULT = os.environ.get("PFD_RULE_WATCH_REPO", "Kinfxhk/pfd-rule-watch")

INTERSTITIAL_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "checking your browser",
    "enable javascript and cookies to continue",
    "verify you are human",
    "cf-browser-verification",
    "access denied |",
    "ray id:",
)

NOISE_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^Updated\s+(over\s+)?\w+\s+(ago|week|weeks|month|months|day|days|hour|hours|minute|minutes)", re.I),
    re.compile(r"^Updated\s+(this|last)\s+(week|month|year)", re.I),
    re.compile(r"^(Did this answer your question|Was this article helpful|Related Articles|Table of Contents)\b", re.I),
    re.compile(r"^(All Rights Reserved|Copyright\s*©|©\s*20\d\d)\b", re.I),
    re.compile(r"^(Skip to main content|Back to top|Search for articles|Submit a request|Sign in)\s*$", re.I),
    re.compile(r"^\d+\s+out\s+of\s+\d+\s+found\s+this\s+helpful", re.I),
    re.compile(r"^(Have more questions\?|Return to top|Recently viewed articles)\s*$", re.I),
    re.compile(r"^(Share|Print|Tweet|Copy link)\s*$", re.I),
)

# Previous snapshots discarded these standalone values, including table cells.
RULE_VALUE = re.compile(r"(?:\d{1,2}|\d%|[$£€]\d|no|\d+\s*(?:days?|hours?|mins?|minutes?|secs?|seconds?))", re.I)
GITBOOK_NOT_FOUND = re.compile(r"^# Page Not Found\nThe URL .+ does not exist\.", re.I)

# Cut trailing boilerplate sections that frequently fluctuate without rule changes
TAIL_CUT_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^Related Articles\s*$", re.I),
    re.compile(r"^Did this answer your question\??\s*$", re.I),
    re.compile(r"^Was this article helpful\??\s*$", re.I),
    re.compile(r"^Articles in this section\s*$", re.I),
)

CATEGORY_LABELS: dict[str, str] = {
    "terms": "服務條款／法律協議",
    "prohibited": "禁止行為／風控紅線",
    "payout": "出金規則／分潤政策",
    "restricted": "受限地區／資格名單",
    "rules": "核心交易規則",
    "faq": "官方 FAQ／細則",
}

SEVERITY_LABELS: dict[str, str] = {
    "high": "重大條款",
    "medium": "規則修訂",
    "low": "字眼微調",
}

TOPIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("出金規則", re.compile(r"\b(payouts?|withdraw|withdrawals?|profit\s*split|buffer|safety\s*net|minimum\s*payout|rise|plane|wise|ach|crypto\s*payout|request\s*a\s*payout)\b", re.I)),
    ("獲利／出金上限", re.compile(r"\b(cap|capped|limit|maximum\s*payout|lifetime\s*payout|daily\s*profit\s*limit|profit\s*cap|graduation\s*threshold|scaling)\b", re.I)),
    ("禁止行為", re.compile(r"\b(prohibit(?:s|ed|ing|ions?)?|forbidden|ban|banned|gambl(?:e[sd]?|ing)|hedg(?:e[sd]?|ing)|micro[- ]?scalp|tick\s*scalp|arbitrage|high[- ]?frequency|exploit|abuse|all[- ]or[- ]nothing|disposable\s*account|reverse\s*trading|account\s*sharing|forfeit|breach|terminat(?:e[sd]?|ing|ion))\b", re.I)),
    ("受限地區", re.compile(r"\b(restricted\s*countr(?:y|ies)|prohibited\s*jurisdiction|eligib(?:le|ility)|hong\s*kong|taiwan|china|macau|ofac|sanction|travel|vpn|vps|proxy|ip\s*address|resident)\b", re.I)),
    ("回撤／風控", re.compile(r"\b(drawdown|trailing|eod|intraday|daily\s*loss|dll|max\s*loss|liquidation|auto[- ]?liquidat(?:e[sd]?|ing|ion)|flatten|margin|leverage|notional|exposure|stop\s*loss)\b", re.I)),
    ("一致性規則", re.compile(r"\b(consistency|best\s*day|single\s*day|qualifying\s*day|minimum\s*trading\s*day|min\s*days)\b", re.I)),
    ("新聞交易", re.compile(r"\b(news\s*trading|economic\s*release|high[- ]?impact|cpi|fomc|nfp|tier\s*1|before\s*and\s*after)\b", re.I)),
    ("跟單／多帳戶", re.compile(r"\b(copy\s*trad(?:e[sd]?|ing)|group\s*trade|multiple\s*accounts?|max\s*accounts?|household|simultaneous|same\s*direction|correlated|automation|bot|ea|algo)\b", re.I)),
    ("KYC／合規", re.compile(r"\b(kyc|idv|identity|verification|compliance|manual\s*review|interview|freeze|frozen|suspend|audit)\b", re.I)),
    ("收費／重置", re.compile(r"\b(fee|activation\s*fee|reset|subscription|monthly|one[- ]?time|refund|chargeback|billing|pricing)\b", re.I)),
    ("實盤轉移", re.compile(r"\b(live\s*accounts?|transition\s*to\s*live|pro\+|live\s*funded|sim[- ]?funded|express\s*funded)(?!\w)", re.I)),
    ("協議／隱藏條款", re.compile(r"\b(terms\s*of|arbitration|indemnif(?:y|ication|ied)|discretion|sole\s*discretion|modify|amend|without\s*notice|liability|governing\s*law|waiver)\b", re.I)),
)

HIGH_SEVERITY_PATTERN = re.compile(
    r"\b(payouts?|withdraw(?:als?)?|profit\s*split|cap|daily\s*profit|lifetime|prohibit(?:s|ed|ing|ions?)?|forbid(?:s|den)?|ban(?:s|ned|ning)?|forfeit|breach|terminat(?:e[sd]?|ing|ion)|freeze|frozen|"
    r"drawdown|daily\s*loss|consistency|hong\s*kong|taiwan|china|restricted|eligible|kyc|idv|leverage|exposure|hedg(?:e[sd]?|ing)|copy\s*trad(?:e[sd]?|ing)|"
    r"gambl(?:e[sd]?|ing)|vpn|news\s*trading|activation\s*fee|reset|sole\s*discretion|without\s*notice|max\s*accounts?|live\s*accounts?)\b",
    re.I,
)


def now_hkt() -> datetime:
    return datetime.now(HKT)


def is_interstitial(text: str) -> bool:
    head = (text or "")[:10000].lower()
    if any(m in head for m in INTERSTITIAL_MARKERS):
        # Avoid false positives on legitimate legal text mentioning "verify you are human" or similar
        if len(text or "") < 25000 or "cloudflare" in head or "just a moment" in head or "cf-browser-verification" in head:
            return True
    return False


def _strip_noise_lines(raw_text: str) -> str:
    lines: list[str] = []
    for ln in raw_text.splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if len(ln) < 3 and not RULE_VALUE.fullmatch(ln):
            continue
        if any(p.match(ln) for p in TAIL_CUT_MARKERS):
            # Only cut if we already collected substantive content
            if len(lines) >= 8:
                break
            continue
        if any(p.search(ln) for p in NOISE_LINE_PATTERNS):
            continue
        lines.append(ln)
    return "\n".join(lines)


def clean_html_to_text(raw_html: str) -> str:
    if BeautifulSoup is not None:
        noisy_class_re = re.compile(
            r"(related[-_]?articles|intercom-reaction|article-footer|breadcrumb|table-of-contents|toc[-_]|cookie|consent|newsletter|sidebar|share[-_]?buttons)",
            re.I,
        )

        def _extract_from(node: Any) -> str:
            for tag in node.find_all(["script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form", "iframe"]):
                tag.decompose()
            for noisy in list(node.find_all(attrs={"class": noisy_class_re})):
                if getattr(noisy, "attrs", None) is not None:
                    noisy.decompose()
            return _strip_noise_lines(node.get_text("\n"))

        soup = BeautifulSoup(raw_html, "html.parser")
        primary = soup.find("article") or soup.find("main") or soup.find(attrs={"role": "main"})
        if primary is not None:
            txt = _extract_from(BeautifulSoup(str(primary), "html.parser"))
            if len(txt) >= 160:
                return txt
        body = soup.body or soup
        return _extract_from(body)
    else:
        def _clean_regex(chunk: str) -> str:
            c = re.sub(r"<(script|style|noscript|svg|nav|header|footer|aside|form)\b[^>]*>[\s\S]*?</\1>", " ", chunk, flags=re.I)
            c = re.sub(r"<(br|p|div|li|tr|td|th|h[1-6]|section|dt|dd)\b[^>]*>", "\n", c, flags=re.I)
            c = re.sub(r"<[^>]+>", " ", c)
            return _strip_noise_lines(html_lib.unescape(c))

        m = re.search(r"<article\b[^>]*>([\s\S]*?)</article>", raw_html, flags=re.I)
        if not m:
            m = re.search(r"<main\b[^>]*>([\s\S]*?)</main>", raw_html, flags=re.I)
        if m:
            txt = _clean_regex(m.group(1))
            if len(txt) >= 160:
                return txt
        return _clean_regex(raw_html)


def normalize_markdown(md: str) -> str:
    # Strip YAML frontmatter if present
    cleaned = re.sub(r"\A---\s*\n[\s\S]*?\n---\s*\n", "", md)
    return _strip_noise_lines(cleaned)


def fetch_via_playwright(url: str, timeout_ms: int = 30000) -> tuple[bool, str, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False, "", "playwright_unavailable"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="en-US",
            )
            page = context.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(2500)
            html = page.content()
            status = resp.status if resp else 0
            browser.close()
        if status != 200:
            return False, "", f"pw_http_{status}"
        if is_interstitial(html):
            return False, "", "pw_interstitial"
        text = clean_html_to_text(html)
        if "\ufffd" in text:
            return False, "", "pw_decode_error"
        if len(text) < 120:
            return False, "", f"pw_short({len(text)})"
        return True, text, "ok_playwright"
    except Exception as exc:
        return False, "", f"pw_err:{type(exc).__name__}"


def interleave_by_host(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin pages across hostnames so we never burst-hammer one domain."""
    buckets: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    host_order: list[str] = []
    for item in items:
        host = urllib.parse.urlparse(str(item.get("url") or "")).netloc.lower()
        if host not in buckets:
            host_order.append(host)
        buckets[host].append(item)
    out: list[dict[str, Any]] = []
    while host_order:
        next_order: list[str] = []
        for h in host_order:
            q = buckets[h]
            if q:
                out.append(q.popleft())
            if q:
                next_order.append(h)
        host_order = next_order
    return out


def fetch_page(session: Any, item: dict[str, Any], *, use_playwright: bool = False) -> tuple[bool, str, str]:
    url = item["url"]
    kind = item.get("kind", "html")
    primary_err = ""

    for attempt in range(2):
        try:
            if session is not None:
                r = session.get(url, timeout=25, allow_redirects=True)
                status_code = r.status_code
                if status_code == 200:
                    body_text = r.text
            else:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        status_code = resp.status
                        if status_code == 200:
                            body_text = resp.read().decode(resp.headers.get_content_charset() or "utf-8")
                except urllib.error.HTTPError as exc:
                    status_code = exc.code
                    exc.close()

            if status_code != 200:
                primary_err = f"HTTP {status_code}"
                if status_code in (403, 429, 502, 503) and attempt == 0:
                    time.sleep(3.5)
                    continue
            elif (kind != "zendesk" or body_text.lstrip().startswith("<")) and is_interstitial(body_text):
                primary_err = "waf_interstitial"
            else:
                body_text = body_text.removeprefix("\ufeff")
                if kind == "zendesk":
                    payload = json.loads(body_text)
                    art = payload.get("article") or {}
                    title = str(art.get("title") or "").strip()
                    body = str(art.get("body") or "")
                    text = (title + "\n" + clean_html_to_text(body)).strip()
                elif kind == "md":
                    if re.match(r"\s*(?:<!doctype\s+html\b|<html\b)", body_text, re.I):
                        return False, "", "unexpected_html"
                    text = normalize_markdown(body_text)
                    if GITBOOK_NOT_FOUND.match(text):
                        return False, "", "soft_404"
                else:
                    text = clean_html_to_text(body_text)
                if "\ufffd" in text:
                    primary_err = "decode_error"
                    break
                if len(text) >= 120:
                    return True, text, "ok"
                primary_err = f"too_short({len(text)})"
            break
        except Exception as exc:
            primary_err = f"err:{type(exc).__name__}"
            if attempt == 0:
                time.sleep(2.0)
                continue
            break

    if use_playwright and kind == "html":
        pw_ok, pw_text, pw_status = fetch_via_playwright(url)
        if pw_ok:
            return True, pw_text, pw_status
        return False, "", f"{primary_err}+{pw_status}"

    return False, "", primary_err


def _is_trivial_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    # Pure question-count headers like "16 questions" -> "17 questions"
    if re.match(r"^\d+\s+(questions?|articles?|items?)$", s, re.I):
        return True
    return False


def build_structured_hunks(old_text: str, new_text: str, max_hunks: int = 8, max_lines_per_side: int = 12) -> tuple[list[dict[str, Any]], int, int, list[str], list[str]]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    hunks: list[dict[str, Any]] = []
    all_removed: list[str] = []
    all_added: list[str] = []

    for group in sm.get_grouped_opcodes(n=1):
        ctx_before: list[str] = []
        removed: list[str] = []
        added: list[str] = []
        ctx_after: list[str] = []
        seen_change = False

        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                seg = old_lines[i1:i2]
                if not seen_change:
                    ctx_before.extend(seg[-1:])
                else:
                    ctx_after.extend(seg[:1])
            elif tag == "replace":
                seen_change = True
                rem = old_lines[i1:i2]
                add = new_lines[j1:j2]
                removed.extend(rem)
                added.extend(add)
            elif tag == "delete":
                seen_change = True
                removed.extend(old_lines[i1:i2])
            elif tag == "insert":
                seen_change = True
                added.extend(new_lines[j1:j2])

        all_removed.extend(removed)
        all_added.extend(added)

        # Skip pure trivial question-counter hunks from display unless nothing else
        if all(_is_trivial_line(x) for x in removed + added):
            continue

        if len(hunks) < max_hunks:
            truncated = (len(removed) > max_lines_per_side or len(added) > max_lines_per_side
                         or any(len(line) > 600 for line in removed + added)
                         or any(len(line) > 240 for line in ctx_before + ctx_after))
            # Keep late edits visible when both excerpts would show the same prefix.
            for i, (before, after) in enumerate(zip(removed, added)):
                if len(before) >= 600 and before[:600] == after[:600]:
                    end = min(len(before), len(after))
                    first_edit = next((j for j in range(600, end) if before[j] != after[j]), end)
                    start = first_edit - 120
                    removed[i] = "…" + before[start:]
                    added[i] = "…" + after[start:]
            hunks.append({
                "context_before": [x[:240] for x in ctx_before],
                "removed": [x[:600] for x in removed[:max_lines_per_side]],
                "added": [x[:600] for x in added[:max_lines_per_side]],
                "context_after": [x[:240] for x in ctx_after],
                "truncated": truncated,
            })
        elif hunks:
            hunks[-1]["truncated"] = True

    return hunks, len(all_added), len(all_removed), all_added, all_removed


def classify_change(item: dict[str, Any], added: list[str], removed: list[str]) -> tuple[str, list[str], str]:
    substantive_added = [x for x in added if not _is_trivial_line(x)]
    substantive_removed = [x for x in removed if not _is_trivial_line(x)]
    changed_blob = "\n".join(substantive_added + substantive_removed)

    topics: list[str] = []
    for label, pat in TOPIC_RULES:
        if pat.search(changed_blob):
            topics.append(label)
    if not topics:
        cat_zh = CATEGORY_LABELS.get(item.get("category", "rules"), "條款字眼")
        topics = [cat_zh]

    total_sub = len(substantive_added) + len(substantive_removed)
    is_high_cat = item.get("category") in ("terms", "prohibited", "payout", "restricted")
    has_high_kw = bool(HIGH_SEVERITY_PATTERN.search(changed_blob))

    if has_high_kw and (total_sub >= 2 or is_high_cat):
        severity = "high"
    elif total_sub >= 4 or is_high_cat:
        severity = "medium"
    else:
        severity = "low"

    firm_name = item.get("firm_name") or item["firm"]
    label = item["label"]
    topics_str = "、".join(topics[:4])
    summary = (
        f"系統偵測到 {firm_name}《{label}》官方原文有修訂"
        f"（新增 {len(added)} 行／刪除 {len(removed)} 行），"
        f"涉及範疇：{topics_str}。請展開下方紅綠原文對照核實細節。"
    )
    return severity, topics[:5], summary


def maybe_ai_summary(item: dict[str, Any], hunks: list[dict[str, Any]]) -> str | None:
    """Optional opt-in AI triage summary when GEMINI_API_KEY or OPENAI_API_KEY is set in GitHub Secrets."""
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not gemini_key and not openai_key:
        return None

    diff_snippet_lines: list[str] = []
    for h in hunks[:4]:
        for ln in h.get("removed", [])[:6]:
            diff_snippet_lines.append(f"- {ln}")
        for ln in h.get("added", [])[:6]:
            diff_snippet_lines.append(f"+ {ln}")
    diff_snippet = "\n".join(diff_snippet_lines)[:3500]
    if not diff_snippet:
        return None

    prompt = (
        "你是 Prop Firm 條款合規編輯。請根據以下官方頁面文字差異（- 為刪除原文，+ 為新增原文），"
        "用香港書面繁體中文寫 1 至 2 句客觀事實摘要（不超過 90 字）。"
        "規則：只講原文有寫的改動，不猜測原因、不加投資建議、不補寫未出現的數字。\n\n"
        f"平台：{item.get('firm_name', item['firm'])}\n頁面：{item['label']}\n差異：\n{diff_snippet}"
    )

    try:
        if gemini_key:
            model = os.environ.get("PFD_GEMINI_MODEL", "gemini-2.5-flash")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
            body = json.dumps({
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 180},
            }).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            return re.sub(r"\s+", " ", text)[:220] or None

        if openai_key:
            model = os.environ.get("PFD_OPENAI_MODEL", "gpt-4o-mini")
            url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1/chat/completions")
            body = json.dumps({
                "model": model,
                "temperature": 0.1,
                "max_tokens": 180,
                "messages": [{"role": "user", "content": prompt}],
            }).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {openai_key}"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
            return re.sub(r"\s+", " ", text)[:220] or None
    except Exception:
        return None
    return None


def public_url_for(item: dict[str, Any]) -> str:
    if item.get("public_url"):
        return str(item["public_url"])
    url = str(item.get("url") or "")
    m = re.match(r"^(https?://[^/]+)/api/v2/help_center/([^/]+)/articles/(\d+)\.json$", url)
    if m:
        return f"{m.group(1)}/hc/{m.group(2)}/articles/{m.group(3)}"
    if item.get("kind") == "md" and url.endswith(".md"):
        return url[:-3]
    return url


def classify_fetch_status(ok: bool, detail: str) -> str:
    if ok:
        return "ok"
    d = detail.lower()
    if "403" in d or "429" in d or "interstitial" in d or "waf" in d:
        return "blocked"
    return "error"


def _write_atomic(path: Path, text: str) -> None:
    temp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with temp:
            temp.write(text)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def scan_watchlist(
    root: Path,
    *,
    use_playwright: bool = False,
    ai_summary: bool = False,
    init_mode: bool = False,
    repo_slug: str = REPO_DEFAULT,
    limit: int = 0,
) -> dict[str, Any]:
    # Lock a stable file for the entire read/scan/publish cycle. Closing it also
    # releases the lock after exceptions or process termination.
    with (root / "watchlist.json").open("rb") as watchlist:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(watchlist.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(watchlist, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise RuntimeError(f"Another scan is running in {root}") from exc
        return _scan_watchlist(root, json.load(watchlist), use_playwright, ai_summary, init_mode, repo_slug, limit)


def _scan_watchlist(
    root: Path, wl_doc: dict[str, Any], use_playwright: bool, ai_summary: bool,
    init_mode: bool, repo_slug: str, limit: int,
) -> dict[str, Any]:
    snap_dir = root / "snapshots"
    data_dir = root / "data"
    reports_dir = root / "reports"
    snap_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    firms_meta: dict[str, dict[str, Any]] = wl_doc.get("firms") or {}
    items: list[dict[str, Any]] = wl_doc.get("pages") or []
    if limit > 0:
        items = items[:limit]

    keys: set[str] = set()
    for item in items:
        key = item["key"]
        if not key or Path(key).name != key or (snap_dir / f"{key}.txt").is_symlink():
            raise ValueError(f"Invalid snapshot key: {key!r}")
        if key in keys:
            raise ValueError(f"Duplicate snapshot key: {key!r}")
        keys.add(key)

    index_path = snap_dir / "index.json"
    prev_index: dict[str, dict[str, Any]] = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}

    events_path = data_dir / "events.json"
    all_events: list[dict[str, Any]] = json.loads(events_path.read_text(encoding="utf-8")) if events_path.exists() else []

    now = now_hkt()
    now_iso = now.isoformat(timespec="seconds")
    now_display = now.strftime("%Y-%m-%d %H:%M HKT")
    today = now.strftime("%Y-%m-%d")

    session = cffi_requests.Session(impersonate="chrome") if cffi_requests is not None else None
    ordered_items = interleave_by_host(items)
    host_last_fetch: dict[str, float] = {}
    min_host_gap = float(os.environ.get("PFD_HOST_COOLDOWN_SECS", "2.2"))
    pending_snapshots: dict[Path, str] = {}

    new_events: list[dict[str, Any]] = []
    watchlist_rows: list[dict[str, Any]] = []
    ok_count = 0
    blocked_count = 0
    error_count = 0
    new_baselines = 0

    for item in ordered_items:
        host = urllib.parse.urlparse(str(item.get("url") or "")).netloc.lower()
        if host and host in host_last_fetch and min_host_gap > 0:
            elapsed = time.monotonic() - host_last_fetch[host]
            if elapsed < min_host_gap:
                time.sleep(min_host_gap - elapsed)
        key = item["key"]
        firm_slug = item["firm"]
        firm_info = firms_meta.get(firm_slug) or {}
        firm_name = firm_info.get("name") or item.get("firm_name") or firm_slug
        item_enriched = {**item, "firm_name": firm_name}
        cat = item.get("category", "rules")
        cat_zh = CATEGORY_LABELS.get(cat, "交易規則")
        pub_url = public_url_for(item)
        snap_file = snap_dir / f"{key}.txt"
        prev_meta = prev_index.get(key) or {}
        history_url = f"https://github.com/{repo_slug}/commits/main/snapshots/{key}.txt"
        snapshot_url = f"https://github.com/{repo_slug}/blob/main/snapshots/{key}.txt"

        ok, text, detail = fetch_page(session, item_enriched, use_playwright=use_playwright)
        if host:
            host_last_fetch[host] = time.monotonic()
        status = classify_fetch_status(ok, detail)

        if not ok:
            if status == "blocked":
                blocked_count += 1
            else:
                error_count += 1
            # Strictly preserve prior snapshot & hash on failure
            prev_index[key] = {
                **prev_meta,
                "firm": firm_slug,
                "firm_name": firm_name,
                "label": item["label"],
                "category": cat,
                "url": pub_url,
                "fetch_url": item["url"],
                "last_checked": now_iso,
                "last_checked_display": now_display,
                "last_status": status,
                "last_status_detail": detail,
            }
            watchlist_rows.append({
                "key": key,
                "firm": firm_slug,
                "firm_name": firm_name,
                "label": item["label"],
                "category": cat,
                "category_zh": cat_zh,
                "url": pub_url,
                "status": status,
                "status_detail": detail,
                "chars": prev_meta.get("chars"),
                "sha256_short": (prev_meta.get("sha256") or "")[:12] or None,
                "last_checked": now_iso,
                "last_checked_display": now_display,
                "last_changed": prev_meta.get("last_changed"),
                "last_changed_date": (prev_meta.get("last_changed") or "")[:10] or None,
                "changed_today": (prev_meta.get("last_changed") or "")[:10] == today,
                "history_url": history_url,
                "snapshot_url": snapshot_url,
            })
            continue

        ok_count += 1
        new_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        old_text = snap_file.read_text(encoding="utf-8").rstrip("\n") if snap_file.exists() else None
        last_changed = prev_meta.get("last_changed")
        baseline_at = prev_meta.get("baseline_at") or now_iso
        if old_text is None or (item.get("kind") == "md" and GITBOOK_NOT_FOUND.match(old_text)):
            pending_snapshots[snap_file] = text
            new_baselines += 1
            baseline_at = now_iso
        else:
            old_sha = hashlib.sha256(old_text.encode("utf-8")).hexdigest()

            if new_sha != old_sha:
                hunks, added_n, removed_n, added_lines, removed_lines = build_structured_hunks(old_text, text)
                # On the first successful refresh, restoring previously stripped cells
                # alone is a parser correction, not a change to the source rules.
                restored_values = (not prev_meta.get("retains_rule_values") and not removed_lines
                                   and all(RULE_VALUE.fullmatch(line) for line in added_lines))

                if not init_mode and hunks and not restored_values:
                    severity, topics_zh, summary_zh = classify_change(item_enriched, added_lines, removed_lines)
                    ai_text = maybe_ai_summary(item_enriched, hunks) if ai_summary else None
                    event_id = f"{today}-{key}-{new_sha[:8]}"
                    ev: dict[str, Any] = {
                        "id": event_id,
                        "detected_at": now_iso,
                        "detected_display": now_display,
                        "date": today,
                        "key": key,
                        "firm": firm_slug,
                        "firm_name": firm_name,
                        "category": cat,
                        "category_zh": cat_zh,
                        "label": item["label"],
                        "url": pub_url,
                        "severity": severity,
                        "severity_zh": SEVERITY_LABELS[severity],
                        "topics_zh": topics_zh,
                        "added_lines": added_n,
                        "removed_lines": removed_n,
                        "summary_zh": ai_text or summary_zh,
                        "summary_source": "ai_triage" if ai_text else "auto_rules",
                        "hunks": hunks,
                        "prev_sha256_short": old_sha[:12],
                        "new_sha256_short": new_sha[:12],
                        "history_url": history_url,
                        "snapshot_url": snapshot_url,
                    }
                    # Deduplicate same event id
                    if not any(e.get("id") == event_id for e in all_events):
                        new_events.append(ev)
                    last_changed = now_iso

                pending_snapshots[snap_file] = text

        prev_index[key] = {
            "firm": firm_slug,
            "firm_name": firm_name,
            "label": item["label"],
            "category": cat,
            "url": pub_url,
            "fetch_url": item["url"],
            "sha256": new_sha,
            "chars": len(text),
            "baseline_at": baseline_at,
            "retains_rule_values": True,
            "last_checked": now_iso,
            "last_checked_display": now_display,
            "last_changed": last_changed,
            "last_status": status,
            "last_status_detail": detail,
        }
        watchlist_rows.append({
            "key": key,
            "firm": firm_slug,
            "firm_name": firm_name,
            "label": item["label"],
            "category": cat,
            "category_zh": cat_zh,
            "url": pub_url,
            "status": status,
            "status_detail": detail,
            "chars": len(text),
            "sha256_short": new_sha[:12],
            "last_checked": now_iso,
            "last_checked_display": now_display,
            "last_changed": last_changed,
            "last_changed_date": (last_changed or "")[:10] or None,
            "changed_today": (last_changed or "")[:10] == today,
            "history_url": history_url,
            "snapshot_url": snapshot_url,
        })

    # Preserve original watchlist.json display order in output JSON
    row_by_key = {r["key"]: r for r in watchlist_rows}
    watchlist_rows = [row_by_key[it["key"]] for it in items if it["key"] in row_by_key]

    # Prepend new events and trim rolling archive
    if new_events:
        all_events = new_events + all_events
    all_events.sort(key=lambda e: (str(e.get("detected_at", "")), str(e.get("key", ""))), reverse=True)
    all_events = all_events[:300]

    # HKT calendar windows include today, even on a second run.
    cutoff_7d = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    cutoff_30d = (now - timedelta(days=29)).strftime("%Y-%m-%d")
    events_7d = [e for e in all_events if cutoff_7d <= str(e.get("date", "")) <= today]
    events_30d = [e for e in all_events if cutoff_30d <= str(e.get("date", "")) <= today]
    high_7d = [e for e in events_7d if e.get("severity") == "high"]

    # Firm summary map
    firms_out: dict[str, dict[str, Any]] = {}
    for row in watchlist_rows:
        fs = row["firm"]
        meta = firms_meta.get(fs) or {}
        entry = firms_out.setdefault(fs, {
            "slug": fs,
            "name": row["firm_name"],
            "priority": int(meta.get("priority", 99)),
            "pages_count": 0,
            "ok_count": 0,
            "blocked_count": 0,
            "events_30d": 0,
            "last_changed_date": None,
        })
        entry["pages_count"] += 1
        if row["status"] == "ok":
            entry["ok_count"] += 1
        elif row["status"] == "blocked":
            entry["blocked_count"] += 1
        lcd = row.get("last_changed_date")
        if lcd and (entry["last_changed_date"] is None or lcd > entry["last_changed_date"]):
            entry["last_changed_date"] = lcd

    for ev in events_30d:
        fs = str(ev.get("firm", ""))
        if fs in firms_out:
            firms_out[fs]["events_30d"] += 1

    public_feed: dict[str, Any] = {
        "schema_version": 1,
        "repo": repo_slug,
        "repo_url": f"https://github.com/{repo_slug}",
        "generated_at": now_iso,
        "generated_display": now_display,
        "generated_date": today,
        "schedule_zh": "每日香港時間 07:00 由 GitHub Actions 雲端自動巡檢（零本機依賴）",
        "stats": {
            "total_pages": len(watchlist_rows),
            "ok_pages": ok_count,
            "blocked_pages": blocked_count,
            "error_pages": error_count,
            "firms_count": len(firms_out),
            "total_events": len(all_events),
            "events_today": sum(e["date"] == today for e in events_7d),
            "new_events": len(new_events),
            "events_7d": len(events_7d),
            "events_30d": len(events_30d),
            "high_7d": len(high_7d),
            "new_baselines": new_baselines,
        },
        "firms": firms_out,
        "events": all_events[:120],
        "watchlist": watchlist_rows,
    }

    # Write Markdown report for GitHub Step Summary and transparent audit trail
    md_lines = [
        f"# Prop Firm 條款異動雷達掃描報告（{now_display}）",
        "",
        f"- 成功讀取：**{ok_count}/{len(watchlist_rows)}** 頁（受阻 `{blocked_count}` · 錯誤 `{error_count}` · 新基準 `{new_baselines}`）",
        f"- 涵蓋機構：**{len(firms_out)}** 間",
        f"- 本次偵測到原文異動：**{len(new_events)}** 處（近 7 日累計 `{len(events_7d)}` 處，其中重大條款 `{len(high_7d)}` 處）",
        "",
    ]
    if new_events:
        md_lines.append("## 本次偵測到的條款／字眼修訂")
        md_lines.append("")
        for ev in new_events:
            md_lines.append(f"### [{ev['severity_zh']}] {ev['firm_name']} — {ev['label']}")
            md_lines.append(f"- 官方來源：{ev['url']}")
            md_lines.append(f"- 範疇：{'、'.join(ev['topics_zh'])}（`+{ev['added_lines']} / -{ev['removed_lines']}` 行）")
            md_lines.append(f"- 摘要：{ev['summary_zh']}")
            md_lines.append("```diff")
            for h in ev["hunks"][:3]:
                for ln in h["removed"][:6]:
                    md_lines.append(f"- {ln}")
                for ln in h["added"][:6]:
                    md_lines.append(f"+ {ln}")
            md_lines.append("```")
            md_lines.append("")
    else:
        md_lines.append("## 本次無實質條款異動")
        md_lines.append("")
        md_lines.append("所有成功讀取之官方條款與說明中心頁面與前次基準快照一致。")
        md_lines.append("")

    if blocked_count or error_count:
        md_lines.append("## 本次未能讀取之頁面（已保留舊快照，不作誤報）")
        md_lines.append("")
        for row in watchlist_rows:
            if row["status"] != "ok":
                md_lines.append(f"- `{row['key']}` ({row['firm_name']} — {row['label']}): `{row['status']}` / `{row['status_detail']}`")
        md_lines.append("")

    # Never advance a baseline before its diff is safely in the archive.
    _write_atomic(events_path, json.dumps(all_events, ensure_ascii=False, indent=2) + "\n")
    for path, text in pending_snapshots.items():
        _write_atomic(path, text + "\n")
    _write_atomic(index_path, json.dumps(prev_index, ensure_ascii=False, indent=2) + "\n")
    _write_atomic(data_dir / "rule-watch.json", json.dumps(public_feed, ensure_ascii=False, indent=2) + "\n")
    _write_atomic(reports_dir / "new-events.json", json.dumps(new_events, ensure_ascii=False, indent=2) + "\n")
    _write_atomic(reports_dir / "latest.md", "\n".join(md_lines))
    return public_feed


def main() -> int:
    ap = argparse.ArgumentParser(description="Propfirms Drama daily cloud rule-diff scanner")
    ap.add_argument("--root", default=".", help="Repository root containing watchlist.json")
    ap.add_argument("--playwright-fallback", action="store_true", help="Fallback to headless Chromium on WAF/SPA pages")
    ap.add_argument("--ai-summary", action="store_true", help="Enable optional LLM Chinese triage summary when API key secret is set")
    ap.add_argument("--init", action="store_true", help="Baseline initialization mode (suppress diff events on initial capture)")
    ap.add_argument("--limit", type=int, default=0, help="Limit number of pages (for smoke tests)")
    args = ap.parse_args()

    feed = scan_watchlist(
        Path(args.root).resolve(),
        use_playwright=args.playwright_fallback,
        ai_summary=args.ai_summary,
        init_mode=args.init,
        limit=args.limit,
    )
    st = feed["stats"]
    print(
        f"SCAN_OK {feed['generated_display']} | "
        f"ok={st['ok_pages']}/{st['total_pages']} blocked={st['blocked_pages']} err={st['error_pages']} | "
        f"new_events={st['new_events']} new_baselines={st['new_baselines']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
