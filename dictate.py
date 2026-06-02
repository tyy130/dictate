#!/usr/bin/env python3
# ===============================================
#   _____ _   ___ _____ ___ ___ ___  _____   __
#  |_   _/_\ / __|_   _|_ _/ __|   \| __\ \ / /
#    | |/ _ \ (__  | |  | | (__| |) | _| \ V /
#    |_/_/ \_\___| |_| |___\___|___/|___| \_/
#                                     v0.02.0-a
# ===============================================
# Dictate — Voice-to-Text Desktop App
# System tray app: hold hotkey to record, release to transcribe & type at cursor.
# New in v0.02: audio feedback, spoken punctuation, filler stripping,
#               configurable hotkey, real-time level meter, Wayland support.

import sys
import os
import re
import json
import threading
import subprocess
import signal
import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from pynput import keyboard

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("AppIndicator3", "0.1")
gi.require_version("Notify", "0.7")
from gi.repository import Gtk, AppIndicator3, GLib, Notify

APP_ID   = "com.tacticdev.dictate"
APP_NAME = "Dictate"
SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")

ICON_IDLE       = os.path.join(SCRIPT_DIR, "icons", "mic-idle.svg")
ICON_LISTENING  = os.path.join(SCRIPT_DIR, "icons", "mic-listening.svg")
ICON_RECORDING  = os.path.join(SCRIPT_DIR, "icons", "mic-recording.svg")
ICON_PROCESSING = os.path.join(SCRIPT_DIR, "icons", "mic-processing.svg")

SAMPLE_RATE = 16000
CHANNELS    = 1
DTYPE       = np.float32

# Hold-to-talk threshold for bare hotkeys (e.g. plain Space).
# Must be shorter than the OS key-repeat delay (500 ms on this system)
# so only ONE space is typed before we intercept and backspace it.
HOLD_THRESHOLD_MS = 400

DEFAULT_CONFIG = {
    "model":               "tiny",
    "hotkey":              "space",
    "audio_feedback":      True,
    "spoken_punctuation":  True,
    "strip_fillers":       True,   # only strips pure disfluencies (um/uh/er/ah/hmm)
    "language":            "en",
}

# Hotkey presets — no Super+Space (conflicts with GNOME input switcher)
HOTKEY_PRESETS = ["space", "ctrl+space", "ctrl+shift+space", "f9"]

