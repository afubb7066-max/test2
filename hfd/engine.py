# -*- coding: utf-8 -*-
"""Parallel, resumable HTTP download engine.

Security and reliability rules implemented here:
* a token is sent only to the configured resolve endpoint (or a same-origin
  redirect), never to a third-party signed CDN URL;
* all tasks share one connection limiter, and retry/backoff sleeps happen
  after releasing its slot;
* a saved chunk is trusted only when the corresponding sparse part file has
  the expected size, and data is fsynced before state is persisted;
* pause, schedule and shutdown all use the same interruptible stop event.
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import requests

from . import fsutil
from .tasks import FileSpec, Task

READ_BLOCK = 1024 * 1024
USER_AGENT = "HFD-Downloader/2.0 (parallel-resumable; +https://huggingface.co)"
LINK_FILE_NAME = "huggingface-link.txt"
MB = 1024 * 1024


class FileError(Exception):
    """Fatal per-file error (no more retries)."""


class ConnectionLimiter:
    """A dynamically configurable, process-wide connection semaphore."""

    def __init__(self, limit: int):
        self._condition = threading.Condition()
        self._active = 0
        self._limit = max(1, int(limit or 1))

    def set_limit(self, limit: int) -> None:
        with self._condition:
            self._limit = max(1, int(limit or 1))
            self._condition.notify_all()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit

    def acquire(self, stop_event: threading.Event | None = None) -> None:
        with self._condition:
            while self._active >= self._limit:
                if stop_event is not None and stop_event.is_set():
                    raise FileError("stopped")
                self._condition.wait(0.5)
            if stop_event is not None and stop_event.is_set():
                raise FileError("stopped")
            self._active += 1

    def release(self) -> None:
        with self._condition:
            if self._active <= 0:
                return
            self._active -= 1
            self._condition.notify()

    @property
    def active(self) -> int:
        with self._condition:
            return self._active


class RateLimiter:
    """Thread-safe token scheduler with interruptible, uncapped waits.

    Each caller reserves its transmission time under the lock, then sleeps
    outside the lock.  Unlike the old implementation there is no 30 second
    cap, and a stop event can interrupt a long wait immediately.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._bps = 0.0
        self._next = time.monotonic()

    @property
    def bps(self) -> float:
        with self._lock:
            return self._bps

    def set_bps(self, bps: float) -> None:
        with self._lock:
            self._bps = max(0.0, float(bps or 0))
            self._next = time.monotonic()

    @staticmethod
    def _wait(delay: float, stop_event: threading.Event | None) -> bool:
        deadline = time.monotonic() + max(0.0, delay)
        while True:
            if stop_event is not None and stop_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            slice_ = min(0.25, remaining)
            if stop_event is not None:
                stop_event.wait(slice_)
            else:
                time.sleep(slice_)

    def acquire(self, n: int, stop_event: threading.Event | None = None) -> bool:
        n = max(0, int(n))
        with self._lock:
            if self._bps <= 0 or n <= 0:
                return True
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + n / self._bps
            delay = max(0.0, start - now)
        return self._wait(delay, stop_event)


def in_schedule_window(cfg: dict) -> bool:
    """True when downloading is allowed (schedule off -> always)."""
    if not cfg.get("schedule_enabled"):
        return True

    def parse(value: str) -> tuple:
        m = re.match(r"^(\d{1,2}):(\d{2})$", str(value or "").strip())
        if not m:
            return 0, 0
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            return 0, 0
        return hour, minute

    now = time.localtime()
    cur = now.tm_hour * 60 + now.tm_min
    fh, fm = parse(cfg.get("schedule_from", "23:00"))
    th, tm = parse(cfg.get("schedule_to", "07:00"))
    fmin, tmin = fh * 60 + fm, th * 60 + tm
    if fmin == tmin:
        return True
    if fmin < tmin:
        return fmin <= cur < tmin
    return cur >= fmin or cur < tmin


