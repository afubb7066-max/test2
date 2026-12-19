# -*- coding: utf-8 -*-
"""Hugging Face token storage.

The token is kept in the OS keyring when a real backend is available.  A
0600 ``token.plain`` file is only a fallback for systems without a working
keyring; it is *read back* on the next launch and is never written to
``config.json``.
"""

from __future__ import annotations

import os

from . import config

SERVICE = "HFDownloader"
ACCOUNT = "hf_token"


def _plain_token_path() -> str:
    return os.path.join(config.app_dir(), "token.plain")


def _hf_cache_candidates():
    home = os.path.expanduser("~")
    return [os.path.join(home, ".cache", "huggingface", "token"),
            os.path.join(home, ".huggingface", "token")]


def _keyring_usable() -> bool:
    """Return true only for a backend which can actually store a password.

    Merely importing :mod:`keyring` is not enough: on headless Linux it often
    installs a fail backend which raises on every operation.
    """
    try:
        import keyring
        from keyring.backends.fail import Keyring as FailKeyring
        return not isinstance(keyring.get_keyring(), FailKeyring)
    except Exception:
        return False


def _read_token_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read().strip()
        return value.splitlines()[0].strip() if value else ""
    except Exception:
        return ""


def load_token() -> str:
    if _keyring_usable():
        try:
            import keyring
            tok = (keyring.get_password(SERVICE, ACCOUNT) or "").strip()
            if tok:
                return tok
        except Exception:
            # A broken backend must not prevent the other supported sources
            # from working.
            pass

    # This fallback is intentional and must precede environment/HF cache:
    # save_token() writes it when keyring is unavailable.
    tok = _read_token_file(_plain_token_path())
    if tok:
        return tok

    tok = (os.environ.get("HF_TOKEN") or
           os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if tok:
        return tok

    for path in _hf_cache_candidates():
        tok = _read_token_file(path)
        if tok:
            return tok
    return ""


def _delete_keyring_token() -> None:
    try:
        import keyring
        keyring.delete_password(SERVICE, ACCOUNT)
    except Exception:
        pass


def save_token(token: str) -> tuple:
    """Save or clear a token. Returns ``(ok, storage_name)`` for UI feedback."""
    token = (token or "").strip()
    if _keyring_usable():
        try:
            import keyring
            if token:
                keyring.set_password(SERVICE, ACCOUNT, token)
            else:
                _delete_keyring_token()
            # A stale fallback must not resurrect an old token after the user
            # changes or clears the keyring value.
            try:
                if os.path.exists(_plain_token_path()):
                    os.remove(_plain_token_path())
            except OSError:
                pass
            return True, "keyring"
        except Exception:
            # Fall through to the explicit, permission-restricted fallback.
            pass

    path = _plain_token_path()
    try:
        os.makedirs(config.app_dir(), exist_ok=True)
        if token:
            # Write atomically enough for a small secret file and restrict the
            # permissions before exposing its contents to other users.
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(token)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        elif os.path.exists(path):
            os.remove(path)
        if not token:
            _delete_keyring_token()
        return True, "plainfile"
    except Exception:
        try:
            if os.path.exists(path + ".tmp"):
                os.remove(path + ".tmp")
        except OSError:
            pass
        return False, "none"


def token_backend_name() -> str:
    if _keyring_usable():
        return "keyring"
    return "plainfile" if os.path.exists(_plain_token_path()) else "none"


def plainfile_used() -> bool:
    return os.path.exists(_plain_token_path())
