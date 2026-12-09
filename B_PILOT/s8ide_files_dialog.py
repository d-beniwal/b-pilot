"""Qt editor for 8-ID-E experiment config files (s8ide profile only).

A non-modal window to design an experiment in ``measurement_info.yaml`` +
``sample_info.yaml``: tables for runs / protocols / samples, the raw YAML
text, an expanded preview with the estimated time, an offline pre-check, a
dry run in the kernel (8id-bits' own validators), save with a diff + backup,
and "Use in plan form", which puts the two paths into
``run_measurement_info``'s parameters. It never runs a plan itself -- the user
presses the normal Run button, which goes through :func:`confirm_run`.

The model (parsing, checks, expansion, comment-preserving edits) lives in
``s8ide_files.py``. See ``.context/s8ide_yaml/PLAN.md``.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile

from PyQt5 import QtCore, QtGui, QtWidgets

from . import config
from . import s8ide_files as F
from . import style as S

DEBOUNCE_MS = 400
_INHERITED = QtCore.Qt.UserRole + 1

# ── small helpers ────────────────────────────────────────────────────────────


def _mono() -> QtGui.QFont:
    f = QtGui.QFont(S.MONO_FAMILIES[0])
    f.setStyleHint(QtGui.QFont.Monospace)
    return f


def _item(text: str, editable: bool = True, tip: str = "") -> QtWidgets.QTableWidgetItem:
    it = QtWidgets.QTableWidgetItem(text)
    flags = QtCore.Qt.ItemIsSelectable | QtCore.Qt.ItemIsEnabled
    if editable:
        flags |= QtCore.Qt.ItemIsEditable
    it.setFlags(flags)
    if tip:
        it.setToolTip(tip)
    return it


def split_list(text: str) -> list[str]:
    """``"a, b ,c"`` -> ``["a", "b", "c"]`` (empty items dropped)."""
    return [t.strip() for t in (text or "").split(",") if t.strip()]


class _PickListEditor(QtWidgets.QWidget):
    """Ordered comma-separated list with a drop-down of the names that exist.

    Ticking a name in the drop-down appends it to the end of the list (the
    order is the run order); unticking removes it. The text stays editable, so
    a name that is not defined yet can still be typed (the checks flag it).
    ``choices`` is ``[(value, label), ...]``.
    """

    def __init__(self, choices, parent=None) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(True)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.edit = QtWidgets.QLineEdit(self)
        self.edit.setFrame(False)
        lay.addWidget(self.edit, 1)
        self.button = QtWidgets.QToolButton(self)
        self.button.setText("\u25be")
        self.button.setToolTip("Pick from the defined names: tick = add to the end, untick = remove. "
                                "The list stays open while you tick; click outside or press Esc to close.")
        self.button.setFocusPolicy(QtCore.Qt.NoFocus)
        self.button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.button.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")
        lay.addWidget(self.button)
        self.setFocusProxy(self.edit)
        self.menu = QtWidgets.QMenu(self)
        self.button.setMenu(self.menu)
        self.menu.aboutToShow.connect(self._fill_menu)
        self.menu.aboutToHide.connect(self._refocus)
        self.boxes: dict = {}
        self._choices = list(choices)

    def _fill_menu(self) -> None:
        """Rebuild the list each time it opens. Each name is a real QCheckBox in
        a QWidgetAction, so clicking it does not close the menu (several names
        can be ticked in one go); click outside or press Esc to close."""
        self.menu.clear()
        self.boxes = {}
        current = split_list(self.edit.text())
        if not self._choices:
            a = self.menu.addAction("(none defined)")
            a.setEnabled(False)
        widest = 0
        for value, label in self._choices:
            holder = QtWidgets.QWidget()   # no parent: the QWidgetAction owns it (one owner)
            hl = QtWidgets.QHBoxLayout(holder)
            hl.setContentsMargins(S.px(8), S.px(3), S.px(12), S.px(3))
            cb = QtWidgets.QCheckBox(label, holder)
            cb.setChecked(value in current)
            cb.toggled.connect(lambda on, v=value: self.toggle(v, on))
            hl.addWidget(cb)
            act = QtWidgets.QWidgetAction(self.menu)
            act.setDefaultWidget(holder)
            self.menu.addAction(act)
            self.boxes[value] = cb
            widest = max(widest, holder.sizeHint().width())
        unknown = [t for t in current if t not in {c[0] for c in self._choices}]
        if unknown:
            self.menu.addSeparator()
            a = self.menu.addAction("not defined: " + ", ".join(unknown))
            a.setEnabled(False)
            widest = max(widest, self.menu.fontMetrics().horizontalAdvance(a.text()) + S.px(40))
        # As wide as the longest entry needs (never truncated), at least the cell's width.
        self.menu.setMinimumWidth(max(widest + S.px(8), self.width()))

    def _refocus(self) -> None:
        # Deferred: the menu may be closing because the table is moving on
        # (editor about to be committed and deleted) -- don't steal focus then.
        QtCore.QTimer.singleShot(0, self._refocus_now)

    def _refocus_now(self) -> None:
        try:
            if self.isVisible() and QtWidgets.QApplication.focusWidget() in (None, self, self.button):
                self.edit.setFocus()
        except RuntimeError:   # editor already committed and deleted
            pass

    def toggle(self, value: str, on: bool) -> None:
        items = split_list(self.edit.text())
        if on and value not in items:
            items.append(value)
        elif not on:
            items = [t for t in items if t != value]
        self.edit.setText(", ".join(items))
        if not self.menu.isVisible():
            self.edit.setFocus()

    def text(self) -> str:
        return self.edit.text()

    def setText(self, text: str) -> None:  # noqa: N802
        self.edit.setText(text)


class _ComboDelegate(QtWidgets.QStyledItemDelegate):
    """Editable combo for columns with a known vocabulary (detector, mode...).
    ``options(row, col) -> list[str]`` is asked each time the editor opens.
    ``picks(row, col) -> [(value, label)] | None`` turns a column into an
    ordered multi-pick list (:class:`_PickListEditor`)."""

    def __init__(self, options, parent=None, picks=None) -> None:
        super().__init__(parent)
        self._options = options
        self._picks = picks

    def createEditor(self, parent, option, index):  # noqa: N802
        choices = self._picks(index.row(), index.column()) if self._picks else None
        if choices is not None:
            return _PickListEditor(choices, parent)
        opts = self._options(index.row(), index.column())
        if not opts:
            return super().createEditor(parent, option, index)
        cb = QtWidgets.QComboBox(parent)
        cb.setEditable(True)
        cb.addItems(opts)
        return cb

    def setEditorData(self, editor, index):  # noqa: N802
        if isinstance(editor, _PickListEditor):
            editor.setText(index.data(QtCore.Qt.EditRole) or "")
        elif isinstance(editor, QtWidgets.QComboBox):
            editor.setCurrentText(index.data(QtCore.Qt.EditRole) or "")
        else:
            super().setEditorData(editor, index)

    def setModelData(self, editor, model, index):  # noqa: N802
        if isinstance(editor, _PickListEditor):
            model.setData(index, ", ".join(split_list(editor.text())), QtCore.Qt.EditRole)
        elif isinstance(editor, QtWidgets.QComboBox):
            model.setData(index, editor.currentText(), QtCore.Qt.EditRole)
        else:
            super().setModelData(editor, model, index)


class _TablePage(QtWidgets.QWidget):
    """A table plus a row of action buttons."""

    def __init__(self, buttons: list[tuple[str, str, object]], parent=None) -> None:
        super().__init__(parent)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 0)
        self.table = QtWidgets.QTableWidget()
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.table, 1)
        row = QtWidgets.QHBoxLayout()
        self.buttons: list[QtWidgets.QPushButton] = []
        for text, tip, slot in buttons:
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            row.addWidget(b)
            self.buttons.append(b)
        row.addStretch(1)
        lay.addLayout(row)

    def set_editable(self, on: bool) -> None:
        self.table.setEditTriggers(
            QtWidgets.QAbstractItemView.DoubleClicked
            | QtWidgets.QAbstractItemView.EditKeyPressed
            | QtWidgets.QAbstractItemView.AnyKeyPressed
            if on else QtWidgets.QAbstractItemView.NoEditTriggers)
        for b in self.buttons:
            b.setEnabled(on)

    def selected_row(self) -> int:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return rows[0].row() if rows else self.table.currentRow()


# ── the window ───────────────────────────────────────────────────────────────


class S8ideFilesDialog(QtWidgets.QDialog):
    """Design / check / save the two 8-ID-E experiment files."""

    def __init__(self, runner, console, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Experiment files (8-ID-E)")
        self.setModal(False)
        self.resize(S.px(1100), S.px(720))
        self._runner = runner
        self._console = console
        self._modes = dict(F.KNOWN_MODES)
        self._modes_source = "offline table (8id-bits main)"
        self._disk = {"measurement": None, "sample": None}   # text on disk (None = new)
        self._docs: dict[str, F.EditDoc | None] = {"measurement": None, "sample": None}
        self._report: F.Report | None = None
        self._kernel: dict | None = None    # last kernel dry-run result
        self._loading = False
        self._tmpdir: str | None = None
        self._problems: list[str] = []

        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(DEBOUNCE_MS)
        self._timer.timeout.connect(self._on_text_settled)
        # Table edits rebuild the tables on the next event-loop turn, never
        # inside the item view's commitData (that deletes the open editor
        # under the view's feet -- a hard crash with composite editors).
        self._rebuild = QtCore.QTimer(self)
        self._rebuild.setSingleShot(True)
        self._rebuild.setInterval(0)
        self._rebuild.timeout.connect(self._refresh_all)

        self._build_ui()
        self.open_files(*self.default_paths())

    # ── UI ───────────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        lay = QtWidgets.QVBoxLayout(self)

        grid = QtWidgets.QGridLayout()
        self._path = {}
        for r, (which, label) in enumerate((("measurement", "Measurement file"),
                                             ("sample", "Sample file"))):
            grid.addWidget(QtWidgets.QLabel(label + ":"), r, 0)
            le = QtWidgets.QLineEdit()
            le.setPlaceholderText(f"path to {F.DEFAULT_FILES['serial' if r == 0 else 'sample']}")
            le.returnPressed.connect(self._reload_from_paths)
            self._path[which] = le
            grid.addWidget(le, r, 1)
            b = QtWidgets.QPushButton("Browse…")
            b.clicked.connect(lambda _=False, w=which: self._browse(w))
            grid.addWidget(b, r, 2)
        reload_btn = QtWidgets.QPushButton("Open")
        reload_btn.setToolTip("Load the two files above (unsaved edits are discarded).")
        reload_btn.clicked.connect(self._reload_from_paths)
        grid.addWidget(reload_btn, 0, 3, 2, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        self._banner = QtWidgets.QLabel("")
        self._banner.setWordWrap(True)
        self._banner.setVisible(False)
        lay.addWidget(self._banner)

        self._tabs = QtWidgets.QTabWidget()
        lay.addWidget(self._tabs, 1)

        # Preview tab
        prev = QtWidgets.QWidget()
        pl = QtWidgets.QVBoxLayout(prev)
        pl.setContentsMargins(0, 4, 0, 0)
        self._summary = QtWidgets.QLabel("")
        self._summary.setWordWrap(True)
        self._summary.setTextFormat(QtCore.Qt.RichText)
        pl.addWidget(self._summary)
        split = S.Splitter(QtCore.Qt.Vertical)
        S.configure_splitter(split)
        self._preview = QtWidgets.QTableWidget()
        self._preview.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self._preview.setAlternatingRowColors(True)
        self._preview.verticalHeader().setVisible(False)
        self._preview.horizontalHeader().setStretchLastSection(True)
        split.addWidget(self._preview)
        self._issues = QtWidgets.QListWidget()
        self._issues.setWordWrap(True)
        self._issues.setToolTip("Double-click to jump to the line in the file.")
        self._issues.itemDoubleClicked.connect(self._jump_to_issue)
        split.addWidget(self._issues)
        split.setSizes([S.px(380), S.px(160)])
        pl.addWidget(split, 1)
        self._tabs.addTab(prev, "Preview + checks")

        # Structured tables
        self._runs = _TablePage([
            ("Add run", "Append a run block (samples x protocols).", self._add_run),
            ("Delete run", "Remove the selected run block.", self._delete_run),
        ])
        self._protocols = _TablePage([
            ("Duplicate", "Copy the selected protocol under a new name.", self._dup_protocol),
            ("Delete", "Remove the selected protocol from the library.", self._delete_protocol),
        ])
        self._samples = _TablePage([
            ("Add sample", "Copy the selected sample into the next free sample_<N>.", self._add_sample),
            ("Delete", "Remove the selected sample.", self._delete_sample),
        ])
        self._runs.table.itemChanged.connect(self._on_run_item)
        self._protocols.table.itemChanged.connect(self._on_protocol_item)
        self._samples.table.itemChanged.connect(self._on_sample_item)
        self._protocols.table.setItemDelegate(_ComboDelegate(self._protocol_options, self))
        self._runs.table.setItemDelegate(_ComboDelegate(self._run_options, self, picks=self._run_picks))
        self._tabs.addTab(self._runs, "Runs")
        self._tabs.addTab(self._protocols, "Protocols")
        self._tabs.addTab(self._samples, "Samples")

        # Raw text
        self._text = {}
        for which, title in (("measurement", "measurement YAML"), ("sample", "sample YAML")):
            ed = QtWidgets.QPlainTextEdit()
            ed.setFont(_mono())
            ed.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
            ed.textChanged.connect(lambda w=which: self._on_text_edited(w))
            self._text[which] = ed
            self._tabs.addTab(ed, title)

        # Buttons
        row = QtWidgets.QHBoxLayout()
        self._dry_btn = QtWidgets.QPushButton("Dry run in kernel")
        self._dry_btn.setToolTip(
            "Validate with 8id-bits' own functions in the running kernel (moves nothing). "
            "Uses a temporary copy of the current text, so unsaved edits are included.")
        self._dry_btn.clicked.connect(self._kernel_dry_run)
        row.addWidget(self._dry_btn)
        self._hw_cb = QtWidgets.QCheckBox("check hardware")
        self._hw_cb.setToolTip("Also check the detectors are connected and the sample motors "
                               "exist (reads only).")
        row.addWidget(self._hw_cb)
        row.addStretch(1)
        self._revert_btn = QtWidgets.QPushButton("Revert")
        self._revert_btn.clicked.connect(self._revert)
        self._save_btn = QtWidgets.QPushButton("Save…")
        self._save_btn.setToolTip("Show the changes, keep a timestamped .bak copy, then write.")
        self._save_btn.clicked.connect(lambda: self.save(ask=True))
        self._saveas_btn = QtWidgets.QPushButton("Save as…")
        self._saveas_btn.clicked.connect(self._save_as)
        self._use_btn = S.primary_btn("Use in plan form")
        self._use_btn.setToolTip("Select run_measurement_info and fill in these two files. "
                                 "Nothing runs until you press Run.")
        self._use_btn.clicked.connect(self._use_in_form)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        for b in (self._revert_btn, self._save_btn, self._saveas_btn, self._use_btn, close_btn):
            row.addWidget(b)
        lay.addLayout(row)

    # ── paths / loading ──────────────────────────────────────────────────
    @staticmethod
    def default_paths(schema: str = "serial") -> tuple[str, str]:
        d = F.default_dir(config.get)
        return (os.path.join(d, F.DEFAULT_FILES[schema]),
                os.path.join(d, F.DEFAULT_FILES["sample"]))

    def paths(self) -> tuple[str, str]:
        return (self._path["measurement"].text().strip(), self._path["sample"].text().strip())

    def _browse(self, which: str) -> None:
        cur = self._path[which].text().strip() or F.default_dir(config.get)
        start = cur if os.path.isdir(cur) else os.path.dirname(cur)
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, f"Choose the {which} file", start, "YAML (*.yaml *.yml);;All files (*)")
        if fn:
            self._path[which].setText(fn)
            self._reload_from_paths()

    def _reload_from_paths(self) -> None:
        if self.is_dirty() and not self._confirm_discard():
            return
        self.open_files(*self.paths())

    def open_files(self, meas_path: str, samp_path: str) -> None:
        """Load both files (a missing file opens empty, to be created on save)."""
        self._loading = True
        try:
            for which, p in (("measurement", meas_path), ("sample", samp_path)):
                self._path[which].setText(p)
                text = F.read_text(p) if p else None
                self._disk[which] = text
                self._text[which].setPlainText(text or "")
        finally:
            self._loading = False
        self._kernel = None
        self._refresh_all()

    # ── dirty state ──────────────────────────────────────────────────────
    def text(self, which: str) -> str:
        return self._text[which].toPlainText()

    def is_dirty(self, which: str | None = None) -> bool:
        whiches = [which] if which else ["measurement", "sample"]
        return any(self.text(w) != (self._disk[w] or "") for w in whiches)

    def dirty_for(self, meas_path: str, samp_path: str) -> bool:
        """Unsaved edits to either of these paths (used by the Run confirmation)."""
        m, s = self.paths()
        norm = os.path.normpath
        return ((self.is_dirty("measurement") and norm(m) == norm(meas_path))
                or (self.is_dirty("sample") and norm(s) == norm(samp_path)))

    def _confirm_discard(self) -> bool:
        return QtWidgets.QMessageBox.question(
            self, "Unsaved changes", "Discard the unsaved changes?",
            QtWidgets.QMessageBox.Discard | QtWidgets.QMessageBox.Cancel,
            QtWidgets.QMessageBox.Cancel) == QtWidgets.QMessageBox.Discard

    # ── text editing ─────────────────────────────────────────────────────
    def _on_text_edited(self, _which: str) -> None:
        if not self._loading:
            self._timer.start()
            self._update_title()

    def _on_text_settled(self) -> None:
        self._kernel = None
        self._refresh_all()

    def _set_text(self, which: str, text: str) -> None:
        """Programmatic text change from a table edit (keeps the scroll spot)."""
        ed = self._text[which]
        bar = ed.verticalScrollBar().value()
        self._loading = True
        try:
            ed.setPlainText(text)
        finally:
            self._loading = False
        ed.verticalScrollBar().setValue(bar)

    # ── refresh pipeline ─────────────────────────────────────────────────
    def _refresh_all(self) -> None:
        mt, st = self.text("measurement"), self.text("sample")
        self._report = F.check(mt, st, self._modes)
        rep = self._report
        problems = []
        for which, text in (("measurement", mt), ("sample", st)):
            self._docs[which] = None
            parse_issues = [i for i in rep.issues if i.file == which
                            and ("YAML syntax" in i.message or "duplicate key" in i.message
                                 or "top level" in i.message)]
            if not F.HAVE_RUAMEL:
                continue
            if parse_issues:
                problems.append(which)
                continue
            try:
                self._docs[which] = F.EditDoc(text)
            except Exception:  # noqa: BLE001
                problems.append(which)
        self._problems = problems
        self._update_banner(problems)
        self._fill_tables()
        self._fill_preview()
        self._update_title()

    def _update_banner(self, problems: list[str]) -> None:
        if not F.HAVE_RUAMEL:
            msg = ("Table editing is off: ruamel.yaml is not installed in this environment "
                   "(it keeps comments when saving). Edit the YAML tabs directly.")
        elif problems:
            msg = ("Table editing is off for the " + " and ".join(problems)
                   + " file: fix the syntax error / duplicate keys listed under Checks "
                     "(in the YAML tab) first.")
        else:
            msg = ""
        self._banner.setText(msg)
        self._banner.setStyleSheet(f"color: {S.WARNING}; font-weight: bold;")
        self._banner.setVisible(bool(msg))
        self._runs.set_editable(self._docs["measurement"] is not None)
        self._protocols.set_editable(self._docs["measurement"] is not None)
        self._samples.set_editable(self._docs["sample"] is not None)

    def _update_title(self) -> None:
        mark = " *" if self.is_dirty() else ""
        self.setWindowTitle(f"Experiment files (8-ID-E){mark}")
        self._revert_btn.setEnabled(self.is_dirty())

    # ── preview ──────────────────────────────────────────────────────────
    def _fill_preview(self) -> None:
        rep = self._report
        kern = self._kernel
        cols = ["Run", "Rep", "Sample", "Name", "Protocol", "Detector", "Mode",
                "Att", "acq_time", "Frames × repeats", "Est.", "Kernel check"]
        if rep.schema == "dual":
            cols[5:7] = ["Legs", ""]
        t = self._preview
        t.clear()
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setRowCount(len(rep.items))
        kitems = (kern or {}).get("items") or []
        for r, m in enumerate(rep.items):
            if rep.schema == "dual":
                legs = m.get("detectors") or []
                det = ", ".join(str(l.get("device")) for l in legs if isinstance(l, dict))
                mode, acq = "", ""
                frames = f"× {m.get('num_repeats', '?')}"
            else:
                det, mode, acq = m.get("detector", ""), m.get("mode", ""), m.get("acq_time", "")
                frames = f"{m.get('num_frames', '?')} × {m.get('num_repeats', '?')}"
            k = kitems[r] if r < len(kitems) else None
            kcheck = "" if k is None else ("OK" if not k.get("error") else k["error"])
            vals = [m.get("run_name", ""), m.get("run_repeat", ""), m.get("sample_index", ""),
                    m.get("_sample_name", ""), m.get("protocol_name", ""), det, mode,
                    m.get("att_level", ""), acq, frames, F.fmt_duration(m.get("_est_s")), kcheck]
            for c, v in enumerate(vals):
                it = _item(str(v), editable=False)
                if c == len(vals) - 1 and k is not None:
                    it.setForeground(QtGui.QColor(S.SUCCESS if not k.get("error") else S.ERROR))
                    it.setToolTip(kcheck)
                t.setItem(r, c, it)
        t.resizeColumnsToContents()

        self._issues.clear()
        for i in sorted(rep.issues, key=lambda i: (i.level != "error", i.file, i.line or 0)):
            it = QtWidgets.QListWidgetItem(str(i))
            it.setForeground(QtGui.QColor(S.ERROR if i.level == "error" else S.WARNING))
            it.setData(QtCore.Qt.UserRole, (i.file, i.line))
            self._issues.addItem(it)
        if kern is not None and kern.get("error"):
            it = QtWidgets.QListWidgetItem(f"[kernel] {kern['error']}")
            it.setForeground(QtGui.QColor(S.ERROR))
            self._issues.insertItem(0, it)
        if not rep.issues and (kern is None or not kern.get("error")):
            self._issues.addItem("No problems found by the offline pre-check.")

        n_err, n_warn = len(rep.errors), len(rep.warnings)
        status = (f"<b style='color:{S.ERROR}'>{n_err} error(s)</b>" if n_err
                  else f"<b style='color:{S.SUCCESS}'>no errors</b>")
        if n_warn:
            status += f", <span style='color:{S.WARNING}'>{n_warn} warning(s)</span>"
        ktxt = ""
        if kern is not None:
            if kern.get("ok"):
                ktxt = (f" &nbsp;·&nbsp; <b style='color:{S.SUCCESS}'>kernel dry run OK</b> "
                        f"(kernel estimate {F.fmt_duration(kern.get('total_s'))})")
            else:
                ktxt = f" &nbsp;·&nbsp; <b style='color:{S.ERROR}'>kernel dry run found problems</b>"
        schema = "parallel (dual) schema" if rep.schema == "dual" else "single-detector schema"
        self._summary.setText(
            f"<b>{len(rep.items)}</b> measurement(s), estimated <b>{F.fmt_duration(rep.total_s)}</b> "
            f"of acquisition (excludes motion and overheads) &nbsp;·&nbsp; {status}{ktxt}"
            f"<br><span style='color:{S.MUTED}'>{schema} · mode table: {self._modes_source}. "
            f"Only protocols named in runs are checked as errors; unused ones as warnings.</span>")

    def _jump_to_issue(self, item: QtWidgets.QListWidgetItem) -> None:
        data = item.data(QtCore.Qt.UserRole)
        if not data:
            return
        which, line = data
        ed = self._text[which]
        self._tabs.setCurrentWidget(ed)
        if line:
            block = ed.document().findBlockByLineNumber(line - 1)
            cur = ed.textCursor()
            cur.setPosition(block.position())
            ed.setTextCursor(cur)
            ed.centerCursor()
        ed.setFocus()

    # ── tables ───────────────────────────────────────────────────────────
    def _fill_tables(self) -> None:
        rep = self._report
        meas = rep.meas or {}
        samp = rep.samp or {}
        for page in (self._runs, self._protocols, self._samples):
            page.table.blockSignals(True)
        try:
            self._fill_runs(meas)
            self._fill_protocols(meas, rep.schema)
            self._fill_samples(samp)
        finally:
            for page in (self._runs, self._protocols, self._samples):
                page.table.blockSignals(False)

    @staticmethod
    def _restore_cell(t: QtWidgets.QTableWidget, pos: tuple[int, int]) -> None:
        r, c = pos
        if 0 <= r < t.rowCount() and 0 <= c < t.columnCount():
            t.setCurrentCell(r, c)

    def _fill_runs(self, meas: dict) -> None:
        t = self._runs.table
        pos = (t.currentRow(), t.currentColumn())
        runs = meas.get("runs") if isinstance(meas.get("runs"), list) else []
        cols = list(F.RUN_COLUMNS)
        t.clear()
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setRowCount(len(runs))
        for r, run in enumerate(runs):
            run = run if isinstance(run, dict) else {}
            for c, key in enumerate(cols):
                v = run.get(key)
                if key in ("samples", "sample_range", "protocols") and isinstance(v, list):
                    txt = ", ".join(str(x) for x in v)
                else:
                    txt = F.cell_text(v)
                tip = {"samples": "comma-separated sample numbers, e.g. 1, 2, 5 (\u25be picks from the Samples tab)",
                       "sample_range": "first, last (inclusive); replaces samples",
                       "protocols": "comma-separated protocol names, run in this order "
                                    "(\u25be picks from the Protocols tab)",
                       "loop_order": "blank = file default (top-level loop_order)"}.get(key, "")
                t.setItem(r, c, _item(txt, tip=tip))
        t.resizeColumnsToContents()
        self._restore_cell(t, pos)

    def _protocol_columns(self, meas: dict, schema: str) -> list[str]:
        base = list(F.DUAL_PROTOCOL_COLUMNS if schema == "dual" else F.PROTOCOL_COLUMNS)
        protos = meas.get("protocols") if isinstance(meas.get("protocols"), dict) else {}
        for p in protos.values():
            if isinstance(p, dict):
                for k in p:
                    if k not in base:
                        base.append(str(k))
        return ["name"] + base

    def _fill_protocols(self, meas: dict, schema: str) -> None:
        t = self._protocols.table
        pos = (t.currentRow(), t.currentColumn())
        protos = meas.get("protocols") if isinstance(meas.get("protocols"), dict) else {}
        cols = self._protocol_columns(meas, schema)
        self._proto_cols = cols
        referenced = set()
        for run in meas.get("runs") or []:
            if isinstance(run, dict):
                try:
                    referenced.update(F._run_protocols(run))
                except ValueError:
                    pass
        t.clear()
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setRowCount(len(protos))
        for r, (name, p) in enumerate(protos.items()):
            p = p if isinstance(p, dict) else {}
            for c, key in enumerate(cols):
                if key == "name":
                    it = _item(str(name), tip="rename the protocol (runs are updated too)")
                    if name in referenced:
                        f = it.font()
                        f.setBold(True)
                        it.setFont(f)
                        it.setToolTip("used by a run · rename updates the runs too")
                else:
                    it = _item(F.cell_text(p.get(key)))
                t.setItem(r, c, it)
        t.resizeColumnsToContents()
        self._restore_cell(t, pos)

    def _sample_columns(self, samp: dict) -> list[str]:
        base = list(F.SAMPLE_COLUMNS)
        blocks = [samp.get("defaults") or {}] + list((samp.get("samples") or {}).values())
        for b in blocks:
            if isinstance(b, dict):
                for k in b:
                    if k not in base:
                        base.append(str(k))
        return ["key"] + base

    def _fill_samples(self, samp: dict) -> None:
        t = self._samples.table
        pos = (t.currentRow(), t.currentColumn())
        defaults = samp.get("defaults") if isinstance(samp.get("defaults"), dict) else {}
        samples = samp.get("samples") if isinstance(samp.get("samples"), dict) else {}
        cols = self._sample_columns(samp)
        self._sample_cols = cols
        rows = [("defaults", defaults)] + list(samples.items())
        t.clear()
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.setRowCount(len(rows))
        grey = QtGui.QColor(S.MUTED)
        for r, (key, block) in enumerate(rows):
            block = block if isinstance(block, dict) else {}
            for c, col in enumerate(cols):
                if col == "key":
                    it = _item(str(key), editable=(key != "defaults"),
                               tip="defaults apply to every sample unless overridden"
                               if key == "defaults" else "sample_<N>: runs refer to it by N")
                    if key == "defaults":
                        f = it.font()
                        f.setItalic(True)
                        it.setFont(f)
                elif col in block:
                    it = _item(F.cell_text(block[col]))
                elif key != "defaults" and col in defaults:
                    it = _item(F.cell_text(defaults[col]),
                               tip="inherited from defaults; type a value to override")
                    it.setForeground(grey)
                    f = it.font()
                    f.setItalic(True)
                    it.setFont(f)
                    it.setData(_INHERITED, True)
                else:
                    it = _item("")
                t.setItem(r, c, it)
        t.resizeColumnsToContents()
        self._restore_cell(t, pos)

    # delegates' vocabularies
    def _protocol_options(self, _row: int, col: int) -> list[str]:
        key = self._proto_cols[col] if col < len(getattr(self, "_proto_cols", [])) else ""
        if key == "detector":
            return sorted(self._modes)
        if key == "mode":
            det_col = self._proto_cols.index("detector") if "detector" in self._proto_cols else -1
            det = self._protocols.table.item(_row, det_col).text() if det_col >= 0 else ""
            return list(self._modes.get(det, {})) or sorted({m for d in self._modes.values() for m in d})
        if key == "analysis_type":
            return list(F.VALID_ANALYSIS)
        if key in ("sample_move", "position_reset"):
            return ["no", "yes"]
        return []

    def _run_options(self, _row: int, col: int) -> list[str]:
        return ["sample_major", "protocol_major"] if F.RUN_COLUMNS[col] == "loop_order" else []

    def _run_picks(self, _row: int, col: int):
        """Choices for the Runs table's list columns: protocol names from the
        Protocols tab, sample numbers from the Samples tab. None = plain cell."""
        key = F.RUN_COLUMNS[col]
        if key == "protocols":
            doc = self._docs["measurement"]
            protos = doc.data.get("protocols") if doc is not None else None   # read-only: no section()
            names = [str(k) for k in protos] if isinstance(protos, dict) else []
            return [(n, n) for n in names]
        if key == "samples":
            doc = self._docs["sample"]
            out = []
            samples = doc.data.get("samples") if doc is not None else None
            for k, v in (samples.items() if isinstance(samples, dict) else []):
                m = re.fullmatch(r"sample_(\d+)", str(k))
                if m:
                    name = v.get("sample_name", "") if isinstance(v, dict) else ""
                    out.append((m.group(1), f"{m.group(1)}   {name}".rstrip()))
            return out
        return None

    # ── applying table edits ─────────────────────────────────────────────
    def _commit(self, which: str) -> None:
        doc = self._docs[which]
        if doc is None:
            return
        self._set_text(which, doc.dump())
        self._kernel = None
        self._rebuild.start()

    def _fail(self, exc: Exception) -> None:
        # Deferred like _commit: this can run inside the view's commitData.
        self._rebuild.start()
        QtCore.QTimer.singleShot(0, lambda m=str(exc): QtWidgets.QMessageBox.warning(
            self, "Experiment files", m))

    def _on_run_item(self, item: QtWidgets.QTableWidgetItem) -> None:
        doc = self._docs["measurement"]
        if doc is None:
            return
        try:
            run = doc.runs()[item.row()]
            F.EditDoc.set_run_field(run, F.RUN_COLUMNS[item.column()], item.text())
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        self._commit("measurement")

    def _on_protocol_item(self, item: QtWidgets.QTableWidgetItem) -> None:
        doc = self._docs["measurement"]
        if doc is None:
            return
        protos = doc.protocols()
        try:
            name = list(protos.keys())[item.row()]
            key = self._proto_cols[item.column()]
            if key == "name":
                new = item.text().strip()
                if not new:
                    raise ValueError("a protocol needs a name")
                F.EditDoc.rename_key(protos, name, new)
                for run in doc.runs():   # keep runs pointing at it
                    p = run.get("protocols")
                    if isinstance(p, str) and p == name:
                        run["protocols"] = new
                    elif isinstance(p, list):
                        for i, x in enumerate(p):
                            if x == name:
                                p[i] = new
            else:
                F.EditDoc.set_field(protos[name], key, item.text())
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        self._commit("measurement")

    def _on_sample_item(self, item: QtWidgets.QTableWidgetItem) -> None:
        doc = self._docs["sample"]
        if doc is None:
            return
        try:
            col = self._sample_cols[item.column()]
            if item.row() == 0:
                block = doc.defaults()
            else:
                key = list(doc.samples().keys())[item.row() - 1]
                if col == "key":
                    new = item.text().strip()
                    if not re.fullmatch(r"sample_\d+", new):
                        raise ValueError("sample keys must look like sample_<number>")
                    F.EditDoc.rename_key(doc.samples(), key, new)
                    self._commit("sample")
                    return
                block = doc.samples()[key]
            if item.data(_INHERITED) and item.text() == self._samples_default_text(col):
                return   # unchanged inherited value: don't make it explicit
            F.EditDoc.set_field(block, col, item.text())
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        self._commit("sample")

    def _samples_default_text(self, col: str) -> str:
        d = (self._report.samp or {}).get("defaults") or {}
        return F.cell_text(d.get(col)) if col in d else ""

    # row actions
    def _add_run(self) -> None:
        doc = self._docs["measurement"]
        if doc is None:
            return
        protos = list(doc.protocols().keys())
        names = {r.get("name") for r in doc.runs() if isinstance(r, dict)}
        n = 1
        while f"run_{n}" in names:
            n += 1
        doc.add_run(f"run_{n}", [1], protos[:1])
        self._commit("measurement")
        self._tabs.setCurrentWidget(self._runs)

    def _delete_run(self) -> None:
        doc = self._docs["measurement"]
        r = self._runs.selected_row()
        if doc is None or r < 0:
            return
        del doc.runs()[r]
        self._commit("measurement")

    def _dup_protocol(self) -> None:
        doc = self._docs["measurement"]
        r = self._protocols.selected_row()
        if doc is None or r < 0:
            return
        protos = doc.protocols()
        name = list(protos.keys())[r]
        new, ok = QtWidgets.QInputDialog.getText(self, "Duplicate protocol", "New name:",
                                                 text=f"{name}_copy")
        if not ok or not new.strip():
            return
        try:
            F.EditDoc.duplicate_entry(protos, name, new.strip())
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc)
        self._commit("measurement")

    def _delete_protocol(self) -> None:
        doc = self._docs["measurement"]
        r = self._protocols.selected_row()
        if doc is None or r < 0:
            return
        protos = doc.protocols()
        name = list(protos.keys())[r]
        used = [run.get("name", "?") for run in doc.runs() if isinstance(run, dict)
                and name in ([run.get("protocols")] if isinstance(run.get("protocols"), str)
                             else list(run.get("protocols") or []))]
        msg = f"Delete protocol '{name}'?"
        if used:
            msg += f"\n\nIt is used by run(s): {', '.join(map(str, used))} -- they will fail the check."
        if QtWidgets.QMessageBox.question(self, "Delete protocol", msg) != QtWidgets.QMessageBox.Yes:
            return
        del protos[name]
        self._commit("measurement")

    def _add_sample(self) -> None:
        doc = self._docs["sample"]
        if doc is None:
            return
        samples = doc.samples()
        new = doc.next_sample_key()
        r = self._samples.selected_row()
        keys = list(samples.keys())
        if 1 <= r <= len(keys):
            F.EditDoc.duplicate_entry(samples, keys[r - 1], new)
            # move the copy to the end so sample numbers stay in order
            val = samples.pop(new)
            samples[new] = val
        else:
            samples[new] = F.CommentedMap(sample_name="new_sample", header="A")
        self._commit("sample")
        self._tabs.setCurrentWidget(self._samples)

    def _delete_sample(self) -> None:
        doc = self._docs["sample"]
        r = self._samples.selected_row()
        if doc is None or r < 1:
            return
        key = list(doc.samples().keys())[r - 1]
        if QtWidgets.QMessageBox.question(self, "Delete sample", f"Delete {key}?") \
                != QtWidgets.QMessageBox.Yes:
            return
        del doc.samples()[key]
        self._commit("sample")

    # ── save / revert ────────────────────────────────────────────────────
    def save(self, ask: bool = True) -> bool:
        """Write the dirty file(s) after showing a diff. True when nothing is
        left unsaved."""
        dirty = [w for w in ("measurement", "sample") if self.is_dirty(w)]
        if not dirty:
            return True
        for w in dirty:
            if not self._path[w].text().strip():
                QtWidgets.QMessageBox.warning(self, "Save", f"Choose a path for the {w} file first.")
                return False
        if self._report and self._report.errors and ask:
            if QtWidgets.QMessageBox.question(
                    self, "Save with errors",
                    f"The pre-check found {len(self._report.errors)} error(s). Save anyway?") \
                    != QtWidgets.QMessageBox.Yes:
                return False
        if ask:
            diff = "".join(F.unified_diff(self._disk[w] or "", self.text(w),
                                          os.path.basename(self._path[w].text())) for w in dirty)
            if not _DiffDialog(diff, self).exec_():
                return False
        notes = []
        for w in dirty:
            path = self._path[w].text().strip()
            try:
                bak = F.save_with_backup(path, self.text(w))
            except OSError as exc:
                QtWidgets.QMessageBox.critical(self, "Save failed", f"{path}:\n{exc}")
                return False
            self._disk[w] = self.text(w)
            notes.append(f"{os.path.basename(path)}" + (f" (backup {os.path.basename(bak)})" if bak else ""))
        self._update_title()
        self._flash("Saved " + ", ".join(notes))
        return True

    def _save_as(self) -> None:
        w = "sample" if self._tabs.currentWidget() in (self._samples, self._text["sample"]) else "measurement"
        start = self._path[w].text().strip() or F.default_dir(config.get)
        fn, _ = QtWidgets.QFileDialog.getSaveFileName(self, f"Save the {w} file as", start,
                                                      "YAML (*.yaml *.yml)")
        if not fn:
            return
        self._path[w].setText(fn)
        self._disk[w] = F.read_text(fn)
        self.save(ask=True)

    def _revert(self) -> None:
        if self.is_dirty() and self._confirm_discard():
            self.open_files(*self.paths())

    def _flash(self, msg: str) -> None:
        self._banner.setText(msg)
        self._banner.setStyleSheet(f"color: {S.SUCCESS}; font-weight: bold;")
        self._banner.setVisible(True)
        QtCore.QTimer.singleShot(6000, lambda: self._update_banner(self._problems))

    # ── kernel dry run ───────────────────────────────────────────────────
    def _kernel_dry_run(self) -> None:
        if self._console is None or not self._console.is_ready():
            QtWidgets.QMessageBox.information(self, "Dry run", "Launch or attach the IPython "
                                              "session first.")
            return
        if self._report and self._report.schema == "dual":
            QtWidgets.QMessageBox.information(
                self, "Dry run", "The kernel dry run covers the single-detector schema. For a "
                "dual file use dry_run_dual_measurement_info from the plan form.")
            return
        if self._tmpdir is None:
            self._tmpdir = tempfile.mkdtemp(prefix="bpilot_s8ide_")
        paths = []
        for w in ("measurement", "sample"):
            name = os.path.basename(self._path[w].text().strip()) or F.DEFAULT_FILES[
                "serial" if w == "measurement" else "sample"]
            p = os.path.join(self._tmpdir, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(self.text(w))
            paths.append(p)
        self._dry_btn.setEnabled(False)
        self._dry_btn.setText("Dry run: waiting for the kernel…")
        self._console.run_silent(F.kernel_helper_source())
        self._console.query_values(
            {"r": F.kernel_call_expr(paths[0], paths[1], self._hw_cb.isChecked())},
            self._on_kernel_result)

    def _on_kernel_result(self, values: dict) -> None:
        self._dry_btn.setEnabled(True)
        self._dry_btn.setText("Dry run in kernel")
        res = values.get("r")
        if not isinstance(res, dict):
            self._kernel = {"ok": False, "items": [], "error":
                            f"no result from the kernel (is {F.KERNEL_MODULE} importable "
                            "there? see the console for details)"}
        else:
            self._kernel = res
            if isinstance(res.get("modes"), dict) and res["modes"]:
                self._modes = res["modes"]
                self._modes_source = "kernel (ACQ_MODES)"
        kern = self._kernel
        self._report = F.check(self.text("measurement"), self.text("sample"), self._modes)
        self._kernel = kern
        self._fill_preview()
        self._tabs.setCurrentIndex(0)

    # ── plan form ────────────────────────────────────────────────────────
    def _use_in_form(self) -> None:
        if self.is_dirty():
            ans = QtWidgets.QMessageBox.question(
                self, "Unsaved changes",
                "The kernel reads the files from disk. Save the changes first?",
                QtWidgets.QMessageBox.Save | QtWidgets.QMessageBox.Cancel,
                QtWidgets.QMessageBox.Save)
            if ans != QtWidgets.QMessageBox.Save or not self.save(ask=True):
                return
        schema = self._report.schema if self._report else "serial"
        plan = "run_dual_measurement_info" if schema == "dual" else "run_measurement_info"
        meas, samp = self.paths()
        ok = self._runner.fill_file_params(plan, {"measurement_info_file": repr(meas),
                                                  "sample_info_file": repr(samp)})
        if not ok:
            QtWidgets.QMessageBox.information(
                self, "Use in plan form",
                f"'{plan}' is not in the plan list (is its plan file checked in the file "
                "browser?).")
            return
        self._flash(f"{plan} is ready in the plan form -- press Run when you are ready.")

    def preload_from_form(self) -> None:
        """Open the files currently typed into the plan form, if they are plain
        string literals; otherwise keep what is loaded."""
        vals = self._runner.file_param_values() if hasattr(self._runner, "file_param_values") else {}
        meas, samp = vals.get("measurement_info_file"), vals.get("sample_info_file")
        if (meas or samp) and not self.is_dirty():
            m0, s0 = self.paths()
            self.open_files(meas or m0, samp or s0)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.is_dirty():
            ans = QtWidgets.QMessageBox.question(
                self, "Unsaved changes", "Save the changes to the experiment files?",
                QtWidgets.QMessageBox.Save | QtWidgets.QMessageBox.Discard
                | QtWidgets.QMessageBox.Cancel, QtWidgets.QMessageBox.Save)
            if ans == QtWidgets.QMessageBox.Cancel or (
                    ans == QtWidgets.QMessageBox.Save and not self.save(ask=True)):
                event.ignore()
                return
            if ans == QtWidgets.QMessageBox.Discard:
                self.open_files(*self.paths())
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        super().closeEvent(event)


class _DiffDialog(QtWidgets.QDialog):
    def __init__(self, diff: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Save changes?")
        self.resize(S.px(820), S.px(560))
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(QtWidgets.QLabel(
            "These changes will be written. The previous version is kept as "
            "<file>.bak_<date>_<time> next to it."))
        ed = QtWidgets.QPlainTextEdit(diff or "(no textual changes)")
        ed.setReadOnly(True)
        ed.setFont(_mono())
        ed.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        lay.addWidget(ed, 1)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save
                                        | QtWidgets.QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


# ── pre-run confirmation ─────────────────────────────────────────────────────


def confirm_run(parent, command: str, editor: S8ideFilesDialog | None = None) -> bool:
    """Called before a ``run_measurement_info(...)``-style command is sent.

    Shows what will run (count, estimated time, files) and the offline
    pre-check. The kernel validates each measurement only just before running
    it, so a bad 5th measurement would stop the batch after four have run --
    errors therefore default to Cancel. Returns True to go ahead."""
    found = F.files_from_command(command, config.get)
    if found is None:
        return True
    plan, _schema, meas_path, samp_path = found
    mt, st = F.read_text(meas_path), F.read_text(samp_path)
    headline = ""
    details: list[str] = []
    errors: list[str] = []
    if mt is None or st is None:
        missing = [p for p, t in ((meas_path, mt), (samp_path, st)) if t is None]
        errors.append("cannot read " + ", ".join(missing))
        headline = "The experiment files could not be read."
    else:
        rep = F.check(mt, st, getattr(editor, "_modes", None))
        headline = (f"{len(rep.items)} measurement(s), estimated "
                    f"{F.fmt_duration(rep.total_s)} of acquisition.")
        errors += [str(i) for i in rep.errors]
        if rep.warnings:
            details.append(f"{len(rep.warnings)} warning(s); see the Experiment files window.")
    if editor is not None and editor.dirty_for(meas_path, samp_path):
        errors.append("the Experiment files window has UNSAVED edits to these files; "
                      "the kernel will run the version on disk")
    dlg = _ConfirmRunDialog(parent, f"Run {plan}?", headline, meas_path, samp_path,
                            details, errors, can_open=editor is not None)
    choice = _exec_confirm(dlg)
    if choice == "open" and editor is not None:
        if not editor.is_dirty():
            editor.open_files(meas_path, samp_path)
        editor.show()
        editor.raise_()
        return False
    return choice == "run"


def _exec_confirm(dlg: "_ConfirmRunDialog") -> str:
    """Show the dialog; returns "run" | "open" | "cancel". (Tests replace this.)"""
    dlg.exec_()
    return dlg.choice


class _ConfirmRunDialog(QtWidgets.QDialog):
    """What a run_measurement_info batch will do, before it starts."""

    def __init__(self, parent, title, headline, meas_path, samp_path, details, errors,
                 can_open=True) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(S.px(640))
        self.choice = "cancel"
        lay = QtWidgets.QVBoxLayout(self)
        head = QtWidgets.QLabel(headline)
        f = head.font()
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 1.15)
        head.setFont(f)
        head.setWordWrap(True)
        lay.addWidget(head)
        files = QtWidgets.QLabel(f"{meas_path}\n{samp_path}")
        files.setFont(_mono())
        files.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        files.setStyleSheet(f"color: {S.MUTED};")
        lay.addWidget(files)
        for d in details:
            lbl = QtWidgets.QLabel(d)
            lbl.setWordWrap(True)
            lay.addWidget(lbl)
        if errors:
            shown = errors[:8] + ([f"… and {len(errors) - 8} more"] if len(errors) > 8 else [])
            box = QtWidgets.QLabel(f"<b>Problems</b><br>" + "<br>".join(_esc(e) for e in shown))
            box.setWordWrap(True)
            box.setTextFormat(QtCore.Qt.RichText)
            box.setStyleSheet(f"color: {S.ERROR};")
            lay.addWidget(box)
            note = QtWidgets.QLabel("The kernel checks each measurement just before running it, "
                                    "so a problem later in the list stops the batch part-way.")
            note.setWordWrap(True)
            lay.addWidget(note)
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        buttons = []
        if can_open:
            buttons.append(("Open in editor", "open"))
        buttons += [("Cancel", "cancel"), ("Run anyway" if errors else "Run", "run")]
        self.default_choice = "cancel" if errors else "run"
        for text, choice in buttons:
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, c=choice: self._pick(c))
            if choice == self.default_choice:
                b.setDefault(True)
                b.setAutoDefault(True)
            else:
                b.setAutoDefault(False)
            row.addWidget(b)
        lay.addLayout(row)

    def showEvent(self, ev) -> None:  # noqa: N802
        # Top-level dialogs ignore height-for-width, so wrapped labels get clipped.
        super().showEvent(ev)
        w = max(self.width(), self.minimumWidth())
        h = self.layout().totalHeightForWidth(w)
        if h > self.height():
            self.resize(w, h)

    def _pick(self, choice: str) -> None:
        self.choice = choice
        self.accept() if choice == "run" else self.reject()


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
