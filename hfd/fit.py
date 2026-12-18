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

from dataclasses import dataclass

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


def estimate_kv_gb(fi: FitInput) -> float:
    """KV cache estimate: 0.09 GB per 1B params @4k, scaled by context.

    For MoE models KV scales with the *active* experts, so we prefer active_b.
    The multiplier is user-tunable (settings kv_per_b) — this is an estimate.
    """
    p = fi.active_b or fi.params_b
    if p <= 0:
        return 0.0
    return fi.kv_per_b * p * (max(512, fi.context_tokens) / 4096.0)


def usable_memory(fi: FitInput) -> tuple:
    """Returns (vram_usable, ram_usable) after reserves."""
    ram_usable = max(0.0, fi.ram_free_gb - fi.ram_reserve_gb)
    if fi.unified:
        # unified memory: total RAM IS the GPU memory
        return (max(0.0, min(fi.vram_gb, fi.ram_free_gb) - fi.ram_reserve_gb),
                ram_usable)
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
    """Attach fit level + badges to a group list from quant.classify_files.

    Returns the same list with each group dict extended by:
      fit_level, need_gb, kv_gb, badge ('best'|'balanced'|'')

    Badges are computed PER SCOPE (root / v1 / v2 ...): each version of the
    model gets its own 'best' and 'balanced' pick, because the user downloads
    exactly one scope.  Groups without a 'scope' field (old callers/tests)
    all land in one implicit scope, so behaviour is unchanged for them.
    """
    if fi.params_b <= 0:
        total, active = qmod.params_from_name(model_name)
        fi.params_b = total
        fi.active_b = active

    results = []
    runnable_by_scope: dict = {}
    for g in groups:
        level, need, kv = fit_files(g["size"], fi)
        g["fit_level"] = level
        g["need_gb"] = need
        g["kv_gb"] = kv
        if level in (GREEN, YELLOW) and g["kind"] in ("quant", "other"):
            size_gb = g["size"] / (1024 ** 3)
            scope = g.get("scope", "")
            runnable_by_scope.setdefault(scope, []).append(
                (g["base_label"] if "base_label" in g else g["label"],
                 size_gb, g["rank"]))
        results.append(g)

    vram, ram = usable_memory(fi)
    badges_by_scope: dict = {}
    for scope, runnable in runnable_by_scope.items():
        best, balanced = pick_badges(runnable, vram + ram)
        badges_by_scope[scope] = (best, balanced)

    for g in results:
        scope = g.get("scope", "")
        best, balanced = badges_by_scope.get(scope, ("", ""))
        name = g["base_label"] if "base_label" in g else g["label"]
        if best and name == best:
            g["badge"] = "best"
        elif balanced and name == balanced:
            g["badge"] = "balanced"
        else:
            g["badge"] = ""
    return results
