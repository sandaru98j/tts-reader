#!/usr/bin/env python3
"""Local, offline book-to-speech reader using Kokoro-82M (ONNX).

Supports reading PDF/EPUB files continuously page-by-page via PyMuPDF
and reading highlighted text from the Wayland clipboard via wl-paste.
Designed for seamless integration with Zathura on Wayland/Hyprland.
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Iterator

import numpy as np
import onnxruntime as ort
import psutil
import pymupdf
import sounddevice as sd
from kokoro_onnx import Kokoro

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_MODEL = BASE_DIR / "kokoro-v1.0.onnx"
DEFAULT_VOICES = BASE_DIR / "voices-v1.0.bin"
PID_FILE = Path("/tmp/zathura_tts.pid")
LOG_FILE = Path("/tmp/zathura_tts.log")

DEFAULT_VOICE = "af_heart"
DEFAULT_SPEED = 1.05
DEFAULT_LANG = "en-us"
NOTIFY_REPLACE_ID = "94821"

# Abbreviations that should not trigger sentence breaks.
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
    "fig", "no", "vol", "ch", "p", "pp", "inc", "ltd", "co", "rev",
    "gen", "col", "lt", "sgt", "capt", "jan", "feb", "mar", "apr",
    "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "eg",
    "ie", "e.g", "i.e", "u.s", "u.k", "ph.d", "m.d",
}

_LIGATURES = str.maketrans({
    "\u00a0": " ",
    "\u200b": "",
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
})

_ISOLATED_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-–—•·|]*\s*\d{1,5}\s*[-–—•·|]*|(?:page|p\.?)\s*\d{1,5}(?:\s*(?:of|/)\s*\d{1,5})?)\s*$",
    re.IGNORECASE,
)

_HYPHEN_BREAK_RE = re.compile(r"([A-Za-z])[-‐\u00ad][ \t]*\n[ \t]*([A-Za-z])")
_SENTENCE_END_PUNCT_RE = re.compile(r"[.!?:;…][\"”’)\]]*$")
_SENTENCE_CANDIDATE_RE = re.compile(r"([.!?]+[\"”’)\]]*)(\s+)")


def _log(message: str) -> None:
    """Append a timestamped diagnostic message to /tmp/zathura_tts.log."""
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as fp:
            fp.write(f"[{ts}] [pid={os.getpid()}] {message}\n")
    except OSError:
        pass


def _notify(message: str, urgency: str = "normal") -> None:
    """Send a non-blocking desktop notification if notify-send is available."""
    try:
        subprocess.Popen(
            [
                "notify-send",
                "-a", "TTS Reader",
                "-e",
                "-r", NOTIFY_REPLACE_ID,
                "-t", "2500",
                "-u", urgency,
                "TTS Reader",
                message,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _is_reader_process(pid: int) -> bool:
    """Return True if pid is alive and looks like an instance of this reader script."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False

    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        cmdline = cmdline_path.read_bytes().decode("utf-8", errors="ignore")
    except OSError:
        return False

    script_name = Path(__file__).name
    return script_name in cmdline


def _read_pid() -> int | None:
    try:
        raw = PID_FILE.read_text(encoding="utf-8").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def _unlink_pid_if_matches(expected_pid: int) -> None:
    if _read_pid() == expected_pid:
        try:
            PID_FILE.unlink()
        except FileNotFoundError:
            pass


def write_pid_file() -> None:
    tmp_path = PID_FILE.with_name(f"{PID_FILE.name}.{os.getpid()}.tmp")
    tmp_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    os.replace(tmp_path, PID_FILE)


def stop_existing() -> bool:
    """Stop a currently running reader process if present. Returns True if one was stopped."""
    pid = _read_pid()
    if pid is None or pid == os.getpid():
        return False

    if not _is_reader_process(pid):
        _unlink_pid_if_matches(pid)
        return False

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _unlink_pid_if_matches(pid)
        return False

    # Wait up to 2 seconds for graceful shutdown.
    for _ in range(40):
        time.sleep(0.05)
        if not _is_reader_process(pid):
            _unlink_pid_if_matches(pid)
            return True

    # Fallback to SIGKILL if still alive.
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    for _ in range(10):
        time.sleep(0.05)
        if not _is_reader_process(pid):
            break

    _unlink_pid_if_matches(pid)
    return True


