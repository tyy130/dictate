#!/usr/bin/env python3
# ===============================================
#   _____ _   ___ _____ ___ ___ ___  _____   __
#  |_   _/_\ / __|_   _|_ _/ __|   \| __\ \ / /
#    | |/ _ \ (__  | |  | | (__| |) | _| \ V /
#    |_/_/ \_\___| |_| |___\___|___/|___| \_/
#                                        v0.4.0
# ===============================================
# Dictate: hold the hotkey, speak, release, and the words are typed at the cursor.
#
# v0.4.0 is a rewrite for "light but mighty":
#   - Idle process is Xlib + stdlib only. No GTK, no tray, no global key hook,
#     no open microphone. It sleeps in one blocking X event read.
#   - The Whisper model loads when you press the hotkey (overlapping with you
#     speaking) and is unloaded after `idle_unload_minutes` of no use.
#   - Audio comes from a short-lived `pw-record` process, not PortAudio.
#   - Fully offline: models load from the local cache only.
#   - Waits for modifier keys to be released before typing, so text never
#     turns into Ctrl+letter shortcuts.
#
# Legacy v0.03 (tray, live overlay, Space-hold mode) is kept in legacy/.

import argparse
import fcntl
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import wave

VERSION = "0.4.0"

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
LOG_FILE = os.path.join(APP_DIR, "dictate.log")
CACHE_DIR = os.environ.get("DICTATE_CACHE_DIR") or os.path.join(os.path.expanduser("~/.cache"), "dictate")
LOCK_FILE = os.path.join(CACHE_DIR, "dictate.lock")
ICON_FILE = os.path.join(APP_DIR, "icons", "dictate.svg")
STATE_FILE = os.path.join(CACHE_DIR, "state")   # read by the dictate@tacticdev applet

SAMPLE_RATE = 16000
MIN_SECONDS = 0.35          # shorter presses are treated as accidental
TAP_SECONDS = 0.30          # press+release faster than this counts as a tap
DOUBLE_TAP_WINDOW = 0.40    # second tap within this locks recording on
SILENCE_RMS = 0.004         # below this the recording is considered empty
MAX_LOG_BYTES = 512 * 1024

DEFAULT_CONFIG = {
    "hotkey": "ctrl+space",
    "model": "base",
    "language": "en",
    "audio_feedback": True,
    "spoken_punctuation": False,
    "strip_fillers": True,
    "idle_unload_minutes": 10,
    "max_locked_minutes": 10,
    "preferred_mics": ["Live_Streamer_CAM"],
    "cpu_threads": 4,
    "beam_size": 5,
    "llm_cleanup": False,
    "openrouter_api_key": "",
    "llm_model": "meta-llama/llama-3.3-70b-instruct:free",
}

# hotkey preset -> (modifier names, keysym name)
HOTKEY_PRESETS = {
    "ctrl+space": (("ctrl",), "space"),
    "ctrl+shift+space": (("ctrl", "shift"), "space"),
    "f9": ((), "F9"),
}

# Spoken-punctuation map, longer phrases before shorter ones
SPOKEN_PUNCT = [
    (r"\bnew paragraph\b", "\n\n"),
    (r"\bnew line\b", "\n"),
    (r"\bopen paren(?:thesis|theses)?\b", "__OPEN_PAREN__"),
    (r"\bclose paren(?:thesis|theses)?\b", "__CLOSE_PAREN__"),
    (r"\b(?:end|and) paren(?:thesis|theses)?\b", "__CLOSE_PAREN__"),
    (r"\bparen(?:thesis|theses)?\b", "__OPEN_PAREN__"),
    (r"\bopen quote\b", "__OPEN_QUOTE__"),
    (r"\bclose quote\b", "__CLOSE_QUOTE__"),
    (r"\b(?:end|and) quote\b", "__CLOSE_QUOTE__"),
    (r"\bquote\b", "__OPEN_QUOTE__"),
    (r"\bexclamation(?: point| mark)?\b", "!"),
    (r"\bquestion mark\b", "?"),
    (r"\bsemicolon\b", ";"),
    (r"\bellipsis\b", "..."),
    (r"\bcolon\b", ":"),
    (r"\bfull stop\b", "."),
    (r"\bperiod\b", "."),
    (r"\bcomma\b", ","),
    (r"\bdash\b", "—"),
    (r"\bhyphen\b", "-"),
]