# Spoken-punctuation map — longer phrases before shorter ones
SPOKEN_PUNCT = [
    (r"\bnew paragraph\b",           "\n\n"),
    (r"\bnew line\b",                "\n"),
    (r"\bopen paren(?:thesis)?\b",   "("),
    (r"\bclose paren(?:thesis)?\b",  ")"),
    (r"\bopen quote\b",              '"'),
    (r"\bclose quote\b",             '"'),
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

IS_WAYLAND = bool(os.environ.get("WAYLAND_DISPLAY"))
HAS_WTYPE  = subprocess.run(["which", "wtype"], capture_output=True).returncode == 0


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config():
    try:
        with open(CONFIG_FILE) as f:
            return {**DEFAULT_CONFIG, **json.load(f)}
    except Exception:
        return DEFAULT_CONFIG.copy()


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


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
        # Remove stray spaces immediately inside quotes
        text = re.sub(r'"\s+', '"', text)
        text = re.sub(r'\s+"', '"', text)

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
# App
# ---------------------------------------------------------------------------

class DictateApp:
    def __init__(self):
        self.cfg  = load_config()
        self.model = None
        self.hotkey_active = False
        self.is_recording  = False
        self.audio_buffer  = []
        self.audio_levels  = []
        self.stream        = None
        self.lock          = threading.Lock()
        self.running       = True
        self._key_listener = None
        self._mods_held    = set()
        self._space_held   = False   # tracks bare-key hold to ignore OS key-repeat

        # Cache parsed hotkey so we don't re-parse on every keypress
        self._hotkey_key      = None
        self._hotkey_mod_sets = []
        self._update_hotkey_cache()

        self.use_wtype = IS_WAYLAND and HAS_WTYPE

        self.indicator = AppIndicator3.Indicator.new(
            APP_ID,
            ICON_IDLE,
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title(APP_NAME)

        Notify.init(APP_NAME)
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

        self._audio_feedback_item = Gtk.CheckMenuItem(label="Audio Feedback (beeps)")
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
            n = Notify.Notification.new(title, body, icon)
            n.set_timeout(2000)
            n.show()
        GLib.idle_add(_send)

    def _on_quit(self, _widget):
        self.running = False
        if self.is_recording and self.stream:
            self.stream.stop()
            self.stream.close()
        if self._key_listener:
            self._key_listener.stop()
        Notify.uninit()
        Gtk.main_quit()

    # -- Audio feedback --

    def _beep(self, freq=880, duration=0.08, volume=0.25):
        if not self.cfg.get("audio_feedback"):
            return
        def _play():
            t   = np.linspace(0, duration, int(SAMPLE_RATE * duration), endpoint=False)
            env = np.ones_like(t)
            ramp = int(0.01 * SAMPLE_RATE)
            env[:ramp]  = np.linspace(0, 1, ramp)
            env[-ramp:] = np.linspace(1, 0, ramp)
            tone = (volume * np.sin(2 * np.pi * freq * t) * env).astype(np.float32)
            sd.play(tone, SAMPLE_RATE)
            sd.wait()
        threading.Thread(target=_play, daemon=True).start()

    # -- Level meter --

    def _audio_callback(self, indata, frames, time_info, status):
        if status:
            print(f"Audio warning: {status}", file=sys.stderr)
        chunk = indata.copy()
        self.audio_buffer.append(chunk)
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        self.audio_levels.append(rms)
        if len(self.audio_levels) > 5:
            self.audio_levels.pop(0)

    def _update_level_label(self):
        if not self.is_recording:
            GLib.idle_add(lambda: self.indicator.set_label("", APP_NAME))
            return False  # unschedule

        if self.audio_levels:
            rms   = float(np.mean(self.audio_levels))
            level = min(int(rms * 80), len(LEVEL_CHARS) - 1)
            label = LEVEL_CHARS[level] * 3
        else:
            label = "   "

        GLib.idle_add(lambda: self.indicator.set_label(label, APP_NAME))
        return True  # keep running

    # -- Recording --

    def _start_recording(self):
        self.audio_buffer = []
        self.audio_levels = []
        # Beep BEFORE opening the stream so the mic doesn't record it
        self._beep(freq=880, duration=0.08)
        self.stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype=DTYPE,
            callback=self._audio_callback,
        )
        self.stream.start()
        self.is_recording = True
        self._set_status("🔴 Recording...", ICON_RECORDING)
        GLib.timeout_add(100, self._update_level_label)

    def _stop_recording(self):
        if self.stream:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        self.is_recording = False
        GLib.idle_add(lambda: self.indicator.set_label("", APP_NAME))
        self._beep(freq=440, duration=0.12)  # lower tone = stopped

        if not self.audio_buffer:
            return None

        return np.concatenate(self.audio_buffer, axis=0).flatten()

    # -- Transcription --

    def _transcribe(self, audio):
        if audio is None or len(audio) < SAMPLE_RATE * 0.3:
            return ""

        self._set_status("📝 Transcribing...", ICON_PROCESSING)
        segments, _ = self.model.transcribe(
            audio.astype(np.float32),
            language=self.cfg.get("language", "en"),
            beam_size=1,
            vad_filter=True,
        )
        raw = " ".join(seg.text.strip() for seg in segments)
        return post_process(raw, self.cfg)

    # -- Text output (X11 + Wayland) --

    def _type_at_cursor(self, text):
        if not text:
            return
        try:
            if self.use_wtype:
                subprocess.run(["wtype", text], check=True, timeout=10)
            else:
                subprocess.run(
                    ["xdotool", "type", "--clearmodifiers", "--delay", "8", text],
                    check=True,
                    timeout=10,
                )
        except Exception as e:
            self._notify("Dictate Error", f"Could not type text: {e}")

    def _process_recording(self):
        audio = self._stop_recording()
        text  = self._transcribe(audio)
        if text:
            self._type_at_cursor(text)
            self._notify("Dictate", f'"{text}"')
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

    def _hotkey_needs_hold_threshold(self):
        """True when the hotkey is a bare key with no modifiers (e.g. plain Space).
        For bare keys, we wait HOLD_THRESHOLD_MS before recording starts so that
        quick taps pass through as normal keypresses without triggering dictation.
        """
        return not self._hotkey_mod_sets

    def _on_press(self, key):
        if not self.running:
            return False

        if key in self._ALL_MODS:
            self._mods_held.add(key)
            return

        if key == self._hotkey_key and self._mods_satisfied():
            if self._hotkey_needs_hold_threshold():
                # Bare-key mode: ignore OS key-repeat, start a hold timer
                if not self._space_held:
                    self._space_held = True
                    GLib.timeout_add(HOLD_THRESHOLD_MS, self._check_hold)
            else:
                # Modifier-combo mode: start recording immediately on press
                with self.lock:
                    if not self.hotkey_active and not self.is_recording:
                        self.hotkey_active = True
                        self._start_recording()

    def _check_hold(self):
        """Fires HOLD_THRESHOLD_MS after bare hotkey was pressed.
        If the key is still held, begin recording and undo the single space typed.
        """
        if self._space_held and not self.hotkey_active and not self.is_recording:
            with self.lock:
                if not self.hotkey_active and not self.is_recording:
                    self.hotkey_active = True
                    self._start_recording()
                    # Erase the one space that was typed on initial press
                    GLib.idle_add(self._undo_typed_space)
        return False  # don't repeat the timeout

    def _undo_typed_space(self):
        try:
            subprocess.run(["xdotool", "key", "BackSpace"], timeout=2, check=False)
        except Exception:
            pass

    def _on_release(self, key):
        if not self.running:
            return False

        if key in self._ALL_MODS:
            self._mods_held.discard(key)
            if self.hotkey_active and self.is_recording:
                self.hotkey_active = False
                threading.Thread(target=self._process_recording, daemon=True).start()
            return

        if key == self._hotkey_key:
            self._space_held = False
            with self.lock:
                if self.hotkey_active and self.is_recording:
                    self.hotkey_active = False
                    threading.Thread(target=self._process_recording, daemon=True).start()

    def _restart_key_listener(self):
        if self._key_listener:
            self._key_listener.stop()
        self._mods_held.clear()
        self._space_held = False
        self._key_listener = keyboard.Listener(
            on_press=self._on_press,
            on_release=self._on_release,
            suppress=False,
        )
        self._key_listener.start()

    # -- Startup --

    def _load_model_async(self):
        self._set_status("⏳ Loading model...", ICON_IDLE)
        self.model = WhisperModel(
            self.cfg.get("model", "tiny"),
            device="cpu",
            compute_type="int8",
        )
        hk = self._hotkey_label(self.cfg["hotkey"])
        self._set_status(f"🟢 Ready — Hold {hk} to dictate", ICON_LISTENING)
        self._notify("Dictate", f"Ready! Hold {hk} to dictate.")
        self._restart_key_listener()

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self._on_quit(None))
        signal.signal(signal.SIGINT,  lambda *_: self._on_quit(None))
        threading.Thread(target=self._load_model_async, daemon=True).start()
        Gtk.main()


def main():
    app = DictateApp()
    app.run()


if __name__ == "__main__":
    main()
