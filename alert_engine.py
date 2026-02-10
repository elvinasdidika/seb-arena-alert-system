import argparse
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from smtplib import SMTP, SMTP_SSL
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.request import Request, urlopen

from watcher import (
    BOOKING_URL,
    DEFAULT_TIMEOUT_MS,
    _set_playwright_platform_override,
    scrape_availability,
    save_snapshot,
)

DB_PATH = Path("alerts.db")

WEEKDAY_NAME_TO_INDEX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

WEEKDAY_INDEX_TO_NAME = {value: key for key, value in WEEKDAY_NAME_TO_INDEX.items()}
REQUEST_PATTERN = re.compile(
    r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r".*?\b([01]?\d|2[0-3]):([0-5]\d)\b\s*(?:to|-)\s*\b([01]?\d|2[0-3]):([0-5]\d)\b",
    flags=re.IGNORECASE,
)


@dataclass
class Alert:
    id: int
    request_text: str
    weekday: int
    start_time: str
    end_time: str
    slots: List[str]
    channel: str
    destination: str
    active: bool
    last_state_available: bool
    last_checked_at: Optional[str]
    last_notified_at: Optional[str]
    created_at: str


def _normalize_time_token(raw: str) -> str:
    hours_text, mins_text = raw.split(":")
    hours = int(hours_text)
    mins = int(mins_text)
    if not (0 <= hours <= 23 and 0 <= mins <= 59):
        raise ValueError(f"Invalid time: {raw}")
    return f"{hours:02d}:{mins:02d}"


def _time_to_minutes(time_text: str) -> int:
    hours_text, mins_text = time_text.split(":")
    return int(hours_text) * 60 + int(mins_text)


def interval_slots(start_time: str, end_time: str) -> List[str]:
    start_time = _normalize_time_token(start_time)
    end_time = _normalize_time_token(end_time)

    start_min = _time_to_minutes(start_time)
    end_min = _time_to_minutes(end_time)

    if end_min <= start_min:
        raise ValueError("End time must be later than start time.")

    duration = end_min - start_min
    if duration < 30 or duration % 30 != 0:
        raise ValueError("Interval must be in 30-minute steps (e.g. 17:00 to 18:00).")

    slots: List[str] = []
    current = start_min
    while current < end_min:
        slots.append(f"{current // 60:02d}:{current % 60:02d}")
        current += 30
    return slots


def parse_request_text(request_text: str) -> Tuple[int, str, str, List[str]]:
    match = REQUEST_PATTERN.search(request_text.strip())
    if not match:
        raise ValueError(
            "Could not parse request. Use format like: 'I want a court on Friday from 17:00 to 18:00'."
        )

    weekday_name = match.group(1).lower()
    start_time = f"{match.group(2)}:{match.group(3)}"
    end_time = f"{match.group(4)}:{match.group(5)}"

    weekday = WEEKDAY_NAME_TO_INDEX[weekday_name]
    slots = interval_slots(start_time, end_time)
    return weekday, _normalize_time_token(start_time), _normalize_time_token(end_time), slots


