# -*- coding: utf-8 -*-
"""
Task / FileSpec data model + queue persistence.

Fixes:
  #3  done_bytes is restored from chunk state after restart
  #4  the REAL task state (Paused/Failed/Completed) and done bytes are
      persisted; nothing silently auto-starts on launch
  #24 folder template ({owner}/{repo} default) + revision suffix for
      non-main revisions
  #25 all temp files live in ONE hidden folder <dest>/.hfd_tmp
"""

from __future__ import annotations

import os
import threading
import time
import uuid

from . import fsutil

STATES = ("Waiting", "Running", "Pausing", "Paused", "Conflict",
          "SpaceError", "Failed", "Completed")


class FileSpec:
    __slots__ = ("path", "size", "sha256", "state", "done_bytes", "error",
                 "decided", "chunks", "verify_state", "verify_done",
                 "verify_error")

    def __init__(self, path: str, size: int, sha256: str = "",
                 state: str = "pending", done_bytes: int = 0, error: str = "",
                 decided: str = "", chunks=None, verify_state: str = "not_requested",
                 verify_done: int = 0, verify_error: str = ""):
        self.path = path
        self.size = int(size)
        self.sha256 = sha256 or ""
        self.state = state            # pending|downloading|completed|failed|skipped
        self.done_bytes = int(done_bytes)
        self.error = error
        self.decided = decided        # conflict decision: ""|overwrite|rename_old|skip
        self.chunks = chunks or []    # [[start, end, done_bytes], ...]
        # Download and checksum progress are independent: a complete file can
        # still be waiting for or actively undergoing SHA256 verification.
        self.verify_state = verify_state
        self.verify_done = int(verify_done)
        self.verify_error = verify_error or ""

    def to_dict(self) -> dict:
        return {"path": self.path, "size": self.size, "sha256": self.sha256,
                "state": self.state, "done": self.done_bytes,
                "error": self.error, "decided": self.decided,
                "verify_state": self.verify_state,
                "verify_done": self.verify_done,
                "verify_error": self.verify_error}

    @staticmethod
    def from_dict(d: dict) -> "FileSpec":
        return FileSpec(path=d.get("path", ""), size=int(d.get("size") or 0),
                        sha256=d.get("sha256", "") or "",
                        state=d.get("state", "pending"),
                        done_bytes=int(d.get("done") or 0),
                        error=d.get("error", "") or "",
                        decided=d.get("decided", "") or "",
                        verify_state=d.get("verify_state", "not_requested") or "not_requested",
                        verify_done=int(d.get("verify_done") or 0),
                        verify_error=d.get("verify_error", "") or "")

    @property
    def progress(self) -> float:
        if self.size <= 0:
            return 100.0 if self.state == "completed" else 0.0
        return min(100.0, self.done_bytes / self.size * 100.0)

    @property
    def verify_progress(self) -> float:
        if self.verify_state == "verified":
            return 100.0
        if self.size <= 0:
            return 0.0
        return min(100.0, max(0.0, self.verify_done / self.size * 100.0))