# Only pure disfluencies, not content words like "literally"
FILLER_RE = re.compile(r"\b(um+|uh+|hmm+|er+|ah+)\b[,\s]*", re.IGNORECASE)

# Whisper's stock hallucinations on near-silence
HALLUCINATIONS = {
    "you", "thank you.", "thanks for watching!", "thank you for watching.",
    "bye.", "you.", ".", "thank you", "so",
}

LLM_SYSTEM_PROMPT = (
    "You fix speech-to-text transcripts. Correct misheard words, brand names and "
    "punctuation only when clearly wrong. Never add, remove or rephrase content. "
    "Reply with the corrected text only."
)


# ---------------------------------------------------------------------------
# Logging and config
# ---------------------------------------------------------------------------

_log_lock = threading.Lock()


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    with _log_lock:
        if sys.stderr.isatty():
            print(line, file=sys.stderr, flush=True)
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > MAX_LOG_BYTES:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass


def load_config():
    try:
        with open(CONFIG_FILE) as f:
            cfg = {**DEFAULT_CONFIG, **json.load(f)}
    except Exception:
        cfg = DEFAULT_CONFIG.copy()
    if cfg.get("hotkey") not in HOTKEY_PRESETS:
        log(f"Hotkey {cfg.get('hotkey')!r} is not supported in v{VERSION}, using ctrl+space")
        cfg["hotkey"] = "ctrl+space"
    return cfg


