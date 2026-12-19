# -*- coding: utf-8 -*-
"""
Main window (PySide6, RTL-ready, fix #20):
  * Download tab: multi-line link input (fix #22), model cards, hardware bar,
    file tree with tri-state checkboxes, live selection summary + free disk.
  * Queue tab: queue panel + log, context menu actions.
  * Search tab: in-app model search.
  * Tray icon, notifications, auto-shutdown, language switching.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QDesktopServices, QColor,
                           QTextCharFormat, QTextCursor)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow,
                               QMessageBox, QPlainTextEdit, QPushButton,
                               QSplitter, QStatusBar, QTabWidget, QVBoxLayout,
                               QWidget)

from .. import config, i18n, linkparse, quant, fit, hardware, security
from .. import gguf as gguf_mod
from ..logutil import log_matches as _log_matches
from ..engine import Engine
from ..tasks import FileSpec, Task
from . import theme
from .dialogs import ConflictDialog, SettingsDialog
from .widgets import DownloadFilesView, QueuePanel, SearchPanel

GB = 1024 ** 3
_LEGACY_LOG_RE = re.compile(
    r"^\[(?P<timestamp>\d{2}:\d{2}:\d{2})\]\s*"
    r"(?:\[(?P<level>[A-Za-z]+)\]\s*)?(?P<message>.*)$",
    re.DOTALL)


def _log_message(record: dict) -> str:
    message = str(record.get("message", ""))
    details = []
    for key in ("path", "host", "reason"):
        value = record.get(key)
        if value and str(value) not in message:
            details.append(f"{key}={value}")
    if details:
        message += " | " + " ".join(details)
    return message


class Bridge(QObject):
    sig_log = Signal(str)
    sig_log_record = Signal(object)
    sig_progress = Signal(list)
    sig_queue = Signal()
    sig_conflict = Signal(str, str, int, int)
    sig_finished_all = Signal()
    sig_fetch_repo = Signal(dict)          # one fetched repo result
    sig_fetch_error = Signal(str, str)     # link, error
    sig_fetch_done = Signal()              # batch finished
    sig_search = Signal(list)
    sig_hw = Signal(str)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = config.load()
        i18n.set_language(self.cfg.get("language", "fa"))
        # Token is loaded once, not from keyring/disk on every scheduler or
        # chunk iteration.  It is kept out of self.cfg and config.save().
        self._token_cache = security.load_token()
        self.tray = None
        self._really_exiting = False
        self._shutdown_box = None
        self._shutdown_timer = None
        self._shutdown_remaining = 60
        self._log_records: list = []

        self.bridge = Bridge()
        self.engine = Engine(
            get_cfg=self._live_cfg,
            events={
                "log": self.bridge.sig_log.emit,
                "log_record": self.bridge.sig_log_record.emit,
                "progress": self.bridge.sig_progress.emit,
                "queue_changed": self.bridge.sig_queue.emit,
                "conflict": lambda tid, p, l, r:
                    self.bridge.sig_conflict.emit(tid, p, l, r),
                "finished_all": self.bridge.sig_finished_all.emit,
            },
            tasks_path=config.tasks_path())

        self._fetch_results: dict = {}     # repo_key -> fetch payload
        self._fetching = False
        self._threads: list = []

        self.setWindowTitle(i18n.tr("app_title"))
        self.resize(1080, 720)
        self._build_ui()
        self.tree.set_mmproj_preference(self.cfg.get("mmproj_preference", "F16"))
        self._load_queue_on_start()
        self._wire()
        self._refresh_recent()
        self._update_hw_bar()
        self.retranslate()

        if self.cfg.get("minimize_to_tray", True):
            self._build_tray()

        # apply the configured speed limit
        self._apply_speed_limit()

    # ------------------------------------------------------------ settings
    def _live_cfg(self) -> dict:
        """Return live engine settings with the cached in-memory token."""
        cfg = dict(self.cfg)
        cfg.pop("token", None)
        cfg["token"] = self._token_cache
        return cfg

    def _apply_speed_limit(self):
        mbps = float(self.cfg.get("speed_limit_mbps", 0) or 0)
        self.engine.limiter.set_bps(mbps * 1024 * 1024)

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)

        # header
        head = QHBoxLayout()
        self.lbl_title = QLabel()
        head.addWidget(self.lbl_title)
        head.addStretch(1)
        self.btn_settings = QPushButton()
        head.addWidget(self.btn_settings)
        lay.addLayout(head)

        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)

        # ---------------- download tab ----------------
        dl = QWidget()
        dl_lay = QVBoxLayout(dl)
        dl_lay.setContentsMargins(8, 8, 8, 8)

        self.link_input = QPlainTextEdit()
        self.link_input.setLayoutDirection(Qt.LeftToRight)
        self.link_input.setPlaceholderText(i18n.tr("link_hint"))
        self.link_input.setMaximumHeight(76)
        dl_lay.addWidget(self.link_input)

        row1 = QHBoxLayout()
        self.btn_fetch = QPushButton()
        self.btn_fetch.setObjectName("primary")
        self.btn_clear = QPushButton()
        self.recent = QComboBox()
        self.recent.setLayoutDirection(Qt.LeftToRight)
        self.recent.setMinimumWidth(160)
        row1.addWidget(self.btn_fetch)
        row1.addWidget(self.btn_clear)
        row1.addWidget(self.recent, 1)
        dl_lay.addLayout(row1)

        self.info_bar = QLabel("")
        self.info_bar.setWordWrap(True)
        self.info_bar.setObjectName("muted")
        dl_lay.addWidget(self.info_bar)

        self.hw_bar = QLabel("")
        self.hw_bar.setWordWrap(True)
        dl_lay.addWidget(self.hw_bar)

        self.tree = DownloadFilesView()
        dl_lay.addWidget(self.tree, 1)

        bottom = QHBoxLayout()
        self.chk_auto_mmproj = QCheckBox()
        self.chk_auto_mmproj.setChecked(bool(self.cfg.get("auto_select_mmproj", True)))
        self.lbl_summary = QLabel("")
        self.btn_add = QPushButton()
        self.btn_add.setObjectName("primary")
        bottom.addWidget(self.chk_auto_mmproj)
        bottom.addStretch(1)
        bottom.addWidget(self.lbl_summary)
        bottom.addWidget(self.btn_add)
        dl_lay.addLayout(bottom)
        self.tabs.addTab(dl, "")

        # ---------------- queue tab ----------------
        q = QWidget()
        q_lay = QVBoxLayout(q)
        q_lay.setContentsMargins(8, 8, 8, 8)
        q_row = QHBoxLayout()
        self.btn_start_all = QPushButton()
        self.btn_pause_all = QPushButton()
        self.btn_clear_done = QPushButton()
        q_row.addWidget(self.btn_start_all)
        q_row.addWidget(self.btn_pause_all)
        q_row.addStretch(1)
        q_row.addWidget(self.btn_clear_done)
        q_lay.addLayout(q_row)

        split = QSplitter(Qt.Orientation.Vertical)
        self.queue = QueuePanel()
        log_tools = QHBoxLayout()
        self.log_filter = QLineEdit()
        self.log_filter.setLayoutDirection(Qt.LeftToRight)
        self.log_filter.setPlaceholderText(i18n.tr("log_filter"))
        self.log_filter.setClearButtonEnabled(True)
        self.btn_log_copy = QPushButton(i18n.tr("log_copy"))
        self.btn_log_clear = QPushButton(i18n.tr("log_clear"))
        self.btn_log_save = QPushButton(i18n.tr("log_save"))
        log_tools.addWidget(self.log_filter, 1)
        log_tools.addWidget(self.btn_log_copy)
        log_tools.addWidget(self.btn_log_clear)
        log_tools.addWidget(self.btn_log_save)
        q_lay.addLayout(log_tools)
        self.log = QPlainTextEdit()
        self.log.setLayoutDirection(Qt.LeftToRight)
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setPlaceholderText(i18n.tr("log_hint"))
        split.addWidget(self.queue)
        split.addWidget(self.log)
        split.setSizes([430, 160])
        q_lay.addWidget(split, 1)
        self.tabs.addTab(q, "")

        # ---------------- search tab ----------------
        self.search = SearchPanel()
        self.tabs.addTab(self.search, "")

        # status bar
        sb = QStatusBar()
        self.setStatusBar(sb)
        self.lbl_status = QLabel("")
        sb.addWidget(self.lbl_status, 1)

    def _wire(self):
        self.btn_settings.clicked.connect(self.open_settings)
        self.btn_fetch.clicked.connect(self.on_fetch)
        self.btn_clear.clicked.connect(self.on_clear)
        self.btn_add.clicked.connect(self.on_add_to_queue)
        self.chk_auto_mmproj.toggled.connect(self._auto_mmproj_toggled)
        self.tree.selection_changed.connect(lambda _sel: self._refresh_summary())
        self.btn_start_all.clicked.connect(self._start_all)
        self.btn_pause_all.clicked.connect(self._pause_all)
        self.btn_clear_done.clicked.connect(self.engine.clear_completed)
        self.recent.activated.connect(self._recent_selected)
        self.search.open_repo.connect(self._open_repo_from_search)
        self.search.query.returnPressed.connect(lambda: None)

        self.bridge.sig_log.connect(self._log)
        self.bridge.sig_log_record.connect(self._log_record)
        self.log_filter.textChanged.connect(self._refresh_log_view)
        self.btn_log_copy.clicked.connect(self._copy_log)
        self.btn_log_clear.clicked.connect(self._clear_log)
        self.btn_log_save.clicked.connect(self._save_log)
        self.bridge.sig_progress.connect(self.queue.update_rows)
        self.bridge.sig_progress.connect(lambda _: self._update_status_bar())
        self.bridge.sig_queue.connect(self._queue_changed)
        self.bridge.sig_conflict.connect(self._on_conflict)
        self.bridge.sig_finished_all.connect(self._on_finished_all)
        self.bridge.sig_fetch_repo.connect(self._on_fetch_repo)
        self.bridge.sig_fetch_error.connect(self._on_fetch_error)
        self.bridge.sig_fetch_done.connect(self._on_fetch_done)
        self.bridge.sig_search.connect(self.search.set_results)
        self.bridge.sig_hw.connect(self.hw_bar.setText)

    def _load_queue_on_start(self):
        # fix #4: tasks keep their saved state; nothing auto-starts unless
        # the user enabled "auto-start queue"
        from ..tasks import load_queue
        tasks = load_queue(config.tasks_path(),
                           bool(self.cfg.get("auto_start_queue", False)))
        self.engine.load_queue(tasks)
        if self.cfg.get("auto_start_queue"):
            for t in tasks:
                if t.state == "Waiting":
                    t.target_run = True

    # ------------------------------------------------------------ language
    def retranslate(self):
        self.setWindowTitle(i18n.tr("app_title"))
        self.lbl_title.setText(i18n.tr("app_title"))
        self.btn_settings.setText(i18n.tr("settings"))
        self.tabs.setTabText(0, i18n.tr("tab_download"))
        self.tabs.setTabText(1, i18n.tr("tab_queue"))
        self.tabs.setTabText(2, i18n.tr("tab_search"))
        self.link_input.setPlaceholderText(i18n.tr("link_hint"))
        self.btn_fetch.setText(i18n.tr("fetch"))
        self.btn_clear.setText(i18n.tr("clear"))
        self.btn_add.setText(i18n.tr("add_to_queue"))
        self.chk_auto_mmproj.setText(i18n.tr("auto_mmproj"))
        self.btn_start_all.setText(i18n.tr("start_all"))
        self.btn_pause_all.setText(i18n.tr("pause_all"))
        self.btn_clear_done.setText(i18n.tr("clear_completed"))
        with self.engine.lock:
            queue_tasks = list(self.engine.tasks)
        # Rebuild dynamic queue/file rows, not just the column headers, so
        # states and SHA progress are retranslated after a language change.
        self.queue.rebuild(queue_tasks)
        self.tree.retranslate()
        self.search.retranslate()
        theme.apply_text_direction(self, i18n.language())
        self.info_bar.setToolTip(i18n.tr("link_hint"))
        self._render_info_bar()
        self.log.setPlaceholderText(i18n.tr("log_hint"))
        self.log_filter.setPlaceholderText(i18n.tr("log_filter"))
        self.btn_log_copy.setText(i18n.tr("log_copy"))
        self.btn_log_clear.setText(i18n.tr("log_clear"))
        self.btn_log_save.setText(i18n.tr("log_save"))
        self._update_hw_bar()
        self._refresh_summary()
        self._update_status_bar()

    def open_settings(self):
        # Never pass the live engine cfg (which contains a token) to the
        # settings dialog or config.save().  A blank token is only cleared when
        # the user actually edited the field.
        dlg = SettingsDialog(dict(self.cfg), self)
        if dlg.exec() != SettingsDialog.DialogCode.Accepted:
            return
        try:
            new_cfg = dlg.result_cfg()
            config.validate_or_raise(new_cfg)
        except ValueError as e:
            QMessageBox.warning(self, i18n.tr("settings"), str(e))
            return
        new_cfg.pop("token", None)
        lang_changed = new_cfg.get("language") != self.cfg.get("language")
        self.cfg = new_cfg
        config.save(self.cfg)
        if dlg.token_dirty:
            ok, _backend = security.save_token(dlg.token_edit.text())
            if not ok:
                QMessageBox.warning(self, i18n.tr("settings"),
                                    i18n.tr("token_fail", err="could not save token"))
        self._token_cache = security.load_token()
        self.tree.set_mmproj_preference(self.cfg.get("mmproj_preference", "F16"))
        self._apply_speed_limit()
        if not self.cfg.get("auto_shutdown", False):
            self._cancel_auto_shutdown()
        if lang_changed:
            i18n.set_language(self.cfg.get("language", "fa"))
            theme.apply_theme(QApplication.instance(), i18n.language())
        self.retranslate()
        self._queue_changed()

    # ------------------------------------------------------------- fetch
    def on_fetch(self):
        if self._fetching:
            return
        text = self.link_input.toPlainText()
        parsed, invalid = linkparse.parse_links_multiline(text)
        if not parsed and invalid:
            msg = i18n.tr("fetch_error") + ":\n" + "\n".join(
                f"{ln} — {why}" for ln, why in invalid[:6])
            self.info_bar.setText(msg)
            self.info_bar.setToolTip(i18n.tr("link_hint"))
            return
        if not parsed:
            self.info_bar.setText(i18n.tr("link_hint"))
            return
        self._fetching = True
        self.btn_fetch.setEnabled(False)
        self.btn_fetch.setText(i18n.tr("fetching"))
        if invalid:
            self.info_bar.setText(i18n.tr("invalid_lines") + ":\n" +
                                  "\n".join(f"{ln} — {why}" for ln, why in invalid[:6]))

        def worker():
            for p in parsed:
                try:
                    payload = self._fetch_one(p)
                    if payload:
                        self.bridge.sig_fetch_repo.emit(payload)
                except Exception as e:
                    self.bridge.sig_fetch_error.emit(
                        p["repo_id"], str(e)[:300])
            self.bridge.sig_fetch_done.emit()

        th = threading.Thread(target=worker, daemon=True)
        self._threads.append(th)
        th.start()

    def _fetch_one(self, p: dict) -> dict:
        client = self.engine.new_client()
        files = client.repo_tree(p["repo_id"], p["repo_type"], p["revision"])
        if p["repo_type"] == "dataset":
            try:
                info = client.dataset_info(p["repo_id"], p["revision"])
            except Exception:
                info = {"id": p["repo_id"]}
        else:
            try:
                info = client.model_info(p["repo_id"], p["revision"])
            except Exception:
                info = {"id": p["repo_id"]}
        if p.get("single_file"):
            keep = p["single_file"]
            files = [f for f in files if f["path"] == keep]
            if not files:
                raise ValueError(f"file not found in revision {p['revision']}: {keep}")
        if p.get("folder"):
            folder = p["folder"].strip("/")
            files = [f for f in files if f["path"] == folder or
                     f["path"].startswith(folder + "/")]
            if not files:
                raise ValueError(f"folder not found in revision {p['revision']}: {folder}")

        cfg = self._live_cfg()
        files = linkparse.filter_files(
            files, cfg.get("include_patterns", ""), cfg.get("exclude_patterns", ""))
        if not files:
            raise ValueError("include/exclude filters removed every repo file")
        hw, _ = hardware.detect_with_overrides(cfg)
        unified = any(g.unified for g in hw.gpus)
        fi = fit.FitInput(
            vram_gb=hw.unified_gb if unified else hw.vram_gb,
            ram_free_gb=hw.ram_free_gb,
            ram_total_gb=hw.ram_total_gb, has_gpu=hw.has_gpu,
            unified=unified,
            context_tokens=int(cfg.get("context_length", 8192)),
            kv_per_b=float(cfg.get("kv_per_b", 0.09)),
            ram_reserve_gb=float(cfg.get("ram_reserve_gb", 2)),
            vram_reserve_gb=float(cfg.get("vram_reserve_gb", 0.5)))
        groups = quant.classify_files(files)["groups"]
        # Read only GGUF header/metadata prefixes.  This is best-effort: a
        # mirror or CDN without Range support must not make repo listing fail.
        gguf_mod.attach_gguf_metadata(
            groups, client, p["repo_id"], repo_type=p["repo_type"],
            revision=p["revision"], proxy=cfg.get("proxy", ""))
        groups = fit.annotate_groups(groups, fi, model_name=p["name"])
        return {
            "repo_key": f'{p["repo_type"]}:{p["repo_id"]}@{p["revision"]}',
            "title": p["repo_id"] + ("  •  " + p["revision"]
                                     if p["revision"] != "main" else ""),
            "repo_id": p["repo_id"],
            "repo_type": p["repo_type"],
            "revision": p["revision"],
            "owner": p["owner"],
            "name": p["name"],
            "info": info,
            "groups": groups,
            "quant_hint": p.get("quant_hint", ""),
        }

    def _on_fetch_repo(self, payload: dict):
        key = payload["repo_key"]
        self._fetch_results[key] = payload
        if key in self.tree.repo_items():
            # refresh: remove and re-add
            self.tree.remove_repo(key)
        self.tree.add_repo(key, payload["title"], payload, payload["groups"])
        if payload.get("quant_hint"):
            self.tree.check_quant_group(key, payload["quant_hint"])
        if self.chk_auto_mmproj.isChecked():
            self.tree.auto_pick_mmproj(key)
        self._render_info_bar()

    def _on_fetch_error(self, link: str, err: str):
        cur = self.info_bar.text()
        self.info_bar.setText((cur + "\n" if cur else "") +
                              f"{theme.ltr_isolate(link)}: {theme.ltr_isolate(err)}")

    def _on_fetch_done(self):
        self._fetching = False
        self.btn_fetch.setEnabled(True)
        self.btn_fetch.setText(i18n.tr("fetch"))
        self._refresh_summary()

    def _render_info_bar(self):
        parts = []
        for p in self._fetch_results.values():
            info = p.get("info") or {}
            seg = [f"<b>{theme.ltr_isolate(p['repo_id'])}</b>"]
            if info.get("license"):
                seg.append(f'{i18n.tr("license")}: '
                           f'{theme.ltr_isolate(info["license"])}')
            if info.get("downloads"):
                seg.append(f'{i18n.tr("downloads")}: {info["downloads"]:,}')
            if info.get("gated"):
                seg.append(f'<span style="color:{theme.COLOR_YELLOW}">'
                           f'{i18n.tr("gated")}</span>')
            if info.get("private"):
                seg.append(f'<span style="color:{theme.COLOR_RED}">'
                           f'{i18n.tr("private")}</span>')
            parts.append(" • ".join(seg))
        self.info_bar.setText("<br/>".join(parts))

    def on_clear(self):
        self.link_input.clear()
        self.tree.clear_all()
        self._fetch_results.clear()
        self.info_bar.setText("")
        self._refresh_summary()

    # ------------------------------------------------------------- adding
    def _auto_mmproj_toggled(self, checked: bool):
        self.cfg["auto_select_mmproj"] = checked
        if checked:
            for key in self.tree.repo_items():
                self.tree.auto_pick_mmproj(key)
            self._refresh_summary()

    def _refresh_summary(self):
        n, total = self.tree.selection()
        path = os.path.abspath(self.cfg.get("output_dir", ".") or ".")
        # disk_usage needs an existing directory; walk up to the nearest one
        # instead of reporting 0 B for a not-yet-created output folder.
        while not os.path.exists(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            free = 0
        self.lbl_summary.setText(i18n.tr(
            "selected_summary", n=n,
            size=theme.ltr_isolate(i18n.fmt_size(total)),
            free=theme.ltr_isolate(i18n.fmt_size(free))))

    @staticmethod
    def _queue_file_key(task) -> tuple:
        return (task.repo_type, task.repo_id, task.revision,
                tuple(sorted(f.path for f in task.files)))

    def on_add_to_queue(self):
        sel = self.tree.selected_by_repo()
        if not sel:
            QMessageBox.information(self, i18n.tr("app_title"),
                                    i18n.tr("no_files_selected"))
            return
        for bucket in sel:
            key = bucket["repo_key"]
            payload = self._fetch_results.get(key, {})
            repo_id = payload.get("repo_id") or key
            repo_type = payload.get("repo_type", "model")
            revision = payload.get("revision", "main")
            paths = tuple(sorted(f["path"] for f in bucket["files"]))
            duplicate = any(
                t.repo_type == repo_type and t.repo_id == repo_id and
                t.revision == revision and
                tuple(sorted(f.path for f in t.files)) == paths
                for t in self.engine.tasks)
            # Different quant/file selections in one repo are valid queue
            # entries; only the exact same file set is considered duplicate.
            if duplicate and not self._confirm_duplicate(repo_id):
                continue
            specs = [FileSpec(path=f["path"], size=f["size"],
                              sha256=f.get("sha256", ""))
                     for f in bucket["files"]]
            task = Task(repo_id=repo_id, repo_type=repo_type,
                        revision=revision, files=specs,
                        dest_root=self.cfg.get("output_dir", ""),
                        folder_template=self.cfg.get("folder_template",
                                                     "{owner}/{repo}"))
            self.engine.add_task(task)
            config.add_recent_repo(self.cfg, repo_id)
            config.save(self.cfg)
            self._refresh_recent()
            self.info_bar.setText(i18n.tr(
                "added_to_queue", repo=theme.ltr_isolate(repo_id)))

    def _confirm_duplicate(self, repo_id: str) -> bool:
        ret = QMessageBox.question(
            self, i18n.tr("dup_title"),
            i18n.tr("dup_text", repo=repo_id),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return ret == QMessageBox.StandardButton.Yes

    def _recent_selected(self, idx: int):
        rid = self.recent.itemData(idx)
        if rid:
            cur = self.link_input.toPlainText().strip()
            self.link_input.setPlainText(
                (cur + "\n" if cur else "") + rid)

    def _refresh_recent(self):
        self.recent.clear()
        for rid in self.cfg.get("recent_repos", []):
            self.recent.addItem(theme.ltr_isolate(rid), rid)

    # ------------------------------------------------------------- queue
    def _queue_changed(self):
        with self.engine.lock:
            tasks = list(self.engine.tasks)
        if self._shutdown_timer is not None and (
                not tasks or any(t.state != "Completed" for t in tasks)):
            self._cancel_auto_shutdown()
        self.queue.rebuild(tasks)
        self._update_status_bar()

    def _start_all(self):
        for t in list(self.engine.tasks):
            self.engine.start_task(t.id)

    def _pause_all(self):
        for t in list(self.engine.tasks):
            if t.state in ("Running", "Pausing", "Waiting"):
                self.engine.pause_task(t.id)

    def on_queue_action(self, key: str, tid: str):
        if not tid:
            return
        if key == "start":
            self.engine.start_task(tid)
        elif key == "pause":
            self.engine.pause_task(tid)
        elif key == "retry":
            self.engine.retry_failed_files(tid)
        elif key == "move_up":
            self.engine.move_task(tid, -1)
        elif key == "move_down":
            self.engine.move_task(tid, +1)
        elif key == "remove":
            self.engine.remove_task(tid, delete_incomplete=False)
        elif key == "remove_incomplete":
            self.engine.remove_task(tid, delete_incomplete=True)
        elif key == "open_folder":
            t = self.engine._find(tid)
            if t:
                os.makedirs(t.dest_dir, exist_ok=True)
                QDesktopServices.openUrl(QUrl.fromLocalFile(t.dest_dir))
        elif key == "rebuild_link":
            t = self.engine._find(tid)
            if t:
                p = self.engine.ensure_link_file(t, force=True)
                if p:
                    self._log(f"Link file written: {p}")
                else:
                    self._log(f"Could not write the link file for {t.repo_id}")
        elif key == "check_updates":
            self._check_updates(tid)

    def _check_updates(self, tid: str):
        t = self.engine._find(tid)
        if not t:
            return

        def worker():
            try:
                res = self.engine.check_updates(t, self.engine.new_client())
                total = len(res["changed"]) + len(res["added"]) + len(res["removed"])
                msg = i18n.tr("update_result",
                              changed=len(res["changed"]),
                              added=len(res["added"]),
                              removed=len(res["removed"])) \
                    if total else i18n.tr("no_changes")
                if res["changed"]:
                    msg += "\n" + "\n".join(res["changed"][:10])
                self.bridge.sig_log.emit(msg)
                self.bridge.sig_queue.emit()
            except Exception as e:
                self.bridge.sig_log.emit(f"update check failed: {e}")

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------- search
    def on_search(self, q: str, gguf_only: bool):
        if not q:
            self.info_bar.setText(i18n.tr("search_first"))
            return

        def worker():
            try:
                res = self.engine.new_client().search_models(q, gguf_only, 50)
                self.bridge.sig_search.emit(res)
            except Exception as e:
                self.bridge.sig_log.emit(f"search failed: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _open_repo_from_search(self, repo_id: str, repo_type: str, revision: str):
        cur = self.link_input.toPlainText().strip()
        line = repo_id if revision == "main" else f"{repo_id}@{revision}"
        self.link_input.setPlainText((cur + "\n" if cur else "") + line)
        self.tabs.setCurrentIndex(0)
        self.on_fetch()

    def open_browser(self, url: str):
        QDesktopServices.openUrl(QUrl(url))

    # ---------------------------------------------------------- hardware
    def _update_hw_bar(self):
        def render():
            cfg = self._live_cfg()
            hw, note = hardware.detect_with_overrides(cfg)
            unified = any(g.unified for g in hw.gpus)
            vram = hw.unified_gb if unified else hw.vram_gb
            suffix = "  " + i18n.tr("hardware_note_manual") if note else ""
            text = (
                f'{i18n.tr("vram")}: '
                f'{theme.ltr_isolate(f"{vram:.1f} GB")}  '
                f'{theme.ltr_isolate(f"[{hw.gpu_names}]")}  |  '
                f'{i18n.tr("ram")}: '
                f'{theme.ltr_isolate(f"{hw.ram_free_gb:.1f}/{hw.ram_total_gb:.1f} GB")}  |  '
                f'{i18n.tr("ctx")}: '
                f'{theme.ltr_isolate(str(cfg.get("context_length", 8192)))}{suffix}')
            # Qt widgets may only be touched from the GUI thread.
            self.bridge.sig_hw.emit(text)

        th = threading.Thread(target=render, daemon=True)
        self._threads.append(th)
        th.start()

    # ------------------------------------------------------------- events
    @staticmethod
    def _format_log_record(record: dict) -> str:
        timestamp = record.get("timestamp", "")
        level = str(record.get("level", "info") or "info").upper()
        prefix = f"[{timestamp}]" if timestamp else ""
        if level != "INFO":
            prefix += f" [{level}]"
        return (prefix + " " if prefix else "") + _log_message(record)

    def _log(self, msg: str):
        # Engine's legacy callback already has ``[time] [level]``.  Parse it
        # into the structured representation so neither the UI nor the file
        # handler adds a second timestamp/level.
        text = str(msg)
        match = _LEGACY_LOG_RE.match(text)
        if match:
            self._log_record({
                "message": match.group("message"),
                "level": match.group("level") or "info",
                "timestamp": match.group("timestamp"),
            })
        else:
            self._log_record({"message": text, "level": "info", "timestamp": ""})

    def _log_record(self, record):
        if not isinstance(record, dict):
            self._log(str(record))
            return
        record = dict(record)
        record.setdefault("message", "")
        record.setdefault("level", "info")
        self._log_records.append(record)
        del self._log_records[:-3000]
        # main.py installs the rotating file handler on the root logger.  Do
        # not fall back to logging.lastResort when the application has no file
        # handler (for example in unit tests), which would print to stderr.
        logger = logging.getLogger("hfd")
        if logger.hasHandlers():
            level_name = str(record.get("level", "info")).upper()
            level = getattr(logging, level_name, logging.INFO)
            if level_name == "WARN":
                level = logging.WARNING
            # The rotating file handler supplies its own timestamp and level;
            # do not duplicate the record's UI prefix in the file.
            logger.log(level, "%s", _log_message(record))
        query = self.log_filter.text().strip()
        if _log_matches(record, query):
            formatted = self._format_log_record(record)
            if self.log.toPlainText():
                self.log.appendPlainText(formatted)
            else:
                self.log.setPlainText(formatted)
            self._color_log_records(self._visible_log_records())

    def _visible_log_records(self) -> list:
        query = self.log_filter.text().strip()
        return [record for record in self._log_records
                if _log_matches(record, query)]

    @staticmethod
    def _log_level_color(level) -> str:
        name = str(level or "info").lower()
        if name in ("error", "critical", "fatal"):
            return theme.COLOR_RED
        if name in ("warning", "warn"):
            return theme.COLOR_YELLOW
        if name in ("debug", "trace"):
            return theme.COLOR_MUTED
        return "#e8eaed"

    def _color_log_records(self, records: list) -> None:
        """Color complete Qt text blocks without changing copyable plain text."""
        if not records:
            return
        block = self.log.document().begin()
        for record in records:
            # A record may contain a multiline exception/message.  Each line
            # belongs to that record and therefore gets the same severity.
            line_count = self._format_log_record(record).count("\n") + 1
            for _ in range(line_count):
                if block.isValid():
                    cursor = QTextCursor(block)
                    cursor.select(QTextCursor.BlockUnderCursor)
                    char_format = QTextCharFormat()
                    char_format.setForeground(QColor(
                        self._log_level_color(record.get("level", "info"))))
                    cursor.setCharFormat(char_format)
                block = block.next()

    def _refresh_log_view(self, _text: str = ""):
        records = self._visible_log_records()
        self.log.setPlainText("\n".join(
            self._format_log_record(record) for record in records))
        self._color_log_records(records)

    def _copy_log(self):
        QApplication.clipboard().setText(self.log.toPlainText())

    def _clear_log(self):
        self._log_records.clear()
        self.log.clear()

    def _save_log(self):
        path, _selected = QFileDialog.getSaveFileName(
            self, i18n.tr("log_save"), "", "Text files (*.log *.txt);;All files (*)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self.log.toPlainText())
        except OSError as exc:
            QMessageBox.warning(self, i18n.tr("log_save"),
                                i18n.tr("log_save_failed", err=str(exc)))

    def _update_status_bar(self):
        total_speed = sum(t.speed for t in self.engine.tasks
                          if t.state == "Running")
        from ..engine import in_schedule_window
        sched = "" if in_schedule_window(self.cfg) else \
            "  •  " + i18n.tr("note_outside_schedule")
        self.lbl_status.setText(f'{i18n.tr("speed")}: '
                                f'{i18n.fmt_speed(total_speed)}{sched}')

    def _on_conflict(self, task_id: str, path: str, local: int, remote: int):
        t = self.engine._find(task_id)
        if t is None:
            return      # task removed meanwhile; engine already unblocked it
        dlg = ConflictDialog(path, local, remote, self)
        timer = QTimer(self)
        timer.setInterval(200)

        def cancel_if_stopped():
            current = self.engine._find(task_id)
            if current is None or current.stop.is_set():
                dlg.reject()

        timer.timeout.connect(cancel_if_stopped)
        timer.start()
        try:
            dlg.exec()
        finally:
            timer.stop()
            current = self.engine._find(task_id)
            if current is not None:
                current._conflict_answer = (dlg.decision if not current.stop.is_set()
                                            else "skip")
                if dlg.apply_all and not current.stop.is_set():
                    current.decisions_all = dlg.decision
                current._conflict_event.set()

    def _on_finished_all(self):
        if self.cfg.get("notify_on_finish", True) and self.tray:
            from PySide6.QtWidgets import QSystemTrayIcon
            self.tray.showMessage(
                i18n.tr("app_title"), i18n.tr("queue_done"),
                QSystemTrayIcon.MessageIcon.Information, 4000)
        if self.cfg.get("auto_shutdown", False):
            self._schedule_auto_shutdown()

    def _schedule_auto_shutdown(self):
        if self._shutdown_timer is not None:
            return
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(self)
        box.setWindowTitle(i18n.tr("auto_shutdown"))
        box.setIcon(QMessageBox.Icon.Warning)
        box.setModal(False)
        box.setStandardButtons(QMessageBox.StandardButton.Cancel)
        self._shutdown_box = box
        self._shutdown_remaining = 60

        def update_text():
            box.setText(i18n.tr("app_title") + ": auto shutdown in " +
                        str(self._shutdown_remaining) + " s")

        def on_cancel(_button=None):
            self._cancel_auto_shutdown()

        def tick():
            self._shutdown_remaining -= 1
            if self._shutdown_remaining > 0:
                update_text()
                return
            timer = self._shutdown_timer
            if timer is not None:
                timer.stop()
            self._shutdown_timer = None
            self._shutdown_box = None
            box.close()
            self._execute_auto_shutdown()

        update_text()
        box.buttonClicked.connect(on_cancel)
        box.rejected.connect(on_cancel)
        timer = QTimer(self)
        timer.timeout.connect(tick)
        self._shutdown_timer = timer
        box.show()
        timer.start(1000)

    def _cancel_auto_shutdown(self):
        timer, box = self._shutdown_timer, self._shutdown_box
        self._shutdown_timer = None
        self._shutdown_box = None
        if timer is not None:
            timer.stop()
        if box is not None:
            box.close()
        if timer is not None:
            self._log("automatic shutdown cancelled")

    def _execute_auto_shutdown(self):
        if sys.platform.startswith("win"):
            cmd = ["shutdown", "/s", "/t", "0"]
        elif sys.platform == "darwin":
            cmd = ["osascript", "-e", 'tell app "System Events" to shut down']
        else:
            cmd = ["shutdown", "-h", "+1"]
        try:
            kwargs = {}
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(cmd, **kwargs)
            self._log("automatic shutdown requested: " + " ".join(cmd))
        except Exception as e:
            self._log(f"shutdown failed: {e}; on Linux root privileges may be required")

    # ---------------------------------------------------------------- tray
    def _build_tray(self):
        from PySide6.QtWidgets import QMenu, QSystemTrayIcon
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            self._log("system tray is not available")
            return
        self.tray = QSystemTrayIcon(theme.make_tray_icon(), self)
        menu = QMenu()
        act_show = QAction(i18n.tr("tray_show"), self)
        act_show.triggered.connect(self._show_from_tray)
        act_pause = QAction(i18n.tr("tray_pause_all"), self)
        act_pause.triggered.connect(self._pause_all)
        act_start = QAction(i18n.tr("tray_start_all"), self)
        act_start.triggered.connect(self._start_all)
        act_exit = QAction(i18n.tr("tray_exit"), self)
        act_exit.triggered.connect(self._exit_app)
        menu.addAction(act_show)
        menu.addSeparator()
        menu.addAction(act_pause)
        menu.addAction(act_start)
        menu.addSeparator()
        menu.addAction(act_exit)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip(i18n.tr("app_title"))
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        from PySide6.QtWidgets import QSystemTrayIcon
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._show_from_tray()

    def _show_from_tray(self):
        self.showNormal()
        self.activateWindow()

    def closeEvent(self, event):
        if self.cfg.get("minimize_to_tray", True) and \
                not self._really_exiting and self.tray:
            event.ignore()
            self.hide()
            return
        if any(t.state in ("Running", "Pausing") for t in self.engine.tasks):
            ret = QMessageBox.question(
                self, i18n.tr("exit_title"), i18n.tr("confirm_exit"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.engine.shutdown()
        event.accept()

    _really_exiting = False

    def _exit_app(self):
        self._really_exiting = True
        self.close()
