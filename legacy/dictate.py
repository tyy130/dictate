#!/usr/bin/env python3
# ===============================================
#   _____ _   ___ _____ ___ ___ ___  _____   __
#  |_   _/_\ / __|_   _|_ _/ __|   \| __\ \ / /
#    | |/ _ \ (__  | |  | | (__| |) | _| \ V /
#    |_/_/ \_\___| |_| |___\___|___/|___| \_/
#                                     v0.03.0-a
# ===============================================
# Dictate — Voice-to-Text Desktop App
# System tray app: hold hotkey to record, release to transcribe & type at cursor.
# New in v0.03: live transcription overlay while recording. The overlay uses
# LocalAgreement streaming: text that two consecutive decoding passes agree on
# is committed (deterministic advance); the unstable tail keeps re-decoding and
# visibly corrects itself as more audio arrives.

import sys
import os
import re
import json
import time
import shutil
import threading
import traceback
import subprocess
import signal
from collections import deque

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from pynput import keyboard

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("AppIndicator3", "0.1")
gi.require_version("Notify", "0.7")
from gi.repository import Gtk, Gdk, AppIndicator3, GLib, Notify, Pango

APP_ID   = "com.tacticdev.dictate"
APP_NAME = "Dictate"
SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")
LOG_FILE    = os.path.join(SCRIPT_DIR, "dictate.log")
SPACE_HELPER = os.path.join(SCRIPT_DIR, "space_hotkey_helper.py")

ICON_IDLE       = os.path.join(SCRIPT_DIR, "icons", "mic-idle.svg")
ICON_LISTENING  = os.path.join(SCRIPT_DIR, "icons", "mic-listening.svg")
ICON_RECORDING  = os.path.join(SCRIPT_DIR, "icons", "mic-recording.svg")
ICON_PROCESSING = os.path.join(SCRIPT_DIR, "icons", "mic-processing.svg")

SAMPLE_RATE = 16000
CHANNELS    = 1
DTYPE       = np.float32
STREAM_IDLE_CLOSE_SECONDS = 90  # close the mic stream after this long between dictations

# Live streaming decode
LIVE_MIN_AUDIO_SECONDS = 0.4   # don't decode until we have this much audio
LIVE_IDLE_SLEEP        = 0.12  # pause between live decode passes
LIVE_WINDOW_SECONDS    = 7.0   # trim committed audio once the window exceeds this
LIVE_WINDOW_KEEP_SECONDS = 4.0 # audio kept in the window after a trim

DEFAULT_CONFIG = {
    "model":               "base",
    "live_model":          "tiny.en",  # fast model for live preview; final pass uses "model"
    "hotkey":              "space",
    "audio_feedback":      True,
    "spoken_punctuation":  True,
    "strip_fillers":       True,   # only strips pure disfluencies (um/uh/er/ah/hmm)
    "language":            "en",
    "live_overlay":        True,
    "live_typing":         True,   # type committed words at the cursor while speaking
    "llm_cleanup":         True,   # needs an API key (env OPENROUTER_API_KEY or "openrouter_api_key" here)
    "openrouter_api_key":  "",
    "llm_model":           "meta-llama/llama-3.3-70b-instruct:free",
}

# Cloud LLM pass that fixes intent-level transcription errors
# ("whats up" -> "WhatsApp") via OpenRouter. All models free — a paid model
# anywhere in the fallback chain makes OpenRouter 402 on a $0-balance account.
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
LLM_DEADLINE_SECONDS = 8.0   # hard wall-clock cap; past this we type the raw transcript
LLM_FALLBACK_MODELS = [
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
]
LLM_SYSTEM_PROMPT = (
    "You correct errors in voice-dictation transcripts. The user spoke aloud; "
    "a speech recognizer transcribed it, sometimes mishearing words. Fix only "
    "what the speaker plainly intended: misheard words and phrases (e.g. "
    "\"whats up\" -> \"WhatsApp\" when the context is about the app), product "
    "and proper-noun spelling/casing (iPhone, YouTube, GitHub), homophones, "
    "and obvious punctuation slips. Preserve the speaker's wording, tone, and "
    "sentence structure exactly - never rephrase, summarize, expand, or add "
    "content. If the transcript is already correct, return it unchanged. "
    "Reply with ONLY the corrected text - no quotes, no commentary."
)

HOTKEY_PRESETS = ["space", "f9", "ctrl+space", "ctrl+shift+space"]

# Spoken-punctuation map — longer phrases before shorter ones
SPOKEN_PUNCT = [
    (r"\bnew paragraph\b",           "\n\n"),
    (r"\bnew line\b",                "\n"),
    (r"\bopen paren(?:thesis|theses)?\b",   "__OPEN_PAREN__"),
    (r"\bclose paren(?:thesis|theses)?\b",  "__CLOSE_PAREN__"),
    (r"\b(?:end|and) paren(?:thesis|theses)?\b", "__CLOSE_PAREN__"),
    (r"\bparen(?:thesis|theses)?\b",             "__OPEN_PAREN__"),
    (r"\bopen quote\b",              "__OPEN_QUOTE__"),
    (r"\bclose quote\b",             "__CLOSE_QUOTE__"),
    (r"\b(?:end|and) quote\b",       "__CLOSE_QUOTE__"),
    (r"\bquote\b",                   "__OPEN_QUOTE__"),
    (r"\bexclamation(?: point| mark)?\b", "!"),
    (r"\bquestion mark\b",           "?"),
    (r"\bsemicolon\b",               ";"),
    (r"\bellipsis\b",                "..."),
    (r"\bcolon\b",                   ":"),
    (r"\bfull stop\b",               "."),
    (r"\bperiod\b",                  "."),
    (r"\bcomma\b",                   ","),
    (r"\bdash\b",                    "—"),
    (r"\bhyphen\b",                  "-"),
]

# Only pure disfluencies — not content words like "literally" / "basically"
FILLER_RE = re.compile(
    r"\b(um+|uh+|hmm+|er+|ah+)\b[,\s]*",
    re.IGNORECASE,
)

LEVEL_CHARS = " ▁▂▃▄▅▆▇█"
SENTENCE_ENDINGS = ".!?"

IS_WAYLAND = bool(os.environ.get("WAYLAND_DISPLAY"))
HAS_WTYPE  = shutil.which("wtype") is not None
HAS_YDOTOOL = shutil.which("ydotool") is not None


# ---------------------------------------------------------------------------
# Logging — autostart runs with no terminal, so crashes were invisible.
# Redirect stdout/stderr to dictate.log when not attached to a tty.
# ---------------------------------------------------------------------------

