# -*- coding: utf-8 -*-
"""Robust Hugging Face link and repository-id parsing.

The parser deliberately keeps the revision and the in-repository path
separate.  In particular, ``tree/main/v1/model.gguf`` means revision ``main``
and file ``v1/model.gguf``; it must not become revision ``main/v1``.
"""

from __future__ import annotations

import fnmatch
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
_KNOWN_BRANCHES = {"main", "master", "dev", "develop", "stable", "test"}
_BRANCH_PREFIXES = {"feature", "fix", "bug", "hotfix", "release"}


def _looks_like_file(segment: str) -> bool:
    if segment == ".git":
        return False
    if segment.upper() in {"LICENSE", "LICENCE", "README"}:
        return True
    if "." not in segment:
        return False
    return segment.rsplit(".", 1)[-1].lower() in FILE_EXTENSIONS


def _strip_noise(raw: str) -> str:
    s = (raw or "").strip().strip("<>\"'`")
    return s.split("#", 1)[0].strip()


def _result(repo_type: str, owner: str, name: str, revision: str = "main",
            single_file: str = "", quant_hint: str = "", source: str = "url",
            folder: str = "", single_repo: bool = False) -> dict:
    repo_id = name if single_repo else f"{owner}/{name}"
    return {"repo_type": repo_type, "owner": owner, "name": name,
            "repo_id": repo_id, "revision": revision or "main",
            "single_file": single_file or "", "folder": folder or "",
            "quant_hint": quant_hint or "", "source": source}


def _split_quant_hint(s: str, has_scheme: bool) -> tuple:
    """Split an ollama-style trailing :Q4_K_M without touching URL ports."""
    m = QUANT_SUFFIX_RE.match(s)
    if not m:
        return s, ""
    base, quant = m.group("base"), m.group("quant")
    if not re.match(r"^[A-Za-z0-9_.\-]+$", quant):
        return s, ""
    if has_scheme:
        host_part = s.split("/", 1)[0]
        # A colon in the scheme/host is not a quant hint.  For a normal URL
        # the final colon is unambiguous because the scheme was already seen.
        if base.startswith(host_part) and ":" in host_part and base == host_part:
            return s, ""
    elif ":" in base:
        return s, ""
    if quant.upper() in ("HTTP", "HTTPS"):
        return s, ""
    return base, quant.upper()


