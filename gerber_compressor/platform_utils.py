"""Cross-platform path, stdio, environment, and executable helpers.

Keeps Windows 10 behavior 100% intact while guaranteeing clean execution on
Linux desktop and headless (no-DISPLAY) servers as well as PyInstaller
single-file bundles.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Mapping, Optional


IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
IS_MACOS = sys.platform == "darwin"

BLAS_THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)

_TRUTHY = ("1", "true", "yes", "on", "y", "是", "开启", "启用", "开")
_FALSY = ("", "0", "false", "no", "off", "n", "否", "关闭", "禁用", "关")


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller (or similar) frozen binary."""
    return bool(getattr(sys, "frozen", False))


def software_dir() -> Path:
    """Return the directory alongside the executable (frozen) or repo root (source).

    When frozen, always resolves ``Path(sys.executable).resolve().parent`` and
    never falls back to ``sys._MEIPASS`` or ``os.getcwd()``.
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def software_dir_str() -> str:
    """String form of :func:`software_dir`."""
    return str(software_dir())


def env_flag(name: str, default: bool = False) -> bool:
    """Parse a boolean environment variable."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    token = raw.strip().lower()
    if token in _TRUTHY:
        return True
    if token in _FALSY:
        return False
    return default


def has_gui_display(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return False on Linux when neither DISPLAY nor WAYLAND_DISPLAY is set.

    An explicit ``QT_QPA_PLATFORM`` override (e.g. ``offscreen`` in GUI tests)
    is respected so callers intentionally requesting an offscreen Qt backend
    are not blocked.
    """
    if not IS_LINUX:
        return True
    source = os.environ if env is None else env
    if (source.get("DISPLAY") or "").strip():
        return True
    if (source.get("WAYLAND_DISPLAY") or "").strip():
        return True
    if (source.get("QT_QPA_PLATFORM") or "").strip():
        return True
    return False


def configure_stdio_utf8() -> None:
    """Best-effort UTF-8 + line-buffered reconfiguration of stdout/stderr."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconf = getattr(stream, "reconfigure", None)
        if reconf is None:
            continue
        try:
            reconf(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def prepare_multiprocessing_env(*, force_single_thread: bool = False) -> None:
    """Prevent PyInstaller onefile re-extraction and BLAS thread oversubscription.

    Must be called after ``multiprocessing.freeze_support()`` and before
    creating ``ProcessPoolExecutor`` workers.  When DieShiftWorkbench launches
    GerberSlim as a PyInstaller onefile child, ``PYINSTALLER_RESET_ENVIRONMENT``
    may be inherited; removing it stops spawned pool workers from unpacking the
    onefile archive again into duplicate temp directories.
    """
    os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    for var in BLAS_THREAD_ENV_VARS:
        if force_single_thread:
            os.environ[var] = "1"
        else:
            os.environ.setdefault(var, "1")


def configure_worker_blas_threads() -> None:
    """Force single-threaded BLAS/OpenMP and clear PyInstaller reset flag."""
    prepare_multiprocessing_env(force_single_thread=True)


def sanitized_subprocess_env(
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Return an environment cleaned of PyInstaller library-path pollution.

    When a PyInstaller single-file Linux binary launches external tools (such
    as ``xdg-open``, KLayout, or companion executables), inheriting
    ``LD_LIBRARY_PATH`` / ``QT_PLUGIN_PATH`` pointing into ``sys._MEIPASS``
    frequently causes the child to load mismatched ``libQt`` / ``libstdc++`` /
    ``libssl`` libraries and crash.
    """
    cleaned = dict(os.environ if env is None else env)
    meipass_raw = getattr(sys, "_MEIPASS", None)
    meipass_norm = (
        os.path.normpath(os.path.abspath(str(meipass_raw)))
        if meipass_raw
        else None
    )

    def _is_meipass_entry(entry: str) -> bool:
        if not entry or not meipass_norm:
            return False
        norm = os.path.normpath(os.path.abspath(entry))
        return norm == meipass_norm or norm.startswith(meipass_norm + os.sep)

    # Restore LD_LIBRARY_PATH from LD_LIBRARY_PATH_ORIG if PyInstaller saved it;
    # otherwise filter out any _MEIPASS directory entries.
    if "LD_LIBRARY_PATH_ORIG" in cleaned:
        orig = cleaned.pop("LD_LIBRARY_PATH_ORIG")
        if orig:
            cleaned["LD_LIBRARY_PATH"] = orig
        else:
            cleaned.pop("LD_LIBRARY_PATH", None)
    elif "LD_LIBRARY_PATH" in cleaned and meipass_norm:
        parts = [
            p for p in cleaned["LD_LIBRARY_PATH"].split(os.pathsep)
            if p and not _is_meipass_entry(p)
        ]
        if parts:
            cleaned["LD_LIBRARY_PATH"] = os.pathsep.join(parts)
        else:
            cleaned.pop("LD_LIBRARY_PATH", None)

    # Strip PyInstaller internal markers.
    cleaned.pop("_MEIPASS2", None)
    for key in [k for k in cleaned if k.startswith("_PYI_")]:
        cleaned.pop(key, None)

    # Clean Qt plugin / QML paths pointing into _MEIPASS or injected by PyInstaller.
    for qt_var in ("QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QML_IMPORT_PATH"):
        orig_key = f"{qt_var}_ORIG"
        if orig_key in cleaned:
            orig_val = cleaned.pop(orig_key)
            if orig_val:
                cleaned[qt_var] = orig_val
            else:
                cleaned.pop(qt_var, None)
        elif qt_var in cleaned:
            if meipass_norm:
                parts = [
                    p for p in cleaned[qt_var].split(os.pathsep)
                    if p and not _is_meipass_entry(p)
                ]
                if parts:
                    cleaned[qt_var] = os.pathsep.join(parts)
                else:
                    cleaned.pop(qt_var, None)
            elif is_frozen():
                cleaned.pop(qt_var, None)

    return cleaned


def ensure_executable_bit(path: Path) -> bool:
    """On POSIX, ensure a file has user execute permission (+x) if needed."""
    if IS_WINDOWS:
        return path.is_file()
    try:
        if not path.is_file():
            return False
        mode = path.stat().st_mode
        if not (mode & 0o111):
            os.chmod(path, mode | 0o755)
        return os.access(path, os.X_OK)
    except OSError:
        return False


def _looks_like_posix_executable(path: Path) -> bool:
    """Return True if *path* starts with an ELF magic header or shebang."""
    try:
        with open(path, "rb") as fp:
            head = fp.read(4)
        return head.startswith(b"\x7fELF") or head.startswith(b"#!")
    except OSError:
        return False


def find_companion_executable(
    directory: str | Path,
    base_name: str,
) -> Optional[Path]:
    """Locate a companion executable in *directory* across Windows and Linux.

    On Windows, searches ``<base_name>.exe`` and versioned ``<base_name>_V*.exe``.
    On Linux/POSIX, searches both extensionless ``<base_name>`` /
    ``<base_name>_V*`` AND ``.exe``-suffixed ELF binaries, automatically
    ensuring ``+x`` permission on matched Linux executables.
    """
    root = Path(directory)
    if not root.is_dir():
        return None
    stem = base_name[:-4] if base_name.lower().endswith(".exe") else base_name
    if IS_WINDOWS:
        direct = root / f"{stem}.exe"
        if direct.is_file():
            return direct
        matches = sorted(
            (p for p in root.iterdir()
             if p.is_file() and p.name.lower().startswith(stem.lower())
             and p.suffix.lower() == ".exe"),
            reverse=True,
        )
        return matches[0] if matches else None

    # Linux / POSIX: accept exact extensionless, exact .exe (Linux ELF), or
    # versioned matches (preferring extensionless over .exe when both exist).
    for exact in (root / stem, root / f"{stem}.exe"):
        if exact.is_file() and (
            os.access(exact, os.X_OK) or _looks_like_posix_executable(exact)
        ):
            ensure_executable_bit(exact)
            return exact

    candidates: list[Path] = []
    for p in sorted(root.iterdir(), reverse=True):
        if not p.is_file():
            continue
        low = p.name.lower()
        if not low.startswith(stem.lower()):
            continue
        if low.endswith((".json", ".log", ".txt", ".py", ".spec", ".bat", ".md", ".zip")):
            continue
        if os.access(p, os.X_OK) or _looks_like_posix_executable(p):
            candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.suffix.lower() == ".exe", p.name), reverse=False)
    chosen = candidates[0]
    ensure_executable_bit(chosen)
    return chosen


def open_in_file_manager(path: str | Path) -> bool:
    """Open a file's parent directory (or directory itself) in the OS file manager."""
    target = Path(path).resolve()
    folder = target if target.is_dir() else target.parent
    if not folder.is_dir():
        return False
    if IS_WINDOWS:
        try:
            os.startfile(str(folder))  # type: ignore[attr-defined]
            return True
        except Exception:
            return False
    if IS_MACOS:
        opener = shutil.which("open")
        if not opener:
            return False
        try:
            subprocess.Popen(
                [opener, str(folder)],
                env=sanitized_subprocess_env(),
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False
    # Linux / other POSIX: only attempt xdg-open when a display is present.
    if not has_gui_display():
        return False
    opener = shutil.which("xdg-open")
    if not opener:
        return False
    try:
        subprocess.Popen(
            [opener, str(folder)],
            env=sanitized_subprocess_env(),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False
