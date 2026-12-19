# -*- coding: utf-8 -*-
"""
Reusable widgets (PySide6):

  * RawFileTreePanel  — repo > REAL folder tree > files with tri-state
    checkboxes.  No quant grouping at all: every file sits under its own
    directory, so root / v1 / v2 copies are visibly separate (user bug:
    "all Q4 versions shown as one 101 GB group").
  * QuantPickerPanel  — flat list of quant groups (quant.classify_files +
    fit.annotate_groups) with green/yellow/red verdicts and best/balanced
    badges, filtered by a Version (scope) selector.  Clicking a row checks
    the matching files in the tree.
  * DownloadFilesView — the two panels side by side in a splitter with
    two-way sync; exposes the same API the MainWindow used on the old
    single FileTreePanel.
  * QueuePanel        — task rows with file children, updated in place
    (fix #21: rows are never rebuilt while scrolling).
  * SearchPanel       — in-app model search (professional feature #1).
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                               QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QSplitter, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from .. import i18n
from . import theme

ROLE_KIND = Qt.ItemDataRole.UserRole + 1      # repo | folder | file | group
ROLE_META = Qt.ItemDataRole.UserRole + 2      # dict metadata


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------

def _fit_color(level: str) -> str:
    return {"green": theme.COLOR_GREEN, "yellow": theme.COLOR_YELLOW,
            "red": theme.COLOR_RED}.get(level, "")


def _fit_text(level: str, badge: str, warning: str = "",
              moe_offload: bool = False) -> str:
    txt = {"green": i18n.tr("fit_green"), "yellow": i18n.tr("fit_yellow"),
           "red": i18n.tr("fit_red")}.get(level, "")
    if warning == "low_free_ram":
        txt += " " + i18n.tr("fit_warning_low_ram")
    if moe_offload and level == "yellow":
        txt += " " + i18n.tr("fit_warning_moe")
    badges = []
    if badge == "best":
        badges.append(i18n.tr("badge_best"))
    elif badge == "balanced":
        badges.append(i18n.tr("badge_balanced"))
    if badges:
        txt = "[" + " • ".join(badges) + "]  " + txt
    return txt


# ---------------------------------------------------------------------------
# delegate: click on the checkbox indicator OR anywhere in the row toggles
# ---------------------------------------------------------------------------

class CheckDelegate(QStyledItemDelegate):
    def __init__(self, tree: QTreeWidget):
        super().__init__(tree)
        self._tree = tree

    def editorEvent(self, event, model, option, index) -> bool:
        if event.type() == QEvent.Type.MouseButtonRelease and \
                event.button() == Qt.MouseButton.LeftButton:
            panel = getattr(self._tree, "_toggle_panel", None)
            if panel is None:
                return False
            opt = QStyleOptionViewItem(option)
            self.initStyleOption(opt, index)
            rect = self._tree.style().subElementRect(
                QStyle.SubElement.SE_ItemViewItemCheckIndicator, opt, self._tree)
            on_indicator = rect.isValid() and rect.contains(event.position().toPoint())
            any_col = getattr(self._tree, "toggle_any_column", False)
            if any_col or on_indicator or index.column() == 0:
                panel.toggle_index(index)
                return True
        return False


# ---------------------------------------------------------------------------
# Panel A: raw repo tree (real directory structure, no quant grouping)
# ---------------------------------------------------------------------------

class RawFileTreePanel(QTreeWidget):
    selection_changed = Signal(object)      # (nfiles, total_bytes) — 64-bit safe

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LeftToRight)
        self.setColumnCount(2)
        self.setHeaderLabels(["", ""])
        self.setItemDelegate(CheckDelegate(self))
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self._toggle_panel = self
        self._repos: dict = {}      # repo_key -> repo item
        self._folders: dict = {}    # repo_key -> {dirpath: folder item}
        self._files: dict = {}      # repo_key -> {path: leaf item}

    # ---------------------------------------------------------- population
    def clear_all(self) -> None:
        self.clear()
        self._repos.clear()
        self._folders.clear()
        self._files.clear()
        self.selection_changed.emit((0, 0))

    def add_repo(self, repo_key: str, title: str, info: dict,
                 groups: list) -> QTreeWidgetItem:
        """groups: list of group dicts from quant.classify_files (+fit fields).
        The tree is built from the real file paths; groups are only used to
        attach each file to its quant group (for picker sync)."""
        repo_item = QTreeWidgetItem()
        repo_item.setText(0, theme.ltr_isolate(title))
        repo_item.setData(0, ROLE_KIND, "repo")
        repo_item.setData(0, ROLE_META, {"repo_key": repo_key, "info": info})
        repo_item.setFlags(Qt.ItemFlag.ItemIsEnabled |
                           Qt.ItemFlag.ItemIsUserCheckable)
        # NOTE: no ItemIsAutoTristate — Qt 6.12 recomputes the whole subtree
        # when an AutoTristate parent is set programmatically (a Partially
        # Checked parent UNCHECKS its children).  Tri-state is managed 100%
        # manually via _set_state/_refresh_parents instead.
        repo_item.setCheckState(0, Qt.CheckState.Unchecked)
        self.addTopLevelItem(repo_item)
        self._repos[repo_key] = repo_item
        self._folders[repo_key] = {}
        self._files[repo_key] = {}

        for g in groups:
            gk = g.get("group_key", g.get("label", ""))
            for f in g["files"]:
                self._add_file(repo_key, f, gk)
        repo_item.setExpanded(True)
        self.resize_columns()
        return repo_item

    def _add_file(self, repo_key: str, f: dict, group_key: str) -> None:
        path = f["path"].replace("\\", "/")
        parts = path.split("/")
        dirs = self._folders[repo_key]
        parent = self._repos[repo_key]
        for depth in range(len(parts) - 1):
            dpath = "/".join(parts[:depth + 1])
            if dpath not in dirs:
                folder = QTreeWidgetItem(parent)
                folder.setText(0, theme.ltr_isolate(parts[depth]))
                folder.setData(0, ROLE_KIND, "folder")
                folder.setData(0, ROLE_META,
                               {"repo_key": repo_key, "dirpath": dpath})
                folder.setFlags(Qt.ItemFlag.ItemIsEnabled |
                                Qt.ItemFlag.ItemIsUserCheckable)
                folder.setCheckState(0, Qt.CheckState.Unchecked)
                dirs[dpath] = folder
            parent = dirs[dpath]
        leaf = QTreeWidgetItem(parent)
        leaf.setText(0, theme.ltr_isolate(parts[-1]))
        leaf.setData(0, ROLE_KIND, "file")
        leaf.setData(0, ROLE_META,
                     {"repo_key": repo_key, "path": f["path"],
                      "size": f["size"], "sha256": f.get("sha256", ""),
                      "group_key": group_key})
        leaf.setFlags(Qt.ItemFlag.ItemIsEnabled |
                      Qt.ItemFlag.ItemIsUserCheckable)
        leaf.setCheckState(0, Qt.CheckState.Unchecked)
        leaf.setText(1, i18n.fmt_size(f["size"]))
        self._files[repo_key][f["path"]] = leaf

    def resize_columns(self) -> None:
        self.setColumnWidth(0, 460)
        self.setColumnWidth(1, 110)

    # ------------------------------------------------------------ toggling
    def toggle_index(self, index) -> None:
        item = self.itemFromIndex(index)
        if item is None or not (item.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return
        new = Qt.CheckState.Unchecked \
            if item.checkState(0) == Qt.CheckState.Checked \
            else Qt.CheckState.Checked
        self._apply_toggle(item, new)

    def _apply_toggle(self, item: QTreeWidgetItem, state) -> None:
        with QSignalBlocker(self):
            self._set_state(item, state)
            self._refresh_parents(item)
        self._emit_selection()

    def _set_state(self, item: QTreeWidgetItem, state) -> None:
        # Do not refresh ancestors for every descendant: toggling a large repo
        # then becomes O(n), rather than the old O(n²) behavior.
        item.setCheckState(0, state)
        for i in range(item.childCount()):
            self._set_state(item.child(i), state)

    @staticmethod
    def _depth(item: QTreeWidgetItem) -> int:
        depth = 0
        while item.parent() is not None:
            depth += 1
            item = item.parent()
        return depth

    def _refresh_item_state(self, item: QTreeWidgetItem) -> None:
        full = 0
        nonempty = 0
        total = item.childCount()
        for i in range(total):
            state = item.child(i).checkState(0)
            if state == Qt.CheckState.Checked:
                full += 1
            if state != Qt.CheckState.Unchecked:
                nonempty += 1
        if total and full == total:
            item.setCheckState(0, Qt.CheckState.Checked)
        elif nonempty:
            item.setCheckState(0, Qt.CheckState.PartiallyChecked)
        else:
            item.setCheckState(0, Qt.CheckState.Unchecked)

    def _refresh_parents(self, item: QTreeWidgetItem) -> None:
        p = item.parent()
        while p is not None:
            self._refresh_item_state(p)
            p = p.parent()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select) and \
                self.currentIndex().isValid():
            self.toggle_index(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)

    # ----------------------------------------------------------- selection
    def _iter_items(self):
        def walk(item):
            yield item
            for i in range(item.childCount()):
                yield from walk(item.child(i))
        for i in range(self.topLevelItemCount()):
            yield from walk(self.topLevelItem(i))

    def _emit_selection(self) -> None:
        n, total = self.selection()
        self.selection_changed.emit((n, total))

    def selection(self) -> tuple:
        n, total = 0, 0
        for it in self._iter_items():
            if it.data(0, ROLE_KIND) == "file" and \
                    it.checkState(0) == Qt.CheckState.Checked:
                meta = it.data(0, ROLE_META)
                n += 1
                total += meta.get("size", 0)
        return n, total

    def selected_by_repo(self) -> list:
        """[{repo_key, info, files:[{path,size,sha256}]}]"""
        out = {}
        for it in self._iter_items():
            if it.data(0, ROLE_KIND) == "file" and \
                    it.checkState(0) == Qt.CheckState.Checked:
                meta = it.data(0, ROLE_META)
                rk = meta["repo_key"]
                bucket = out.setdefault(rk, {"repo_key": rk, "files": []})
                bucket["files"].append({"path": meta["path"],
                                        "size": meta["size"],
                                        "sha256": meta.get("sha256", "")})
        for rk, bucket in out.items():
            repo_item = self._repos.get(rk)
            if repo_item:
                bucket["info"] = repo_item.data(0, ROLE_META).get("info", {})
        return list(out.values())

    def repo_items(self) -> dict:
        return dict(self._repos)

    def remove_repo(self, repo_key: str) -> None:
        """Drop one repo's tree (used when a repo is re-fetched/refreshed)."""
        item = self._repos.pop(repo_key, None)
        if item is None:
            return
        idx = self.indexOfTopLevelItem(item)
        if idx >= 0:
            self.takeTopLevelItem(idx)
        self._folders.pop(repo_key, None)
        self._files.pop(repo_key, None)

    # --------------------------------------------------- group <-> picker
    def group_states(self, repo_key: str) -> dict:
        """{group_key: (n_checked, n_total)} — used by the picker to mirror
        checkbox states two-way."""
        out: dict = {}
        for it in (self._files.get(repo_key) or {}).values():
            meta = it.data(0, ROLE_META) or {}
            gk = meta.get("group_key", "")
            n, t = out.get(gk, (0, 0))
            t += 1
            if it.checkState(0) == Qt.CheckState.Checked:
                n += 1
            out[gk] = (n, t)
        return out

    def set_group_state(self, repo_key: str, group_key: str,
                        checked: bool) -> None:
        """Check/uncheck every file belonging to a quant group (picker click)."""
        items = self._files.get(repo_key) or {}
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        touched = [it for it in items.values()
                   if (it.data(0, ROLE_META) or {}).get("group_key") == group_key]
        if not touched:
            return
        with QSignalBlocker(self):
            for it in touched:
                it.setCheckState(0, state)
            ancestors = set()
            for it in touched:
                parent = it.parent()
                while parent is not None:
                    ancestors.add(parent)
                    parent = parent.parent()
            # Bottom-up once per ancestor avoids repeated sibling scans.
            for parent in sorted(ancestors, key=self._depth, reverse=True):
                self._refresh_item_state(parent)
        self._emit_selection()

    def set_header_labels(self) -> None:
        self.setHeaderLabels([i18n.tr("col_name"), i18n.tr("size")])