class Engine:
    def __init__(self, get_cfg, events: dict, tasks_path: str):
        self.get_cfg = get_cfg
        self.events = events or {}
        self.tasks_path = tasks_path
        self.lock = threading.RLock()
        self.tasks: list = []
        self._runners: dict = {}
        self._file_busy: set = set()
        self._busy_lock = threading.Lock()
        self.limiter = RateLimiter()
        self._closing = False
        self._closing_event = threading.Event()
        self._had_running = False
        try:
            initial_cfg = self.get_cfg() or {}
        except Exception:
            initial_cfg = {}
        self.connection_limiter = ConnectionLimiter(
            initial_cfg.get("max_connections", 12))
        # Backwards-compatible name for callers which inspected the old
        # per-runner semaphore; it is now genuinely process-wide.
        self.sem = self.connection_limiter

        self._verify_q: "queue.Queue" = queue.Queue()
        self._verify_stop = threading.Event()
        self._verify_threads = []
        for _ in range(2):
            thread = threading.Thread(target=self._verify_worker, daemon=True)
            self._verify_threads.append(thread)
            thread.start()
        threading.Thread(target=self._scheduler, daemon=True).start()
        threading.Thread(target=self._meter, daemon=True).start()
        self._shutdown_thread = None

    # ------------------------------------------------------------- plumbing
    def _log(self, msg: str) -> None:
        cb = self.events.get("log")
        if cb:
            try:
                cb(f"[{time.strftime('%H:%M:%S')}] {msg}")
            except Exception:
                pass

    def _emit_queue(self) -> None:
        cb = self.events.get("queue_changed")
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _emit_progress(self, tasks: list) -> None:
        cb = self.events.get("progress")
        if cb:
            try:
                cb([t.snapshot() for t in tasks])
            except Exception:
                pass

    def _sync_connection_limit(self) -> None:
        try:
            cfg = self.get_cfg() or {}
            self.connection_limiter.set_limit(cfg.get("max_connections", 12))
        except Exception:
            pass

    def new_client(self):
        cfg = self.get_cfg()
        from .hfapi import HfClient
        return HfClient(token=cfg.get("token", ""),
                        endpoint=cfg.get("hf_endpoint", ""))

    def new_sessions(self) -> tuple:
        """Create auth/plain sessions with identity encoding and a real pool."""
        self._sync_connection_limit()
        cfg = self.get_cfg()
        auth = requests.Session()
        plain = requests.Session()
        pool_size = max(1, int(cfg.get("max_connections", 12) or 12))
        for session in (auth, plain):
            session.headers["User-Agent"] = USER_AGENT
            # Compressed Range responses can corrupt byte offsets.
            session.headers["Accept-Encoding"] = "identity"
            adapter = requests.adapters.HTTPAdapter(
                pool_connections=pool_size, pool_maxsize=pool_size)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            proxy = (cfg.get("proxy") or "").strip()
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
        token = (cfg.get("token") or "").strip()
        if token:
            auth.headers["Authorization"] = "Bearer " + token
        ep = (cfg.get("hf_endpoint") or "").lower()
        if "hf-mirror" in ep or ("huggingface.co" not in ep and "hf.co" not in ep):
            self._log("Warning: endpoint '%s' is a third-party mirror; "
                      "the token is sent to that host when resolving files."
                      % (cfg.get("hf_endpoint") or ""))
        return auth, plain

    def save_queue(self) -> None:
        from . import tasks as T
        with self.lock:
            snap = list(self.tasks)
        T.save_queue(snap, self.tasks_path)

    # ------------------------------------------------- source link file
    def repo_url(self, task: Task) -> str:
        cfg = self.get_cfg()
        base = (cfg.get("hf_endpoint") or "https://huggingface.co").strip().rstrip("/")
        seg = "datasets/" if task.repo_type == "dataset" else ""
        url = f"{base}/{seg}{task.repo_id}"
        if task.revision and task.revision != "main":
            url += f"/tree/{task.revision}"
        return url

    def ensure_link_file(self, task: Task, force: bool = False) -> str | None:
        try:
            if not force and not self.get_cfg().get("save_link_file", True):
                return None
            url = self.repo_url(task)
            path = os.path.join(task.dest_dir, LINK_FILE_NAME)
            current = None
            if fsutil.fexists(path):
                try:
                    with fsutil.fopen(path, "r", encoding="utf-8") as f:
                        current = f.read().strip()
                except Exception:
                    current = None
            if current == url and not force:
                return path
            fsutil.fmakedirs(task.dest_dir)
            with fsutil.fopen(path, "w", encoding="utf-8") as f:
                f.write(url + "\n")
            return path
        except Exception:
            return None

    def load_queue(self, tasks: list) -> None:
        with self.lock:
            self.tasks = list(tasks)
            if (self.get_cfg() or {}).get("auto_start_queue", False):
                for task in self.tasks:
                    if task.state == "Waiting":
                        task.target_run = True
        self._emit_queue()
        self.save_queue()

    # ----------------------------------------------------------- public API
    def add_task(self, task: Task) -> None:
        with self.lock:
            self.tasks.append(task)
            if not task.target_run:
                task.target_run = bool((self.get_cfg() or {}).get(
                    "auto_start_queue", False))
        self._log("Queued %s: %d file(s), %.2f GB"
                  % (task.repo_id, len(task.files), task.total_size / (1024 ** 3)))
        self.save_queue()
        self._emit_queue()

    def _cleanup_removed(self, task: Task, runner, delete_incomplete: bool) -> None:
        if runner is not None:
            runner.join(timeout=35)
        with self.lock:
            if self._runners.get(task.id) is runner:
                self._runners.pop(task.id, None)
        if delete_incomplete:
            try:
                shutil.rmtree(task.tmp_dir, ignore_errors=True)
                self._log("Removed incomplete files of %s" % task.repo_id)
            except Exception:
                pass
        self.save_queue()
        self._emit_queue()

    def remove_task(self, task_id: str, delete_incomplete: bool = False) -> None:
        task = None
        with self.lock:
            for t in list(self.tasks):
                if t.id == task_id:
                    task = t
                    self.tasks.remove(t)
                    break
            runner = self._runners.get(task_id) if task else None
        if not task:
            return
        task.stop.set()
        task.target_run = False
        task._conflict_answer = "skip"
        task._conflict_event.set()
        self.save_queue()
        self._emit_queue()
        # Never join a runner on the Qt/UI thread.  Cleanup (including a large
        # recursive delete) happens in a daemon worker.
        threading.Thread(target=self._cleanup_removed,
                         args=(task, runner, delete_incomplete), daemon=True).start()

    def start_task(self, task_id: str) -> None:
        with self.lock:
            t = self._find(task_id)
            if not t:
                return
            t.target_run = True
            t.note = ""
            self._had_running = True
            if t.state in ("Paused", "Failed", "SpaceError", "Waiting", "Conflict"):
                t.state = "Waiting"
                t.error = ""
                t.stop.clear()
                for f in t.files:
                    if f.state in ("failed", "skipped"):
                        f.state = "pending"
                        f.error = ""
            # If still Pausing, target_run=True makes the runner requeue after
            # its workers have actually stopped.
        self.save_queue()
        self._emit_queue()

    def pause_task(self, task_id: str, user: bool = True) -> None:
        with self.lock:
            t = self._find(task_id)
            if not t:
                return
            if t.state == "Waiting":
                t.state = "Paused"
                t.target_run = False
                t.stop.set()
                self._log("Paused %s (was waiting)" % t.repo_id)
            elif t.state in ("Running", "Pausing"):
                t.state = "Pausing"
                t.stop.set()
                if user:
                    t.target_run = False
                self._log("Pausing %s ..." % t.repo_id)
            elif t.state == "Conflict":
                t.state = "Paused"
                t.target_run = False
                t.stop.set()
            # Release a conflict wait even when no dialog is currently open;
            # ask_conflict clears this event before showing a new dialog.
            t._conflict_answer = "skip"
            t._conflict_event.set()
        self.save_queue()
        self._emit_queue()

    def move_task(self, task_id: str, delta: int) -> None:
        with self.lock:
            ids = [t.id for t in self.tasks]
            if task_id not in ids:
                return
            i = ids.index(task_id)
            j = max(0, min(len(ids) - 1, i + delta))
            self.tasks.insert(j, self.tasks.pop(i))
        self.save_queue()
        self._emit_queue()

    def clear_completed(self) -> None:
        with self.lock:
            self.tasks = [t for t in self.tasks if t.state != "Completed"]
        self.save_queue()
        self._emit_queue()

    def retry_failed_files(self, task_id: str) -> None:
        self.start_task(task_id)

    def ask_conflict(self, task: Task, spec: FileSpec,
                     local_size: int) -> str:
        """Decide an existing-file conflict without deadlocking on Pause."""
        if task.stop.is_set():
            raise FileError("stopped")
        if spec.decided:
            return spec.decided
        if task.decisions_all:
            return task.decisions_all
        policy = (self.get_cfg().get("existing_policy") or "rename_old")
        if policy != "ask":
            return policy
        cb = self.events.get("conflict")
        if not cb:
            return "rename_old"
        # A task-wide lock serializes dialogs when parallel_files > 1.  The
        # event/answer belong to this critical section, so responses cannot be
        # delivered to two different file jobs simultaneously.
        with task._conflict_lock:
            if task.stop.is_set():
                raise FileError("stopped")
            task._conflict_answer = ""
            task._conflict_event.clear()
            cb(task.id, spec.path, local_size, spec.size)
            while not task._conflict_event.wait(0.5):
                if task.stop.is_set():
                    raise FileError("stopped")
            if task.stop.is_set():
                raise FileError("stopped")
            return task._conflict_answer or "rename_old"

    def check_updates(self, task: Task, client) -> dict:
        remote = {f["path"]: f for f in
                  client.repo_tree(task.repo_id, task.repo_type, task.revision)}
        changed, removed = [], []
        for f in task.files:
            r = remote.get(f.path)
            if r is None:
                removed.append(f.path)
            elif (r["sha256"] and f.sha256 and r["sha256"] != f.sha256) or \
                    (r["size"] != f.size):
                changed.append(f.path)
        return {"changed": changed, "removed": removed,
                "added": [p for p in remote if p not in
                          {f.path for f in task.files}]}

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._closing_event.set()
        with self.lock:
            tasks = list(self.tasks)
            runners = list(self._runners.values())
        for t in tasks:
            t.stop.set()
            t.target_run = False
            t._conflict_answer = "skip"
            t._conflict_event.set()
        self._verify_stop.set()

        def finish() -> None:
            # Join concurrently in a background thread, never on the UI thread.
            joiners = [threading.Thread(target=r.join, kwargs={"timeout": 35},
                                        daemon=True) for r in runners]
            for thread in joiners:
                thread.start()
            for thread in joiners:
                thread.join(timeout=40)
            for thread in self._verify_threads:
                thread.join(timeout=2)
            self.save_queue()

        self._shutdown_thread = threading.Thread(target=finish, daemon=True)
        self._shutdown_thread.start()

    def _find(self, task_id: str) -> Task:
        for t in self.tasks:
            if t.id == task_id:
                return t
        return None

    # ------------------------------------------------------------- scheduler
    def _scheduler(self) -> None:
        while not self._closing:
            try:
                cfg = self.get_cfg() or {}
                self._sync_connection_limit()
                max_par = max(1, int(cfg.get("max_parallel_tasks", 2) or 2))
                window = in_schedule_window(cfg)
                with self.lock:
                    running = [t for t in self.tasks if t.state in ("Running", "Pausing")]
                    if window:
                        for t in self.tasks:
                            if t.state in ("Paused", "Waiting") and t.target_run and \
                                    t.note == "outside_schedule":
                                t.state = "Waiting"
                                t.note = ""
                                # This is the key schedule-resume fix: an old
                                # stop event otherwise makes the new Runner
                                # pause immediately forever.
                                t.stop.clear()
                    else:
                        for t in self.tasks:
                            if not t.target_run:
                                continue
                            if t.state == "Waiting":
                                t.state = "Paused"
                                t.note = "outside_schedule"
                                t.stop.set()
                            elif t.state == "Running":
                                t.note = "outside_schedule"
                                t.stop.set()
                    candidates = [t for t in self.tasks
                                  if t.state == "Waiting" and t.target_run
                                  and not t.stop.is_set()
                                  and len(running) < max_par]
                for t in candidates:
                    with self.lock:
                        if t.state != "Waiting" or not t.target_run or \
                                len([x for x in self.tasks
                                     if x.state in ("Running", "Pausing")]) >= max_par:
                            continue
                        t.state = "Running"
                        t.stop.clear()
                        self._had_running = True
                        runner = TaskRunner(self, t)
                        self._runners[t.id] = runner
                    runner.start()
            except Exception as e:
                self._log("scheduler error: %s" % e)
            self._closing_event.wait(0.25)

    # ----------------------------------------------------------------- meter
    def _meter(self) -> None:
        last = time.monotonic()
        while not self._closing:
            self._closing_event.wait(0.5)
            if self._closing:
                break
            now = time.monotonic()
            dt = max(0.1, now - last)
            last = now
            with self.lock:
                tasks = [t for t in self.tasks if t.state in ("Running", "Pausing")]
                changed = []
                any_running = False
                for t in tasks:
                    delta = t.take_bytes_delta()
                    inst = delta / dt
                    t.speed = inst if t.speed == 0 else 0.35 * inst + 0.65 * t.speed
                    if delta == 0 and t.state == "Running":
                        t.speed *= 0.5
                    rem = t.remaining_bytes
                    t.eta = rem / t.speed if t.speed > 1 and rem > 0 else 0
                    any_running = True
                    changed.append(t)
                if any_running:
                    self._had_running = True
                elif self._had_running:
                    # Pause and failure are not a successful queue finish.
                    # Wait for background SHA verification before notifying;
                    # keep the transition pending while verification is active.
                    all_done = bool(self.tasks) and all(
                        t.state == "Completed" for t in self.tasks)
                    if all_done and self._verify_q.unfinished_tasks:
                        pass
                    else:
                        self._had_running = False
                        if all_done:
                            cb = self.events.get("finished_all")
                            if cb:
                                try:
                                    cb()
                                except Exception:
                                    pass
            if changed:
                self._emit_progress(changed)

    # --------------------------------------------------------- sha verification
    def enqueue_verify(self, task: Task, spec: FileSpec, final_path: str) -> None:
        if not self.get_cfg().get("verify_sha256", True) or not spec.sha256:
            return
        self._verify_q.put((task, spec, final_path))

    @staticmethod
    def _quarantine(path: str) -> str:
        if not fsutil.fexists(path):
            return path + ".corrupt"
        try:
            return fsutil.frename(path, path + ".corrupt")
        except Exception:
            return path + ".corrupt"

    def _verify_failed(self, task: Task, spec: FileSpec, message: str,
                       path: str, quarantine: bool = False) -> None:
        if quarantine:
            try:
                path = self._quarantine(path)
            except Exception:
                pass
        spec.state = "failed"
        spec.error = message
        with self.lock:
            if task in self.tasks:
                task.state = "Failed"
                task.error = message[:300]
                task.target_run = False
        self._log("FAILED %s: %s" % (spec.path, message))
        if quarantine:
            self._log("Corrupt file moved to %s" % path)
        self.save_queue()
        self._emit_queue()

    def _verify_worker(self) -> None:
        import hashlib
        while not self._verify_stop.is_set():
            try:
                task, spec, path = self._verify_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                with self.lock:
                    present = task in self.tasks
                if self._closing or not present:
                    continue
                try:
                    h = hashlib.sha256()
                    with fsutil.fopen(path, "rb") as f:
                        while True:
                            if self._verify_stop.is_set():
                                raise FileError("stopped")
                            block = f.read(READ_BLOCK)
                            if not block:
                                break
                            h.update(block)
                    if h.hexdigest() != spec.sha256:
                        self._verify_failed(task, spec, "sha256 checksum mismatch",
                                            path, quarantine=True)
                    else:
                        self._log("Verified OK: %s" % os.path.basename(spec.path))
                except FileError:
                    if not self._closing:
                        raise
                except Exception as e:
                    if not self._closing:
                        self._verify_failed(task, spec, f"SHA256 verification failed: {e}",
                                            path, quarantine=False)
            finally:
                self._verify_q.task_done()


