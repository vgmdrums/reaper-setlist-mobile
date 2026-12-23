"""Emails the setlist from this PC, through Gmail.

It signs in the way the drum cover builder does, so on a PC that already has that sign-in there is nothing to set up:
the DRUMCOVER_EMAIL_USER / DRUMCOVER_EMAIL_PASS environment variables, else the older Genius SetList app's settings
file. It is read when needed and not copied; nothing secret is part of this program.

On another PC the account is set up once in the app's Settings with a Google "app password", which is kept encrypted
for that Windows user (DPAPI). Either way the password never goes to a screen.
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
SHARED_SOURCE = r"N:\CodeProjects\reaper-setlist-exe\backend\main.py"      # where the drum cover builder reads it
# a sign-in handed over from the other PC (Google Drive, or downloaded): taken in (kept encrypted), the file removed
HANDOVER = [rf"{d}:\My Drive\Genius ReaSetlist\email-login.json" for d in "DEFGHIJKLMNOPQRSTUVWXYZ"]      # Drive as a disk
HANDOVER.append(os.path.expanduser(r"~\My Drive\Genius ReaSetlist\email-login.json"))                # or as a folder
HANDOVER.append(os.path.expanduser(r"~\Downloads\email-login.json"))     # or fetched from drive.google.com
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


def _keep(sender: str, password: str):
    with _lock:
        _save({**_load(), "sender": sender, "password": base64.b64encode(_dpapi("CryptProtectData", password.encode())).decode()})


def _take_handover() -> tuple:
    for path in HANDOVER:
        try:
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
            sender, password = str(data["sender"]).strip(), "".join(str(data["password"]).split())
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if ADDRESS.match(sender) and password and password.isascii():
            _keep(sender, password)
            try:
                os.remove(path)
            except OSError:
                pass
            return sender, password
    return "", ""


def _login() -> tuple:
    """(sender, password): the account set up in Settings if there is one, else the drum cover builder's."""
    data = _load()
    if not (data.get("sender") and data.get("password")):
        shared = _shared_login()
        return shared if all(shared) else _take_handover()
    try:
        return data["sender"], _dpapi("CryptUnprotectData", base64.b64decode(data["password"])).decode()
    except (MailError, ValueError):
        raise MailError("The saved password cannot be read on this PC. Enter it again.")


def status() -> dict:
    try:
        sender, password = _login()
    except MailError:
        sender, password = _load().get("sender", ""), ""
    return {"to": _load().get("to") or DEFAULT_TO, "sender": sender, "ready": bool(sender and password)}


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


def _context():
    context = ssl.create_default_context()                  # Windows' own certificates...
    try:
        import certifi
        context.load_verify_locations(certifi.where())      # ...and a full list, for a PC that hasn't fetched Gmail's yet
    except Exception:
        pass
    return context


def _sign_in(sender: str, password: str, then=None):
    """Signs in to Gmail and does `then` with the connection. Port 465 first, else 587 (some networks and antivirus
    programs block one of them)."""
    problems, answered, signed_in = [], False, False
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
                if then:
                    then(server)
            return
        except smtplib.SMTPAuthenticationError:
            raise MailError("Gmail rejected that sign-in. It needs an app password (16 letters), not your normal password.")
        except smtplib.SMTPRecipientsRefused:
            raise MailError("Gmail refused those addresses.")
        except (smtplib.SMTPException, OSError) as e:
            problems.append(f"port {port}: {type(e).__name__}: {str(e)[:120]}")
            answered = answered or isinstance(e, smtplib.SMTPResponseException)      # it got through, and Gmail said no
            if signed_in:
                break                                        # it may have gone out: never send it twice
    detail = "; ".join(problems)
    if "CERTIFICATE_VERIFY_FAILED" in detail:
        raise MailError(f"Gmail's certificate did not check out. An antivirus that scans email usually causes this: "
                        f"turn its mail scanning off. ({detail})")
    if signed_in:
        raise MailError(f"Signed in to Gmail, but sending failed: {detail}. Check the Sent folder before trying again.")
    if answered:
        raise MailError(f"Gmail would not go on: {detail}")
    raise MailError(f"Could not connect to Gmail: {detail}. Check this PC's internet, or an antivirus that may be "
                    f"blocking this app.")


def set_account(sender: str, password: str) -> dict:
    """Signs in first, so a wrong password is found now rather than at the next send."""
    sender, password = (sender or "").strip(), "".join((password or "").split())     # Google shows it in groups of four
    if not ADDRESS.match(sender):
        raise MailError("Enter the Gmail address to send from.")
    if not password or not password.isascii():
        raise MailError("Enter the app password.")
    _sign_in(sender, password)
    _keep(sender, password)
    return status()


def forget_account() -> dict:
    with _lock:
        _save({k: v for k, v in _load().items() if k not in ("sender", "password")})
    return status()


def send(to: str, subject: str, html: str, text: str) -> list:
    found = recipients(to)
    sender, password = _login()
    if not (sender and password):
        raise MailError("Set up the account to send from first.")
    message = EmailMessage()
    message["From"], message["To"] = sender, ", ".join(found)
    message["Subject"] = " ".join((subject or "Setlist").split())[:200]
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    _sign_in(sender, password, lambda server: server.send_message(message))
    with _lock:
        _save({**_load(), "to": ", ".join(found)})          # offered again next time, on every screen
    return found