def set_state(state):
    """ready | recording | transcribing | off. Written atomically so the
    panel applet's file monitor never reads a half-written value."""
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(state)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def notify(title, body):
    if shutil.which("notify-send"):
        subprocess.Popen(
            ["notify-send", "-a", "Dictate", "-i", ICON_FILE, title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


# ---------------------------------------------------------------------------
# Text post-processing (pure, carried over from v0.03)
# ---------------------------------------------------------------------------

def format_spoken_punctuation(text):
    tokens = re.findall(
        r"__OPEN_QUOTE__|__CLOSE_QUOTE__|__OPEN_PAREN__|__CLOSE_PAREN__|[^\s]+",
        text,
    )
    parts = []
    attach_next = False
    for token in tokens:
        if token in ("__OPEN_QUOTE__", "__OPEN_PAREN__"):
            if parts and parts[-1] not in (" ", "\n", "("):
                parts.append(" ")
            parts.append('"' if token == "__OPEN_QUOTE__" else "(")
            attach_next = True
            continue
        if token in ("__CLOSE_QUOTE__", "__CLOSE_PAREN__"):
            while parts and parts[-1] == " ":
                parts.pop()
            parts.append('"' if token == "__CLOSE_QUOTE__" else ")")
            attach_next = False
            continue
        if parts and not attach_next and parts[-1] not in (" ", "\n", "(", '"'):
            parts.append(" ")
        parts.append(token)
        attach_next = False

    text = "".join(parts)
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r'"\s*,\s*', ', "', text)
    text = re.sub(r'"\s*([.?!])', r'\1"', text)
    text = re.sub(r'([.?!])"\s*[.?!]?', r'\1"', text)
    text = re.sub(r'\s+"\s+', ' "', text)
    text = re.sub(r'([,;:])"\b', r'\1 "', text)
    text = re.sub(r"\s{2,}", " ", text)
    return text


def post_process(text, cfg):
    if not text:
        return text
    if cfg.get("spoken_punctuation"):
        for pattern, replacement in SPOKEN_PUNCT:
            text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
        text = re.sub(r"\s+([,.!?;:])", r"\1", text)
        text = format_spoken_punctuation(text)
    if cfg.get("strip_fillers"):
        text = FILLER_RE.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = text.strip(" \t")
    for i, c in enumerate(text):
        if c.isalpha():
            text = text[:i] + c.upper() + text[i + 1:]
            break
    return text


def llm_cleanup(text, cfg):
    """Optional cloud fix-up. Off by default: in v0.03 it returned the text
    unchanged on every logged call while adding a network round trip."""
    if not text or not cfg.get("llm_cleanup"):
        return text
    key = (os.environ.get("OPENROUTER_API_KEY") or cfg.get("openrouter_api_key") or "").strip()
    if not key:
        return text
    import urllib.request
    body = json.dumps({
        "model": cfg.get("llm_model"),
        "temperature": 0,
        "max_tokens": 1024,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
    }).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            out = json.load(resp)["choices"][0]["message"]["content"].strip()
        if out and len(out) <= 2 * len(text) + 80:
            return out
    except Exception as exc:
        log(f"LLM cleanup skipped: {exc}")
    return text


# ---------------------------------------------------------------------------
# Speech-to-text engine: lazy load, idle unload
# ---------------------------------------------------------------------------

class Engine:
    """Loads Whisper and transcribes. Used inside the worker process (and by
    --file test mode), never inside the idle daemon."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._model = None

    def get(self):
        if self._model is None:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            from faster_whisper import WhisperModel
            started = time.monotonic()
            self._model = WhisperModel(
                self.cfg["model"],
                device="cpu",
                compute_type="int8",
                cpu_threads=int(self.cfg.get("cpu_threads") or 4),
                local_files_only=True,
            )
            log(f"Model {self.cfg['model']} loaded in {time.monotonic() - started:.1f}s")
        return self._model

    def transcribe(self, pcm_bytes):
        import numpy as np
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if audio.size < SAMPLE_RATE * MIN_SECONDS:
            return "", "too short"
        rms = float(np.sqrt(np.mean(audio ** 2)))
        if rms < SILENCE_RMS:
            return "", f"silence (rms={rms:.4f})"
        peak = float(np.max(np.abs(audio)))
        if peak > 0:
            audio = audio * min(0.9 / peak, 8.0)   # normalise quiet mics
        segments, _info = self.get().transcribe(
            audio,
            language=self.cfg.get("language") or None,
            beam_size=int(self.cfg.get("beam_size") or 5),
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
        if text.lower() in HALLUCINATIONS:
            return "", f"dropped likely hallucination {text!r}"
        return text, f"{audio.size / SAMPLE_RATE:.1f}s rms={rms:.4f} peak={peak:.2f}"


def worker_main(cfg):
    """`dictate.py --worker`: load the model, then answer requests on stdio.
    Request: 4-byte little-endian length + raw s16 PCM. Reply: one JSON line.
    Exits when stdin closes, which returns all of its memory to the system."""
    engine = Engine(cfg)
    out = sys.stdout
    try:
        engine.get()
        out.write(json.dumps({"ready": True}) + "\n")
    except Exception as exc:
        out.write(json.dumps({"error": f"model load failed: {exc}"}) + "\n")
        out.flush()
        return
    out.flush()
    inp = sys.stdin.buffer
    while True:
        header = inp.read(4)
        if len(header) < 4:
            return
        (size,) = struct.unpack("<I", header)
        pcm = inp.read(size)
        try:
            text, why = engine.transcribe(pcm)
            out.write(json.dumps({"text": text, "why": why}) + "\n")
        except Exception as exc:
            out.write(json.dumps({"error": repr(exc)}) + "\n")
        out.flush()


class WorkerClient:
    """Daemon side: starts the worker on demand, stops it after idle time."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._proc = None
        self._ready = None
        self._lock = threading.Lock()
        self._timer = None

    def preload(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
            if self._proc and self._proc.poll() is None:
                return
            self._proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**os.environ, "HF_HUB_OFFLINE": "1"},
            )
            self._ready = None

    def transcribe(self, pcm):
        self.preload()
        with self._lock:
            proc = self._proc
            try:
                if self._ready is None:
                    msg = json.loads(proc.stdout.readline() or '{"error": "worker exited"}')
                    if "error" in msg:
                        raise RuntimeError(msg["error"])
                    self._ready = True
                proc.stdin.write(struct.pack("<I", len(pcm)) + pcm)
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError("worker exited unexpectedly")
                msg = json.loads(line)
            except Exception:
                # Never reuse a worker whose pipe may be out of step
                self._proc = None
                if proc.poll() is None:
                    proc.kill()
                raise
        self._arm_idle_timer()
        if "error" in msg:
            raise RuntimeError(msg["error"])
        return msg["text"], msg["why"]

    def _arm_idle_timer(self):
        minutes = float(self.cfg.get("idle_unload_minutes") or 0)
        if minutes <= 0:
            return
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(minutes * 60, self.stop)
        self._timer.daemon = True
        self._timer.start()

    def stop(self):
        with self._lock:
            proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                proc.stdin.close()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            log("Model worker stopped after idle time, memory released")


# ---------------------------------------------------------------------------
# Audio: pw-record while the key is held, pre-rendered chimes
# ---------------------------------------------------------------------------

