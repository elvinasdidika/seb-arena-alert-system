import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse
from urllib.request import Request, urlopen

from alert_engine import (
    DB_PATH,
    DEFAULT_TIMEOUT_MS,
    WEEKDAY_INDEX_TO_NAME,
    WEEKDAY_NAME_TO_INDEX,
    add_alert,
    delete_alert,
    get_alert,
    init_db,
    load_alerts,
    run_check_cycle,
    set_alert_active,
)

SESSION_COOKIE = "seb_session"
SESSION_TTL_DAYS = 30
OAUTH_STATE_TTL_MIN = 10
MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15
PASSWORD_MIN_LEN = 8

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AppContext:
    def __init__(self, poll_seconds: int, timeout_ms: int, save_debug: bool) -> None:
        self.poll_seconds = poll_seconds
        self.timeout_ms = timeout_ms
        self.save_debug = save_debug
        self.check_lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.status: Dict[str, Optional[str]] = {
            "last_check_at": None,
            "last_error": None,
            "last_trigger": None,
        }
        self.stop_event = threading.Event()

    def set_status(self, *, last_check_at=None, last_error=None, last_trigger=None) -> None:
        with self.status_lock:
            if last_check_at is not None:
                self.status["last_check_at"] = last_check_at
            if last_error is not None:
                self.status["last_error"] = last_error
            if last_trigger is not None:
                self.status["last_trigger"] = last_trigger

    def get_status(self) -> Dict[str, Optional[str]]:
        with self.status_lock:
            return dict(self.status)

    def run_check(self, trigger: str) -> None:
        with self.check_lock:
            try:
                run_check_cycle(DB_PATH, timeout_ms=self.timeout_ms, save_debug=self.save_debug)
                self.set_status(
                    last_check_at=datetime.now().isoformat(timespec="seconds"),
                    last_error="",
                    last_trigger=trigger,
                )
            except Exception as exc:  # noqa: BLE001
                self.set_status(
                    last_check_at=datetime.now().isoformat(timespec="seconds"),
                    last_error=str(exc),
                    last_trigger=trigger,
                )
                raise


class Poller(threading.Thread):
    def __init__(self, context: AppContext) -> None:
        super().__init__(daemon=True)
        self.context = context

    def run(self) -> None:
        while not self.context.stop_event.is_set():
            try:
                self.context.run_check("background")
            except Exception as exc:  # noqa: BLE001
                print(f"[poller] check failed: {exc}")

            if self.context.stop_event.wait(self.context.poll_seconds):
                return


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_form_or_json(handler: BaseHTTPRequestHandler) -> Dict[str, str]:
    length = int(handler.headers.get("Content-Length", "0"))
    body = handler.rfile.read(length) if length > 0 else b""

    content_type = handler.headers.get("Content-Type", "")
    if "application/json" in content_type:
        payload = json.loads(body.decode("utf-8") or "{}")
        return {k: str(v) for k, v in payload.items()}

    parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    return {key: values[0] if values else "" for key, values in parsed.items()}


def safe_message(value: str) -> str:
    return quote_plus(value, safe="")


def pbkdf2_hash(password: str, salt_hex: str) -> str:
    salt = bytes.fromhex(salt_hex)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return digest.hex()


def validate_password(password: str) -> Optional[str]:
    if len(password) < PASSWORD_MIN_LEN:
        return f"Password must be at least {PASSWORD_MIN_LEN} characters."
    if not re.search(r"[A-Za-z]", password):
        return "Password must include at least one letter."
    if not re.search(r"[0-9]", password):
        return "Password must include at least one number."
    return None


def init_auth_tables() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT,
                password_salt TEXT,
                google_sub TEXT UNIQUE,
                apple_sub TEXT UNIQUE,
                created_at TEXT NOT NULL,
                last_login_at TEXT,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                csrf_token TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS oauth_states (
                state TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def find_user_by_email(email: str) -> Optional[sqlite3.Row]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM users WHERE lower(email)=lower(?)", (email,)).fetchone()


def find_user_by_provider(provider: str, sub: str) -> Optional[sqlite3.Row]:
    column = "google_sub" if provider == "google" else "apple_sub"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"SELECT * FROM users WHERE {column}=?", (sub,)).fetchone()


def create_local_user(email: str, password: str) -> int:
    if not EMAIL_RE.match(email):
        raise ValueError("Invalid email format")
    password_error = validate_password(password)
    if password_error:
        raise ValueError(password_error)

    if find_user_by_email(email):
        raise ValueError("Email already registered")

    salt_hex = secrets.token_hex(16)
    password_hash = pbkdf2_hash(password, salt_hex)

    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT INTO users (email, password_hash, password_salt, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (email.lower(), password_hash, salt_hex, now_iso()),
        )
        conn.commit()
        return int(cursor.lastrowid)