def init_db(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_text TEXT NOT NULL,
                weekday INTEGER NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                slots_json TEXT NOT NULL,
                channel TEXT NOT NULL,
                destination TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                last_state_available INTEGER NOT NULL DEFAULT 0,
                last_checked_at TEXT,
                last_notified_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def add_alert(
    db_path: Path,
    request_text: str,
    channel: str,
    destination: str,
    weekday: Optional[int] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> int:
    if weekday is None or start_time is None or end_time is None:
        weekday, start_time, end_time, slots = parse_request_text(request_text)
    else:
        slots = interval_slots(start_time, end_time)

    created_at = datetime.now().isoformat(timespec="seconds")

    with sqlite3.connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO alerts (
                request_text, weekday, start_time, end_time, slots_json,
                channel, destination, active, last_state_available, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)
            """,
            (
                request_text,
                int(weekday),
                _normalize_time_token(start_time),
                _normalize_time_token(end_time),
                json.dumps(slots),
                channel,
                destination,
                created_at,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def _row_to_alert(row: sqlite3.Row) -> Alert:
    return Alert(
        id=row["id"],
        request_text=row["request_text"],
        weekday=row["weekday"],
        start_time=row["start_time"],
        end_time=row["end_time"],
        slots=json.loads(row["slots_json"]),
        channel=row["channel"],
        destination=row["destination"],
        active=bool(row["active"]),
        last_state_available=bool(row["last_state_available"]),
        last_checked_at=row["last_checked_at"],
        last_notified_at=row["last_notified_at"],
        created_at=row["created_at"],
    )


def load_alerts(db_path: Path, active_only: bool = False) -> List[Alert]:
    query = "SELECT * FROM alerts"
    params: Sequence[object] = ()
    if active_only:
        query += " WHERE active = 1"

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, params).fetchall()

    return [_row_to_alert(row) for row in rows]


def update_alert_state(
    db_path: Path,
    alert_id: int,
    *,
    active: Optional[bool] = None,
    last_state_available: Optional[bool] = None,
    last_checked_at: Optional[str] = None,
    last_notified_at: Optional[str] = None,
) -> None:
    updates: List[str] = []
    values: List[object] = []

    if active is not None:
        updates.append("active = ?")
        values.append(1 if active else 0)
    if last_state_available is not None:
        updates.append("last_state_available = ?")
        values.append(1 if last_state_available else 0)
    if last_checked_at is not None:
        updates.append("last_checked_at = ?")
        values.append(last_checked_at)
    if last_notified_at is not None:
        updates.append("last_notified_at = ?")
        values.append(last_notified_at)

    if not updates:
        return

    values.append(alert_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"UPDATE alerts SET {', '.join(updates)} WHERE id = ?", values)
        conn.commit()


def set_alert_active(db_path: Path, alert_id: int, active: bool) -> None:
    update_alert_state(db_path, alert_id, active=active)


def delete_alert(db_path: Path, alert_id: int) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
        conn.commit()


def get_alert(db_path: Path, alert_id: int) -> Optional[Alert]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
    if not row:
        return None
    return _row_to_alert(row)


def next_date_for_weekday(
    available_dates: Sequence[str], weekday: int, end_time: str, now: Optional[datetime] = None
) -> Optional[str]:
    now = now or datetime.now()
    today = now.date()
    end_minutes = _time_to_minutes(end_time)
    now_minutes = now.hour * 60 + now.minute

    for day_iso in available_dates:
        current = date.fromisoformat(day_iso)
        if current < today or current.weekday() != weekday:
            continue

        # If today's interval has already ended, monitor next same weekday.
        if current == today and now_minutes >= end_minutes:
            continue

        return day_iso
    return None


def evaluate_alert(
    snapshot, alert: Alert, now: Optional[datetime] = None
) -> Tuple[bool, Optional[str], Dict[str, int]]:
    target_date = next_date_for_weekday(snapshot.dates, alert.weekday, alert.end_time, now=now)
    if not target_date:
        return False, None, {}

    slot_counts: Dict[str, int] = {}
    for slot in alert.slots:
        slot_counts[slot] = snapshot.slot_counts.get((target_date, slot), 0)

    # We only know counts per slot, not continuity of the same physical court.
    # This checks that each required half-hour slot has at least one court.
    is_available = all(count > 0 for count in slot_counts.values())
    return is_available, target_date, slot_counts


def send_email_notification(subject: str, body: str, destination: str) -> bool:
    resend_api_key = os.getenv("RESEND_API_KEY")
    resend_from = os.getenv("RESEND_FROM")
    resend_reply_to = os.getenv("RESEND_REPLY_TO")
    if resend_api_key and resend_from:
        payload = {
            "from": resend_from,
            "to": [destination],
            "subject": subject,
            "text": body,
        }
        if resend_reply_to:
            payload["reply_to"] = resend_reply_to

        request = Request(
            "https://api.resend.com/emails",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
        )
        request.add_header("Authorization", f"Bearer {resend_api_key}")
        request.add_header("Content-Type", "application/json")

        try:
            with urlopen(request, timeout=30) as response:
                status = int(getattr(response, "status", response.getcode()))
                return 200 <= status < 300
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] Resend delivery failed: {exc}")

    sendgrid_api_key = os.getenv("SENDGRID_API_KEY")
    sendgrid_from = os.getenv("SENDGRID_FROM")
    sendgrid_reply_to = os.getenv("SENDGRID_REPLY_TO")
    if sendgrid_api_key and sendgrid_from:
        payload = {
            "personalizations": [{"to": [{"email": destination}]}],
            "from": {"email": sendgrid_from},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
        }
        if sendgrid_reply_to:
            payload["reply_to"] = {"email": sendgrid_reply_to}

        request = Request(
            "https://api.sendgrid.com/v3/mail/send",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
        )
        request.add_header("Authorization", f"Bearer {sendgrid_api_key}")
        request.add_header("Content-Type", "application/json")

        try:
            with urlopen(request, timeout=30) as response:
                status = int(getattr(response, "status", response.getcode()))
                return 200 <= status < 300
        except Exception as exc:  # noqa: BLE001
            print(f"[notify] SendGrid delivery failed: {exc}")

    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_username = os.getenv("SMTP_USERNAME")
    smtp_password = os.getenv("SMTP_PASSWORD")
    smtp_from = os.getenv("SMTP_FROM", smtp_username or "")

    if not smtp_host or not smtp_from:
        return False

    # Avoid hard failures when SMTP is partially configured.
    if not smtp_username or not smtp_password:
        return False

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = smtp_from
    message["To"] = destination
    message.set_content(body)

    if smtp_port == 465:
        with SMTP_SSL(smtp_host, smtp_port, timeout=30) as server:
            server.login(smtp_username, smtp_password)
            server.send_message(message)
        return True

    with SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.starttls()
        server.login(smtp_username, smtp_password)
        server.send_message(message)
    return True


def notify(alert: Alert, target_date: str, slot_counts: Dict[str, int]) -> None:
    weekday_name = WEEKDAY_INDEX_TO_NAME.get(alert.weekday, f"weekday-{alert.weekday}").capitalize()
    counts_text = ", ".join(f"{slot}={count}" for slot, count in slot_counts.items())
    subject = f"SEB Alert: Court available ({weekday_name} {alert.start_time}-{alert.end_time})"
    body = (
        "Your requested timeslot became available.\n\n"
        f"Alert ID: {alert.id}\n"
        f"Request: {alert.request_text}\n"
        f"Date: {target_date}\n"
        f"Interval: {alert.start_time}-{alert.end_time}\n"
        f"Slot counts: {counts_text}\n"
    )

    delivered = False
    if alert.channel == "email":
        delivered = send_email_notification(subject, body, alert.destination)

    if delivered:
        print(f"[notify] Alert {alert.id}: sent {alert.channel} to {alert.destination}")
    else:
        print(f"[notify] Alert {alert.id}: email not configured, printing fallback message")
        print(subject)
        print(body)


def run_check_cycle(db_path: Path, timeout_ms: int, save_debug: bool) -> None:
    if not BOOKING_URL:
        raise SystemExit("BOOKING_URL missing in .env file")

    _set_playwright_platform_override()
    snapshot = scrape_availability(
        url=BOOKING_URL,
        timeout_ms=timeout_ms,
        headless=True,
        save_debug=save_debug,
    )
    save_snapshot(snapshot, Path("state.json"))

    active_alerts = load_alerts(db_path, active_only=True)
    if not active_alerts:
        print("No active alerts configured.")
        return

    checked_at = datetime.now().isoformat(timespec="seconds")

    for alert in active_alerts:
        is_available, target_date, slot_counts = evaluate_alert(snapshot, alert)
        print(
            f"[check] alert={alert.id} weekday={WEEKDAY_INDEX_TO_NAME[alert.weekday]} "
            f"interval={alert.start_time}-{alert.end_time} target_date={target_date} available={is_available}"
        )

        if is_available and not alert.last_state_available and target_date:
            notify(alert, target_date, slot_counts)
            update_alert_state(
                db_path,
                alert.id,
                active=False,
                last_state_available=True,
                last_checked_at=checked_at,
                last_notified_at=checked_at,
            )
            continue

        update_alert_state(
            db_path,
            alert.id,
            last_state_available=is_available,
            last_checked_at=checked_at,
        )


def print_alerts(alerts: Sequence[Alert]) -> None:
    if not alerts:
        print("No alerts found.")
        return

    for alert in alerts:
        weekday_name = WEEKDAY_INDEX_TO_NAME.get(alert.weekday, str(alert.weekday)).capitalize()
        slots_text = ",".join(alert.slots)
        print(
            f"id={alert.id} active={alert.active} weekday={weekday_name} "
            f"interval={alert.start_time}-{alert.end_time} slots=[{slots_text}] "
            f"channel={alert.channel} destination={alert.destination}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SEB alert engine")
    subparsers = parser.add_subparsers(dest="command", required=True)

    add_parser = subparsers.add_parser("add", help="Create a new alert")
    add_parser.add_argument(
        "--request",
        required=True,
        help="Natural language request, e.g. 'I want a court on Friday from 17:00 to 18:00'",
    )
    add_parser.add_argument("--channel", default="email", choices=["email"], help="Notification channel")
    add_parser.add_argument("--destination", required=True, help="Email address for now")

    list_parser = subparsers.add_parser("list", help="List alerts")
    list_parser.add_argument("--all", action="store_true", help="Include inactive alerts")

    activate_parser = subparsers.add_parser("activate", help="Activate an alert")
    activate_parser.add_argument("--id", type=int, required=True, help="Alert id")

    deactivate_parser = subparsers.add_parser("deactivate", help="Deactivate an alert")
    deactivate_parser.add_argument("--id", type=int, required=True, help="Alert id")

    delete_parser = subparsers.add_parser("delete", help="Delete an alert")
    delete_parser.add_argument("--id", type=int, required=True, help="Alert id")

    subparsers.add_parser("check-once", help="Run one availability check cycle")

    run_parser = subparsers.add_parser("run", help="Run continuous polling")
    run_parser.add_argument("--poll-seconds", type=int, default=180, help="Polling interval")

    for cmd in (subparsers.choices["check-once"], subparsers.choices["run"]):
        cmd.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS, help="Playwright timeout")
        cmd.add_argument("--no-debug", action="store_true", help="Skip writing debug.html/debug.png")

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    init_db(DB_PATH)

    if args.command == "add":
        alert_id = add_alert(
            DB_PATH,
            request_text=args.request,
            channel=args.channel,
            destination=args.destination,
        )
        print(f"Created alert id={alert_id}")
        return

    if args.command == "list":
        alerts = load_alerts(DB_PATH, active_only=not args.all)
        print_alerts(alerts)
        return

    if args.command == "activate":
        set_alert_active(DB_PATH, args.id, True)
        print(f"Activated alert id={args.id}")
        return

    if args.command == "deactivate":
        set_alert_active(DB_PATH, args.id, False)
        print(f"Deactivated alert id={args.id}")
        return

    if args.command == "delete":
        delete_alert(DB_PATH, args.id)
        print(f"Deleted alert id={args.id}")
        return

    if args.command == "check-once":
        run_check_cycle(DB_PATH, timeout_ms=args.timeout_ms, save_debug=not args.no_debug)
        return

    if args.command == "run":
        print(f"Starting alert engine loop (poll every {args.poll_seconds}s)")
        while True:
            try:
                run_check_cycle(DB_PATH, timeout_ms=args.timeout_ms, save_debug=not args.no_debug)
            except Exception as exc:  # noqa: BLE001
                print(f"[error] check cycle failed: {exc}")
            time.sleep(args.poll_seconds)
        

if __name__ == "__main__":
    main()
