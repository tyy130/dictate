# dictate

> Hold to record. Release to type.

A light, offline voice-to-text app for Linux. Hold the hotkey, speak, release, and your words are typed at the cursor in any app. No cloud, no subscription. Powered by [faster-whisper](https://github.com/SYSTRAN/faster-whisper).

![dictate social preview](assets/social.png)

---

## v0.4.0: light but mighty

v0.4.0 is a rewrite focused on low resource use and reliability.

|             | v0.03                                                     | v0.4.0                                                      |
| ----------- | --------------------------------------------------------- | ----------------------------------------------------------- |
| Idle memory | two Whisper models kept loaded | ~18 MB, no model in the process |
| Idle work | mic stream, level meter and key hook always running | none: waits on one X event (0 CPU measured) |
| Model | loads and warms two models at login | a helper process loads it when you press the key (about 1 s, while you talk) and exits after 10 idle minutes, returning its memory |
| Network     | Hugging Face checks at start, cloud cleanup per dictation | fully offline                                               |
| Audio       | PortAudio stream                                          | short-lived `pw-record`, only while the key is held         |

Measured on a Ryzen 5 3500U: an 11 second clip transcribes in about 2.3 s with the `base` model (plus about 1 s to load the model on first use).

**Removed in v0.4.0:** the tray icon, live transcription overlay, live typing, and Space-hold mode. The v0.03 code is kept in `legacy/`.

---

## Features

- **Hold to dictate** with `Ctrl+Space` (default), `Ctrl+Shift+Space` or `F9`
- **Chimes** on start and stop, and a low tone when nothing was heard
- **Spoken punctuation** (optional): "comma", "period", "new line", "open quote"...
- **Filler stripping**: removes um, uh, er, ah, hmm
- **Silence and hallucination guard**: empty recordings type nothing instead of "Thank you."
- **Safe typing**: waits for you to let go of Ctrl/Shift/Alt so text never becomes shortcuts
- **Single instance**: a second copy refuses to start

---

## Requirements

| Dependency                        | Install                          |
| --------------------------------- | -------------------------------- |
| Python 3.10+                      | system                           |
| PipeWire (`pw-record`, `pw-play`) | `sudo apt install pipewire-bin`  |
| `xdotool` (X11)                   | `sudo apt install xdotool`       |
| `wtype` (Wayland, optional)       | `sudo apt install wtype`         |
| `libnotify` (error popups)        | `sudo apt install libnotify-bin` |

---

## Install

```bash
git clone https://github.com/tyy130/dictate.git
cd dictate
bash install.sh               # install only
bash install.sh --autostart   # also start at login
```

The installer creates `.venv`, installs packages, downloads the model once (so runtime stays offline) and writes a systemd user service.

```bash
systemctl --user start dictate.service    # start now
systemctl --user stop dictate.service     # stop
journalctl --user -u dictate -f           # or read dictate.log
```

---

## Configuration

`config.json` in the project folder. Restart the service after editing.

| Key                   | Default        | Notes                                                                                                                                   |
| --------------------- | -------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `hotkey`              | `"ctrl+space"` | `ctrl+space`, `ctrl+shift+space`, `f9`                                                                                                  |
| `model`               | `"base"`       | `tiny`, `base`, `small`; must be downloaded (the installer does this)                                                                   |
| `language`            | `"en"`         | any Whisper language code                                                                                                               |
| `idle_unload_minutes` | `10`           | free the model's memory after this long unused; `0` keeps it loaded                                                                     |
| `preferred_mics` | `["Live_Streamer_CAM"]` | mics to use when plugged in (part of the PipeWire source name, first match wins); otherwise the system default |
| `cpu_threads`         | `4`            | threads used while transcribing                                                                                                         |
| `beam_size`           | `5`            | lower is faster, higher is more accurate                                                                                                |
| `audio_feedback`      | `true`         | chimes                                                                                                                                  |
| `spoken_punctuation`  | `false`        | turn spoken words into punctuation                                                                                                      |
| `strip_fillers`       | `true`         | remove um/uh                                                                                                                            |
| `llm_cleanup`         | `false`        | optional OpenRouter fix-up pass (needs `OPENROUTER_API_KEY`); off by default because it rarely changed anything and adds a network call |

---

## Test without typing

```bash
.venv/bin/python dictate.py --file sample.wav
```

Transcribes a 16-bit WAV and prints the text and timings. Nothing is typed.

---

## How it works

```
press hotkey  -> chime, start pw-record, start loading the model in the background
release       -> stop recording, chime
              -> skip if too short or silent
              -> faster-whisper (int8, VAD filter, offline)
              -> spoken punctuation, filler strip, capitalize
              -> wait for modifier keys up, xdotool types at the cursor
10 min idle   -> model unloaded, memory returned
```

---

## License

MIT, see [LICENSE](LICENSE)

Built by [TACTICDEV](https://github.com/tyy130)
