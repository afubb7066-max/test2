# -*- coding: utf-8 -*-
"""
Filesystem helpers:
  * Windows long-path support (\\?\\ prefix)  — fix #11
  * repo path validation (no .. / absolute / reserved names) — fix #6
  * sparse temp file + fsync before rename (power-loss safety) — fix #12
  * atomic JSON state files
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import threading

WINDOWS = sys.platform.startswith("win")

# ---------------------------------------------------------------- long paths

def longpath(path: str) -> str:
    """Add the \\\\?\\ prefix on Windows so >260 char paths work (fix #11)."""
    if not WINDOWS:
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):          # UNC share -> \\?\UNC\server\share\...
        return "\\\\?\\UNC" + p[1:]
    return "\\\\?\\" + p


def fopen(path: str, mode: str, **kw):
    return open(longpath(path), mode, **kw)


def fstat_size(path: str) -> int:
    try:
        return os.stat(longpath(path)).st_size
    except OSError:
        return -1


def fexists(path: str) -> bool:
    return os.path.exists(longpath(path))


def fmakedirs(path: str, exist_ok: bool = True) -> None:
    os.makedirs(longpath(path), exist_ok=exist_ok)


def fremove(path: str) -> None:
    try:
        os.remove(longpath(path))
    except FileNotFoundError:
        pass


def freplace(src: str, dst: str) -> None:
    os.replace(longpath(src), longpath(dst))


def frename(src: str, dst: str) -> str:
    """Rename without overwriting; add a readable ``.1``, ``.2`` suffix."""
    candidate = dst
    n = 1
    while fexists(candidate):
        candidate = f"{dst}.{n}"
        n += 1
    os.rename(longpath(src), longpath(candidate))
    return candidate


def disk_free_bytes(path: str) -> int:
    try:
        return shutil.disk_usage(path).free
    except Exception:
        return 0


# ------------------------------------------------------- path sanitization (fix #6)

_RESERVED = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]|COM¹|LPT¹)$", re.IGNORECASE)
_FORBIDDEN = set('<>:"|?*') | {chr(c) for c in range(32)}


def sanitize_component(name: str) -> str:
    """Sanitize one path component for Windows+POSIX safety (fix #6)."""
    name = name.strip()
    out = []
    for ch in name:
        if ch in _FORBIDDEN:
            out.append("_")
        else:
            out.append(ch)
    name = "".join(out).rstrip(" .") or "_"
    if _RESERVED.match(name):
        name = "_" + name
    if len(name) > 180:
        stem, ext = os.path.splitext(name)
        name = stem[:180 - len(ext)] + ext
    return name


class UnsafePath(Exception):
    pass


def safe_parts(rel_path: str) -> list:
    """Validate a repo-relative path and return safe components.

    Rejects absolute paths, drive letters, `..`, empty parts.
    Remaining components are sanitized (fix #6).
    """
    raw = (rel_path or "").strip().replace("\\", "/")
    # Check before stripping slashes: stripping first would turn /etc/passwd
    # into a seemingly safe relative path.
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise UnsafePath(f"absolute path not allowed: {rel_path!r}")
    rel = raw.strip("/")
    if not rel:
        raise UnsafePath("empty path")
    parts = []
    for part in rel.split("/"):
        if part in ("", ".",):
            continue
        if part == "..":
            raise UnsafePath(f"parent traversal not allowed: {rel_path!r}")
        parts.append(sanitize_component(part))
    if not parts:
        raise UnsafePath(f"invalid path: {rel_path!r}")
    return parts


def safe_join(base_dir: str, rel_path: str) -> str:
    """Join base with a repo-relative path, guaranteeing the result stays inside base."""
    parts = safe_parts(rel_path)
    full = os.path.abspath(os.path.join(base_dir, *parts))
    base_abs = os.path.abspath(base_dir)
    try:
        if os.path.commonpath([base_abs, full]) != base_abs and \
           os.path.commonpath([base_abs.casefold(), full.casefold()]) != base_abs.casefold():
            raise UnsafePath(f"path escapes destination: {rel_path!r}")
    except ValueError:
        raise UnsafePath(f"path escapes destination: {rel_path!r}")
    return full


# ---------------------------------------------------------------- sparse + fsync (fix #12)

def make_sparse(fh) -> None:
    """Best-effort FSCTL_SET_SPARSE so a preallocated file doesn't eat disk space."""
    if not WINDOWS:
        return
    try:
        import ctypes
        import msvcrt
        FSCTL_SET_SPARSE = 0x0009004C
        handle = msvcrt.get_osfhandle(fh.fileno())
        ctypes.windll.kernel32.DeviceIoControl(
            handle, FSCTL_SET_SPARSE, None, 0, None, 0, None, None)
    except Exception:
        pass


def fsync_file(fh) -> None:
    """Flush and durably sync a regular file, reporting failures to callers.

    Silently ignoring fsync errors makes a resume-state update or final rename
    look successful when the data may not have reached stable storage.  The
    callers that need best-effort behavior can handle the exception themselves.
    """
    fh.flush()
    os.fsync(fh.fileno())


# ---------------------------------------------------------------- atomic json

# A fixed ``path + '.tmp'`` is unsafe when several download threads save their
# state at the same time.  Unique temporary files plus a per-path lock make the
# operation atomic without allowing one writer to replace another writer's
# temporary file (or os.replace to fail with FileNotFoundError).
_ATOMIC_LOCKS: dict = {}
_ATOMIC_LOCKS_GUARD = threading.Lock()


def _atomic_lock(path: str) -> threading.Lock:
    key = os.path.abspath(path)
    with _ATOMIC_LOCKS_GUARD:
        return _ATOMIC_LOCKS.setdefault(key, threading.Lock())


def atomic_write_json(path: str, data) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    with _atomic_lock(path):
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json",
                                   dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
                fsync_file(f)
            # os.replace is atomic on the same filesystem.  The temporary file
            # is always created in the destination directory for that reason.
            freplace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def read_json(path: str):
    try:
        with fopen(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None
