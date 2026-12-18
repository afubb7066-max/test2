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

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")     # fix #26: never use Xet

MIRROR_WARNING = "hf-mirror"


class HfError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class HfClient:
    def __init__(self, token: str = "", endpoint: str = ""):
        try:
            from huggingface_hub import HfApi
        except ImportError as e:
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
                if entry.__class__.__name__ != "RepoFile":
                    continue
                size = int(getattr(entry, "size", 0) or 0)
                sha = ""
                lfs = getattr(entry, "lfs", None)
                if lfs is not None:
                    sha = getattr(lfs, "sha256", None) or getattr(lfs, "oid", "") or ""
                    size = int(getattr(lfs, "size", size) or size)
                if sha and not sha.startswith("sha256:") and len(sha) == 64:
                    pass
                out.append({"path": entry.path, "size": size, "sha256": sha})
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
        card = getattr(info, "cardData", None)
        license_ = ""
        if card is not None:
            license_ = getattr(card, "license", "") or (card.get("license", "") if hasattr(card, "get") else "")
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
        card = getattr(info, "cardData", None)
        license_ = ""
        if card is not None:
            license_ = getattr(card, "license", "") or ""
        return {"id": getattr(info, "id", repo_id), "license": license_,
                "downloads": getattr(info, "downloads", 0) or 0,
                "gated": bool(getattr(info, "gated", False)),
                "private": bool(getattr(info, "private", False))}

    def search_models(self, query: str, gguf_only: bool = True,
                      limit: int = 50) -> list:
        """In-app model search (professional feature #1)."""
        kwargs = dict(search=query or "", limit=limit)
        if gguf_only:
            kwargs["filter"] = "gguf"
        try:
            models = list(self.api.list_models(**kwargs))
        except Exception as e:
            raise self._translate(e, query)
        # sort by downloads, newest hub versions use "-downloads" for desc
        def dl(m):
            return getattr(m, "downloads", 0) or 0
        models.sort(key=dl, reverse=True)
        out = []
        for m in models:
            card = getattr(m, "cardData", None)
            license_ = ""
            if card is not None:
                license_ = getattr(card, "license", "") or ""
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
