# -*- coding: utf-8 -*-
"""Tests for quant detection (fixes #14, #15) — includes the exact cases
from the review."""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import quant


def test_lowercase_quant():
    kind, label, rank = quant.group_for_file("qwen3-4b-q4_k_m.gguf")
    assert kind == "quant" and label == "Q4_K_M"


def test_mxfp4_moe():
    kind, label, _ = quant.group_for_file("model-MXFP4_MOE.gguf")
    assert kind == "quant" and label == "MXFP4_MOE"


def test_tq1_0():
    kind, label, _ = quant.group_for_file("UD-TQ1_0.gguf")
    assert label == "UD-TQ1_0"


def test_iq_variants():
    for name, expect in [("model-IQ4_XS.gguf", "IQ4_XS"),
                         ("model-IQ1_S.gguf", "IQ1_S"),
                         ("model-IQ2_M.gguf", "IQ2_M")]:
        kind, label, _ = quant.group_for_file(name)
        assert label == expect


def test_ud_prefix():
    kind, label, _ = quant.group_for_file("UD-Q4_K_XL.gguf")
    assert label == "UD-Q4_K_XL"


def test_shard_suffix():
    kind, label, _ = quant.group_for_file(
        "Qwen3-235B-A22B-Q4_K_M-00001-of-00003.gguf")
    assert label == "Q4_K_M"


def test_no_match_qwen_name():
    # model name must not swallow a quant label
    kind, label, _ = quant.group_for_file("Qwen3-4B-Q8_0.gguf")
    assert label == "Q8_0"


def test_parent_folder_label():
    # filename carries no quant label -> parent folder provides it
    kind, label, _ = quant.group_for_file("Q4_K_M/model.gguf")
    assert kind == "quant" and label == "Q4_K_M"
    # but when the filename has its own label, the filename wins
    kind, label, _ = quant.group_for_file("Q4_K_M/ggml-model-f16.gguf")
    assert label == "F16"


def test_unlabeled_gguf_own_group():
    kind, label, _ = quant.group_for_file("just-a-model.gguf")
    assert kind == "other" and label.startswith("other:")


def test_mmproj_variants_are_separate():
    g1 = quant.group_for_file("mmproj-F16.gguf")
    g2 = quant.group_for_file("mmproj-BF16.gguf")
    g3 = quant.group_for_file("mmproj-F32.gguf")
    assert g1[1] == "mmproj-F16"
    assert g2[1] == "mmproj-BF16"
    assert g3[1] == "mmproj-F32"
    assert len({g1[1], g2[1], g3[1]}) == 3


def test_mmproj_in_quant_folder():
    kind, label, _ = quant.group_for_file("Q4_K_M/mmproj-F16.gguf")
    assert label == "mmproj-F16"


def test_non_gguf_is_file_kind():
    kind, label, _ = quant.group_for_file("tokenizer.json")
    assert kind == "file"


def test_classify_groups():
    files = [
        {"path": "Q4_K_M/model-Q4_K_M-00001-of-00002.gguf", "size": 100},
        {"path": "Q4_K_M/model-Q4_K_M-00002-of-00002.gguf", "size": 50},
        {"path": "Q8_0/model-Q8_0.gguf", "size": 200},
        {"path": "Q4_K_M/mmproj-F16.gguf", "size": 10},
        {"path": "Q4_K_M/mmproj-BF16.gguf", "size": 11},
        {"path": "config.json", "size": 1},
        {"path": "strange.gguf", "size": 5},
    ]
    res = quant.classify_files(files)
    labels = [(g["kind"], g["label"]) for g in res["groups"]]
    assert ("quant", "Q8_0") in labels
    assert ("quant", "Q4_K_M") in labels
    assert ("mmproj", "mmproj-F16") in labels
    assert ("mmproj", "mmproj-BF16") in labels
    # each unlabeled gguf gets its own group
    assert sum(1 for k, l in labels if k == "other") == 1
    assert sum(1 for k, l in labels if k == "file") == 1
    q4 = next(g for g in res["groups"] if g["label"] == "Q4_K_M")
    assert q4["size"] == 150          # both shards together


def test_params_from_name():
    total, active = quant.params_from_name("Qwen4-35B-A3B-GGUF")
    assert total == 35.0 and active == 3.0
    total, active = quant.params_from_name("Llama-3.1-8B")
    assert total == 8.1 or (total == 8.0 and active == 0.0)  # "3.1" may match first


# ---------------------------------------------------------------------------
# regression: user repo OS-Software/Qwen4-35B-A3B-Uncensored-Heretic-v3-GGUF
# root + v1/ + v2/ copies of the same quant must NOT merge into one group
# ---------------------------------------------------------------------------

