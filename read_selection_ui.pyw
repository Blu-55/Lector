"""
Lector - read highlighted text aloud with Edge natural voices (Windows).

Setup (once):
    pip install edge-tts keyboard pyperclip

Run:
    double-click read_selection_ui.pyw   (or: pythonw read_selection_ui.pyw)
    To make a standalone Lector.exe, double-click build_exe.bat

Use:
    Highlight text in any app and press F7 (or your own key). Press it again to stop.
    Press F8 (or the Pause button) to pause / resume.
    Drag the window anywhere. The "-" button shrinks it to a small pill, the arrow brings it back.
"""
import asyncio
import json
import math
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import uuid
from ctypes import byref, c_int, create_unicode_buffer, sizeof, windll

import edge_tts
import keyboard
import pyperclip

# ---------------- Settings ----------------
HOTKEY = "f7"          # read / stop
PAUSE_HOTKEY = "f8"    # pause / resume
VOICES = {
    "Alvaro (Spain)": "es-ES-AlvaroNeural",
    "Elvira (Spain)": "es-ES-ElviraNeural",
    "Jorge (Mexico)": "es-MX-JorgeNeural",
    "Dalia (Mexico)": "es-MX-DaliaNeural",
    "Ryan (UK English)": "en-GB-RyanNeural",
    "Sonia (UK English)": "en-GB-SoniaNeural",
}
DEFAULT_VOICE = "Alvaro (Spain)"
TIMEOUT_SECONDS = 20   # give up if one part takes longer than this
# ------------------------------------------

# ---------------- Look ----------------
FONT = "Segoe UI"
BG = "#0f111a"
SURFACE = "#1a1d2b"
SURFACE_HI = "#232739"
BORDER = "#2a2e44"
TRACK = "#272b3d"
TEXT = "#e9ebf2"
MUTED = "#8a90a3"
DIM = "#5d6377"
A1, A_MID, A2 = "#8b5cf6", "#6d7cf5", "#22d3ee"
ACCENT_TEXT = "#a78bfa"

GRAY, YELLOW, GREEN, RED = "#6b7280", "#fbbf24", "#34d399", "#f87171"
MODES = {GRAY: "idle", YELLOW: "busy", GREEN: "reading", RED: "error"}

CARD_W = 330
PAD = 18
INNER_W = CARD_W - 2 - 2 * PAD
# --------------------------------------

if getattr(sys, "frozen", False):          # running as Lector.exe: keep settings in %APPDATA%
    _cfg_dir = os.path.join(os.environ.get("APPDATA") or os.path.dirname(sys.executable), "Lector")
    try:
        os.makedirs(_cfg_dir, exist_ok=True)
    except Exception:
        pass
else:
    _cfg_dir = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_cfg_dir, "read_selection_settings.json")
DEFAULT_KEYS = {"hotkey": HOTKEY, "pause_hotkey": PAUSE_HOTKEY}
settings = {"rate": 0, "volume": 100, "voice": VOICES[DEFAULT_VOICE],
            "hotkey": HOTKEY, "pause_hotkey": PAUSE_HOTKEY, "mini": False}
try:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        _saved = json.load(f)
    for _k in settings:
        if _k in _saved:
            settings[_k] = _saved[_k]
except Exception:
    pass
if settings["voice"] not in VOICES.values():
    settings["voice"] = VOICES[DEFAULT_VOICE]
try:
    settings["rate"] = max(-50, min(100, int(settings["rate"])))
except Exception:
    settings["rate"] = 0
try:
    settings["volume"] = max(0, min(100, int(settings["volume"])))
except Exception:
    settings["volume"] = 100
settings["mini"] = bool(settings["mini"])


def save_settings():
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(settings, f)
    except Exception:
        pass


state = {"active": False, "cancel": None, "paused": False, "last": None}
ui_queue = queue.Queue()
tmpdir = tempfile.mkdtemp(prefix="read_sel_")


# ---------- Windows audio (built in, no extra install) ----------
def mci(command):
    buf = create_unicode_buffer(255)
    windll.winmm.mciSendStringW(command, buf, 254, 0)
    return buf.value


def apply_volume(alias):
    mci(f"setaudio {alias} volume to {int(settings['volume']) * 10}")


