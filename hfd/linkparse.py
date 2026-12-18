# -*- coding: utf-8 -*-
"""
Robust link / repo-id parsing (fix #23).

Accepted inputs (one per line is also fine):
  https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF
  huggingface.co/unsloth/Qwen4-35B-A3B-GGUF            (no scheme)
  hf.co/unsloth/Qwen4-35B-A3B-GGUF                     (short host)
  www.huggingface.co/unsloth/Qwen4-35B-A3B-GGUF
  unsloth/Qwen4-35B-A3B-GGUF                           (plain repo id)
  unsloth/Qwen4-35B-A3B-GGUF@dev                       (revision shorthand)
  https://huggingface.co/owner/repo/tree/main          (branch)
  https://huggingface.co/owner/repo/tree/feature/x     (multi-segment branch)
  https://huggingface.co/owner/repo/blob/main/model-Q4_K_M.gguf
  https://huggingface.co/owner/repo/resolve/main/model-Q4_K_M.gguf
  https://huggingface.co/datasets/owner/name           (datasets)
  hf.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M    (ollama style -> quant hint)
  <https://huggingface.co/...>  (angle-bracket wrappers)
Query strings (?not-for-ai=true) and fragments (#) are ignored.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, unquote

KNOWN_HOSTS = ("huggingface.co", "hf.co", "hf-mirror.com", "www.huggingface.co", "www.hf.co")

FILE_EXTENSIONS = {
    "gguf", "safetensors", "bin", "pt", "pth", "ckpt", "onnx", "msgpack", "h5",
    "json", "jsonl", "txt", "md", "py", "model", "tok", "tiktoken", "vocab",
    "merges", "yaml", "yml", "jinja", "wav", "mp3", "flac", "jpg", "jpeg",
    "png", "webp", "gif", "zip", "tar", "gz", "tgz", "bz2", "xz", "zst",
    "npy", "npz", "parquet", "arrow", "csv", "tsv", "pdf", "srt", "pkl",
    "pickle", "index", "caffemodel", "prototxt", "tflite", "mlmodel",
}

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
QUANT_SUFFIX_RE = re.compile(r"^(?P<base>.+?):(?P<quant>[A-Za-z0-9][A-Za-z0-9._-]*)$")


def _looks_like_file(segment: str) -> bool:
    if "." not in segment:
        return False
    ext = segment.rsplit(".", 1)[-1].lower()
    return ext in FILE_EXTENSIONS


def _strip_noise(raw: str) -> str:
    s = (raw or "").strip()
    s = s.strip("<>\"'`")
    s = s.split("#", 1)[0]
    return s.strip()


def parse_link(raw: str) -> dict | None:
    """Parse one link / repo id.

    Returns a dict with:
      repo_type, owner, name, repo_id, revision, single_file, quant_hint, source
    or None when the input is not recognizable.
    """
    s = _strip_noise(raw)
    if not s:
        return None

    has_scheme = bool(re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", s))
    quant_hint = ""
    repo_type = "model"
    source_is_url = has_scheme or any(s.lower().startswith(h + "/") or s.lower() == h
                                      for h in KNOWN_HOSTS)

    # split off a trailing ":QUANT" ollama-style hint (only for the path part,
    # never confuse it with scheme or ports because those live elsewhere)
    m = QUANT_SUFFIX_RE.match(s)
    if m and not has_scheme and ":" not in m.group("base"):
        base, quant = m.group("base"), m.group("quant")
        if re.match(r"^[A-Za-z0-9_.\-]+$", quant) and quant.upper() not in ("HTTP", "HTTPS"):
            s, quant_hint = base, quant.upper()
    elif m and has_scheme:
        base, quant = m.group("base"), m.group("quant")
        host_part = s.split("/", 1)[0]
        if not base.startswith(host_part) or ":" not in host_part:
            # colon not part of scheme:// or host:port -> quant hint at the end
            if re.match(r"^[A-Za-z0-9_.\-]+$", quant):
                s, quant_hint = base, quant.upper()

    if not has_scheme:
        if source_is_url or "://" not in s and "/" in s and re.match(
                r"^[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/", s):
            s = "https://" + s
        else:
            # plain repo id (maybe with @revision)
            parts = s.split("/", 2)
            if len(parts) < 2:
                return None
            owner, name = parts[0], parts[1]
            revision = "main"
            if "@" in name:
                name, revision = name.split("@", 1)
            if len(parts) == 3 and parts[2]:
                # e.g. "owner/repo/tree/main" typed without host
                inner = parse_link("https://huggingface.co/" + s)
                return inner
            if not ID_RE.match(owner) or not ID_RE.match(name):
                return None
            return {"repo_type": repo_type, "owner": owner, "name": name,
                    "repo_id": f"{owner}/{name}", "revision": revision or "main",
                    "single_file": "", "quant_hint": quant_hint, "source": "id"}

    try:
        sp = urlsplit(s)
    except Exception:
        return None
    host = (sp.netloc or "").lower()
    if not host or "." not in host:
        return None
    path = unquote(sp.path or "")
    segs = [seg for seg in path.split("/") if seg]
    if not segs:
        return None

    if segs[0] == "datasets":
        repo_type = "dataset"
        segs.pop(0)
    elif segs[0] in ("models", "spaces"):
        if segs[0] == "spaces":
            return None
        segs.pop(0)

    kind = ""
    rest: list = []
    if len(segs) >= 3 and segs[2] in ("tree", "blob", "resolve", "commit"):
        kind = segs[2]
        owner, name = segs[0], segs[1]
        rest = segs[3:]
        if kind == "commit":
            return None
    elif len(segs) >= 2:
        owner, name = segs[0], segs[1]
        rest = segs[2:]
    else:
        return None

    if "@" in name:
        name, _, rev_at = name.partition("@")
        if rev_at:
            rest = [rev_at] + rest

    if not ID_RE.match(owner) or not ID_RE.match(name):
        return None

    revision = "main"
    single_file = ""
    if rest:
        if kind in ("blob", "resolve"):
            # last segment is a file when it carries a known extension
            if _looks_like_file(rest[-1]):
                single_file = "/".join(rest[1:]) if len(rest) > 1 else ""
                revision = rest[0]
                if not single_file:
                    # resolve/<branch>/<file> requires 2+ segments; without one,
                    # treat whole rest as branch (e.g. .../resolve/develop)
                    revision = "/".join(rest)
            else:
                if s.rstrip().endswith("/"):
                    revision = "/".join(rest)
                else:
                    revision = "/".join(rest)
        else:  # tree
            if _looks_like_file(rest[-1]) and len(rest) >= 2:
                single_file = rest[-1]
                revision = "/".join(rest[:-1])
            else:
                revision = "/".join(rest)

    revision = revision.strip("/") or "main"
    return {"repo_type": repo_type, "owner": owner, "name": name,
            "repo_id": f"{owner}/{name}", "revision": revision,
            "single_file": single_file, "quant_hint": quant_hint, "source": "url"}


def parse_links_multiline(text: str) -> tuple:
    """Parse a multi-line input box.

    Returns (parsed_list, invalid_list) where invalid_list holds
    (line, reason) tuples. Exact duplicates are removed, order preserved.
    """
    seen = set()
    ok, bad = [], []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        p = parse_link(line)
        if p is None:
            bad.append((line, "not a HF repo link / repo id"))
            continue
        key = (p["repo_type"], p["repo_id"], p["revision"])
        if key in seen:
            continue
        seen.add(key)
        ok.append(p)
    return ok, bad
