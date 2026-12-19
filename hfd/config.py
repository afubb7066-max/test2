# -*- coding: utf-8 -*-
"""
Configuration and application directories.

Fix #1: settings must NEVER live next to __file__ (PyInstaller --onefile
unpacks to a temp dir that is wiped on exit). Priority:
  1. portable mode: HFD_PORTABLE=1 env var, or a `portable.flag` file next
     to the executable -> settings live next to the exe
  2. Windows: %APPDATA%\\HFDownloader
  3. Linux/macOS: ~/.config/hfdownloader
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
from urllib.parse import urlsplit

APP_NAME = "HFDownloader"
CONFIG_VERSION = 2

DEFAULTS = {
    # general
    "language": "fa",
    "output_dir": os.path.join(os.path.expanduser("~"), "HF-Models"),
    "folder_template": "{owner}/{repo}",       # or "{repo}" or "{owner}/{repo}@{revision}"
    "auto_start_queue": False,                  # fix #4: never auto-start unless asked
    "existing_policy": "rename_old",            # ask | overwrite | rename_old | skip (fix #5)
    # network
    "hf_endpoint": "https://huggingface.co",
    "proxy": "",
    "max_connections": 32,                      # global cap (fix #9)
    "max_connections_per_task": 32,             # auto-tuner task-wide ceiling
    "max_connections_per_file": 32,             # legacy saved-setting alias
    "auto_connections": True,                   # adaptive task-wide connections
    "auto_connections_window": 6.0,
    "auto_connections_threshold": 0.10,
    "auto_connections_cooldown": 40.0,
    "parallel_files": 3,                        # files downloaded concurrently (fix #9)
    "max_parallel_tasks": 2,
    "chunks_per_file": 4,                       # fixed mode when auto is off
    "chunk_size_mb": 32,                        # fix #7: 32 MiB, configurable
    "speed_limit_mbps": 0,                      # 0 = unlimited
    "verify_sha256": True,
    # 0 verifies every file; a positive value skips files above this size.
    "verify_sha256_max_mb": 0,
    "save_link_file": True,                     # <model>/huggingface-link.txt
    "include_patterns": "",                     # comma/newline glob or regex
    "exclude_patterns": "",
    # selection defaults
    "auto_select_mmproj": True,                 # fix #15
    "mmproj_preference": "F16",
    # hardware estimation (fix #16)
    "manual_vram_gb": 0.0,
    "manual_ram_gb": 0.0,
    "context_length": 8192,
    "kv_per_b": 0.09,                           # GB of KV cache per 1B params @4k ctx
    "ram_reserve_gb": 2.0,
    "vram_reserve_gb": 0.5,
    # scheduling / behaviour
    "schedule_enabled": False,
    "schedule_from": "23:00",
    "schedule_to": "07:00",
    "auto_shutdown": False,
    "notify_on_finish": True,
    "minimize_to_tray": True,
    # disk safety (fix #10)
    "reserve_mb": 1024,
    # internal
    "recent_repos": [],
}

_CACHE: dict | None = None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def exe_dir() -> str:
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    # .../HF-Downloader-v2/main.py -> project root (for portable.flag lookup)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_dir() -> str:
    """Directory containing bundled read-only resources (fonts, etc.).

    PyInstaller's one-file bundle unpacks resources into ``_MEIPASS``; this is
    deliberately separate from ``exe_dir()``, which must continue to point at
    the real executable for portable-mode detection.
    """
    if is_frozen():
        return os.path.abspath(getattr(sys, "_MEIPASS", exe_dir()))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_portable() -> bool:
    flag = os.environ.get("HFD_PORTABLE", "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    for name in ("portable.flag", "portable.flag.txt"):
        if os.path.exists(os.path.join(exe_dir(), name)):
            return True
    return False


def app_dir() -> str:
    """Writable settings directory (fix #1)."""
    if is_portable():
        d = exe_dir()
        if os.access(d, os.W_OK):
            return d
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, APP_NAME)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "hfdownloader")


def config_path() -> str:
    return os.path.join(app_dir(), "config.json")


def tasks_path() -> str:
    return os.path.join(app_dir(), "tasks.json")


def logs_dir() -> str:
    return os.path.join(app_dir(), "logs")


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


_WRITE_LOCK = threading.Lock()