# ---------------------------------------------------------------------------
# Task runner
# ---------------------------------------------------------------------------

class TaskRunner(threading.Thread):
    def __init__(self, engine: Engine, task: Task):
        super().__init__(daemon=True, name="runner-" + task.id)
        self.engine = engine
        self.task = task

    def _alive(self) -> bool:
        with self.engine.lock:
            return self.task in self.engine.tasks and not self.engine._closing

    def run(self) -> None:
        eng, task = self.engine, self.task
        cfg: dict = {}
        failed: list = []
        paused = False
        try:
            if not self._alive():
                return
            task.state = "Running"
            eng._emit_queue()
            cfg = eng.get_cfg() or {}
            fsutil.fmakedirs(task.dest_dir)
            fsutil.fmakedirs(task.tmp_dir)
            link_path = eng.ensure_link_file(task)
            if link_path:
                eng._log("Link file: %s" % link_path)

            need = task.remaining_bytes + int(cfg.get("reserve_mb", 1024)) * MB
            free = fsutil.disk_free_bytes(task.dest_dir)
            if free <= 0:
                raise OSError("cannot determine free disk space")
            if free < need:
                task.state = "SpaceError"
                task.error = ("Insufficient disk space: need %.1f GB, free %.1f GB"
                              % (need / (1024 ** 3), free / (1024 ** 3)))
                task.target_run = False
                eng.save_queue()
                eng._emit_queue()
                return

            pending = [f for f in task.files
                       if f.state not in ("completed", "skipped")]
            if not pending:
                if all(f.state == "completed" for f in task.files):
                    task.state = "Completed"
                else:
                    failed.append("one or more files were skipped")
                return
            eng._log("Starting %s: %d file(s), %.2f GB remaining"
                     % (task.repo_id, len(pending), task.remaining_bytes / (1024 ** 3)))
            auth, plain = eng.new_sessions()
            sem = eng.connection_limiter
            parallel_files = max(1, int(cfg.get("parallel_files", 3)))
            with ThreadPoolExecutor(max_workers=parallel_files) as pool:
                futures = {}
                for spec in pending:
                    if task.stop.is_set():
                        paused = True
                        break
                    if not self._alive():
                        return
                    job = FileJob(eng, task, spec, auth, plain, sem)
                    futures[pool.submit(job.run)] = spec
                for fut in as_completed(futures):
                    spec = futures[fut]
                    try:
                        result = fut.result()
                        if result in ("failed", "busy", "skipped"):
                            failed.append(spec.error or
                                          f"{spec.path}: {result}; file was not downloaded")
                        elif result == "paused" and not task.stop.is_set():
                            paused = True
                    except FileError as e:
                        failed.append(str(e))
                    except Exception as e:
                        failed.append(f"{type(e).__name__}: {e}")
        except Exception as e:
            failed.append(f"{type(e).__name__}: {e}")
            eng._log("Runner error for %s: %s" % (task.repo_id, e))
        finally:
            try:
                if self._alive():
                    preserve_terminal = task.state == "SpaceError" and not failed
                    if preserve_terminal:
                        # An early SpaceError return must not be overwritten by
                        # the generic finalization path.
                        pass
                    elif task.stop.is_set() or paused:
                        if eng._closing:
                            task.state = "Paused"
                        elif task.target_run and not in_schedule_window(cfg):
                            task.state = "Paused"
                            task.note = "outside_schedule"
                        elif task.target_run:
                            task.state = "Waiting"
                            task.note = ""
                            task.stop.clear()
                        else:
                            task.state = "Paused"
                        for f in task.files:
                            if f.state == "downloading":
                                f.state = "pending"
                    elif failed or any(f.state == "failed" for f in task.files):
                        task.state = "Failed"
                        task.error = (failed[0] if failed else task.files[0].error)[:300]
                        task.target_run = False
                        eng._log("FAILED %s: %s" % (task.repo_id, task.error))
                    elif not task.files or all(f.state == "completed" for f in task.files):
                        task.state = "Completed"
                        eng._log("Completed %s (%d files)"
                                 % (task.repo_id, len(task.files)))
                    else:
                        task.state = "Failed"
                        task.error = "download ended without all files completing"
                        task.target_run = False
                task.speed = 0.0
                task.eta = 0
                eng.save_queue()
                eng._emit_queue()
            except Exception as e:
                eng._log("Could not finalize runner: %s" % e)
            with eng.lock:
                if eng._runners.get(task.id) is self:
                    eng._runners.pop(task.id, None)


