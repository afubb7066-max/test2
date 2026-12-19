# -*- coding: utf-8 -*-
"""Focused offline coverage for the nine review items."""

from __future__ import annotations

import hashlib
import http.server
import os
import struct
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import gguf, i18n
from hfd.engine import Engine, auto_tuning_enabled
from hfd.fit import FitInput, YELLOW, annotate_groups
from hfd.tasks import FileSpec, Task


def _gguf_prefix(entries: dict) -> bytes:
    """Build a tiny valid GGUF header containing only scalar metadata."""
    types = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i",
             6: "<f", 10: "<Q", 11: "<q", 12: "<d"}
    values = []
    for key, (kind, value) in entries.items():
        raw_key = key.encode("utf-8")
        if kind == 8:
            raw_value = value.encode("utf-8")
            encoded = struct.pack("<Q", len(raw_value)) + raw_value
        else:
            encoded = struct.pack(types[kind], value)
        values.append(struct.pack("<Q", len(raw_key)) + raw_key +
                      struct.pack("<I", kind) + encoded)
    return b"GGUF" + struct.pack("<IQQ", 2, 0, len(values)) + b"".join(values)


def test_bundled_vazirmatn_fonts_are_real_ttf_files():
    root = os.path.join(os.path.dirname(__file__), "..", "fonts")
    for name in ("Vazirmatn-Regular.ttf", "Vazirmatn-Bold.ttf"):
        path = os.path.join(root, name)
        assert os.path.getsize(path) > 1000
        with open(path, "rb") as handle:
            assert handle.read(4) in (b"\x00\x01\x00\x00", b"OTTO", b"true")
    assert os.path.getsize(os.path.join(root, "OFL.txt")) > 1000


def test_sha_progress_is_persisted_and_large_files_can_be_skipped(tmp_path):
    cfg = {"verify_sha256": True, "verify_sha256_max_mb": 1,
           "max_connections": 1, "max_parallel_tasks": 1,
           "schedule_enabled": False}
    snapshots = []
    eng = Engine(lambda: cfg, {"progress": snapshots.append},
                 str(tmp_path / "tasks.json"))
    task = Task("o/r", files=[FileSpec("large.gguf", 2 * 1024 * 1024, "a" * 64)],
                dest_root=str(tmp_path / "out"), task_id="sha-large")
    eng.tasks = [task]
    spec = task.files[0]
    eng.enqueue_verify(task, spec, str(tmp_path / "large.gguf"))
    assert spec.verify_state == "skipped_large"
    assert eng._verify_q.unfinished_tasks == 0
    assert snapshots[-1][0]["file_verify"][0]["state"] == "skipped_large"

    # A small file is actually hashed and emits a verified terminal snapshot.
    cfg["verify_sha256_max_mb"] = 0
    payload = b"checksum me" * 1000
    path = tmp_path / "small.bin"
    path.write_bytes(payload)
    small = FileSpec("small.bin", len(payload), hashlib.sha256(payload).hexdigest())
    task.files.append(small)
    eng.enqueue_verify(task, small, str(path))
    deadline = time.monotonic() + 5
    while small.verify_state not in ("verified", "failed") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert small.verify_state == "verified"
    assert small.verify_done == len(payload)
    assert small.verify_progress == 100.0
    restored = FileSpec.from_dict(small.to_dict())
    assert restored.verify_state == "verified"
    assert restored.verify_done == len(payload)
    eng.shutdown()


def test_interrupted_verification_is_requeued_after_restart(tmp_path):
    from hfd.tasks import load_queue, save_queue

    payload = b"complete file before the restart" * 100
    digest = hashlib.sha256(payload).hexdigest()
    task = Task(
        "o/r", files=[FileSpec(
            "file.bin", len(payload), digest, state="completed",
            done_bytes=len(payload), verify_state="verifying", verify_done=7)],
        dest_root=str(tmp_path / "out"), task_id="restart-sha",
        state="Completed")
    final = tmp_path / "out" / "o" / "r" / "file.bin"
    final.parent.mkdir(parents=True)
    final.write_bytes(payload)
    tasks_path = str(tmp_path / "tasks.json")
    save_queue([task], tasks_path)

    # Simulate both persistence boundaries: a saved verifying state becomes a
    # pending state on load, then Engine restarts the hash from byte zero.
    restored = load_queue(tasks_path, auto_start=False)
    assert restored[0].files[0].verify_state == "pending"
    assert restored[0].files[0].verify_done == 0
    cfg = {"verify_sha256": True, "verify_sha256_max_mb": 0,
           "max_connections": 1, "max_parallel_tasks": 1,
           "schedule_enabled": False}
    eng = Engine(lambda: cfg, {"progress": lambda _snapshots: None}, tasks_path)
    try:
        eng.load_queue(restored)
        deadline = time.monotonic() + 5
        while restored[0].files[0].verify_state not in ("verified", "failed") \
                and time.monotonic() < deadline:
            time.sleep(0.02)
        assert restored[0].files[0].verify_state == "verified"
        assert restored[0].files[0].verify_done == len(payload)
    finally:
        eng.shutdown()


