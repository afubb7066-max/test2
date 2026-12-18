# -*- coding: utf-8 -*-
"""Tests for the green/yellow/red fit logic + badges (fixes #16, #17)."""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import fit
from hfd.fit import FitInput, GREEN, YELLOW, RED


def fi(**kw):
    d = dict(vram_gb=8.0, ram_free_gb=32.0, ram_total_gb=32.0, has_gpu=True,
             unified=False, context_tokens=4096, kv_per_b=0.09,
             ram_reserve_gb=2.0, vram_reserve_gb=0.5, params_b=0.0, active_b=0.0)
    d.update(kw)
    return FitInput(**d)


def test_green_fits_in_vram():
    # 4 GB model, no known params -> kv = 0
    level, need, kv = fit.fit_level(4.0, fi())
    assert level == GREEN


def test_yellow_offload():
    # 10 GB > 7.5 GB VRAM but < 7.5 + 30 RAM
    level, _, _ = fit.fit_level(10.0, fi())
    assert level == YELLOW


def test_red_exceeds_vram_and_ram():
    level, _, _ = fit.fit_level(60.0, fi())
    assert level == RED


def test_kv_cache_counted():
    # 0.09 GB/B * 8B * (4096/4096) = 0.72 GB KV
    f = fi(params_b=8.0)
    level, need, kv = fit.fit_level(6.5, f)
    assert abs(kv - 0.72) < 0.05
    # without kv it would be green, with kv it must be yellow
    assert level == YELLOW


def test_context_scales_kv():
    f8k = fi(params_b=8.0)
    f32k = fi(params_b=8.0, context_tokens=32768)
    _, _, kv8 = fit.fit_level(1.0, f8k)
    _, _, kv32 = fit.fit_level(1.0, f32k)
    assert abs(kv32 / kv8 - 8.0) < 0.01


def test_moe_uses_active_params():
    f_total = fi(params_b=35.0, active_b=0.0, context_tokens=4096)
    f_active = fi(params_b=35.0, active_b=3.0, context_tokens=4096)
    _, _, kv_total = fit.fit_level(0, f_total)
    _, _, kv_active = fit.fit_level(0, f_active)
    assert kv_active < kv_total


def test_free_ram_not_total():
    # RAM free = 4 GB: 10 GB model can offload only 4-2=2 GB -> RED
    f = fi(vram_gb=8.0, ram_free_gb=4.0, ram_total_gb=32.0)
    level, _, _ = fit.fit_level(10.0, f)
    assert level == RED


def test_cpu_only():
    f = fi(vram_gb=0.0, has_gpu=False)
    level, _, _ = fit.fit_level(4.0, f)
    assert level == GREEN
    level, _, _ = fit.fit_level(50.0, f)
    assert level == RED


def test_apple_unified():
    f = fi(vram_gb=16.0, ram_free_gb=14.0, ram_total_gb=16.0, has_gpu=False,
           unified=True)
    level, _, _ = fit.fit_level(8.0, f)
    assert level == GREEN
    level, _, _ = fit.fit_level(40.0, f)
    assert level == RED


def test_badges_best_and_balanced():
    # usable = vram 7.5 + ram 30 = 37.5; balanced threshold = 23.25 GB
    runnable = [("Q8_0", 30.0, 88.0), ("Q4_K_M", 20.0, 64.0),
                ("Q6_K", 25.0, 78.0)]
    best, balanced = fit.pick_badges(runnable, 37.5)
    assert best == "Q8_0"
    assert balanced == "Q4_K_M"   # Q6_K (25) exceeds 62% of usable (23.25)


def test_badges_red_not_included():
    GB = 1024 ** 3
    groups = [
        {"label": "F16", "kind": "quant", "rank": 96, "size": 60 * GB},
        {"label": "Q8_0", "kind": "quant", "rank": 88, "size": 8 * GB},
    ]
    ann = fit.annotate_groups(
        [dict(g) for g in groups], fi(params_b=8.0), "test-8B")
    levels = {g["label"]: g["fit_level"] for g in ann}
    assert levels["F16"] == RED
    assert levels["Q8_0"] in (GREEN, YELLOW)


def test_badges_per_scope():
    """Each version (root/v1/v2) of the same model gets its own badges."""
    from hfd import quant as qmod
    GB = 1024 ** 3
    files = []
    for scope in ["", "v1/", "v2/"]:
        for label, size, rank in [("UD-Q4_K_XL", 20 * GB, 67),
                                  ("Q8_0", 30 * GB, 88)]:
            for i in (1, 2):
                files.append({"path": f"{scope}m-{label}-0000{i}-of-00002.gguf",
                              "size": size // 2})
    groups = qmod.classify_files(files)["groups"]
    ann = fit.annotate_groups(groups, fi(params_b=35.0, active_b=3.0), "m-35B")
    by_scope = {}
    for g in ann:
        if g["kind"] == "quant":
            by_scope.setdefault(g["scope"], []).append((g["base_label"],
                                                        g["badge"]))
    for scope, entries in by_scope.items():
        badges = dict(entries)
        assert badges["Q8_0"] == "best", f"scope {scope!r}"
        # both scopes contain identical content -> both get a badge
        assert "best" in badges.values()