def pick_mic(preferred):
    """First available input whose name contains one of `preferred`
    (case-insensitive), else None for the system default. Checked on every
    press, so plugging the cam in or out just works."""
    if not preferred:
        return None
    try:
        out = subprocess.run(["pactl", "list", "short", "sources"],
                             capture_output=True, text=True, timeout=2).stdout
    except Exception:
        return None
    names = [line.split("\t")[1] for line in out.splitlines()
             if "\t" in line and ".monitor" not in line.split("\t")[1]]
    for want in preferred:
        for name in names:
            if want.lower() in name.lower():
                return name
    return None


def quick_empty_check(pcm):
    """Cheap pre-check in the daemon (stdlib only). Returns a reason string if
    the recording is too short or silent to be worth transcribing, else ''."""
    import array
    samples = array.array("h", pcm)
    if len(samples) < SAMPLE_RATE * MIN_SECONDS:
        return "too short"
    step = 4   # every 4th sample is plenty for a loudness estimate
    acc = sum(x * x for x in samples[::step])
    rms = math.sqrt(acc / max(1, len(samples[::step]))) / 32768
    if rms < SILENCE_RMS:
        return f"silence (rms={rms:.4f})"
    return ""


class Recorder:
    def __init__(self, cfg):
        self.cfg = cfg
        self._proc = None
        self._chunks = []
        self._reader = None

    def start(self):
        mic = pick_mic(self.cfg.get("preferred_mics") or [])
        if shutil.which("pw-record"):
            cmd = ["pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1",
                   "--format", "s16", "--latency", "20ms"]
            cmd += (["--target", mic] if mic else []) + ["-"]
        else:
            cmd = ["parecord", "--raw", f"--rate={SAMPLE_RATE}", "--channels=1",
                   "--format=s16le", "--latency-msec=20"]
            cmd += [f"--device={mic}"] if mic else []
        self.mic = mic or "default"
        self._chunks = []
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._reader = threading.Thread(target=self._read, daemon=True, name="mic")
        self._reader.start()

    def _read(self):
        stream = self._proc.stdout
        while True:
            chunk = stream.read(3200)
            if not chunk:
                break
            self._chunks.append(chunk)

    def stop(self):
        if not self._proc:
            return b""
        time.sleep(0.12)   # keep the tail of the last word
        self._proc.send_signal(signal.SIGINT)
        try:
            self._proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._reader.join(timeout=1.0)
        self._proc = None
        data = b"".join(self._chunks)
        return data[: len(data) - (len(data) % 2)]


def _render_chime(path, notes, volume):
    """Soft mallet tones (think tiny marimba): a sine fundamental plus faint
    overtones that die away quickly, a natural exponential ring-out and a
    touch of room echo. notes = [(Hz, start seconds), ...]; peak = volume."""
    rate = 44100
    ring = 0.16                      # seconds each note rings
    total = max(t for _, t in notes) + ring + 0.06
    buf = [0.0] * int(rate * total)
    partials = ((1.0, 1.0, 1.0), (2.0, 0.22, 2.2), (4.0, 0.06, 4.0))  # (ratio, level, decay speed)
    attack = int(rate * 0.004)
    for freq, start in notes:
        off = int(rate * start)
        for i in range(int(rate * ring)):
            t = i / rate
            a = 0.5 - 0.5 * math.cos(math.pi * i / attack) if i < attack else 1.0
            v = 0.0
            for ratio, level, speed in partials:
                v += level * math.exp(-t * speed / (ring / 5)) * math.sin(2 * math.pi * freq * ratio * t)
            buf[off + i] += a * v
    # light early reflections for a little air
    out = buf[:]
    for delay, gain in ((0.019, 0.18), (0.031, 0.12), (0.047, 0.07)):
        d = int(rate * delay)
        for i in range(d, len(buf)):
            out[i] += gain * buf[i - d]
    peak = max(abs(x) for x in out) or 1.0
    frames = b"".join(struct.pack("<h", int(volume * x / peak * 32767)) for x in out)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


