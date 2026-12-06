"""
BookMyShow ticket-availability watcher (notification only).

What it does:
- Checks a BookMyShow movie showtimes page for a specific city/date.
- Alerts you on your mobile (ntfy.sh push, and/or Telegram) when target theatres appear.
- Opens the booking page when a match is found.

What it DOES NOT do:
- It does NOT auto-login, auto-select seats, bypass captcha, or complete payment.
- Use it as a fast alert + quick manual checkout helper.

Setup (Windows):
  No extra package needed for basic mode (uses Python stdlib).
Optional (more reliable for dynamic pages):
  python -m pip install playwright
  python -m playwright install chromium

Run:
  python bms_ticket_watcher.py

Mobile alerts (recommended: ntfy.sh)
  1. Install "ntfy" app on your phone (Android/iOS).
  2. Subscribe to a secret topic name, e.g. "dinesh-bms-avengers-9x3k2".
  3. Set NTFY_TOPIC below to the same topic.
  4. Test: open https://ntfy.sh/<your-topic> in browser after running --test-alert.

Telegram option (also effective):
  1. Create bot with @BotFather and copy token.
  2. Message your bot once, then get chat id from https://api.telegram.org/bot<TOKEN>/getUpdates
  3. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import webbrowser
from dataclasses import dataclass
from urllib import error, request

# ------------------------- USER CONFIG -------------------------
CITY = "trichy"
MOVIE_SLUG = "avengers-doomsday"  # from BMS URL
MOVIE_CODE = "ET00526336"          # from BMS URL
DATE = "20261217"                  # YYYYMMDD (Dec 17 2026 = first day first show target)

# Theatres to watch for (case-insensitive substring match against theatre name shown on BMS)
TARGET_THEATRES = [
    "LA CINEMA: MARIS",
    "MEGASTAR",
]

# Optional preferences (used only for display/filtering in alert text)
PREFERRED_SHOW_KEYWORDS = ["06:", "07:", "08:", "09:", "AM", "first"]  # FDFS-ish hints
TICKETS = 5

# Poll interval. Keep polite to avoid blocks.
POLL_SECONDS = 45
JITTER_SECONDS = 10

# Alerts
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()  # e.g. dinesh-bms-avengers-9x3k2
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# BMS URLs
MOVIE_URL = f"https://in.bookmyshow.com/movies/{CITY}/{MOVIE_SLUG}/{MOVIE_CODE}"
SHOWTIMES_URL = f"https://in.bookmyshow.com/movies/{CITY}/{MOVIE_SLUG}/buytickets/{MOVIE_CODE}/{DATE}"

# When a target theatre is found, open this URL (showtimes page by default).
OPEN_URL_ON_MATCH = SHOWTIMES_URL

# ------------------------- END CONFIG --------------------------


@dataclass
class Match:
    theatre: str
    showtimes: list[str]


def log(msg: str) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def _post(url: str, data: bytes, headers: dict[str, str] | None = None, timeout: int = 20) -> bytes:
    req = request.Request(url, data=data, headers=headers or {}, method="POST")
    with request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def send_ntfy(title: str, message: str, priority: str = "urgent") -> None:
    if not NTFY_TOPIC:
        return
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}"
    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": "movie,ticket,rotating_light",
        "Content-Type": "text/plain; charset=utf-8",
    }
    _post(url, data=message.encode("utf-8"), headers=headers, timeout=20)


def send_telegram(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps({"chat_id": TELEGRAM_CHAT_ID, "text": message}).encode("utf-8")
    _post(url, data=payload, headers={"Content-Type": "application/json"}, timeout=20)


def notify(title: str, message: str) -> None:
    errors = []
    try:
        send_ntfy(title, message)
    except Exception as e:
        errors.append(f"ntfy failed: {e}")
    try:
        send_telegram(f"{title}\n\n{message}")
    except Exception as e:
        errors.append(f"telegram failed: {e}")
    if NTFY_TOPIC or (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        if errors:
            for err in errors:
                log(err)
        else:
            log("Mobile alert sent.")
    else:
        log("No mobile alert configured (set NTFY_TOPIC or Telegram env vars).")


def fetch_with_requests(url: str) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-IN,en;q=0.9",
    }
    req = request.Request(url, headers=headers)
    with request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_with_playwright(url: str) -> str:
    # Imported lazily so requests-only mode works without playwright installed.
    from playwright.sync_api import sync_playwright  # type: ignore

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="en-IN")
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        content = page.content()
        context.close()
        browser.close()
        return content


def fetch_page(url: str, mode: str) -> str:
    if mode == "playwright":
        return fetch_with_playwright(url)
    if mode == "requests":
        return fetch_with_requests(url)
    # auto: try playwright first, then requests
    try:
        return fetch_with_playwright(url)
    except Exception as e:
        log(f"Playwright unavailable/failed ({e}); falling back to requests.")
        return fetch_with_requests(url)


def normalize_text(html: str) -> str:
    # Cheap text extraction good enough for theatre-name/showtime detection.
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def find_matches(page_text: str) -> list[Match]:
    matches: list[Match] = []
    upper = page_text.upper()
    for theatre in TARGET_THEATRES:
        needle = theatre.upper()
        idx = upper.find(needle)
        if idx == -1:
            continue
        # Grab a local window around the theatre name to extract nearby showtimes.
        window = page_text[max(0, idx - 80): idx + 800]
        times = re.findall(r"\b\d{1,2}:\d{2}\s?(?:AM|PM)\b", window, flags=re.I)
        # Deduplicate while preserving order.
        seen = set()
        uniq = []
        for t in times:
            key = t.upper().replace(" ", "")
            if key not in seen:
                seen.add(key)
                uniq.append(t.upper())
        matches.append(Match(theatre=theatre, showtimes=uniq))
    return matches


def has_any_showtime(page_text: str) -> bool:
    return bool(re.search(r"\b\d{1,2}:\d{2}\s?(?:AM|PM)\b", page_text, flags=re.I))


def page_has_no_shows_signal(page_text: str) -> bool:
    # BMS pages vary; this is only a hint for logs.
    signals = [
        "no shows",
        "unable to find what you are looking for",
        "no cinemas found",
    ]
    low = page_text.lower()
    return any(s in low for s in signals)


def build_alert_message(matches: list[Match]) -> str:
    lines = [
        "Avengers: Doomsday booking signal detected!",
        f"City: {CITY}",
        f"Date: {DATE} (target: FDFS / Dec 17 2026)",
        f"Tickets: {TICKETS}",
        "",
    ]
    for m in matches:
        showtimes = ", ".join(m.showtimes) if m.showtimes else "(showtimes not parsed, but theatre appeared)"
        lines.append(f"Theatre: {m.theatre}")
        lines.append(f"Showtimes seen: {showtimes}")
    lines.extend([
        "",
        f"Book now: {OPEN_URL_ON_MATCH}",
        "",
        "Middle-seat tip (manual): pick center rows (about 50-65% from screen) and seats closest to the horizontal center; avoid aisles/gaps.",
    ])
    return "\n".join(lines)


def test_alert() -> int:
    title = "BMS Watcher Test"
    msg = (
        "This is a test alert for your Avengers: Doomsday watcher.\n"
        f"Target: {', '.join(TARGET_THEATRES)}\n"
        f"Date: {DATE}\n"
        f"URL: {SHOWTIMES_URL}"
    )
    notify(title, msg)
    log("Test alert attempted.")
    return 0


def run(mode: str, once: bool) -> int:
    log("Starting BookMyShow watcher (notification only).")
    log(f"Movie: {MOVIE_URL}")
    log(f"Showtimes: {SHOWTIMES_URL}")
    log(f"Target theatres: {', '.join(TARGET_THEATRES)}")
    log(f"Tickets: {TICKETS} | Poll: {POLL_SECONDS}s (+0-{JITTER_SECONDS}s jitter)")
    if not NTFY_TOPIC and not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log("WARNING: no mobile alert configured. Set NTFY_TOPIC or Telegram env vars.")

    seen_alert = False
    while True:
        try:
            html = fetch_page(SHOWTIMES_URL, mode=mode)
            text = normalize_text(html)
            matches = find_matches(text)
            any_showtime = has_any_showtime(text)
            no_shows_hint = page_has_no_shows_signal(text)

            if matches:
                msg = build_alert_message(matches)
                log("MATCH FOUND!")
                for line in msg.splitlines():
                    log(line)
                if not seen_alert:
                    notify("BMS: Avengers tickets may be OPEN", msg)
                    try:
                        webbrowser.open(OPEN_URL_ON_MATCH)
                        log("Opened booking page in browser.")
                    except Exception as e:
                        log(f"Could not open browser: {e}")
                    seen_alert = True
                else:
                    log("Match already alerted; continuing to monitor.")
            else:
                status = "showtimes present" if any_showtime else "no target theatre match"
                if no_shows_hint:
                    status += " (page shows no-shows/unavailable hint)"
                log(f"No match yet: {status}.")

        except KeyboardInterrupt:
            log("Stopped by user.")
            return 0
        except Exception as e:
            log(f"Check failed: {e}")

        if once:
            return 0

        sleep_for = POLL_SECONDS + (int(time.time()) % (JITTER_SECONDS + 1))
        time.sleep(sleep_for)


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch BookMyShow for ticket availability and send mobile alerts.")
    parser.add_argument("--mode", choices=["auto", "requests", "playwright"], default="auto", help="How to fetch BMS pages.")
    parser.add_argument("--once", action="store_true", help="Run one check and exit.")
    parser.add_argument("--test-alert", action="store_true", help="Send a test mobile alert and exit.")
    args = parser.parse_args()

    if args.test_alert:
        return test_alert()
    return run(mode=args.mode, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
