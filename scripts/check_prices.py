"""Daily price check. Reads each vendor's official pricing page, compares the lines that contain a
dollar or euro sign with the last saved snapshot, and when they change opens a GitHub issue for a human to
review. It never edits data/*.json: prices on the site change only after someone approves.

Snapshots live in snapshots/<tool>.txt. First run only saves them.
Env: ANTHROPIC_API_KEY (optional: Claude filters out wording-only changes; without it every change opens an issue), GITHUB_ACTIONS + GH_TOKEN (to open issues).
"""
import difflib
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).parent.parent
SNAP = ROOT / "snapshots"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
CLAUDE_MODEL = "claude-sonnet-5-5"
# body.innerText skips shadow DOM; Make renders its plans in <code-island> shadow roots, so add their text after the body's.
# shortcut: only shadow roots attached to light-DOM elements, nested ones are skipped; walk them recursively if a page needs it.
PAGE_TEXT_JS = """() => [document.body, ...[...document.querySelectorAll('*')].filter(e => e.shadowRoot)
  .flatMap(e => [...e.shadowRoot.children])].map(e => e.innerText || '').join('\\n')"""


def price_lines(text):
    """Visible lines that mention a dollar or euro amount, whitespace-normalised, order kept, duplicates dropped."""
    seen, out = set(), []
    text = re.sub(r"([$€])\s*\n\s*", r"\1", text)  # some pages put "$"/"€" and the amount on separate lines
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if ("$" in line or "€" in line) and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def diff(old, new):
    return [l for l in difflib.unified_diff(old, new, lineterm="", n=0) if l[:1] in "+-" and l[:3] not in ("+++", "---")]


def claude_check(tool, changes, data):
    """Asks Claude whether the changed lines change a price or limit our site shows.
    Returns (is_price_change, summary). Fail-safe: no key, an error or an unclear answer counts as a price change."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return True, ""
    prompt = (f"These lines changed on {tool}'s official pricing page since yesterday ('-' removed, '+' added):\n"
              + "\n".join(changes)[:6000] +
              f"\n\nOur site shows this data for {tool} (US prices, in the currency of the US page):\n"
              + json.dumps(data, indent=1)[:12000] +
              "\n\nDecide whether any price, plan, credit amount or limit that our data shows is now different on the page. "
              "Not a price change: wording, banners, layout, reordering, '$29' vs '$29.00', or lines in euro (€) when our data "
              "uses dollars (the checker sometimes gets the EU page). A new or ended time-limited offer IS a change. "
              "If unsure, answer true. Reply with only JSON: "
              '{"price_change": true or false, "summary": "at most 4 short lines, numbers quoted exactly"}')
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({"model": CLAUDE_MODEL, "max_tokens": 2000,
                         "messages": [{"role": "user", "content": prompt}]}).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.load(r)
        text = "".join(b["text"] for b in resp["content"] if b.get("type") == "text")  # skip thinking blocks
        m = re.search(r"\{.*\}", text, re.S)
        if not m:  # show what came back, so a bad answer can be fixed instead of guessed
            return True, f"(Claude check unavailable: no JSON, stop_reason={resp.get('stop_reason')}: {text[:300]!r})"
        answer = json.loads(m.group(0))
        return answer.get("price_change") is not False, str(answer.get("summary", "")).strip()
    except urllib.error.HTTPError as exc:  # keep the API's reason (e.g. unknown model) so the issue shows it
        return True, f"(Claude check unavailable: {exc.code} {exc.read().decode(errors='replace')[:300]})"
    except Exception as exc:  # never let a failed check hide a change
        return True, f"(Claude check unavailable: {exc})"


def open_issue(title, body):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print(f"--- would open issue: {title}\n{body}\n---")
        return
    subprocess.run(["gh", "issue", "create", "--title", title, "--body", body], check=True)


def main():
    assert diff(["$1 a", "$2 b"], ["$1 a", "$3 b"]) == ["-$2 b", "+$3 b"]
    assert price_lines("x\n $5  /mo \nno\n$5 /mo") == ["$5 /mo"]
    assert price_lines("Pro\n$\n40\n/mo") == ["$40"]
    assert price_lines("Starter\n€\n24\n/mo\nfree") == ["€24"]
    assert price_lines("€60 /mo\n$28 /mo") == ["€60 /mo", "$28 /mo"]
    SNAP.mkdir(exist_ok=True)
    tools = [(f, json.loads(f.read_text())) for f in sorted((ROOT / "data").glob("*.json"))]
    # "price_check": "manual" = the page blocks GitHub's servers (Gamma, Cloudflare); a weekly Claude task checks it instead
    tools = [(f, d) for f, d in tools if isinstance(d, dict) and d.get("source_url") and d.get("price_check") != "manual"]
    changed = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        headed = None  # some sites (Gamma) answer headless Chromium with a Cloudflare challenge; retry those headed under xvfb

        def read(b, wait=8000, **kw):
            page = b.new_page(viewport={"width": 1400, "height": 1000}, **kw)
            try:
                page.goto(d["source_url"], wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(wait)  # pricing pages render prices with JavaScript
                return price_lines(page.evaluate(PAGE_TEXT_JS))
            finally:
                page.close()

        for f, d in tools:
            try:
                lines = read(browser)
                if not lines and os.environ.get("DISPLAY"):
                    headed = headed or pw.chromium.launch(headless=False, args=["--disable-blink-features=AutomationControlled"])
                    lines = read(headed, wait=25000, user_agent=UA)  # the Cloudflare check can take a while to clear
            except Exception as exc:
                open_issue(f"Price check failed: {d['tool']}", f"Could not read {d['source_url']}: {exc}")
                continue
            snap = SNAP / f"{d['slug']}.txt"
            if not lines:
                open_issue(f"Price check found no prices: {d['tool']}",
                           f"{d['source_url']} returned no lines with a $ or € sign. The page may have changed layout.")
                continue
            if snap.exists():
                changes = diff(snap.read_text().splitlines(), lines)
                if changes:
                    is_change, summary = claude_check(d["tool"], changes, d)
                    if not is_change:
                        print(f"{d['tool']}: page text changed, Claude found no price change: {summary}")
                    else:
                        changed += 1
                        body = (f"The pricing page {d['source_url']} changed since the last check.\n\n"
                                + (f"**Claude's reading (check before trusting):**\n{summary}\n\n" if summary else "")
                                + "**Changed lines:**\n```diff\n" + "\n".join(changes)[:6000] + "\n```\n\n"
                                f"Update data/{f.name} only after checking the page yourself.")
                        open_issue(f"{d['tool']} pricing page changed", body)
            snap.write_text("\n".join(lines) + "\n")
            print(f"{d['tool']}: {len(lines)} price lines")
        browser.close()
        if headed:
            headed.close()
    print(f"{changed} page(s) changed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
