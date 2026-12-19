# -*- coding: utf-8 -*-
"""Regression tests for the review findings about model selection and fit."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import fit, quant
from hfd.fit import FitInput, YELLOW


GB = 1024 ** 3


def test_mtp_and_imatrix_are_auxiliary_not_model_quants():
    cases = [
        ("mtp-Q8_0.gguf", "mtp"),
        ("model-mtp-BF16.gguf", "mtp"),
        ("imatrix-Q4_K_M.gguf", "imatrix"),
        ("model.imatrix.gguf", "imatrix"),
        ("mtp/model.gguf", "mtp"),
        ("imatrix/model-Q4_K_M.gguf", "imatrix"),
        (r"mtp\model-Q8_0.gguf", "mtp"),
        (r"imatrix\model-Q4_K_M.gguf", "imatrix"),
        (r"folder\model-mtp-BF16.gguf", "mtp"),
    ]
    for name, expected in cases:
        kind, label, rank = quant.group_for_file(name)
        assert kind == expected
        assert label.startswith(expected + ":")
        assert rank == 0

    files = [
        {"path": "model-Q8_0.gguf", "size": 56 * GB},
        {"path": "mtp-BF16.gguf", "size": 3 * GB},
        {"path": "imatrix-Q4_0.gguf", "size": 1 * GB},
    ]
    groups = quant.classify_files(files)["groups"]
    model = next(g for g in groups if g["kind"] == "quant")
    assert model["base_label"] == "Q8_0"
    assert model["size"] == 56 * GB
    assert {g["kind"] for g in groups} == {"quant", "mtp", "imatrix"}


def test_auxiliary_shards_stay_together_without_joining_model_quant():
    files = [
        {"path": "draft-mtp-Q8_0-00001-of-00002.gguf", "size": 2 * GB},
        {"path": "draft-mtp-Q8_0-00002-of-00002.gguf", "size": 3 * GB},
        {"path": "model-Q8_0.gguf", "size": 50 * GB},
    ]
    groups = quant.classify_files(files)["groups"]
    mtp = [g for g in groups if g["kind"] == "mtp"]
    assert len(mtp) == 1
    assert mtp[0]["size"] == 5 * GB
    model = next(g for g in groups if g["kind"] == "quant")
    assert model["size"] == 50 * GB


def test_moe_soft_offload_has_low_free_ram_warning():
    fi = FitInput(
        vram_gb=8.0, ram_free_gb=3.5, ram_total_gb=31.7,
        has_gpu=True, unified=False, context_tokens=4096,
        kv_per_b=0.09, ram_reserve_gb=2.0, vram_reserve_gb=0.5,
        params_b=35.0, active_b=3.0,
    )
    groups = [{
        "label": "Q4_K_M", "base_label": "Q4_K_M", "kind": "quant",
        "rank": 64, "size": 20 * GB, "scope": "",
    }]
    annotated = fit.annotate_groups(
        groups, fi, model_name="Qwen4-35B-A3B")[0]
    assert annotated["fit_level"] == YELLOW
    assert annotated["fit_warning"] == "low_free_ram"
    assert annotated["badge"] == "best"


def test_explicit_moe_uses_total_params_for_kv():
    fi = FitInput(params_b=35.0, active_b=3.0, moe=True,
                  context_tokens=4096, kv_per_b=0.09)
    _, _, kv = fit.fit_level(0, fi)
    assert abs(kv - 35.0 * 0.09) < 0.001


def test_non_moe_low_free_ram_has_no_moe_warning():
    fi = FitInput(
        vram_gb=8.0, ram_free_gb=3.5, ram_total_gb=31.7,
        has_gpu=True, unified=False, context_tokens=4096,
        kv_per_b=0.09, ram_reserve_gb=2.0, vram_reserve_gb=0.5,
        params_b=35.0, active_b=0.0, moe=False,
    )
    groups = [{
        "label": "Q4_K_M", "base_label": "Q4_K_M", "kind": "quant",
        "rank": 64, "size": 20 * GB, "scope": "",
    }]
    annotated = fit.annotate_groups(groups, fi, model_name="model-35B")[0]
    assert annotated["fit_level"] == fit.RED
    assert annotated["fit_warning"] == ""
    assert annotated["badge"] == ""
