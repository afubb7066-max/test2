# -*- coding: utf-8 -*-
"""
Hugging Face API layer (fix #26).

Uses the up-to-date `huggingface_hub` library for listing, metadata,
authentication and URL building. Only the transfer itself is our custom
parallel-Range engine (hf_transfer cannot resume; hf_xet is disabled).

Xet is fully disabled (HF_HUB_DISABLE_XET=1, fix #26). The server still
serves bytes from Xet storage, but a plain GET+Range needs no hf_xet client.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urljoin, urlsplit

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")     # fix #26: never use Xet

MIRROR_WARNING = "hf-mirror"


def _origin(url: str) -> tuple:
    parts = urlsplit(url or "")
    scheme = parts.scheme.lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, (parts.hostname or "").lower(), port


def _license_from_card_or_tags(info) -> str:
    card = getattr(info, "cardData", None)
    if card is not None:
        value = getattr(card, "license", "") or ""
        if not value and hasattr(card, "get"):
            value = card.get("license", "") or ""
        if value:
            return value
    for tag in getattr(info, "tags", None) or []:
        if isinstance(tag, str) and tag.lower().startswith("license:"):
            return tag.split(":", 1)[1]
    return ""


class HfError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class HfClient:
    def __init__(self, token: str = "", endpoint: str = ""):
        try:
            from huggingface_hub import HfApi
        except ImportError:
            raise HfError("huggingface_hub is not installed: pip install huggingface_hub")
        self.endpoint = (endpoint or "https://huggingface.co").strip().rstrip("/")
        self.token = (token or "").strip() or None
        self.api = HfApi(endpoint=self.endpoint, token=self.token)
        if MIRROR_WARNING in self.endpoint:
            # fix #2: a mirror is a third party -> the token will be sent there
            self.sends_token_to_third_party = True
        else:
            self.sends_token_to_third_party = False

    # ------------------------------------------------------------- listing
    def repo_tree(self, repo_id: str, repo_type: str = "model",
                  revision: str = "main") -> list:
        """Return [{'path','size','sha256'}] using HfApi.list_repo_tree."""
        out = []
        try:
            for entry in self.api.list_repo_tree(
                    repo_id, path_in_repo="", recursive=True,
                    revision=revision or "main", repo_type=repo_type or "model"):
                if isinstance(entry, dict):
                    if entry.get("type", "file") not in ("file", None):
                        continue
                    path = entry.get("path", "")
                    size = int(entry.get("size", 0) or 0)
                    lfs = entry.get("lfs")
                    sha = entry.get("sha256", "") or ""
                else:
                    if entry.__class__.__name__ != "RepoFile":
                        continue
                    path = getattr(entry, "path", "")
                    size = int(getattr(entry, "size", 0) or 0)
                    lfs = getattr(entry, "lfs", None)
                    sha = ""
                if lfs is not None:
                    if isinstance(lfs, dict):
                        sha = lfs.get("sha256") or lfs.get("oid") or sha
                        size = int(lfs.get("size", size) or size)
                    else:
                        sha = getattr(lfs, "sha256", None) or getattr(lfs, "oid", "") or sha
                        size = int(getattr(lfs, "size", size) or size)
                if path:
                    out.append({"path": path, "size": size, "sha256": sha or ""})
        except HfError:
            raise
        except Exception as e:
            raise self._translate(e, repo_id)
        return out

    def model_info(self, repo_id: str, revision: str = "main") -> dict:
        """Card info for the UI: license, downloads, likes, gated."""
        try:
            info = self.api.model_info(repo_id, revision=revision or "main")
        except Exception as e:
            raise self._translate(e, repo_id)
        license_ = _license_from_card_or_tags(info)
        return {
            "id": getattr(info, "id", repo_id),
            "sha": getattr(info, "sha", "") or "",
            "license": license_,
            "downloads": getattr(info, "downloads", 0) or 0,
            "likes": getattr(info, "likes", 0) or 0,
            "gated": bool(getattr(info, "gated", False)),
            "private": bool(getattr(info, "private", False)),
        }

    def dataset_info(self, repo_id: str, revision: str = "main") -> dict:
        try:
            info = self.api.dataset_info(repo_id, revision=revision or "main")
        except Exception as e:
            raise self._translate(e, repo_id)
        license_ = _license_from_card_or_tags(info)
        return {"id": getattr(info, "id", repo_id), "license": license_,
                "downloads": getattr(info, "downloads", 0) or 0,
                "gated": bool(getattr(info, "gated", False)),
                "private": bool(getattr(info, "private", False))}

    def search_models(self, query: str, gguf_only: bool = True,
                      limit: int = 50) -> list:
        """In-app model search (professional feature #1)."""
        kwargs = dict(search=query or "", limit=limit, sort="downloads")
        if gguf_only:
            kwargs["filter"] = "gguf"
        try:
            models = list(self.api.list_models(**kwargs))
        except Exception as e:
            raise self._translate(e, query)
        # The Hub performs the download sort server-side.  Keeping the client
        # side sort as a stable fallback also helps older hub implementations.
        models.sort(key=lambda m: getattr(m, "downloads", 0) or 0, reverse=True)
        out = []
        for m in models:
            license_ = _license_from_card_or_tags(m)
            out.append({
                "id": getattr(m, "id", ""),
                "downloads": getattr(m, "downloads", 0) or 0,
                "likes": getattr(m, "likes", 0) or 0,
                "license": license_,
                "gated": bool(getattr(m, "gated", False)),
            })
        return out

    def whoami(self) -> dict:
        try:
            return dict(self.api.whoami())
        except Exception as e:
            raise self._translate(e, "whoami")

    # ------------------------------------------------------------- urls
    def resolve_url(self, repo_id: str, filename: str,
                    repo_type: str = "model", revision: str = "main") -> str:
        from huggingface_hub import hf_hub_url
        return hf_hub_url(repo_id=repo_id, filename=filename,
                          repo_type=repo_type or "model",
                          revision=revision or "main",
                          endpoint=self.endpoint)

    # ------------------------------------------------------- bounded Range I/O
    def read_range(self, repo_id: str, filename: str, repo_type: str = "model",
                   revision: str = "main", start: int = 0, end: int | None = None,
                   proxy: str = "") -> bytes:
        """Return a bounded byte range without downloading the whole file.

        The token-bearing session is used only for the configured Hub origin
        (including same-origin redirects).  A signed CDN redirect uses the
        plain session, so credentials never leak to a third-party host.
        """
        start = max(0, int(start))
        end = start + 65535 if end is None else int(end)
        if end < start:
            raise ValueError("invalid Range end")
        expected = end - start + 1
        url = self.resolve_url(repo_id, filename, repo_type, revision)
        import requests
        auth = requests.Session()
        plain = requests.Session()
        proxy_map = {"http": proxy, "https": proxy} if proxy else {}
        for session in (auth, plain):
            session.headers["User-Agent"] = "HFD-Downloader/2.0"
            session.headers["Accept-Encoding"] = "identity"
            session.proxies = proxy_map
        if self.token:
            auth.headers["Authorization"] = "Bearer " + self.token
        try:
            for _ in range(6):
                session = auth if _origin(url) == _origin(self.endpoint) else plain
                response = None
                try:
                    response = session.get(
                        url, headers={"Range": f"bytes={start}-{end}"},
                        allow_redirects=False, stream=True, timeout=(15, 60))
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location", "")
                        if not location:
                            raise HfError("redirect without Location", response.status_code)
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 206:
                        raise HfError(
                            "server did not honor GGUF Range request (HTTP %s)"
                            % response.status_code, response.status_code)
                    content_range = response.headers.get("Content-Range", "")
                    match = re.match(r"bytes\s+(\d+)-", content_range, re.IGNORECASE)
                    if match and int(match.group(1)) != start:
                        raise HfError("unexpected Content-Range for GGUF metadata",
                                      response.status_code)
                    chunks = []
                    received = 0
                    for block in response.iter_content(64 * 1024):
                        if received >= expected:
                            break
                        take = min(len(block), expected - received)
                        if take:
                            chunks.append(block[:take])
                            received += take
                        if received >= expected:
                            break
                    return b"".join(chunks)
                finally:
                    if response is not None:
                        response.close()
            raise HfError("too many redirects while reading GGUF metadata")
        finally:
            auth.close()
            plain.close()

    # ------------------------------------------------------------- errors
    def _translate(self, e: Exception, ctx: str) -> HfError:
        status = getattr(e, "response", None)
        code = getattr(status, "status_code", 0) or 0
        msg = str(e)
        if code in (401, 403):
            return HfError(
                f"Access denied ({code}) for '{ctx}'. Private/gated repo? "
                f"Set a token with the required access in Settings.", code)
        if code == 404:
            return HfError(f"Not found (404): '{ctx}' — check the repo id "
                           f"and revision.", 404)
        if code == 429:
            return HfError("Rate limited (429) by the server. Wait a moment "
                           "or set a token to raise the limit.", 429)
        return HfError(f"{type(e).__name__}: {msg}", code)
