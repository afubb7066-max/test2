# -*- coding: utf-8 -*-
"""
Hardware-fit estimation (fixes #16, #17).

Levels (matching the original request):
  green  : the whole model fits in memory (VRAM alone, or RAM on CPU/unified)
  yellow : runs with offloading between VRAM and RAM (slower, but runs)
  red    : does not fit VRAM+RAM -> only special programs that use the SSD as
           memory (mmap / heavy offload) can run it, and it will be very slow

Estimates include a KV-cache approximation (context length aware), use FREE
RAM (not total) for ordinary models, and reserve room for the OS.  The optional
MoE soft-offload estimate is separately marked when it relies on total RAM.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re

from . import quant as qmod
from . import gguf as gguf_mod

GREEN, YELLOW, RED = "green", "yellow", "red"


@dataclass
class FitInput:
    vram_gb: float = 0.0
    ram_free_gb: float = 0.0
    ram_total_gb: float = 0.0
    has_gpu: bool = False
    unified: bool = False
    context_tokens: int = 8192
    kv_per_b: float = 0.09          # GB KV cache per 1B params at 4k ctx
    ram_reserve_gb: float = 2.0
    vram_reserve_gb: float = 0.5
    params_b: float = 0.0           # total params (0 = unknown)
    active_b: float = 0.0           # active params for MoE (0 = unknown)
    # Identifies MoE models for KV estimation.  This is opt-in for direct
    # callers; annotate_groups derives it from the model name as well.
    moe: bool = False
    # Optional explicit KV parameter count.  The UI sets this to total params
    # for MoE models; the fallback keeps compatibility with old direct users
    # of FitInput while ensuring the application does not use active experts
    # to underestimate KV cache.
    kv_params_b: float = 0.0
    # Preferred application path: bytes of K+V cache for one token, derived
    # from GGUF n_layer/n_head_kv/head_dim rather than weight parameters.
    kv_bytes_per_token: float = 0.0
    kv_estimate_source: str = ""


def estimate_kv_gb(fi: FitInput) -> float:
    """Estimate KV cache from GGUF dimensions, with legacy fallback.

    GGUF metadata is authoritative whenever it is available.  The parameter
    formula remains only for old direct callers and for repositories where a
    bounded metadata Range request was unavailable; the source is recorded on
    each annotated group so the UI can distinguish the two cases.

    KV cache depends on layers/heads, not on the number of active MoE experts.
    ``kv_params_b`` lets the UI explicitly provide that total.  Explicit MoE
    callers also use total parameters; the legacy active-parameter fallback is
    retained only for old non-MoE direct callers.  ``annotate_groups`` always
    sets the correct total value.
    """
    if fi.kv_bytes_per_token > 0:
        return fi.kv_bytes_per_token * max(512, fi.context_tokens) / (1024 ** 3)
    p = fi.kv_params_b or fi.params_b
    if fi.moe and fi.params_b and not fi.kv_params_b:
        # An explicit MoE caller must not underestimate the model's KV cache
        # by using only the experts active for one token.  Keep the legacy
        # active-parameter fallback for old non-MoE direct callers.
        p = fi.params_b
    elif not fi.kv_params_b and fi.active_b:
        p = fi.active_b
    if p <= 0:
        return 0.0
    return fi.kv_per_b * p * (max(512, fi.context_tokens) / 4096.0)


def usable_memory(fi: FitInput) -> tuple:
    """Returns (vram_usable, ram_usable) after reserves."""
    ram_usable = max(0.0, fi.ram_free_gb - fi.ram_reserve_gb)
    if fi.unified:
        # Unified memory: total RAM is the GPU pool.  Use the detected unified
        # value when supplied, with total RAM as a safe fallback for old callers.
        unified_total = fi.vram_gb or fi.ram_total_gb
        return (max(0.0, min(unified_total, fi.ram_free_gb) - fi.ram_reserve_gb),
                0.0)
    return (max(0.0, fi.vram_gb - fi.vram_reserve_gb), ram_usable)


def fit_level(size_gb: float, fi: FitInput) -> tuple:
    """Return ``(level, need_gb, kv_gb)``.

    MoE's optional soft-offload assessment can use total RAM as a secondary
    estimate.  ``annotate_groups`` adds a warning when currently free RAM is
    insufficient, so the result is not presented as a guarantee.
    """
    kv = estimate_kv_gb(fi)
    overhead = 0.6                      # runtime buffers, activations
    need = size_gb + kv + overhead
    vram, ram = usable_memory(fi)
    ram_total_usable = max(0.0, fi.ram_total_gb - fi.ram_reserve_gb)

    if fi.unified:
        total = vram                     # one pool of memory
        if need <= total:
            return GREEN, need, kv
        return RED, need, kv

    if fi.has_gpu:
        if need <= vram:
            return GREEN, need, kv
        if need <= vram + ram:
            return YELLOW, need, kv
        if fi.moe and need <= vram + ram_total_usable:
            return YELLOW, need, kv
        return RED, need, kv

    # CPU-only: ordinary models require free RAM; MoE can receive the same
    # explicitly warned soft-offload assessment.
    if need <= ram:
        return GREEN, need, kv
    if fi.moe and need <= ram_total_usable:
        return YELLOW, need, kv
    return RED, need, kv


def fit_files(size_bytes: int, fi: FitInput) -> tuple:
    return fit_level(size_bytes / (1024 ** 3), fi)


def pick_badges(runnable: list, usable_total_gb: float) -> tuple:
    """Choose 'best quality runnable' and 'most balanced' labels (fix #17).

    runnable: [(label, size_gb, rank)] with level green/yellow only.
    Returns (best_label, balanced_label) — balanced may be None when
    identical to best.
    """
    if not runnable:
        return "", ""
    best = max(runnable, key=lambda t: t[2])
    balanced_candidates = [t for t in runnable
                           if t[1] <= usable_total_gb * 0.62]
    balanced = max(balanced_candidates, key=lambda t: t[2]) \
        if balanced_candidates else None
    if balanced and balanced[0] != best[0]:
        return best[0], balanced[0]
    return best[0], ""


def _name_is_moe(name: str) -> bool:
    return bool(re.search(
        r"(?:\d+\s*[xX]\s*\d+(?:\.\d+)?\s*[Bb](?![A-Za-z0-9])|"
        r"[Aa]\d+(?:\.\d+)?\s*[Bb](?![A-Za-z0-9]))", name or ""))


def annotate_groups(groups: list, fi: FitInput, model_name: str = "") -> list:
    """Attach fit levels, GGUF KV estimates and per-scope badges.

    GGUF metadata is preferred for every base-model group.  Parameter counts
    are retained only as a compatibility fallback when no bounded metadata
    read was possible; mmproj/LoRA/MTP/imatrix artifacts never contribute a
    model KV cache or a model-quality badge.
    """
    base_total, base_active = fi.params_b, fi.active_b
    if base_total <= 0:
        base_total, base_active = qmod.params_from_name(model_name)
    name_moe = _name_is_moe(model_name)
    if base_total > 0:
        # Preserve the old convenience side effect for direct callers.
        fi.params_b = base_total
        fi.active_b = base_active
        fi.kv_params_b = base_total

    results = []
    runnable_by_scope: dict = {}
    for g in groups:
        kind = g.get("kind", "other")
        label = g.get("base_label", g.get("label", ""))
        is_auxiliary = kind in ("mtp", "imatrix")
        if is_auxiliary:
            g["fit_level"] = ""
            g["need_gb"] = g.get("size", 0) / (1024 ** 3) + 0.6
            g["kv_gb"] = 0.0
            g["params_b"] = 0.0
            g["fit_warning"] = ""
            g["fit_moe"] = False
            g["fit_offload"] = False
            g["kv_estimate_source"] = ""
            g["badge"] = ""
            results.append(g)
            continue

        is_lora = kind == "lora" or str(label).lower().startswith("lora:")
        total, active = base_total, base_active
        if total <= 0 and kind in ("quant", "other") and not is_lora:
            total = qmod.params_from_size(g.get("size", 0), label)
            active = 0.0

        metadata = g.get("gguf_metadata") or {}
        per_token = float(g.get("kv_bytes_per_token", 0) or 0)
        if per_token <= 0 and metadata:
            per_token = float(gguf_mod.kv_bytes_per_token(metadata))
        group_moe = bool(fi.moe or g.get("moe", False) or
                         metadata.get("moe", False) or base_active > 0 or name_moe)
        source = "gguf" if per_token > 0 else "parameters"
        if per_token <= 0 and g.get("gguf_metadata_error"):
            source = "unavailable"
        group_fi = replace(
            fi, params_b=total, active_b=active,
            kv_params_b=total if per_token <= 0 else 0.0,
            kv_per_b=fi.kv_per_b if per_token <= 0 else 0.0,
            kv_bytes_per_token=per_token, moe=group_moe,
            kv_estimate_source=source)
        is_adapter = kind in ("mmproj", "lora", "file") or is_lora
        if is_adapter:
            # Adapters/projectors need their own memory, but not the base
            # model's KV cache.
            group_fi = replace(group_fi, params_b=0.0, active_b=0.0,
                               kv_params_b=0.0, kv_per_b=0.0,
                               kv_bytes_per_token=0.0, kv_estimate_source="")
        level, need, kv = fit_files(g["size"], group_fi)
        if is_adapter:
            kv = 0.0
        warning = ""
        if group_moe and level == YELLOW and not fi.unified:
            vram_free, ram_free = usable_memory(fi)
            if need > vram_free + ram_free:
                warning = "low_free_ram"
        g["fit_level"] = level
        g["need_gb"] = need
        g["kv_gb"] = kv
        g["fit_warning"] = warning
        g["fit_moe"] = group_moe
        g["fit_offload"] = bool(group_moe and level == YELLOW and
                                not is_adapter and not fi.unified)
        g["kv_estimate_source"] = group_fi.kv_estimate_source
        g["params_b"] = total if kind in ("quant", "other") and not is_lora else 0.0
        if level in (GREEN, YELLOW) and kind in ("quant", "other") and not is_lora:
            size_gb = g["size"] / (1024 ** 3)
            scope = g.get("scope", "")
            runnable_by_scope.setdefault(scope, []).append(
                (label, size_gb, g.get("rank", 0)))
        results.append(g)

    vram, ram = usable_memory(fi)
    badges_by_scope: dict = {}
    for scope, runnable in runnable_by_scope.items():
        badges_by_scope[scope] = pick_badges(runnable, vram + ram)

    for g in results:
        scope = g.get("scope", "")
        best, balanced = badges_by_scope.get(scope, ("", ""))
        name = g.get("base_label", g.get("label", ""))
        if best and name == best:
            g["badge"] = "best"
        elif balanced and name == balanced:
            g["badge"] = "balanced"
        else:
            g["badge"] = ""
    return results
