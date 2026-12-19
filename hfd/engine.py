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
REQUEST_TIMEOUT = (15, 120)       # chunk reads may be slow between blocks
RESOLVE_TIMEOUT = (15, 60)        # small resolve/probe responses
STATE_SAVE_INTERVAL = 30.0


class FileError(Exception):
    """Fatal per-file error (no more retries)."""


class RangeIgnored(FileError):
    """The server returned a full response to a partial Range request."""


def _is_reset_reason(reason) -> bool:
    text = str(reason).lower()
    return any(token in text for token in (
        "connectionreset", "connection reset", "econnreset", "10054"))


def _redact_log_text(reason) -> str:
    """Keep network diagnostics useful without copying signed URL secrets."""
    text = str(reason)
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1<redacted>@", text)
    text = re.sub(r"(?i)([?&][a-z0-9_.-]+)=[^\s&]*",
                  r"\1=<redacted>", text)
    return text[:400]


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


class AutoConnectionTuner:
    """Adapt one task's total connection target using speed windows.

    The first window establishes a baseline and starts a trial.  A later
    window keeps the trial only when throughput improves by ``threshold``;
    otherwise it restores the previous target and cools down.  Reset/429
    events reduce the target immediately and also start a cooldown.
    """

    def __init__(self, initial: int = 8, max_connections: int = 32,
                 global_limit: int | None = None, window: float = 6.0,
                 threshold: float = 0.10, cooldown: float = 40.0,
                 on_change=None, clock=None, initial_bytes: int = 0):
        self._lock = threading.RLock()
        self._clock = clock or time.monotonic
        self.max_connections = max(1, int(max_connections or 1))
        self.global_limit = max(1, int(global_limit or self.max_connections))
        self.window = max(0.001, float(window))
        self.threshold = max(0.0, float(threshold))
        self.cooldown = max(0.0, float(cooldown))
        self._on_change = on_change
        self._connections = max(1, min(int(initial or 1), self._cap_locked()))
        self._last_sample = self._clock()
        self._last_bytes = max(0, int(initial_bytes or 0))
        self._baseline = None
        self._pending = None
        self._cooldown_until = 0.0

    def _cap_locked(self) -> int:
        return max(1, min(self.max_connections, self.global_limit))

    @property
    def connections(self) -> int:
        with self._lock:
            return self._connections

    def _notify_locked(self, old: int, new: int, speed: float) -> None:
        if old != new and self._on_change is not None:
            self._on_change(old, new, speed)

    def set_global_limit(self, limit: int) -> None:
        with self._lock:
            self.global_limit = max(1, int(limit or 1))
            old = self._connections
            new = min(old, self._cap_locked())
            if new != old:
                self._connections = new
                self._pending = None
                self._baseline = None
                self._cooldown_until = self._clock() + self.cooldown
                self._notify_locked(old, new, 0.0)

    def sample(self, done_bytes: int, now: float | None = None) -> int:
        with self._lock:
            now = self._clock() if now is None else float(now)
            current_bytes = max(0, int(done_bytes or 0))
            if self._last_bytes is None:
                self._last_bytes = current_bytes
                self._last_sample = now
                return self._connections
            elapsed = now - self._last_sample
            if elapsed < self.window:
                return self._connections
            speed = max(0.0, (current_bytes - self._last_bytes) / max(elapsed, 0.001))
            self._last_sample = now
            self._last_bytes = current_bytes
            if now < self._cooldown_until:
                return self._connections

            cap = self._cap_locked()
            if self._pending is None:
                self._baseline = speed
                if speed <= 0 or self._connections >= cap:
                    return self._connections
                old = self._connections
                step = 4 if old <= 16 else 8
                new = min(cap, old + step)
                self._pending = (old, new, speed)
                self._connections = new
                self._notify_locked(old, new, speed)
                return new

            previous, trial, baseline = self._pending
            if speed >= baseline * (1.0 + self.threshold):
                self._baseline = speed
                if trial >= cap:
                    self._pending = None
                    return trial
                step = 4 if trial <= 16 else 8
                following = min(cap, trial + step)
                self._pending = (trial, following, speed)
                self._connections = following
                self._notify_locked(trial, following, speed)
                return following

            # The trial did not help: restore the last known good target and
            # leave a full cooldown before trying another increase.
            self._connections = previous
            self._pending = None
            self._baseline = None
            self._cooldown_until = now + self.cooldown
            self._last_bytes = None
            self._notify_locked(trial, previous, speed)
            return previous

    def on_error(self, kind: str, now: float | None = None) -> int:
        if kind not in ("reset", "429"):
            return self.connections
        with self._lock:
            now = self._clock() if now is None else float(now)
            if now < self._cooldown_until:
                return self._connections
            old = self._connections
            new = max(1, int(old * 0.75))
            if new == old and old > 1:
                new = old - 1
            self._connections = new
            self._pending = None
            self._baseline = None
            self._cooldown_until = now + self.cooldown
            self._last_sample = now
            self._last_bytes = None
            self._notify_locked(old, new, 0.0)
            return new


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