def play_file(path, cancel):
    alias = "c" + uuid.uuid4().hex[:8]
    mci(f'open "{path}" type mpegvideo alias {alias}')
    volume = settings["volume"]
    apply_volume(alias)
    mci(f"play {alias}")
    time.sleep(0.1)
    paused = False
    while not cancel.is_set():
        if settings["volume"] != volume:      # volume slider moved while playing
            volume = settings["volume"]
            apply_volume(alias)
        if state["paused"] != paused:         # pause / resume pressed
            paused = state["paused"]
            mci(f"{'pause' if paused else 'resume'} {alias}")
        if mci(f"status {alias} mode") not in ("playing", "paused"):
            break
        time.sleep(0.05)
    mci(f"stop {alias}")
    mci(f"close {alias}")


# ---------- Text and speech ----------
def get_selection():
    old = pyperclip.paste()
    pyperclip.copy("")
    keyboard.send("ctrl+c")
    time.sleep(0.2)
    text = pyperclip.paste()
    pyperclip.copy(old)  # put your clipboard back
    return text.strip()


def split_text(text):
    """Short first part so speech starts fast, longer parts after that."""
    text = re.sub(r"[ \t]+", " ", text)
    sentences = [s.strip() for s in re.split(r"(?<=[.!?…])\s+|\n+", text) if s.strip()]
    chunks, cur = [], ""
    for s in sentences:
        limit = 220 if not chunks else 500
        if cur and len(cur) + 1 + len(s) > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        chunks.append(cur)
    return chunks


async def synthesize(text, path):
    rate = f"{settings['rate']:+d}%"
    await edge_tts.Communicate(text, settings["voice"], rate=rate).save(path)


def set_status(text, color, progress=None):
    ui_queue.put((text, color, progress))


# ---------- Reading job ----------
def job_status(text, color, progress=None):
    """Status while reading: shows 'Paused' instead if the user paused."""
    state["last"] = (text, color, progress)
    if state["paused"]:
        set_status("Paused", YELLOW, progress)
    else:
        set_status(text, color, progress)


def end_status(text, color, progress=None):
    """Final status (done / error / nothing selected) - always clears pause."""
    state["paused"] = False
    set_status(text, color, progress)


def reading_job(cancel):
    try:
        job_status("Getting text...", YELLOW, 0)
        text = get_selection()
        if cancel.is_set():
            return
        if not text:
            end_status("No text selected", GRAY, 0)
            return

        chunks = split_text(text)
        total = len(chunks)
        ready = queue.Queue()

        def producer():
            loop = asyncio.new_event_loop()
            for chunk in chunks:
                if cancel.is_set():
                    return
                path = os.path.join(tmpdir, uuid.uuid4().hex + ".mp3")
                try:
                    loop.run_until_complete(
                        asyncio.wait_for(synthesize(chunk, path), TIMEOUT_SECONDS)
                    )
                except asyncio.TimeoutError:
                    ready.put(("error", "Timed out - check your internet"))
                    return
                except Exception as e:
                    ready.put(("error", str(e) or type(e).__name__))
                    return
                ready.put(("file", path))
            ready.put(("end", None))

        threading.Thread(target=producer, daemon=True).start()

        played = 0
        waiting_since = time.time()
        job_status("Preparing voice...", YELLOW, 0)
        while not cancel.is_set():
            try:
                kind, value = ready.get(timeout=0.2)
            except queue.Empty:
                waited = time.time() - waiting_since
                if waited > 8 and not state["paused"]:
                    label = "Slow connection?"
                else:
                    label = "Loading next part..." if played else "Preparing voice..."
                job_status(label, YELLOW, played / total * 100)
                continue

            if kind == "error":
                state["active"] = False
                end_status("Error: " + value[:70], RED, played / total * 100)
                return
            if kind == "end":
                end_status("Done", GRAY, 100)
                return

            job_status(f"Reading {played + 1} of {total}", GREEN, played / total * 100)
            play_file(value, cancel)
            try:
                os.remove(value)
            except OSError:
                pass
            played += 1
            waiting_since = time.time()
    except Exception as e:
        end_status("Error: " + (str(e) or type(e).__name__)[:70], RED, 0)
    finally:
        if state["cancel"] is cancel:
            state["active"] = False
            state["paused"] = False


