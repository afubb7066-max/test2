# -*- coding: utf-8 -*-
"""
GGUF quantization detection and grouping (fixes #14, #15).

Design:
  * case-insensitive regex covering IQ*/Q*/TQ*/UD-*/ICL-*/MXFP4(_MOE)/NVFP4/
    F16/F32/BF16/FP16/FP8/INT8, incl. new formats (TQ1_0, MXFP4_MOE, ...)
  * shard suffixes (-00001-of-00003) removed before matching
  * quant may come from the filename OR a parent folder (TheBloke style)
  * every .gguf without a label becomes its own group ("other/<name>")
  * every mmproj variant is its own group (mmproj-F16 != mmproj-BF16 ...)
  * quality rank + bits-per-weight estimates used by the fit module
"""

from __future__ import annotations

import os
import re

SHARD_RE = re.compile(r"-\d{5}-of-\d{5}$", re.IGNORECASE)

QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:(UD|ICL)-)?"
    r"("
    r"IQ[1-4](?:_XXS|_XS|_S|_M|_NL|_[0-9])?"
    r"|TQ[12]_[01]"
    r"|Q[2-8]_K(?:_S|_M|_L|_XL|_XXS|_XS)?"
    r"|Q[2-8]_[0-9](?:_[0-9])*(?:_[SML])?"
    r"|Q[2-8](?![A-Za-z0-9_])"
    r"|MXFP4(?:_MOE)?"
    r"|NVFP4(?:_MOE)?"
    r"|BF16|F16|F32|FP16|FP32|FP8|INT8"
    r")"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)

MMPROJ_RE = re.compile(r"(?<![A-Za-z0-9])mmproj(?![A-Za-z0-9])", re.IGNORECASE)
# LoRA adapters are a different artifact from a quantized base model.  Keep
# this expression deliberately broad: common names include lora-adapter-F16,
# MyLoRA-LoRA and adapter-lora-Q4_K_M.
LORA_RE = re.compile(r"lora", re.IGNORECASE)
# Auxiliary GGUF artifacts are not alternative quantizations of the base
# model.  In particular, mtp draft files and imatrix calibration files must
# never contribute to a model quant group's size or "best" badge.
_MTP_RE = re.compile(r"(?:^|[-_.])mtp(?:[-_.]|$)", re.IGNORECASE)
_IMATRIX_RE = re.compile(r"(?:^|[-_.])imatrix(?:[-_.]|$)", re.IGNORECASE)

# quality rank 0..100 (higher = better) — fix #17
QUALITY_RANK = {
    "F32": 100, "FP32": 100,
    "BF16": 98, "F16": 96, "FP16": 96,
    "Q8_0": 88, "INT8": 84, "FP8": 85,
    "Q6_K": 78,
    "Q5_K_L": 73, "Q5_K_M": 72, "Q5_K_S": 70, "Q5_K_XL": 75,
    "UD-Q5_K_XL": 77, "Q5_0": 70, "Q5_1": 70, "Q5_K": 71,
    "Q4_K_XL": 66, "UD-Q4_K_XL": 67, "Q4_K_M": 64, "Q4_K_S": 60, "Q4_0": 58,
    "Q4_1": 58, "Q4_K": 62,
    "IQ4_XS": 57, "IQ4_NL": 56,
    "MXFP4": 62, "MXFP4_MOE": 62, "NVFP4": 62, "NVFP4_MOE": 62,
    "Q3_K_L": 53, "Q3_K_M": 50, "Q3_K_XL": 52, "Q3_K_S": 46, "Q3_K_XS": 44,
    "Q3_0": 47, "Q3_1": 47,
    "IQ3_M": 47, "IQ3_S": 45, "IQ3_XS": 43, "IQ3_XXS": 40, "IQ3_NL": 44,
    "Q2_K_L": 38, "Q2_K": 36, "Q2_K_S": 34,
    "IQ2_M": 37, "IQ2_S": 35, "IQ2_XS": 34, "IQ2_XXS": 31,
    "IQ1_M": 26, "IQ1_S": 24,
    "TQ2_0": 27, "TQ1_0": 21,
}