def parse_link(raw: str) -> dict | None:
    s = _strip_noise(raw)
    if not s:
        return None

    has_scheme = bool(re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", s))
    source_is_url = has_scheme or any(
        s.lower().startswith(h + "/") or s.lower() == h for h in KNOWN_HOSTS)
    s, quant_hint = _split_quant_hint(s, has_scheme)
    repo_type = "model"

    if not has_scheme:
        if source_is_url or ("://" not in s and "/" in s and re.match(
                r"^[A-Za-z0-9.\-]+\.[A-Za-z]{2,}/", s)):
            s = "https://" + s
            has_scheme = True
        else:
            # Plain repo id, optionally followed by /tree/... or @revision.
            parts = s.split("/", 2)
            if len(parts) < 2:
                return None
            owner, name = parts[0], parts[1]
            revision = "main"
            if "@" in name:
                name, revision = name.split("@", 1)
            if not ID_RE.match(owner) or not ID_RE.match(name):
                return None
            if len(parts) == 3 and parts[2]:
                return parse_link("https://huggingface.co/" + s)
            return _result(repo_type, owner, name, revision or "main",
                           quant_hint=quant_hint, source="id")

    try:
        sp = urlsplit(s)
    except Exception:
        return None
    if not (sp.netloc or "") or "." not in (sp.hostname or ""):
        return None

    # Unquote each segment separately.  Thus resolve/refs%2Fpr%2F1/x.gguf
    # retains refs/pr/1 as one revision instead of turning it into path parts.
    segs = [unquote(seg) for seg in sp.path.split("/") if seg]
    if not segs or any(seg == ".git" for seg in segs):
        return None
    if segs[0] == "datasets":
        repo_type = "dataset"
        segs.pop(0)
    elif segs[0] in ("models", "spaces"):
        if segs[0] == "spaces":
            return None
        segs.pop(0)
    if not segs:
        return None

    # A URL with just one repository component is valid on HF (for example
    # https://huggingface.co/gpt2).  Keep plain one-word input invalid for
    # backwards compatibility with the original parser.
    if len(segs) == 1:
        name = segs[0]
        if not ID_RE.match(name):
            return None
        return _result(repo_type, name, name, quant_hint=quant_hint,
                       single_repo=True)

    owner, name = segs[0], segs[1]
    rest = segs[2:]
    rev_at = ""
    if "@" in name:
        name, _, rev_at = name.partition("@")
        if rev_at:
            rest = [rev_at] + rest
    if not ID_RE.match(owner) or not ID_RE.match(name):
        return None

    kind = ""
    if len(segs) >= 3 and segs[2] in ("tree", "blob", "resolve", "commit"):
        kind = segs[2]
        rest = segs[3:]
        if rev_at:
            rest = [rev_at] + rest
        if kind == "commit":
            return None
    elif rest and not rev_at:
        # A shorthand such as owner/repo/v1/model.gguf is treated like a tree
        # link rather than silently discarding the path.
        kind = "tree"

    revision = "main"
    single_file = ""
    folder = ""

    if kind in ("blob", "resolve"):
        if rest:
            # The first segment is always the revision for blob/resolve.  This
            # also handles an encoded refs/pr/1 segment containing slashes.
            revision = rest[0]
            tail = rest[1:]
            if tail:
                single_file = "/".join(tail)
        elif rev_at:
            revision = rev_at
    elif kind == "tree":
        if rest:
            first = rest[0]
            tail: list = []
            if first in _KNOWN_BRANCHES or len(rest) == 1:
                revision = first
                tail = rest[1:]
            elif first == "refs" and len(rest) >= 3 and rest[1] in ("pr", "pull"):
                revision = "/".join(rest[:3])
                tail = rest[3:]
            elif first in _BRANCH_PREFIXES and len(rest) >= 2:
                # Backwards-compatible support for the common feature/x branch
                # spelling.  Known branch names above take precedence for the
                # much more common tree/main/<folder> form.
                revision = "/".join(rest[:2])
                tail = rest[2:]
            else:
                # For an unrecognised branch we use the unambiguous first
                # segment as revision; callers can still supply a full branch
                # with the feature/x form above or an API refs lookup.
                revision = first
                tail = rest[1:]
            if tail:
                if _looks_like_file(tail[-1]):
                    single_file = "/".join(tail)
                else:
                    folder = "/".join(tail)
        elif rev_at:
            revision = rev_at
    elif rest:
        # owner/repo@revision or a shorthand path not recognised as tree.
        revision = "/".join(rest) if rest else rev_at

    revision = revision.strip("/") or "main"
    return _result(repo_type, owner, name, revision, single_file,
                   quant_hint, "url", folder)


def _patterns(value) -> list:
    if not value:
        return []
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]
    return [str(p).strip() for p in value if str(p).strip()]


def _path_matches(pattern: str, path: str, basename: str) -> bool:
    if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(basename, pattern):
        return True
    try:
        return re.search(pattern, path, re.IGNORECASE) is not None
    except re.error:
        return False


def filter_files(files: list, include="", exclude="") -> list:
    """Apply optional glob/regex include and exclude patterns to repo files."""
    includes, excludes = _patterns(include), _patterns(exclude)
    out = []
    for f in files:
        path = str(f.get("path", "")).replace("\\", "/")
        basename = path.rsplit("/", 1)[-1]
        if includes and not any(_path_matches(p, path, basename) for p in includes):
            continue
        if excludes and any(_path_matches(p, path, basename) for p in excludes):
            continue
        out.append(f)
    return out


def parse_links_multiline(text: str) -> tuple:
    """Return ``(parsed, invalid)`` while preserving distinct file selections."""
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
        # Two different files (or two quant hints) in one repo are not exact
        # duplicates and must both survive multiline input.
        key = (p["repo_type"], p["repo_id"], p["revision"],
               p.get("single_file", ""), p.get("folder", ""),
               p.get("quant_hint", ""))
        if key in seen:
            continue
        seen.add(key)
        ok.append(p)
    return ok, bad