def toggle_pause():
    """Pause / resume the current reading. Safe to call from the hotkey thread."""
    if not state["active"]:
        return
    state["paused"] = not state["paused"]
    if state["paused"]:
        set_status("Paused", YELLOW, None)
    elif state["last"]:
        set_status(*state["last"])
    else:
        set_status("Resuming...", YELLOW, None)


def on_hotkey():
    if state["active"]:
        state["cancel"].set()
        state["active"] = False
        state["paused"] = False
        set_status("Stopped", GRAY, None)
        return
    cancel = threading.Event()
    state["cancel"] = cancel
    state["active"] = True
    state["paused"] = False
    state["last"] = None
    threading.Thread(target=reading_job, args=(cancel,), daemon=True).start()


HANDLERS = {"hotkey": on_hotkey, "pause_hotkey": toggle_pause}
hotkey_handles = {}
hotkey_labels = {}
change_btns = {}


def change_hotkey(which):
    if which == "hotkey" and state["active"]:
        state["cancel"].set()
        state["active"] = False
        state["paused"] = False
    for b in change_btns.values():
        b.set_enabled(False)
    set_status("Press new key (Esc cancels)...", YELLOW, None)

    def capture():
        try:
            keyboard.remove_hotkey(hotkey_handles[which])
        except Exception:
            pass
        old = settings[which]
        other = settings["pause_hotkey" if which == "hotkey" else "hotkey"]
        new, msg = old, None
        try:
            pressed = keyboard.read_hotkey(suppress=False)
            if pressed == other:
                msg = f"{other.upper()} is already used"
            elif pressed and pressed != "esc":
                new = pressed
        except Exception:
            pass
        try:
            hotkey_handles[which] = keyboard.add_hotkey(new, HANDLERS[which])
            settings[which] = new
            save_settings()
            msg = msg or f"Hotkey set to {new.upper()}"
        except Exception:
            hotkey_handles[which] = keyboard.add_hotkey(old, HANDLERS[which])
            msg = f"That key did not work, kept {old.upper()}"

        def finish():
            hotkey_labels[which].config(text=settings[which].upper())
            for b in change_btns.values():
                b.set_enabled(True)

        ui_queue.put(finish)
        set_status(msg, GRAY, None)

    threading.Thread(target=capture, daemon=True).start()


# =====================================================================
#                              UI WIDGETS
# =====================================================================
def _rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def mix(c1, c2, t):
    a, b = _rgb(c1), _rgb(c2)
    t = max(0.0, min(1.0, t))
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def grad(t):
    """violet -> blue -> cyan, same accent as the browser extension"""
    return mix(A1, A_MID, t / 0.55) if t < 0.55 else mix(A_MID, A2, (t - 0.55) / 0.45)