# ---------------------------------------------------------------------------
# File job
# ---------------------------------------------------------------------------

class FileJob:
    def __init__(self, engine: Engine, task: Task, spec: FileSpec,
                 auth: requests.Session, plain: requests.Session,
                 sem: ConnectionLimiter):
        self.engine = engine
        self.task = task
        self.spec = spec
        self.auth = auth
        self.plain = plain
        self.sem = sem
        self.stop = task.stop
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self._state_lock = threading.Lock()
        self._resolve_lock = threading.Lock()
        self._last_state_save = 0.0
        self._cdn_url = ""
        self._etag = ""
        self._cdn_same_host = True
        self._chunk_size = 0
        self._fh = None

    def _hash_name(self) -> str:
        import hashlib
        return hashlib.sha1(self.spec.path.encode("utf-8")).hexdigest()[:16]

    def _part_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".part")

    def _state_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".json")

    def _final_path(self) -> str:
        return fsutil.safe_join(self.task.dest_dir, self.spec.path)

    def _resolve_url(self) -> str:
        client = self.engine.new_client()
        return client.resolve_url(self.task.repo_id, self.spec.path,
                                  self.task.repo_type, self.task.revision)

    def _acquire_slot(self) -> None:
        try:
            self.sem.acquire(self.stop)
            return
        except TypeError:
            # Compatibility with a plain threading.Semaphore supplied by an
            # external caller; the built-in ConnectionLimiter accepts stop.
            while not self.stop.is_set():
                try:
                    self.sem.acquire(timeout=0.5)
                    return
                except TypeError:
                    self.sem.acquire()
                    return
            raise FileError("stopped")

    def _get_with_slot(self, session, url: str, **kwargs):
        self._acquire_slot()
        try:
            return session.get(url, **kwargs)
        finally:
            self.sem.release()

    @staticmethod
    def _same_host(old_url: str, new_url: str) -> bool:
        return (urlsplit(old_url).netloc.lower() ==
                urlsplit(new_url).netloc.lower())

    def _resolve(self) -> tuple:
        """Return ``(final_url, etag, same_host)`` without following redirects."""
        url = self._resolve_url()
        attempt = 0
        while True:
            if self.stop.is_set():
                raise FileError("stopped")
            response = None
            action = None
            try:
                response = self._get_with_slot(
                    self.auth, url, allow_redirects=False, stream=True,
                    headers={"Accept-Encoding": "identity"}, timeout=(15, 60))
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    loc = response.headers.get("Location", "")
                    if not loc:
                        raise FileError("redirect without Location")
                    final = urljoin(url, loc)
                    action = ("resolved", (final, response.headers.get("ETag", ""),
                                           self._same_host(url, final)))
                elif status == 200:
                    action = ("resolved", (url, response.headers.get("ETag", ""), True))
                elif status == 429:
                    action = ("wait", response)
                elif status in (401, 403):
                    raise FileError("HTTP %d — private/gated repo or bad token" % status)
                elif status == 404:
                    raise FileError("file not found (404): " + self.spec.path)
                else:
                    raise IOError("HTTP %d while resolving" % status)
            except FileError:
                raise
            except Exception as e:
                action = ("retry", str(e))
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
            if action and action[0] == "resolved":
                return action[1]
            if action and action[0] == "wait":
                if not self._wait_retry_after(action[1]):
                    raise FileError("stopped")
                continue
            attempt += 1
            self._sleep_backoff(attempt, action[1] if action else "network error")

    def _wait_retry_after(self, resp) -> bool:
        ra = resp.headers.get("Retry-After", "") if resp is not None else ""
        seconds = 30.0
        try:
            seconds = float(int(ra))
        except Exception:
            try:
                dt = parsedate_to_datetime(ra)
                seconds = max(1.0, (dt - __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc)).total_seconds())
            except Exception:
                pass
        seconds = min(max(seconds, 1.0), 3600.0) + 1.0
        self.engine._log("429 rate limited — waiting %.0fs (Retry-After)" % seconds)
        return self.engine.limiter._wait(seconds, self.stop)

    def _sleep_backoff(self, attempt: int, reason: str) -> bool:
        delay = min(60.0, 5.0 * max(1, attempt))
        if attempt == 1 or attempt % 3 == 0:
            self.engine._log("network error (%s) — retrying in %.0fs (attempt %d)"
                             % (str(reason)[:120], delay, attempt))
        return self.engine.limiter._wait(delay, self.stop)

    def _set_resolved(self, resolved: tuple) -> None:
        self._cdn_url, self._etag, self._cdn_same_host = resolved

    def _re_resolve(self, old_url: str) -> None:
        # Several chunk threads can see an expired signature together.  Only
        # one performs the resolve; the others reuse the new URL.
        with self._resolve_lock:
            if self._cdn_url and self._cdn_url != old_url:
                return
            self._set_resolved(self._resolve())

    # --------------------------------------------------------------------- run
    def run(self) -> str:
        key = os.path.normcase(os.path.abspath(self._final_path()))
        with self.engine._busy_lock:
            if key in self.engine._file_busy:
                return "busy"
            self.engine._file_busy.add(key)
        try:
            return self._run_inner()
        finally:
            with self.engine._busy_lock:
                self.engine._file_busy.discard(key)

    def _run_inner(self) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        final = self._final_path()
        part = self._part_path()
        state_path = self._state_path()
        fsutil.fmakedirs(os.path.dirname(final))

        if fsutil.fexists(final):
            local = fsutil.fstat_size(final)
            if local == spec.size:
                spec.state = "completed"
                spec.done_bytes = spec.size
                eng.enqueue_verify(task, spec, final)
                return "completed"
            decision = eng.ask_conflict(task, spec, local)
            spec.decided = decision
            if decision == "skip":
                spec.state = "skipped"
                eng._log("Skipped (kept existing): %s" % spec.path)
                return "skipped"
            if decision == "rename_old":
                try:
                    old = fsutil.frename(final, final + ".old")
                    eng._log("Existing file kept as %s" % os.path.basename(old))
                except Exception as e:
                    spec.state = "failed"
                    spec.error = "cannot rename existing file: %s" % e
                    return "failed"
            else:
                fsutil.fremove(final)

        if spec.size <= 0:
            fsutil.fmakedirs(os.path.dirname(final))
            with fsutil.fopen(final, "wb"):
                pass
            spec.state = "completed"
            spec.done_bytes = 0
            return "completed"

        spec.state = "downloading"
        try:
            return self._download(part, state_path, final)
        except FileError as e:
            if task.stop.is_set() or str(e) == "stopped":
                spec.state = "pending"
                return "paused"
            spec.state = "failed"
            spec.error = str(e)
            eng._log("FAILED %s: %s" % (spec.path, e))
            return "failed"
        except OSError as e:
            spec.state = "failed"
            spec.error = ("Disk full — free space on the destination drive"
                          if getattr(e, "errno", None) == 28 or
                          getattr(e, "winerror", None) == 112 else str(e))
            eng._log("FAILED %s: %s" % (spec.path, spec.error))
            return "failed"
        except Exception as e:
            spec.state = "failed"
            spec.error = f"{type(e).__name__}: {e}"
            eng._log("FAILED %s: %s" % (spec.path, spec.error))
            return "failed"

    @staticmethod
    def _fresh_chunks(size: int, chunk_size: int) -> list:
        n = max(1, (size + chunk_size - 1) // chunk_size)
        return [[i * chunk_size, min(size, (i + 1) * chunk_size) - 1, 0]
                for i in range(n)]

    @staticmethod
    def _valid_chunks(value, size: int):
        if not isinstance(value, list) or not value:
            return None
        try:
            chunks = [[int(c[0]), int(c[1]), int(c[2])] for c in value]
        except Exception:
            return None
        chunks.sort(key=lambda c: c[0])
        expected = 0
        for c in chunks:
            start, end, done = c
            if start != expected or end < start or end >= size:
                return None
            c[2] = max(0, min(done, end - start + 1))
            expected = end + 1
        return chunks if expected == size else None

    # ------------------------------------------------------------------ chunks
    def _download(self, part: str, state_path: str, final: str) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        cfg = eng.get_cfg() or {}
        configured_chunk = max(1, int(cfg.get("chunk_size_mb", 32))) * MB
        configured_chunk = max(configured_chunk, 256 * 1024)

        resolved = self._resolve()
        self._set_resolved(resolved)
        total, range_ok = self._probe(self._cdn_url, self._cdn_same_host)
        # _probe may have re-resolved an expired URL.
        if total and spec.size and total != spec.size:
            spec.size = total
        if total and spec.size <= 0:
            spec.size = total
        if spec.size <= 0:
            raise FileError("server did not provide a file size")

        part_valid = fsutil.fexists(part) and fsutil.fstat_size(part) == spec.size
        state = fsutil.read_json(state_path) if part_valid else {}
        if not isinstance(state, dict):
            state = {}
        if state.get("size") != spec.size or (
                self._etag and state.get("etag") and state["etag"] != self._etag):
            state = {}
        chunks = self._valid_chunks(state.get("chunks"), spec.size)
        try:
            saved_chunk_size = int(state.get("chunk_size") or 0)
        except (TypeError, ValueError):
            saved_chunk_size = 0
            chunks = None
        if chunks is None or saved_chunk_size <= 0:
            chunks = self._fresh_chunks(spec.size, configured_chunk)
            saved_chunk_size = configured_chunk
            state = {}
        # If the user changes chunk size in Settings, keep a valid existing
        # layout until this file completes instead of throwing away progress.
        self._chunk_size = saved_chunk_size
        if not range_ok:
            # A server which ignores Range cannot resume arbitrary offsets.
            chunks = self._fresh_chunks(spec.size, spec.size)
            self._chunk_size = spec.size
            state = {}
        spec.chunks = chunks
        spec.done_bytes = sum(c[2] for c in chunks) if part_valid else 0
        if not part_valid:
            # Missing/short part + old JSON must never resurrect old progress.
            spec.done_bytes = 0
            for c in chunks:
                c[2] = 0
            state = {"v": 2, "size": spec.size, "etag": self._etag,
                     "chunk_size": self._chunk_size, "chunks": chunks}
        else:
            state = {"v": 2, "size": spec.size, "etag": self._etag,
                     "chunk_size": self._chunk_size, "chunks": chunks}
        self._save_state(state_path, state, force=True)

        if not part_valid:
            with fsutil.fopen(part, "wb") as f:
                fsutil.make_sparse(f)
                f.truncate(spec.size)
        self._fh = fsutil.fopen(part, "r+b")
        errors: list = []
        idx = {"i": 0}
        workers = 1 if not range_ok else max(
            1, min(int(cfg.get("chunks_per_file", 4)), len(chunks)))
        threads = []
        try:
            for _ in range(workers):
                thread = threading.Thread(
                    target=self._chunk_worker,
                    args=(chunks, idx, self._fh, errors, range_ok), daemon=True)
                threads.append(thread)
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            fsutil.fsync_file(self._fh)
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
        self._save_state(state_path, state, force=True)

        if self.stop.is_set():
            spec.state = "pending"
            return "paused"
        if errors:
            spec.state = "failed"
            spec.error = errors[0]
            return "failed"
        if all(c[2] >= c[1] - c[0] + 1 for c in chunks):
            if fsutil.fstat_size(part) != spec.size:
                spec.state = "failed"
                spec.error = "size mismatch after download"
                return "failed"
            fsutil.freplace(part, final)
            fsutil.fremove(state_path)
            spec.state = "completed"
            spec.done_bytes = spec.size
            eng.enqueue_verify(task, spec, final)
            return "completed"
        spec.state = "pending"
        return "paused"

    def _probe(self, cdn_url: str, same_host: bool | None = None) -> tuple:
        if same_host is None:
            same_host = self._cdn_same_host
        attempt = 0
        resolve_failures = 0
        while True:
            if self.stop.is_set():
                raise FileError("stopped")
            response = None
            action = None
            session = self.auth if same_host else self.plain
            try:
                response = self._get_with_slot(
                    session, cdn_url, headers={
                        "Range": "bytes=0-0", "Accept-Encoding": "identity"},
                    stream=True, timeout=(15, 60))
                status = response.status_code
                if status == 206:
                    cr = response.headers.get("Content-Range", "")
                    m = re.search(r"/(\d+)\s*$", cr)
                    return (int(m.group(1)) if m else 0), True
                if status == 200:
                    return int(response.headers.get("Content-Length") or 0), False
                if status == 429:
                    action = ("wait", response)
                elif status in (401, 403):
                    action = ("resolve", None)
                elif 500 <= status < 600:
                    action = ("retry", "HTTP %d" % status)
                else:
                    raise FileError("HTTP %d while probing" % status)
            except FileError:
                raise
            except Exception as e:
                action = ("retry", str(e))
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
            if action and action[0] == "wait":
                if not self._wait_retry_after(action[1]):
                    raise FileError("stopped")
                continue
            if action and action[0] == "resolve":
                resolve_failures += 1
                if resolve_failures > 3:
                    raise FileError("could not obtain an authorized file URL")
                self._re_resolve(cdn_url)
                cdn_url, same_host = self._cdn_url, self._cdn_same_host
                continue
            attempt += 1
            self._sleep_backoff(attempt, action[1] if action else "probe failed")
            if self.stop.is_set():
                raise FileError("stopped")

    def _read_block_size(self) -> int:
        bps = self.engine.limiter.bps
        if bps <= 0:
            return READ_BLOCK
        return max(256, min(READ_BLOCK, int(bps / 4)))

    def _chunk_worker(self, chunks, idx, fh, errors, range_ok) -> None:
        try:
            while True:
                if self.stop.is_set() or errors:
                    return
                ci = None
                with self._lock:
                    while idx["i"] < len(chunks):
                        c = chunks[idx["i"]]
                        if c[2] < c[1] - c[0] + 1:
                            ci = idx["i"]
                            idx["i"] += 1
                            break
                        idx["i"] += 1
                if ci is None:
                    return
                self._download_chunk(chunks[ci], fh, errors, range_ok)
        except FileError as e:
            if not self.stop.is_set():
                errors.append(str(e))
        except Exception as e:
            if not self.stop.is_set():
                errors.append(f"{type(e).__name__}: {e}")

    def _download_chunk(self, c, fh, errors, range_ok) -> None:
        start, end = c[0], c[1]
        pos = start + c[2]
        attempt = 0
        resolve_failures = 0
        while pos <= end:
            if self.stop.is_set() or errors:
                return
            request_url = self._cdn_url
            session = self.auth if self._cdn_same_host else self.plain
            headers = {"Accept-Encoding": "identity"}
            if range_ok:
                headers["Range"] = f"bytes={pos}-{end}"
            response = None
            slot = False
            action = None
            try:
                self._acquire_slot()
                slot = True
                response = session.get(request_url, headers=headers, stream=True,
                                       timeout=(15, 120))
                status = response.status_code
                if status == 429:
                    action = ("wait", response)
                elif status in (401, 403):
                    action = ("resolve", request_url)
                elif status not in (200, 206):
                    if 500 <= status < 600:
                        action = ("retry", "HTTP %d" % status)
                    else:
                        raise FileError("HTTP %d" % status)
                elif status == 200 and range_ok and \
                        (pos != 0 or end != self.spec.size - 1):
                    raise FileError("server ignored Range request")
                else:
                    if status == 206:
                        cr = response.headers.get("Content-Range", "")
                        m = re.match(r"bytes\s+(\d+)-", cr, re.IGNORECASE)
                        if m and int(m.group(1)) != pos:
                            raise IOError("unexpected Content-Range")
                    iterator = response.iter_content(self._read_block_size())
                    while True:
                        try:
                            block = next(iterator)
                        except StopIteration:
                            break
                        if not block:
                            continue
                        # Release the global slot during local disk/limiter
                        # work.  Retry/backoff sleeps are outside it as well.
                        self.sem.release()
                        slot = False
                        if self.stop.is_set() or errors:
                            return
                        n = len(block)
                        if pos + n > end + 1:
                            n = end + 1 - pos
                            block = block[:n]
                        if n <= 0:
                            self._acquire_slot()
                            slot = True
                            continue
                        if not self.engine.limiter.acquire(n, self.stop):
                            return
                        with self._wlock:
                            fh.seek(pos)
                            fh.write(block)
                        pos += n
                        with self._lock:
                            c[2] = pos - start
                            self.spec.done_bytes = min(
                                self.spec.done_bytes + n, self.spec.size)
                        self.task.add_bytes(n)
                        self._maybe_save_state()
                        self._acquire_slot()
                        slot = True
                    if pos > end:
                        action = ("done", None)
                    else:
                        action = ("retry", "connection closed early")
            except FileError:
                if self.stop.is_set():
                    return
                raise
            except Exception as e:
                action = ("retry", str(e))
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                if slot:
                    self.sem.release()

            if not action:
                continue
            kind = action[0]
            if kind == "done":
                with self._lock:
                    c[2] = end - start + 1
                self._maybe_save_state(force=True)
                return
            if kind == "wait":
                if not self._wait_retry_after(action[1]):
                    return
                continue
            if kind == "resolve":
                resolve_failures += 1
                if resolve_failures > 6:
                    raise FileError("CDN URL keeps failing (401/403)")
                self._re_resolve(request_url)
                continue
            attempt += 1
            self._sleep_backoff(attempt, action[1])
            if self.stop.is_set():
                return

    def _maybe_save_state(self, force: bool = False) -> None:
        if not force and time.time() - self._last_state_save < 2.0:
            return
        self._last_state_save = time.time()
        with self._lock:
            chunks = [list(c) for c in (self.spec.chunks or [])]
        state = {"v": 2, "size": self.spec.size, "etag": self._etag,
                 "chunk_size": self._chunk_size, "chunks": chunks}
        try:
            # Hold the write lock through fsync + state replacement.  Thus a
            # power loss can leave state behind the data, never ahead of it.
            with self._wlock:
                with self._state_lock:
                    if self._fh is not None:
                        fsutil.fsync_file(self._fh)
                    fsutil.atomic_write_json(self._state_path(), state)
        except Exception as e:
            self.engine._log("Could not save resume state: %s" % e)

    def _save_state(self, state_path: str, state: dict, force: bool = False) -> None:
        try:
            with self._state_lock:
                fsutil.atomic_write_json(state_path, state)
            self._last_state_save = time.time()
        except Exception as e:
            self.engine._log("Could not save resume state: %s" % e)
