#!/usr/bin/env python3
"""X11 Space tap/hold helper for Dictate.

This process owns the low-level X11 key grab so Xlib failures cannot crash the
GTK tray app. It prints "hold" when Space is held long enough and "release" on
release after a hold. Quick taps are converted back into a normal space here.

Stdin protocol (for live typing while Space is held):
  "pause"  -> ungrab Space so the parent can inject text containing spaces;
              replies "paused"
  "resume" -> regrab, re-sync against the physical key state (the user may
              have released mid-pause), replies "resumed"

While Space is held we disable its autorepeat so an ungrabbed pause window
doesn't leak repeated spaces into the focused app.
"""

import os
import select
import subprocess
import sys
import time

from Xlib import X, XK, display, error


HOLD_THRESHOLD_SECONDS = 0.18
POLL_SECONDS = 0.02
RELEASE_CONFIRM_SECONDS = 0.04


class SpaceGrabber:
    def __init__(self):
        self.display = display.Display()
        self.root = self.display.screen().root
        self.keycodes = {
            "space": self.display.keysym_to_keycode(XK.string_to_keysym("space")),
        }
        self.masks = [0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask]
        self.paused = False
        self.state = {
            key: {
                "held": False,
                "hold_sent": False,
                "press_started_at": 0.0,
                "release_candidate_at": 0.0,
            }
            for key in self.keycodes
        }

    def grab(self):
        for keycode in self.keycodes.values():
            for mask in self.masks:
                self.root.grab_key(
                    keycode,
                    mask,
                    False,
                    X.GrabModeAsync,
                    X.GrabModeAsync,
                )
        self.display.sync()

    def ungrab(self):
        for keycode in self.keycodes.values():
            for mask in self.masks:
                self.root.ungrab_key(keycode, mask)
        self.display.sync()

    def set_space_autorepeat(self, enabled):
        try:
            self.display.change_keyboard_control(
                key=self.keycodes["space"],
                auto_repeat_mode=(
                    X.AutoRepeatModeOn if enabled else X.AutoRepeatModeOff
                ),
            )
            self.display.sync()
        except Exception:
            pass

    def close(self):
        try:
            self.set_space_autorepeat(True)
            self.ungrab()
        except Exception:
            pass
        self.display.close()

    def emit(self, message):
        print(message, flush=True)

    def space_physically_down(self):
        try:
            keymap = self.display.query_keymap()
            kc = self.keycodes["space"]
            return bool(keymap[kc // 8] & (1 << (kc % 8)))
        except Exception:
            return True  # assume still held on failure

    def type_space(self):
        self.ungrab()
        try:
            result = subprocess.run(
                ["xdotool", "type", "--clearmodifiers", " "],
                check=False,
                capture_output=True,
                text=True,
                timeout=1,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "unknown").strip()
                self.emit(f"log space tap failed: {detail}")
        finally:
            self.grab()

    def handle_press(self, key):
        state = self.state[key]
        state["release_candidate_at"] = 0.0
        if state["held"]:
            return
        state["held"] = True
        state["hold_sent"] = False
        state["press_started_at"] = time.monotonic()

    def handle_release(self, key):
        state = self.state[key]
        if not state["held"]:
            return
        state["release_candidate_at"] = time.monotonic()

    def maybe_confirm_release(self):
        for key, state in self.state.items():
            if (
                not state["held"]
                or not state["release_candidate_at"]
                or time.monotonic() - state["release_candidate_at"] < RELEASE_CONFIRM_SECONDS
            ):
                continue

            was_hold = state["hold_sent"]
            state["held"] = False
            state["hold_sent"] = False
            state["release_candidate_at"] = 0.0
            if key == "space":
                self.set_space_autorepeat(True)
                if was_hold:
                    self.emit("release")
                else:
                    self.type_space()

    def maybe_emit_hold(self):
        for key, state in self.state.items():
            if (
                state["held"]
                and not state["hold_sent"]
                and not state["release_candidate_at"]
                and time.monotonic() - state["press_started_at"] >= HOLD_THRESHOLD_SECONDS
            ):
                state["hold_sent"] = True
                if key == "space":
                    # No autorepeat while held: a paused (ungrabbed) window
                    # must not leak repeated spaces into the focused app
                    self.set_space_autorepeat(False)
                    self.emit("hold")

    def handle_command(self, command):
        if command == "pause" and not self.paused:
            self.ungrab()
            self.paused = True
            self.emit("paused")
        elif command == "resume" and self.paused:
            self.grab()
            self.paused = False
            self.sync_after_resume()
            self.emit("resumed")

    def sync_after_resume(self):
        """The user may have released Space while we were ungrabbed."""
        state = self.state["space"]
        if not state["held"]:
            return
        if self.space_physically_down():
            return
        was_hold = state["hold_sent"]
        state["held"] = False
        state["hold_sent"] = False
        state["release_candidate_at"] = 0.0
        self.set_space_autorepeat(True)
        if was_hold:
            self.emit("release")

    def run(self):
        self.grab()
        stdin_fd = sys.stdin.fileno()
        while True:
            self.maybe_emit_hold()
            self.maybe_confirm_release()
            ready, _, _ = select.select(
                [self.display.fileno(), stdin_fd], [], [], POLL_SECONDS
            )
            if stdin_fd in ready:
                line = sys.stdin.readline()
                if not line:
                    return 0  # parent exited
                self.handle_command(line.strip())
            if self.display.fileno() not in ready:
                continue
            while self.display.pending_events():
                event = self.display.next_event()
                # Non-key events (e.g. MappingNotify) have no .detail —
                # touching it raises AttributeError and killed the loop.
                if event.type not in (X.KeyPress, X.KeyRelease):
                    continue
                if self.paused:
                    continue
                detail = getattr(event, "detail", None)
                for key, keycode in self.keycodes.items():
                    if detail != keycode:
                        continue
                    if event.type == X.KeyPress:
                        self.handle_press(key)
                    elif event.type == X.KeyRelease:
                        self.handle_release(key)
                    break


def main():
    if os.environ.get("WAYLAND_DISPLAY"):
        print("error Wayland is not supported for Space grab", flush=True)
        return 2

    grabber = None
    try:
        grabber = SpaceGrabber()
        return grabber.run() or 0
    except error.BadAccess:
        print("error Space is already grabbed by another app", flush=True)
        return 3
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"error {exc}", flush=True)
        return 1
    finally:
        if grabber:
            grabber.close()


if __name__ == "__main__":
    raise SystemExit(main())