def round_rect(c, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def gradient_pill(c, x1, x2, cy, th, post=None):
    """A rounded bar filled with the accent gradient."""
    def col(t):
        return post(grad(t)) if post else grad(t)
    r = th / 2
    if x2 - x1 < th:
        x2 = x1 + th
    c.create_oval(x1, cy - r, x1 + th, cy + r, fill=col(0), outline="")
    c.create_oval(x2 - th, cy - r, x2, cy + r, fill=col(1), outline="")
    xa, xb = x1 + r, x2 - r
    n = max(1, int((xb - xa) / 2))
    for i in range(n):
        xs = xa + (xb - xa) * i / n
        xe = xa + (xb - xa) * (i + 1) / n + 1
        c.create_rectangle(xs, cy - r, xe, cy + r, fill=col(i / n), outline="")


def gradient_circle(c, cx, cy, r, post=None):
    """A round disc filled with the accent gradient (built from 1px strips)."""
    n = int(2 * r)
    for i in range(n):
        dx = i + 0.5 - r
        h = math.sqrt(max(0.0, r * r - dx * dx))
        col = grad(i / max(1, n - 1))
        c.create_rectangle(cx - r + i, cy - h, cx - r + i + 1.5, cy + h,
                           fill=post(col) if post else col, outline="")


def shorten(text, n):
    return text if len(text) <= n else text[:n - 1].rstrip() + "\u2026"


class GradientBar(tk.Canvas):
    """Thin progress bar that glides toward its target value."""
    H = 6

    def __init__(self, master, width):
        super().__init__(master, width=width, height=self.H, bg=BG, highlightthickness=0)
        self.w = width
        self.target = 0.0
        self.cur = 0.0
        self._drawn = None
        self.draw()

    def set(self, value):
        self.target = max(0.0, min(100.0, float(value)))

    def step(self):
        if abs(self.target - self.cur) < 0.05:
            self.cur = self.target
        else:
            self.cur += (self.target - self.cur) * 0.3
        if self._drawn != round(self.cur, 1):
            self.draw()

    def draw(self):
        self._drawn = round(self.cur, 1)
        self.delete("all")
        r = self.H / 2
        self.create_line(r, r, self.w - r, r, width=self.H, capstyle="round", fill=TRACK)
        fill_w = self.w * self.cur / 100
        if fill_w > 0.5:
            gradient_pill(self, 0, fill_w, r, self.H)


class Slider(tk.Canvas):
    """Custom slider: gradient fill and a round white thumb."""
    EDGE = 12

    def __init__(self, master, width, lo, hi, step, value, command, release=None):
        super().__init__(master, width=width, height=26, bg=BG,
                         highlightthickness=0, cursor="hand2")
        self.w, self.lo, self.hi, self.step = width, lo, hi, step
        self.value = value
        self.command, self.release = command, release
        self.hover = self.dragging = False
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._move)
        self.bind("<ButtonRelease-1>", self._up)
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<MouseWheel>", self._wheel)
        self.redraw()

    def _hover(self, on):
        self.hover = on
        self.redraw()

    def _value_at(self, x):
        frac = (x - self.EDGE) / max(1, self.w - 2 * self.EDGE)
        frac = max(0.0, min(1.0, frac))
        v = self.lo + round(frac * (self.hi - self.lo) / self.step) * self.step
        return max(self.lo, min(self.hi, v))

    def _set(self, v):
        if v != self.value:
            self.value = v
            self.redraw()
            self.command(v)

    def _press(self, e):
        self.dragging = True
        self._set(self._value_at(e.x))
        self.redraw()

    def _move(self, e):
        if self.dragging:
            self._set(self._value_at(e.x))

    def _up(self, e):
        self.dragging = False
        self.redraw()
        if self.release:
            self.release()

    def _wheel(self, e):
        self._set(max(self.lo, min(self.hi, self.value + (self.step if e.delta > 0 else -self.step))))
        if self.release:
            self.release()

    def redraw(self):
        self.delete("all")
        cy, th = 13, 5
        x1, x2 = self.EDGE, self.w - self.EDGE
        self.create_line(x1, cy, x2, cy, width=th, capstyle="round", fill=TRACK)
        frac = (self.value - self.lo) / (self.hi - self.lo)
        tx = x1 + frac * (x2 - x1)
        gradient_pill(self, x1 - th / 2, tx, cy, th)
        active = self.hover or self.dragging
        ring = 14 if active else 11
        self.create_oval(tx - ring, cy - ring, tx + ring, cy + ring,
                         fill="#3b2f6e" if active else "#2b2350", outline="")
        self.create_oval(tx - 8, cy - 8, tx + 8, cy + 8, fill="#ffffff", outline="")


_open_dropdown = []


def close_dropdown():
    for d in list(_open_dropdown):
        d.close()