# ---------------------------------------------------------------------------
# Panel B: quant picker (flat list + version selector + hardware verdicts)
# ---------------------------------------------------------------------------

class PickerTree(QTreeWidget):
    toggle_any_column = True
    _toggle_panel = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LeftToRight)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select) and \
                self.currentIndex().isValid() and self._toggle_panel is not None:
            self._toggle_panel.toggle_index(self.currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)


class QuantPickerPanel(QWidget):
    """Flat quant list for ONE repo at a time (repo combo), filtered by one
    version/scope at a time (version combo).  Checking a row asks the host
    view (DownloadFilesView) to check the matching files in the raw tree."""

    group_toggled = Signal(str, str, bool)   # repo_key, group_key, checked

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        top = QHBoxLayout()
        self.lbl_repo = QLabel()
        self.repo_combo = QComboBox()
        self.repo_combo.setLayoutDirection(Qt.LeftToRight)
        self.lbl_scope = QLabel()
        self.scope_combo = QComboBox()
        self.scope_combo.setLayoutDirection(Qt.LeftToRight)
        top.addWidget(self.lbl_repo)
        top.addWidget(self.repo_combo, 1)
        top.addWidget(self.lbl_scope)
        top.addWidget(self.scope_combo)
        lay.addLayout(top)

        self.empty = QLabel("")
        self.empty.setObjectName("muted")
        self.empty.setWordWrap(True)
        self.empty.hide()
        lay.addWidget(self.empty)

        self.tree = PickerTree()
        self.tree._toggle_panel = self
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["", "", ""])
        self.tree.setItemDelegate(CheckDelegate(self.tree))
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        lay.addWidget(self.tree, 1)

        self._payloads: dict = {}     # repo_key -> {"title", "groups"}
        self._rows: dict = {}         # group_key -> row item (current view)
        self._current_repo: str | None = None
        self._current_scope: str = ""
        self._state_provider = None   # callable repo_key -> {group_key:(n,t)}
        self._mmproj_preference = "F16"

        self.repo_combo.activated.connect(self._on_repo_changed)
        self.scope_combo.activated.connect(self._on_scope_changed)

    # -------------------------------------------------------------- public
    def set_state_provider(self, fn) -> None:
        self._state_provider = fn

    def set_mmproj_preference(self, preference: str) -> None:
        self._mmproj_preference = (preference or "F16").upper()

    def current_repo(self) -> str | None:
        return self._current_repo

    def clear_all(self) -> None:
        self._payloads.clear()
        self._rows.clear()
        self._current_repo = None
        self._current_scope = ""
        self.repo_combo.clear()
        self.scope_combo.clear()
        self.tree.clear()
        self.empty.hide()

    def add_repo(self, repo_key: str, title: str, info: dict,
                 groups: list) -> None:
        self._payloads[repo_key] = {"title": title, "groups": groups}
        if self._current_repo is None:
            self._current_repo = repo_key
        self._rebuild_repo_combo()
        self._rebuild()

    def drop_repo(self, repo_key: str) -> None:
        self._payloads.pop(repo_key, None)
        if self._current_repo == repo_key:
            self._current_repo = next(iter(self._payloads), None)
            self._current_scope = ""
            self._rebuild_repo_combo()
            self._rebuild()

    def check_quant_group(self, repo_key: str, quant_hint: str) -> bool:
        """Auto-check a quant group (ollama-style link `repo:Q4_K_M`)."""
        payload = self._payloads.get(repo_key)
        if payload is None or not quant_hint:
            return False
        hint = quant_hint.upper()
        quants = [g for g in payload["groups"] if g["kind"] == "quant"]

        def score(g) -> int:
            b = g["base_label"].upper()
            if b == hint:
                return 0
            if b.replace("UD-", "") == hint:
                return 1
            if hint in b:
                return 2
            return 99

        cands = [g for g in quants if score(g) < 99]
        # exact match first; root scope preferred over v1/v2 duplicates
        cands.sort(key=lambda g: (score(g), g.get("scope", "") != "",
                                  g.get("scope", "")))
        if not cands:
            return False
        self.group_toggled.emit(repo_key, cands[0]["group_key"], True)
        return True

    def auto_pick_mmproj(self, repo_key: str) -> None:
        """Check the best mmproj group: F16 > BF16 > F32 ... (fix #15)."""
        payload = self._payloads.get(repo_key)
        if payload is None:
            return
        mms = [g for g in payload["groups"] if g["kind"] == "mmproj"]
        if not mms:
            return
        mms.sort(key=lambda g: (g.get("scope", "") != "", g.get("scope", "")))
        preferred = self._mmproj_preference.upper()
        pref = [f"MMPROJ-{preferred}", "MMPROJ-F16", "MMPROJ-BF16",
                "MMPROJ-F32", "MMPROJ-FP16", "MMPROJ-FP32", "MMPROJ"]
        # Preserve order while removing duplicates (the configured preference
        # is tried first, then the safe defaults).
        pref = list(dict.fromkeys(pref))
        by_label = {}
        for g in mms:                      # root scope wins on ties
            by_label.setdefault(g["base_label"].upper(), g)
        for name in pref:
            if name in by_label:
                self.group_toggled.emit(repo_key,
                                        by_label[name]["group_key"], True)
                return
        self.group_toggled.emit(repo_key, mms[0]["group_key"], True)

    def update_check_states(self, states: dict) -> None:
        """Mirror tree state onto the visible rows (two-way sync, B side)."""
        for gk, row in self._rows.items():
            n, t = states.get(gk, (0, 0))
            if t and n == t:
                st = Qt.CheckState.Checked
            elif n:
                st = Qt.CheckState.PartiallyChecked
            else:
                st = Qt.CheckState.Unchecked
            if row.checkState(0) != st:
                with QSignalBlocker(self.tree):
                    row.setCheckState(0, st)

    def retranslate(self) -> None:
        self.lbl_repo.setText(i18n.tr("repo_label"))
        self.lbl_scope.setText(i18n.tr("scope_label"))
        self.tree.setHeaderLabels([i18n.tr("col_quant"), i18n.tr("size"),
                                   i18n.tr("col_fit")])
        for i in range(self.scope_combo.count()):
            if self.scope_combo.itemData(i) == "":
                self.scope_combo.setItemText(i, i18n.tr("scope_root"))
        # Rebuild dynamic rows so file counts, scope names, fit warnings and
        # MoE guidance all use the newly selected language.
        if self._current_repo in self._payloads:
            self._rebuild()
        else:
            self._refresh_fit_column()
        if self.empty.isVisible():
            self.empty.setText(i18n.tr("no_quant_scope"))
        self._resize_columns()

    # ------------------------------------------------------------ internal
    def _on_repo_changed(self, idx: int) -> None:
        rk = self.repo_combo.itemData(idx)
        if rk:
            self._current_repo = rk
            self._current_scope = ""      # reset to root on repo switch
            self._rebuild()

    def _on_scope_changed(self, idx: int) -> None:
        s = self.scope_combo.itemData(idx)
        if s is not None:
            self._current_scope = s
            self._rebuild()

    def _rebuild_repo_combo(self) -> None:
        with QSignalBlocker(self.repo_combo):
            self.repo_combo.clear()
            for rk, p in self._payloads.items():
                self.repo_combo.addItem(theme.ltr_isolate(p["title"]), rk)
            idx = list(self._payloads).index(self._current_repo) \
                if self._current_repo in self._payloads else 0
            self.repo_combo.setCurrentIndex(idx)

    def _rebuild(self) -> None:
        self.tree.clear()
        self._rows.clear()
        payload = self._payloads.get(self._current_repo)
        if payload is None:
            self.scope_combo.clear()
            self.empty.hide()
            return

        groups = [g for g in payload["groups"] if g["kind"] != "file"]
        # Version list = scopes that contain the MODEL itself (quant /
        # mmproj groups).  Sub-folder scopes that only hold "other" files
        # (e.g. lora/) would just clutter the version selector — those
        # files are picked in the raw tree.
        primary = [g for g in groups if g["kind"] in ("quant", "mmproj", "lora")]
        scope_src = primary if primary else groups
        scopes = sorted({g.get("scope", "") for g in scope_src},
                        key=lambda s: (s != "", s))
        with QSignalBlocker(self.scope_combo):
            self.scope_combo.clear()
            for s in scopes:
                self.scope_combo.addItem(
                    i18n.tr("scope_root") if s == "" else theme.ltr_isolate(s), s)
            if self._current_scope not in scopes:
                self._current_scope = scopes[0] if scopes else ""
            idx = scopes.index(self._current_scope) \
                if self._current_scope in scopes else 0
            self.scope_combo.setCurrentIndex(idx)

        rows = [g for g in groups
                if g.get("scope", "") == self._current_scope
                and g.get("kind") in ("quant", "mmproj", "lora", "other")]
        rows.sort(key=lambda g: (
            {"quant": 0, "lora": 1, "mmproj": 2, "other": 3}.get(g["kind"], 4),
            -g.get("rank", 0), -g["size"], g["base_label"]))
        for g in rows:
            row = QTreeWidgetItem()
            row.setText(0, theme.ltr_isolate(g["base_label"]))
            n = len(g["files"])
            row.setText(1, f"{i18n.fmt_size(g['size'])}  •  "
                           f"{i18n.tr('n_files', n=n)}")
            meta = {"repo_key": self._current_repo,
                    "group_key": g["group_key"], "scope": g.get("scope", ""),
                    "kind": g["kind"], "label": g["base_label"],
                    "fit": (g.get("fit_level", ""), g.get("badge", "")),
                    "warning": g.get("fit_warning", ""),
                    "moe_offload": g.get("fit_offload", False)}
            row.setData(0, ROLE_META, meta)
            row.setData(0, ROLE_KIND, "group")
            row.setFlags(Qt.ItemFlag.ItemIsEnabled |
                         Qt.ItemFlag.ItemIsUserCheckable)
            row.setCheckState(0, Qt.CheckState.Unchecked)
            color = _fit_color(g.get("fit_level", ""))
            if color:
                row.setForeground(2, QColor(color))
            self.tree.addTopLevelItem(row)
            self._rows[g["group_key"]] = row
        self._render_fit_rows()

        self.empty.setVisible(not rows)
        if not rows:
            self.empty.setText(i18n.tr("no_quant_scope"))
        self._resize_columns()
        if self._state_provider is not None:
            self.update_check_states(self._state_provider(self._current_repo))

    def _render_fit_rows(self) -> None:
        for row in self._rows.values():
            meta = row.data(0, ROLE_META) or {}
            level, badge = meta.get("fit", ("", ""))
            row.setText(2, _fit_text(level, badge, meta.get("warning", ""),
                                     meta.get("moe_offload", False)))

    def _refresh_fit_column(self) -> None:
        self._render_fit_rows()

    def _resize_columns(self) -> None:
        self.tree.setColumnWidth(0, 240)
        self.tree.setColumnWidth(1, 160)
        self.tree.setColumnWidth(2, 230)

    # ------------------------------------------------------------- toggle
    def toggle_index(self, index) -> None:
        row = self.tree.itemFromIndex(index)
        if row is None or not (row.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return
        meta = row.data(0, ROLE_META) or {}
        checked = row.checkState(0) != Qt.CheckState.Checked
        # immediate visual feedback; the host view echoes the real state back
        with QSignalBlocker(self.tree):
            row.setCheckState(0, Qt.CheckState.Checked if checked
                              else Qt.CheckState.Unchecked)
        self.group_toggled.emit(meta.get("repo_key", ""),
                                meta.get("group_key", ""), checked)


# ---------------------------------------------------------------------------
# Composite: both panels side by side with two-way sync
# ---------------------------------------------------------------------------

class DownloadFilesView(QWidget):
    """Replaces the old single FileTreePanel:
         left/right = RawFileTreePanel (real repo tree)
         other side = QuantPickerPanel (quants + recommendations)
       API-compatible with what MainWindow already calls."""

    selection_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.raw = RawFileTreePanel()
        self.picker = QuantPickerPanel()
        self.splitter.addWidget(self.raw)
        self.splitter.addWidget(self.picker)
        self.splitter.setStretchFactor(0, 11)
        self.splitter.setStretchFactor(1, 9)
        self.splitter.setSizes([580, 460])
        lay.addWidget(self.splitter, 1)

        self.raw.selection_changed.connect(self._on_raw_change)
        self.picker.group_toggled.connect(self._on_group_toggled)
        self.picker.set_state_provider(self._states_for)

    # ------------------------------------------------------------- wiring
    def _states_for(self, repo_key: str) -> dict:
        return self.raw.group_states(repo_key)

    def _on_raw_change(self, counts) -> None:
        rk = self.picker.current_repo()
        if rk:
            self.picker.update_check_states(self.raw.group_states(rk))
        self.selection_changed.emit(counts)

    def _on_group_toggled(self, repo_key: str, group_key: str,
                          checked: bool) -> None:
        # raw.set_group_state emits raw.selection_changed, which refreshes
        # the picker rows and re-emits selection_changed — no double work
        self.raw.set_group_state(repo_key, group_key, checked)

    # ------------------------------------------------- FileTreePanel API
    def add_repo(self, repo_key: str, title: str, info: dict,
                 groups: list) -> None:
        self.raw.add_repo(repo_key, title, info, groups)
        self.picker.add_repo(repo_key, title, info, groups)

    def clear_all(self) -> None:
        self.raw.clear_all()
        self.picker.clear_all()

    def selection(self) -> tuple:
        return self.raw.selection()

    def selected_by_repo(self) -> list:
        return self.raw.selected_by_repo()

    def repo_items(self) -> dict:
        return self.raw.repo_items()

    def remove_repo(self, repo_key: str) -> None:
        self.raw.remove_repo(repo_key)
        self.picker.drop_repo(repo_key)

    def check_quant_group(self, repo_key: str, quant_hint: str) -> bool:
        return self.picker.check_quant_group(repo_key, quant_hint)

    def auto_pick_mmproj(self, repo_key: str) -> None:
        self.picker.auto_pick_mmproj(repo_key)

    def set_mmproj_preference(self, preference: str) -> None:
        self.picker.set_mmproj_preference(preference)

    def retranslate(self) -> None:
        self.raw.set_header_labels()
        self.picker.retranslate()


# ---------------------------------------------------------------------------
# Queue panel (in-place row updates — fix #21)
# ---------------------------------------------------------------------------

class QueuePanel(QTreeWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LeftToRight)
        self.setColumnCount(8)
        self.setHeaderLabels(["", "", "", "", "", "", "", ""])
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._task_rows: dict = {}
        self._file_rows: dict = {}     # (tid, path) -> (last_done, last_state)
        self._verify_rows: dict = {}   # (tid, path) -> latest verification record

    def headers(self) -> None:
        self.setHeaderLabels([
            i18n.tr("repo"), i18n.tr("files"), i18n.tr("size"),
            i18n.tr("progress"), i18n.tr("speed"), i18n.tr("eta"),
            i18n.tr("status"), i18n.tr("sha256")])
        self.setColumnWidth(0, 300)
        self.setColumnWidth(1, 70)
        self.setColumnWidth(2, 110)
        self.setColumnWidth(3, 110)
        self.setColumnWidth(4, 100)
        self.setColumnWidth(5, 90)
        self.setColumnWidth(6, 160)
        self.setColumnWidth(7, 145)

    def rebuild(self, tasks: list) -> None:
        """Full rebuild ONLY on add/remove/reorder (not on progress ticks)."""
        with QSignalBlocker(self):
            self.clear()
            self._task_rows.clear()
            self._file_rows.clear()
            self._verify_rows.clear()
            for t in tasks:
                item = QTreeWidgetItem()
                item.setData(0, ROLE_META, {"task_id": t.id})
                item.setText(0, theme.ltr_isolate(f"{t.repo_id}  ({t.revision})"))
                item.setText(1, str(len(t.files)))
                item.setText(2, i18n.fmt_size(t.total_size))
                item.setText(3, f"{t.progress:.1f}%")
                item.setText(4, i18n.fmt_speed(t.speed))
                item.setText(5, i18n.fmt_eta(t.eta))
                item.setText(6, self.state_text(t))
                item.setText(7, self.verification_summary(t.files))
                self._color_status(item, t)
                self.addTopLevelItem(item)
                self._task_rows[t.id] = item
                for f in t.files:
                    child = QTreeWidgetItem()
                    child.setText(0, "    " + theme.ltr_isolate(f.path))
                    child.setText(1, "")
                    child.setText(2, i18n.fmt_size(f.size))
                    child.setText(3, f"{f.progress:.0f}%")
                    child.setText(6, self.file_state_text(f))
                    child.setText(7, self.verification_text(f))
                    self._color_verification(child, f)
                    child.setData(0, ROLE_META, {"task_id": t.id, "path": f.path})
                    item.addChild(child)
                    self._file_rows[(t.id, f.path)] = (f.done_bytes, f.state)
                    self._verify_rows[(t.id, f.path)] = {
                        "path": f.path,
                        "state": self._verify_value(f, "state", "not_requested"),
                        "progress": self._verify_progress(f),
                        "error": self._verify_value(f, "verify_error", "") or
                                 self._verify_value(f, "error", "") or "",
                    }
        self.headers()

    def update_rows(self, snapshots: list) -> None:
        """Update rows in place, including verification-only snapshots.

        SHA progress is emitted independently of download progress.  A partial
        snapshot therefore must not require download fields, or clear the
        verification text of rows which were not included in that snapshot.
        """
        for snap in snapshots:
            tid = snap["id"]
            item = self._task_rows.get(tid)
            if item is None:
                continue

            if "progress" in snap:
                item.setText(3, f"{snap['progress']:.1f}%")
            if "speed" in snap:
                item.setText(4, i18n.fmt_speed(snap["speed"]))
            if "eta" in snap:
                item.setText(5, i18n.fmt_eta(snap["eta"]))
            if "state" in snap:
                item.setText(6, self.state_text(snap))
                self._color_status(item, snap)

            verify_rows = snap.get("file_verify")
            if verify_rows is not None:
                for record in verify_rows:
                    path = record.get("path", "")
                    self._verify_rows[(tid, path)] = record
                # Keep a task-wide summary even when this is only one file's
                # verification update.  Rebuild initializes the other rows.
                records = []
                for i in range(item.childCount()):
                    meta = item.child(i).data(0, ROLE_META) or {}
                    record = self._verify_rows.get((tid, meta.get("path")))
                    if record is not None:
                        records.append(record)
                item.setText(7, self.verification_summary(records or verify_rows))

            files = snap.get("files")
            if files is not None:
                for row_idx, f in enumerate(files):
                    path, size, done, state, prog = f
                    key = (tid, path)
                    child = item.child(row_idx)
                    if child is None:
                        # Be tolerant of a changed file order after a queue reload.
                        for i in range(item.childCount()):
                            meta = item.child(i).data(0, ROLE_META) or {}
                            if meta.get("path") == path:
                                child = item.child(i)
                                break
                    if child is None:
                        continue
                    child.setText(3, f"{prog:.0f}%")
                    child.setText(6, self.file_state_text({"state": state}))
                    self._file_rows[key] = (done, state)

            # Verification records are keyed by path, so they can be applied
            # without a parallel ``files`` array in the snapshot.
            if verify_rows is not None:
                for i in range(item.childCount()):
                    child = item.child(i)
                    meta = child.data(0, ROLE_META) or {}
                    verify = self._verify_rows.get((tid, meta.get("path")))
                    if verify is None:
                        continue
                    child.setText(7, self.verification_text(verify))
                    self._color_verification(child, verify)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _verify_value(file_or_record, key: str, default=None):
        if isinstance(file_or_record, dict):
            return file_or_record.get(key, default)
        if key == "state":
            return getattr(file_or_record, "verify_state", default)
        return getattr(file_or_record, key, default)

    def _verify_progress(self, file_or_record) -> float:
        if isinstance(file_or_record, dict):
            value = file_or_record.get("progress",
                           file_or_record.get("verify_progress", 0))
        else:
            value = getattr(file_or_record, "verify_progress", 0)
        if callable(value):
            value = value()
        return float(value or 0)

    def verification_text(self, file_or_record) -> str:
        state = self._verify_value(file_or_record, "state", "not_requested") or "not_requested"
        if state == "verifying":
            return i18n.tr("verify_verifying", pct=self._verify_progress(file_or_record))
        return {
            "pending": i18n.tr("verify_pending"),
            "verified": i18n.tr("verify_verified"),
            "failed": i18n.tr("verify_failed"),
            "disabled": i18n.tr("verify_disabled"),
            "unavailable": i18n.tr("verify_unavailable"),
            "skipped_large": i18n.tr("verify_skipped_large"),
        }.get(state, i18n.tr("verify_not_requested"))

    def verification_summary(self, files) -> str:
        records = list(files or [])
        states = [self._verify_value(f, "state", "not_requested") or "not_requested"
                  for f in records]
        if "failed" in states:
            return i18n.tr("verify_failed")
        if "verifying" in states:
            progress = [self._verify_progress(f) for f in records
                        if self._verify_value(f, "state", "") == "verifying"]
            return i18n.tr("verify_verifying", pct=max(progress or [0]))
        if "pending" in states:
            return i18n.tr("verify_pending")
        if states and all(state == "verified" for state in states):
            return i18n.tr("verify_verified")
        if "skipped_large" in states:
            return i18n.tr("verify_skipped_large")
        if "disabled" in states:
            return i18n.tr("verify_disabled")
        if "unavailable" in states:
            return i18n.tr("verify_unavailable")
        return i18n.tr("verify_not_requested")

    def _color_verification(self, item, file_or_record) -> None:
        state = self._verify_value(file_or_record, "state", "not_requested")
        color = {
            "verified": theme.COLOR_GREEN,
            "failed": theme.COLOR_RED,
            "verifying": theme.COLOR_YELLOW,
            "pending": theme.COLOR_YELLOW,
            "skipped_large": theme.COLOR_YELLOW,
        }.get(state, theme.COLOR_MUTED)
        item.setForeground(7, QColor(color))
        error = self._verify_value(file_or_record, "verify_error", "") or \
            self._verify_value(file_or_record, "error", "") or ""
        item.setToolTip(7, theme.ltr_isolate(error) if error else "")

    def state_text(self, t) -> str:
        state = t["state"] if isinstance(t, dict) else t.state
        base = i18n.tr("state_" + state)
        note = (t.get("note") if isinstance(t, dict) else t.note) or ""
        err = (t.get("error") if isinstance(t, dict) else t.error) or ""
        if note == "outside_schedule":
            base += " • " + i18n.tr("note_outside_schedule")
        if err and state in ("Failed", "SpaceError"):
            base += "\n" + theme.ltr_isolate(err)
        return base

    def file_state_text(self, f) -> str:
        st = f["state"] if isinstance(f, dict) else f.state
        return {"pending": i18n.tr("state_Waiting"),
                "downloading": i18n.tr("state_Running"),
                "completed": i18n.tr("state_Completed"),
                "failed": i18n.tr("state_Failed"),
                "skipped": i18n.tr("state_Paused")}.get(st, st)

    def _color_status(self, item, t) -> None:
        state = t["state"] if isinstance(t, dict) else t.state
        color = {"Completed": theme.COLOR_GREEN, "Running": theme.COLOR_ACCENT,
                 "Failed": theme.COLOR_RED, "SpaceError": theme.COLOR_RED,
                 "Pausing": theme.COLOR_YELLOW}.get(state, theme.COLOR_MUTED)
        item.setForeground(6, QColor(color))

    def contextMenuEvent(self, event) -> None:
        item = self.itemAt(event.pos())
        menu = QMenu(self)
        acts = {}
        for key in ("start", "pause", "retry", "move_up", "move_down",
                    "remove", "remove_incomplete", "open_folder",
                    "rebuild_link", "check_updates"):
            acts[key] = menu.addAction(i18n.tr(key))
        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        tid = None
        if item is not None:
            meta = item.data(0, ROLE_META) or {}
            tid = meta.get("task_id")
            if not tid and item.parent() is not None:
                tid = (item.parent().data(0, ROLE_META) or {}).get("task_id")
        for key, act in acts.items():
            if act is chosen:
                self.window().on_queue_action(key, tid)
                break


# ---------------------------------------------------------------------------
# Search panel (professional feature #1)
# ---------------------------------------------------------------------------

class SearchPanel(QWidget):
    open_repo = Signal(str, str, str)     # repo_id, repo_type, revision

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText(i18n.tr("search_placeholder"))
        self.gguf = QCheckBox(i18n.tr("search_gguf"))
        self.gguf.setChecked(True)
        self.btn = QPushButton(i18n.tr("search_btn"))
        self.btn.setObjectName("primary")
        top.addWidget(self.query, 1)
        top.addWidget(self.gguf)
        top.addWidget(self.btn)
        lay.addLayout(top)

        self.query.setLayoutDirection(Qt.LeftToRight)
        self.results = QTreeWidget()
        self.results.setLayoutDirection(Qt.LeftToRight)
        self.results.setColumnCount(5)
        self.results.setHeaderLabels([
            i18n.tr("repo"), i18n.tr("col_downloads"), i18n.tr("col_likes"),
            i18n.tr("license"), i18n.tr("gated")])
        self.results.setColumnWidth(0, 380)
        self.results.setColumnWidth(1, 110)
        self.results.setColumnWidth(2, 80)
        self.results.setColumnWidth(3, 140)
        self.results.setColumnWidth(4, 90)
        self.results.setAlternatingRowColors(True)
        lay.addWidget(self.results, 1)

        bottom = QHBoxLayout()
        self.btn_open = QPushButton(i18n.tr("open_in_download"))
        self.btn_open.setObjectName("primary")
        self.btn_web = QPushButton(i18n.tr("open_web"))
        bottom.addStretch(1)
        bottom.addWidget(self.btn_web)
        bottom.addWidget(self.btn_open)
        lay.addLayout(bottom)

        self.btn.clicked.connect(self._search_requested)
        self.query.returnPressed.connect(self._search_requested)
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_web.clicked.connect(self._open_web)
        self.results.itemDoubleClicked.connect(lambda *_: self._open_selected())

    def _search_requested(self):
        self.window().on_search(self.query.text().strip(),
                                self.gguf.isChecked())

    def _open_selected(self):
        item = self.results.currentItem()
        if item:
            self.open_repo.emit(item.data(0, Qt.ItemDataRole.UserRole),
                                "model", "main")

    def _open_web(self):
        item = self.results.currentItem()
        if item:
            repo_id = item.data(0, Qt.ItemDataRole.UserRole)
            self.window().open_browser(
                f"https://huggingface.co/{repo_id}")

    def set_results(self, results: list) -> None:
        self.results.clear()
        for m in results:
            item = QTreeWidgetItem()
            item.setText(0, theme.ltr_isolate(m["id"]))
            item.setText(1, f"{m.get('downloads', 0):,}")
            item.setText(2, f"{m.get('likes', 0):,}")
            item.setText(3, m.get("license", "") or "-")
            item.setText(4, "•" if m.get("gated") else "")
            item.setData(0, Qt.ItemDataRole.UserRole, m["id"])
            self.results.addTopLevelItem(item)

    def retranslate(self) -> None:
        self.query.setPlaceholderText(i18n.tr("search_placeholder"))
        self.gguf.setText(i18n.tr("search_gguf"))
        self.btn.setText(i18n.tr("search_btn"))
        self.btn_open.setText(i18n.tr("open_in_download"))
        self.btn_web.setText(i18n.tr("open_web"))
        self.results.setHeaderLabels([
            i18n.tr("repo"), i18n.tr("col_downloads"), i18n.tr("col_likes"),
            i18n.tr("license"), i18n.tr("gated")])
