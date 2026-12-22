"""Single-file runtime status/log writer.

The log lives next to the packaged executable by default.  It is truncated at
every application start so the delivery only ever leaves one ``GerberSlim.log``
file; there is no rotation and no per-session suffix.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from typing import Optional

from . import __version__


LOG_FILENAME = "GerberSlim.log"
_ENV_PATH = "GERBERSLIM_LOG_PATH"


def _software_dir() -> str:
    from .autoconfig import software_config_dir
    return software_config_dir()


def default_log_path() -> str:
    override = os.environ.get(_ENV_PATH)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(_software_dir(), LOG_FILENAME)


def _candidate_paths() -> list[str]:
    override = os.environ.get(_ENV_PATH)
    if override:
        return [os.path.abspath(os.path.expanduser(override))]
    candidates = [os.path.join(_software_dir(), LOG_FILENAME)]
    try:
        candidates.append(os.path.join(os.getcwd(), LOG_FILENAME))
    except OSError:
        pass
    candidates.append(os.path.join(tempfile.gettempdir(), LOG_FILENAME))
    # Preserve order while removing duplicates.
    seen: set[str] = set()
    out: list[str] = []
    for candidate in candidates:
        normalized = os.path.normpath(os.path.abspath(candidate))
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


class RunLog:
    """Thread-safe, truncating, single-file run log."""

    def __init__(self, path: Optional[str] = None):
        self.path: Optional[str] = os.path.abspath(path) if path else None
        self._fp = None
        self._lock = threading.Lock()

    def open(self) -> "RunLog":
        candidates = [os.path.abspath(self.path)] if self.path else _candidate_paths()
        for candidate in candidates:
            try:
                parent = os.path.dirname(candidate) or "."
                os.makedirs(parent, exist_ok=True)
                fp = open(candidate, "w", encoding="utf-8", buffering=1)
            except OSError:
                continue
            self.path = candidate
            self._fp = fp
            self.write("=" * 72, stamp=False)
            self.write(f"GerberSlim {__version__} run log", stamp=False)
            self.write(f"started={time.strftime('%Y-%m-%d %H:%M:%S')}", stamp=False)
            self.write(f"log={candidate}", stamp=False)
            self.write("=" * 72, stamp=False)
            return self
        self._fp = None
        return self

    @property
    def available(self) -> bool:
        return self._fp is not None

    def write(self, message: str = "", level: str = "INFO", *, stamp: bool = True) -> None:
        fp = self._fp
        if fp is None:
            return
        text = "" if message is None else str(message)
        lines = text.splitlines() or [""]
        stamp_text = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            try:
                if text == "":
                    fp.write("\n")
                    fp.flush()
                    return
                for line in lines:
                    if stamp:
                        fp.write(f"{stamp_text} [{level}] {line}\n")
                    else:
                        fp.write(f"{line}\n")
                fp.flush()
            except (OSError, ValueError):
                # A closed full disk must never crash compression.
                self._fp = None

    def status(self, state: str, detail: str = "") -> None:
        text = f"STATUS {state}"
        if detail:
            text += f" · {detail}"
        self.write(text, level="STATUS")

    def close(self) -> None:
        fp = self._fp
        self._fp = None
        if fp is not None:
            try:
                fp.flush()
                fp.close()
            except (OSError, ValueError):
                pass
