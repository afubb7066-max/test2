# -*- coding: utf-8 -*-
"""
Token storage (fix #27).

Priority when loading:
  1. Windows Credential Manager / OS keyring via `keyring`
  2. HF_TOKEN / HUGGING_FACE_HUB_TOKEN environment variables
  3. Hugging Face's own token file (~/.cache/huggingface/token)

Saving uses keyring when available; otherwise falls back to a 0600 plain file
inside the app settings dir (the user is warned about it in the UI).
"""

from __future__ import annotations

import os
import sys

from . import config

SERVICE = "HFDownloader"
ACCOUNT = "hf_token"


def _hf_cache_candidates():
    home = os.path.expanduser("~")
    if sys.platform.startswith("win"):
        return [os.path.join(home, ".cache", "huggingface", "token"),
                os.path.join(home, ".huggingface", "token")]
    return [os.path.join(home, ".cache", "huggingface", "token"),
            os.path.join(home, ".huggingface", "token")]


def load_token() -> str:
    tok = ""
    try:
        import keyring
        tok = keyring.get_password(SERVICE, ACCOUNT) or ""
    except Exception:
        tok = ""
    if tok:
        return tok.strip()
    tok = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""
    if tok:
        return tok.strip()
    for p in _hf_cache_candidates():
        try:
            with open(p, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                return tok.splitlines()[0].strip()
        except Exception:
            continue
    return ""


def save_token(token: str) -> tuple:
    """Save or clear token. Returns (ok, storage_name) for UI feedback."""
    token = (token or "").strip()
    try:
        import keyring
        if token:
            keyring.set_password(SERVICE, ACCOUNT, token)
        else:
            try:
                keyring.delete_password(SERVICE, ACCOUNT)
            except Exception:
                pass
        return True, "keyring"
    except Exception:
        pass
    # fallback: plain file in settings dir
    path = os.path.join(config.app_dir(), "token.plain")
    try:
        os.makedirs(config.app_dir(), exist_ok=True)
        if token:
            with open(path, "w", encoding="utf-8") as f:
                f.write(token)
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        elif os.path.exists(path):
            os.remove(path)
        return True, "plainfile"
    except Exception:
        return False, "none"


def token_backend_name() -> str:
    try:
        import keyring  # noqa
        return "keyring"
    except Exception:
        return "plainfile"


def plainfile_used() -> bool:
    if token_backend_name() == "plainfile":
        return True
    return os.path.exists(os.path.join(config.app_dir(), "token.plain"))