def setup_logging():
    try:
        if sys.stdout is not None and sys.stdout.isatty():
            return
        # rotate if the log gets big
        try:
            if os.path.getsize(LOG_FILE) > 1_000_000:
                os.replace(LOG_FILE, LOG_FILE + ".old")
        except OSError:
            pass
        log = open(LOG_FILE, "a", buffering=1)
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        sys.stdout = os.fdopen(1, "w", buffering=1, closefd=False)
        sys.stderr = os.fdopen(2, "w", buffering=1, closefd=False)
        print(f"\n===== Dictate started {time.strftime('%Y-%m-%d %H:%M:%S')} =====",
              flush=True)
    except Exception:
        pass


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def install_excepthooks():
    def _hook(exc_type, exc, tb):
        traceback.print_exception(exc_type, exc, tb)
        sys.stderr.flush()
    sys.excepthook = _hook

    def _thread_hook(args):
        log(f"Uncaught exception in thread {args.thread.name}:")
        traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
        sys.stderr.flush()
    threading.excepthook = _thread_hook


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config():
    try:
        with open(CONFIG_FILE) as f:
            cfg = {**DEFAULT_CONFIG, **json.load(f)}
    except Exception:
        cfg = DEFAULT_CONFIG.copy()

    if cfg.get("hotkey") not in HOTKEY_PRESETS:
        cfg["hotkey"] = DEFAULT_CONFIG["hotkey"]
        save_config(cfg)
    return cfg


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def format_spoken_punctuation(text):
    tokens = re.findall(
        r"__OPEN_QUOTE__|__CLOSE_QUOTE__|__OPEN_PAREN__|__CLOSE_PAREN__|[^\s]+",
        text,
    )

    parts = []
    attach_next = False

    for token in tokens:
        if token == "__OPEN_QUOTE__":
            if parts and parts[-1] not in (" ", "\n", "("):
                parts.append(" ")
            parts.append('"')
            attach_next = True
            continue

        if token == "__CLOSE_QUOTE__":
            while parts and parts[-1] == " ":
                parts.pop()
            parts.append('"')
            attach_next = False
            continue

        if token == "__OPEN_PAREN__":
            if parts and parts[-1] not in (" ", "\n", "("):
                parts.append(" ")
            parts.append("(")
            attach_next = True
            continue

        if token == "__CLOSE_PAREN__":
            while parts and parts[-1] == " ":
                parts.pop()
            parts.append(")")
            attach_next = False
            continue

        if parts and not attach_next and parts[-1] not in (" ", "\n", "(", '"'):
            parts.append(" ")
        parts.append(token)
        attach_next = False

    text = "".join(parts)
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r'"\s*,\s*', ', "', text)
    text = re.sub(r'"\s*([.?!])', r'\1"', text)
    text = re.sub(r'([.?!])"\s*[.?!]?', r'\1"', text)
    text = re.sub(r'\s+"\s+', ' "', text)
    text = re.sub(r'([,;:])"\b', r'\1 "', text)
    text = re.sub(r'\s{2,}', ' ', text)
    return text


# ---------------------------------------------------------------------------
# Text post-processing (pure — testable independently)
# ---------------------------------------------------------------------------

def post_process(text, cfg):
    if not text:
        return text

    if cfg.get("spoken_punctuation"):
        for pattern, replacement in SPOKEN_PUNCT:
            text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
        # Attach punctuation to preceding word
        text = re.sub(r"\s+([,.!?;:])", r"\1", text)
        text = format_spoken_punctuation(text)

    if cfg.get("strip_fillers"):
        text = FILLER_RE.sub("", text)

    # Collapse runs of spaces/tabs; preserve deliberate newlines
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)   # no trailing space before newline
    text = re.sub(r"\n[ \t]+", "\n", text)   # no leading space after newline
    text = text.strip(" \t")

    # Capitalize first alphabetic character (skip leading punctuation/whitespace)
    def _cap_first(t):
        for i, c in enumerate(t):
            if c.isalpha():
                return t[:i] + c.upper() + t[i + 1:]
        return t

    text = _cap_first(text)

    return text


# ---------------------------------------------------------------------------
# LocalAgreement streaming helpers (pure — testable independently)
# ---------------------------------------------------------------------------

WORD_NORM_RE = re.compile(r"[^\w']+", re.UNICODE)


def norm_word(word):
    return WORD_NORM_RE.sub("", word).lower()


def agreed_prefix_len(prev_words, new_words):
    """Length of the longest common prefix of two hypotheses (normalized)."""
    n = 0
    for a, b in zip(prev_words, new_words):
        na, nb = norm_word(a), norm_word(b)
        if na and na == nb:
            n += 1
        else:
            break
    return n


# ---------------------------------------------------------------------------
# Live transcription overlay
# ---------------------------------------------------------------------------

OVERLAY_CSS = b"""
.dictate-overlay {
    background-color: rgba(18, 18, 24, 0.94);
    border-radius: 14px;
    border: 1px solid rgba(255, 255, 255, 0.12);
}
.dictate-overlay label {
    font-size: 17px;
    padding: 14px 20px;
}
"""


class LiveOverlay:
    """Floating always-on-top panel showing the live transcript.

    All methods must be called on the GTK main thread (use GLib.idle_add
    from workers).
    """

    def __init__(self):
        self.window = Gtk.Window(type=Gtk.WindowType.POPUP)
        self.window.set_decorated(False)
        self.window.set_keep_above(True)
        self.window.set_accept_focus(False)
        self.window.set_focus_on_map(False)
        self.window.set_app_paintable(True)

        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual:
            self.window.set_visual(visual)

        provider = Gtk.CssProvider()
        provider.load_from_data(OVERLAY_CSS)
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.label = Gtk.Label()
        self.label.set_line_wrap(True)
        self.label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.label.set_max_width_chars(80)
        self.label.set_width_chars(30)
        self.label.set_xalign(0.0)

        box = Gtk.Box()
        box.get_style_context().add_class("dictate-overlay")
        box.pack_start(self.label, True, True, 0)
        self.window.add(box)
        self.window.connect("size-allocate", self._reposition)

    def _reposition(self, *_args):
        try:
            gdk_display = Gdk.Display.get_default()
            monitor = None
            # Follow the pointer so the overlay is on the screen being used
            try:
                seat = gdk_display.get_default_seat()
                _screen, px, py = seat.get_pointer().get_position()
                monitor = gdk_display.get_monitor_at_point(px, py)
            except Exception:
                pass
            if monitor is None:
                monitor = gdk_display.get_primary_monitor() or gdk_display.get_monitor(0)
            geo = monitor.get_geometry()
            w, h = self.window.get_size()
            x = geo.x + (geo.width - w) // 2
            y = geo.y + geo.height - h - 96
            self.window.move(x, y)
        except Exception:
            pass

    def show(self):
        self.update("", "")
        self.window.show_all()
        return False

    def update(self, committed, tentative):
        c = GLib.markup_escape_text(committed or "")
        t = GLib.markup_escape_text(tentative or "")
        if not c and not t:
            markup = '<span foreground="#8a8a96"><i>Listening…</i></span>'
        else:
            markup = f'<span foreground="#f2f2f7">{c}</span>'
            if t:
                sep = " " if c else ""
                markup += f'<span foreground="#8a8a96">{sep}{t}</span>'
        self.label.set_markup(markup)
        return False

    def finalizing(self):
        current = self.label.get_text()
        c = GLib.markup_escape_text(current or "")
        self.label.set_markup(
            f'<span foreground="#f2f2f7">{c}</span>'
            '<span foreground="#b8a6e8"><i>  ⏳</i></span>'
        )
        return False

    def hide(self):
        self.window.hide()
        return False


