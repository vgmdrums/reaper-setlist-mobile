"""Emails the setlist from this PC, through Gmail.

The account is linked with Google's own sign-in (OAuth): the PC opens Google's page in the browser, the person picks the
account and allows sending, and this PC keeps the token that comes back, encrypted for that Windows user (DPAPI). No
password is typed into this app. The permission asked for can only send mail; it cannot read any. Mail goes out over
ordinary HTTPS.

A PC that already has the drum cover builder's sign-in (the DRUMCOVER_EMAIL_USER / DRUMCOVER_EMAIL_PASS environment
variables, else the older Genius SetList app's settings file) uses that until a Google account is linked. It is read
when needed and not copied.

google_client.json is this app's registration with Google (a "Desktop app" client). It is put into the program when it
is built and is not part of the source. Google does not treat a desktop app's client secret as a secret.
"""
import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes
from email.message import EmailMessage

import pairing

DEFAULT_TO = "lamegenieband@gmail.com"
SHARED_SOURCE = r"N:\CodeProjects\reaper-setlist-exe\backend\main.py"      # where the drum cover builder reads it
ADDRESS = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
CALLBACK_PATH = "/google/callback"
SIGN_IN_MINUTES = 10

_lock = threading.RLock()
_pending = {}          # state -> (code verifier, redirect address, when it lapses): sign-ins waiting for Google


class MailError(Exception):
    """Something the person can act on; the message is shown to them."""


def _path() -> str:
    return os.path.join(os.path.dirname(pairing.CONFIG_FILE), "setlist_mail.json")


def _load() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict):
    os.makedirs(os.path.dirname(_path()), exist_ok=True)
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, _path())


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(function: str, raw: bytes) -> bytes:
    buffer = ctypes.create_string_buffer(raw, len(raw))
    source, result = _Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), _Blob()
    if not getattr(ctypes.windll.crypt32, function)(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result)):
        raise MailError("Windows could not protect the sign-in.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def _context():
    context = ssl.create_default_context()                  # Windows' own certificates...
    try:
        import certifi
        context.load_verify_locations(certifi.where())      # ...and a full list, for a PC that hasn't fetched Google's yet
    except Exception:
        pass
    return context


# ── Google sign-in ───────────────────────────────────────────────────────────

def _client() -> tuple:
    """(client id, client secret) of this app's registration with Google, or ("", "")."""
    here = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    for folder in (os.path.dirname(pairing.CONFIG_FILE), here):
        try:
            with open(os.path.join(folder, "google_client.json"), encoding="utf-8-sig") as f:
                data = json.load(f)["installed"]
            return data["client_id"], data.get("client_secret", "")
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return "", ""


def _google(url: str, data: bytes, headers: dict = None) -> dict:
    """POSTs to Google and returns its answer. A refusal comes back as GoogleRefused."""
    request = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30, context=_context()) as answer:
            return json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        error = body.get("error")
        code = error if isinstance(error, str) else (error or {}).get("status", "")
        why = body.get("error_description") or (error or {}).get("message", "") if isinstance(error, dict) else body.get("error_description")
        raise GoogleRefused(code, why or code or f"error {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise MailError(f"Could not connect to Google: {str(reason)[:160]}")


class GoogleRefused(MailError):
    def __init__(self, code: str, why: str):
        super().__init__(f"Google would not go on: {why[:200]}")
        self.code = code


def _form(url: str, fields: dict) -> dict:
    return _google(url, urllib.parse.urlencode(fields).encode(), {"Content-Type": "application/x-www-form-urlencoded"})


def begin_sign_in(port: int) -> str:
    """The address of Google's page for this sign-in. Google sends the browser back to this PC when it is done."""
    client_id, _ = _client()
    if not client_id:
        raise MailError("Google sign-in is not set up in this version.")
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    redirect = f"http://127.0.0.1:{port}{CALLBACK_PATH}"
    with _lock:
        for old in [s for s, p in _pending.items() if p[2] < time.time()]:
            del _pending[old]
        _pending[state] = (verifier, redirect, time.time() + SIGN_IN_MINUTES * 60)
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": f"openid email {SEND_SCOPE}", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent select_account"})


def finish_sign_in(state: str, code: str, error: str = "") -> str:
    """Google sent the browser back. Returns the address now linked."""
    with _lock:
        pending = _pending.pop(state or "", None)          # good once only
    if not pending or pending[2] < time.time():
        raise MailError("That sign-in has expired. Press Sign in with Google again.")
    if error or not code:
        raise MailError("The sign-in was cancelled.")
    client_id, client_secret = _client()
    answer = _form(TOKEN_URL, {"grant_type": "authorization_code", "code": code, "code_verifier": pending[0],
                               "redirect_uri": pending[1], "client_id": client_id, "client_secret": client_secret})
    if SEND_SCOPE not in answer.get("scope", "").split():
        raise MailError("Permission to send email was not ticked. Sign in again and allow it.")
    token = answer.get("refresh_token")
    if not token:
        raise MailError("Google did not return a lasting sign-in. Try again.")
    try:                                                    # who it is: came straight from Google over HTTPS
        claims = answer["id_token"].split(".")[1]
        address = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["email"]
    except (KeyError, IndexError, ValueError):
        raise MailError("Google did not say which account signed in. Try again.")
    with _lock:
        kept = base64.b64encode(_dpapi("CryptProtectData", token.encode())).decode()
        _save({**{k: v for k, v in _load().items() if k != "password"}, "sender": address, "google": kept})
    return address


