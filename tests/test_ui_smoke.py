# -*- coding: utf-8 -*-
"""Optional Qt smoke tests (run on Windows CI; skipped without libGL)."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

try:
    from PySide6.QtWidgets import QApplication
except ImportError as exc:
    pytest.skip(f"Qt/libGL is not available: {exc}", allow_module_level=True)

from hfd import config
from hfd.tasks import FileSpec, Task
from hfd.ui.dialogs import ConflictDialog, SettingsDialog
from hfd.ui.widgets import DownloadFilesView, QueuePanel, ROLE_META


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_settings_and_conflict_dialogs(app):
    dialog = SettingsDialog(config.defaults())
    assert dialog.result_cfg()["language"] == "fa"
    assert "token" not in dialog.result_cfg()
    conflict = ConflictDialog("model.gguf", 10, 20)
    conflict.reject()
    assert conflict.decision == "skip"
    dialog.close()
    conflict.close()


def test_file_and_queue_widgets_smoke(app):
    groups = [{
        "kind": "quant", "label": "Q4_K_M", "base_label": "Q4_K_M",
        "scope": "", "group_key": "quant|root|Q4_K_M", "rank": 64,
        "size": 10, "files": [{"path": "x-Q4_K_M.gguf", "size": 10,
                               "sha256": ""}],
    }]
    view = DownloadFilesView()
    view.add_repo("model:o/r@main", "o/r", {}, groups)
    assert view.selection() == (0, 0)
    view.close()

    task = Task("o/r", files=[FileSpec("x.gguf", 10)], task_id="ui-task")
    panel = QueuePanel()
    panel.rebuild([task])
    panel.update_rows([task.snapshot()])
    assert panel.topLevelItem(0).text(3)
    assert panel.topLevelItem(0).child(0).data(0, ROLE_META)["task_id"] == "ui-task"
    panel.close()
