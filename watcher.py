import argparse
import json
import os
import platform
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Tuple

from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

load_dotenv()

BOOKING_URL = os.getenv("BOOKING_URL")
DEFAULT_TIMEOUT_MS = 60000
DEBUG_HTML_PATH = Path("debug.html")
DEBUG_PNG_PATH = Path("debug.png")
STATE_PATH = Path("state.json")

DATE_TOKEN_PATTERN = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{2}/\d{2})\b")
TIME_TOKEN_PATTERN = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def _set_playwright_platform_override() -> None:
    # In restricted shells, Node may not detect CPU model and falls back to mac-x64.
    # Force arm64 host platform when Python confirms Apple Silicon.
    if os.getenv("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE"):
        return
    if platform.system() != "Darwin":
        return
    if platform.machine() != "arm64":
        return

    try:
        kernel_major = int(platform.release().split(".")[0])
    except (TypeError, ValueError):
        return

    if kernel_major < 18:
        return

    mac_major = min(kernel_major - 9, 15)
    os.environ["PLAYWRIGHT_HOST_PLATFORM_OVERRIDE"] = f"mac{mac_major}-arm64"


@dataclass
class AvailabilitySnapshot:
    scraped_at: str
    dates: List[str]
    times: List[str]
    slot_counts: Dict[Tuple[str, str], int]

    def to_json(self) -> dict:
        rows = []
        for day in self.dates:
            for slot_time in self.times:
                rows.append(
                    {
                        "date": day,
                        "time": slot_time,
                        "courts_available": self.slot_counts.get((day, slot_time), 0),
                    }
                )
        return {
            "scraped_at": self.scraped_at,
            "dates": self.dates,
            "times": self.times,
            "slots": rows,
        }


def _normalize_date_labels(date_labels: List[str], reference_day: date) -> List[str]:
    parsed_dates: List[date] = []
    year = reference_day.year

    for raw in date_labels:
        month, day = map(int, raw.split("/"))
        candidate = date(year, month, day)

        if parsed_dates:
            while candidate < parsed_dates[-1]:
                year += 1
                candidate = date(year, month, day)

        parsed_dates.append(candidate)

    return [d.isoformat() for d in parsed_dates]


def _normalize_time_token(raw_time: str) -> str:
    hours_text, mins_text = raw_time.split(":")
    hours = int(hours_text)
    mins = int(mins_text)
    if not (0 <= hours <= 23 and 0 <= mins <= 59):
        raise ValueError(f"Invalid time: {raw_time}")
    return f"{hours:02d}:{mins:02d}"


def scrape_availability(url: str, timeout_ms: int, headless: bool, save_debug: bool) -> AvailabilitySnapshot:
    print("Opening SEB booking page...")

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            page = browser.new_page()
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            page.wait_for_selector(".table .laikai .day .l", timeout=timeout_ms)

            payload = page.evaluate(
                """
                () => {
                  const table = document.querySelector(".table");
                  if (!table) return { error: "Could not find booking table in DOM." };

                  const clean = (value) => (value || "").replace(/\\s+/g, "").trim();
                  const isTime = (text) => /^\\d{2}:\\d{2}$/.test(text);
                  const isMonthDay = (text) => /^\\d{2}\\/\\d{2}$/.test(text);

                  const timeLabels = Array.from(table.querySelectorAll(".left > div > div"))
                    .map((node) => clean(node.textContent))
                    .filter((text) => isTime(text));

                  const dateLabels = Array.from(table.querySelectorAll(".top .header > div"))
                    .map((node) => clean(node.textContent))
                    .filter((text) => isMonthDay(text));

                  const dayNodes = Array.from(table.querySelectorAll(".laikai > div"))
                    .map((node) => node.querySelector(".day"))
                    .filter(Boolean);

                  const days = dayNodes.map((dayNode, dayIndex) => {
                    const cells = Array.from(dayNode.querySelectorAll(".l"));
                    const slotCounts = cells.map((cell) => {
                      const pill = cell.querySelector(".yraLaisvo span");
                      if (!pill) return 0;
                      const value = Number.parseInt((pill.textContent || "").trim(), 10);
                      return Number.isFinite(value) ? value : 0;
                    });

                    return {
                      date_label: dateLabels[dayIndex] || null,
                      slots: slotCounts,
                    };
                  });

                  return {
                    time_labels: timeLabels,
                    date_labels: dateLabels,
                    day_count: dayNodes.length,
                    days,
                  };
                }
                """
            )

            if save_debug:
                page.screenshot(path=str(DEBUG_PNG_PATH), full_page=True)
                DEBUG_HTML_PATH.write_text(page.content(), encoding="utf-8")
                print(f"Saved {DEBUG_PNG_PATH} and {DEBUG_HTML_PATH}")

            browser.close()
    except PlaywrightError as exc:
        error_text = str(exc)
        if "Executable doesn't exist" in error_text:
            raise SystemExit(
                "Playwright browser binaries are missing. Run: .venv/bin/playwright install chromium"
            ) from exc
        raise

    if payload.get("error"):
        raise SystemExit(payload["error"])

    time_labels: List[str] = payload.get("time_labels", [])
    if not time_labels:
        raise SystemExit("No time labels found in the booking table.")

    days = payload.get("days", [])
    raw_day_labels = [entry.get("date_label") for entry in days if entry.get("date_label")]
    if not raw_day_labels:
        raise SystemExit("No date labels found in the booking table.")

    normalized_dates = _normalize_date_labels(raw_day_labels, datetime.now().date())
    slot_counts: Dict[Tuple[str, str], int] = {}

    usable_days = min(len(normalized_dates), len(days))
    for day_idx in range(usable_days):
        date_iso = normalized_dates[day_idx]
        slots = days[day_idx].get("slots", [])
        for time_idx, slot_time in enumerate(time_labels):
            courts_available = int(slots[time_idx]) if time_idx < len(slots) else 0
            slot_counts[(date_iso, slot_time)] = max(courts_available, 0)

    scraped_at = datetime.now().isoformat(timespec="seconds")
    return AvailabilitySnapshot(
        scraped_at=scraped_at,
        dates=normalized_dates[:usable_days],
        times=time_labels,
        slot_counts=slot_counts,
    )