# bits per weight (rough, for parameter estimates)
BITS_BPW = {
    "F32": 32, "FP32": 32, "BF16": 16, "F16": 16, "FP16": 16,
    "Q8_0": 8.5, "INT8": 8.5, "FP8": 8.5,
    "Q6_K": 6.6,
    "Q5_K_L": 5.9, "Q5_K_M": 5.7, "Q5_K_S": 5.5, "Q5_K_XL": 6.0,
    "UD-Q5_K_XL": 6.0, "Q5_0": 5.5, "Q5_1": 5.7, "Q5_K": 5.7,
    "Q4_K_XL": 4.9, "UD-Q4_K_XL": 4.9, "Q4_K_M": 4.85, "Q4_K_S": 4.55, "Q4_0": 4.55,
    "Q4_1": 5.0, "Q4_K": 4.8,
    "IQ4_XS": 4.25, "IQ4_NL": 4.5,
    "MXFP4": 4.5, "MXFP4_MOE": 4.5, "NVFP4": 4.5, "NVFP4_MOE": 4.5,
    "Q3_K_L": 3.9, "Q3_K_M": 3.9, "Q3_K_XL": 4.0, "Q3_K_S": 3.5, "Q3_K_XS": 3.3,
    "Q3_0": 3.5, "Q3_1": 3.6,
    "IQ3_M": 3.66, "IQ3_S": 3.44, "IQ3_XS": 3.3, "IQ3_XXS": 3.06, "IQ3_NL": 3.4,
    "Q2_K_L": 3.0, "Q2_K": 2.7, "Q2_K_S": 2.5,
    "IQ2_M": 2.7, "IQ2_S": 2.5, "IQ2_XS": 2.3, "IQ2_XXS": 2.1,
    "IQ1_M": 1.75, "IQ1_S": 1.56,
    "TQ2_0": 2.1, "TQ1_0": 1.7,
}


def strip_shard(name: str) -> str:
    """Remove '-00001-of-00003' style shard suffixes before label matching."""
    stem = os.path.splitext(name)[0]
    return SHARD_RE.sub("", stem)


def detect_quant(name: str) -> str:
    """Return the normalized quant label found in a filename ('' if none)."""
    s = strip_shard(name)
    m = QUANT_RE.search(s)
    if not m:
        return ""
    prefix = f"{m.group(1)}-" if m.group(1) else ""
    return (prefix + m.group(2)).upper()


def mmproj_variant(path: str) -> str:
    """Return mmproj variant label ('F16', 'BF16', '', ...) or '' when not mmproj."""
    base = os.path.basename(path.replace("\\", "/"))
    if not MMPROJ_RE.search(base):
        return ""
    m = QUANT_RE.search(strip_shard(base))
    if m:
        # avoid matching the model-size token inside e.g. mmproj-7b... (rare)
        return m.group(2).upper() if not m.group(1) else f"{m.group(1)}-{m.group(2)}".upper()
    return ""


def _explicit_lora_name(base: str) -> bool:
    """Recognize adapter filenames without confusing arbitrary model names.

    Names such as ``lora-adapter-F16.gguf`` and ``adapter-lora-Q4.gguf`` are
    unambiguous.  Older repos also use ``MyLoRA-LoRA.gguf``; those are kept in
    a distinct LoRA-labelled ``other`` group for compatibility with existing
    pickers, while still never merging with a quantized base model.
    """
    low = base.lower()
    if low.startswith("lora") or "adapter-lora" in low or "lora-adapter" in low:
        return True
    return bool(re.search(r"lora[-_.].*(?:f16|bf16|f32|fp16|fp32|q\d|iq\d|ud-)",
                          low, re.IGNORECASE))


def _auxiliary_kind(path: str) -> str:
    """Return ``mtp``/``imatrix`` for auxiliary artifacts, otherwise ``''``.

    Both the basename and folder components are inspected: repositories often
    use ``mtp/model.gguf`` or ``imatrix/model-Q4_K_M.gguf`` as well as
    ``model-mtp-Q8_0.gguf``.
    """
    normalized = path.replace("\\", "/")
    base = os.path.basename(normalized).lower()
    if base.startswith(("mtp-", "mtp_", "mtp.")) or _MTP_RE.search(base):
        return "mtp"
    if base.startswith(("imatrix-", "imatrix_", "imatrix.")) or _IMATRIX_RE.search(base):
        return "imatrix"
    for component in normalized.lower().split("/")[:-1]:
        if component == "mtp" or component.startswith(("mtp-", "mtp_", "mtp.")):
            return "mtp"
        if component == "imatrix" or component.startswith(("imatrix-", "imatrix_", "imatrix.")):
            return "imatrix"
    return ""