def mark_login_success(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET failed_attempts=0, locked_until=NULL, last_login_at=? WHERE id=?",
            (now_iso(), user_id),
        )
        conn.commit()


def mark_login_failure(user_id: int, attempts: int) -> None:
    lock_until = None
    if attempts >= MAX_FAILED_LOGINS:
        lock_until = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
            (attempts, lock_until, user_id),
        )
        conn.commit()


def verify_local_login(email: str, password: str) -> Tuple[bool, Optional[sqlite3.Row], str]:
    user = find_user_by_email(email)
    if not user:
        return False, None, "Invalid email or password"

    if not user["password_hash"] or not user["password_salt"]:
        return False, None, "This account uses social login. Use Google or Apple."

    if user["locked_until"]:
        try:
            if datetime.fromisoformat(user["locked_until"]) > datetime.now():
                return False, None, "Account temporarily locked due to failed attempts. Try again later."
        except ValueError:
            pass

    computed = pbkdf2_hash(password, user["password_salt"])
    if not hmac.compare_digest(computed, user["password_hash"]):
        attempts = int(user["failed_attempts"] or 0) + 1
        mark_login_failure(int(user["id"]), attempts)
        return False, None, "Invalid email or password"

    mark_login_success(int(user["id"]))
    return True, user, ""


def create_session(user_id: int) -> Tuple[str, str, str]:
    session_id = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    created_at = now_iso()
    expires_at = (datetime.now() + timedelta(days=SESSION_TTL_DAYS)).isoformat(timespec="seconds")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, user_id, csrf_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, user_id, csrf_token, created_at, expires_at),
        )
        conn.commit()
    return session_id, csrf_token, expires_at