def test_speed_limit_disables_task_connection_tuning():
    assert auto_tuning_enabled({"auto_connections": True, "speed_limit_mbps": 0})
    assert not auto_tuning_enabled({"auto_connections": True, "speed_limit_mbps": 2})
    assert not auto_tuning_enabled({"auto_connections": False, "speed_limit_mbps": 0})


def test_gguf_exact_dimensions_and_range_growth():
    prefix = _gguf_prefix({
        "n_layer": (4, 3),
        "n_head_kv": (4, 2),
        "head_dim": (4, 64),
    })
    # A payload after the metadata must never be needed for the estimate.
    payload = prefix + b"tensor-data-that-must-not-be-read"
    ranges = []

    def read_range(start, end):
        ranges.append((start, end))
        return payload[start:end + 1]

    info = gguf.read_gguf_metadata(read_range, file_size=len(payload),
                                   initial_bytes=8, max_bytes=4096)
    assert info["n_layer"] == 3
    assert info["n_head_kv"] == 2
    assert info["head_dim"] == 64
    assert gguf.kv_bytes_per_token(info) == 3 * 2 * (64 + 64) * 2
    assert ranges and all(start == 0 for start, _ in ranges)
    assert max(end for _, end in ranges) < len(prefix) + 100


def test_gguf_standard_aliases_and_moe_fit_guidance():
    prefix = _gguf_prefix({
        "llm.block_count": (4, 4),
        "attention.head_count_kv": (4, 2),
        "attention.key_length": (4, 32),
        "attention.value_length": (4, 32),
        "llm.context_length": (4, 8192),
        "llm.expert_count": (4, 8),
    })
    payload = prefix + b"tensor-data"
    calls = []

    class Client:
        def read_range(self, _repo_id, _filename, **kwargs):
            calls.append((kwargs["start"], kwargs["end"]))
            return payload[kwargs["start"]:kwargs["end"] + 1]

    group = {"kind": "quant", "label": "Q4_K_M", "base_label": "Q4_K_M",
             "rank": 64, "size": 20 * 1024 ** 3, "scope": "",
             "files": [{"path": "model-Q4_K_M.gguf", "size": len(payload)}]}
    gguf.attach_gguf_metadata([group], Client(), "o/r")
    assert len(calls) == 1
    info = group["gguf_metadata"]
    assert info["moe"] is True
    assert info["context_tokens"] == 8192
    per_token = group["kv_bytes_per_token"]
    assert per_token == gguf.kv_bytes_per_token(info)

    # Do not inject kv_bytes_per_token into FitInput: annotate_groups must
    # obtain it from the metadata attached by the Range reader.
    fi = FitInput(vram_gb=8, ram_free_gb=3.5, ram_total_gb=32,
                  has_gpu=True, context_tokens=4096, kv_per_b=99,
                  params_b=100, active_b=3)
    annotated = annotate_groups([group], fi, "dense-name-without-moe-marker")[0]
    expected_gb = per_token * 4096 / (1024 ** 3)
    assert annotated["kv_gb"] == pytest.approx(expected_gb)
    assert annotated["fit_level"] == YELLOW
    assert annotated["fit_offload"] is True
    assert annotated["kv_estimate_source"] == "gguf"


