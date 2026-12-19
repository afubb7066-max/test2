# -*- coding: utf-8 -*-
"""
Dialogs: Settings (token + general/network/hardware/behavior) and the
existing-file conflict dialog (fix #5).
"""

from __future__ import annotations

import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QDoubleSpinBox, QTabWidget, QVBoxLayout, QWidget)

from .. import config, i18n, security
from . import theme


class SettingsDialog(QDialog):
    sig_token_result = Signal(str)
    sig_conn_result = Signal(str)
    sig_hw_result = Signal(str)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = dict(cfg)
        self.cfg.pop("token", None)
        self.token_dirty = False
        self._threads = []
        self.setWindowTitle(i18n.tr("settings"))
        self.setMinimumWidth(560)
        self.resize(660, 560)

        lay = QVBoxLayout(self)

        # ---------------- token (fix #27) ----------------
        tok_form = QFormLayout()
        self.token_edit = QLineEdit()
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setPlaceholderText("hf_xxxxxxxxxxxx")
        tok_btns = QHBoxLayout()
        self.btn_show = QPushButton(i18n.tr("token_save"))
        self.btn_test = QPushButton(i18n.tr("token_test"))
        tok_btns.addWidget(self.btn_test)
        tok_btns.addWidget(self.btn_show)
        tok_wrap = QWidget()
        tok_wrap.setLayout(tok_btns)
        tok_form.addRow(i18n.tr("token"), self.token_edit)
        tok_form.addRow("", tok_wrap)
        self.token_desc = QLabel()
        self.token_desc.setObjectName("muted")
        self.token_desc.setWordWrap(True)
        tok_form.addRow("", self.token_desc)
        lay.addLayout(tok_form)
        self._refresh_token_desc()

        # ---------------- tabs ----------------
        tabs = QTabWidget()
        lay.addWidget(tabs, 1)

        # general
        g = QWidget()
        gf = QFormLayout(g)
        row = QHBoxLayout()
        self.outdir = QLineEdit(self.cfg.get("output_dir", ""))
        btn_browse = QPushButton(i18n.tr("browse"))
        btn_browse.clicked.connect(self._browse)
        row.addWidget(self.outdir, 1)
        row.addWidget(btn_browse)
        wrap = QWidget()
        wrap.setLayout(row)
        gf.addRow(i18n.tr("output_dir"), wrap)
        self.template = QLineEdit(self.cfg.get("folder_template", "{owner}/{repo}"))
        gf.addRow(i18n.tr("folder_template"), self.template)
        self.template_hint = QLabel(i18n.tr("template_hint"))
        self.template_hint.setObjectName("muted")
        gf.addRow("", self.template_hint)
        self.include_patterns = QLineEdit(self.cfg.get("include_patterns", ""))
        gf.addRow(i18n.tr("include_patterns"), self.include_patterns)
        self.exclude_patterns = QLineEdit(self.cfg.get("exclude_patterns", ""))
        gf.addRow(i18n.tr("exclude_patterns"), self.exclude_patterns)
        self.lang = QComboBox()
        for code, name in i18n.LANGS.items():
            self.lang.addItem(name, code)
        self.lang.setCurrentIndex(max(0, list(i18n.LANGS).index(
            self.cfg.get("language", "fa"))))
        gf.addRow(i18n.tr("language"), self.lang)
        self.auto_start = QCheckBox(i18n.tr("auto_start_queue"))
        self.auto_start.setChecked(bool(self.cfg.get("auto_start_queue")))
        gf.addRow("", self.auto_start)
        self.policy = QComboBox()
        for key in ("pol_ask", "pol_overwrite", "pol_rename_old", "pol_skip"):
            self.policy.addItem(i18n.tr(key),
                                ("ask", "overwrite", "rename_old", "skip")[
                                    ("pol_ask", "pol_overwrite",
                                     "pol_rename_old", "pol_skip").index(key)])
        cur = self.cfg.get("existing_policy", "rename_old")
        idx = [self.policy.itemData(i) for i in range(self.policy.count())].index(cur) \
            if cur in [self.policy.itemData(i) for i in range(self.policy.count())] else 2
        self.policy.setCurrentIndex(idx)
        gf.addRow(i18n.tr("existing_policy"), self.policy)
        self.reserve_mb = QSpinBox()
        self.reserve_mb.setRange(0, 1024 * 100)
        self.reserve_mb.setValue(int(self.cfg.get("reserve_mb", 1024)))
        gf.addRow(i18n.tr("reserve_mb"), self.reserve_mb)
        tabs.addTab(g, i18n.tr("settings_general"))

        # network
        n = QWidget()
        nf = QFormLayout(n)
        self.endpoint = QLineEdit(self.cfg.get("hf_endpoint", ""))
        nf.addRow(i18n.tr("endpoint"), self.endpoint)
        self.mirror_warn = QLabel(i18n.tr("mirror_warning"))
        self.mirror_warn.setObjectName("muted")
        self.mirror_warn.setWordWrap(True)
        nf.addRow("", self.mirror_warn)
        self.proxy = QLineEdit(self.cfg.get("proxy", ""))
        nf.addRow(i18n.tr("proxy"), self.proxy)
        self.btn_conn = QPushButton(i18n.tr("test_connection"))
        nf.addRow("", self.btn_conn)
        self.conn_result = QLabel("")
        self.conn_result.setObjectName("muted")
        nf.addRow("", self.conn_result)
        self.max_conn = QSpinBox()
        self.max_conn.setRange(1, 64)
        self.max_conn.setValue(int(self.cfg.get("max_connections", 32)))
        nf.addRow(i18n.tr("max_connections"), self.max_conn)
        self.max_conn_file = QSpinBox()
        self.max_conn_file.setRange(1, 64)
        self.max_conn_file.setValue(int(self.cfg.get(
            "max_connections_per_task", self.cfg.get("max_connections_per_file", 32))))
        nf.addRow(i18n.tr("max_connections_per_task"), self.max_conn_file)
        self.auto_conn = QCheckBox(i18n.tr("auto_connections"))
        self.auto_conn.setChecked(bool(self.cfg.get("auto_connections", True)))
        nf.addRow("", self.auto_conn)
        self.par_files = QSpinBox()
        self.par_files.setRange(1, 16)
        self.par_files.setValue(int(self.cfg.get("parallel_files", 3)))
        nf.addRow(i18n.tr("parallel_files"), self.par_files)
        self.chunks_file = QSpinBox()
        self.chunks_file.setRange(1, 16)
        self.chunks_file.setValue(int(self.cfg.get("chunks_per_file", 4)))
        nf.addRow(i18n.tr("chunks_per_file"), self.chunks_file)
        self.chunk_size = QSpinBox()
        self.chunk_size.setRange(1, 256)
        self.chunk_size.setValue(int(self.cfg.get("chunk_size_mb", 32)))
        nf.addRow(i18n.tr("chunk_size"), self.chunk_size)
        self.speed_limit = QDoubleSpinBox()
        self.speed_limit.setRange(0, 10000)
        self.speed_limit.setValue(float(self.cfg.get("speed_limit_mbps", 0)))
        nf.addRow(i18n.tr("speed_limit"), self.speed_limit)
        tabs.addTab(n, i18n.tr("settings_network"))

        # hardware
        h = QWidget()
        hf = QFormLayout(h)
        self.manual_vram = QDoubleSpinBox()
        self.manual_vram.setRange(0, 512)
        self.manual_vram.setDecimals(1)
        self.manual_vram.setValue(float(self.cfg.get("manual_vram_gb", 0) or 0))
        hf.addRow(i18n.tr("manual_vram"), self.manual_vram)
        self.manual_ram = QDoubleSpinBox()
        self.manual_ram.setRange(0, 1024)
        self.manual_ram.setDecimals(1)
        self.manual_ram.setValue(float(self.cfg.get("manual_ram_gb", 0) or 0))
        hf.addRow(i18n.tr("manual_ram"), self.manual_ram)
        self.btn_detect = QPushButton(i18n.tr("auto_detect"))
        hf.addRow("", self.btn_detect)
        self.detect_result = QLabel("")
        self.detect_result.setObjectName("muted")
        self.detect_result.setWordWrap(True)
        hf.addRow("", self.detect_result)
        self.ctx_len = QSpinBox()
        self.ctx_len.setRange(512, 1024 * 1024)
        self.ctx_len.setSingleStep(512)
        self.ctx_len.setValue(int(self.cfg.get("context_length", 8192)))
        hf.addRow(i18n.tr("context_length"), self.ctx_len)
        self.kv_per_b = QDoubleSpinBox()
        self.kv_per_b.setRange(0.0, 2.0)
        self.kv_per_b.setDecimals(3)
        self.kv_per_b.setSingleStep(0.01)
        self.kv_per_b.setValue(float(self.cfg.get("kv_per_b", 0.09)))
        hf.addRow(i18n.tr("kv_per_b"), self.kv_per_b)
        self.ram_res = QDoubleSpinBox()
        self.ram_res.setRange(0, 64)
        self.ram_res.setValue(float(self.cfg.get("ram_reserve_gb", 2)))
        hf.addRow(i18n.tr("ram_reserve"), self.ram_res)
        self.vram_res = QDoubleSpinBox()
        self.vram_res.setRange(0, 32)
        self.vram_res.setValue(float(self.cfg.get("vram_reserve_gb", 0.5)))
        hf.addRow(i18n.tr("vram_reserve"), self.vram_res)
        tabs.addTab(h, i18n.tr("settings_hw"))

        # behavior
        b = QWidget()
        bf = QFormLayout(b)
        self.verify = QCheckBox(i18n.tr("verify_sha"))
        self.verify.setChecked(bool(self.cfg.get("verify_sha256", True)))
        bf.addRow("", self.verify)
        self.verify_max = QSpinBox()
        self.verify_max.setRange(0, 102400)
        self.verify_max.setValue(int(self.cfg.get("verify_sha256_max_mb", 0) or 0))
        self.verify_max.setEnabled(self.verify.isChecked())
        bf.addRow(i18n.tr("verify_sha_max"), self.verify_max)
        self.link_file = QCheckBox(i18n.tr("save_link_file"))
        self.link_file.setChecked(bool(self.cfg.get("save_link_file", True)))
        bf.addRow("", self.link_file)
        self.auto_mmproj = QCheckBox(i18n.tr("auto_mmproj"))
        self.auto_mmproj.setChecked(bool(self.cfg.get("auto_select_mmproj", True)))
        bf.addRow("", self.auto_mmproj)
        self.mmproj_pref = QComboBox()
        self.mmproj_pref.addItems(["F16", "BF16", "F32"])
        self.mmproj_pref.setCurrentText(
            self.cfg.get("mmproj_preference", "F16"))
        bf.addRow(i18n.tr("mmproj_preference"), self.mmproj_pref)
        self.notify = QCheckBox(i18n.tr("notify"))
        self.notify.setChecked(bool(self.cfg.get("notify_on_finish", True)))
        bf.addRow("", self.notify)
        self.tray = QCheckBox(i18n.tr("minimize_tray"))
        self.tray.setChecked(bool(self.cfg.get("minimize_to_tray", True)))
        bf.addRow("", self.tray)
        self.shutdown = QCheckBox(i18n.tr("auto_shutdown"))
        self.shutdown.setChecked(bool(self.cfg.get("auto_shutdown", False)))
        bf.addRow("", self.shutdown)
        self.shutdown_warn = QLabel(i18n.tr("shutdown_warn"))
        self.shutdown_warn.setObjectName("muted")
        self.shutdown_warn.setWordWrap(True)
        bf.addRow("", self.shutdown_warn)
        self.sched = QCheckBox(i18n.tr("schedule_enabled"))
        self.sched.setChecked(bool(self.cfg.get("schedule_enabled", False)))
        bf.addRow("", self.sched)
        times = QHBoxLayout()
        self.sched_from = QLineEdit(self.cfg.get("schedule_from", "23:00"))
        self.sched_to = QLineEdit(self.cfg.get("schedule_to", "07:00"))
        times.addWidget(QLabel(i18n.tr("schedule_from")))
        times.addWidget(self.sched_from)
        times.addWidget(QLabel(i18n.tr("schedule_to")))
        times.addWidget(self.sched_to)
        tw = QWidget()
        tw.setLayout(times)
        bf.addRow("", tw)
        tabs.addTab(b, i18n.tr("settings_behavior"))

        # ---------------- buttons ----------------
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        # connections
        self.token_edit.textEdited.connect(self._token_edited)
        self.btn_test.clicked.connect(self._test_token)
        self.btn_show.clicked.connect(self._save_token)
        self.btn_conn.clicked.connect(self._test_connection)
        self.btn_detect.clicked.connect(self._detect_hw)
        self.auto_conn.toggled.connect(self._auto_conn_toggled)
        self.speed_limit.valueChanged.connect(self._sync_auto_connection_state)
        self.verify.toggled.connect(self.verify_max.setEnabled)
        self._sync_auto_connection_state()
        self.sig_token_result.connect(self.token_desc.setText)
        self.sig_conn_result.connect(self.conn_result.setText)
        self.sig_hw_result.connect(self.detect_result.setText)
        for widget in (self.token_edit, self.outdir, self.template,
                       self.include_patterns, self.exclude_patterns, self.endpoint,
                       self.proxy, self.sched_from, self.sched_to, self.mmproj_pref):
            widget.setLayoutDirection(Qt.LeftToRight)
        theme.apply_text_direction(self, i18n.language())

    # ------------------------------------------------------------ handlers
    def _auto_conn_toggled(self, checked: bool):
        self.chunks_file.setEnabled(not checked)
        self.max_conn_file.setEnabled(checked)

    def _sync_auto_connection_state(self, *_args):
        limited = self.speed_limit.value() > 0
        self.auto_conn.setEnabled(not limited)
        self.auto_conn.setToolTip(
            i18n.tr("auto_connections_limited") if limited else "")
        # Keep the user's checkbox value intact, but show fixed-connection
        # controls while the engine is required to bypass the tuner.
        self._auto_conn_toggled(self.auto_conn.isChecked() and not limited)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, i18n.tr("output_dir"),
                                             self.outdir.text() or "")
        if d:
            self.outdir.setText(d)

    def _refresh_token_desc(self):
        if security.plainfile_used():
            self.token_desc.setText(i18n.tr("token_plain_warn"))
        else:
            self.token_desc.setText(i18n.tr("token_desc"))

    def _token_edited(self, _text):
        self.token_dirty = True

    def _save_token(self):
        # The Save button is an explicit action; OK also saves a dirty field,
        # including an empty value which means "clear the saved token".
        self.token_dirty = True
        ok, backend = security.save_token(self.token_edit.text())
        self._refresh_token_desc()
        if not ok:
            QMessageBox.warning(self, i18n.tr("settings"),
                                i18n.tr("token_fail", err="could not save token"))
            return
        msg = i18n.tr("token_cleared") if not self.token_edit.text().strip() \
            else ("keyring" if backend == "keyring" else i18n.tr("token_plain_warn"))
        QMessageBox.information(self, i18n.tr("settings"),
                                msg if msg != "keyring" else i18n.tr("token_ok", name=""))

    def _spawn(self, target) -> None:
        thread = threading.Thread(target=target, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _test_token(self):
        import requests
        # Read Qt values on the GUI thread, then perform network I/O away from
        # it.  An untouched blank field uses the saved token.
        tok = self.token_edit.text().strip() or security.load_token()
        ep = self.endpoint.text().strip() or "https://huggingface.co"
        proxy = self.proxy.text().strip()
        proxies = {"http": proxy, "https": proxy} if proxy else {}

        def worker():
            try:
                if not tok:
                    msg = i18n.tr("token_fail", err="no token saved")
                else:
                    r = requests.get(
                        ep + "/api/whoami-v2",
                        headers={"Authorization": "Bearer " + tok,
                                 "User-Agent": "HFD-Downloader/2.0",
                                 "Accept-Encoding": "identity"},
                        proxies=proxies, timeout=15)
                    if r.status_code == 200:
                        msg = i18n.tr("token_ok", name=r.json().get("name", "?"))
                    else:
                        msg = i18n.tr("token_fail", err=f"HTTP {r.status_code}")
            except Exception as e:
                msg = i18n.tr("token_fail", err=str(e)[:120])
            self.sig_token_result.emit(msg)

        self._spawn(worker)

    def _test_connection(self):
        import requests
        ep = self.endpoint.text().strip() or "https://huggingface.co"
        proxy = self.proxy.text().strip()
        proxies = {"http": proxy, "https": proxy} if proxy else {}

        def worker():
            try:
                r = requests.get(ep + "/api/models?limit=1",
                                 proxies=proxies, timeout=15)
                msg = i18n.tr("conn_ok") if r.status_code == 200 else f"HTTP {r.status_code}"
            except Exception as e:
                msg = i18n.tr("conn_fail", err=str(e)[:120])
            self.sig_conn_result.emit(msg)

        self._spawn(worker)

    def _detect_hw(self):
        def worker():
            from .. import hardware
            try:
                hw = hardware.detect()
                msg = (f"VRAM: {hw.vram_gb:.1f} GB [{hw.gpu_names}]  |  "
                       f"RAM: {hw.ram_free_gb:.1f}/{hw.ram_total_gb:.1f} GB (free)")
            except Exception as e:
                msg = str(e)
            self.sig_hw_result.emit(msg)

        self._spawn(worker)

    def result_cfg(self) -> dict:
        cfg = dict(self.cfg)
        cfg["output_dir"] = self.outdir.text().strip() or cfg["output_dir"]
        cfg["folder_template"] = self.template.text().strip() or "{owner}/{repo}"
        cfg["include_patterns"] = self.include_patterns.text().strip()
        cfg["exclude_patterns"] = self.exclude_patterns.text().strip()
        cfg["language"] = self.lang.currentData() or "fa"
        cfg["auto_start_queue"] = self.auto_start.isChecked()
        cfg["existing_policy"] = self.policy.currentData() or "rename_old"
        cfg["reserve_mb"] = self.reserve_mb.value()
        cfg["hf_endpoint"] = self.endpoint.text().strip() or "https://huggingface.co"
        cfg["proxy"] = self.proxy.text().strip()
        cfg["max_connections"] = self.max_conn.value()
        cfg["max_connections_per_task"] = self.max_conn_file.value()
        # Keep the old key in saved configs for older builds; the engine and
        # dialog prefer the task-wide key.
        cfg["max_connections_per_file"] = self.max_conn_file.value()
        cfg["auto_connections"] = self.auto_conn.isChecked()
        cfg["parallel_files"] = self.par_files.value()
        cfg["chunks_per_file"] = self.chunks_file.value()
        cfg["chunk_size_mb"] = self.chunk_size.value()
        cfg["speed_limit_mbps"] = self.speed_limit.value()
        cfg["manual_vram_gb"] = self.manual_vram.value()
        cfg["manual_ram_gb"] = self.manual_ram.value()
        cfg["context_length"] = self.ctx_len.value()
        cfg["kv_per_b"] = self.kv_per_b.value()
        cfg["ram_reserve_gb"] = self.ram_res.value()
        cfg["vram_reserve_gb"] = self.vram_res.value()
        cfg["verify_sha256"] = self.verify.isChecked()
        cfg["verify_sha256_max_mb"] = self.verify_max.value()
        cfg["save_link_file"] = self.link_file.isChecked()
        cfg["auto_select_mmproj"] = self.auto_mmproj.isChecked()
        cfg["mmproj_preference"] = self.mmproj_pref.currentText()
        cfg["notify_on_finish"] = self.notify.isChecked()
        cfg["minimize_to_tray"] = self.tray.isChecked()
        cfg["auto_shutdown"] = self.shutdown.isChecked()
        cfg["schedule_enabled"] = self.sched.isChecked()
        cfg["schedule_from"] = self.sched_from.text().strip() or "23:00"
        cfg["schedule_to"] = self.sched_to.text().strip() or "07:00"
        cfg.pop("token", None)
        config.validate_or_raise(cfg)
        return cfg


class ConflictDialog(QDialog):
    """fix #5: never delete a user file without asking."""

    def __init__(self, file_path: str, local_size: int, remote_size: int,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle(i18n.tr("conflict_title"))
        self.setMinimumWidth(480)
        self.decision = "rename_old"
        self.apply_all = False

        lay = QVBoxLayout(self)
        msg = QLabel(i18n.tr("conflict_text",
                             name=theme.ltr_isolate(file_path),
                             local=i18n.fmt_size(local_size),
                             remote=i18n.fmt_size(remote_size)))
        msg.setWordWrap(True)
        lay.addWidget(msg)
        self.chk_all = QCheckBox(i18n.tr("apply_all"))
        lay.addWidget(self.chk_all)

        row = QHBoxLayout()
        btn_over = QPushButton(i18n.tr("overwrite"))
        btn_over.setObjectName("danger")
        btn_both = QPushButton(i18n.tr("keep_both"))
        btn_both.setObjectName("primary")
        btn_skip = QPushButton(i18n.tr("skip_file"))
        for b in (btn_over, btn_both, btn_skip):
            row.addWidget(b)
        lay.addLayout(row)

        btn_over.clicked.connect(lambda: self._done("overwrite"))
        btn_both.clicked.connect(lambda: self._done("rename_old"))
        btn_skip.clicked.connect(lambda: self._done("skip"))
        theme.apply_text_direction(self, i18n.language())

    def _done(self, decision: str):
        self.decision = decision
        self.apply_all = self.chk_all.isChecked()
        self.accept()

    def reject(self):
        # Closing the dialog (X, Escape, or Pause) must unblock the worker as
        # a safe skip rather than leaving it waiting forever.
        self.decision = "skip"
        super().reject()