def auto_tuning_enabled(cfg: dict) -> bool:
    """Automatic connection tuning is counterproductive with a hard cap."""
    try:
        limited = float(cfg.get("speed_limit_mbps", 0) or 0) > 0
    except (TypeError, ValueError):
        limited = False
    return bool(cfg.get("auto_connections", False)) and not limited


def task_connection_cap(cfg: dict) -> int:
    """Return the task-wide ceiling, migrating the old per-file setting."""
    try:
        return max(1, int(cfg.get("max_connections_per_task",
                                  cfg.get("max_connections_per_file", 32)) or 1))
    except (TypeError, ValueError):
        return 32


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
        self._jobs: set = set()
        self._jobs_lock = threading.Lock()
        self.limiter = RateLimiter()
        self._closing = False
        self._closing_event = threading.Event()
        self._had_running = False
        try:
            initial_cfg = self.get_cfg() or {}
        except Exception:
            initial_cfg = {}
        self.connection_limiter = ConnectionLimiter(
            initial_cfg.get("max_connections", 32))
        # Backwards-compatible name for callers which inspected the old
        # per-runner semaphore; it is now genuinely process-wide.
        self.sem = self.connection_limiter

        self._verify_q: "queue.Queue" = queue.Queue()
        self._verify_stop = threading.Event()
        self._verify_last_emit: dict = {}
        self._verify_threads = []
        for _ in range(2):
            thread = threading.Thread(target=self._verify_worker, daemon=True)
            self._verify_threads.append(thread)
            thread.start()
        threading.Thread(target=self._scheduler, daemon=True).start()
        threading.Thread(target=self._meter, daemon=True).start()
        self._shutdown_thread = None

    # ------------------------------------------------------------- plumbing
    def _log(self, msg: str, level: str = "info", **context) -> None:
        """Emit a structured record, retaining the legacy string callback."""
        record = {"message": str(msg), "level": level,
                  "timestamp": time.strftime("%H:%M:%S")}
        record.update(context)
        record_cb = self.events.get("log_record")
        if record_cb:
            try:
                record_cb(record)
                return
            except Exception:
                # Preserve the legacy callback if a UI record consumer is gone.
                pass
        cb = self.events.get("log")
        if cb:
            try:
                prefix = f"[{record['timestamp']}]"
                if level != "info":
                    prefix += f" [{level.upper()}]"
                cb(prefix + " " + str(msg))
            except Exception:
                pass

    def _register_job(self, job) -> None:
        with self._jobs_lock:
            self._jobs.add(job)

    def _unregister_job(self, job) -> None:
        with self._jobs_lock:
            self._jobs.discard(job)

    def cancel_task_io(self, task_id: str) -> None:
        """Close active responses/sessions for one task without joining UI."""
        with self._jobs_lock:
            jobs = [job for job in self._jobs if job.task.id == task_id]
        for job in jobs:
            try:
                job.cancel_io()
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
            self.connection_limiter.set_limit(cfg.get("max_connections", 32))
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
        pool_size = max(1, int(cfg.get("max_connections", 32) or 32))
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
        self._recover_verification()
        self._emit_queue()
        self.save_queue()

    def _recover_verification(self) -> None:
        """Restart checksums interrupted by an application shutdown.

        A partially hashed file cannot be resumed safely: the hash and byte
        counter would no longer describe the same invocation.  Completed
        destination files are therefore hashed again from offset zero.  Terminal
        verification states (verified, failed, disabled, unavailable, and
        skipped_large) are deliberately preserved.
        """
        for task in list(self.tasks):
            for spec in task.files:
                if spec.state != "completed" or \
                        spec.verify_state not in ("pending", "verifying"):
                    continue
                spec.verify_state = "pending"
                spec.verify_done = 0
                spec.verify_error = ""
                try:
                    final_path = fsutil.safe_join(task.dest_dir, spec.path)
                except Exception as exc:
                    self._verify_failed(
                        task, spec, f"SHA256 verification failed: {exc}",
                        "", quarantine=False)
                    continue
                self.enqueue_verify(task, spec, final_path)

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
        self.cancel_task_io(task_id)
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
        self.cancel_task_io(task_id)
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
            self.cancel_task_io(t.id)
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
                interrupted = []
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
                                interrupted.append(t)
                            elif t.state == "Running":
                                t.note = "outside_schedule"
                                if not t.stop.is_set():
                                    interrupted.append(t)
                                t.stop.set()
                    candidates = [t for t in self.tasks
                                  if t.state == "Waiting" and t.target_run
                                  and not t.stop.is_set()
                                  and len(running) < max_par]
                for t in interrupted:
                    self.cancel_task_io(t.id)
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
    def _verify_changed(self, task: Task, spec: FileSpec, force: bool = False) -> None:
        """Send checksum progress through the same queued UI signal as downloads."""
        key = (task.id, spec.path)
        now = time.monotonic()
        last = self._verify_last_emit.get(key, 0.0)
        if not force and now - last < 0.20 and spec.verify_done < spec.size:
            return
        self._verify_last_emit[key] = now
        self._emit_progress([task])

    def enqueue_verify(self, task: Task, spec: FileSpec, final_path: str) -> None:
        cfg = self.get_cfg() or {}
        spec.verify_error = ""
        spec.verify_done = 0
        if not spec.sha256:
            spec.verify_state = "unavailable"
            self._verify_changed(task, spec, force=True)
            return
        if not cfg.get("verify_sha256", True):
            spec.verify_state = "disabled"
            self._verify_changed(task, spec, force=True)
            return
        # A positive threshold makes large-file verification optional: raise
        # the threshold to include them, or use zero to verify every file.
        max_mb = float(cfg.get("verify_sha256_max_mb",
                               cfg.get("verify_sha256_max_size_mb", 0)) or 0)
        if max_mb > 0 and spec.size > max_mb * MB:
            spec.verify_state = "skipped_large"
            self._log("SHA256 skipped for large file %s (> %d MB)"
                      % (spec.path, int(max_mb)))
            self._verify_changed(task, spec, force=True)
            return
        spec.verify_state = "pending"
        self._verify_q.put((task, spec, final_path))
        self._verify_changed(task, spec, force=True)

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
        spec.verify_state = "failed"
        spec.verify_error = message
        with self.lock:
            if task in self.tasks:
                task.state = "Failed"
                task.error = message[:300]
                task.target_run = False
        self._log("FAILED %s: %s" % (spec.path, message), level="error")
        if quarantine:
            self._log("Corrupt file moved to %s" % path, level="warning")
        self.save_queue()
        self._emit_queue()
        self._verify_changed(task, spec, force=True)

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
                spec.verify_state = "verifying"
                spec.verify_done = 0
                spec.verify_error = ""
                self._verify_changed(task, spec, force=True)
                try:
                    h = hashlib.sha256()
                    done = 0
                    with fsutil.fopen(path, "rb") as f:
                        while True:
                            if self._verify_stop.is_set():
                                raise FileError("stopped")
                            block = f.read(READ_BLOCK)
                            if not block:
                                break
                            h.update(block)
                            done += len(block)
                            spec.verify_done = done
                            self._verify_changed(task, spec)
                    if h.hexdigest().lower() != spec.sha256.lower():
                        self._verify_failed(task, spec, "sha256 checksum mismatch",
                                            path, quarantine=True)
                    else:
                        spec.verify_state = "verified"
                        spec.verify_done = done
                        spec.verify_error = ""
                        self._log("Verified OK: %s" % os.path.basename(spec.path))
                        self.save_queue()
                        self._verify_changed(task, spec, force=True)
                except FileError as e:
                    if not self._closing:
                        self._verify_failed(task, spec, f"SHA256 verification failed: {e}",
                                            path, quarantine=False)
                except Exception as e:
                    if not self._closing:
                        self._verify_failed(task, spec, f"SHA256 verification failed: {e}",
                                            path, quarantine=False)
            finally:
                self._verify_last_emit.pop((task.id, spec.path), None)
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

    def _tune_task(self, tuner: AutoConnectionTuner,
                   stop: threading.Event) -> None:
        """Sample aggregate bytes for this task, never an individual file."""
        while not stop.wait(0.20):
            if self.engine._closing or self.task.stop.is_set():
                return
            tuner.set_global_limit(self.engine.connection_limiter.limit)
            tuner.sample(self.task.done_bytes)

    def run(self) -> None:
        eng, task = self.engine, self.task
        cfg: dict = {}
        failed: list = []
        paused = False
        sessions = ()
        task_sem = None
        tuner = None
        tuning_stop = None
        tuning_thread = None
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
            sessions = (auth, plain)
            sem = eng.connection_limiter
            parallel_files = max(1, int(cfg.get("parallel_files", 3)))

            # One limiter and one tuner per TaskRunner, shared by all files in
            # that task.  The tuner samples task.done_bytes, so it optimizes
            # total task throughput instead of competing per-file tuners.
            if auto_tuning_enabled(cfg):
                global_cap = max(1, int(cfg.get("max_connections", 32) or 1))
                max_task = min(task_connection_cap(cfg), global_cap)
                initial = max(1, min(8, max_task))
                task_sem = ConnectionLimiter(initial)

                def auto_changed(old, new, speed):
                    task_sem.set_limit(new)
                    eng._log(
                        "auto-tune %s: total connections %d -> %d (%.1f MB/s)"
                        % (task.repo_id, old, new, speed / MB),
                        level="info")

                tuner = AutoConnectionTuner(
                    initial=initial, max_connections=max_task,
                    global_limit=global_cap,
                    window=float(cfg.get("auto_connections_window", 6.0)),
                    threshold=float(cfg.get("auto_connections_threshold", 0.10)),
                    cooldown=float(cfg.get("auto_connections_cooldown", 40.0)),
                    on_change=auto_changed, initial_bytes=task.done_bytes)
                tuning_stop = threading.Event()
                tuning_thread = threading.Thread(
                    target=self._tune_task,
                    args=(tuner, tuning_stop), daemon=True,
                    name="tuner-" + task.id)
                tuning_thread.start()

            with ThreadPoolExecutor(max_workers=parallel_files) as pool:
                futures = {}
                for spec in pending:
                    if task.stop.is_set():
                        paused = True
                        break
                    if not self._alive():
                        return
                    job = FileJob(eng, task, spec, auth, plain, sem,
                                  task_sem=task_sem, tuner=tuner)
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
            if tuning_stop is not None:
                tuning_stop.set()
            if tuning_thread is not None:
                tuning_thread.join(timeout=2)
            # Each runner owns these sessions.  Closing them here releases
            # keep-alive sockets after the executor has waited for every job;
            # Pause can also close them early through cancel_task_io().
            for session in sessions:
                try:
                    session.close()
                except Exception:
                    pass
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
                        eng._log("FAILED %s: %s" % (task.repo_id, task.error),
                                 level="error")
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
                 sem: ConnectionLimiter, task_sem: ConnectionLimiter | None = None,
                 tuner: AutoConnectionTuner | None = None):
        self.engine = engine
        self.task = task
        self.spec = spec
        self.auth = auth
        self.plain = plain
        self.sem = sem
        self._task_sem = task_sem
        self._shared_tuner = tuner
        self.stop = task.stop
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._resolve_lock = threading.Lock()
        self._last_state_save = 0.0
        self._cdn_url = ""
        self._etag = ""
        self._cdn_same_host = True
        self._chunk_size = 0
        self._part = ""
        self._fh = None             # dedicated fsync handle, never a worker handle
        self._responses: set = set()
        self._responses_lock = threading.Lock()
        self._sessions = (auth, plain)
        self._file_sem = None
        self._tuner = None
        self._range_ignored = None

    def _hash_name(self) -> str:
        import hashlib
        return hashlib.sha1(self.spec.path.encode("utf-8")).hexdigest()[:16]

    def _part_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".part")

    def _state_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".json")

    def _final_path(self) -> str:
        return fsutil.safe_join(self.task.dest_dir, self.spec.path)

    @staticmethod
    def _host(url: str) -> str:
        return urlsplit(url or "").hostname or ""

    def _log(self, msg: str, level: str = "info", **context) -> None:
        context.setdefault("path", self.spec.path)
        context.setdefault("host", self._host(self._cdn_url))
        self.engine._log(msg, level, **context)

    def _register_response(self, response) -> None:
        if response is not None:
            with self._responses_lock:
                self._responses.add(response)

    def _unregister_response(self, response) -> None:
        if response is not None:
            with self._responses_lock:
                self._responses.discard(response)

    def cancel_io(self) -> None:
        """Interrupt active reads; the task stop event remains the source of truth."""
        with self._responses_lock:
            responses = list(self._responses)
        for response in responses:
            try:
                response.close()
            except Exception:
                pass
        # Sessions are created per task runner, so closing them cannot disrupt
        # an unrelated task.  Fake/legacy sessions may not expose close().
        seen = set()
        for session in self._sessions:
            if id(session) in seen:
                continue
            seen.add(id(session))
            try:
                close = getattr(session, "close", None)
                if close:
                    close()
            except Exception:
                pass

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
        """Return a response while retaining its global connection slot.

        The caller releases the slot in its response ``finally`` block.  This
        matters for streaming responses: releasing after ``get()`` would allow
        another request to exceed the configured connection cap while the
        first response body is still being read.
        """
        self._acquire_slot()
        try:
            response = session.get(url, **kwargs)
        except Exception:
            self.sem.release()
            raise
        return response

    @staticmethod
    def _same_host(old_url: str, new_url: str) -> bool:
        return (urlsplit(old_url).netloc.lower() ==
                urlsplit(new_url).netloc.lower())

    def _note_connection_error(self, kind: str, reason: str = "") -> None:
        """Report reset/429 to the task tuner, including early HTTP phases.

        Resolve and probe run before ``_tuner`` is assigned to a chunk worker,
        but TaskRunner has already created the shared tuner.  Use it there too
        so an early reset can reduce the task's connection target before the
        first chunk request.
        """
        if kind == "reset" and not _is_reset_reason(reason):
            return
        tuner = self._tuner or self._shared_tuner
        if tuner is None:
            return
        try:
            tuner.on_error(kind)
        except Exception as exc:
            # A tuner callback must not turn a retryable network error into a
            # fatal download error.
            self._log("Could not update connection tuner: %s" % exc,
                      level="warning", path=self.spec.path)

    def _resolve(self) -> tuple:
        """Return ``(final_url, etag, same_host)`` without following redirects."""
        url = self._resolve_url()
        attempt = 0
        while True:
            if self.stop.is_set():
                raise FileError("stopped")
            response = None
            slot = False
            action = None
            try:
                response = self._get_with_slot(
                    self.auth, url, allow_redirects=False, stream=True,
                    headers={"Accept-Encoding": "identity"},
                    timeout=RESOLVE_TIMEOUT)
                slot = True
                self._register_response(response)
                if self.stop.is_set():
                    raise FileError("stopped")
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
                    self._note_connection_error("429")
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
                if self.stop.is_set():
                    raise FileError("stopped") from e
                self._note_connection_error("reset", str(e))
                action = ("retry", str(e))
            finally:
                if response is not None:
                    self._unregister_response(response)
                    try:
                        response.close()
                    except Exception:
                        pass
                if slot:
                    self.sem.release()
            if action and action[0] == "resolved":
                return action[1]
            if action and action[0] == "wait":
                if not self._wait_retry_after(action[1]):
                    raise FileError("stopped")
                continue
            attempt += 1
            self._sleep_backoff(attempt, action[1] if action else "network error", url)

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
        host = self._host(getattr(resp, "url", "") or self._cdn_url)
        self._log("429 rate limited on %s while downloading %s; waiting %.0fs"
                  % (host or "unknown host", self.spec.path, seconds),
                  level="warning", host=host, path=self.spec.path)
        return self.engine.limiter._wait(seconds, self.stop)

    def _sleep_backoff(self, attempt: int, reason: str, url: str = "") -> bool:
        if self.stop.is_set():
            return False
        delay = min(60.0, 5.0 * max(1, attempt))
        host = self._host(url or self._cdn_url)
        safe_reason = _redact_log_text(reason)
        if _is_reset_reason(reason):
            message = ("connection reset by server/network on %s while downloading %s; "
                       "retry %d in %.0fs")
            message %= (host or "unknown host", self.spec.path, attempt, delay)
        else:
            message = ("network error on %s while downloading %s (%s); "
                       "retry %d in %.0fs")
            message %= (host or "unknown host", self.spec.path, safe_reason,
                        attempt, delay)
        self._log(message, level="warning", host=host, path=self.spec.path,
                  attempt=attempt, reason=safe_reason)
        return self.engine.limiter._wait(delay, self.stop)

    def _set_resolved(self, resolved: tuple) -> None:
        self._cdn_url, self._etag, self._cdn_same_host = resolved
        host = self._host(self._cdn_url)
        if host:
            self._log("resolved %s via %s" % (self.spec.path, host),
                      host=host, path=self.spec.path)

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
        self.engine._register_job(self)
        try:
            return self._run_inner()
        finally:
            self.engine._unregister_job(self)
            with self.engine._busy_lock:
                self.engine._file_busy.discard(key)

    def _run_inner(self) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        if task.stop.is_set():
            spec.state = "pending"
            return "paused"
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
            if task.stop.is_set():
                spec.state = "pending"
                return "paused"
            spec.decided = decision
            if decision == "skip":
                spec.state = "skipped"
                eng._log("Skipped (kept existing): %s" % spec.path)
                return "skipped"
            if decision == "rename_old":
                if task.stop.is_set():
                    spec.state = "pending"
                    return "paused"
                try:
                    old = fsutil.frename(final, final + ".old")
                    eng._log("Existing file kept as %s" % os.path.basename(old))
                except Exception as e:
                    spec.state = "failed"
                    spec.error = "cannot rename existing file: %s" % e
                    return "failed"
            else:
                if task.stop.is_set():
                    spec.state = "pending"
                    return "paused"
                fsutil.fremove(final)

        if spec.size <= 0:
            if task.stop.is_set():
                spec.state = "pending"
                return "paused"
            fsutil.fmakedirs(os.path.dirname(final))
            if task.stop.is_set():
                spec.state = "pending"
                return "paused"
            with fsutil.fopen(final, "wb"):
                pass
            spec.state = "completed"
            spec.done_bytes = 0
            return "completed"

        spec.state = "downloading"
        spec.verify_state = "not_requested"
        spec.verify_done = 0
        spec.verify_error = ""
        try:
            return self._download(part, state_path, final)
        except FileError as e:
            if task.stop.is_set() or str(e) == "stopped":
                spec.state = "pending"
                return "paused"
            spec.state = "failed"
            spec.error = str(e)
            eng._log("FAILED %s: %s" % (spec.path, e), level="error")
            return "failed"
        except OSError as e:
            spec.state = "failed"
            spec.error = ("Disk full — free space on the destination drive"
                          if getattr(e, "errno", None) == 28 or
                          getattr(e, "winerror", None) == 112 else str(e))
            eng._log("FAILED %s: %s" % (spec.path, spec.error), level="error")
            return "failed"
        except Exception as e:
            spec.state = "failed"
            spec.error = f"{type(e).__name__}: {e}"
            eng._log("FAILED %s: %s" % (spec.path, spec.error), level="error")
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
    def _download(self, part: str, state_path: str, final: str,
                  _force_no_range: bool = False) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        self._part = part
        cfg = eng.get_cfg() or {}
        configured_chunk = max(1, int(cfg.get("chunk_size_mb", 32))) * MB
        configured_chunk = max(configured_chunk, 256 * 1024)
        self._range_ignored = threading.Event()
        self._file_sem = None
        self._tuner = None

        resolved = self._resolve()
        self._set_resolved(resolved)
        total, range_ok = self._probe(self._cdn_url, self._cdn_same_host)
        if _force_no_range:
            range_ok = False
        # _probe may have re-resolved an expired URL.
        if total and spec.size and total != spec.size:
            spec.size = total
        if total and spec.size <= 0:
            spec.size = total
        if spec.size <= 0:
            raise FileError("server did not provide a file size")
        if self.stop.is_set():
            spec.state = "pending"
            return "paused"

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
        if self.stop.is_set():
            spec.state = "pending"
            return "paused"
        self._save_state(state_path, state, force=True)
        if self.stop.is_set():
            spec.state = "pending"
            return "paused"

        if not part_valid:
            with fsutil.fopen(part, "wb") as f:
                fsutil.make_sparse(f)
                f.truncate(spec.size)
        self._fh = fsutil.fopen(part, "r+b")
        errors: list = []
        idx = {"i": 0}
        # TaskRunner owns the shared task limiter/tuner.  A directly-created
        # FileJob remains in fixed-connection mode; this also makes the
        # speed-limit disable rule explicit and easy to test.
        auto = bool(range_ok and self._shared_tuner is not None and
                    self._task_sem is not None and auto_tuning_enabled(cfg))
        global_cap = max(1, int(cfg.get("max_connections", 32) or 1))
        if auto:
            self._file_sem = self._task_sem
            self._tuner = self._shared_tuner
            workers = max(1, min(task_connection_cap(cfg), global_cap,
                                 len(chunks)))
        else:
            self._file_sem = None
            self._tuner = None
            workers = 1 if not range_ok else max(
                1, min(int(cfg.get("chunks_per_file", 4)), len(chunks)))
        threads = []
        worker_fhs = []
        try:
            # Each chunk thread gets its own unbuffered handle.  Independent
            # file pointers make seek+write safe without a process-wide disk
            # write lock; the separate self._fh remains for fsync/state saves.
            for _ in range(workers):
                worker_fhs.append(fsutil.fopen(part, "r+b", buffering=0))
            for worker_fh in worker_fhs:
                thread = threading.Thread(
                    target=self._chunk_worker,
                    args=(chunks, idx, worker_fh, errors, range_ok), daemon=True)
                threads.append(thread)
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            for worker_fh in worker_fhs:
                try:
                    worker_fh.close()
                except Exception:
                    pass
            sync_ok = True
            try:
                fsutil.fsync_file(self._fh)
            except Exception as exc:
                sync_ok = False
                errors.append("fsync failed: %s" % exc)
            finally:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None
        if (self._range_ignored.is_set() and range_ok and not _force_no_range
                and not self.stop.is_set() and not errors):
            # A server that ignores Range cannot safely resume arbitrary
            # offsets.  Discard only this temporary part and retry once with a
            # single full-file response; the destination is untouched.
            fsutil.fremove(part)
            fsutil.fremove(state_path)
            spec.done_bytes = 0
            for c in chunks:
                c[2] = 0
            with task._bytes_lock:
                task._bytes_delta = 0
            return self._download(part, state_path, final, _force_no_range=True)
        if sync_ok:
            # Persist the latest chunk counters, not the snapshot created
            # before workers started.  A crash can resume behind the data, but
            # must never claim unwritten bytes are complete.
            with self._lock:
                state = {"v": 2, "size": spec.size, "etag": self._etag,
                         "chunk_size": self._chunk_size,
                         "chunks": [list(c) for c in chunks]}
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
            slot = False
            action = None
            session = self.auth if same_host else self.plain
            try:
                response = self._get_with_slot(
                    session, cdn_url, headers={
                        "Range": "bytes=0-0", "Accept-Encoding": "identity"},
                    stream=True, timeout=RESOLVE_TIMEOUT)
                slot = True
                self._register_response(response)
                if self.stop.is_set():
                    raise FileError("stopped")
                status = response.status_code
                if status == 206:
                    cr = response.headers.get("Content-Range", "")
                    m = re.search(r"/(\d+)\s*$", cr)
                    return (int(m.group(1)) if m else 0), True
                if status == 200:
                    return int(response.headers.get("Content-Length") or 0), False
                if status == 429:
                    self._note_connection_error("429")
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
                if self.stop.is_set():
                    raise FileError("stopped") from e
                self._note_connection_error("reset", str(e))
                action = ("retry", str(e))
            finally:
                if response is not None:
                    self._unregister_response(response)
                    try:
                        response.close()
                    except Exception:
                        pass
                if slot:
                    self.sem.release()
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
            self._sleep_backoff(attempt, action[1] if action else "probe failed", cdn_url)
            if self.stop.is_set():
                raise FileError("stopped")

    def _read_block_size(self) -> int:
        bps = self.engine.limiter.bps
        if bps <= 0:
            return READ_BLOCK
        return max(256, min(READ_BLOCK, int(bps / 4)))

    @staticmethod
    def _write_at(fh, pos: int, block: bytes) -> None:
        """Write a complete block at an offset on this worker's own handle."""
        fh.seek(pos)
        view = memoryview(block)
        while view:
            written = fh.write(view)
            # ``None`` is used by some file-like/non-blocking writers to mean
            # that no bytes were written.  It is not a successful partial
            # write: the caller advances its offset by the whole block after
            # this helper returns, so silently returning would mark unwritten
            # bytes as downloaded.
            if not written:
                raise OSError("short write while downloading chunk")
            if written > len(view):
                raise OSError("invalid write length while downloading chunk")
            view = view[written:]

    def _chunk_worker(self, chunks, idx, fh, errors, range_ok) -> None:
        try:
            while True:
                if self.stop.is_set() or errors or (
                        self._range_ignored is not None and self._range_ignored.is_set()):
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
        except RangeIgnored:
            if self._range_ignored is not None:
                self._range_ignored.set()
            return
        except FileError as e:
            if not self.stop.is_set() and not (
                    self._range_ignored is not None and self._range_ignored.is_set()):
                errors.append(str(e))
        except Exception as e:
            if not self.stop.is_set() and not (
                    self._range_ignored is not None and self._range_ignored.is_set()):
                errors.append(f"{type(e).__name__}: {e}")

    def _download_chunk(self, c, fh, errors, range_ok) -> None:
        start, end = c[0], c[1]
        pos = start + c[2]
        attempt = 0
        resolve_failures = 0
        while pos <= end:
            if self.stop.is_set() or errors or (
                    self._range_ignored is not None and self._range_ignored.is_set()):
                return
            request_url = self._cdn_url
            session = self.auth if self._cdn_same_host else self.plain
            headers = {"Accept-Encoding": "identity"}
            if range_ok:
                headers["Range"] = f"bytes={pos}-{end}"
            response = None
            slot = False
            file_sem = self._file_sem
            file_slot = False
            action = None
            try:
                if file_sem is not None:
                    file_sem.acquire(self.stop)
                    file_slot = True
                self._acquire_slot()
                slot = True
                response = session.get(request_url, headers=headers, stream=True,
                                       timeout=REQUEST_TIMEOUT)
                self._register_response(response)
                if self.stop.is_set():
                    return
                status = response.status_code
                if status == 429:
                    self._note_connection_error("429")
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
                    if self._range_ignored is not None:
                        self._range_ignored.set()
                    raise RangeIgnored("server ignored Range request")
                else:
                    if status == 206:
                        cr = response.headers.get("Content-Range", "")
                        m = re.match(r"bytes\s+(\d+)-", cr, re.IGNORECASE)
                        if m and int(m.group(1)) != pos:
                            raise IOError("unexpected Content-Range")
                    iterator = response.iter_content(self._read_block_size())
                    while True:
                        if self.stop.is_set() or errors or (
                                self._range_ignored is not None and self._range_ignored.is_set()):
                            return
                        try:
                            block = next(iterator)
                        except StopIteration:
                            break
                        if not block:
                            continue
                        # Keep both slots for the lifetime of this streaming
                        # response.  Retry/backoff sleeps happen only after the
                        # finally block has released them.
                        if self.stop.is_set() or errors or (
                                self._range_ignored is not None and self._range_ignored.is_set()):
                            return
                        n = len(block)
                        if pos + n > end + 1:
                            n = end + 1 - pos
                            block = block[:n]
                        if n <= 0:
                            continue
                        if not self.engine.limiter.acquire(n, self.stop):
                            return
                        if self.stop.is_set() or errors or (
                                self._range_ignored is not None and self._range_ignored.is_set()):
                            return
                        # Production workers each own ``fh``; no seek/write
                        # lock is needed (and fsync never waits on this path).
                        self._write_at(fh, pos, block)
                        pos += n
                        with self._lock:
                            c[2] = pos - start
                            self.spec.done_bytes = min(
                                self.spec.done_bytes + n, self.spec.size)
                        self.task.add_bytes(n)
                        self._maybe_save_state()
                    if pos > end:
                        action = ("done", None)
                    else:
                        action = ("retry", "connection closed early")
            except FileError:
                if self.stop.is_set():
                    return
                raise
            except Exception as e:
                if self.stop.is_set() or errors or (
                        self._range_ignored is not None and self._range_ignored.is_set()):
                    return
                reason = str(e)
                self._note_connection_error("reset", reason)
                action = ("retry", reason)
            finally:
                if response is not None:
                    self._unregister_response(response)
                    try:
                        response.close()
                    except Exception:
                        pass
                if slot:
                    self.sem.release()
                if file_slot:
                    file_sem.release()

            if self.stop.is_set() or errors or (
                    self._range_ignored is not None and self._range_ignored.is_set()):
                return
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
            self._sleep_backoff(attempt, action[1], request_url)
            if self.stop.is_set():
                return

    def _maybe_save_state(self, force: bool = False) -> None:
        if not force and time.time() - self._last_state_save < STATE_SAVE_INTERVAL:
            return
        self._last_state_save = time.time()
        with self._lock:
            chunks = [list(c) for c in (self.spec.chunks or [])]
        state = {"v": 2, "size": self.spec.size, "etag": self._etag,
                 "chunk_size": self._chunk_size, "chunks": chunks}
        try:
            # A chunk counter is advanced only after its write completes.  If
            # another worker writes after this snapshot, the JSON can only be
            # behind that write (safe), never ahead of it.  Therefore fsync can
            # run without holding the disk write lock and stalling other workers.
            with self._state_lock:
                if self._fh is not None:
                    fsutil.fsync_file(self._fh)
                fsutil.atomic_write_json(self._state_path(), state)
        except Exception as e:
            self.engine._log("Could not save resume state: %s" % e,
                             level="warning", path=self.spec.path)

    def _save_state(self, state_path: str, state: dict, force: bool = False) -> None:
        try:
            with self._state_lock:
                fsutil.atomic_write_json(state_path, state)
            self._last_state_save = time.time()
        except Exception as e:
            self.engine._log("Could not save resume state: %s" % e)