class Task:
    def __init__(self, repo_id: str, repo_type: str = "model",
                 revision: str = "main", files=None, dest_root: str = "",
                 folder_template: str = "{owner}/{repo}", task_id: str = "",
                 added_at: str = "", state: str = "Waiting", error: str = "",
                 note: str = ""):
        self.id = task_id or uuid.uuid4().hex[:12]
        self.repo_id = repo_id
        self.repo_type = repo_type or "model"
        self.revision = revision or "main"
        self.owner, self.name = (repo_id.split("/", 1)
                                 if "/" in repo_id else (repo_id, repo_id))
        self.files: list = files or []
        self.dest_root = dest_root
        self.folder_template = folder_template or "{owner}/{repo}"
        self.added_at = added_at or time.strftime("%Y-%m-%d %H:%M")
        self.state = state if state in STATES else "Waiting"
        self.error = error
        self.note = note
        self.target_run = False       # user intent: keep running across restarts
        # runtime
        self.speed = 0.0
        self.eta = 0                  # seconds, 0 = unknown
        self.stop = threading.Event()
        self.decisions_all = ""       # conflict decision applied to all files
        self._conflict_lock = threading.Lock()
        self._conflict_event = threading.Event()
        self._conflict_answer = ""
        self._bytes_lock = threading.Lock()
        self._bytes_delta = 0

    # ------------------------------------------------------------------ paths
    @property
    def dest_dir(self) -> str:
        tpl = self.folder_template or "{owner}/{repo}"
        # A revision may contain slashes (feature/foo).  It is one path
        # component in the destination, not an instruction to create extra
        # directories.  Keep the original revision for the HF API and use a
        # safe, readable form only for the local folder name.
        revision = self.revision.replace("/", "_").replace("\\", "_")
        try:
            sub = tpl.format(owner=self.owner, repo=self.name,
                             revision=revision)
        except (KeyError, ValueError):
            # Old/hand-edited configs should not make queue loading crash.
            sub = "{owner}/{repo}"
            sub = sub.format(owner=self.owner, repo=self.name)
        # non-main revision always gets a suffix to avoid mixing versions (fix #24)
        if self.revision and self.revision != "main" and \
                "{revision}" not in tpl and "@%s" % revision not in sub:
            sub = sub + "@" + fsutil.sanitize_component(revision)
        return os.path.join(self.dest_root, *[
            fsutil.sanitize_component(p) for p in sub.replace("\\", "/").split("/") if p])

    @property
    def tmp_dir(self) -> str:
        """One hidden temp folder per model (same drive -> no extra writes, fix #25)."""
        return os.path.join(self.dest_dir, ".hfd_tmp")

    # ----------------------------------------------------------------- totals
    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def done_bytes(self) -> int:
        return sum(f.done_bytes for f in self.files)

    @property
    def remaining_bytes(self) -> int:
        return sum(max(0, f.size - f.done_bytes)
                   for f in self.files
                   if f.state not in ("completed", "skipped"))

    @property
    def progress(self) -> float:
        total = self.total_size
        if total <= 0:
            return 100.0 if self.state == "Completed" else 0.0
        return min(100.0, self.done_bytes / total * 100.0)

    def add_bytes(self, n: int) -> None:
        with self._bytes_lock:
            self._bytes_delta += n

    def take_bytes_delta(self) -> int:
        with self._bytes_lock:
            d = self._bytes_delta
            self._bytes_delta = 0
            return d

    # ------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {
            "v": 2,
            "id": self.id,
            "repo_id": self.repo_id,
            "repo_type": self.repo_type,
            "revision": self.revision,
            "folder_template": self.folder_template,
            "dest_root": self.dest_root,
            "added_at": self.added_at,
            "state": self.state,
            "error": self.error,
            "note": self.note,
            "target_run": self.target_run,
            "files": [f.to_dict() for f in self.files],
        }

    @staticmethod
    def from_dict(d: dict) -> "Task":
        files = [FileSpec.from_dict(x) for x in d.get("files", [])]
        t = Task(repo_id=d.get("repo_id", ""),
                 repo_type=d.get("repo_type", "model"),
                 revision=d.get("revision", "main"),
                 files=files,
                 dest_root=d.get("dest_root", ""),
                 folder_template=d.get("folder_template", "{owner}/{repo}"),
                 task_id=d.get("id", ""),
                 added_at=d.get("added_at", ""),
                 state=d.get("state", "Waiting"),
                 error=d.get("error", ""),
                 note=d.get("note", ""))
        t.target_run = bool(d.get("target_run", False))
        return t

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "repo_id": self.repo_id,
            "repo_type": self.repo_type,
            "revision": self.revision,
            "state": self.state,
            "error": self.error,
            "note": self.note,
            "progress": self.progress,
            "speed": self.speed,
            "eta": self.eta,
            "done": self.done_bytes,
            "total": self.total_size,
            "nfiles": len(self.files),
            "files": [[f.path, f.size, f.done_bytes, f.state, round(f.progress, 1)]
                      for f in self.files],
            # Preserve the legacy files array for external callers and add
            # structured checksum state for live queue-row updates.
            "file_verify": [{
                "path": f.path, "size": f.size, "state": f.verify_state,
                "done": f.verify_done, "progress": round(f.verify_progress, 1),
                "error": f.verify_error,
            } for f in self.files],
        }


# ------------------------------------------------------------- queue persistence

def save_queue(tasks: list, path: str) -> None:
    try:
        fsutil.atomic_write_json(path, {"v": 2,
                                        "tasks": [t.to_dict() for t in tasks]})
    except Exception:
        pass


def load_queue(path: str, auto_start: bool) -> list:
    """Load tasks; restore per-file progress and states (fixes #3, #4)."""
    from . import tasks as _t
    data = fsutil.read_json(path) or {}
    out = []
    for d in data.get("tasks", []):
        try:
            t = _t.Task.from_dict(d)
        except Exception:
            continue
        # whatever was running when the app closed must NOT silently restart
        if t.state in ("Running", "Pausing", "Conflict"):
            t.state = "Paused"
            t.target_run = False
        if t.state == "Waiting" and not auto_start:
            # fix #4: nothing auto-starts unless the user asked for it
            t.state = "Paused"
            t.target_run = False
        if t.state == "Completed":
            for f in t.files:
                if f.state != "completed":
                    f.state = "completed"
                    f.done_bytes = f.size
        # A hash cannot be resumed from its previous byte offset after a
        # process restart.  Keep the saved state honest until Engine.load_queue
        # requeues it against the complete destination file.
        for f in t.files:
            if f.state == "completed" and f.verify_state in ("pending", "verifying"):
                f.verify_state = "pending"
                f.verify_done = 0
                f.verify_error = ""
        out.append(t)
    return out
