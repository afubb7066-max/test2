# -*- coding: utf-8 -*-
"""Regression tests for the three independent code-review reports."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd import config, fsutil, linkparse, quant, security
from hfd.engine import AutoConnectionTuner, ConnectionLimiter, Engine, FileJob
from hfd.hardware import Gpu, Hardware
from hfd.tasks import FileSpec, Task


# ---------------------------------------------------------------------------
# security / atomic persistence
# ---------------------------------------------------------------------------

def test_plain_token_fallback_and_config_never_persists_token(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(security, "_keyring_usable", lambda: False)
    monkeypatch.setattr(security, "_hf_cache_candidates", lambda: [])
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGING_FACE_HUB_TOKEN", raising=False)

    assert security.save_token("hf_secret") == (True, "plainfile")
    assert security.load_token() == "hf_secret"
    config.save({"language": "en", "token": "hf_secret"})
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert "token" not in saved
    assert security.load_token() == "hf_secret"
    assert security.save_token("")[0]
    assert security.load_token() == ""


def test_atomic_json_has_no_shared_tmp_file(tmp_path):
    path = str(tmp_path / "state.json")

    def write(i):
        fsutil.atomic_write_json(path, {"writer": i, "value": i * 10})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(20)))
    assert json.loads((tmp_path / "state.json").read_text())["writer"] in range(20)
    assert not list(tmp_path.glob(".tmp-*"))


def test_fsync_errors_are_not_silently_ignored(tmp_path, monkeypatch):
    path = tmp_path / "data.bin"
    path.write_bytes(b"data")

    def fail(_fd):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(fsutil.os, "fsync", fail)
    with path.open("rb") as handle:
        with pytest.raises(OSError, match="simulated fsync failure"):
            fsutil.fsync_file(handle)


def test_structured_log_record_preserves_level_and_context(tmp_path):
    records = []
    legacy = []
    eng = Engine(lambda: {}, {"log_record": records.append, "log": legacy.append},
                 str(tmp_path / "tasks.json"))
    eng._log("rate limited", level="warning", path="model.gguf", host="cdn.test")
    assert records[0]["level"] == "warning"
    assert records[0]["path"] == "model.gguf"
    assert records[0]["host"] == "cdn.test"
    assert legacy == []
    eng.shutdown()


def test_network_log_redaction_removes_signed_url_secrets():
    from hfd.engine import _redact_log_text
    text = _redact_log_text(
        "https://user:pass@cdn.test/file?Signature=secret&Token=abc")
    assert "secret" not in text
    assert "abc" not in text
    assert "user:pass" not in text
    assert "cdn.test" in text


def test_safe_join_rejects_absolute_paths_before_stripping(tmp_path):
    with pytest.raises(fsutil.UnsafePath):
        fsutil.safe_join(str(tmp_path), "/etc/passwd")
    with pytest.raises(fsutil.UnsafePath):
        fsutil.safe_join(str(tmp_path), "C:\\Windows\\system32\\x")


def test_settings_validation_rejects_bad_time_and_endpoint():
    cfg = config.defaults()
    cfg["schedule_from"] = "25:99"
    cfg["hf_endpoint"] = "not-a-url"
    errors = config.validate_settings(cfg)
    assert any("schedule_from" in e for e in errors)
    assert any("endpoint" in e for e in errors)


# ---------------------------------------------------------------------------
# links / quant / hardware
# ---------------------------------------------------------------------------

def test_tree_folder_and_nested_file_are_not_revision():
    folder = linkparse.parse_link(
        "https://huggingface.co/o/r/tree/main/UD-Q4_K_XL")
    assert folder["revision"] == "main"
    assert folder["folder"] == "UD-Q4_K_XL"
    nested = linkparse.parse_link(
        "https://huggingface.co/o/r/tree/main/v1/model.gguf")
    assert nested["revision"] == "main"
    assert nested["single_file"] == "v1/model.gguf"


def test_single_segment_hf_url_is_a_repo_not_an_invalid_link():
    parsed = linkparse.parse_link("https://huggingface.co/gpt2")
    assert parsed["repo_id"] == "gpt2"
    assert parsed["revision"] == "main"


def test_encoded_refs_and_extensionless_blob():
    ref = linkparse.parse_link(
        "https://huggingface.co/o/r/resolve/refs%2Fpr%2F1/x.gguf")
    assert ref["revision"] == "refs/pr/1"
    assert ref["single_file"] == "x.gguf"
    blob = linkparse.parse_link("https://huggingface.co/o/r/blob/main/LICENSE")
    assert blob["single_file"] == "LICENSE"


def test_multiline_keeps_distinct_files_in_same_repo():
    parsed, bad = linkparse.parse_links_multiline(
        "https://huggingface.co/o/r/blob/main/a.gguf\n"
        "https://huggingface.co/o/r/blob/main/b.gguf\n")
    assert not bad
    assert [p["single_file"] for p in parsed] == ["a.gguf", "b.gguf"]


def test_include_exclude_filters_and_safetensors_selection():
    files = [{"path": "model.safetensors"}, {"path": "tokenizer.json"},
             {"path": "v1/model.safetensors"}]
    assert [f["path"] for f in linkparse.filter_files(files, "*.safetensors")] == [
        "model.safetensors", "v1/model.safetensors"]
    assert [f["path"] for f in linkparse.filter_files(files, exclude="v1/")] == [
        "model.safetensors", "tokenizer.json"]
    assert quant.group_for_file("model.safetensors")[0] == "other"
    assert quant.group_for_file("tokenizer.bin")[0] == "file"


def test_lora_is_separate_and_moe_parameter_estimate():
    kind, label, _ = quant.group_for_file("lora-adapter-F16.gguf")
    assert kind == "lora"
    assert label != quant.group_for_file("model-F16.gguf")[1]
    total, _active = quant.params_from_name("Mixtral-8x7B")
    assert total >= 40
    assert quant.quality_rank("UD-Q5_K_XL") > quant.quality_rank("Q4_K_M")
    assert quant.params_from_size(4_000_000_000, "Q4_K_M") > 0


def test_manual_ram_updates_free_and_unified_hardware(monkeypatch):
    from hfd import hardware
    monkeypatch.setattr(hardware, "detect", lambda: Hardware(
        ram_total_gb=16, ram_free_gb=8,
        gpus=[Gpu("Apple", 16, unified=True)]))
    hw, note = hardware.detect_with_overrides({"manual_ram_gb": 64})
    assert hw.ram_total_gb == hw.ram_free_gb == 64
    assert hw.unified_gb == 16
    assert note == "manual"


# ---------------------------------------------------------------------------
# local HTTP helpers
# ---------------------------------------------------------------------------
DATA = bytes((i * 37 + 11) % 256 for i in range(256 * 1024 + 123))
SHA = hashlib.sha256(DATA).hexdigest()


class LocalServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, handler, **kwargs):
        self.handler = handler
        self.kwargs = kwargs
        super().__init__(("127.0.0.1", 0), handler)


class QuietHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass


class NoRangeHandler(QuietHandler):
    def do_GET(self):
        if self.path.startswith("/resolve/"):
            self.send_response(302)
            self.send_header("Location", "/dl/file.bin")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)  # deliberately ignore Range
        self.send_header("Content-Length", str(len(DATA)))
        self.send_header("ETag", '"no-range"')
        self.end_headers()
        self.wfile.write(DATA)


class MismatchHandler(NoRangeHandler):
    pass


@pytest.fixture()
def local_server():
    servers = []

    def start(handler):
        server = LocalServer(handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def engine_for(server, tmp_path, **overrides):
    cfg = {
        "token": "", "hf_endpoint": f"http://127.0.0.1:{server.server_address[1]}",
        "proxy": "", "max_connections": 2, "parallel_files": 1,
        "chunks_per_file": 2, "chunk_size_mb": 1, "speed_limit_mbps": 0,
        "existing_policy": "rename_old", "reserve_mb": 0,
        "verify_sha256": True, "save_link_file": False,
        "max_parallel_tasks": 1, "schedule_enabled": False,
    }
    cfg.update(overrides)
    events = {"log": lambda _m: None, "queue_changed": lambda: None,
              "progress": lambda _s: None}
    return Engine(lambda: cfg, events, str(tmp_path / "tasks.json"))


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_server_without_range_still_downloads(local_server, tmp_path):
    server = local_server(NoRangeHandler)
    eng = engine_for(server, tmp_path)
    task = Task("o/r", files=[FileSpec("file.bin", len(DATA), SHA)],
                dest_root=str(tmp_path / "out"), task_id="norange")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_for(lambda: task.state in ("Completed", "Failed"))
    assert task.state == "Completed", task.error
    assert (tmp_path / "out" / "o" / "r" / "file.bin").read_bytes() == DATA
    eng.shutdown()


def test_missing_part_does_not_trust_done_json(local_server, tmp_path):
    server = local_server(NoRangeHandler)
    eng = engine_for(server, tmp_path)
    task = Task("o/r", files=[FileSpec("file.bin", len(DATA), SHA)],
                dest_root=str(tmp_path / "out"), task_id="missing-part")
    tmp_dir = tmp_path / "out" / "o" / "r" / ".hfd_tmp"
    tmp_dir.mkdir(parents=True)
    name = hashlib.sha1(b"file.bin").hexdigest()[:16]
    # No .part file exists, but JSON claims every byte is complete.
    (tmp_dir / (name + ".json")).write_text(json.dumps({
        "v": 2, "size": len(DATA), "chunk_size": len(DATA),
        "chunks": [[0, len(DATA) - 1, len(DATA)]],
    }), encoding="utf-8")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_for(lambda: task.state in ("Completed", "Failed"))
    assert task.state == "Completed", task.error
    assert (tmp_path / "out" / "o" / "r" / "file.bin").read_bytes() == DATA
    eng.shutdown()


def test_sha_mismatch_quarantines_file_and_fails_task(local_server, tmp_path):
    server = local_server(MismatchHandler)
    eng = engine_for(server, tmp_path)
    task = Task("o/r", files=[FileSpec("file.bin", len(DATA), "0" * 64)],
                dest_root=str(tmp_path / "out"), task_id="bad-sha")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_for(lambda: task.state == "Failed")
    final = tmp_path / "out" / "o" / "r" / "file.bin"
    assert not final.exists()
    assert list(final.parent.glob("file.bin.corrupt*"))
    eng.shutdown()


def test_runner_exception_does_not_leave_running(local_server, tmp_path, monkeypatch):
    from hfd import engine as engine_module
    server = local_server(NoRangeHandler)
    eng = engine_for(server, tmp_path)
    monkeypatch.setattr(engine_module.fsutil, "disk_free_bytes",
                        lambda _path: (_ for _ in ()).throw(OSError("disk error")))
    task = Task("o/r", files=[FileSpec("file.bin", len(DATA), SHA)],
                dest_root=str(tmp_path / "out"), task_id="runner-error")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_for(lambda: task.state == "Failed")
    assert "disk error" in task.error
    eng.shutdown()


# ---------------------------------------------------------------------------
# semaphore / auth / schedule with deterministic fakes
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.body = body
        self.closed = False

    def iter_content(self, _block_size):
        yield self.body

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def bare_job(tmp_path, session, sem):
    task = Task("o/r", files=[FileSpec("file.bin", len(DATA), SHA)],
                dest_root=str(tmp_path / "out"), task_id="fake")
    os.makedirs(task.tmp_dir, exist_ok=True)
    spec = task.files[0]
    spec.chunks = [[0, len(DATA) - 1, 0]]
    cfg = {"token": "", "hf_endpoint": "http://hf.test", "proxy": "",
           "max_connections": 1, "verify_sha256": False,
           "chunk_size_mb": 1, "chunks_per_file": 2,
           "save_link_file": False, "reserve_mb": 0}
    eng = Engine(lambda: cfg, {}, str(tmp_path / "tasks.json"))
    job = FileJob(eng, task, spec, session, session, sem)
    job._cdn_url = "http://cdn.test/file.bin"
    job._cdn_same_host = False
    job._chunk_size = len(DATA)
    return eng, task, job


def test_429_releases_connection_slot_before_retry_wait(tmp_path):
    first = FakeResponse(429, headers={"Retry-After": "0"})
    second = FakeResponse(206, DATA, {
        "Content-Range": f"bytes 0-{len(DATA) - 1}/{len(DATA)}"})
    session = FakeSession([first, second])
    sem = ConnectionLimiter(1)
    eng, task, job = bare_job(tmp_path, session, sem)
    observed = []

    def wait(_response):
        observed.append(sem.active)
        return True

    job._wait_retry_after = wait
    part = tmp_path / "out" / "part"
    with open(part, "wb") as fh:
        fh.truncate(len(DATA))
        job._fh = fh
        job._download_chunk(job.spec.chunks[0], fh, [], True)
        job._fh = None
    assert observed == [0]
    assert job.spec.chunks[0][2] == len(DATA)
    assert open(part, "rb").read() == DATA
    eng.shutdown()


@pytest.mark.parametrize("phase", ["resolve", "probe"])
@pytest.mark.parametrize("kind", ["reset", "429"])
def test_early_connection_errors_notify_shared_tuner(tmp_path, phase, kind):
    class ScriptedSession:
        def __init__(self, items):
            self.items = list(items)
            self.calls = 0

        def get(self, _url, **_kwargs):
            self.calls += 1
            item = self.items.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    if kind == "reset":
        first = OSError("[WinError 10054] connection reset by peer")
    else:
        first = FakeResponse(429, headers={"Retry-After": "0"})
    if phase == "resolve":
        second = FakeResponse(302, headers={
            "Location": "http://cdn.test/file.bin", "ETag": "x"})
    else:
        second = FakeResponse(206, headers={"Content-Range": "bytes 0-0/1"})
    session = ScriptedSession([first, second])
    sem = ConnectionLimiter(1)
    task_sem = ConnectionLimiter(4)
    changes = []

    def changed(old, new, _speed):
        changes.append((old, new))
        task_sem.set_limit(new)

    class RecordingTuner(AutoConnectionTuner):
        def __init__(self):
            self.errors = []
            super().__init__(initial=4, max_connections=8, global_limit=4,
                             window=6, cooldown=0, clock=lambda: 0,
                             on_change=changed)

        def on_error(self, kind, now=None):
            self.errors.append(kind)
            return super().on_error(kind, now=0)

    eng, _task, job = bare_job(tmp_path, session, sem)
    tuner = RecordingTuner()
    job._shared_tuner = tuner
    job._task_sem = task_sem
    job._resolve_url = lambda: "http://hf.test/resolve/file.bin"
    released_during_wait = []

    def backoff(*_args):
        released_during_wait.append(sem.active)
        return True

    job._sleep_backoff = backoff
    job._wait_retry_after = lambda _response: backoff()

    if phase == "resolve":
        assert job._resolve()[0] == "http://cdn.test/file.bin"
    else:
        assert job._probe("http://cdn.test/file.bin", False) == (1, True)
    assert session.calls == 2
    assert tuner.errors == [kind]
    assert tuner.connections == 3
    assert task_sem.limit == 3
    assert changes == [(4, 3)]
    assert released_during_wait == [0]
    assert sem.active == 0
    eng.shutdown()


def test_resolve_marks_cross_host_and_same_host(monkeypatch, tmp_path):
    session = FakeSession([
        FakeResponse(302, headers={"Location": "http://cdn.test/file",
                                   "ETag": "x"}),
        FakeResponse(200, headers={"ETag": "y"}),
    ])
    eng, _task, job = bare_job(tmp_path, session, ConnectionLimiter(2))
    job._resolve_url = lambda: "http://hf.test/resolve/file"
    cross = job._resolve()
    assert cross[2] is False
    # A direct 200 is same-origin and therefore may use the auth session.
    job._resolve_url = lambda: "http://hf.test/direct"
    same = job._resolve()
    assert same[2] is True
    eng.shutdown()


def test_schedule_resume_clears_stop(monkeypatch, tmp_path):
    import hfd.engine as engine_module
    cfg = {"max_connections": 1, "max_parallel_tasks": 1,
           "schedule_enabled": True}
    eng = Engine(lambda: cfg, {}, str(tmp_path / "tasks.json"))
    task = Task("o/r", files=[], dest_root=str(tmp_path / "out"), task_id="sched")
    task.state = "Paused"
    task.target_run = True
    task.note = "outside_schedule"
    task.stop.set()
    eng.tasks = [task]
    started = threading.Event()

    class FakeRunner:
        def __init__(self, _eng, _task):
            pass

        def start(self):
            started.set()

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(engine_module, "in_schedule_window", lambda _cfg: True)
    monkeypatch.setattr(engine_module, "TaskRunner", FakeRunner)
    assert wait_for(started.is_set, timeout=3)
    assert not task.stop.is_set()
    assert task.note == ""
    eng.shutdown()


def test_rate_limiter_wait_can_be_interrupted():
    from hfd.engine import RateLimiter
    limiter = RateLimiter()
    limiter.set_bps(1000)
    stop = threading.Event()
    result = []

    def acquire():
        # Reserve a long future slot, then interrupt the following wait.
        limiter.acquire(1000)
        result.append(limiter.acquire(100000, stop))

    thread = threading.Thread(target=acquire)
    thread.start()
    time.sleep(0.05)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert result == [False]


def test_global_connection_limiter_blocks_second_slot():
    limiter = ConnectionLimiter(1)
    limiter.acquire()
    acquired = threading.Event()

    def second():
        limiter.acquire()
        acquired.set()
        limiter.release()

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.1)
    assert not acquired.is_set()
    limiter.release()
    assert wait_for(acquired.is_set, timeout=2)
    thread.join(timeout=2)


def test_write_at_rejects_a_no_progress_write():
    class NoWrite:
        def seek(self, _pos):
            pass

        def write(self, _view):
            return None

    with pytest.raises(OSError, match="short write"):
        FileJob._write_at(NoWrite(), 0, b"must not be acknowledged")


def test_state_save_fsyncs_data_before_writing_json(tmp_path, monkeypatch):
    from hfd import engine as engine_module
    _eng, _task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    calls = []
    monkeypatch.setattr(engine_module.fsutil, "fsync_file",
                        lambda fh: calls.append(fh))
    job._fh = object()
    job._maybe_save_state(force=True)
    assert calls and calls[0] is job._fh
    assert os.path.exists(job._state_path())
    _eng.shutdown()


def test_valid_saved_chunk_layout_survives_setting_change(tmp_path):
    _eng, task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    saved_size = 128 * 1024
    chunks = [[0, saved_size - 1, saved_size],
              [saved_size, len(DATA) - 1, 0]]
    part = job._part_path()
    state_path = job._state_path()
    final = job._final_path()
    os.makedirs(os.path.dirname(part), exist_ok=True)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    with open(part, "wb") as fh:
        fh.write(DATA)
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump({"v": 2, "size": len(DATA), "etag": "x",
                   "chunk_size": saved_size, "chunks": chunks}, fh)
    job._resolve = lambda: ("http://cdn.test/file", "x", False)
    job._probe = lambda _url, _same=True: (len(DATA), True)
    seen = []

    def finish_chunks(saved_chunks, _idx, fh, _errors, _range_ok):
        seen.append([list(c) for c in saved_chunks])
        for c in saved_chunks:
            c[2] = c[1] - c[0] + 1
        fh.seek(0)
        fh.write(DATA)

    job._chunk_worker = finish_chunks
    assert job._download(part, state_path, final) == "completed"
    assert job._chunk_size == saved_size
    assert seen[0][0][2] == saved_size
    assert open(final, "rb").read() == DATA
    _eng.shutdown()


def test_pause_saves_latest_chunk_progress(tmp_path):
    _eng, _task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    job._resolve = lambda: ("http://cdn.test/file.bin", "x", False)
    job._probe = lambda _url, _same=True: (len(DATA), True)

    def finish_chunks(saved_chunks, _idx, fh, _errors, _range_ok):
        for chunk in saved_chunks:
            chunk[2] = chunk[1] - chunk[0] + 1
        fh.seek(0)
        fh.write(DATA)
        job.stop.set()

    job._chunk_worker = finish_chunks
    part = job._part_path()
    state_path = job._state_path()
    final = job._final_path()
    os.makedirs(os.path.dirname(part), exist_ok=True)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    assert job._download(part, state_path, final) == "paused"
    saved = json.loads(open(state_path, encoding="utf-8").read())
    assert saved["chunks"][0][2] == len(DATA)
    _eng.shutdown()


def test_fsync_failure_does_not_save_complete_resume_state(tmp_path, monkeypatch):
    eng, _task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    job._resolve = lambda: ("http://cdn.test/file.bin", "x", False)
    job._probe = lambda _url, _same=True: (len(DATA), True)

    def finish_chunks(saved_chunks, _idx, fh, _errors, _range_ok):
        for chunk in saved_chunks:
            chunk[2] = chunk[1] - chunk[0] + 1
        fh.seek(0)
        fh.write(DATA)

    job._chunk_worker = finish_chunks
    real_fsync = fsutil.fsync_file

    def fail_part_fsync(fh):
        if str(getattr(fh, "name", "")).endswith(".part"):
            raise OSError("simulated data fsync failure")
        return real_fsync(fh)

    monkeypatch.setattr(fsutil, "fsync_file", fail_part_fsync)
    part = job._part_path()
    state_path = job._state_path()
    final = job._final_path()
    os.makedirs(os.path.dirname(part), exist_ok=True)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    assert job._download(part, state_path, final) == "failed"
    with open(state_path, encoding="utf-8") as handle:
        saved = json.load(handle)
    assert saved["chunks"][0][2] == 0
    eng.shutdown()


def test_pause_during_mkdir_does_not_create_zero_size_file(tmp_path, monkeypatch):
    eng, _task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    job.spec.size = 0
    final = job._final_path()
    os.makedirs(os.path.dirname(final), exist_ok=True)
    real_makedirs = fsutil.fmakedirs

    def pause_after_makedirs(path):
        real_makedirs(path)
        job.stop.set()

    monkeypatch.setattr(fsutil, "fmakedirs", pause_after_makedirs)
    assert job._run_inner() == "paused"
    assert not os.path.exists(final)
    eng.shutdown()


def test_auto_connection_tuner_trial_revert_and_error():
    from hfd.engine import AutoConnectionTuner
    changes = []
    tuner = AutoConnectionTuner(
        initial=8, max_connections=32, window=6, cooldown=40,
        clock=lambda: 0, on_change=lambda *args: changes.append(args))
    assert tuner.sample(600, now=6) == 12       # start a trial
    assert tuner.sample(1200, now=12) == 8      # no 10% gain: revert
    assert tuner.on_error("429", now=13) == 8   # cooldown is active
    assert tuner.on_error("reset", now=53) == 6 # 25% reduction after cooldown
    assert changes[0][:2] == (8, 12)
    assert changes[1][:2] == (12, 8)

    improving = AutoConnectionTuner(
        initial=8, max_connections=32, window=6, clock=lambda: 0)
    assert improving.sample(600, now=6) == 12
    assert improving.sample(1320, now=12) == 16  # 20% gain: keep and grow


def test_tuner_updates_shared_task_limiter_without_raising_global_cap():
    global_sem = ConnectionLimiter(4)
    task_sem = ConnectionLimiter(4)
    changes = []

    def changed(old, new, _speed):
        changes.append((old, new))
        task_sem.set_limit(new)

    from hfd.engine import AutoConnectionTuner
    tuner = AutoConnectionTuner(
        initial=4, max_connections=8, global_limit=global_sem.limit,
        window=1, cooldown=0, clock=lambda: 0, on_change=changed)
    assert tuner.on_error("reset", now=1) == 3
    assert task_sem.limit == 3
    assert global_sem.limit == 4

    # The task tuner follows a lower process-wide cap, but never raises that
    # cap itself when the task target is reduced.
    global_sem.set_limit(2)
    tuner.set_global_limit(global_sem.limit)
    assert tuner.connections == 2
    assert task_sem.limit == 2
    assert global_sem.limit == 2
    assert changes == [(4, 3), (3, 2)]


def test_connection_slot_stays_held_for_response_body(tmp_path):
    sem = ConnectionLimiter(1)
    task_sem = ConnectionLimiter(2)
    observed = []

    class ObservingResponse(FakeResponse):
        def iter_content(self, _block_size):
            observed.append((sem.active, task_sem.active))
            yield DATA

    response = ObservingResponse(206, DATA, {
        "Content-Range": f"bytes 0-{len(DATA) - 1}/{len(DATA)}"})
    session = FakeSession([response])
    eng, _task, job = bare_job(tmp_path, session, sem)
    job._file_sem = task_sem
    part = tmp_path / "out" / "part"
    with open(part, "wb") as fh:
        fh.truncate(len(DATA))
        job._fh = fh
        job._download_chunk(job.spec.chunks[0], fh, [], True)
        job._fh = None
    assert observed == [(1, 1)]
    assert sem.active == 0
    assert task_sem.active == 0
    eng.shutdown()


def test_periodic_state_save_does_not_hold_write_lock_during_fsync(tmp_path, monkeypatch):
    from hfd import engine as engine_module
    _eng, _task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))

    class TrackingLock:
        entered = 0

        def __enter__(self):
            self.entered += 1
            return self

        def __exit__(self, *_args):
            return False

    job._wlock = TrackingLock()
    job._fh = object()
    observed = []
    monkeypatch.setattr(engine_module.fsutil, "fsync_file",
                        lambda _fh: observed.append(job._wlock.entered))
    job._maybe_save_state(force=True)
    assert observed and set(observed) == {0}
    _eng.shutdown()


def test_pause_closes_active_response(tmp_path):
    eng, task, job = bare_job(tmp_path, FakeSession([]), ConnectionLimiter(1))
    response = FakeResponse()
    job._register_response(response)
    eng._register_job(job)
    eng.tasks = [task]
    task.state = "Running"
    eng.pause_task(task.id)
    assert response.closed
    assert task.stop.is_set()
    eng._unregister_job(job)
    eng.shutdown()