def save_snapshot(snapshot: AvailabilitySnapshot, path: Path) -> None:
    path.write_text(json.dumps(snapshot.to_json(), indent=2), encoding="utf-8")
    print(f"Saved parsed availability to {path}")


def _resolve_date_token(token: str, available_dates: List[str]) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
        return token

    month_text, day_text = token.split("/")
    month = int(month_text)
    day = int(day_text)

    matches = [d for d in available_dates if d.endswith(f"-{month:02d}-{day:02d}")]
    if not matches:
        raise ValueError(
            f"Date {token} is not in loaded range. Available range: {available_dates[0]} .. {available_dates[-1]}"
        )
    return matches[0]


def _extract_query_tokens(question: str, available_dates: List[str]) -> Tuple[str, str]:
    date_match = DATE_TOKEN_PATTERN.search(question)
    time_match = TIME_TOKEN_PATTERN.search(question)
    if not date_match or not time_match:
        raise ValueError(
            "Could not parse date/time from question. Use formats like 2026-02-10 18:30 or 02/10 18:30."
        )

    resolved_date = _resolve_date_token(date_match.group(1), available_dates)
    resolved_time = _normalize_time_token(time_match.group(0))
    return resolved_date, resolved_time


def answer_timeslot(snapshot: AvailabilitySnapshot, date_token: str, time_token: str) -> int:
    resolved_date = _resolve_date_token(date_token, snapshot.dates)
    resolved_time = _normalize_time_token(time_token)

    if resolved_time not in snapshot.times:
        raise ValueError(
            f"Time {resolved_time} is not in loaded range. First/last available labels: {snapshot.times[0]} .. {snapshot.times[-1]}"
        )
    return snapshot.slot_counts.get((resolved_date, resolved_time), 0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SEB time checker: scrape availability and answer exact timeslot questions."
    )
    parser.add_argument(
        "question",
        nargs="*",
        help="Natural language question, e.g. \"tell me how many courts are available on 2026-02-10 18:30\"",
    )
    parser.add_argument("--date", help="Query date: YYYY-MM-DD or MM/DD")
    parser.add_argument("--time", help="Query time: HH:MM")
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS, help="Page load timeout in milliseconds")
    parser.add_argument("--headful", action="store_true", help="Run browser with UI (non-headless)")
    parser.add_argument("--no-debug", action="store_true", help="Do not update debug.html/debug.png")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if not BOOKING_URL:
        raise SystemExit("BOOKING_URL missing in .env file")

    _set_playwright_platform_override()
    snapshot = scrape_availability(
        url=BOOKING_URL,
        timeout_ms=args.timeout_ms,
        headless=not args.headful,
        save_debug=not args.no_debug,
    )
    save_snapshot(snapshot, STATE_PATH)

    question_text = " ".join(args.question).strip()
    date_token = args.date
    time_token = args.time

    if question_text:
        date_token, time_token = _extract_query_tokens(question_text, snapshot.dates)
    elif date_token and time_token:
        pass
    else:
        print("Loaded availability data.")
        print(f"Date range: {snapshot.dates[0]} .. {snapshot.dates[-1]}")
        print("Ask with either:")
        print("  python watcher.py --date 2026-02-10 --time 18:30")
        print("  python watcher.py \"tell me how many courts are available on 2026-02-10 18:30\"")
        return

    try:
        courts = answer_timeslot(snapshot, date_token, time_token)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    resolved_date = _resolve_date_token(date_token, snapshot.dates)
    resolved_time = _normalize_time_token(time_token)
    print(f"{resolved_date} {resolved_time} -> {courts} court(s) available.")


if __name__ == "__main__":
    main()
