# -*- coding: utf-8 -*-
"""Tests for linkparse (fix #23) — includes every case from the review."""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import linkparse


def p(s):
    return linkparse.parse_link(s)


def test_full_url():
    r = p("https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF")
    assert r["repo_id"] == "unsloth/Qwen4-35B-A3B-GGUF"
    assert r["revision"] == "main"
    assert r["repo_type"] == "model"
    assert not r["single_file"]


def test_no_scheme_huggingface():
    r = p("huggingface.co/owner/repo")
    assert r["repo_id"] == "owner/repo"


def test_short_host_hf_co():
    r = p("hf.co/owner/repo")
    assert r and r["repo_id"] == "owner/repo"


def test_www_prefix():
    r = p("www.huggingface.co/owner/repo")
    assert r["repo_id"] == "owner/repo"


def test_plain_repo_id():
    r = p("unsloth/Qwen4-35B-A3B-GGUF")
    assert r["repo_id"] == "unsloth/Qwen4-35B-A3B-GGUF"


def test_revision_shorthand():
    r = p("owner/repo@dev")
    assert r["revision"] == "dev"


def test_tree_branch():
    r = p("https://huggingface.co/owner/repo/tree/main")
    assert r["revision"] == "main" and not r["single_file"]


def test_branch_with_slash():
    r = p("https://huggingface.co/owner/repo/tree/feature/x")
    assert r["revision"] == "feature/x"


def test_blob_single_file():
    r = p("https://huggingface.co/owner/repo/blob/main/model-Q4_K_M.gguf")
    assert r["revision"] == "main"
    assert r["single_file"] == "model-Q4_K_M.gguf"


def test_resolve_url():
    r = p("https://huggingface.co/owner/repo/resolve/main/model-Q4_K_M.gguf")
    assert r["single_file"] == "model-Q4_K_M.gguf"
    assert r["revision"] == "main"


def test_resolve_branch_no_file():
    r = p("https://huggingface.co/owner/repo/resolve/develop")
    assert r["revision"] == "develop"


def test_dataset_url():
    r = p("https://huggingface.co/datasets/owner/name")
    assert r["repo_type"] == "dataset" and r["repo_id"] == "owner/name"


def test_query_string_ignored():
    r = p("https://huggingface.co/owner/repo?not-for-ai=true")
    assert r["repo_id"] == "owner/repo"


def test_angle_brackets():
    r = p("<https://huggingface.co/owner/repo>")
    assert r["repo_id"] == "owner/repo"


def test_ollama_style_quant_hint():
    r = p("hf.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M")
    assert r["repo_id"] == "bartowski/Llama-3.2-1B-Instruct-GGUF"
    assert r["quant_hint"] == "Q4_K_M"


def test_ollama_style_no_scheme():
    r = p("bartowski/Llama-3.2-1B-Instruct-GGUF:q8_0")
    assert r["quant_hint"] == "Q8_0"


def test_invalid_single_segment():
    assert p("just-a-word") is None


def test_invalid_empty():
    assert p("") is None
    assert p("   ") is None


def test_trailing_slashes():
    r = p("https://huggingface.co/owner/repo/")
    assert r["repo_id"] == "owner/repo"


def test_multiline_dedup():
    text = ("huggingface.co/owner/repo\n"
            "https://huggingface.co/owner/repo\n"
            "other/repo\n"
            "\n"
            "not-a-link\n")
    ok, bad = linkparse.parse_links_multiline(text)
    assert len(ok) == 2
    assert len(bad) == 1