# name -> (notes as (Hz, start s), peak volume). Start = rising fourth (E6->A6),
# stop = the same falling, nothing heard = two identical low Cs.
# Bump CHIME_VERSION after editing so the cached WAVs are re-rendered.
CHIME_VERSION = 7
CHIMES = {
    "up": ([(1318.5, 0.0), (1760.0, 0.075)], 0.03),
    "down": ([(1760.0, 0.0), (1318.5, 0.075)], 0.03),
    "empty": ([(523.25, 0.0), (523.25, 0.085)], 0.024),
    "lock": ([(2217.5, 0.0)], 0.022),
}


def chime(name, cfg):
    if not cfg.get("audio_feedback"):
        return
    path = os.path.join(CACHE_DIR, f"chime-v{CHIME_VERSION}-{name}.wav")
    if not os.path.exists(path):
        _render_chime(path, *CHIMES[name])
    player = shutil.which("pw-play") or shutil.which("paplay")
    if player:
        subprocess.Popen([player, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# Typing at the cursor (X11 via xdotool; Wayland via wtype/ydotool)
# ---------------------------------------------------------------------------

def type_text(text, display=None):
    if not text:
        return
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wtype"):
        subprocess.run(["wtype", text], check=False, timeout=15)
        return
    if display is not None:
        _wait_modifiers_released(display)
    # Paste instead of typing: xdotool's per-key events can arrive out of order
    # in some apps (terminals, Electron), scrambling the text.
    if shutil.which("xclip") and _paste_text(text):
        return
    for i, line in enumerate(text.split("\n")):
        if i:
            subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], check=False, timeout=5)
        if line:
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "6", "--", line],
                           check=False, timeout=30)


TERMINAL_HINTS = ("term", "rex", "kitty", "alacritty", "konsole", "tilix", "xterm",
                  "wezterm", "foot", "terminator", "ghostty", "guake", "tilda", "urxvt")


def _active_window_class():
    try:
        wid = subprocess.run(["xdotool", "getactivewindow"], capture_output=True,
                             text=True, timeout=2).stdout.strip()
        out = subprocess.run(["xprop", "-id", wid, "WM_CLASS"], capture_output=True,
                             text=True, timeout=2).stdout
        return out.lower()
    except Exception:
        return ""


