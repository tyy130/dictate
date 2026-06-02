# dictate

> Hold to record. Release to type.

A lightweight, offline voice-to-text app for Linux. Hold your hotkey, speak, release — your words appear at the cursor, anywhere on screen. No cloud. No subscription. Powered by [faster-whisper](https://github.com/SYSTRAN/faster-whisper).

![dictate social preview](assets/social.png)

---

## Features

- **Smart spacebar** — hold 400 ms to record; a quick tap passes through as a normal space
- **Configurable hotkey** — `Space`, `Ctrl+Space`, `Ctrl+Shift+Space`, or `F9`
- **Audio feedback** — distinct tones on start and stop
- **Spoken punctuation** — say "comma", "period", "new line", "open quote", etc.
- **Filler word stripping** — silently removes _um_, _uh_, _er_, _ah_, _hmm_
- **Real-time level meter** — live mic bar in the system tray label
- **Wayland + X11** — `wtype` on Wayland, `xdotool` on X11
- **Fully offline** — runs on-device with the Whisper `tiny` model (~40 MB)

---

## Requirements

| Dependency                   | Install                                                   |
| ---------------------------- | --------------------------------------------------------- |
| Python 3.10+                 | system                                                    |
| GNOME AppIndicator extension | `gnome-extensions enable ubuntu-appindicators@ubuntu.com` |
| `xdotool` (X11)              | `sudo apt install xdotool`                                |
| `wtype` (Wayland)            | `sudo apt install wtype`                                  |
| `libnotify`                  | `sudo apt install libnotify-bin`                          |
| Microphone                   | —                                                         |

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
| Hold `Space` (≥ 400 ms) | Start recording (beep)                  |
| Release                 | Stop, transcribe, type at cursor        |
| Quick tap `Space`       | Normal space — passed through untouched |

Right-click the tray icon to change settings without restarting.

---

## Configuration

Saved to `config.json` in the project directory. All settings are also accessible from the tray menu.

| Key                  | Default   | Options                                            |
| -------------------- | --------- | -------------------------------------------------- |
| `hotkey`             | `"space"` | `space` · `ctrl+space` · `ctrl+shift+space` · `f9` |
| `model`              | `"tiny"`  | `tiny` · `base` · `small` · `medium`               |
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
    → xdotool / wtype types result at cursor
```

---

## License

MIT — see [LICENSE](LICENSE)

---

Built by [TacticDev](https://github.com/tyy130)
