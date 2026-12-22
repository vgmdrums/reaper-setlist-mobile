"""
System tray shell for the Genius SetList Mobile companion.

Runs the pystray icon on a background thread; a persistent hidden Tk root
runs on the main thread so the on-demand status window (REAPER connection
status, connected phones, pairing phrase) can be created safely via
root.after() regardless of which thread the tray menu click came from.
"""
import os
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox

import pystray
from PIL import Image, ImageDraw


def _bundled(filename):
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, filename)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)


# Tk's classic widgets don't follow the OS dark-mode setting on their own —
# left alone, labels sit on the platform's default (usually light) widget
# background, so light-colored text (or anything close to it) can become
# unreadable. Everything in the status window gets these colors explicitly.
BG = "#0e0e10"
BG2 = "#18181c"
FG = "#e8e8ec"
FG_DIM = "#9a9aa2"
ACCENT = "#f0c040"


def _load_icon() -> Image.Image:
    path = _bundled("icon.ico")
    if os.path.exists(path):
        try:
            return Image.open(path)
        except OSError:
            pass
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(74, 158, 255, 255))
    return img


class TrayApp:
    def __init__(self, get_status_fn, get_clients_fn, get_network_error_fn, get_local_url_fn, get_update_fn, check_update_fn,
                 get_usb_fn, get_sheet_folder_fn, set_sheet_folder_fn, get_phrase_fn, set_phrase_fn, set_admin_fn,
                 set_transport_control_fn, remove_device_fn, on_quit, install_update_fn=None):
        """
        get_status_fn()  -> {"reaper_connected": bool, "current_project": str|None}
        get_clients_fn() -> [{"label", "device_id", "is_admin", "can_control", "online", "last_seen"}, ...]
        get_network_error_fn() -> str ("" when this PC has a LAN address; else why phones can't find it by phrase)
        get_local_url_fn() -> str (Plan B — opens the app on this PC via localhost)
        get_update_fn()  -> {"current_version": str, "update": {"version","url"}|None} (cached, instant)
        check_update_fn() -> same shape plus "checked_ok": bool -- blocking network call, run off the Tk thread
        get_usb_fn()     -> {"state": str, "message": str} -- what the USB tether is doing right now, and why not if it isn't
        get_sheet_folder_fn() -> str (the default sheet-music folder, "" if none)
        set_sheet_folder_fn(path: str) -- saves it ("" clears it)
        get_phrase_fn()  -> str (current pairing phrase)
        set_phrase_fn(phrase: str) -> str (normalized phrase actually saved)
        set_admin_fn(device_id: str, is_admin: bool) -- grants/revokes Edit-mode access for this device
        set_transport_control_fn(device_id: str, can_control: bool) -- grants/revokes play/stop/etc.
        remove_device_fn(device_id: str) -- forgets a device (drops it from the list, revokes admin)
        on_quit()        -- called once, after the tray icon and Tk loop have stopped
        """
        self.get_status = get_status_fn
        self.get_clients = get_clients_fn
        self.get_network_error = get_network_error_fn
        self.get_local_url = get_local_url_fn
        self.get_update = get_update_fn
        self.check_update = check_update_fn
        self.get_usb = get_usb_fn
        self.get_sheet_folder = get_sheet_folder_fn
        self.set_sheet_folder = set_sheet_folder_fn
        self.get_phrase = get_phrase_fn
        self.set_phrase = set_phrase_fn
        self.set_admin = set_admin_fn
        self.set_transport_control = set_transport_control_fn
        self.remove_device = remove_device_fn
        self.on_quit = on_quit
        self.install_update = install_update_fn
        self._installing = False
        self._phrase_entry = None
        self._phrase_status_label = None
        self._update_check_button = None
        self._update_check_status_label = None
        self._checking_for_update = False
        self._install_button = None
        self._install_label = None

        self.root = tk.Tk()
        self.root.withdraw()
        # Without this, Windows represents this process (Task Manager, Alt-Tab,
        # any taskbar entry) with the generic Python icon — Tk's own icon is
        # separate from the notification-area icon pystray sets below.
        # default=True applies it to every future Toplevel too (the status
        # window), not just the hidden root.
        icon_path = _bundled("icon.ico")
        if os.path.exists(icon_path):
            try:
                self.root.iconbitmap(default=icon_path)
            except tk.TclError:
                pass
        self._status_win = None
        self._last_refresh_key = None
        self._auto_refresh_running = False

        show_status_item = pystray.MenuItem("Show status && pairing phrase", self._show_status, default=True)
        self.icon = pystray.Icon(
            "genius_setlist_mobile",
            _load_icon(),
            "Genius SetList Mobile",
            menu=pystray.Menu(
                show_status_item,
                pystray.MenuItem("Audience screen (OBS) controls…",
                                 lambda *_: webbrowser.open(f"http://127.0.0.1:{os.environ.get('GENIUS_SETLIST_PORT') or 9760}/audience-panel")),
                pystray.MenuItem("Quit", self._quit),
            ),
        )

    def notify(self, title, message):
        """A quiet Windows notification from the tray icon — a toast in the
        corner that lands in the notification center, never a dialog. Callable
        from any thread; a failure (icon not up yet, notifications unavailable)
        is never worth crashing the caller over. Windows caps these at 63 / 255
        characters and errors on longer text, hence the truncation.

        pystray's own notify() sets no flags, so the notification would play
        the notification sound and ignore quiet hours. Sending it ourselves
        lets us say: info icon, no sound, and hold it back during Do Not
        Disturb / Focus Assist. Falls back to the plain call if pystray's
        internals ever differ."""
        title, message = title[:63], message[:255]
        try:
            from pystray._util import win32
            NIIF_INFO, NIIF_NOSOUND, NIIF_RESPECT_QUIET_TIME = 0x01, 0x10, 0x80
            self.icon._message(win32.NIM_MODIFY, win32.NIF_INFO, szInfo=message, szInfoTitle=title,
                               dwInfoFlags=NIIF_INFO | NIIF_NOSOUND | NIIF_RESPECT_QUIET_TIME)
        except Exception:
            try:
                self.icon.notify(message, title)
            except Exception:
                pass

    def _show_status(self, icon=None, item=None):
        self.root.after(0, self._build_status_window)

    def _build_status_window(self):
        if self._status_win is not None and self._status_win.winfo_exists():
            self._status_win.deiconify()
            self._status_win.lift()
            self._refresh_status_window()
            self._start_auto_refresh()
            return

        win = tk.Toplevel(self.root)
        win.title("Genius SetList Mobile")
        win.configure(bg=BG)
        # Resizable rather than a fixed size or an internal scrollbar — the
        # scrollbar approach turned out buggy (reported: scroll region way
        # taller than the actual content). A window that sizes itself to its
        # content and lets the OS handle resizing is simpler and avoids that
        # whole class of bug; _refresh_status_window sizes it after building.
        win.resizable(True, True)
        win.protocol("WM_DELETE_WINDOW", win.withdraw)
        self._status_win = win
        self._status_content = win

        self._refresh_status_window()
        self._start_auto_refresh()

    def _refresh_status_window(self):
        win = self._status_content
        for child in win.winfo_children():
            child.destroy()

        status = self.get_status()
        clients = self.get_clients()
        network_error = self.get_network_error()
        update = self.get_update()
        usb = self.get_usb()
        self._last_refresh_key = self._screen_key(clients, usb, status)

        # REAPER connection is the single most important thing in this
        # window — nothing else here works without it — so it gets its own
        # full-width row at the very top instead of blending in as just
        # another labeled section further down.
        connected = status.get("reaper_connected")
        reaper_bg = "#123a1e" if connected else "#3a1414"
        reaper_fg = "#3ecf6e" if connected else "#ff6b6b"
        reaper_row = tk.Frame(win, bg=reaper_bg)
        reaper_row.pack(fill="x")
        tk.Label(reaper_row, text=("● REAPER CONNECTED" if connected else "○ REAPER NOT CONNECTED"),
                 bg=reaper_bg, fg=reaper_fg, font=("Segoe UI", 13, "bold")).pack(pady=(10, 0))
        if connected and status.get("current_project"):
            tk.Label(reaper_row, text=status["current_project"], font=("Segoe UI", 8), bg=reaper_bg, fg=FG_DIM).pack(pady=(0, 10))
        elif not connected:
            tk.Label(reaper_row, text="Open REAPER and run genius_bridge.lua", font=("Segoe UI", 8),
                     bg=reaper_bg, fg=FG_DIM).pack(pady=(0, 10))
        else:
            tk.Frame(reaper_row, bg=reaper_bg, height=6).pack()

        # The toast from notify() can be missed or suppressed (Focus Assist,
        # notifications off), so the same message stays here until the right
        # project is open.
        mismatch = status.get("project_mismatch")
        if mismatch:
            warn_bg = "#2a2410"
            warn = tk.Frame(win, bg=warn_bg)
            warn.pack(fill="x")
            tk.Label(warn, text="Mismatched project in REAPER", bg=warn_bg, fg=ACCENT,
                     font=("Segoe UI", 10, "bold")).pack(pady=(8, 0))
            tk.Label(warn, text=mismatch["message"],
                     bg=warn_bg, fg=FG, font=("Segoe UI", 9), wraplength=380, justify="center").pack(pady=(0, 8), padx=10)

        # Always says what USB is doing — and why not, when it isn't working.
        # A wired phone that silently does nothing looks identical whether
        # the cause is the cable, USB debugging, a missing driver, or the
        # "Allow USB debugging?" prompt nobody saw, so the message names it.
        # Dim unless it's working (green) or needs the user to act (yellow),
        # so it stays quiet for a Wi-Fi-only setup.
        if usb.get("message"):
            usb_color = {"active": "#3ecf6e", "unauthorized": ACCENT}.get(usb.get("state"), FG_DIM)
            tk.Label(win, text=usb["message"], bg=BG, fg=usb_color, font=("Segoe UI", 8),
                     wraplength=380, justify="center").pack(pady=(8, 0))

        # Update banner — the one thing here that means "go do something
        # outside this window," so it shouldn't get buried below the device
        # list, but it's still secondary to the REAPER status above.
        pending = update.get("update")
        if pending:
            banner = tk.Frame(win, bg="#2a2410", highlightbackground=ACCENT, highlightthickness=1)
            banner.pack(fill="x", padx=14, pady=(14, 0))
            tk.Label(banner, text=f"Update available — {pending['version']}", bg="#2a2410", fg=ACCENT,
                     font=("Segoe UI", 10, "bold")).pack(pady=(8, 0), padx=10, anchor="w")
            tk.Label(banner, text=f"You're on {update.get('current_version', '?')}", bg="#2a2410", fg=FG_DIM,
                     font=("Segoe UI", 8)).pack(padx=10, anchor="w")
            if self.install_update and pending.get("asset_url"):
                self._install_button = tk.Button(banner, text="Update now", command=self._install_update_clicked,
                                                 bg=ACCENT, fg="#000000", activebackground=ACCENT, activeforeground="#000000",
                                                 relief="flat", font=("Segoe UI", 10, "bold"))
                self._install_button.pack(pady=(8, 2), padx=10, fill="x")
                self._install_label = tk.Label(banner, text="Downloads it here and restarts the app, no browser needed.", bg="#2a2410",
                                               fg=FG_DIM, font=("Segoe UI", 8), wraplength=360, justify="left")
                self._install_label.pack(padx=10, pady=(0, 8), anchor="w")
            else:
                tk.Button(banner, text="View Release", command=lambda u=pending["url"]: webbrowser.open(u),
                          bg=BG2, fg=ACCENT, activebackground=BG2, activeforeground=ACCENT,
                          relief="flat", font=("Segoe UI", 9, "bold")).pack(pady=8, padx=10, fill="x")

        version_row = tk.Frame(win, bg=BG)
        version_row.pack(fill="x", padx=20, pady=(10, 0))
        tk.Label(version_row, text=f"v{update.get('current_version', '?')}", bg=BG, fg=FG_DIM,
                 font=("Segoe UI", 8)).pack(side="left")
        self._update_check_button = tk.Button(version_row, text="Check for Updates", command=self._check_for_updates_clicked,
                                               bg=BG2, fg=FG, activebackground=BG2, activeforeground=FG,
                                               relief="flat", font=("Segoe UI", 8))
        self._update_check_button.pack(side="right")
        self._update_check_status_label = tk.Label(win, text="", font=("Segoe UI", 8), bg=BG, fg=FG_DIM)
        self._update_check_status_label.pack()

        # Fallback for when the phone can't reach the companion (Wi-Fi
        # trouble, phone died, whatever): opens the exact same control
        # surface right here on the PC via localhost — no network involved.
        tk.Button(win, text="⚠ Launch Local App", command=self._open_local,
                  bg=BG2, fg=ACCENT, activebackground=BG2, activeforeground=ACCENT,
                  relief="flat", font=("Segoe UI", 9, "bold")).pack(pady=(10, 2), padx=20, fill="x")
        tk.Label(win, text="Use this if your phone loses connection mid-show",
                 font=("Segoe UI", 8), bg=BG, fg=FG_DIM).pack()

        # Where the sheet-music PDFs live. Charts are also looked for next to the
        # open REAPER project, but one fixed folder is the usual home for them.
        sheet_folder = self.get_sheet_folder()
        tk.Label(win, text="Default sheet music folder", font=("Segoe UI", 11, "bold"), bg=BG, fg=FG).pack(pady=(14, 2))
        tk.Label(win, text=sheet_folder or "Not set — only the REAPER project's own folder is searched",
                 font=("Segoe UI", 8), bg=BG, fg=FG if sheet_folder else FG_DIM, wraplength=380,
                 justify="center").pack(padx=16)
        folder_row = tk.Frame(win, bg=BG)
        folder_row.pack(pady=(6, 0))
        tk.Button(folder_row, text="Choose folder…", command=self._choose_sheet_folder,
                  bg=BG2, fg=FG, activebackground=BG2, activeforeground=FG, relief="flat").pack(side="left", padx=4)
        if sheet_folder:
            tk.Button(folder_row, text="Clear", command=self._clear_sheet_folder,
                      bg=BG2, fg=FG_DIM, activebackground=BG2, activeforeground=FG, relief="flat").pack(side="left", padx=4)

        tk.Label(win, text="Devices", font=("Segoe UI", 11, "bold"), bg=BG, fg=FG).pack(pady=(14, 2))
        tk.Label(win, text="Admin edits setlists. Performer controls playback in Stage view but\n"
                            "can't edit. View Only can just watch. Every device that's ever\n"
                            "connected is listed here, online or not, so you can set a role even\n"
                            "for one that's offline right now.",
                 font=("Segoe UI", 8), bg=BG, fg=FG_DIM, justify="left").pack()

        if clients:
            for c in clients:
                block = tk.Frame(win, bg=BG)
                block.pack(fill="x", padx=20, pady=(8, 0))

                name_row = tk.Frame(block, bg=BG)
                name_row.pack(fill="x")
                label = c.get("label") or "Unnamed device"
                is_admin = c.get("is_admin", False)
                can_control = c.get("can_control", True)
                online = c.get("online", False)
                device_id = c.get("device_id", "")
                role = "admin" if is_admin else ("performer" if can_control else "view_only")

                remove_btn = tk.Label(name_row, text="✕", font=("Segoe UI", 10), bg=BG, fg=FG_DIM, cursor="hand2")
                remove_btn.bind("<Button-1>", lambda e, d=device_id, lb=label: self._remove_device(d, lb))
                remove_btn.pack(side="right", padx=(6, 0))
                tk.Label(name_row, text=("● " if online else "○ "), bg=BG,
                         fg="#3ecf6e" if online else FG_DIM).pack(side="left")
                tk.Label(name_row, text=label, bg=BG, fg=ACCENT if is_admin else (FG if online else FG_DIM),
                         font=("Segoe UI", 10, "bold" if is_admin else "normal")).pack(side="left")

                role_row = tk.Frame(block, bg=BG)
                role_row.pack(fill="x", pady=(2, 4), padx=(16, 0))
                for role_key, role_text, role_color in (
                    ("admin", "Admin", ACCENT),
                    ("performer", "Performer", "#4a9eff"),
                    ("view_only", "View Only", FG_DIM),
                ):
                    self._make_role_pill(role_row, role_text, role_color, selected=(role == role_key),
                                          on_click=lambda d=device_id, r=role_key: self._set_role(d, r)
                                          ).pack(side="left", padx=(0, 6))
        else:
            tk.Label(win, text="(none yet)", bg=BG, fg=FG_DIM).pack()

        # The pairing phrase is the only way a phone pairs over Wi-Fi: the app
        # broadcasts it and this PC answers (see start_discovery_server in main.py).
        tk.Label(win, text="Pairing phrase", font=("Segoe UI", 11, "bold"), bg=BG, fg=FG).pack(pady=(14, 2))
        tk.Label(win, text="Type this in the app on your phone.\nBoth devices must be on the same Wi-Fi.",
                 font=("Segoe UI", 8), bg=BG, fg=FG_DIM, justify="center").pack()
        phrase_row = tk.Frame(win, bg=BG)
        phrase_row.pack(pady=(6, 0))
        self._phrase_entry = tk.Entry(phrase_row, font=("Consolas", 12), justify="center", width=18,
                                       bg=BG2, fg=FG, insertbackground=FG, relief="flat")
        self._phrase_entry.insert(0, self.get_phrase())
        self._phrase_entry.pack(side="left", padx=(0, 6), ipady=3)
        tk.Button(phrase_row, text="Save", command=self._save_phrase,
                  bg=BG2, fg=FG, activebackground=BG2, activeforeground=FG, relief="flat").pack(side="left")
        self._phrase_status_label = tk.Label(win, text="", font=("Segoe UI", 8), bg=BG, fg=FG)
        self._phrase_status_label.pack()

        # With no LAN address a phone can't find this PC by phrase either — say so.
        if network_error:
            tk.Label(win, text=network_error, wraplength=300, bg=BG, fg="#ff6b6b", justify="left").pack(padx=16, pady=(6, 0))

        btns = tk.Frame(win, bg=BG)
        btns.pack(pady=14)
        tk.Button(btns, text="Refresh", command=self._refresh_status_window,
                  bg=BG2, fg=FG, activebackground=BG2, activeforeground=FG, relief="flat").pack(side="left", padx=6)
        tk.Button(btns, text="Close", command=self._status_win.withdraw,
                  bg=BG2, fg=FG, activebackground=BG2, activeforeground=FG, relief="flat").pack(side="left", padx=6)

        # Size the window to fit what was actually built, capped to the
        # screen so a long device list still fits on-screen without needing
        # the scrollbar approach that caused the oversized-scroll bug.
        win.update_idletasks()
        target_h = min(win.winfo_reqheight(), win.winfo_screenheight() - 80)
        target_w = max(420, win.winfo_reqwidth())
        win.geometry(f"{target_w}x{target_h}")

    @staticmethod
    def _clients_key(clients):
        """Cheap fingerprint of the device list so the auto-refresh timer can
        tell whether anything actually changed (new device, role change,
        online/offline flip) without diffing widgets."""
        return tuple(sorted(
            (c.get("device_id", ""), c.get("label", ""), c.get("is_admin", False),
             c.get("can_control", True), c.get("online", False))
            for c in clients
        ))

    def _screen_key(self, clients, usb, status):
        """Everything in the window that changes on its own — device list, USB
        state, REAPER connection/project, and the wrong-project warning — so
        the auto-refresh redraws only when something actually moved."""
        mismatch = status.get("project_mismatch") or {}
        return (self._clients_key(clients), usb.get("message"), status.get("reaper_connected"),
                status.get("current_project"), mismatch.get("message"))

    def _start_auto_refresh(self):
        if self._auto_refresh_running:
            return
        self._auto_refresh_running = True
        self._auto_refresh_tick()

    def _auto_refresh_tick(self):
        win = self._status_win
        if win is not None and win.winfo_exists() and win.state() != "withdrawn":
            if self._screen_key(self.get_clients(), self.get_usb(), self.get_status()) != self._last_refresh_key:
                self._refresh_status_window()
            self.root.after(2000, self._auto_refresh_tick)
        else:
            # Window closed/hidden: stop polling. _start_auto_refresh restarts
            # this loop the next time the status window is shown.
            self._auto_refresh_running = False

    def _make_role_pill(self, parent, text, color, selected, on_click):
        """One of three mutually-exclusive role buttons drawn by hand (Tk has
        no built-in segmented-control widget). The selected pill is filled
        with its role color; the others sit dim and outlined."""
        if selected:
            lbl = tk.Label(parent, text=f" {text} ", font=("Segoe UI", 9, "bold"),
                            bg=color, fg=BG, cursor="hand2")
        else:
            lbl = tk.Label(parent, text=f" {text} ", font=("Segoe UI", 9), bg=BG2, fg=FG_DIM,
                            cursor="hand2", highlightthickness=1, highlightbackground=BG2,
                            highlightcolor=BG2)
        lbl.bind("<Button-1>", lambda e: on_click())
        return lbl

    def _set_role(self, device_id, role):
        """admin: full access. performer: playback control, no editing.
        view_only: neither. Two backend flags under the hood (is_admin,
        can_control) but presented here as one exclusive choice."""
        self.set_admin(device_id, role == "admin")
        self.set_transport_control(device_id, role in ("admin", "performer"))
        self._refresh_status_window()

    def _choose_sheet_folder(self):
        current = self.get_sheet_folder()
        chosen = filedialog.askdirectory(
            parent=self._status_win, mustexist=True,
            title="Choose the folder that holds your sheet music PDFs",
            initialdir=current if current and os.path.isdir(current) else os.path.expanduser("~"))
        if chosen:   # "" means the dialog was cancelled
            self.set_sheet_folder(os.path.normpath(chosen))
            self._refresh_status_window()

    def _clear_sheet_folder(self):
        self.set_sheet_folder("")
        self._refresh_status_window()

    def _open_local(self):
        webbrowser.open(self.get_local_url())

    def _install_update_clicked(self):
        if self._installing:
            return
        if not messagebox.askyesno(
                "Update Genius SetList Mobile",
                "The app will download the update and restart (about 10 seconds).\n\n"
                "Don't do this while REAPER is playing or a vote is open: phones and the screen overlay will "
                "drop for a moment.\n\nUpdate now?", parent=self._status_win):
            return
        self._installing = True
        self._install_button.config(state="disabled", text="Downloading…")

        def progress(done, total):
            text = f"Downloading… {done * 100 // total}%" if total else f"Downloading… {done // 1048576} MB"
            self.root.after(0, lambda: self._install_label.winfo_exists() and self._install_label.config(text=text, fg=FG))

        def worker():
            result = self.install_update(progress)
            self.root.after(0, lambda: self._on_install_done(result))

        threading.Thread(target=worker, daemon=True).start()

    def _on_install_done(self, result):
        if result.get("ok"):
            if self._install_label.winfo_exists():
                self._install_label.config(text="Installing, the app is restarting…", fg="#3ecf6e")
            return                                   # the installer stops this app and starts the new one
        self._installing = False
        if self._install_button.winfo_exists():
            self._install_button.config(state="normal", text="Update now")
            self._install_label.config(text=result.get("error") or "The update failed.", fg="#ff6b6b")

    def _check_for_updates_clicked(self):
        if self._checking_for_update:
            return
        self._checking_for_update = True
        if self._update_check_button is not None:
            self._update_check_button.config(state="disabled", text="Checking…")
        if self._update_check_status_label is not None:
            self._update_check_status_label.config(text="")

        def worker():
            # check_update() blocks on a network call (up to a few seconds) —
            # run it off the Tk thread so the window doesn't freeze, then
            # hand the result back via root.after (Tk calls must stay on the
            # main thread, same pattern as _show_status).
            result = self.check_update()
            self.root.after(0, lambda: self._on_update_check_done(result))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_done(self, result):
        self._checking_for_update = False
        if result.get("update"):
            # A newer version showed up — rebuild the whole window so the
            # update banner appears (also restores the button/label refs).
            self._refresh_status_window()
            return
        if self._update_check_button is not None:
            self._update_check_button.config(state="normal", text="Check for Updates")
        if self._update_check_status_label is not None:
            if result.get("checked_ok"):
                self._update_check_status_label.config(text="You're up to date", fg="#3ecf6e")
            else:
                self._update_check_status_label.config(text="Couldn't check — no internet?", fg="#ff6b6b")
            self._update_check_status_label.after(3000, lambda: self._update_check_status_label.config(text="") if self._update_check_status_label.winfo_exists() else None)

    def _remove_device(self, device_id, label):
        # A native confirm dialog — this is the one destructive action in
        # this window, so it's worth a beat of friction. If the device
        # reconnects later it just gets recorded fresh again.
        if messagebox.askyesno("Remove device", f'Remove "{label}" from the device list?',
                                parent=self._status_win):
            self.remove_device(device_id)
            self._refresh_status_window()

    def _save_phrase(self):
        entered = self._phrase_entry.get()
        saved = self.set_phrase(entered)
        self._phrase_entry.delete(0, tk.END)
        self._phrase_entry.insert(0, saved)
        if self._phrase_status_label is not None:
            self._phrase_status_label.config(text="Saved", fg="#3ecf6e")
            self._phrase_status_label.after(1500, lambda: self._phrase_status_label.config(text=""))

    def _quit(self, icon=None, item=None):
        self.icon.stop()
        self.root.after(0, self.root.quit)

    def run(self):
        """Blocking — call from the main thread."""
        threading.Thread(target=self.icon.run, daemon=True).start()
        self.root.mainloop()
        self.on_quit()