def _clipboard(op, data=None):
    cmd = ["xclip", "-selection", "clipboard"]
    if op == "get":
        targets = subprocess.run(cmd + ["-o", "-t", "TARGETS"], capture_output=True,
                                 text=True, timeout=2).stdout
        if "UTF8_STRING" not in targets and "text/plain" not in targets:
            return None  # empty, or an image/file we can't restore: leave it alone
        return subprocess.run(cmd + ["-o"], capture_output=True, timeout=2).stdout
    # xclip stays running to serve the selection; don't wait for it.
    p = subprocess.Popen(cmd + ["-i"], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p.communicate(data, timeout=2)
    return True


def _paste_text(text):
    try:
        saved = _clipboard("get")
        _clipboard("set", text.encode())
        time.sleep(0.05)
        cls = _active_window_class()
        combo = "ctrl+shift+v" if any(h in cls for h in TERMINAL_HINTS) else "ctrl+v"
        subprocess.run(["xdotool", "key", "--clearmodifiers", combo], check=False, timeout=5)
        if saved is not None:
            # Give the app time to read the clipboard before restoring it.
            threading.Timer(0.6, _clipboard, args=("set", saved)).start()
        return True
    except Exception as e:
        log(f"Paste failed, falling back to typing: {e!r}")
        return False


def _wait_modifiers_released(display, timeout=1.0):
    from Xlib import XK
    names = ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R", "Super_L", "Super_R")
    codes = [display.keysym_to_keycode(XK.string_to_keysym(n)) for n in names]
    codes = [c for c in codes if c]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        keymap = display.query_keymap()
        if not any(keymap[c // 8] & (1 << (c % 8)) for c in codes):
            return
        time.sleep(0.02)


# ---------------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------------

class Dictate:
    def __init__(self, cfg):
        from Xlib import X, XK, display as xdisplay
        self.X = X
        self.cfg = cfg
        self.engine = WorkerClient(cfg)
        self.recorder = Recorder(cfg)
        self.display = xdisplay.Display()          # event thread only
        self.type_display = xdisplay.Display()     # worker thread only
        self.root = self.display.screen().root
        mods, keysym = HOTKEY_PRESETS[cfg["hotkey"]]
        self.keycode = self.display.keysym_to_keycode(XK.string_to_keysym(keysym))
        mask = 0
        for m in mods:
            mask |= {"ctrl": X.ControlMask, "shift": X.ShiftMask, "alt": X.Mod1Mask}[m]
        self.mask = mask
        self.recording = False
        self.locked = False
        self.lock_deadline = 0.0
        self._started_at = 0.0
        self.busy = threading.Lock()   # one transcription at a time

    def grab(self):
        from Xlib import error as xerror
        X = self.X
        catch = xerror.CatchError(xerror.BadAccess)
        # Also grab with NumLock (Mod2) and CapsLock (Lock) on, or the key dies
        for extra in (0, X.Mod2Mask, X.LockMask, X.Mod2Mask | X.LockMask):
            self.root.grab_key(self.keycode, self.mask | extra, True,
                               X.GrabModeAsync, X.GrabModeAsync, onerror=catch)
        self.display.sync()
        if catch.get_error():
            raise RuntimeError(f"{self.cfg['hotkey']} is already taken by another app "
                               "(change 'hotkey' in config.json)")

    def run(self):
        X = self.X
        self.grab()
        set_state("ready")
        log(f"Dictate v{VERSION} ready: hold {self.cfg['hotkey']} to dictate "
            f"(model {self.cfg['model']}, loads on first use)")
        pending = None
        mode = "idle"            # idle | hold | locked
        pressed_at = 0.0
        ignore_release = False   # swallow the release of the press that locked/stopped
        while True:
            if pending:
                ev, pending = pending, None
            else:
                timeout = None
                if mode == "locked":
                    timeout = max(0.0, self.lock_deadline - time.monotonic())
                ev = self._next_event(timeout)
                if ev is None:   # locked recording hit its time cap
                    log("Locked recording reached its time limit, stopping")
                    mode = "idle"
                    self._stop()
                    continue
            press = ev.type == X.KeyPress and ev.detail == self.keycode
            release = ev.type == X.KeyRelease and ev.detail == self.keycode
            if release:
                repeat, nxt = self._peek_autorepeat(ev)
                if repeat:
                    if mode == "idle":
                        # Not holding anything, so this "repeat" is really a fresh
                        # press: when X switches keyboard maps (xremap's virtual
                        # keyboard, XTest), a stray Release arrives just before the
                        # Press with the same timestamp. Handle the press.
                        pending = nxt
                    continue
                pending = nxt
            if mode == "idle" and press:
                self._start()
                if self.recording:
                    mode, pressed_at = "hold", time.monotonic()
            elif mode == "hold" and release:
                if time.monotonic() - pressed_at < TAP_SECONDS:
                    # a quick tap: is a second tap coming (double-tap = lock)?
                    nxt = self._next_event(DOUBLE_TAP_WINDOW)
                    if nxt is not None and nxt.type == X.KeyRelease and nxt.detail == self.keycode:
                        nxt = self._next_event(0.05)   # stray Release before the 2nd press
                    if nxt is not None and nxt.type == X.KeyPress and nxt.detail == self.keycode:
                        mode, ignore_release = "locked", True
                        self._lock()
                        continue
                    pending = nxt
                    mode = "idle"
                    self._stop(discard=True)   # lone quick tap: accidental
                    continue
                mode = "idle"
                self._stop()
            elif mode == "locked" and press:
                mode, ignore_release = "idle", True
                self._stop()
            elif release and ignore_release:
                ignore_release = False

    def _next_event(self, timeout):
        """Next X event, or None if `timeout` seconds pass first (None = wait forever)."""
        if timeout is None or self.display.pending_events():
            return self.display.next_event()
        import select
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.display.fileno()], [], [], left)
            if ready and self.display.pending_events():
                return self.display.next_event()

    def _lock(self):
        minutes = float(self.cfg.get("max_locked_minutes") or 10)
        self.lock_deadline = time.monotonic() + minutes * 60
        # let the start ticks finish, then a third, higher tick confirms the lock
        delay = max(0.0, 0.17 - (time.monotonic() - self._started_at))
        threading.Timer(delay, chime, args=("lock", self.cfg)).start()
        self.locked = True
        set_state("locked")
        log(f"Recording locked on (press {self.cfg['hotkey']} again to stop, max {minutes:g} min)")

    def _peek_autorepeat(self, release):
        """Held keys send Release+Press pairs with the same timestamp. Returns
        (is_repeat, event_to_handle_next). Only hotkey events reach us (grab)."""
        self.display.sync()
        time.sleep(0.004)
        if self.display.pending_events():
            nxt = self.display.next_event()
            if nxt.type == self.X.KeyPress and nxt.detail == release.detail and nxt.time == release.time:
                return True, nxt
            return False, nxt
        return False, None

    def _start(self):
        self.recording = True
        self.engine.preload()
        try:
            self.recorder.start()
        except Exception as exc:
            self.recording = False
            set_state("ready")
            log(f"Mic error: {exc}")
            notify("Dictate", f"Could not open the microphone: {exc}")
            return
        chime("up", self.cfg)
        self._started_at = time.monotonic()
        set_state("recording")
        log(f"Recording from {self.recorder.mic}")

    def _stop(self, discard=False):
        self.recording = False
        self.locked = False
        pcm = self.recorder.stop()
        empty = "single tap" if discard else quick_empty_check(pcm)
        if empty:
            # Nothing to transcribe: play only the "nothing heard" tone
            chime("empty", self.cfg)
            set_state("ready")
            log(f"Skipped: {empty}")
            return
        chime("down", self.cfg)
        self._stop_chime_at = time.monotonic()
        set_state("transcribing")
        threading.Thread(target=self._process, args=(pcm,), daemon=True, name="transcribe").start()

    def _process(self, pcm):
        try:
            self._process_inner(pcm)
        finally:
            set_state("locked" if self.locked else "recording" if self.recording else "ready")

    def _process_inner(self, pcm):
        with self.busy:
            started = time.monotonic()
            try:
                raw, why = self.engine.transcribe(pcm)
            except Exception as exc:
                log(f"Transcribe failed: {exc!r}")
                notify("Dictate", f"Transcription failed: {exc}")
                return
            text = llm_cleanup(post_process(raw, self.cfg), self.cfg)
            log(f"Transcribed in {time.monotonic() - started:.2f}s ({why}): {len(text)} chars")
            if not text:
                # don't overlap the stop tone still ringing
                wait = 0.35 - (time.monotonic() - getattr(self, "_stop_chime_at", 0))
                if wait > 0:
                    time.sleep(wait)
                chime("empty", self.cfg)
                return
            if text[-1] in ".!?":
                text += " "
            try:
                type_text(text, self.type_display)
            except Exception as exc:
                log(f"Typing failed: {exc!r}")
                notify("Dictate", f"Could not type the text: {exc}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def single_instance():
    os.makedirs(CACHE_DIR, exist_ok=True)
    fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Dictate is already running.", file=sys.stderr)
        sys.exit(1)
    return fh


def transcribe_file(path, cfg):
    """Test mode: transcribe a WAV and print the text instead of typing it."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            sys.exit("WAV must be 16-bit PCM")
        rate, channels = w.getframerate(), w.getnchannels()
        data = w.readframes(w.getnframes())
    import numpy as np
    audio = np.frombuffer(data, dtype=np.int16)
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1).astype(np.int16)
    if rate != SAMPLE_RATE:
        idx = np.linspace(0, len(audio) - 1, int(len(audio) * SAMPLE_RATE / rate))
        audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.int16)
    engine = Engine(cfg)
    t0 = time.monotonic()
    engine.get()
    t1 = time.monotonic()
    raw, why = engine.transcribe(audio.tobytes())
    t2 = time.monotonic()
    print(post_process(raw, cfg))
    print(f"[load {t1 - t0:.2f}s, transcribe {t2 - t1:.2f}s, {why}]", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Hold a hotkey, speak, release: text is typed at the cursor.")
    parser.add_argument("--file", help="transcribe a 16-bit WAV and print it (test mode, types nothing)")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="version", version=f"dictate {VERSION}")
    args = parser.parse_args()

    cfg = load_config()
    os.makedirs(CACHE_DIR, exist_ok=True)
    if args.worker:
        worker_main(cfg)
        return
    if args.file:
        transcribe_file(args.file, cfg)
        return

    _lock = single_instance()  # noqa: F841 (held for process lifetime)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # At login the service can start before the X session is reachable; wait.
    from Xlib import display as xdisplay
    for _ in range(60):
        try:
            xdisplay.Display().close()
            break
        except Exception:
            time.sleep(1)
    try:
        Dictate(cfg).run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log(f"Fatal: {exc!r}")
        notify("Dictate stopped", str(exc))
        raise
    finally:
        set_state("off")


if __name__ == "__main__":
    main()
