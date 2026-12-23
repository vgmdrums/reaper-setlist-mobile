"""Emails the setlist from this PC, through Gmail.

The sending account is set up once, in the app's Settings, with a Google "app password". The password is kept encrypted
for this Windows user (DPAPI), stays on this PC and is never sent back to a screen.
"""
import base64
import ctypes
import json
import os
import re
import smtplib
import ssl
import threading
from ctypes import wintypes
from email.message import EmailMessage

import pairing

DEFAULT_TO = "lamegenieband@gmail.com"
ADDRESS = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")
_lock = threading.Lock()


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
        raise MailError("Windows could not protect the password.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def status() -> dict:
    data = _load()
    return {"to": data.get("to") or DEFAULT_TO, "sender": data.get("sender", ""),
            "ready": bool(data.get("sender") and data.get("password"))}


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


def _sign_in(sender: str, password: str, then=None):
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20, context=ssl.create_default_context()) as server:
            server.login(sender, password)
            if then:
                then(server)
    except smtplib.SMTPAuthenticationError:
        raise MailError("Gmail rejected that sign-in. It needs an app password (16 letters), not your normal password.")
    except smtplib.SMTPRecipientsRefused:
        raise MailError("Gmail refused those addresses.")
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"Could not send through Gmail. Is this PC online? ({type(e).__name__})")


def set_account(sender: str, password: str) -> dict:
    """Signs in first, so a wrong password is found now rather than at the next send."""
    sender, password = (sender or "").strip(), "".join((password or "").split())     # Google shows it in groups of four
    if not ADDRESS.match(sender):
        raise MailError("Enter the Gmail address to send from.")
    if not password or not password.isascii():
        raise MailError("Enter the app password.")
    _sign_in(sender, password)
    with _lock:
        _save({**_load(), "sender": sender, "password": base64.b64encode(_dpapi("CryptProtectData", password.encode())).decode()})
    return status()


def forget_account() -> dict:
    with _lock:
        _save({k: v for k, v in _load().items() if k not in ("sender", "password")})
    return status()


def send(to: str, subject: str, html: str, text: str) -> list:
    data, found = _load(), recipients(to)
    if not (data.get("sender") and data.get("password")):
        raise MailError("Set up the account to send from first.")
    try:
        password = _dpapi("CryptUnprotectData", base64.b64decode(data["password"])).decode()
    except (MailError, ValueError):
        raise MailError("The saved password cannot be read on this PC. Enter it again.")
    message = EmailMessage()
    message["From"], message["To"] = data["sender"], ", ".join(found)
    message["Subject"] = " ".join((subject or "Setlist").split())[:200]
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    _sign_in(data["sender"], password, lambda server: server.send_message(message))
    with _lock:
        _save({**_load(), "to": ", ".join(found)})          # offered again next time, on every screen
    return found