def read_clipboard(use_regular_first: bool = False) -> str:
    """Read highlighted/copied text on Wayland via wl-paste.

    Defaults to trying primary selection (`wl-paste --primary`) first and
    falling back to the regular clipboard (`wl-paste`) if primary is empty.
    """
    commands = (
        [["wl-paste", "--no-newline"], ["wl-paste", "--primary", "--no-newline"]]
        if use_regular_first
        else [["wl-paste", "--primary", "--no-newline"], ["wl-paste", "--no-newline"]]
    )

    for cmd in commands:
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except FileNotFoundError:
            print("Error: 'wl-paste' not found. Install 'wl-clipboard'.", file=sys.stderr)
            return ""
        except subprocess.TimeoutExpired:
            continue

        if res.returncode == 0 and res.stdout.strip():
            return res.stdout

    return ""


def clean_text(raw: str) -> str:
    """Clean extracted PDF/EPUB or clipboard text for natural speech synthesis."""
    if not raw:
        return ""

    text = raw.replace("\r\n", "\n").replace("\r", "\n").translate(_LIGATURES)

    # Strip isolated page numbers while preserving blank lines (paragraph boundaries).
    cleaned_lines: list[str] = []
    for line in text.split("\n"):
        if line.strip() and _ISOLATED_PAGE_NUM_RE.match(line):
            continue
        cleaned_lines.append(line)
    text = "\n".join(cleaned_lines)

    # Fix hyphenated line breaks across wrapped lines.
    text = _HYPHEN_BREAK_RE.sub(r"\1\2", text)

    # Collapse hard line wraps within paragraphs while keeping paragraph breaks.
    paragraphs: list[str] = []
    for para in re.split(r"\n[ \t]*\n+", text):
        collapsed = re.sub(r"\s+", " ", para).strip()
        if not collapsed:
            continue
        if not _SENTENCE_END_PUNCT_RE.search(collapsed):
            collapsed += "."
        paragraphs.append(collapsed)

    return "\n".join(paragraphs)


