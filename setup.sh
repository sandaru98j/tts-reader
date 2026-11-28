#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
MODEL_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
VOICES_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

CONFIGURE_ZATHURA=false
for arg in "$@"; do
    case "$arg" in
        --zathura) CONFIGURE_ZATHURA=true ;;
        -h|--help)
            echo "Usage: ./setup.sh [--zathura]"
            echo "  --zathura   Also append keybindings to ~/.config/zathura/zathurarc"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

echo "==> Checking system dependencies..."
missing=()
for bin in python3 curl wl-paste zathura; do
    command -v "$bin" >/dev/null 2>&1 || missing+=("$bin")
done
if ! ldconfig -p 2>/dev/null | grep -q "libportaudio\.so"; then
    missing+=("portaudio")
fi
if ! command -v notify-send >/dev/null 2>&1; then
    echo "Note: 'notify-send' (libnotify) not found; desktop notifications will be skipped."
fi
if [ "${#missing[@]}" -gt 0 ]; then
    echo "Warning: missing system tools/libraries: ${missing[*]}"
    echo "On Arch Linux, install them with:"
    echo "  sudo pacman -S python curl zathura zathura-pdf-mupdf portaudio wl-clipboard libnotify"
fi

echo "==> Setting up Python virtual environment in $VENV_DIR..."
if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"

echo "==> Downloading Kokoro-82M ONNX model files (if missing)..."
if [ ! -f "$SCRIPT_DIR/kokoro-v1.0.onnx" ]; then
    curl -fSL --retry 10 --retry-delay 2 --retry-all-errors --speed-limit 20000 --speed-time 15 -C - \
        -o "$SCRIPT_DIR/kokoro-v1.0.onnx" "$MODEL_URL"
else
    echo "    kokoro-v1.0.onnx already present."
fi

if [ ! -f "$SCRIPT_DIR/voices-v1.0.bin" ]; then
    curl -fSL --retry 10 --retry-delay 2 --retry-all-errors -C - \
        -o "$SCRIPT_DIR/voices-v1.0.bin" "$VOICES_URL"
else
    echo "    voices-v1.0.bin already present."
fi

chmod +x "$SCRIPT_DIR/reader.py"

ZATHURA_SNIPPET=$(cat <<EOF

# Local TTS Reader (Kokoro-82M)
map <F8> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --file \"\$FILE\" --page \"\$PAGE\""
map [fullscreen] <F8> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --file \"\$FILE\" --page \"\$PAGE\""
map <F7> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --clip"
map [fullscreen] <F7> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --clip"
map <F9> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --stop"
map [fullscreen] <F9> exec "$VENV_DIR/bin/python $SCRIPT_DIR/reader.py --stop"
EOF
)

if [ "$CONFIGURE_ZATHURA" = true ]; then
    ZATHURA_CFG="${XDG_CONFIG_HOME:-$HOME/.config}/zathura/zathurarc"
    mkdir -p "$(dirname "$ZATHURA_CFG")"
    TARGET_CFG="$ZATHURA_CFG"
    if [ -L "$ZATHURA_CFG" ]; then
        TARGET_CFG="$(readlink -f "$ZATHURA_CFG")"
    fi
    touch "$TARGET_CFG"

    if ! grep -q "set selection-clipboard clipboard" "$TARGET_CFG"; then
        printf '\nset selection-clipboard clipboard\n' >> "$TARGET_CFG"
    fi

    if grep -q "# Local TTS Reader (Kokoro-82M)" "$TARGET_CFG"; then
        echo "==> Zathura TTS bindings already present in $TARGET_CFG (skipping)."
    else
        printf '%s\n' "$ZATHURA_SNIPPET" >> "$TARGET_CFG"
        echo "==> Added Zathura keybindings to $TARGET_CFG."
    fi
else
    echo
    echo "Add the following to ~/.config/zathura/zathurarc (or re-run with ./setup.sh --zathura):"
    echo "--------------------------------------------------------------------------------"
    echo "set selection-clipboard clipboard"
    echo "$ZATHURA_SNIPPET"
    echo "--------------------------------------------------------------------------------"
fi

echo "==> Done! Restart Zathura and press F8 to start reading."