def group_for_file(path: str) -> tuple:
    """Classify a repo file.

    Returns (kind, group_label, rank) where kind is one of:
      'mmproj', 'lora', 'quant', 'mtp', 'imatrix', 'other', 'file'
    rank is a float for sorting (higher = better quality).  Auxiliary kinds
    have rank zero and are never model-quantization candidates.
    """
    base = os.path.basename(path.replace("\\", "/"))
    low = base.lower()

    mm = mmproj_variant(path)
    if mm:
        label = f"mmproj-{mm}" if mm else "mmproj"
        rank = QUALITY_RANK.get(mm, 90)
        return "mmproj", label, rank
    if MMPROJ_RE.search(low):
        return "mmproj", "mmproj", 90

    if LORA_RE.search(base):
        lora_quant = detect_quant(base)
        if _explicit_lora_name(base):
            label = "lora" + (f"-{lora_quant}" if lora_quant else "")
            return "lora", label, QUALITY_RANK.get(lora_quant, 90)
        # Compatibility for older MyLoRA-LoRA-style names: retain the old
        # ``other`` category but give it a LoRA-specific identity so it still
        # cannot be merged with model-F16/model-Q4 groups.
        return "other", "lora:" + base, 90

    auxiliary = _auxiliary_kind(path)
    if auxiliary:
        # Keep different draft/calibration artifacts separate, but shards of
        # the same artifact belong to one group just like model quant shards.
        artifact = strip_shard(base)
        return auxiliary, f"{auxiliary}:{artifact}", 0

    q = detect_quant(base)
    if not q:
        # quant may live in a parent folder (TheBloke / unsloth layout)
        # Nearest folder wins; iterating from the root could select an outer
        # quant label instead of the actual v1/v2/Q8_0 folder.
        parents = [p for p in os.path.dirname(path.replace("\\", "/")).split("/") if p]
        for parent in reversed(parents):
            q = detect_quant(parent)
            if q:
                break
    if q:
        rank = quality_rank(q)
        return "quant", q, rank

    if low.endswith(".gguf"):
        return "other", "other:" + base, 0
    # Basic non-GGUF weight support: these files can still be selected and
    # given a rough fit estimate.  tokenizer.bin and similar metadata remain
    # ordinary files.
    is_weight = low.endswith((".safetensors", ".pt", ".pth", ".ckpt")) or (
        low.endswith(".bin") and re.search(r"model|weight|pytorch|consolidated", low))
    if is_weight:
        return "other", "other:" + base, 0
    return "file", "", 0


def _rank_fallback(q: str) -> float:
    """Unknown quant label -> estimate from its digits."""
    m = re.match(r"^(?:UD-|ICL-)?(?:IQ|Q|TQ)(\d)", q)
    if m:
        n = int(m.group(1))
        return min(88.0, max(20.0, n * 11.0))
    return 50.0


def bits_of(label: str) -> float:
    label = (label or "").upper()
    if label in BITS_BPW:
        return BITS_BPW[label]
    # UD-/ICL- are packaging prefixes, not different bit widths.
    bare = re.sub(r"^(?:UD|ICL)-", "", label)
    if bare in BITS_BPW:
        return BITS_BPW[bare]
    m = re.search(r"(?:IQ|Q|TQ)([2-8])(?:_K)?", bare)
    if m:
        return float(m.group(1)) + 0.5
    m = re.search(r"(?:F|FP|BF)(16|32)", bare)
    if m:
        return float(m.group(1))
    return 8.0


def params_from_name(name: str) -> tuple:
    """Extract ``(total_params_b, active_params_b)`` from a model name.

    MoE names such as ``Mixtral-8x7B`` describe 8 experts of 7B each; using
    only the final ``7B`` would underestimate the model by almost an order of
    magnitude.  The nominal total is reported (56B for 8x7B); an explicit
    ``A3B``/``A22B`` marker still supplies the active-parameter estimate.
    """
    total = active = 0.0
    moe = re.search(r"(?<![\d.])(\d+)\s*[xX]\s*(\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z0-9])",
                    name)
    if moe:
        total = float(moe.group(1)) * float(moe.group(2))
    else:
        m = re.search(r"(\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z0-9])", name)
        if m:
            total = float(m.group(1))
    m = re.search(r"[Aa](\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z0-9])", name)
    if m:
        active = float(m.group(1))
    return total, active