class SpaceHotkeyHelper:
    """Runs the X11 Space grab in a helper process and reads hold events."""

    def __init__(self, on_press, on_release, on_delete_last, on_error):
        self.on_press = on_press
        self.on_release = on_release
        self.on_delete_last = on_delete_last
        self.on_error = on_error
        self.running = True
        self.thread = None
        self.process = None
        self._paused_ack = threading.Event()
        self._resumed_ack = threading.Event()

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, SPACE_HELPER],
            cwd=SCRIPT_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.process and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=2)
            except Exception:
                self.process.kill()

    def _send_command(self, command, ack, timeout=1.0):
        process = self.process
        if not process or process.poll() is not None or not process.stdin:
            return False
        ack.clear()
        try:
            process.stdin.write(command + "\n")
            process.stdin.flush()
        except Exception:
            return False
        return ack.wait(timeout)

    def pause_grab(self):
        """Ungrab Space so the parent can type text containing spaces."""
        return self._send_command("pause", self._paused_ack)

    def resume_grab(self):
        return self._send_command("resume", self._resumed_ack)

    def _run(self):
        if not self.process or not self.process.stdout:
            self.on_error("Space helper failed to start")
            return

        for line in self.process.stdout:
            if not self.running:
                break
            message = line.strip()
            if message == "hold":
                GLib.idle_add(self.on_press)
            elif message == "release":
                GLib.idle_add(self.on_release)
            elif message == "paused":
                self._paused_ack.set()
            elif message == "resumed":
                self._resumed_ack.set()
            elif message == "delete_last":
                GLib.idle_add(self.on_delete_last)
            elif message.startswith("error "):
                reason = message.removeprefix("error ")
                log(f"Space helper error: {reason}")
                self.on_error(reason)
                break
            elif message.startswith("log "):
                log(f"Space helper: {message.removeprefix('log ')}")

        if self.running and self.process.poll() not in (None, 0):
            self.on_error(f"Space helper exited with {self.process.returncode}")


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class DictateApp:
    def _ydotool_ready(self):
        try:
            subprocess.run(
                ["ydotool", "type", ""],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=2,
            )
            return True
        except Exception:
            return False

    def __init__(self):
        self.cfg  = load_config()
        self.model = None
        self.live_model = None
        self.live_model_lock = threading.Lock()
        self.hotkey_active = False
        self.is_recording  = False
        self.audio_buffer  = []
        self.audio_levels  = deque(maxlen=5)
        self.stream        = None
        self.recording_device = None
        self.recording_sample_rate = SAMPLE_RATE
        self._stream_idle_timeout_id = None  # GLib source that auto-closes an idle stream
        self.lock          = threading.Lock()   # hotkey / recording state
        self.audio_lock    = threading.Lock()   # audio_buffer access
        self.model_lock    = threading.Lock()   # serialize whisper decodes
        self.running       = True
        self._processing   = False               # a transcription is in flight
        self._llm_warned_no_key = False
        self._live_typed = ""                    # chars typed at cursor during this recording
        self._rec_generation = 0                 # invalidates stale live workers
        self._live_thread  = None
        self._key_listener = None
        self._mods_held    = set()
        self._hotkey_held  = False   # ignores OS key-repeat while held
        self._last_output_text = ""
        self._continue_next_dictation = False
        self._delete_listener = None
        self._space_helper_restart_attempts = 0

        # Cache parsed hotkey so we don't re-parse on every keypress
        self._hotkey_key      = None
        self._hotkey_mod_sets = []
        self._update_hotkey_cache()

        self.use_wtype = IS_WAYLAND and HAS_WTYPE
        self.use_ydotool = IS_WAYLAND and HAS_YDOTOOL and self._ydotool_ready()

        self.indicator = AppIndicator3.Indicator.new(
            APP_ID,
            ICON_IDLE,
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title(APP_NAME)

        Notify.init(APP_NAME)
        self.overlay = LiveOverlay()
        self._build_menu()

    # -- Menu --

    def _build_menu(self):
        self.menu = Gtk.Menu()

        self.status_item = Gtk.MenuItem(label="Loading model...")
        self.status_item.set_sensitive(False)
        self.menu.append(self.status_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        # Hotkey submenu
        hotkey_item = Gtk.MenuItem(label="Hotkey")
        hotkey_sub  = Gtk.Menu()
        group = []
        for hk in HOTKEY_PRESETS:
            rb = Gtk.RadioMenuItem.new_with_label(group, self._hotkey_label(hk))
            group = rb.get_group()
            rb.set_active(hk == self.cfg["hotkey"])
            rb.connect("toggled", self._on_hotkey_changed, hk)
            hotkey_sub.append(rb)
        hotkey_item.set_submenu(hotkey_sub)
        self.menu.append(hotkey_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        self._live_typing_item = Gtk.CheckMenuItem(label="Type While Speaking (live)")
        self._live_typing_item.set_active(self.cfg.get("live_typing", True))
        self._live_typing_item.connect("toggled", self._on_toggle, "live_typing")
        self.menu.append(self._live_typing_item)

        self._live_item = Gtk.CheckMenuItem(label="Live Transcription Overlay")
        self._live_item.set_active(self.cfg.get("live_overlay", True))
        self._live_item.connect("toggled", self._on_toggle, "live_overlay")
        self.menu.append(self._live_item)

        self._llm_item = Gtk.CheckMenuItem(label="AI Cleanup (OpenRouter)")
        self._llm_item.set_active(self.cfg.get("llm_cleanup", True))
        self._llm_item.connect("toggled", self._on_toggle, "llm_cleanup")
        self.menu.append(self._llm_item)

        self._audio_feedback_item = Gtk.CheckMenuItem(label="Sound Feedback (chimes)")
        self._audio_feedback_item.set_active(self.cfg.get("audio_feedback", True))
        self._audio_feedback_item.connect("toggled", self._on_toggle, "audio_feedback")
        self.menu.append(self._audio_feedback_item)

        self._punct_item = Gtk.CheckMenuItem(label='Spoken Punctuation ("comma", "period"…)')
        self._punct_item.set_active(self.cfg.get("spoken_punctuation", True))
        self._punct_item.connect("toggled", self._on_toggle, "spoken_punctuation")
        self.menu.append(self._punct_item)

        self._fillers_item = Gtk.CheckMenuItem(label='Strip Filler Words ("um", "uh"…)')
        self._fillers_item.set_active(self.cfg.get("strip_fillers", True))
        self._fillers_item.connect("toggled", self._on_toggle, "strip_fillers")
        self.menu.append(self._fillers_item)

        self.menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit Dictate")
        item_quit.connect("activate", self._on_quit)
        self.menu.append(item_quit)

        self.menu.show_all()
        self.indicator.set_menu(self.menu)

    @staticmethod
    def _hotkey_label(hk):
        parts = hk.split("+")
        return " + ".join(p.upper() if len(p) <= 2 else p.title() for p in parts)

    def _on_toggle(self, widget, key):
        self.cfg[key] = widget.get_active()
        save_config(self.cfg)

    def _on_hotkey_changed(self, widget, hotkey):
        if not widget.get_active():
            return
        self.cfg["hotkey"] = hotkey
        save_config(self.cfg)
        self._update_hotkey_cache()
        self._restart_key_listener()
        self._set_status(
            f"🟢 Ready — Hold {self._hotkey_label(hotkey)} to dictate",
            ICON_LISTENING,
        )

    # -- Status helpers --

    def _set_status(self, text, icon=None):
        def _update():
            self.status_item.set_label(text)
            if icon:
                self.indicator.set_icon_full(icon, text)
        GLib.idle_add(_update)

    def _notify(self, title, body, icon="audio-input-microphone"):
        def _send():
            try:
                n = Notify.Notification.new(title, body, icon)
                n.set_timeout(2000)
                n.show()
            except Exception as exc:
                log(f"Notification failed: {exc}")
        GLib.idle_add(_send)

    def _on_quit(self, _widget):
        self.running = False
        self.is_recording = False
        self._cancel_stream_idle_timeout()
        self._close_stream()
        if self._key_listener:
            self._key_listener.stop()
        if self._delete_listener:
            self._delete_listener.stop()
        Notify.uninit()
        Gtk.main_quit()

    # -- Audio feedback --

    def _chime(self, direction="up", volume=0.16):
        """Soft two-note glassy chime — calm and futuristic, not a beep.

        Sine partials with a fast attack and long exponential decay read as
        struck glass; a rising fifth (C5→G5) opens, the inversion closes.
        """
        if not self.cfg.get("audio_feedback"):
            return
        def _play():
            try:
                sr = SAMPLE_RATE
                length = int(sr * 0.45)
                mix = np.zeros(length, dtype=np.float64)
                notes = (
                    [(523.25, 0.00), (784.00, 0.10)]   # C5 -> G5
                    if direction == "up"
                    else [(784.00, 0.00), (523.25, 0.10)]  # G5 -> C5
                )
                for freq, offset in notes:
                    start = int(sr * offset)
                    t = np.arange(length - start) / sr
                    envelope = np.minimum(t / 0.015, 1.0) * np.exp(-t * 7.0)
                    tone = (
                        np.sin(2 * np.pi * freq * t)
                        + 0.40 * np.sin(2 * np.pi * freq * 2.002 * t)
                        + 0.12 * np.sin(2 * np.pi * freq * 3.0 * t)
                    )
                    mix[start:] += envelope * tone
                peak = float(np.max(np.abs(mix))) or 1.0
                sd.play((volume * mix / peak).astype(np.float32), sr)
                sd.wait()
            except Exception as exc:
                log(f"Chime failed: {exc}")
        threading.Thread(target=_play, daemon=True).start()

    # -- Level meter --

    def _audio_callback(self, indata, frames, time_info, status):
        if status:
            print(f"Audio warning: {status}", file=sys.stderr)
        if not self.is_recording:
            # Stream stays open between dictations (see _open_persistent_stream);
            # drop frames instead of buffering them while not actively recording.
            return
        chunk = indata.copy()
        with self.audio_lock:
            self.audio_buffer.append(chunk)
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        self.audio_levels.append(rms)

    def _snapshot_audio(self):
        with self.audio_lock:
            if not self.audio_buffer:
                return np.empty(0, dtype=np.float32)
            chunks = list(self.audio_buffer)
        return np.concatenate(chunks, axis=0).flatten()

    def _update_level_label(self):
        if not self.is_recording:
            self.indicator.set_label("", APP_NAME)
            return False  # unschedule

        levels = list(self.audio_levels)
        if levels:
            rms   = float(np.mean(levels))
            level = min(int(rms * 80), len(LEVEL_CHARS) - 1)
            label = LEVEL_CHARS[level] * 3
        else:
            label = "   "

        self.indicator.set_label(label, APP_NAME)
        return True  # keep running

    # -- Recording --

    def _make_input_stream(self, samplerate):
        return sd.InputStream(
            device=self.recording_device,
            samplerate=samplerate,
            channels=CHANNELS,
            dtype=DTYPE,
            callback=self._audio_callback,
        )

    def _close_stream(self):
        """Tear down the input stream, if any. Only called on device change or quit —
        NOT after every recording — since open/close churn on this ALSA/PortAudio
        combo is what was segfaulting the process."""
        if self.stream:
            try:
                self.stream.stop()
                time.sleep(0.03)  # let PortAudio's callback thread settle before close()
                self.stream.close()
            except Exception as exc:
                log(f"Stream close failed: {exc}")
            self.stream = None

    def _cancel_stream_idle_timeout(self):
        if self._stream_idle_timeout_id is not None:
            GLib.source_remove(self._stream_idle_timeout_id)
            self._stream_idle_timeout_id = None

    def _schedule_stream_idle_timeout(self):
        """Close the mic stream if no new dictation starts within
        STREAM_IDLE_CLOSE_SECONDS — bounds how long the mic stays "hot" between
        uses while still letting a burst of consecutive dictations share one
        stream (see _open_persistent_stream)."""
        self._cancel_stream_idle_timeout()
        self._stream_idle_timeout_id = GLib.timeout_add_seconds(
            STREAM_IDLE_CLOSE_SECONDS, self._on_stream_idle_timeout
        )

    def _on_stream_idle_timeout(self):
        self._stream_idle_timeout_id = None
        if not self.is_recording:
            log(f"Closing idle mic stream after {STREAM_IDLE_CLOSE_SECONDS}s")
            self._close_stream()
        return False  # one-shot

    def _open_persistent_stream(self, device):
        """(Re)open the input stream bound to `device`. Kept open across recordings
        — only torn down when the default input device changes or the app quits —
        to avoid the per-recording open/close cycle that was crashing PortAudio's
        ALSA backend on stream teardown."""
        self._close_stream()
        self.recording_device = device
        device_info = sd.query_devices(device, "input")
        default_sr = int(device_info.get("default_samplerate") or SAMPLE_RATE)
        log(
            "Opening persistent input stream: "
            f"device={device} {device_info.get('name', 'unknown')!r} "
            f"default_sr={default_sr}"
        )
        try:
            self.recording_sample_rate = default_sr
            self.stream = self._make_input_stream(default_sr)
        except Exception as exc:
            log(
                f"Input stream at {default_sr} Hz failed: {exc}; "
                f"retrying at {SAMPLE_RATE} Hz"
            )
            self.recording_sample_rate = SAMPLE_RATE
            self.stream = self._make_input_stream(SAMPLE_RATE)
        self.stream.start()

    def _start_recording(self):
        self._cancel_stream_idle_timeout()
        with self.audio_lock:
            self.audio_buffer = []
        self.audio_levels.clear()
        # Beep before we start actually capturing so the mic doesn't record it
        self._chime("up")

        try:
            default_input, _ = sd.default.device
            if self.stream is None or self.recording_device != default_input:
                self._open_persistent_stream(default_input)
        except Exception as exc:
            # Mic itself failed to open — the stream may be in a bad state, so
            # tear it down; next attempt starts clean.
            self._close_stream()
            self.hotkey_active = False
            self.is_recording = False
            log(f"Recording start failed: {exc}")
            self._notify("Dictate Error", f"Could not start microphone: {exc}")
            self._set_status("⚠️ Microphone error", ICON_IDLE)
            return

        try:
            self.is_recording = True
            self._live_typed = ""
            self._rec_generation += 1
            self._set_status("🔴 Recording...", ICON_RECORDING)
            GLib.timeout_add(100, self._update_level_label)
            if self.cfg.get("live_overlay", True) and self.model is not None:
                GLib.idle_add(self.overlay.show)
                self._live_thread = threading.Thread(
                    target=self._live_worker,
                    args=(self._rec_generation,),
                    daemon=True,
                    name="live-transcribe",
                )
                self._live_thread.start()
        except Exception as exc:
            # Failure here is unrelated to the mic (e.g. overlay/thread setup) —
            # don't tear down a perfectly good stream over it.
            self.hotkey_active = False
            self.is_recording = False
            log(f"Recording start failed after mic opened: {exc}")
            self._notify("Dictate Error", f"Recording setup failed: {exc}")
            self._set_status("⚠️ Recording error", ICON_IDLE)

    def _stop_recording(self):
        # Stream is left open (see _open_persistent_stream) — just stop capturing,
        # and start the idle-close countdown so the mic doesn't stay hot forever.
        self.is_recording = False
        self._schedule_stream_idle_timeout()
        GLib.idle_add(lambda: self.indicator.set_label("", APP_NAME))
        self._chime("down")  # falling chime = stopped

        audio = self._snapshot_audio()
        if len(audio) == 0:
            log("Recording stop: no audio chunks captured")
            return None

        peak = float(np.max(np.abs(audio)))
        rms = float(np.sqrt(np.mean(audio ** 2)))
        duration = (
            len(audio) / self.recording_sample_rate
            if self.recording_sample_rate
            else 0.0
        )
        log(
            "Recording stop: "
            f"samples={len(audio)} duration={duration:.2f}s "
            f"sr={self.recording_sample_rate} rms={rms:.6f} peak={peak:.6f}"
        )
        return audio

    # -- Transcription --

    def _resample_to_whisper_rate(self, audio, source_rate=None):
        source_rate = source_rate or self.recording_sample_rate or SAMPLE_RATE
        if source_rate == SAMPLE_RATE or len(audio) == 0:
            return audio

        source_positions = np.arange(len(audio), dtype=np.float64)
        target_length = max(1, int(round(len(audio) * SAMPLE_RATE / source_rate)))
        target_positions = np.linspace(
            0,
            len(audio) - 1,
            target_length,
            dtype=np.float64,
        )
        resampled = np.interp(target_positions, source_positions, audio)
        return resampled.astype(np.float32)

    def _prepare_for_whisper(self, audio, source_rate=None):
        audio = audio.astype(np.float32)
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        if peak > 1.0:
            audio = audio / peak
        return self._resample_to_whisper_rate(audio, source_rate)

    def _transcribe(self, audio):
        min_samples = int((self.recording_sample_rate or SAMPLE_RATE) * 0.3)
        if audio is None or len(audio) < min_samples:
            length = 0 if audio is None else len(audio)
            log(f"Transcribe skipped: audio too short samples={length}")
            return ""
        if self.model is None:
            log("Transcribe skipped: model not loaded yet")
            return ""

        self._set_status("📝 Transcribing...", ICON_PROCESSING)
        audio = self._prepare_for_whisper(audio)

        with self.model_lock:
            segments, _ = self.model.transcribe(
                audio,
                language=self.cfg.get("language", "en"),
                # beam 2 ≈ beam 5 quality on short dictations at ~2x the speed
                beam_size=2,
                vad_filter=True,
                vad_parameters={
                    "min_silence_duration_ms": 500,
                    "speech_pad_ms": 200,
                },
                condition_on_previous_text=False,
                temperature=0.0,
                no_speech_threshold=0.65,
                compression_ratio_threshold=2.4,
                log_prob_threshold=-1.0,
            )
            raw = " ".join(seg.text.strip() for seg in segments)
        text = post_process(raw, self.cfg)
        log(f"Transcribe result: raw={raw!r} processed={text!r}")
        return text

    # -- LLM cleanup (intent-level corrections via OpenRouter) --

    def _openrouter_key(self):
        return (
            os.environ.get("OPENROUTER_API_KEY")
            or self.cfg.get("openrouter_api_key")
            or ""
        ).strip()

    def _llm_cleanup(self, text):
        """Fix intent-level errors ("whats up" -> "WhatsApp") with a free/cheap
        cloud LLM. Falls back to the input text on any failure or timeout."""
        if not text or not self.cfg.get("llm_cleanup"):
            return text
        key = self._openrouter_key()
        if not key:
            if not self._llm_warned_no_key:
                self._llm_warned_no_key = True
                log(
                    "LLM cleanup enabled but no API key found "
                    "(set OPENROUTER_API_KEY or openrouter_api_key in config.json); skipping"
                )
            return text
        try:
            import requests
            model = self.cfg.get("llm_model") or DEFAULT_CONFIG["llm_model"]
            started = time.monotonic()

            def _call():
                response = requests.post(
                    OPENROUTER_URL,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://github.com/tyy130/dictate",
                        "X-Title": "Dictate",
                    },
                    json={
                        "model": model,
                        # Routing fallback chain — free-tier endpoints are flaky
                        # individually but rarely all down at once
                        "models": [model] + LLM_FALLBACK_MODELS,
                        "max_tokens": 1024,
                        "temperature": 0,
                        # Suppress reasoning tokens on models that support them
                        "reasoning": {"enabled": False},
                        "messages": [
                            {"role": "system", "content": LLM_SYSTEM_PROMPT},
                            {"role": "user", "content": text},
                        ],
                    },
                    timeout=LLM_DEADLINE_SECONDS + 2,
                )
                response.raise_for_status()
                return response.json()

            # requests' timeout resets between bytes, so a trickling response
            # can block far past it. Enforce a hard wall-clock deadline and
            # abandon the call — typing the raw transcript beats waiting.
            box = {}
            def _worker():
                try:
                    box["data"] = _call()
                except Exception as exc:
                    box["exc"] = exc
            worker = threading.Thread(target=_worker, daemon=True, name="llm-cleanup")
            worker.start()
            worker.join(LLM_DEADLINE_SECONDS)
            if worker.is_alive():
                log(f"LLM cleanup deadline exceeded ({LLM_DEADLINE_SECONDS}s), using raw transcript")
                return text
            if "exc" in box:
                raise box["exc"]
            data = box["data"]
            cleaned = (data["choices"][0]["message"]["content"] or "").strip()
            served_by = data.get("model", model)
            elapsed = time.monotonic() - started
            # Sanity guard: a faithful correction stays about the same length
            if not cleaned or len(cleaned) > 2 * len(text) + 80:
                log(f"LLM cleanup discarded (suspect output) in {elapsed:.2f}s")
                return text
            if cleaned != text:
                log(f"LLM cleanup [{served_by}] ({elapsed:.2f}s): {text!r} -> {cleaned!r}")
            else:
                log(f"LLM cleanup [{served_by}] ({elapsed:.2f}s): unchanged")
            return cleaned
        except Exception as exc:
            log(f"LLM cleanup failed, using raw transcript: {exc}")
            return text

    # -- Live streaming transcription (LocalAgreement) --

    def _live_hypothesis(self, audio, source_rate):
        """One fast, deterministic decode pass over the audio so far.

        Uses the small live model — full-buffer re-decoding with the main
        model is too slow on CPU to get multiple agreeing passes per
        utterance, which starved the overlay and live typing entirely.
        """
        model = self.live_model or self.model
        lock = self.live_model_lock if self.live_model is not None else self.model_lock
        if model is None:
            return None
        audio = self._prepare_for_whisper(audio, source_rate)
        with lock:
            # No VAD here — it costs time per pass and delays first words;
            # hallucinated silence text gets fixed by the final pass anyway.
            # Word timestamps let the worker trim committed audio out of the
            # decode window, keeping passes fast on long dictations.
            segments, _ = model.transcribe(
                audio,
                language=self.cfg.get("language", "en"),
                beam_size=1,
                condition_on_previous_text=False,
                temperature=0.0,
                word_timestamps=True,
                no_speech_threshold=0.65,
                compression_ratio_threshold=2.4,
                log_prob_threshold=-1.0,
            )
            words = []
            for seg in segments:
                for w in (seg.words or []):
                    token = w.word.strip()
                    if token:
                        words.append((token, float(w.end)))
        return words

    def _live_worker(self, generation):
        """Re-decode the growing buffer; commit what two passes agree on.

        Deterministic advance: decoding runs at temperature 0, and a word is
        only committed (shown solid) once two consecutive passes produce it
        identically. The uncommitted tail is displayed gray and keeps
        correcting itself as more audio provides context — the same way an
        AI streaming transcriber revises its tail.
        """
        prev_hyp = []      # [(word, end_seconds)] within the current window
        committed = []     # [(word, end_seconds)] committed, frozen forms
        frozen = []        # plain words trimmed out of the decode window
        base_samples = 0   # absolute offset where the decode window starts
        source_rate = self.recording_sample_rate or SAMPLE_RATE
        min_samples = int(source_rate * LIVE_MIN_AUDIO_SECONDS)

        while self.running:
            if not self.is_recording or self._rec_generation != generation:
                break
            try:
                audio = self._snapshot_audio()[base_samples:]
                if len(audio) < min_samples:
                    time.sleep(LIVE_IDLE_SLEEP)
                    continue
                window_seconds = len(audio) / source_rate

                pass_started = time.monotonic()
                hyp = self._live_hypothesis(audio, source_rate)
                pass_seconds = time.monotonic() - pass_started
                if hyp is None:
                    break

                # Commit grows monotonically — never retract shown-solid text.
                # Word forms freeze at commit time so live typing never has
                # to rewrite what it already typed.
                agree = agreed_prefix_len(
                    [w for w, _ in prev_hyp], [w for w, _ in hyp]
                )
                if agree > len(committed):
                    committed = committed + hyp[len(committed):agree]
                prev_hyp = hyp
                tentative = [w for w, _ in hyp[len(committed):]]
                committed_words = frozen + [w for w, _ in committed]
                log(
                    f"Live pass ({pass_seconds:.2f}s, win={window_seconds:.1f}s): "
                    f"hyp={len(hyp)}w agree={agree} frozen={len(frozen)}w "
                    f"committed={len(committed)}w typed={len(self._live_typed)}c"
                )

                if self.is_recording and self._rec_generation == generation:
                    GLib.idle_add(
                        self.overlay.update,
                        " ".join(committed_words),
                        " ".join(tentative),
                    )
                    if self.cfg.get("live_typing"):
                        self._live_type_committed(committed_words)

                # Trim committed audio out of the window so pass time stays
                # bounded no matter how long the dictation runs
                if window_seconds > LIVE_WINDOW_SECONDS and committed:
                    cutoff = window_seconds - LIVE_WINDOW_KEEP_SECONDS
                    keep_from = 0
                    for i, (_w, end) in enumerate(committed):
                        if end <= cutoff:
                            keep_from = i + 1
                        else:
                            break
                    if keep_from:
                        boundary = committed[keep_from - 1][1]
                        base_samples += int(boundary * source_rate)
                        frozen += [w for w, _ in committed[:keep_from]]
                        committed = [
                            (w, end - boundary) for w, end in committed[keep_from:]
                        ]
                        prev_hyp = [
                            (w, end - boundary) for w, end in prev_hyp[keep_from:]
                        ]
            except Exception as exc:
                log(f"Live transcribe error: {exc}")
            time.sleep(LIVE_IDLE_SLEEP)

    def _live_type_committed(self, committed):
        """Type newly-committed words at the cursor while still recording.

        With the Space hotkey the helper holds an X11 grab on the space key,
        so we pause the grab around each injected chunk (the chunk contains
        spaces). Autorepeat on Space is disabled during holds, so the pause
        window can't leak repeats from the physically-held key.
        """
        # Only safe when space is grabbed by our helper, or the hotkey
        # doesn't involve space at all (f9 etc.). Skip ctrl+space presets:
        # injecting a space release there would end the recording.
        helper = (
            self._key_listener
            if isinstance(self._key_listener, SpaceHotkeyHelper)
            else None
        )
        if helper is None and self._hotkey_key == keyboard.Key.space:
            return

        target = "".join(word + " " for word in committed)
        already = self._live_typed
        if not target.startswith(already):
            return  # diverged (shouldn't happen with frozen commits) — skip
        delta = target[len(already):]
        if not delta:
            return
        try:
            if helper and not helper.pause_grab():
                return
            try:
                self._xdotool_type(delta)
                self._live_typed = target
            finally:
                if helper:
                    helper.resume_grab()
        except Exception as exc:
            log(f"Live typing failed: {exc}")

    def _backspace(self, count):
        if count <= 0:
            return
        subprocess.run(
            [
                "xdotool", "key", "--clearmodifiers",
                "--repeat", str(count), "--delay", "3",
                "BackSpace",
            ],
            check=True,
            timeout=10,
        )

    # -- Text output (X11 + Wayland) --

    def _xdotool_type(self, text):
        if not text:
            return
        subprocess.run(
            [
                "xdotool",
                "type",
                "--clearmodifiers",
                "--delay",
                "8",
                text,
            ],
            check=True,
            timeout=10,
        )

    def _type_at_cursor(self, text):
        if not text:
            return
        try:
            if self.use_ydotool:
                try:
                    subprocess.run(
                        [
                            "ydotool",
                            "type",
                            "--delay",
                            "30",
                            "--key-delay",
                            "18",
                            text,
                        ],
                        check=True,
                        timeout=10,
                    )
                    return
                except Exception as exc:
                    self.use_ydotool = False
                    log(f"ydotool fallback: {exc}")
            if self.use_wtype:
                subprocess.run(["wtype", text], check=True, timeout=10)
            else:
                chunk = []
                for ch in text:
                    if ch == "\n":
                        if chunk:
                            self._xdotool_type("".join(chunk))
                            chunk = []
                        subprocess.run(
                            ["xdotool", "key", "--clearmodifiers", "Return"],
                            check=True,
                            timeout=10,
                        )
                    elif ch == "\t":
                        if chunk:
                            self._xdotool_type("".join(chunk))
                            chunk = []
                        subprocess.run(
                            ["xdotool", "key", "--clearmodifiers", "Tab"],
                            check=True,
                            timeout=10,
                        )
                    else:
                        chunk.append(ch)

                if chunk:
                    self._xdotool_type("".join(chunk))
        except Exception as e:
            self._notify("Dictate Error", f"Could not type text: {e}")

    def _text_for_output(self, text):
        if text and text[-1] in SENTENCE_ENDINGS:
            return f"{text} "
        return text

    def _text_as_continuation(self, text):
        for i, ch in enumerate(text):
            if ch.isalpha():
                return text[:i] + ch.lower() + text[i + 1:]
        return text

    def _delete_last_output(self):
        if not self._last_output_text:
            return
        count = len(self._last_output_text)
        self._last_output_text = ""
        self._continue_next_dictation = True
        try:
            subprocess.run(
                [
                    "xdotool",
                    "key",
                    "--clearmodifiers",
                    "--repeat",
                    str(count),
                    "--delay",
                    "3",
                    "BackSpace",
                ],
                check=True,
                timeout=10,
            )
        except Exception as e:
            self._notify("Dictate Error", f"Could not delete last dictation: {e}")

    def _on_delete_press(self, key):
        if key == keyboard.Key.f8:
            self._delete_last_output()

    def _restart_delete_listener(self):
        if self._delete_listener:
            self._delete_listener.stop()
        self._delete_listener = keyboard.Listener(on_press=self._on_delete_press)
        self._delete_listener.start()

    def _finish_recording_locked(self):
        """Hand off to the processing thread. Caller must hold self.lock."""
        self.hotkey_active = False
        self._processing = True
        threading.Thread(
            target=self._process_recording, daemon=True, name="process-recording"
        ).start()

    def _process_recording(self):
        try:
            GLib.idle_add(self.overlay.finalizing)
            audio = self._stop_recording()

            # Let the live worker finish its current pass before the final one
            live = self._live_thread
            if live and live.is_alive():
                live.join(timeout=10)
            self._live_thread = None

            text = self._transcribe(audio)
            if text and self.cfg.get("llm_cleanup") and self._openrouter_key():
                self._set_status("🤖 Polishing...", ICON_PROCESSING)
                text = self._llm_cleanup(text)
            GLib.idle_add(self.overlay.hide)

            typed_live = self._live_typed
            self._live_typed = ""

            if text or typed_live:
                if text and self._continue_next_dictation:
                    text = self._text_as_continuation(text)
                    self._continue_next_dictation = False
                output_text = self._text_for_output(text) if text else ""
                restart_space_helper = isinstance(self._key_listener, SpaceHotkeyHelper)
                if restart_space_helper:
                    self._key_listener.stop()
                    self._key_listener = None
                try:
                    if typed_live:
                        # Reconcile: keep the common prefix of what was typed
                        # live, backspace the divergent tail, type the rest —
                        # the visible "AI corrects itself" moment
                        common = 0
                        for a, b in zip(typed_live, output_text):
                            if a != b:
                                break
                            common += 1
                        self._backspace(len(typed_live) - common)
                        remainder = output_text[common:]
                        if remainder:
                            self._type_at_cursor(remainder)
                        log(
                            f"Live reconcile: typed={len(typed_live)} kept={common} "
                            f"backspaced={len(typed_live) - common} "
                            f"appended={len(output_text) - common}"
                        )
                    else:
                        self._type_at_cursor(output_text)
                finally:
                    if restart_space_helper and self.running:
                        self._schedule_key_listener_restart(
                            delay_ms=250,
                            reset_helper_retries=True,
                        )
                self._last_output_text = output_text
                if text:
                    self._notify("Dictate", f'"{text}"')
        except Exception as exc:
            log(f"Processing failed: {exc}")
            traceback.print_exc()
            self._notify("Dictate Error", f"Transcription failed: {exc}")
        finally:
            self._processing = False
            GLib.idle_add(self.overlay.hide)
            hk = self._hotkey_label(self.cfg["hotkey"])
            self._set_status(f"🟢 Ready — Hold {hk} to dictate", ICON_LISTENING)

    # -- Hotkey parsing / detection --

    def _parse_hotkey(self, hk_str):
        parts    = hk_str.lower().split("+")
        key_name = parts[-1]
        mod_names = set(parts[:-1])

        key_map = {
            "space": keyboard.Key.space,
            "f9":    keyboard.Key.f9,
            "f10":   keyboard.Key.f10,
            "f11":   keyboard.Key.f11,
            "f12":   keyboard.Key.f12,
        }
        mod_map = {
            "ctrl":  {keyboard.Key.ctrl_l, keyboard.Key.ctrl_r},
            "shift": {keyboard.Key.shift_l, keyboard.Key.shift_r},
            "alt":   {keyboard.Key.alt_l, keyboard.Key.alt_r},
        }

        pynput_key      = key_map.get(key_name)
        required_mods   = [mod_map[m] for m in mod_names if m in mod_map]
        return pynput_key, required_mods

    def _update_hotkey_cache(self):
        self._hotkey_key, self._hotkey_mod_sets = self._parse_hotkey(self.cfg["hotkey"])

    def _mods_satisfied(self):
        return all(
            any(mk in self._mods_held for mk in mod_set)
            for mod_set in self._hotkey_mod_sets
        )

    # -- Keyboard listener --

    _ALL_MODS = {
        keyboard.Key.ctrl_l, keyboard.Key.ctrl_r,
        keyboard.Key.shift_l, keyboard.Key.shift_r,
        keyboard.Key.alt_l, keyboard.Key.alt_r,
        keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r,
    }

    def _on_press(self, key):
        if not self.running:
            return False

        if key in self._ALL_MODS:
            self._mods_held.add(key)
            return

        if key == self._hotkey_key and self._mods_satisfied():
            if self._hotkey_held:
                return
            self._hotkey_held = True
            with self.lock:
                if (
                    not self.hotkey_active
                    and not self.is_recording
                    and not self._processing
                ):
                    self.hotkey_active = True
                    self._start_recording()

    def _on_release(self, key):
        if not self.running:
            return False

        if key in self._ALL_MODS:
            self._mods_held.discard(key)
            with self.lock:
                if self.hotkey_active and self.is_recording:
                    self._finish_recording_locked()
            return

        if key == self._hotkey_key:
            self._hotkey_held = False
            with self.lock:
                if self.hotkey_active and self.is_recording:
                    self._finish_recording_locked()

    # -- Smart Space hotkey --

    def _on_space_grab_press(self):
        if not self.running:
            return

        with self.lock:
            if self.hotkey_active or self.is_recording or self._processing:
                return
            self.hotkey_active = True
            self._start_recording()

    def _on_space_grab_release(self):
        if not self.running:
            return

        with self.lock:
            if self.hotkey_active and self.is_recording:
                self._finish_recording_locked()

    def _schedule_key_listener_restart(self, delay_ms=250, reset_helper_retries=False):
        def _restart():
            self._restart_key_listener(reset_helper_retries=reset_helper_retries)
            return False
        GLib.timeout_add(delay_ms, _restart)

    def _on_space_listener_error(self, reason):
        if self.cfg.get("hotkey") == "space" and not IS_WAYLAND:
            self._space_helper_restart_attempts += 1
            if self._space_helper_restart_attempts <= 5:
                delay_ms = 250 * self._space_helper_restart_attempts
                log(
                    "Space helper restart retry: "
                    f"attempt={self._space_helper_restart_attempts} "
                    f"delay_ms={delay_ms} reason={reason}"
                )
                self._key_listener = None
                self._schedule_key_listener_restart(
                    delay_ms,
                    reset_helper_retries=False,
                )
                return

        def _show():
            self._notify("Dictate Error", f"Space hotkey unavailable: {reason}")
            self._set_status("⚠️ Space hotkey error", ICON_IDLE)
        GLib.idle_add(_show)

    def _restart_key_listener(self, reset_helper_retries=True):
        if reset_helper_retries:
            self._space_helper_restart_attempts = 0
        if self._key_listener:
            self._key_listener.stop()
        self._mods_held.clear()
        self._hotkey_held = False

        if self.cfg.get("hotkey") == "space" and not IS_WAYLAND:
            self._key_listener = SpaceHotkeyHelper(
                self._on_space_grab_press,
                self._on_space_grab_release,
                self._delete_last_output,
                self._on_space_listener_error,
            )
        else:
            self._key_listener = keyboard.Listener(
                on_press=self._on_press,
                on_release=self._on_release,
                suppress=False,
            )
        self._key_listener.start()
        self._restart_delete_listener()

    # -- Startup --

    def _load_model_async(self):
        try:
            self._set_status("⏳ Loading model...", ICON_IDLE)
            self.model = WhisperModel(
                self.cfg.get("model", "base"),
                device="cpu",
                compute_type="int8",
            )
        except Exception as exc:
            log(f"Model load failed: {exc}")
            traceback.print_exc()
            self._notify("Dictate Error", f"Could not load Whisper model: {exc}")
            self._set_status("⚠️ Model load failed", ICON_IDLE)
            return
        try:
            live_name = self.cfg.get("live_model", "tiny")
            if live_name and live_name != self.cfg.get("model"):
                self.live_model = WhisperModel(
                    live_name, device="cpu", compute_type="int8"
                )
                log(f"Live model loaded: {live_name}")
        except Exception as exc:
            log(f"Live model load failed ({exc}); live preview will use the main model")
        # Warm both models — the first decode pays one-time allocation costs
        # (observed ~20s cold on the main model) that would otherwise land on
        # the user's first dictation / first live pass
        try:
            warmup = np.zeros(SAMPLE_RATE, dtype=np.float32)
            for m in filter(None, {id(self.model): self.model,
                                   id(self.live_model): self.live_model}.values()):
                started = time.monotonic()
                list(m.transcribe(warmup, language="en", beam_size=1)[0])
                log(f"Model warmed in {time.monotonic() - started:.1f}s")
        except Exception as exc:
            log(f"Model warmup failed (harmless): {exc}")
        if self.use_ydotool:
            log("Text entry backend: ydotool")
            self._notify("Dictate", "Using ydotool for text entry.")
        hk = self._hotkey_label(self.cfg["hotkey"])
        self._set_status(f"🟢 Ready — Hold {hk} to dictate", ICON_LISTENING)
        self._notify("Dictate", f"Ready! Hold {hk} to dictate.")
        GLib.idle_add(self._restart_key_listener)

    def run(self):
        # signal.signal handlers don't fire while Gtk.main() sits in C code;
        # GLib.unix_signal_add integrates with the main loop properly.
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(
                GLib.PRIORITY_DEFAULT, sig,
                lambda *_: (self._on_quit(None), False)[1],
            )
        threading.Thread(
            target=self._load_model_async, daemon=True, name="model-load"
        ).start()
        Gtk.main()


def main():
    setup_logging()
    install_excepthooks()
    app = DictateApp()
    app.run()


if __name__ == "__main__":
    main()