def _write_json_atomic(path: str, data) -> None:
    """Write JSON without ever exposing a partial file to another process.

    A unique temporary file is important here as well as in ``fsutil``: the
    settings dialog and the engine can save at the same time.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    with _WRITE_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            os.replace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def defaults() -> dict:
    return dict(DEFAULTS)


def load() -> dict:
    """Load settings, merging saved values over defaults."""
    global _CACHE
    cfg = dict(DEFAULTS)
    data = _read_json(config_path())
    if isinstance(data, dict):
        for k, v in data.items():
            # Tokens belong exclusively to security.py (keyring, environment,
            # or the restricted fallback file).  Never round-trip a legacy
            # plaintext token through config.json.
            if k == "token":
                continue
            if k in cfg and isinstance(cfg[k], list) and isinstance(v, list):
                cfg[k] = v
            elif k in cfg and isinstance(cfg[k], dict) and isinstance(v, dict):
                cfg[k].update(v)
            elif k in cfg:
                cfg[k] = v
    # Migrate the old per-file tuner ceiling without losing a saved value.
    if isinstance(data, dict) and "max_connections_per_file" in data and \
            "max_connections_per_task" not in data:
        cfg["max_connections_per_task"] = data["max_connections_per_file"]
    # sanity
    cfg["output_dir"] = str(cfg["output_dir"]).strip() or DEFAULTS["output_dir"]
    _CACHE = cfg
    return cfg


def save(cfg: dict) -> None:
    global _CACHE
    # Be defensive for callers which still pass the engine's live cfg (the
    # engine needs a token in memory, but it must never be persisted here).
    safe_cfg = {k: v for k, v in cfg.items() if k != "token"}
    _write_json_atomic(config_path(), safe_cfg)
    _CACHE = dict(safe_cfg)


def validate_settings(cfg: dict) -> list:
    """Return human-readable validation errors for user-editable settings."""
    errors = []
    endpoint = str(cfg.get("hf_endpoint", "") or "").strip()
    try:
        ep = urlsplit(endpoint)
        if ep.scheme not in ("http", "https") or not ep.netloc:
            errors.append("endpoint must be an absolute http(s) URL")
    except Exception:
        errors.append("endpoint is not a valid URL")

    template = str(cfg.get("folder_template", "") or "")
    allowed = {"owner", "repo", "revision"}
    try:
        import string
        fields = {name for _, name, _, _ in string.Formatter().parse(template)
                  if name}
        if not fields.issubset(allowed) or not fields:
            errors.append("folder template contains an unknown placeholder")
        if template.startswith(("/", "\\")) or ".." in template.replace("\\", "/").split("/"):
            errors.append("folder template must be a relative path")
    except (ValueError, TypeError):
        errors.append("folder template has invalid braces")

    for key in ("schedule_from", "schedule_to"):
        value = str(cfg.get(key, "") or "")
        if not re.match(r"^(?:[01]?\d|2[0-3]):[0-5]\d$", value):
            errors.append(f"{key} must be a valid HH:MM time")
    for key in ("max_connections", "max_connections_per_task",
                "max_connections_per_file"):
        try:
            if int(cfg.get(key, 1)) < 1:
                errors.append(f"{key} must be at least 1")
        except (TypeError, ValueError):
            errors.append(f"{key} must be an integer")
    try:
        if float(cfg.get("verify_sha256_max_mb", 0) or 0) < 0:
            errors.append("verify_sha256_max_mb must not be negative")
    except (TypeError, ValueError):
        errors.append("verify_sha256_max_mb must be a number")
    return errors


def validate_or_raise(cfg: dict) -> None:
    errors = validate_settings(cfg)
    if errors:
        raise ValueError("; ".join(errors))


def get(key: str, fallback=None):
    if _CACHE is None:
        load()
    return _CACHE.get(key, fallback)


def add_recent_repo(cfg: dict, repo_id: str, limit: int = 15) -> None:
    rec = [r for r in cfg.get("recent_repos", []) if r != repo_id]
    rec.insert(0, repo_id)
    cfg["recent_repos"] = rec[:limit]


def migrate_v1(cfg_dir_old: str, cfg: dict) -> dict:
    """Import a few fields from the old v1 config.json if present (best effort)."""
    data = _read_json(os.path.join(cfg_dir_old, "config.json"))
    if isinstance(data, dict):
        for k_old, k_new in (("output_dir", "output_dir"), ("proxy", "proxy"),
                             ("vram_gb", "manual_vram_gb"), ("ram_gb", "manual_ram_gb")):
            if data.get(k_old) and not cfg.get(k_new if k_new != "manual_vram_gb" else "manual_vram_gb"):
                cfg[k_new] = data[k_old]
    return cfg
