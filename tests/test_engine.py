# -*- coding: utf-8 -*-
"""
Engine tests with a LOCAL HTTP server (no HF access needed):

  * parallel chunked download completes and content matches
  * pause -> state saved in .hfd_tmp -> resume fetches only the remainder
    (fixes #3, #25)
  * queue persistence keeps Paused state + done bytes across restart (fix #4)
  * existing-file conflict with rename_old keeps the user's file (fix #5)
  * ../ traversal is rejected (fix #6)
  * insufficient disk space blocks the task with a clear state (fix #10)
"""

import hashlib
import http.server
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from hfd.engine import Engine
from hfd.tasks import FileSpec, Task, load_queue

DATA = os.urandom(3 * 1024 * 1024 + 12345)     # 3 MiB + tail (3 chunks @ 1MB)
DATA_SHA = hashlib.sha256(DATA).hexdigest()


class TestServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self):
        self.requests = []          # (start, end) of Range requests
        self.lock = threading.Lock()
        self.slow = False           # trickle bytes so pause tests are reliable
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        srv = self.server
        if "/resolve/" in self.path:
            tail = self.path.split("/resolve/", 1)[1]
            self.send_response(302)
            self.send_header("Location", "/dl/" + tail)
            self.send_header("ETag", '"test-etag"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/dl/"):
            rng = self.headers.get("Range", "")
            if rng:
                a, b = rng[len("bytes="):].split("-")
                start, end = int(a), min(int(b), len(DATA) - 1)
                with srv.lock:
                    srv.requests.append((start, end))
                body = DATA[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Range",
                                 f"bytes {start}-{end}/{len(DATA)}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"test-etag"')
                self.end_headers()
                if srv.slow:
                    piece = 96 * 1024
                    for i in range(0, len(body), piece):
                        self.wfile.write(body[i:i + piece])
                        self.wfile.flush()
                        time.sleep(0.1)
                else:
                    self.wfile.write(body)
            else:
                with srv.lock:
                    srv.requests.append((0, len(DATA) - 1))
                self.send_response(200)
                self.send_header("Content-Length", str(len(DATA)))
                self.send_header("ETag", '"test-etag"')
                self.end_headers()
                self.wfile.write(DATA)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture()
def server():
    srv = TestServer()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    time.sleep(0.1)
    yield srv
    srv.shutdown()
    srv.server_close()


def make_cfg(port, tmpdir, **over):
    cfg = {
        "token": "",
        "hf_endpoint": f"http://127.0.0.1:{port}",
        "proxy": "",
        "max_connections": 4,
        "parallel_files": 2,
        "chunks_per_file": 2,
        "chunk_size_mb": 1,                     # 1 MiB chunks -> 3-4 chunks
        "speed_limit_mbps": 0,
        "existing_policy": "rename_old",
        "reserve_mb": 1,
        "verify_sha256": True,
        "save_link_file": True,
        "max_parallel_tasks": 1,
        "schedule_enabled": False,
    }
    cfg.update(over)
    return lambda: cfg


def make_engine(cfg_getter, tmpdir):
    events = {"log": lambda m: None, "queue_changed": lambda: None,
              "progress": lambda snaps: None}
    return Engine(cfg_getter, events, os.path.join(tmpdir, "tasks.json"))


def wait_terminal(task, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.state in ("Completed", "Failed", "SpaceError", "Paused",
                          "Waiting"):
            if task.state in ("Completed", "Failed", "SpaceError"):
                return task.state
        time.sleep(0.15)
    return task.state


def wait_state(task, states, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.state in states:
            return task.state
        time.sleep(0.1)
    return task.state


def test_full_download_parallel(server, tmp_path):
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(server.server_address[1], tmp_path), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t1")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    final = dest / "owner" / "repo" / "model" / "file.bin"
    assert final.read_bytes() == DATA
    assert len(server.requests) >= 4            # resolve + several ranges
    eng.shutdown()


def test_pause_resume_only_missing_bytes(server, tmp_path):
    server.slow = True                      # trickle so we can pause mid-file
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t2")
    eng.add_task(task)
    eng.start_task(task.id)
    # wait for some progress then pause
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and task.done_bytes == 0:
        time.sleep(0.05)
    while time.monotonic() < deadline and task.done_bytes < 1.2 * 1024 * 1024:
        time.sleep(0.05)
    assert task.done_bytes > 0
    eng.pause_task(task.id)
    st = wait_state(task, {"Paused"}, timeout=20)
    assert st == "Paused"
    done_at_pause = task.done_bytes

    # fix #25: temp files live in ONE hidden folder
    tmp_dir = dest / "owner" / "repo" / ".hfd_tmp"
    assert tmp_dir.exists()
    states = [p for p in tmp_dir.iterdir() if p.name.endswith(".json")]
    parts = [p for p in tmp_dir.iterdir() if p.name.endswith(".part")]
    assert states and parts

    # fix #4: persistence keeps Paused + done bytes
    tasks_path = tmp_path / "tasks.json"
    from hfd import tasks as T
    T.save_queue([task], str(tasks_path))
    loaded = load_queue(str(tasks_path), auto_start=False)
    assert loaded[0].state == "Paused"
    assert loaded[0].done_bytes == done_at_pause

    # fix #3/#7: resume must fetch only the missing bytes
    with server.lock:
        server.requests.clear()
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    final = dest / "owner" / "repo" / "model" / "file.bin"
    assert final.read_bytes() == DATA
    resumed = [r for r in server.requests if r[0] > 0]
    assert resumed, "resume must send Range requests continuing mid-file"
    # no request may re-download real bytes from the very start — the only
    # allowed start==0 request is the 1-byte size probe (0, 0)
    assert all(r[0] > 0 or r[1] == 0 for r in server.requests)
    # state file cleaned after success
    assert not any(p.name.endswith(".json") for p in tmp_dir.iterdir()) or \
        not states
    eng.shutdown()


def test_conflict_rename_old(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    final_dir = dest / "owner" / "repo" / "model"
    final_dir.mkdir(parents=True)
    final = final_dir / "file.bin"
    final.write_bytes(b"OLD USER DATA" * 100)     # different content
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t3")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    assert final.read_bytes() == DATA
    olds = list(final_dir.glob("file.bin.old*"))
    assert olds and olds[0].read_bytes()[:13] == b"OLD USER DATA"
    eng.shutdown()


def test_path_traversal_rejected(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    task = Task(repo_id="owner/repo",
                files=[FileSpec("../../evil.bin", 10, "")],
                dest_root=str(dest), task_id="t4")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Failed"
    assert not (tmp_path / "evil.bin").exists()
    assert not (dest / "evil.bin").exists()
    eng.shutdown()


def test_insufficient_space(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path, reserve_mb=10 ** 9), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t5")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task, timeout=15) == "SpaceError"
    assert "Insufficient disk space" in task.error
    eng.shutdown()


def test_completed_task_keeps_progress_after_restart(server, tmp_path):
    """fix #4 second half: Completed tasks must not show 0% after restart."""
    from hfd import tasks as T
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t6")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    T.save_queue([task], str(tmp_path / "tasks.json"))
    loaded = load_queue(str(tmp_path / "tasks.json"), auto_start=False)
    t = loaded[0]
    assert t.state == "Completed"
    assert t.done_bytes == t.total_size
    assert t.progress == 100.0
    eng.shutdown()


# ------------------------------------------------------------- link file

def test_link_file_contains_repo_url(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t7")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    link = dest / "owner" / "repo" / "huggingface-link.txt"
    assert link.exists(), "link file must exist in the model folder"
    content = link.read_text(encoding="utf-8")
    assert content.strip() == f"http://127.0.0.1:{port}/owner/repo"
    eng.shutdown()


def test_link_file_revision_and_dataset(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path), tmp_path)
    # non-main revision -> /tree/<revision> suffix
    task = Task(repo_id="owner/repo", revision="dev",
                files=[FileSpec("f.bin", len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t8")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    link = dest / "owner" / "repo@dev" / "huggingface-link.txt"
    assert link.exists()
    assert link.read_text(encoding="utf-8").strip() == \
        f"http://127.0.0.1:{port}/owner/repo/tree/dev"
    # dataset -> /datasets/ prefix
    task2 = Task(repo_id="owner/data", repo_type="dataset",
                 files=[FileSpec("f.bin", len(DATA), DATA_SHA)],
                 dest_root=str(dest), task_id="t9")
    eng.add_task(task2)
    eng.start_task(task2.id)
    assert wait_terminal(task2) == "Completed"
    link2 = dest / "owner" / "data" / "huggingface-link.txt"
    assert link2.exists()
    assert link2.read_text(encoding="utf-8").strip() == \
        f"http://127.0.0.1:{port}/datasets/owner/data"
    eng.shutdown()


def test_auto_tuner_shared_by_multiple_files(server, tmp_path):
    """The task-wide tuner path must still preserve every chunk's bytes."""
    dest = tmp_path / "out"
    cfg = make_cfg(server.server_address[1], tmp_path,
                   auto_connections=True, max_connections=8,
                   max_connections_per_task=4, auto_connections_window=0.05,
                   auto_connections_cooldown=0, verify_sha256=False)
    eng = make_engine(cfg, tmp_path)
    task = Task(repo_id="owner/repo", files=[
        FileSpec("a.bin", len(DATA), DATA_SHA),
        FileSpec("b.bin", len(DATA), DATA_SHA),
    ], dest_root=str(dest), task_id="shared-tuner")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task, timeout=40) == "Completed", task.error
    assert (dest / "owner" / "repo" / "a.bin").read_bytes() == DATA
    assert (dest / "owner" / "repo" / "b.bin").read_bytes() == DATA
    eng.shutdown()


def test_link_file_can_be_disabled(server, tmp_path):
    port = server.server_address[1]
    dest = tmp_path / "out"
    eng = make_engine(make_cfg(port, tmp_path, save_link_file=False), tmp_path)
    task = Task(repo_id="owner/repo", files=[FileSpec("model/file.bin",
                                                      len(DATA), DATA_SHA)],
                dest_root=str(dest), task_id="t10")
    eng.add_task(task)
    eng.start_task(task.id)
    assert wait_terminal(task) == "Completed"
    assert not (dest / "owner" / "repo" / "huggingface-link.txt").exists()
    # ...but the explicit rebuild (context menu) writes it regardless
    p = eng.ensure_link_file(task, force=True)
    assert p and os.path.exists(p)
    eng.shutdown()
