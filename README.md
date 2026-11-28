# Zathura Offline TTS Reader (Kokoro-82M)

A local, offline book-to-speech reader powered by [Kokoro-82M (ONNX)](https://github.com/thewh1teagle/kokoro-onnx), designed to integrate directly with **Zathura** on **Arch Linux (Wayland / Hyprland)**.

## Features
- **100% offline & local** neural TTS using `kokoro-onnx` (`af_heart` voice at `1.05x` speed by default).
- **PDF & EPUB support** via `pymupdf`, reading continuously page-by-page starting from your current Zathura page.
- **Highlighted text mode** using Wayland's `wl-paste` (`--primary` with automatic fallback to regular clipboard).
- **Natural text cleanup**: rejoins hyphenated line breaks (`-\n`), collapses hard line wraps, strips isolated page numbers, normalizes PDF ligatures, and avoids false sentence splits on abbreviations (`Dr.`, `Mr.`, `U.S.`, etc.).
- **Low-latency sentence streaming**: splits the opening clause short and synthesizes upcoming sentences in a background thread into a single `sounddevice` stream so playback starts quickly without gaps or clicks.
- **Clean toggle & stop**: tracks the active reader via `/tmp/zathura_tts.pid` so pressing `F8` or `F7` while speaking immediately stops playback, plus an explicit `--stop` flag.
- **Desktop notifications & logs**: sends non-blocking `notify-send` status updates and writes diagnostics to `/tmp/zathura_tts.log`.

## Prerequisites (Arch Linux)
```bash
sudo pacman -S python curl zathura zathura-pdf-mupdf portaudio wl-clipboard libnotify
```

## Quick Setup
```bash
git clone https://github.com/sandaru98j/tts-reader.git ~/tts-reader
cd ~/tts-reader
./setup.sh --zathura
```

`setup.sh` will:
1. Create `.venv` and install Python dependencies from `requirements.txt`.
2. Download `kokoro-v1.0.onnx` (~311 MB) and `voices-v1.0.bin` (~27 MB) from the `kokoro-onnx` v1.0 release.
3. With `--zathura`, ensure `set selection-clipboard clipboard` and the `<F8>`/`<F7>`/`<F9>` keybindings are added to `~/.config/zathura/zathurarc` (preserving symlinks if you manage dotfiles with GNU Stow).

Restart Zathura after setup so it loads the new keybindings.

## Zathura Keybindings
Bound in both `normal` and `[fullscreen]` modes (without touching default Vim navigation keys):

| Key | Action |
| --- | --- |
| `F8` | Read continuously from current page (press again to stop) |
| `F7` | Read highlighted/copied text (press again to stop) |
| `F9` | Stop speaking |

> **Wayland clipboard tip:** With `set selection-clipboard clipboard`, Zathura writes mouse selections to the regular clipboard (`wl-paste`) instead of `PRIMARY` (`wl-paste --primary`). `--clip` checks `wl-paste --primary` first and falls back to `wl-paste`. If stale text in `PRIMARY` from another app ever gets read instead of your Zathura selection, pass `--clipboard` alongside `--clip` in your `<F7>` binding.

## CLI Usage
```bash
# Read a PDF or EPUB starting from page 12
.venv/bin/python reader.py --file "/path/to/book.pdf" --page 12

# Read highlighted text from Wayland clipboard
.venv/bin/python reader.py --clip

# Stop current playback
.venv/bin/python reader.py --stop

# Customize voice or speed
.venv/bin/python reader.py --file book.epub --page 1 --voice af_bella --speed 1.1
```

## Troubleshooting
- Check `/tmp/zathura_tts.log` for invocation arguments and any runtime errors.
- If pressing `F8` produces no notification and nothing in `/tmp/zathura_tts.log`, restart Zathura to reload `zathurarc`, or check if your laptop's Fn-lock requires `Fn + F8`.
- Image-only (scanned) PDFs without an embedded text layer will show a `"No readable text found"` notification.