def _google_login() -> tuple:
    """(address, refresh token) of the linked Google account, or ("", "")."""
    data = _load()
    if not (data.get("sender") and data.get("google")):
        return "", ""
    try:
        return data["sender"], _dpapi("CryptUnprotectData", base64.b64decode(data["google"])).decode()
    except (MailError, ValueError):
        return "", ""


def sign_out() -> dict:
    token = _google_login()[1]
    if token:
        try:
            _form(REVOKE_URL, {"token": token})             # best effort: forgetting it below is what counts
        except MailError:
            pass
    with _lock:
        _save({k: v for k, v in _load().items() if k not in ("sender", "google", "password")})
    return status()


def _send_google(refresh_token: str, message: EmailMessage):
    client_id, client_secret = _client()
    if not client_id:
        raise MailError("Google sign-in is not set up in this version.")
    try:
        access = _form(TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": refresh_token,
                                   "client_id": client_id, "client_secret": client_secret})["access_token"]
    except GoogleRefused as e:
        if e.code != "invalid_grant":
            raise
        sign_out()                                          # withdrawn, or the account's password changed
        raise MailError("The Google sign-in is no longer valid. Press Sign in with Google again.")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    _google(SEND_URL, json.dumps({"raw": raw}).encode(),
            {"Authorization": f"Bearer {access}", "Content-Type": "application/json"})


# ── the drum cover builder's sign-in ─────────────────────────────────────────

def _shared_login() -> tuple:
    """(sender, password) of the drum cover builder's sign-in, or ("", "") when this PC doesn't have it."""
    user, password = os.environ.get("DRUMCOVER_EMAIL_USER"), os.environ.get("DRUMCOVER_EMAIL_PASS")
    if user and password:
        return user, password
    try:
        with open(SHARED_SOURCE, encoding="utf-8", errors="replace") as f:
            source = f.read()
    except OSError:
        return "", ""
    found = [re.search(rf'^{name}\s*=\s*"([^"]+)"', source, re.M) for name in ("SMTP_USER", "SMTP_PASS")]
    return (found[0].group(1), found[1].group(1)) if all(found) else ("", "")


def _send_shared(sender: str, password: str, message: EmailMessage):
    """Port 465 first, else 587 (some networks and antivirus programs block one of them)."""
    problems = []
    for port in (465, 587):
        signed_in = False
        try:
            server = (smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=15, context=_context()) if port == 465
                      else smtplib.SMTP("smtp.gmail.com", port, timeout=15))
            with server:
                if port == 587:
                    server.starttls(context=_context())
                server.login(sender, password)
                signed_in = True
                server.send_message(message)
            return
        except smtplib.SMTPAuthenticationError:
            raise MailError("Gmail rejected this PC's saved sign-in. Use Sign in with Google instead.")
        except smtplib.SMTPRecipientsRefused:
            raise MailError("Gmail refused those addresses.")
        except (smtplib.SMTPException, OSError) as e:
            problems.append(f"port {port}: {type(e).__name__}: {str(e)[:120]}")
            if signed_in:
                break                                        # it may have gone out: never send it twice
    raise MailError(f"Sending failed: {'; '.join(problems)}. Sign in with Google to send another way.")


# ── what the app calls ───────────────────────────────────────────────────────

def status() -> dict:
    sender, token = _google_login()
    linked = bool(token)
    if not linked:
        sender = _shared_login()[0] if all(_shared_login()) else ""
    return {"to": _load().get("to") or DEFAULT_TO, "sender": sender, "ready": bool(sender),
            "linked": linked, "google": bool(_client()[0])}


def recipients(to: str) -> list:
    found = [a for a in (p.strip() for p in re.split(r"[,;]", to or "")) if a]
    if not found:
        raise MailError("Enter an email address to send to.")
    bad = [a for a in found if not ADDRESS.match(a)]
    if bad:
        raise MailError(f"That is not an email address: {bad[0]}")
    if len(found) > 30:
        raise MailError("That is too many addresses (30 at most).")
    return found


def send(to: str, subject: str, html: str, text: str) -> list:
    found = recipients(to)
    sender, token = _google_login()
    password = ""
    if not token:
        sender, password = _shared_login()
        if not (sender and password):
            raise MailError("Sign in with Google first.")
    message = EmailMessage()
    message["From"], message["To"] = sender, ", ".join(found)
    message["Subject"] = " ".join((subject or "Setlist").split())[:200]
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    if token:
        _send_google(token, message)
    else:
        _send_shared(sender, password, message)
    with _lock:
        _save({**_load(), "to": ", ".join(found)})          # offered again next time, on every screen
    return found
