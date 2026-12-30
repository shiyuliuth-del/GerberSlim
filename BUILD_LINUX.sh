#!/usr/bin/env bash
set -euo pipefail

# Offline one-click Linux PyInstaller build script for GerberSlim.
# Output binary name strictly matches the Windows exe prefix (GerberSlim_Vxx).
# Strictly offline: never invokes package downloads or network access.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ ! -f "$SCRIPT_DIR/VERSION" ]]; then
    echo "[ERR] VERSION file not found in $SCRIPT_DIR" >&2
    exit 1
fi

VERSION="$(tr -d ' \t\r\n' < "$SCRIPT_DIR/VERSION")"
if [[ ! "$VERSION" =~ ^V[0-9]+$ ]]; then
    echo "[ERR] VERSION must be in Vxx format (for example V30), got: '$VERSION'" >&2
    exit 1
fi

# Auto-detect Python interpreter (respecting PYTHON override and local venvs).
PY=""
if [[ -n "${PYTHON:-}" ]]; then
    if [[ -x "$PYTHON" ]] || command -v "$PYTHON" >/dev/null 2>&1; then
        PY="$PYTHON"
    else
        echo "[ERR] Specified PYTHON interpreter is not executable: $PYTHON" >&2
        exit 1
    fi
else
    for candidate in \
        "${VIRTUAL_ENV:-}/bin/python" \
        "$SCRIPT_DIR/.venv/bin/python" \
        "$SCRIPT_DIR/venv/bin/python" \
        "$SCRIPT_DIR/../.venv/bin/python" \
        "$SCRIPT_DIR/../venv/bin/python"
    do
        if [[ -n "$candidate" && -x "$candidate" ]]; then
            PY="$candidate"
            break
        fi
    done
    if [[ -z "$PY" ]]; then
        if command -v python3 >/dev/null 2>&1; then
            PY="$(command -v python3)"
        elif command -v python >/dev/null 2>&1; then
            PY="$(command -v python)"
        fi
    fi
fi

if [[ -z "$PY" ]]; then
    echo "[ERR] Python 3 interpreter not found. Activate a virtual environment or set PYTHON=/path/to/python3." >&2
    exit 1
fi

echo "[INFO] Project dir : $SCRIPT_DIR"
echo "[INFO] Version     : $VERSION"
echo "[INFO] Python      : $PY ($("$PY" --version 2>&1))"

# Verify PyInstaller and required runtime packages offline (no downloads).
"$PY" - <<'PYEOF'
import importlib
import sys

required = [
    ("PyInstaller", "pyinstaller"),
    ("PyQt5", "PyQt5"),
    ("psutil", "psutil"),
    ("numpy", "numpy"),
    ("shapely", "shapely"),
    ("gdstk", "gdstk"),
]
missing = []
for mod, pkg in required:
    try:
        importlib.import_module(mod)
    except Exception as exc:
        missing.append(f"{pkg} ({exc})")

if missing:
    print("[ERR] Missing offline Python dependencies:", file=sys.stderr)
    for item in missing:
        print(f"  - {item}", file=sys.stderr)
    print(
        "[ERR] Please install these packages into your local Python / .venv "
        "from your offline wheelhouse before running BUILD_LINUX.sh.",
        file=sys.stderr,
    )
    sys.exit(1)

import PyInstaller
print(f"[INFO] PyInstaller : {PyInstaller.__version__}")
PYEOF

TARGET_NAME="GerberSlim_${VERSION}"
TARGET_PATH="$SCRIPT_DIR/dist/${TARGET_NAME}"

# Remove older Linux GerberSlim_V* artifacts in dist/ while preserving Windows .exe files.
if [[ -d "$SCRIPT_DIR/dist" ]]; then
    shopt -s nullglob
    for old in "$SCRIPT_DIR/dist"/GerberSlim_V*; do
        if [[ -f "$old" ]]; then
            case "$old" in
                *.exe|*.EXE)
                    echo "[INFO] Keeping Windows binary: $(basename "$old")"
                    ;;
                *)
                    echo "[INFO] Cleaning old Linux artifact: $(basename "$old")"
                    rm -f "$old"
                    ;;
            esac
        fi
    done
    shopt -u nullglob
fi

echo "[INFO] Running offline PyInstaller build via GerberSlim.spec ..."
"$PY" -m PyInstaller --noconfirm --clean "$SCRIPT_DIR/GerberSlim.spec"

if [[ ! -f "$TARGET_PATH" ]]; then
    echo "[ERR] Expected Linux binary not found after build: $TARGET_PATH" >&2
    exit 1
fi

chmod +x "$TARGET_PATH"

echo "[INFO] Build complete: $TARGET_PATH"
ls -lh "$TARGET_PATH"
