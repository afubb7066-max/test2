# -*- coding: utf-8 -*-
"""
Hardware-fit estimation (fixes #16, #17).

Levels (matching the original request):
  green  : the whole model fits in memory (VRAM alone, or RAM on CPU/unified)
  yellow : runs with offloading between VRAM and RAM (slower, but runs)
  red    : does not fit VRAM+RAM -> only special programs that use the SSD as
           memory (mmap / heavy offload) can run it, and it will be very slow

Estimates include a KV-cache approximation (context length aware), use FREE
RAM (not total), and reserve room for the OS.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from . import quant as qmod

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
    # Optional explicit KV parameter count.  The UI sets this to total params
    # for MoE models; the fallback keeps compatibility with old direct users
    # of FitInput while ensuring the application does not use active experts
    # to underestimate KV cache.
    kv_params_b: float = 0.0


def estimate_kv_gb(fi: FitInput) -> float:
    """Estimate KV cache from total model parameters and context length.

    KV cache depends on layers/heads, not on the number of active MoE experts.
    ``kv_params_b`` lets the UI explicitly provide that total.  The legacy
    active-parameter fallback is retained only for old direct callers which
    construct FitInput themselves; ``annotate_groups`` always sets the correct
    total value.
    """
    p = fi.kv_params_b or fi.params_b
    if not fi.kv_params_b and fi.active_b:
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
    """Returns (level, need_gb, kv_gb)."""
    kv = estimate_kv_gb(fi)
    overhead = 0.6                      # runtime buffers, activations
    need = size_gb + kv + overhead
    vram, ram = usable_memory(fi)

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
        return RED, need, kv

    # CPU-only
    if need <= ram:
        return GREEN, need, kv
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


def annotate_groups(groups: list, fi: FitInput, model_name: str = "") -> list:
    """Attach fit levels and per-scope badges to quant groups.

    Parameter count is estimated from the model name first and from GGUF size
    as a fallback.  mmproj/LoRA artifacts never contribute a model KV cache.
    Each scope gets independent badges because the user normally downloads one
    version of a repository.
    """
    base_total, base_active = fi.params_b, fi.active_b
    if base_total <= 0:
        base_total, base_active = qmod.params_from_name(model_name)
    if base_total > 0:
        # Preserve the old convenience side effect for callers which inspect
        # FitInput after annotation, while using the correct total for KV.
        fi.params_b = base_total
        fi.active_b = base_active
        fi.kv_params_b = base_total

    results = []
    runnable_by_scope: dict = {}
    for g in groups:
        kind = g.get("kind", "other")
        label = g.get("base_label", g.get("label", ""))
        is_lora = kind == "lora" or str(label).lower().startswith("lora:")
        total, active = base_total, base_active
        if total <= 0 and kind in ("quant", "other") and not is_lora:
            total = qmod.params_from_size(g.get("size", 0), label)
            active = 0.0

        group_fi = replace(fi, params_b=total, active_b=active,
                           kv_params_b=total)
        if kind in ("mmproj", "lora", "file") or is_lora:
            # Adapters/projectors need their own memory, but not the base
            # model's KV cache.
            group_fi = replace(group_fi, params_b=0.0, active_b=0.0,
                               kv_params_b=0.0, kv_per_b=0.0)
        level, need, kv = fit_files(g["size"], group_fi)
        if kind in ("mmproj", "lora", "file") or is_lora:
            kv = 0.0
        g["fit_level"] = level
        g["need_gb"] = need
        g["kv_gb"] = kv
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