def test_attach_gguf_metadata_shares_quant_variant_read():
    payload = _gguf_prefix({
        "n_layer": (4, 3),
        "n_head_kv": (4, 2),
        "head_dim": (4, 64),
    }) + b"tensor-data"
    calls = []

    class Client:
        def read_range(self, _repo_id, filename, **kwargs):
            calls.append((filename, kwargs["start"], kwargs["end"]))
            return payload[kwargs["start"]:kwargs["end"] + 1]

    groups = [
        {"kind": "quant", "base_label": "Q4_K_M", "scope": "",
         "files": [{"path": "model-Q4_K_M.gguf", "size": len(payload)}]},
        {"kind": "quant", "base_label": "Q5_K_M", "scope": "",
         "files": [{"path": "model-Q5_K_M.gguf", "size": len(payload) + 100}]},
    ]
    gguf.attach_gguf_metadata(groups, Client(), "o/r")

    # Both are quant variants of model.gguf: one bounded read, using the
    # smaller representative, is enough for both KV estimates.
    assert len(calls) == 1
    assert calls[0][0] == "model-Q4_K_M.gguf"
    assert all(g["kv_estimate_source"] == "gguf" for g in groups)
    assert all(g["kv_bytes_per_token"] > 0 for g in groups)
    assert groups[0]["gguf_metadata"] == groups[1]["gguf_metadata"]


def test_attach_gguf_metadata_reads_distinct_families_in_parallel():
    payload = _gguf_prefix({
        "n_layer": (4, 3),
        "n_head_kv": (4, 2),
        "head_dim": (4, 64),
    }) + b"tensor-data"
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    calls = []
    active = 0
    max_active = 0

    class Client:
        def read_range(self, _repo_id, filename, **kwargs):
            nonlocal active, max_active
            with lock:
                calls.append(filename)
                active += 1
                max_active = max(max_active, active)
            try:
                # A sequential implementation cannot pass this barrier.
                barrier.wait(timeout=5)
                return payload[kwargs["start"]:kwargs["end"] + 1]
            finally:
                with lock:
                    active -= 1

    groups = [
        {"kind": "quant", "base_label": "Q4_K_M", "scope": "",
         "files": [{"path": "alpha-Q4_K_M.gguf", "size": len(payload)}]},
        {"kind": "quant", "base_label": "Q5_K_M", "scope": "",
         "files": [{"path": "beta-Q5_K_M.gguf", "size": len(payload)}]},
    ]
    gguf.attach_gguf_metadata(groups, Client(), "o/r")

    assert len(calls) == 2
    assert max_active == 2
    assert all(g["kv_estimate_source"] == "gguf" for g in groups)


def test_i18n_import_does_not_force_persian_and_retranslation_works():
    # The entry point, rather than module import, chooses the saved language.
    assert i18n.language() in i18n.LANGS
    i18n.set_language("en")
    assert i18n.tr("sha256") == "SHA256"
    assert "--n-cpu-moe" in i18n.tr("fit_warning_moe")
    i18n.set_language("fa")
    assert i18n.tr("verify_verified") == "صحیح"
    i18n.set_language("en")


def test_hf_range_read_does_not_forward_token_to_cdn():
    from hfd.hfapi import HfClient

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Range"),
                         self.headers.get("Authorization")))
            if self.path.startswith("/resolve/"):
                self.send_response(302)
                self.send_header("Location", "http://localhost:%d/cdn/model.gguf" % self.server.server_address[1])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/cdn/"):
                body = b"0123456789abcdef"
                self.send_response(206)
                self.send_header("Content-Range", "bytes 2-5/16")
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(body[2:6])
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        client = HfClient(token="secret", endpoint=endpoint)
        client.resolve_url = lambda *_args, **_kwargs: endpoint + "/resolve/model.gguf"
        assert client.read_range("o/r", "model.gguf", start=2, end=5) == b"2345"
        assert seen[0][2] == "Bearer secret"
        assert seen[1][2] is None
        assert seen[1][1] == "bytes=2-5"
    finally:
        server.shutdown()
        server.server_close()


def test_log_filter_matches_level_and_context():
    # Keep this as a small pure helper test; Qt coloring itself is covered by
    # the optional Windows UI smoke test.
    from hfd.logutil import log_matches
    record = {"message": "reset", "level": "warning", "path": "model.gguf",
              "host": "cdn.example", "reason": "10054"}
    assert log_matches(record, "WARNING")
    assert log_matches(record, "model.gguf")
    assert log_matches(record, "10054")
    assert not log_matches(record, "completed")