def destroy_session(session_id: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
        conn.commit()


def get_session(session_id: str) -> Optional[sqlite3.Row]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT s.session_id, s.user_id, s.csrf_token, s.created_at, s.expires_at, u.email
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.session_id = ?
            """,
            (session_id,),
        ).fetchone()

    if not row:
        return None

    try:
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now():
            destroy_session(session_id)
            return None
    except ValueError:
        destroy_session(session_id)
        return None

    return row


def upsert_oauth_user(provider: str, sub: str, email: Optional[str]) -> sqlite3.Row:
    existing_provider = find_user_by_provider(provider, sub)
    if existing_provider:
        mark_login_success(int(existing_provider["id"]))
        return existing_provider

    if email:
        existing_email = find_user_by_email(email)
        if existing_email:
            column = "google_sub" if provider == "google" else "apple_sub"
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(f"UPDATE users SET {column}=? WHERE id=?", (sub, existing_email["id"]))
                conn.commit()
            return find_user_by_email(email)  # type: ignore[return-value]

    generated_email = email.lower() if email else f"{provider}-{sub[:12]}@local.invalid"
    if find_user_by_email(generated_email):
        generated_email = f"{provider}-{secrets.token_hex(4)}@local.invalid"

    column = "google_sub" if provider == "google" else "apple_sub"
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            f"INSERT INTO users (email, {column}, created_at, last_login_at) VALUES (?, ?, ?, ?)",
            (generated_email, sub, now_iso(), now_iso()),
        )
        conn.commit()
        user_id = int(cursor.lastrowid)

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()  # type: ignore[return-value]


def save_oauth_state(provider: str, state: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO oauth_states (state, provider, created_at) VALUES (?, ?, ?)", (state, provider, now_iso()))
        conn.commit()


def pop_oauth_state(provider: str, state: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM oauth_states WHERE state=? AND provider=?", (state, provider)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM oauth_states WHERE state=?", (state,))
        conn.commit()

    try:
        created = datetime.fromisoformat(row["created_at"])
    except ValueError:
        return False
    return datetime.now() - created <= timedelta(minutes=OAUTH_STATE_TTL_MIN)


def decode_jwt_payload(id_token: str) -> Dict[str, str]:
    parts = id_token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("utf-8")).decode("utf-8")
        data = json.loads(decoded)
        return {str(k): str(v) for k, v in data.items()}
    except Exception:  # noqa: BLE001
        return {}


def google_oauth_configured() -> bool:
    return bool(os.getenv("APP_BASE_URL") and os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))


def apple_oauth_configured() -> bool:
    return bool(os.getenv("APP_BASE_URL") and os.getenv("APPLE_CLIENT_ID") and os.getenv("APPLE_CLIENT_SECRET"))


def email_delivery_status() -> Dict[str, str]:
    if os.getenv("RESEND_API_KEY") and os.getenv("RESEND_FROM"):
        return {"email_provider": "resend", "email_configured": "yes"}
    if os.getenv("SENDGRID_API_KEY") and os.getenv("SENDGRID_FROM"):
        return {"email_provider": "sendgrid", "email_configured": "yes"}

    if (
        os.getenv("SMTP_HOST")
        and os.getenv("SMTP_FROM")
        and os.getenv("SMTP_USERNAME")
        and os.getenv("SMTP_PASSWORD")
    ):
        return {"email_provider": "smtp", "email_configured": "yes"}
    return {"email_provider": "none", "email_configured": "no"}


class AppHandler(BaseHTTPRequestHandler):
    context: AppContext

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; "
            "img-src 'self' data:; "
            "form-action 'self' https://appleid.apple.com; "
            "frame-ancestors 'none';",
        )

    def _send_json(self, status: int, payload: Dict, extra_headers: Optional[Dict[str, str]] = None) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        data = html.encode("utf-8")
        self.send_response(200)
        self._send_common_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(303)
        self._send_common_headers()
        self.send_header("Location", location)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()

    def _get_cookie(self, name: str) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        cookie.load(raw)
        if name not in cookie:
            return None
        return cookie[name].value

    def _cookie_header(self, key: str, value: str, expires: Optional[str] = None, delete: bool = False) -> str:
        secure = False
        base_url = os.getenv("APP_BASE_URL", "")
        if base_url.lower().startswith("https://"):
            secure = True

        parts = [f"{key}={value}", "Path=/", "HttpOnly", "SameSite=Lax"]
        if secure:
            parts.append("Secure")
        if delete:
            parts.append("Max-Age=0")
        elif expires:
            expires_dt = datetime.fromisoformat(expires)
            parts.append(f"Max-Age={int((expires_dt - datetime.now()).total_seconds())}")
        return "; ".join(parts)

    def _current_session(self) -> Optional[sqlite3.Row]:
        sid = self._get_cookie(SESSION_COOKIE)
        if not sid:
            return None
        return get_session(sid)

    def _require_auth(self) -> Tuple[Optional[sqlite3.Row], Optional[str]]:
        session = self._current_session()
        if not session:
            return None, "/?err=" + safe_message("Please log in first")
        return session, None

    def _verify_csrf(self, payload: Dict[str, str], session: sqlite3.Row) -> bool:
        submitted = payload.get("csrf_token", "")
        return bool(submitted and hmac.compare_digest(submitted, session["csrf_token"]))

    def _auth_page(self, message: str = "", error: str = "") -> str:
        message_html = f"<div class='msg'>{escape(message)}</div>" if message else ""
        error_html = f"<div class='err'>{escape(error)}</div>" if error else ""

        google_button = (
            '<a class="oauth google" href="/auth/google/start">Continue with Google</a>'
            if google_oauth_configured()
            else '<button class="oauth google disabled" disabled>Google not configured</button>'
        )
        apple_button = (
            '<a class="oauth apple" href="/auth/apple/start">Continue with Apple</a>'
            if apple_oauth_configured()
            else '<button class="oauth apple disabled" disabled>Apple not configured</button>'
        )

        return f"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#0a4d4d" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <title>SEB Court Alerts</title>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Manrope:wght@400;600&display=swap');
    :root {{
      --bg: radial-gradient(circle at 10% 10%, #1f7a8c 0%, #0a4d4d 45%, #062f2f 100%);
      --card: rgba(255,255,255,0.92);
      --text: #112026;
      --muted: #4c5b63;
      --line: #d7e0e4;
      --ok: #1b7f4a;
      --err: #9a2438;
      --primary: #0b6a78;
      --primary-dark: #084c56;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; min-height: 100dvh; background: var(--bg); color: var(--text); font-family: 'Manrope', sans-serif; }}
    .shell {{ min-height: 100dvh; display: flex; align-items: center; justify-content: center; padding: 16px; }}
    .card {{ width: 100%; max-width: 480px; background: var(--card); border: 1px solid rgba(255,255,255,0.28); border-radius: 22px; padding: 22px; box-shadow: 0 18px 46px rgba(2,20,20,0.35); backdrop-filter: blur(6px); }}
    h1 {{ margin: 0 0 6px; font-family: 'Space Grotesk', sans-serif; font-weight: 700; font-size: 1.55rem; }}
    .sub {{ color: var(--muted); margin-bottom: 16px; font-size: .95rem; }}
    .msg, .err {{ padding: 10px 12px; border-radius: 10px; margin-bottom: 12px; font-size: .92rem; }}
    .msg {{ background: #e7f6ec; border: 1px solid #b6dfc2; color: var(--ok); }}
    .err {{ background: #fdecef; border: 1px solid #f3c0c8; color: var(--err); }}
    .tabs {{ display: flex; gap: 8px; margin-bottom: 14px; }}
    .tabs a {{ flex: 1; text-align: center; text-decoration: none; padding: 10px; border-radius: 10px; border: 1px solid var(--line); color: var(--text); font-weight: 600; background: #fff; }}
    .tabs a.active {{ background: var(--primary); color: #fff; border-color: var(--primary); }}
    form {{ display: grid; gap: 10px; }}
    label {{ font-size: .88rem; color: #2f3d44; }}
    input {{ width: 100%; padding: 11px; border: 1px solid var(--line); border-radius: 10px; font-size: 1rem; background: #fff; }}
    button[type=submit] {{ margin-top: 4px; border: 0; background: var(--primary); color: #fff; padding: 11px; border-radius: 10px; font-weight: 700; font-size: .98rem; }}
    button[type=submit]:hover {{ background: var(--primary-dark); }}
    .divider {{ text-align: center; color: var(--muted); margin: 12px 0; font-size: .88rem; }}
    .oauth {{ display: block; text-decoration: none; text-align: center; padding: 10px; border-radius: 10px; border: 1px solid var(--line); font-weight: 700; margin-bottom: 8px; }}
    .oauth.google {{ background: #fff; color: #1f1f1f; }}
    .oauth.apple {{ background: #111; color: #fff; }}
    .oauth.disabled {{ opacity: .55; cursor: not-allowed; }}
    .foot {{ margin-top: 10px; color: var(--muted); font-size: .82rem; line-height: 1.35; }}
  </style>
</head>
<body>
  <div class="shell">
    <div class="card">
      <h1>SEB Court Alerts</h1>
      <div class="sub">Mobile-first court monitor with secure sign in</div>
      {message_html}
      {error_html}
      <div class="tabs">
        <a id="tab-login" class="active" href="#" onclick="showTab('login');return false;">Log In</a>
        <a id="tab-signup" href="#" onclick="showTab('signup');return false;">Create Account</a>
      </div>

      <div id="login-pane">
        <form method="post" action="/auth/login">
          <div><label>Email</label><input required type="email" name="email" autocomplete="username" /></div>
          <div><label>Password</label><input required type="password" name="password" autocomplete="current-password" /></div>
          <button type="submit">Log In</button>
        </form>
      </div>

      <div id="signup-pane" style="display:none;">
        <form method="post" action="/auth/signup">
          <div><label>Email</label><input required type="email" name="email" autocomplete="email" /></div>
          <div><label>Password</label><input required type="password" name="password" autocomplete="new-password" /></div>
          <button type="submit">Create Account</button>
        </form>
      </div>

      <div class="divider">or continue with</div>
      {google_button}
      {apple_button}
      <div class="foot">OAuth buttons become active when provider credentials are configured in <code>.env</code>.</div>
    </div>
  </div>

  <script>
    if ('serviceWorker' in navigator) {{
      navigator.serviceWorker.register('/sw.js').catch(() => {{}});
    }}
    function showTab(kind) {{
      const login = document.getElementById('login-pane');
      const signup = document.getElementById('signup-pane');
      const t1 = document.getElementById('tab-login');
      const t2 = document.getElementById('tab-signup');
      if (kind === 'signup') {{
        login.style.display = 'none'; signup.style.display = 'block';
        t1.classList.remove('active'); t2.classList.add('active');
      }} else {{
        login.style.display = 'block'; signup.style.display = 'none';
        t1.classList.add('active'); t2.classList.remove('active');
      }}
    }}
  </script>
</body>
</html>
"""

    def _dashboard_page(self, session: sqlite3.Row, message: str = "", error: str = "") -> str:
        email = session["email"]
        csrf = session["csrf_token"]
        status = self.context.get_status()
        alerts = [a for a in load_alerts(DB_PATH, active_only=False) if a.destination.lower() == email.lower()]

        message_html = f"<div class='msg'>{escape(message)}</div>" if message else ""
        error_html = f"<div class='err'>{escape(error)}</div>" if error else ""
        rows = []
        for alert in alerts:
            weekday = WEEKDAY_INDEX_TO_NAME.get(alert.weekday, str(alert.weekday)).capitalize()
            active = "Active" if alert.active else "Paused"
            toggle_action = "deactivate" if alert.active else "activate"
            toggle_label = "Pause" if alert.active else "Resume"
            rows.append(
                "<tr>"
                f"<td data-label='Day'>{weekday}</td>"
                f"<td data-label='Time'>{escape(alert.start_time)}-{escape(alert.end_time)}</td>"
                f"<td data-label='Status'>{active}</td>"
                f"<td data-label='Actions' class='actions-cell'>"
                f"<form method='post' action='/alerts/{alert.id}/{toggle_action}'>"
                f"<input type='hidden' name='csrf_token' value='{csrf}' />"
                f"<button class='secondary'>{toggle_label}</button></form>"
                f"<form method='post' action='/alerts/{alert.id}/delete'>"
                f"<input type='hidden' name='csrf_token' value='{csrf}' />"
                f"<button class='danger'>Delete</button></form></td>"
                "</tr>"
            )

        rows_html = "".join(rows) if rows else "<tr><td colspan='4'>No alerts yet.</td></tr>"

        weekday_options = "".join(
            f'<option value="{name}">{name.capitalize()}</option>'
            for name in WEEKDAY_NAME_TO_INDEX.keys()
        )
        last_check = status.get("last_check_at") or "never"
        last_error = status.get("last_error") or "none"
        email_status = email_delivery_status()
        provider = email_status["email_provider"]
        provider_label = provider.upper() if provider != "none" else "Not configured"

        return f"""
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#0f1728" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <title>SEB Court Alerts</title>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Manrope:wght@400;600&display=swap');
    :root {{
      --bg:#f0f4fb;
      --surface:#ffffff;
      --text:#0d1a2a;
      --muted:#5b6b80;
      --line:#d8e1ef;
      --primary:#1e4dd8;
      --primary-2:#0f2f8a;
      --danger:#b03244;
      --ok:#177245;
    }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; background: linear-gradient(180deg,#eef3fb 0%,#f7f9fd 100%); color:var(--text); font-family:'Manrope',sans-serif; }}
    .wrap {{ max-width:860px; margin:0 auto; padding:16px; }}
    .hero {{ background: radial-gradient(circle at 8% 12%, #2c67ff 0%, #1a41af 55%, #122d74 100%); color:#fff; border-radius:18px; padding:18px; margin-bottom:14px; box-shadow:0 16px 34px rgba(22,44,99,.26); }}
    .hero h1 {{ margin:0 0 4px; font-size:1.28rem; font-family:'Space Grotesk',sans-serif; }}
    .hero .sub {{ opacity:.9; font-size:.92rem; }}
    .hero .meta {{ margin-top:10px; font-size:.82rem; opacity:.9; }}
    .top-actions {{ margin-top:12px; display:flex; gap:8px; }}
    .card {{ background:var(--surface); border:1px solid var(--line); border-radius:14px; padding:14px; margin-bottom:12px; }}
    .grid {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
    label {{ display:block; font-size:.84rem; margin-bottom:4px; color:#415067; }}
    input, select {{ width:100%; padding:10px; border:1px solid var(--line); border-radius:10px; }}
    button {{ border:0; border-radius:10px; padding:10px 12px; font-weight:700; cursor:pointer; background:var(--primary); color:#fff; }}
    button:hover {{ background:var(--primary-2); }}
    button.secondary {{ background:#4f627f; }}
    button.danger {{ background:var(--danger); }}
    table {{ width:100%; border-collapse:collapse; }}
    th, td {{ text-align:left; padding:9px 6px; border-bottom:1px solid var(--line); font-size:.92rem; }}
    .actions-cell {{ display:flex; gap:8px; flex-wrap:wrap; }}
    .actions-cell form {{ margin:0; }}
    .msg {{ background:#e9f7ef; border:1px solid #bde1cb; color:var(--ok); padding:8px 10px; border-radius:9px; margin-bottom:10px; }}
    .err {{ background:#fdecef; border:1px solid #f4c6cf; color:#9e2438; padding:8px 10px; border-radius:9px; margin-bottom:10px; }}
    .muted {{ color:var(--muted); font-size:.88rem; }}
    @media (max-width: 680px) {{
      .grid {{ grid-template-columns:1fr; }}
      table, thead, tbody, tr, th, td {{ display:block; }}
      thead {{ display:none; }}
      td {{ padding:6px 0; border-bottom:1px solid var(--line); }}
      td::before {{ content: attr(data-label) ": "; font-weight:700; }}
      .actions-cell::before {{ content:''; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hero">
      <h1>SEB Court Alerts</h1>
      <div class="sub">Welcome, {escape(email)}</div>
      <div class="meta">Last check: {escape(last_check)} | Last error: {escape(last_error)}</div>
      <div class="meta">Email delivery: {escape(provider_label)}</div>
      <div class="top-actions">
        <form method="post" action="/check-now">
          <input type="hidden" name="csrf_token" value="{csrf}" />
          <button>Check Now</button>
        </form>
        <form method="post" action="/auth/logout">
          <input type="hidden" name="csrf_token" value="{csrf}" />
          <button class="secondary">Log Out</button>
        </form>
      </div>
    </div>

    <div class="card">
      <h2 style="margin:0 0 10px; font-family:'Space Grotesk',sans-serif;">Create Alert</h2>
      {message_html}
      {error_html}
      <form method="post" action="/alerts/create">
        <input type="hidden" name="csrf_token" value="{csrf}" />
        <div class="grid">
          <div><label>Day</label><select name="weekday" required>{weekday_options}</select></div>
          <div><label>Email</label><input type="email" value="{escape(email)}" disabled /></div>
          <div><label>Start</label><input type="time" name="start_time" step="1800" value="17:00" required /></div>
          <div><label>End</label><input type="time" name="end_time" step="1800" value="18:00" required /></div>
        </div>
        <div style="margin-top:10px;"><button type="submit">Save Alert</button></div>
      </form>
      <div class="muted" style="margin-top:8px;">Intervals are monitored in 30-minute slots.</div>
    </div>

    <div class="card">
      <h2 style="margin:0 0 10px; font-family:'Space Grotesk',sans-serif;">Your Alerts</h2>
      <table>
        <thead><tr><th>Day</th><th>Interval</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>
  </div>

  <script>
    if ('serviceWorker' in navigator) {{
      navigator.serviceWorker.register('/sw.js').catch(() => {{}});
    }}
  </script>
</body>
</html>
"""

    def _manifest(self) -> Dict:
        return {
            "name": "SEB Court Alerts",
            "short_name": "SEB Alerts",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#0f1728",
            "theme_color": "#0f1728",
            "icons": [
                {
                    "src": "/icon.svg",
                    "sizes": "512x512",
                    "type": "image/svg+xml",
                    "purpose": "any maskable",
                }
            ],
        }

    def _service_worker(self) -> str:
        return """
self.addEventListener('install', (event) => {
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});
"""

    def _icon_svg(self) -> str:
        return """
<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'>
  <defs>
    <linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>
      <stop offset='0%' stop-color='#2c67ff'/>
      <stop offset='100%' stop-color='#122d74'/>
    </linearGradient>
  </defs>
  <rect width='512' height='512' rx='108' fill='url(#g)'/>
  <circle cx='256' cy='256' r='146' fill='none' stroke='white' stroke-width='26'/>
  <circle cx='256' cy='256' r='18' fill='white'/>
  <path d='M130 256h252M256 130v252' stroke='white' stroke-width='22' opacity='.85'/>
</svg>
"""

    def _send_text(self, status: int, body: str, content_type: str) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _create_login_session_and_redirect(self, user_id: int, location: str = "/") -> None:
        session_id, _csrf, expires_at = create_session(user_id)
        cookie = self._cookie_header(SESSION_COOKIE, session_id, expires=expires_at)
        self._redirect(location, extra_headers={"Set-Cookie": cookie})

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/manifest.webmanifest":
            self._send_json(200, self._manifest())
            return
        if parsed.path == "/sw.js":
            self._send_text(200, self._service_worker(), "application/javascript; charset=utf-8")
            return
        if parsed.path == "/icon.svg":
            self._send_text(200, self._icon_svg(), "image/svg+xml; charset=utf-8")
            return

        if parsed.path == "/":
            params = parse_qs(parsed.query)
            msg = params.get("msg", [""])[0]
            err = params.get("err", [""])[0]
            session = self._current_session()
            if session:
                self._send_html(self._dashboard_page(session, message=msg, error=err))
            else:
                self._send_html(self._auth_page(message=msg, error=err))
            return

        if parsed.path == "/api/status":
            session, redirect = self._require_auth()
            if redirect:
                self._send_json(401, {"error": "Unauthorized"})
                return
            payload = self.context.get_status()
            payload.update(email_delivery_status())
            self._send_json(200, payload)
            return

        if parsed.path == "/api/alerts":
            session, redirect = self._require_auth()
            if redirect:
                self._send_json(401, {"error": "Unauthorized"})
                return
            email = session["email"]
            alerts = [a for a in load_alerts(DB_PATH, active_only=False) if a.destination.lower() == email.lower()]
            payload = [
                {
                    "id": alert.id,
                    "request_text": alert.request_text,
                    "weekday": alert.weekday,
                    "weekday_name": WEEKDAY_INDEX_TO_NAME.get(alert.weekday),
                    "start_time": alert.start_time,
                    "end_time": alert.end_time,
                    "slots": alert.slots,
                    "active": alert.active,
                    "last_checked_at": alert.last_checked_at,
                    "last_notified_at": alert.last_notified_at,
                }
                for alert in alerts
            ]
            self._send_json(200, {"alerts": payload})
            return

        if parsed.path == "/auth/google/start":
            if not google_oauth_configured():
                self._redirect("/?err=" + safe_message("Google OAuth not configured"))
                return

            state = secrets.token_urlsafe(24)
            save_oauth_state("google", state)
            base_url = os.getenv("APP_BASE_URL", "")
            params = {
                "client_id": os.getenv("GOOGLE_CLIENT_ID"),
                "redirect_uri": f"{base_url}/auth/google/callback",
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "access_type": "offline",
                "prompt": "consent",
            }
            url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
            self._redirect(url)
            return

        if parsed.path == "/auth/google/callback":
            params = parse_qs(parsed.query)
            code = (params.get("code") or [""])[0]
            state = (params.get("state") or [""])[0]
            error = (params.get("error") or [""])[0]
            if error:
                self._redirect("/?err=" + safe_message(f"Google login error: {error}"))
                return
            if not code or not state or not pop_oauth_state("google", state):
                self._redirect("/?err=" + safe_message("Invalid Google OAuth state"))
                return

            try:
                base_url = os.getenv("APP_BASE_URL", "")
                token_data = urlencode(
                    {
                        "code": code,
                        "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
                        "client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
                        "redirect_uri": f"{base_url}/auth/google/callback",
                        "grant_type": "authorization_code",
                    }
                ).encode("utf-8")
                token_req = Request("https://oauth2.googleapis.com/token", data=token_data, method="POST")
                token_req.add_header("Content-Type", "application/x-www-form-urlencoded")
                with urlopen(token_req, timeout=20) as resp:
                    token_json = json.loads(resp.read().decode("utf-8"))

                access_token = token_json.get("access_token")
                if not access_token:
                    raise ValueError("No access token from Google")

                profile_req = Request("https://openidconnect.googleapis.com/v1/userinfo")
                profile_req.add_header("Authorization", f"Bearer {access_token}")
                with urlopen(profile_req, timeout=20) as resp:
                    profile = json.loads(resp.read().decode("utf-8"))

                sub = str(profile.get("sub", ""))
                email = str(profile.get("email", "")).lower() if profile.get("email") else None
                if not sub:
                    raise ValueError("Google profile missing sub")

                user = upsert_oauth_user("google", sub, email)
                self._create_login_session_and_redirect(int(user["id"]))
                return
            except Exception as exc:  # noqa: BLE001
                self._redirect("/?err=" + safe_message(f"Google login failed: {exc}"))
                return

        if parsed.path == "/auth/apple/start":
            if not apple_oauth_configured():
                self._redirect("/?err=" + safe_message("Apple OAuth not configured"))
                return

            state = secrets.token_urlsafe(24)
            save_oauth_state("apple", state)
            base_url = os.getenv("APP_BASE_URL", "")
            params = {
                "client_id": os.getenv("APPLE_CLIENT_ID", ""),
                "redirect_uri": f"{base_url}/auth/apple/callback",
                "response_type": "code id_token",
                "response_mode": "form_post",
                "scope": "name email",
                "state": state,
            }
            url = "https://appleid.apple.com/auth/authorize?" + urlencode(params)
            self._redirect(url)
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        payload = parse_form_or_json(self)

        if parsed.path == "/auth/signup":
            email = payload.get("email", "").strip().lower()
            password = payload.get("password", "")
            try:
                user_id = create_local_user(email, password)
                self._create_login_session_and_redirect(user_id, "/?msg=" + safe_message("Account created"))
            except Exception as exc:  # noqa: BLE001
                self._redirect("/?err=" + safe_message(str(exc)))
            return

        if parsed.path == "/auth/login":
            email = payload.get("email", "").strip().lower()
            password = payload.get("password", "")
            ok, user, error = verify_local_login(email, password)
            if not ok or not user:
                self._redirect("/?err=" + safe_message(error or "Login failed"))
                return
            self._create_login_session_and_redirect(int(user["id"]))
            return

        if parsed.path == "/auth/logout":
            session = self._current_session()
            if session and self._verify_csrf(payload, session):
                sid = self._get_cookie(SESSION_COOKIE)
                if sid:
                    destroy_session(sid)
            expired_cookie = self._cookie_header(SESSION_COOKIE, "", delete=True)
            self._redirect("/?msg=" + safe_message("Logged out"), extra_headers={"Set-Cookie": expired_cookie})
            return

        if parsed.path == "/auth/apple/callback":
            if not apple_oauth_configured():
                self._redirect("/?err=" + safe_message("Apple OAuth not configured"))
                return

            code = payload.get("code", "")
            state = payload.get("state", "")
            if not code or not state or not pop_oauth_state("apple", state):
                self._redirect("/?err=" + safe_message("Invalid Apple OAuth state"))
                return

            try:
                base_url = os.getenv("APP_BASE_URL", "")
                token_data = urlencode(
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": f"{base_url}/auth/apple/callback",
                        "client_id": os.getenv("APPLE_CLIENT_ID", ""),
                        "client_secret": os.getenv("APPLE_CLIENT_SECRET", ""),
                    }
                ).encode("utf-8")

                token_req = Request("https://appleid.apple.com/auth/token", data=token_data, method="POST")
                token_req.add_header("Content-Type", "application/x-www-form-urlencoded")
                with urlopen(token_req, timeout=20) as resp:
                    token_json = json.loads(resp.read().decode("utf-8"))

                id_token = str(token_json.get("id_token", ""))
                if not id_token:
                    raise ValueError("Apple response missing id_token")

                claims = decode_jwt_payload(id_token)
                sub = claims.get("sub", "")
                email = claims.get("email")
                if not sub:
                    raise ValueError("Apple token missing sub")

                user = upsert_oauth_user("apple", sub, email)
                self._create_login_session_and_redirect(int(user["id"]))
                return
            except Exception as exc:  # noqa: BLE001
                self._redirect("/?err=" + safe_message(f"Apple login failed: {exc}"))
                return

        session, redirect = self._require_auth()
        if redirect:
            self._redirect(redirect)
            return
        assert session is not None

        if not self._verify_csrf(payload, session):
            self._redirect("/?err=" + safe_message("Invalid CSRF token"))
            return

        email = session["email"]

        if parsed.path == "/alerts/create":
            weekday_name = payload.get("weekday", "").strip().lower()
            start_time = payload.get("start_time", "").strip()
            end_time = payload.get("end_time", "").strip()

            try:
                if weekday_name not in WEEKDAY_NAME_TO_INDEX:
                    raise ValueError("Invalid weekday")
                weekday = WEEKDAY_NAME_TO_INDEX[weekday_name]
                request_text = f"I want a court on {weekday_name.capitalize()} from {start_time} to {end_time}"
                add_alert(
                    DB_PATH,
                    request_text=request_text,
                    channel="email",
                    destination=email,
                    weekday=weekday,
                    start_time=start_time,
                    end_time=end_time,
                )
            except Exception as exc:  # noqa: BLE001
                self._redirect("/?err=" + safe_message(str(exc)))
                return

            self._redirect("/?msg=" + safe_message("Alert created"))
            return

        if parsed.path == "/check-now" or parsed.path == "/api/check-once":
            try:
                self.context.run_check("manual")
            except Exception as exc:  # noqa: BLE001
                if parsed.path.startswith("/api/"):
                    self._send_json(500, {"error": str(exc)})
                else:
                    self._redirect("/?err=" + safe_message(str(exc)))
                return

            if parsed.path.startswith("/api/"):
                self._send_json(200, {"status": "ok"})
            else:
                self._redirect("/?msg=" + safe_message("Check completed"))
            return

        if parsed.path.startswith("/alerts/"):
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) == 3:
                _, alert_id_text, action = parts
                try:
                    alert_id = int(alert_id_text)
                except ValueError:
                    self._redirect("/?err=" + safe_message("Invalid alert id"))
                    return

                existing = get_alert(DB_PATH, alert_id)
                if not existing or existing.destination.lower() != email.lower():
                    self._redirect("/?err=" + safe_message("Alert not found"))
                    return

                if action == "activate":
                    set_alert_active(DB_PATH, alert_id, True)
                    self._redirect("/?msg=" + safe_message("Alert resumed"))
                    return
                if action == "deactivate":
                    set_alert_active(DB_PATH, alert_id, False)
                    self._redirect("/?msg=" + safe_message("Alert paused"))
                    return
                if action == "delete":
                    delete_alert(DB_PATH, alert_id)
                    self._redirect("/?msg=" + safe_message("Alert deleted"))
                    return

            self._redirect("/?err=" + safe_message("Unknown action"))
            return

        if parsed.path == "/api/alerts":
            request = payload.get("request", "").strip()
            if not request:
                self._send_json(400, {"error": "request is required"})
                return

            try:
                alert_id = add_alert(DB_PATH, request_text=request, channel="email", destination=email)
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": str(exc)})
                return

            self._send_json(201, {"id": alert_id})
            return

        self._send_json(404, {"error": "Not found"})


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phone-first SEB alerts web app")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8080")), help="Bind port")
    parser.add_argument("--poll-seconds", type=int, default=180, help="Background polling interval")
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS, help="Playwright timeout")
    parser.add_argument("--no-debug", action="store_true", help="Skip writing debug.html/debug.png during checks")
    parser.add_argument(
        "--disable-background-checks",
        action="store_true",
        help="Do not run background polling loop (manual checks still available)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    init_db(DB_PATH)
    init_auth_tables()

    context = AppContext(
        poll_seconds=args.poll_seconds,
        timeout_ms=args.timeout_ms,
        save_debug=not args.no_debug,
    )
    AppHandler.context = context

    if not args.disable_background_checks:
        poller = Poller(context)
        poller.start()

    server = ThreadingHTTPServer((args.host, args.port), AppHandler)
    print(f"Serving SEB alert app on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        context.stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
