"""Qt glue for TRACE proposals: a small non-modal window listing pending
proposals, with "Open in form" and "Dismiss". See ``trace_proposals.py``.

Polling is a plain QTimer on the GUI thread (a directory signature check
every few seconds; files are only re-read when it changes). Nothing here can
run or queue a plan: "Open in form" only calls the plan form's
``load_from_command``; the user presses the normal Run / Queue button."""
from __future__ import annotations

from PyQt5 import QtCore, QtWidgets

from . import config
from . import trace_proposals as tp

POLL_MS = 3000


class TraceProposalsWindow(QtWidgets.QDialog):
    countChanged = QtCore.pyqtSignal(int)

    def __init__(self, runner, parent=None, log=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("TRACE proposals")
        self.setModal(False)
        self.resize(560, 420)
        self._runner = runner
        self._log = log or (lambda msg: None)
        self._proposals: list[tp.Proposal] = []
        self._sig: tuple | None = None
        self._dir: str | None = None
        self._logged: set[str] = set()

        lay = QtWidgets.QVBoxLayout(self)
        self._dir_label = QtWidgets.QLabel()
        self._dir_label.setWordWrap(True)
        lay.addWidget(self._dir_label)
        self._list = QtWidgets.QListWidget()
        self._list.currentRowChanged.connect(self._on_select)
        lay.addWidget(self._list, 1)
        self._detail = QtWidgets.QPlainTextEdit()
        self._detail.setReadOnly(True)
        lay.addWidget(self._detail, 2)
        row = QtWidgets.QHBoxLayout()
        self._open_btn = QtWidgets.QPushButton("Open in form")
        self._open_btn.setToolTip(
            "Load this plan and its parameters into the Plan form. Nothing is "
            "run or queued -- press Run / Add to Queue yourself."
        )
        self._open_btn.clicked.connect(self._open_in_form)
        self._dismiss_btn = QtWidgets.QPushButton("Dismiss")
        self._dismiss_btn.setToolTip("Move the proposal file to the done/ subfolder.")
        self._dismiss_btn.clicked.connect(self._dismiss)
        row.addStretch(1)
        row.addWidget(self._open_btn)
        row.addWidget(self._dismiss_btn)
        lay.addLayout(row)

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self.poll)
        self._on_select(-1)

    # ── lifecycle ─────────────────────────────────────────────────────────
    def start(self) -> None:
        self._sig = None
        self.poll()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._proposals = []
        self._list.clear()
        self.countChanged.emit(0)

    def pending_count(self) -> int:
        return len(self._proposals)

    # ── polling ───────────────────────────────────────────────────────────
    def poll(self) -> None:
        directory = tp.proposals_dir(config.get("trace_proposals_dir"))
        if directory != self._dir:
            self._dir, self._sig = directory, None
            self._dir_label.setText(f"Watching: {directory}")
        sig = tp.signature(directory)
        if sig == self._sig:
            return
        self._sig = sig

        def log(msg: str) -> None:
            if msg not in self._logged:  # one line per bad file, not per poll
                self._logged.add(msg)
                self._log(msg)

        current = self._current_id()
        self._proposals = tp.scan(directory, log)
        self._list.blockSignals(True)
        self._list.clear()
        for p in self._proposals:
            self._list.addItem(f"{p.plan_name}  --  {p.created}  [{p.id}]")
        self._list.blockSignals(False)
        idx = next((i for i, p in enumerate(self._proposals) if p.id == current), -1)
        if idx < 0 and self._proposals:
            idx = 0
        self._list.setCurrentRow(idx)
        self._on_select(idx)
        self.countChanged.emit(len(self._proposals))

    def _current_id(self) -> str | None:
        p = self._selected()
        return p.id if p else None

    def _selected(self) -> tp.Proposal | None:
        i = self._list.currentRow()
        return self._proposals[i] if 0 <= i < len(self._proposals) else None

    # ── selection / actions ───────────────────────────────────────────────
    def _on_select(self, _row: int) -> None:
        p = self._selected()
        self._dismiss_btn.setEnabled(p is not None)
        if p is None:
            self._open_btn.setEnabled(False)
            self._detail.setPlainText("No pending TRACE proposals.")
            return
        known = self._runner.has_plan(p.plan_name)
        self._open_btn.setEnabled(known)
        lines = [f"Plan: {p.plan_name}", f"Created: {p.created}   Source: {p.source}"]
        if not known:
            lines += ["", f"Plan '{p.plan_name}' is not available in the active profile "
                      "(or its file is not checked), so it cannot be opened in the form."]
        lines += ["", "Parameters:"] + [f"  {k} = {v!r}" for k, v in p.params.items()]
        if p.re_line:
            lines += ["", "RE line (read-only):", f"  {p.re_line}"]
        if p.rationale:
            lines += ["", "Rationale:", p.rationale]
        if p.notes:
            lines += ["", "Notes:", p.notes]
        self._detail.setPlainText("\n".join(lines))

    def _open_in_form(self) -> None:
        p = self._selected()
        if p is None or not self._runner.has_plan(p.plan_name):
            return
        self._runner.load_from_command(tp.build_command(p))
        widgets = getattr(self._runner, "_param_widgets", {})
        missing = [k for k in p.params if k not in widgets]
        if missing:
            QtWidgets.QMessageBox.information(
                self, "TRACE proposals",
                "These parameters are not in the plan form and were not set: "
                + ", ".join(missing),
            )
        if p.notes and hasattr(self._runner, "_notes"):
            self._runner._notes.setPlainText(p.notes)
        self._finish(p)

    def _dismiss(self) -> None:
        p = self._selected()
        if p is not None:
            self._finish(p)

    def _finish(self, p: tp.Proposal) -> None:
        try:
            tp.mark_done(p)
        except OSError as exc:
            self._log(f"TRACE proposals: could not move {p.path} to done/: {exc}")
        self._sig = None
        self.poll()