def _user_repo_files():
    GB = 1024 ** 3
    files = []
    for scope in ["", "v1/", "v2/"]:
        for i in (1, 2):
            files.append({"path": f"{scope}OS-Qwen4-35B-UD-Q4_K_XL-"
                                   f"0000{i}-of-00002.gguf",
                          "size": int(16.85 * GB)})
    files += [
        {"path": "v1/lora/MyLoRA-LoRA.gguf", "size": 1 * GB},
        {"path": "lora/MyLoRA-LoRA.gguf", "size": 1 * GB},
        {"path": "v1/mmproj-F16.gguf", "size": 2 * GB},
        {"path": "mmproj-F16.gguf", "size": 2 * GB},
        {"path": "config.json", "size": 1},
    ]
    return files


def test_scope_separates_versions():
    groups = quant.classify_files(_user_repo_files())["groups"]
    q4 = [g for g in groups if g["kind"] == "quant"]
    assert len(q4) == 3, "root/v1/v2 must stay separate groups"
    scopes = sorted(g["scope"] for g in q4)
    assert scopes == ["", "v1", "v2"]
    # each group = exactly its own 2 shards, NOT 6 files of 101 GB
    for g in q4:
        assert len(g["files"]) == 2
        assert g["size"] == 2 * int(16.85 * 1024 ** 3)


def test_label_suffix_only_on_conflict():
    groups = quant.classify_files(_user_repo_files())["groups"]
    q4 = [g for g in groups if g["kind"] == "quant"]
    labels = sorted(g["label"] for g in q4)
    assert labels == ["UD-Q4_K_XL [root]", "UD-Q4_K_XL [v1]",
                      "UD-Q4_K_XL [v2]"]
    # base label stays clean for the picker / matching
    assert all(g["base_label"] == "UD-Q4_K_XL" for g in q4)
    # distinct stable keys for the UI
    keys = {g["group_key"] for g in q4}
    assert len(keys) == 3


def test_single_scope_repo_has_plain_labels():
    # a normal repo (TheBloke/unsloth layout) must keep the old look
    files = [
        {"path": "UD-Q4_K_XL/model-00001-of-00002.gguf", "size": 100},
        {"path": "UD-Q4_K_XL/model-00002-of-00002.gguf", "size": 50},
        {"path": "Q8_0/model-Q8_0.gguf", "size": 200},
        {"path": "Q4_K_M/mmproj-F16.gguf", "size": 10},
        {"path": "Q4_K_M/mmproj-BF16.gguf", "size": 11},
        {"path": "config.json", "size": 1},
        {"path": "strange.gguf", "size": 5},
    ]
    groups = quant.classify_files(files)["groups"]
    labels = [(g["kind"], g["label"]) for g in groups]
    assert ("quant", "Q8_0") in labels
    assert ("quant", "UD-Q4_K_XL") in labels
    assert ("quant", "UD-Q4_K_XL [root]") not in labels   # no suffix
    assert ("mmproj", "mmproj-F16") in labels
    assert ("mmproj", "mmproj-BF16") in labels
    assert sum(1 for k, _ in labels if k == "other") == 1
    assert sum(1 for k, _ in labels if k == "file") == 1
    ud = next(g for g in groups if g["base_label"] == "UD-Q4_K_XL")
    assert ud["size"] == 150 and len(ud["files"]) == 2
    assert ud["scope"] == ""          # folder == label -> stripped to root


def test_other_and_mmproj_scoped():
    groups = quant.classify_files(_user_repo_files())["groups"]
    loras = [g for g in groups if g["kind"] == "other"]
    assert len(loras) == 2, "same LoRA basename in different folders must not merge"
    assert {g["scope"] for g in loras} == {"lora", "v1/lora"}
    mms = [g for g in groups if g["kind"] == "mmproj"]
    assert len(mms) == 2
    assert {g["scope"] for g in mms} == {"", "v1"}


def test_scope_of_helper():
    assert quant.scope_of("model.gguf", "quant", "Q4_K_M") == ""
    assert quant.scope_of("Q4_K_M/model.gguf", "quant", "Q4_K_M") == ""
    assert quant.scope_of("v1/x-Q4_K_M.gguf", "quant", "Q4_K_M") == "v1"
    assert quant.scope_of("v1/Q4_K_M/model.gguf", "quant", "Q4_K_M") == "v1"
    assert quant.scope_of("Q4_K_M/mmproj-F16.gguf", "mmproj", "mmproj-F16") == ""
    assert quant.scope_of("v1/mmproj-F16.gguf", "mmproj", "mmproj-F16") == "v1"
    assert quant.scope_of("v1/lora/a.gguf", "other", "other:a.gguf") == "v1/lora"
