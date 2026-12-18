# -*- coding: utf-8 -*-
"""
HFD v2 download engine.

Design (per the review):
  #2  default requests behaviour: Authorization is dropped when redirected to
      another host. Token only goes to the resolve endpoint, NEVER to CDNs.
      Separate auth/plain sessions so chunk requests carry no token at all.
  #5  existing-file conflicts are never silently deleted: overwrite /
      keep-both (.old) / skip, with an optional per-file dialog ("ask").
  #6  every repo path goes through safe_join (no .. / absolute / reserved).
  #7  the final CDN URL is resolved ONCE per file (allow_redirects=False) and
      reused for every chunk; on 403 (expired signature) it is re-resolved.
      Chunk size configurable (default 32 MiB).
  #8  network errors retry forever with backoff (survives long outages);
      429 honours Retry-After.
  #9  a global connection semaphore caps total connections; several files
      download at once (parallel_files) and chunks flow across files.
  #10 free disk space is checked BEFORE starting (needed minus already-done).
  #12 temp file is sparse on Windows; fsync before the final rename.
  #13 Pausing state: pressing Start while threads are stopping is remembered
      (target_run) and the task restarts automatically.
  #25 all temp/state files live in <dest>/.hfd_tmp (same drive as output).
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime

import requests

from . import fsutil
from .tasks import FileSpec, Task

READ_BLOCK = 1024 * 1024
USER_AGENT = "HFD-Downloader/2.0 (parallel-resumable; +https://huggingface.co)"
LINK_FILE_NAME = "huggingface-link.txt"   # source link file inside each model folder
MB = 1024 * 1024


class FileError(Exception):
    """Fatal per-file error (no more retries)."""


class RateLimiter:
    """Token-bucket speed limiter (professional feature #3)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._bps = 0.0
        self._tokens = 0.0
        self._t = time.monotonic()

    def set_bps(self, bps: float) -> None:
        with self._lock:
            self._bps = max(0.0, bps)
            self._t = time.monotonic()

    def acquire(self, n: int) -> None:
        with self._lock:
            if self._bps <= 0:
                return
            now = time.monotonic()
            self._tokens = min(self._tokens + (now - self._t) * self._bps,
                               self._bps)
            self._t = now
            deficit = n - self._tokens
            self._tokens = max(0.0, self._tokens - n)
        if deficit > 0:
            time.sleep(min(deficit / self._bps, 30.0))


def in_schedule_window(cfg: dict) -> bool:
    """True when downloading is allowed (schedule off -> always)."""
    if not cfg.get("schedule_enabled"):
        return True

    def parse(s: str):
        m = re.match(r"^(\d{1,2}):(\d{2})$", str(s).strip())
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    now = time.localtime()
    cur = now.tm_hour * 60 + now.tm_min
    f = parse(cfg.get("schedule_from", "23:00"))
    t = parse(cfg.get("schedule_to", "07:00"))
    fmin, tmin = f[0] * 60 + f[1], t[0] * 60 + t[1]
    if fmin == tmin:
        return True
    if fmin < tmin:
        return fmin <= cur < tmin
    return cur >= fmin or cur < tmin      # window crosses midnight


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class Engine:
    def __init__(self, get_cfg, events: dict, tasks_path: str):
        self.get_cfg = get_cfg
        self.events = events or {}
        self.tasks_path = tasks_path
        self.lock = threading.RLock()
        self.tasks: list = []
        self._runners: dict = {}          # task_id -> TaskRunner
        self._file_busy: set = set()
        self._busy_lock = threading.Lock()
        self.limiter = RateLimiter()
        self._closing = False
        self._had_running = False

        self._verify_q: "queue.Queue" = queue.Queue()
        self._verify_stop = threading.Event()
        for _ in range(2):
            threading.Thread(target=self._verify_worker, daemon=True).start()

        threading.Thread(target=self._scheduler, daemon=True).start()
        threading.Thread(target=self._meter, daemon=True).start()

    # ------------------------------------------------------------- plumbing
    def _log(self, msg: str) -> None:
        cb = self.events.get("log")
        if cb:
            cb(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def _emit_queue(self) -> None:
        cb = self.events.get("queue_changed")
        if cb:
            cb()

    def _emit_progress(self, tasks: list) -> None:
        cb = self.events.get("progress")
        if cb:
            cb([t.snapshot() for t in tasks])

    def new_client(self):
        cfg = self.get_cfg()
        from .hfapi import HfClient
        return HfClient(token=cfg.get("token", ""), endpoint=cfg.get("hf_endpoint", ""))

    def new_sessions(self) -> tuple:
        """(auth_session, plain_session). fix #2: token never leaves these two
        places — the resolve request only, and it is stripped on any redirect
        (default requests behaviour)."""
        cfg = self.get_cfg()
        auth = requests.Session()
        plain = requests.Session()
        for s in (auth, plain):
            s.headers["User-Agent"] = USER_AGENT
            proxy = (cfg.get("proxy") or "").strip()
            if proxy:
                s.proxies = {"http": proxy, "https": proxy}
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
        """Canonical URL of the repo a model was downloaded from."""
        cfg = self.get_cfg()
        base = (cfg.get("hf_endpoint") or "https://huggingface.co").strip().rstrip("/")
        seg = "datasets/" if task.repo_type == "dataset" else ""
        url = f"{base}/{seg}{task.repo_id}"
        if task.revision and task.revision != "main":
            url += f"/tree/{task.revision}"
        return url

    def ensure_link_file(self, task: Task, force: bool = False) -> str | None:
        """Write <dest_dir>/huggingface-link.txt containing the repo URL.

        Called when a task starts (if the setting is on) and from the
        queue's context menu (force=True) to rebuild it for older folders.
        Returns the written path or None.
        """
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
        self._emit_queue()
        self.save_queue()

    # ----------------------------------------------------------- public API
    def add_task(self, task: Task) -> None:
        with self.lock:
            self.tasks.append(task)
        self._log("Queued %s: %d file(s), %.2f GB"
                  % (task.repo_id, len(task.files), task.total_size / (1024 ** 3)))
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
        if not task:
            return
        task.stop.set()
        task.target_run = False
        # release a conflict dialog that may still be waiting (fix #5)
        task._conflict_answer = "skip"
        task._conflict_event.set()
        runner = self._runners.get(task.id)
        if runner and runner.is_alive():
            runner.join(timeout=30)
        self._runners.pop(task.id, None)
        if delete_incomplete:
            try:
                import shutil
                shutil.rmtree(task.tmp_dir, ignore_errors=True)
                self._log("Removed incomplete files of %s" % task.repo_id)
            except Exception:
                pass
        self.save_queue()
        self._emit_queue()

    def start_task(self, task_id: str) -> None:
        with self.lock:
            t = self._find(task_id)
            if not t:
                return
            t.target_run = True
            t.note = ""
            if t.state in ("Paused", "Failed", "SpaceError", "Waiting", "Conflict"):
                t.state = "Waiting"
                t.error = ""
                t.stop.clear()          # clear a previous pause signal
                for f in t.files:
                    if f.state == "failed":
                        f.state = "pending"
                        f.error = ""
            # fix #13: if still Pausing, target_run=True makes the runner requeue
        self.save_queue()

    def pause_task(self, task_id: str, user: bool = True) -> None:
        with self.lock:
            t = self._find(task_id)
            if not t:
                return
            if t.state in ("Waiting",):
                t.state = "Paused"
                t.target_run = False
                self._log("Paused %s (was waiting)" % t.repo_id)
            elif t.state in ("Running",):
                t.state = "Pausing"          # fix #13
                t.stop.set()                 # signal workers to stop
                if user:
                    t.target_run = False
                self._log("Pausing %s ..." % t.repo_id)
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
        """fix #5: decide what to do with an existing file. Returns
        'overwrite' | 'rename_old' | 'skip'."""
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
        task._conflict_answer = ""
        task._conflict_event.clear()
        cb(task.id, spec.path, local_size, spec.size)
        task._conflict_event.wait()
        return task._conflict_answer or "rename_old"

    def check_updates(self, task: Task, client) -> dict:
        """Compare stored files with the remote repo (professional feature #8)."""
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
        self._closing = True
        with self.lock:
            tasks = list(self.tasks)
        for t in tasks:
            if t.state in ("Running", "Pausing", "Waiting"):
                t.stop.set()
        for r in list(self._runners.values()):
            r.join(timeout=10)
        self._verify_stop.set()
        self.save_queue()

    def _find(self, task_id: str) -> Task:
        for t in self.tasks:
            if t.id == task_id:
                return t
        return None

    # ------------------------------------------------------------- scheduler
    def _scheduler(self) -> None:
        while not self._closing:
            try:
                cfg = self.get_cfg()
                max_par = max(1, int(cfg.get("max_parallel_tasks", 2) or 2))
                window = in_schedule_window(cfg)
                with self.lock:
                    running = [t for t in self.tasks if t.state in ("Running", "Pausing")]
                    # restart tasks paused by the schedule window when it opens
                    if window:
                        for t in self.tasks:
                            if t.state == "Paused" and t.target_run and \
                                    t.note == "outside_schedule":
                                t.state = "Waiting"
                                t.note = ""
                    if not window:
                        for t in self.tasks:
                            if t.state == "Waiting" and t.target_run:
                                t.note = "outside_schedule"
                        # schedule pauses running tasks too (download only at
                        # night when a window is configured)
                        for t in list(self.tasks):
                            if t.state == "Running":
                                t.note = "outside_schedule"
                                t.stop.set()
                    candidates = [t for t in self.tasks
                                  if t.state == "Waiting"
                                  and len(running) < max_par]
                for t in candidates:
                    runner = TaskRunner(self, t)
                    with self.lock:
                        self._runners[t.id] = runner
                    t.state = "Running"      # reserve the slot immediately
                    runner.start()
                    with self.lock:
                        running.append(t)
                    if len(running) >= max_par:
                        break
            except Exception:
                pass
            time.sleep(0.6)

    # ----------------------------------------------------------------- meter
    def _meter(self) -> None:
        last = time.monotonic()
        while not self._closing:
            time.sleep(0.5)
            now = time.monotonic()
            dt = max(0.1, now - last)
            last = now
            with self.lock:
                tasks = [t for t in self.tasks
                         if t.state in ("Running", "Pausing")]
                changed = []
                total_speed = 0.0
                any_running = False
                for t in tasks:
                    delta = t.take_bytes_delta()
                    inst = delta / dt
                    # smoothed speed (professional feature #9)
                    t.speed = inst if t.speed == 0 else \
                        0.35 * inst + 0.65 * t.speed
                    if delta == 0 and t.state == "Running":
                        t.speed = 0.5 * t.speed
                    rem = t.remaining_bytes
                    t.eta = rem / t.speed if (t.speed > 1 and rem > 0) else 0
                    total_speed += t.speed if t.state == "Running" else 0
                    if t.state in ("Running", "Pausing"):
                        any_running = True
                    changed.append(t)
                if any_running:
                    self._had_running = True
                elif self._had_running:
                    self._had_running = False
                    cb = self.events.get("finished_all")
                    if cb:
                        cb()
            if changed:
                self._emit_progress(changed)

    # --------------------------------------------------------- sha verification
    def enqueue_verify(self, task: Task, spec: FileSpec, final_path: str) -> None:
        if not self.get_cfg().get("verify_sha256", True) or not spec.sha256:
            return
        self._verify_q.put((task, spec, final_path))

    def _verify_worker(self) -> None:
        import hashlib
        while not self._verify_stop.is_set():
            try:
                task, spec, path = self._verify_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if self._closing or self.tasks and task not in self.tasks:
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
                    spec.state = "failed"
                    spec.error = "sha256 checksum mismatch"
                    self._log("CORRUPT %s: sha256 mismatch — retry the task "
                              "with overwrite to fix" % spec.path)
                    self._emit_queue()
                else:
                    self._log("Verified OK: %s" % os.path.basename(spec.path))
            except Exception:
                continue


# ---------------------------------------------------------------------------
# Task runner (one per running task)
# ---------------------------------------------------------------------------

class TaskRunner(threading.Thread):
    def __init__(self, engine: Engine, task: Task):
        super().__init__(daemon=True, name="runner-" + task.id)
        self.engine = engine
        self.task = task

    def run(self) -> None:
        eng, task = self.engine, self.task
        cfg = eng.get_cfg()
        task.state = "Running"
        eng._emit_queue()

        try:
            fsutil.fmakedirs(task.dest_dir)
            fsutil.fmakedirs(task.tmp_dir)
        except Exception as e:
            task.state = "Failed"
            task.error = f"cannot create destination folder: {e}"
            eng._log(task.error)
            eng._emit_queue()
            return

        # source link file: <model folder>/huggingface-link.txt
        link_path = eng.ensure_link_file(task)
        if link_path:
            eng._log("Link file: %s" % link_path)

        # fix #10: real space check before starting
        need = task.remaining_bytes + int(cfg.get("reserve_mb", 1024)) * MB
        free = fsutil.disk_free_bytes(task.dest_root)
        if 0 < free < need:
            task.state = "SpaceError"
            task.error = ("Insufficient disk space: need %.1f GB, free %.1f GB"
                          % (need / (1024 ** 3), free / (1024 ** 3)))
            eng._log("%s -> %s" % (task.repo_id, task.error))
            task.target_run = False
            eng.save_queue()
            eng._emit_queue()
            return

        sem = threading.BoundedSemaphore(max(1, int(cfg.get("max_connections", 12))))
        parallel_files = max(1, int(cfg.get("parallel_files", 3)))
        pending = [f for f in task.files
                   if f.state not in ("completed", "skipped")]
        eng._log("Starting %s: %d file(s), %.2f GB remaining"
                 % (task.repo_id, len(pending), task.remaining_bytes / (1024 ** 3)))

        failed: list = []
        paused = False
        auth, plain = eng.new_sessions()
        try:
            with ThreadPoolExecutor(max_workers=parallel_files) as pool:
                futures = {}
                for spec in pending:
                    if task.stop.is_set():
                        paused = True
                        break
                    if not self._alive():
                        return
                    job = FileJob(eng, task, spec, auth, plain, sem)
                    fut = pool.submit(job.run)
                    futures[fut] = spec
                for fut, spec in futures.items():
                    try:
                        result = fut.result()
                        if result == "failed":
                            failed.append(spec.error or spec.path)
                    except FileError as e:
                        failed.append(str(e))
                    except Exception as e:
                        failed.append(f"{type(e).__name__}: {e}")
        finally:
            try:
                eng.save_queue()
            except Exception:
                pass

        if task.stop.is_set() or paused:
            # why did we stop?  target_run=True + outside window -> schedule
            # pause (auto-resume later); target_run=True + inside window ->
            # the user pressed Start while we were still Pausing (fix #13);
            # otherwise it is a real user pause.
            if task.target_run and not in_schedule_window(cfg):
                task.state = "Paused"
                task.note = "outside_schedule"
            elif task.target_run:
                task.state = "Waiting"
            else:
                task.state = "Paused"
            for f in task.files:
                if f.state == "downloading":
                    f.state = "pending"
        elif failed:
            task.state = "Failed"
            task.error = failed[0][:300]
            eng._log("FAILED %s: %s" % (task.repo_id, task.error))
        else:
            task.state = "Completed"
            eng._log("Completed %s (%d files)"
                     % (task.repo_id, len(task.files)))
        task.speed = 0.0
        task.eta = 0
        eng.save_queue()
        eng._emit_queue()
        eng._runners.pop(task.id, None)

    def _alive(self) -> bool:
        with self.engine.lock:
            return self.task in self.engine.tasks and not self.engine._closing


# ---------------------------------------------------------------------------
# File job (one file of a task)
# ---------------------------------------------------------------------------

class FileJob:
    def __init__(self, engine: Engine, task: Task, spec: FileSpec,
                 auth: requests.Session, plain: requests.Session,
                 sem: threading.BoundedSemaphore):
        self.engine = engine
        self.task = task
        self.spec = spec
        self.auth = auth
        self.plain = plain
        self.sem = sem
        self.stop = task.stop
        self._lock = threading.Lock()          # spec.chunks / done_bytes guard
        self._wlock = threading.Lock()         # file write guard
        self._last_state_save = 0.0
        self._cdn_url = ""
        self._etag = ""

    # ------------------------------------------------------------------ paths
    def _hash_name(self) -> str:
        import hashlib
        return hashlib.sha1(self.spec.path.encode("utf-8")).hexdigest()[:16]

    def _part_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".part")

    def _state_path(self) -> str:
        return os.path.join(self.task.tmp_dir, self._hash_name() + ".json")

    # ------------------------------------------------------------------ resolve
    def _resolve_url(self) -> str:
        client = self.engine.new_client()
        return client.resolve_url(self.task.repo_id, self.spec.path,
                                  self.task.repo_type, self.task.revision)

    def _resolve(self) -> tuple:
        """fix #7: GET the resolve endpoint once, allow_redirects=False.
        Returns (cdn_url, etag). Token never reaches the CDN (fix #2)."""
        url = self._resolve_url()
        for attempt in range(8):
            if self.stop.is_set():
                raise FileError("stopped")
            try:
                r = self.auth.get(url, allow_redirects=False, stream=True,
                                  timeout=(15, 60))
                try:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("Location", "")
                        etag = r.headers.get("ETag", "")
                        r.close()
                        if not loc:
                            raise FileError("redirect without Location")
                        from urllib.parse import urljoin
                        return urljoin(url, loc), etag
                    if r.status_code == 200:
                        # endpoint serves the file itself (rare) -> need auth here
                        r.close()
                        return url, r.headers.get("ETag", "")
                    if r.status_code == 429:
                        self._wait_retry_after(r)
                        continue
                    if r.status_code in (401, 403):
                        raise FileError(
                            "HTTP %d — private/gated repo or bad token" % r.status_code)
                    if r.status_code == 404:
                        raise FileError("file not found (404): " + self.spec.path)
                    raise IOError("HTTP %d while resolving" % r.status_code)
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
            except FileError:
                raise
            except Exception as e:          # fix #8: network outage -> wait
                self._sleep_backoff(attempt, str(e))
                attempt += 1
        raise FileError("could not resolve file URL after 8 attempts")

    def _wait_retry_after(self, resp) -> None:
        ra = resp.headers.get("Retry-After", "")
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
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.stop.is_set():
            time.sleep(0.5)

    def _sleep_backoff(self, attempt: int, reason: str) -> None:
        delay = min(60.0, 5.0 * (attempt + 1))
        if attempt % 3 == 0:
            self.engine._log("network error (%s) — retrying in %.0fs "
                             "(attempt %d)" % (reason[:120], delay, attempt + 1))
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline and not self.stop.is_set():
            time.sleep(0.4)

    # --------------------------------------------------------------------- run
    def run(self) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        key = os.path.normpath(self._final_path())
        with eng._busy_lock:
            if key in eng._file_busy:
                return "skipped"
            eng._file_busy.add(key)
        try:
            return self._run_inner()
        finally:
            with eng._busy_lock:
                eng._file_busy.discard(key)

    def _final_path(self) -> str:
        # fix #6: validate + sanitize, result guaranteed inside dest_dir
        return fsutil.safe_join(self.task.dest_dir, self.spec.path)

    def _run_inner(self) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        final = self._final_path()
        part = self._part_path()
        state_path = self._state_path()

        # create the destination subfolder early (file's own directory)
        fsutil.fmakedirs(os.path.dirname(final))

        # ---------------- existing final file (fix #5) ----------------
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
                    eng._log("Could not rename old file: %s" % e)
                    spec.state = "failed"
                    spec.error = "cannot rename existing file"
                    return "failed"
            else:  # overwrite — explicit user decision only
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

    # ------------------------------------------------------------------ chunks
    def _download(self, part: str, state_path: str, final: str) -> str:
        eng, task, spec = self.engine, self.task, self.spec
        cfg = eng.get_cfg()
        chunk_size = max(1, int(cfg.get("chunk_size_mb", 32))) * MB
        if chunk_size < 256 * 1024:            # sane minimum: 256 KiB
            chunk_size = 256 * 1024

        cdn_url, etag = self._resolve()
        self._cdn_url, self._etag = cdn_url, etag

        # probe total size + range support with a 1-byte range (no token here)
        total, range_ok = self._probe(cdn_url)
        if total and spec.size and total != spec.size:
            spec.size = total

        state = fsutil.read_json(state_path) or {}
        if state.get("size") != spec.size or (etag and state.get("etag") and
                                              state["etag"] != etag):
            state = {}
        chunks = state.get("chunks")
        if not chunks or state.get("chunk_size") != chunk_size:
            n = max(1, (spec.size + chunk_size - 1) // chunk_size)
            if spec.size <= chunk_size:
                n = 1
            chunks = [[i * chunk_size, min(spec.size, (i + 1) * chunk_size) - 1, 0]
                      for i in range(n)]
            state = {"v": 2, "size": spec.size, "etag": etag,
                     "chunk_size": chunk_size, "chunks": chunks}
        spec.chunks = chunks
        # fix #3: restore done_bytes from chunk state
        spec.done_bytes = sum(c[2] for c in chunks)
        self._save_state(state_path, state, force=True)

        # sparse temp file (fix #12)
        if not fsutil.fexists(part) or fsutil.fstat_size(part) != spec.size:
            with fsutil.fopen(part, "wb") as f:
                fsutil.make_sparse(f)
                f.truncate(spec.size)
        fh = fsutil.fopen(part, "r+b")

        errors: list = []
        idx = {"i": 0}
        workers = max(1, min(int(cfg.get("chunks_per_file", 4)), len(chunks)))
        threads = []
        try:
            for _ in range(workers):
                t = threading.Thread(
                    target=self._chunk_worker,
                    args=(chunks, idx, fh, errors, range_ok), daemon=True)
                threads.append(t)
                t.start()
            for t in threads:
                t.join()
        finally:
            fsutil.fsync_file(fh)
            try:
                fh.close()
            except Exception:
                pass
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
            # fsync already done above; atomic move (fix #12)
            fsutil.freplace(part, final)
            fsutil.fremove(state_path)
            spec.state = "completed"
            spec.done_bytes = spec.size
            eng.enqueue_verify(task, spec, final)
            return "completed"
        spec.state = "pending"
        return "paused"

    def _probe(self, cdn_url: str) -> tuple:
        for attempt in range(6):
            if self.stop.is_set():
                raise FileError("stopped")
            try:
                r = self.plain.get(cdn_url, headers={"Range": "bytes=0-0"},
                                   stream=True, timeout=(15, 60))
                try:
                    if r.status_code in (401, 403):
                        # signed URL expired/needs re-resolve (fix #7)
                        cdn_url, etag = self._resolve()
                        self._cdn_url, self._etag = cdn_url, etag
                        continue
                    if r.status_code == 429:
                        self._wait_retry_after(r)
                        continue
                    if r.status_code == 206:
                        cr = r.headers.get("Content-Range", "")
                        m = re.search(r"/(\d+)\s*$", cr)
                        return (int(m.group(1)) if m else 0), True
                    if r.status_code == 200:
                        return int(r.headers.get("Content-Length") or 0), False
                    raise IOError("HTTP %d while probing" % r.status_code)
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
            except FileError:
                raise
            except Exception as e:
                self._sleep_backoff(attempt, str(e))
                attempt += 1
        raise FileError("could not probe file size")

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
                c = chunks[ci]
                self._download_chunk(c, fh, errors, range_ok)
        except FileError as e:
            errors.append(str(e))
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")

    def _download_chunk(self, c, fh, errors, range_ok) -> None:
        start, end = c[0], c[1]
        pos = start + c[2]
        attempt = 0
        while pos <= end:
            if self.stop.is_set() or errors:
                return
            # global connection cap across ALL files (fix #9): the slot is
            # held only while streaming, released before any backoff sleep
            self.sem.acquire()
            try:
                headers = {"Range": f"bytes={pos}-{end}"}
                r = self.plain.get(self._cdn_url, headers=headers,
                                   stream=True, timeout=(15, 120))
                try:
                    if r.status_code == 429:
                        self._wait_retry_after(r)
                        continue
                    if r.status_code in (401, 403):
                        # signed URL expired -> resolve again (fix #7)
                        url, etag = self._resolve()
                        self._cdn_url, self._etag = url, etag
                        attempt += 1
                        if attempt > 6:
                            raise FileError("CDN URL keeps failing (401/403)")
                        continue
                    if r.status_code == 200 and pos != 0:
                        raise FileError("server ignored Range request")
                    if r.status_code not in (200, 206):
                        if 500 <= r.status_code < 600 and attempt < 20:
                            raise IOError("HTTP %d" % r.status_code)
                        raise FileError("HTTP %d" % r.status_code)
                    for block in r.iter_content(READ_BLOCK):
                        if self.stop.is_set() or errors:
                            return
                        if not block:
                            continue
                        n = len(block)
                        if pos + n > end + 1:
                            n = end + 1 - pos
                            block = block[:n]
                        with self._wlock:
                            fh.seek(pos)
                            fh.write(block)
                        pos += n
                        self.engine.limiter.acquire(n)
                        with self._lock:
                            c[2] = pos - start
                            self.spec.done_bytes = min(
                                self.spec.done_bytes + n, self.spec.size)
                        self.task.add_bytes(n)
                        self._maybe_save_state()
                    if pos > end:
                        c[2] = end - start + 1
                        self._maybe_save_state(force=True)
                        return
                    raise IOError("connection closed early")
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
            except FileError:
                raise
            except Exception as e:
                # fix #8: network errors retry forever (backoff 5..60s)
                attempt += 1
                self._sleep_backoff(attempt, str(e))
            finally:
                self.sem.release()

    def _maybe_save_state(self, force: bool = False) -> None:
        if not force and time.time() - self._last_state_save < 2.0:
            return
        self._last_state_save = time.time()
        state = {"v": 2, "size": self.spec.size,
                 "etag": self._etag,
                 "chunk_size": (self.spec.chunks[0][1] - self.spec.chunks[0][0] + 1)
                 if self.spec.chunks else 0,
                 "chunks": self.spec.chunks}
        try:
            fsutil.atomic_write_json(self._state_path(), state)
        except Exception:
            pass

    def _save_state(self, state_path: str, state: dict, force: bool = False) -> None:
        try:
            fsutil.atomic_write_json(state_path, state)
            self._last_state_save = time.time()
        except Exception:
            pass