class Dropdown(tk.Canvas):
    """Dark select box with a popup list."""
    H = 38

    def __init__(self, master, width, options, value, command):
        super().__init__(master, width=width, height=self.H, bg=BG,
                         highlightthickness=0, cursor="hand2")
        self.w, self.options, self.value, self.command = width, options, value, command
        self.hover = False
        self.popup = None
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Button-1>", self.toggle)
        self.redraw()

    def _hover(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        lit = self.hover or self.popup is not None
        round_rect(self, 1, 1, self.w - 1, self.H - 1, 10,
                   fill=SURFACE_HI if lit else SURFACE, outline=A1 if lit else BORDER)
        self.create_text(14, self.H / 2, text=self.value, anchor="w", fill=TEXT, font=(FONT, 10))
        cx, cy = self.w - 18, self.H / 2
        d = -2 if self.popup else 2
        self.create_line(cx - 4, cy - d, cx, cy + d, cx + 4, cy - d, fill=MUTED,
                         width=2, capstyle="round", joinstyle="round")

    def toggle(self, event=None):
        if self.popup is not None:
            self.close()
            return
        close_dropdown()
        pop = tk.Toplevel(self.winfo_toplevel())
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.configure(bg=BORDER)
        body = tk.Frame(pop, bg=SURFACE)
        body.pack(padx=1, pady=1, fill="both", expand=True)
        for name in self.options:
            selected = name == self.value
            lab = tk.Label(body, text=name, bg=SURFACE, anchor="w", padx=14, pady=7,
                           fg=ACCENT_TEXT if selected else TEXT, cursor="hand2",
                           font=(FONT, 10, "bold" if selected else "normal"))
            lab.pack(fill="x")
            lab.bind("<Enter>", lambda e, w=lab: w.config(bg=SURFACE_HI))
            lab.bind("<Leave>", lambda e, w=lab: w.config(bg=SURFACE))
            lab.bind("<Button-1>", lambda e, n=name: self._choose(n))
        pop.update_idletasks()
        h = pop.winfo_reqheight()
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.H + 4
        if y + h > self.winfo_screenheight() - 48:      # not enough room below -> open above
            y = self.winfo_rooty() - h - 4
        pop.geometry(f"{self.w}x{h}+{x}+{y}")
        pop.bind("<Escape>", lambda e: self.close())
        pop.bind("<FocusOut>", lambda e: pop.after(120, self._maybe_close))
        pop.focus_force()
        self.popup = pop
        _open_dropdown.append(self)
        self.redraw()

    def _maybe_close(self):
        pop = self.popup
        if pop is not None:
            try:
                if pop.focus_displayof() is None:
                    self.close()
            except Exception:
                self.close()

    def _choose(self, name):
        self.value = name
        self.close()
        self.command(name)

    def close(self):
        if self.popup is not None:
            try:
                self.popup.destroy()
            except Exception:
                pass
            self.popup = None
        if self in _open_dropdown:
            _open_dropdown.remove(self)
        self.redraw()


class IconButton(tk.Canvas):
    """Small rounded square button with a drawn glyph (min / close / expand)."""

    def __init__(self, master, kind, command, hover_bg=None):
        super().__init__(master, width=26, height=26, bg=master["bg"],
                         highlightthickness=0, cursor="hand2")
        self.kind, self.command = kind, command
        self.hover_bg = hover_bg or mix(SURFACE, A1, 0.35)
        self.hover = False
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Button-1>", lambda e: self.command())
        self.redraw()

    def _hover(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        round_rect(self, 1, 1, 25, 25, 8, fill=self.hover_bg if self.hover else SURFACE,
                   outline=BORDER)
        fg = TEXT if self.hover else MUTED
        kw = dict(fill=fg, width=2, capstyle="round", joinstyle="round")
        if self.kind == "min":
            self.create_line(8, 13, 18, 13, **kw)
        elif self.kind == "close":
            self.create_line(9, 9, 17, 17, **kw)
            self.create_line(17, 9, 9, 17, **kw)
        elif self.kind == "expand":
            self.create_line(14, 8, 18, 8, 18, 12, **kw)
            self.create_line(12, 18, 8, 18, 8, 14, **kw)
            self.create_line(18, 8, 13, 13, **kw)
            self.create_line(8, 18, 13, 13, **kw)


class FlatButton(tk.Label):
    def __init__(self, master, text, command):
        super().__init__(master, text=text, bg=SURFACE, fg=TEXT, font=(FONT, 9, "bold"),
                         padx=12, pady=3, cursor="hand2",
                         highlightthickness=1, highlightbackground=BORDER)
        self.command = command
        self.enabled = True
        self.bind("<Enter>", lambda e: self.enabled and self.config(bg=SURFACE_HI))
        self.bind("<Leave>", lambda e: self.config(bg=SURFACE))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())

    def set_enabled(self, enabled):
        self.enabled = enabled
        self.config(fg=TEXT if enabled else DIM, bg=SURFACE,
                    cursor="hand2" if enabled else "arrow")


def _paint(enabled, hover):
    """(colour post-processor, icon colour) for the pause buttons."""
    if not enabled:
        return (lambda c: mix(SURFACE, c, 0.28)), DIM
    if hover:
        return (lambda c: mix(c, "#ffffff", 0.14)), "#ffffff"
    return None, "#ffffff"


def _draw_pause_icon(c, ix, cy, paused, fg):
    if paused:
        c.create_polygon(ix - 4, cy - 6, ix - 4, cy + 6, ix + 6, cy, fill=fg, outline="")
    else:
        c.create_rectangle(ix - 5, cy - 6, ix - 1, cy + 6, fill=fg, outline="")
        c.create_rectangle(ix + 2, cy - 6, ix + 6, cy + 6, fill=fg, outline="")


class PauseButton(tk.Canvas):
    """Wide gradient Pause / Resume button."""
    H = 38

    def __init__(self, master, width, command):
        super().__init__(master, width=width, height=self.H, bg=BG, highlightthickness=0)
        self.w, self.command = width, command
        self.paused = self.enabled = self.hover = False
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())
        self.redraw()

    def set(self, paused, enabled):
        if (paused, enabled) != (self.paused, self.enabled):
            self.paused, self.enabled = paused, enabled
            self.config(cursor="hand2" if enabled else "arrow")
            self.redraw()

    def _hover(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        post, fg = _paint(self.enabled, self.hover)
        gradient_pill(self, 0, self.w, self.H / 2, self.H, post)
        label = "Resume" if self.paused else "Pause"
        cx, cy = self.w / 2, self.H / 2
        _draw_pause_icon(self, cx - len(label) * 3.9 - 12, cy, self.paused, fg)
        self.create_text(cx + 10, cy, text=label, fill=fg, font=(FONT, 10, "bold"))


class RoundPlay(tk.Canvas):
    """Small round pause / resume button for the minimized pill."""
    S = 36

    def __init__(self, master, command):
        super().__init__(master, width=self.S, height=self.S, bg=master["bg"],
                         highlightthickness=0)
        self.command = command
        self.paused = self.enabled = self.hover = False
        self.bind("<Enter>", lambda e: self._hover(True))
        self.bind("<Leave>", lambda e: self._hover(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())
        self.redraw()

    def set(self, paused, enabled):
        if (paused, enabled) != (self.paused, self.enabled):
            self.paused, self.enabled = paused, enabled
            self.config(cursor="hand2" if enabled else "arrow")
            self.redraw()

    def _hover(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        post, fg = _paint(self.enabled, self.hover)
        gradient_circle(self, self.S / 2, self.S / 2, self.S / 2 - 1, post)
        _draw_pause_icon(self, self.S / 2 - 0.5, self.S / 2, self.paused, fg)


class Equalizer(tk.Canvas):
    W, H = 24, 20

    def __init__(self, master):
        super().__init__(master, width=self.W, height=self.H, bg=master["bg"],
                         highlightthickness=0)

    def draw(self, mode, color, t):
        self.delete("all")
        for i in range(4):
            if mode == "reading":
                h = 4 + 14 * (0.5 + 0.5 * math.sin(t * 7 + i * 1.4))
            elif mode == "busy":
                h = 4 + 7 * (0.5 + 0.5 * math.sin(t * 3 + i * 1.0))
            else:
                h = 4
            if mode == "error":
                col = RED
            elif mode in ("idle", "paused"):
                col = mix(BG, grad(i / 3), 0.5)
            else:
                col = grad(i / 3)
            x, cy = 3 + i * 6, self.H / 2
            self.create_line(x, cy - h / 2 + 1, x, cy + h / 2 - 1, width=3,
                             capstyle="round", fill=col)


class Dot(tk.Canvas):
    def __init__(self, master):
        super().__init__(master, width=18, height=18, bg=master["bg"], highlightthickness=0)

    def draw(self, mode, color, t):
        self.delete("all")
        glow = 6.5 + (1.6 * math.sin(t * 5) if mode == "reading" else 0)
        self.create_oval(9 - glow, 9 - glow, 9 + glow, 9 + glow,
                         fill=mix(BG, color, 0.28), outline="")
        self.create_oval(5, 5, 13, 13, fill=color, outline="")


# =====================================================================
#                              WINDOW
# =====================================================================
root = tk.Tk()
root.title("Lector")
root.configure(bg=BG)
root.overrideredirect(True)
root.attributes("-topmost", True)

outer = tk.Frame(root, bg=BG, highlightthickness=1,
                 highlightbackground=BORDER, highlightcolor=BORDER)
outer.pack(fill="both", expand=True)
card = tk.Frame(outer, bg=BG)
pill = tk.Frame(outer, bg=BG)

ui = {"mode": "idle", "color": GRAY, "note": False}


# ---------- expanded card ----------
titlebar = tk.Frame(card, bg=BG)
titlebar.pack(fill="x", padx=PAD, pady=(16, 10))
eq_main = Equalizer(titlebar)
eq_main.pack(side="left")
dot_main = Dot(titlebar)
dot_main.pack(side="left", padx=(6, 0))
status_label = tk.Label(titlebar, text=f"Ready - press {settings['hotkey'].upper()}",
                        bg=BG, fg=TEXT, font=(FONT, 10, "bold"), anchor="w", width=19)
status_label.pack(side="left", padx=(6, 0))
close_btn = IconButton(titlebar, "close", lambda: on_close(),
                       hover_bg=mix(SURFACE, "#f87171", 0.3))
close_btn.pack(side="right")
min_btn = IconButton(titlebar, "min", lambda: set_mini(True))
min_btn.pack(side="right", padx=(0, 6))

progress = GradientBar(card, INNER_W)
progress.pack(padx=PAD, pady=(0, 14))

pause_btn = PauseButton(card, INNER_W, lambda: toggle_pause())
pause_btn.pack(padx=PAD, pady=(0, 16))

note_label = tk.Label(card, text="", bg=BG, fg=MUTED, font=(FONT, 8), anchor="w",
                      justify="left", wraplength=INNER_W)


def make_row(parent, title):
    row = tk.Frame(parent, bg=BG)
    row.pack(fill="x", padx=PAD)
    tk.Label(row, text=title, bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack(side="left")
    value = tk.Label(row, bg=BG, fg=TEXT, font=(FONT, 9, "bold"))
    value.pack(side="right")
    return row, value


def on_speed(v):
    settings["rate"] = v
    speed_val.config(text=f"{1 + v / 100:.1f}x")


def on_volume(v):
    settings["volume"] = v
    volume_val.config(text="Muted" if v == 0 else f"{v}%")


speed_row, speed_val = make_row(card, "SPEED")
speed = Slider(card, INNER_W, -50, 100, 10, settings["rate"], on_speed, save_settings)
speed.pack(padx=PAD, pady=(6, 12))
on_speed(settings["rate"])

volume_row, volume_val = make_row(card, "VOLUME")
volume = Slider(card, INNER_W, 0, 100, 5, settings["volume"], on_volume, save_settings)
volume.pack(padx=PAD, pady=(6, 14))
on_volume(settings["volume"])

voice_row = tk.Frame(card, bg=BG)
voice_row.pack(fill="x", padx=PAD, pady=(0, 7))
tk.Label(voice_row, text="VOICE", bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack(side="left")


def on_voice(name):
    settings["voice"] = VOICES[name]
    save_settings()


voice_box = Dropdown(card, INNER_W, list(VOICES),
                     next(n for n, v in VOICES.items() if v == settings["voice"]), on_voice)
voice_box.pack(padx=PAD)

tk.Frame(card, bg=BORDER, height=1).pack(fill="x", padx=PAD, pady=(18, 12))

def make_hotkey_row(title, which, last):
    row = tk.Frame(card, bg=BG)
    row.pack(fill="x", padx=PAD, pady=(0, 16 if last else 8))
    tk.Label(row, text=title, bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack(side="left")
    btn = FlatButton(row, "Change", lambda: change_hotkey(which))
    btn.pack(side="right")
    label = tk.Label(row, text=settings[which].upper(), bg=SURFACE, fg=TEXT,
                     font=(FONT, 9, "bold"), padx=10, pady=3,
                     highlightthickness=1, highlightbackground=BORDER)
    label.pack(side="right", padx=(0, 8))
    change_btns[which], hotkey_labels[which] = btn, label


make_hotkey_row("READ / STOP", "hotkey", False)
make_hotkey_row("PAUSE / RESUME", "pause_hotkey", True)


# ---------- minimized pill ----------
pill_inner = tk.Frame(pill, bg=BG)
pill_inner.pack(padx=14, pady=10)
eq_pill = Equalizer(pill_inner)
eq_pill.pack(side="left")
dot_pill = Dot(pill_inner)
dot_pill.pack(side="left", padx=(6, 0))
pill_label = tk.Label(pill_inner, text="Ready", bg=BG, fg=TEXT, font=(FONT, 10, "bold"),
                      anchor="w", width=12)
pill_label.pack(side="left", padx=(6, 8))
pill_play = RoundPlay(pill_inner, lambda: toggle_pause())
pill_play.pack(side="left", padx=(0, 8))
expand_btn = IconButton(pill_inner, "expand", lambda: set_mini(False))
expand_btn.pack(side="left")

card.pack(fill="both", expand=True)


# ---------- window behaviour ----------
drag = {"dx": 0, "dy": 0}


def drag_start(e):
    close_dropdown()
    drag["dx"] = e.x_root - root.winfo_x()
    drag["dy"] = e.y_root - root.winfo_y()


def drag_move(e):
    root.geometry(f"+{e.x_root - drag['dx']}+{e.y_root - drag['dy']}")


for _w in (outer, card, titlebar, status_label, eq_main, dot_main,
           pill, pill_inner, eq_pill, dot_pill, pill_label):
    _w.bind("<Button-1>", drag_start)
    _w.bind("<B1-Motion>", drag_move)

root.bind("<Button-1>", lambda e: None if isinstance(e.widget, Dropdown) else close_dropdown(),
          add="+")


def fit():
    """Resize to the content, keeping the bottom-right corner where it was."""
    root.update_idletasks()
    nw = outer.winfo_reqwidth() if settings["mini"] else CARD_W
    nh = outer.winfo_reqheight()
    ow, oh = root.winfo_width(), root.winfo_height()
    x = root.winfo_x() + ow - nw
    y = root.winfo_y() + oh - nh
    root.geometry(f"{nw}x{nh}+{x}+{y}")


def set_mini(on, save=True):
    close_dropdown()
    settings["mini"] = on
    if on:
        card.pack_forget()
        pill.pack(fill="both", expand=True)
    else:
        pill.pack_forget()
        card.pack(fill="both", expand=True)
    if save:
        save_settings()
    fit()


def show_note(text):
    want = bool(text) and not settings["mini"]
    if want:
        note_label.config(text=text)
    if want != ui["note"]:
        if want:
            note_label.pack(fill="x", padx=PAD, pady=(0, 12), before=speed_row)
        else:
            note_label.pack_forget()
        ui["note"] = want
        fit()


def round_corners():
    """Windows 11: smooth rounded window corners (silently ignored elsewhere)."""
    try:
        hwnd = windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        pref = c_int(2)   # DWMWCP_ROUND
        windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, byref(pref), sizeof(pref))
    except Exception:
        pass


def tick():
    t = time.time()
    mode, color = ui["mode"], ui["color"]
    for widget in (eq_main, eq_pill, dot_main, dot_pill):
        widget.draw(mode, color, t)
    progress.step()
    root.after(40, tick)


SHORT = 22


def poll_ui():
    try:
        while True:
            item = ui_queue.get_nowait()
            if callable(item):
                item()
                continue
            text, color, value = item
            ui["mode"] = "paused" if text == "Paused" else MODES.get(color, "idle")
            ui["color"] = color
            status_label.config(text=shorten(text, SHORT))
            pill_label.config(text=shorten(text, 14))
            show_note(text if len(text) > SHORT else "")
            if value is not None:
                progress.set(value)
    except queue.Empty:
        pass
    pause_btn.set(state["paused"], state["active"])
    pill_play.set(state["paused"], state["active"])
    root.after(100, poll_ui)


def on_close():
    close_dropdown()
    if state["cancel"] is not None:
        state["cancel"].set()
    keyboard.unhook_all()
    shutil.rmtree(tmpdir, ignore_errors=True)
    root.destroy()


root.protocol("WM_DELETE_WINDOW", on_close)

# start in the bottom-right corner, sized to fit
root.update_idletasks()
_h = outer.winfo_reqheight()
root.geometry(f"{CARD_W}x{_h}+{root.winfo_screenwidth() - CARD_W - 20}"
              f"+{root.winfo_screenheight() - _h - 80}")
root.update()
round_corners()
if settings["mini"]:
    set_mini(True, save=False)

for _name in ("hotkey", "pause_hotkey"):
    try:
        hotkey_handles[_name] = keyboard.add_hotkey(settings[_name], HANDLERS[_name])
    except Exception:
        settings[_name] = DEFAULT_KEYS[_name]
        hotkey_handles[_name] = keyboard.add_hotkey(DEFAULT_KEYS[_name], HANDLERS[_name])
tick()
poll_ui()
root.mainloop()