def params_from_size(size_bytes: int, label: str = "") -> float:
    """Estimate total parameters in billions from file size and bits/weight."""
    try:
        bpw = bits_of(label)
        if size_bytes <= 0 or bpw <= 0:
            return 0.0
        # Decimal billions are the convention used by model names.  The
        # estimate is intentionally approximate; it is only a fallback when
        # the name has no parameter count.
        return max(0.0, int(size_bytes) * 8.0 / (bpw * 1_000_000_000))
    except Exception:
        return 0.0


def _quant_component(p: str) -> bool:
    """True when a folder component is itself a quant label
    (TheBloke/unsloth layout: 'Q4_K_M/model.gguf')."""
    return bool(QUANT_RE.fullmatch(p.strip()))


def scope_of(path: str, kind: str, label: str) -> str:
    """Version scope of a file: its folder path, minus quant-like folders.

    * quant files   : folders that look like a quant label are stripped
                      ('UD-Q4_K_XL/model.gguf' -> root, 'v1/x-Q4.gguf' -> v1)
    * mmproj files  : quant-like folders stripped as well (an mmproj inside
                      'Q4_K_M/' belongs to the repo, not to that quant)
    * other (unlabeled gguf): full folder path kept — two same-named files
                      in different folders are genuinely different files
    """
    dirs = os.path.dirname(path.replace("\\", "/"))
    if not dirs:
        return ""
    parts = dirs.split("/")
    if kind in ("quant", "mmproj", "lora", "mtp", "imatrix"):
        parts = [p for p in parts if not _quant_component(p)]
    return "/".join(parts)


def classify_files(files: list) -> dict:
    """Group a repo file list, scope-aware.

    files: [{'path':..., 'size':..., 'sha256':...}]
    Returns {'groups': [ ... ] sorted}.

    Bug fixed ("all Q4 versions merged into one 101 GB group"):
      groups are keyed by (kind, SCOPE, label), not just (kind, label).
      The scope is the file's folder path with quant-like components
      stripped (TheBloke/unsloth layout: the folder IS the quant, not a
      separate version).  Root files, v1/ and v2/ copies of the same quant
      therefore stay three separate groups.

    Each group dict carries:
      kind, label (display; gets ' [scope]' suffix ONLY when the same
      label really exists in more than one scope), base_label, scope
      ('' = repo root), group_key (stable id used by the UI), rank,
      size, files.
    """
    groups: dict = {}

    def _add(key: str, g: dict, f: dict):
        g["size"] += int(f.get("size") or 0)
        g["files"].append(f)

    for f in files:
        kind, label, rank = group_for_file(f["path"])
        if kind == "file":
            # non-gguf: one group per path, no scope handling needed
            g = groups.setdefault(
                ("file", f["path"]),
                {"label": f["path"], "base_label": f["path"], "kind": kind,
                 "scope": "", "group_key": f"file|{f['path']}",
                 "rank": rank, "size": 0, "files": []})
            _add(("file", f["path"]), g, f)
            continue

        scope = scope_of(f["path"], kind, label)
        key = (kind, scope, label)
        g = groups.setdefault(
            key,
            {"label": label, "base_label": label, "kind": kind,
             "scope": scope, "group_key": f"{kind}|{scope}|{label}",
             "rank": rank, "size": 0, "files": []})
        _add(key, g, f)

    # display suffix: only when the same (kind, label) really appears in
    # more than one scope (e.g. root + v1/ + v2/ copies)
    scope_counts: dict = {}
    for g in groups.values():
        if g["kind"] != "file":
            scope_counts.setdefault((g["kind"], g["base_label"]),
                                    set()).add(g["scope"])
    for g in groups.values():
        if g["kind"] != "file" and \
                len(scope_counts[(g["kind"], g["base_label"])]) > 1:
            shown = g["scope"] if g["scope"] else "root"
            g["label"] = f'{g["base_label"]} [{shown}]'

    order = {"quant": 0, "lora": 1, "mmproj": 2,
             "mtp": 3, "imatrix": 4, "other": 5, "file": 6}
    out = sorted(groups.values(),
                 key=lambda g: (order[g["kind"]], -g["size"],
                                g.get("scope", ""), g["label"]))
    return {"groups": out}


def quality_rank(label: str) -> float:
    label = (label or "").upper()
    if label in QUALITY_RANK:
        return QUALITY_RANK[label]
    bare = re.sub(r"^(?:UD|ICL)-", "", label)
    if bare in QUALITY_RANK:
        return QUALITY_RANK[bare] + (2 if label.startswith("UD-") else 0)
    return _rank_fallback(label)