def _split_long_sentence(sentence: str, max_chars: int) -> list[str]:
    """Split an overly long sentence on clause boundaries or spaces."""
    if len(sentence) <= max_chars:
        return [sentence]

    chunks: list[str] = []
    remaining = sentence.strip()
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = -1
        for sep in ("; ", ": ", " — ", " – ", ", ", ") "):
            idx = window.rfind(sep)
            if idx >= max_chars // 3:
                split_at = idx + len(sep)
                break
        if split_at == -1:
            idx = window.rfind(" ")
            split_at = idx + 1 if idx > 0 else max_chars

        part = remaining[:split_at].strip()
        if part:
            chunks.append(part)
        remaining = remaining[split_at:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks


def split_sentences(text: str, max_chars: int = 180) -> list[str]:
    """Split cleaned text into speakable sentences while avoiding abbreviation false splits."""
    sentences: list[str] = []

    for para in text.splitlines():
        para = para.strip()
        if not para:
            continue

        start = 0
        for match in _SENTENCE_CANDIDATE_RE.finditer(para):
            punct = match.group(1)
            end = match.end(1)
            candidate = para[start:end].strip()

            # Check if the period belongs to an abbreviation, initial, or decimal.
            if punct.startswith("."):
                last_word_match = re.search(r"([A-Za-z0-9.]+)\.$", candidate)
                if last_word_match:
                    token = last_word_match.group(1).lower()
                    # Single-letter initial (e.g., "J.") or known abbreviation.
                    if token in _ABBREVIATIONS or (len(token) == 1 and token.isalpha()):
                        continue

            if candidate and re.search(r"[A-Za-z0-9]", candidate):
                sentences.extend(_split_long_sentence(candidate, max_chars))
            start = match.end()

        tail = para[start:].strip()
        if tail and re.search(r"[A-Za-z0-9]", tail):
            sentences.extend(_split_long_sentence(tail, max_chars))

    return sentences


def iter_document_sentences(file_path: Path, start_page: int) -> Iterator[str]:
    """Yield cleaned sentences continuously from start_page (1-indexed) to the end of the document."""
    if not file_path.is_file():
        raise FileNotFoundError(f"Document not found: {file_path}")

    with pymupdf.open(str(file_path)) as doc:
        total_pages = len(doc)
        if total_pages == 0:
            return
        if start_page < 1 or start_page > total_pages:
            raise ValueError(
                f"Page {start_page} is out of range (document has {total_pages} pages)."
            )

        for page_idx in range(start_page - 1, total_pages):
            raw_text = doc[page_idx].get_text("text")
            cleaned = clean_text(raw_text)
            for sentence in split_sentences(cleaned):
                yield sentence


def _with_fast_first_chunk(sentences: Iterator[str], first_max_chars: int = 85) -> Iterator[str]:
    """Keep the opening chunk short so first audio begins within ~1-2 seconds on CPU."""
    first = True
    for sentence in sentences:
        if first and len(sentence) > first_max_chars:
            first = False
            for part in _split_long_sentence(sentence, first_max_chars):
                yield part
        else:
            first = False
            yield sentence


def _load_kokoro(model_path: Path, voices_path: Path) -> Kokoro:
    """Load Kokoro with ONNX Runtime tuned to physical CPU cores."""
    opts = ort.SessionOptions()
    phys_cores = psutil.cpu_count(logical=False) or max(1, (os.cpu_count() or 2) // 2)
    opts.intra_op_num_threads = phys_cores
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    session = ort.InferenceSession(
        str(model_path),
        sess_options=opts,
        providers=["CPUExecutionProvider"],
    )
    return Kokoro.from_session(session, str(voices_path))


def speak_sentences(
    sentences: Iterator[str],
    model_path: Path,
    voices_path: Path,
    voice: str,
    speed: float,
    lang: str,
    stop_event: threading.Event,
) -> bool:
    """Synthesize and play sentences using a producer-consumer pipeline for low latency.

    Returns True if at least one sentence was spoken, False if the iterator was empty.
    """
    sentence_stream = _with_fast_first_chunk(sentences)
    try:
        first_sentence = next(sentence_stream)
    except StopIteration:
        return False

    def _chained() -> Iterator[str]:
        yield first_sentence
        yield from sentence_stream

    kokoro = _load_kokoro(model_path, voices_path)
    if voice not in kokoro.voices:
        available = ", ".join(kokoro.get_voices()[:10])
        raise ValueError(f"Voice '{voice}' not found. Example voices: {available} ...")
    voice_style = kokoro.get_voice_style(voice)

    audio_queue: queue.Queue[tuple[np.ndarray, int] | None] = queue.Queue(maxsize=3)
    producer_error: list[BaseException] = []

    def producer() -> None:
        try:
            for sentence in _chained():
                if stop_event.is_set():
                    break
                try:
                    samples, sample_rate = kokoro.create(
                        sentence,
                        voice=voice_style,
                        speed=speed,
                        lang=lang,
                        trim=True,
                    )
                except ValueError:
                    # Skip chunks that yield empty phonemes (e.g., stray symbols).
                    continue

                if samples is None or len(samples) == 0:
                    continue

                audio = np.asarray(samples, dtype=np.float32)
                if audio.ndim > 1:
                    audio = audio.reshape(-1)

                while not stop_event.is_set():
                    try:
                        audio_queue.put((audio, sample_rate), timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except BaseException as exc:  # noqa: BLE001
            producer_error.append(exc)
        finally:
            while True:
                try:
                    audio_queue.put(None, timeout=0.05)
                    break
                except queue.Full:
                    if stop_event.is_set():
                        try:
                            audio_queue.get_nowait()
                        except queue.Empty:
                            pass

    worker = threading.Thread(target=producer, daemon=True)
    worker.start()

    stream: sd.OutputStream | None = None
    block_frames = 2048
    spoke_any = False

    try:
        while not stop_event.is_set():
            try:
                item = audio_queue.get(timeout=0.05)
            except queue.Empty:
                continue

            if item is None:
                break

            audio, sample_rate = item
            if stream is None:
                stream = sd.OutputStream(
                    samplerate=sample_rate,
                    channels=1,
                    dtype="float32",
                )
                stream.start()

            spoke_any = True
            # Add a brief natural pause after trimmed sentence audio.
            pause = np.zeros(int(sample_rate * 0.12), dtype=np.float32)
            padded = np.concatenate((audio, pause))

            for offset in range(0, len(padded), block_frames):
                if stop_event.is_set():
                    break
                chunk = padded[offset : offset + block_frames]
                stream.write(chunk.reshape(-1, 1))
    finally:
        was_stopped = stop_event.is_set()
        stop_event.set()
        if stream is not None:
            try:
                stream.abort() if was_stopped else stream.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
        worker.join(timeout=1.0)

    if producer_error and not was_stopped:
        raise producer_error[0]

    return spoke_any


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline PDF/EPUB and Wayland clipboard reader using Kokoro-82M (ONNX)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--file",
        type=Path,
        help="Path to a PDF or EPUB file to read continuously page-by-page.",
    )
    mode.add_argument(
        "--clip",
        action="store_true",
        help="Read currently highlighted text from Wayland primary clipboard (wl-paste --primary).",
    )
    mode.add_argument(
        "--stop",
        action="store_true",
        help="Stop any currently speaking reader process and exit.",
    )
    parser.add_argument(
        "--page",
        type=int,
        default=1,
        help="1-indexed starting page when using --file (default: 1).",
    )
    parser.add_argument(
        "--clipboard",
        action="store_true",
        help="When used with --clip, prefer regular Wayland clipboard over primary selection.",
    )
    parser.add_argument(
        "--voice",
        default=DEFAULT_VOICE,
        help=f"Kokoro voice name (default: {DEFAULT_VOICE}).",
    )
    parser.add_argument(
        "--speed",
        type=float,
        default=DEFAULT_SPEED,
        help=f"Speech speed between 0.5 and 2.0 (default: {DEFAULT_SPEED}).",
    )
    parser.add_argument(
        "--lang",
        default=DEFAULT_LANG,
        help=f"Phonemizer language code (default: {DEFAULT_LANG}).",
    )
    parser.add_argument(
        "--model",
        type=Path,
        default=DEFAULT_MODEL,
        help=f"Path to kokoro ONNX model (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--voices",
        type=Path,
        default=DEFAULT_VOICES,
        help=f"Path to voices binary file (default: {DEFAULT_VOICES}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _log(f"invoked with argv={argv if argv is not None else sys.argv[1:]}")
    args = parse_args(argv)

    if args.stop:
        stopped = stop_existing()
        _log(f"--stop completed (stopped={stopped})")
        if stopped:
            _notify("Stopped reading")
        return 0

    # Toggle behavior: if already speaking, cleanly stop the previous instance and exit.
    if stop_existing():
        _log("toggled off existing reader process")
        _notify("Stopped reading")
        return 0

    if not args.file and not args.clip:
        print("Error: specify --file <path>, --clip, or --stop.", file=sys.stderr)
        return 2

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    my_pid = os.getpid()
    write_pid_file()

    try:
        if args.clip:
            raw = read_clipboard(use_regular_first=args.clipboard)
            cleaned = clean_text(raw)
            sentences = split_sentences(cleaned)
            if not sentences:
                msg = "No speakable text found in clipboard."
                _log(msg)
                _notify(msg, urgency="low")
                print(msg, file=sys.stderr)
                return 0
            _notify("Reading selection...")
            sentence_iter: Iterator[str] = iter(sentences)
        else:
            _notify(f"Reading {args.file.name} (page {args.page})...")
            sentence_iter = iter_document_sentences(args.file, args.page)

        spoke = speak_sentences(
            sentences=sentence_iter,
            model_path=args.model,
            voices_path=args.voices,
            voice=args.voice,
            speed=args.speed,
            lang=args.lang,
            stop_event=stop_event,
        )
        if not spoke and not stop_event.is_set():
            msg = "No readable text found (scanned/image-only PDF?)."
            _log(msg)
            _notify(msg, urgency="low")
            print(msg, file=sys.stderr)
        return 0
    except KeyboardInterrupt:
        stop_event.set()
        return 0
    except Exception as exc:  # noqa: BLE001
        _log(f"ERROR: {exc}\n{traceback.format_exc()}")
        _notify(f"Error: {exc}", urgency="critical")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        _unlink_pid_if_matches(my_pid)


if __name__ == "__main__":
    raise SystemExit(main())
