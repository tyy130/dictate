# dictate

> Hold to record. Release to type.

A lightweight, offline voice-to-text app for Linux. Hold your hotkey, speak, release — your words appear at the cursor, anywhere on screen. No cloud. No subscription. Powered by [faster-whisper](https://github.com/SYSTRAN/faster-whisper).

![dictate social preview](assets/social.png)

---

## Features

- **Smart spacebar** — tap for a normal space, hold to record
- **Configurable hotkey** — choose `Space`, `F9`, or a modifier combo from the tray menu
- **Audio feedback** — distinct tones on start and stop
- **Spoken punctuation** — say "comma", "period", "new line", "open quote", etc.
- **Filler word stripping** — silently removes _um_, _uh_, _er_, _ah_, _hmm_
- **Real-time level meter** — live mic bar in the system tray label
- **Wayland + X11** — prefers `ydotool` when available, otherwise `wtype` on Wayland and `xdotool` on X11
- **Fully offline** — runs on-device with the Whisper `base` model by default

---

## Requirements

| Dependency                   | Install                                                   |
| ---------------------------- | --------------------------------------------------------- |
| Python 3.10+                 | system                                                    |
| GNOME AppIndicator extension | `gnome-extensions enable ubuntu-appindicators@ubuntu.com` |
| `ydotool` + `ydotoold`        | `sudo apt install ydotool ydotoold`                       |
| `xdotool` (X11)              | `sudo apt install xdotool`                                |
| `wtype` (Wayland)            | `sudo apt install wtype`                                  |
| `libnotify`                  | `sudo apt install libnotify-bin`                          |
| Microphone                   | —                                                         |

If you launch `ydotoold` manually, make sure the live socket is reachable by your user session. Dictate checks that before enabling the backend.

---

## Install

```bash
git clone https://github.com/tyy130/dictate.git
cd dictate
bash install.sh
```

Installs dependencies, creates a `.venv`, registers in GNOME app menu, and adds itself to autostart. Launches immediately.

---

## Usage

| Action                  | Result                                  |
| ----------------------- | --------------------------------------- |
| Tap `Space`             | Type a normal space                     |
| Hold `Space`            | Start recording (beep)                  |
| Release                 | Stop, transcribe, type at cursor        |
| Change hotkey in tray   | Use `Space`, `F9`, `Ctrl+Space`, or `Ctrl+Shift+Space` |

Right-click the tray icon to change settings without restarting.

---

## Configuration

Saved to `config.json` in the project directory. All settings are also accessible from the tray menu.

| Key                  | Default   | Options                                            |
| -------------------- | --------- | -------------------------------------------------- |
| `hotkey`             | `"space"` | `space` · `f9` · `ctrl+space` · `ctrl+shift+space` |
| `model`              | `"base"`       | `tiny` · `base` · `small` · `medium`        |
| `audio_feedback`     | `true`    | `true` / `false`                                   |
| `spoken_punctuation` | `true`    | `true` / `false`                                   |
| `strip_fillers`      | `true`    | `true` / `false`                                   |
| `language`           | `"en"`    | any Whisper language code                          |

Larger models are more accurate but slower. `tiny` is recommended for real-time use.

---

## How it works

```
hold hotkey
    → beep (880 Hz)
    → open mic stream (sounddevice)
    → buffer raw PCM audio

release hotkey
    → close stream, beep (440 Hz)
    → faster-whisper transcribes audio
    → post_process(): spoken punctuation → filler strip → capitalize
    → ydotool / xdotool / wtype types result at cursor
```

---

## License

MIT — see [LICENSE](LICENSE)

---

Built by [TacticDev](https://github.com/tyy130)
