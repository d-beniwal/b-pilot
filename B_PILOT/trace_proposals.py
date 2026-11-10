"""TRACE -> B-PILOT proposal hand-off: Qt-free file reading / validation.

The external project TRACE drops ``trace-proposal-v1`` JSON files into a
directory (default ``~/.trace/proposals/``, override: profile key
``trace_proposals_dir``). This module only *reads and validates* them and
moves handled ones into a ``done/`` subfolder -- it never runs, queues or
dispatches anything, and never deletes a file. The GUI side lives in
``trace_proposals_panel.py``; the user always launches via the normal Run /
Queue buttons.

Schema (all keys required unless marked optional)::

    {"schema": "trace-proposal-v1", "id": str, "created": iso8601,
     "source": "TRACE", "plan_name": str, "params": {name: value, ...},
     "re_line": str (optional), "notes": str, "rationale": str}
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime

SCHEMA = "trace-proposal-v1"
DEFAULT_DIR = os.path.join("~", ".trace", "proposals")
DONE_SUBDIR = "done"


@dataclass
class Proposal:
    path: str
    id: str
    created: str
    source: str
    plan_name: str
    params: dict
    notes: str = ""
    rationale: str = ""
    re_line: str = ""
    extra: dict = field(default_factory=dict)


def proposals_dir(configured: str | None) -> str:
    """Resolve the proposals directory (``~`` expanded; blank -> default)."""
    return os.path.abspath(os.path.expanduser(configured or DEFAULT_DIR))


def validate(data: object, path: str = "") -> Proposal:
    """Build a :class:`Proposal` from parsed JSON, or raise ``ValueError``."""
    if not isinstance(data, dict):
        raise ValueError("top level is not a JSON object")
    if data.get("schema") != SCHEMA:
        raise ValueError(f"schema is {data.get('schema')!r}, expected {SCHEMA!r}")
    for key in ("id", "created", "source", "plan_name", "notes", "rationale"):
        if not isinstance(data.get(key), str):
            raise ValueError(f"'{key}' missing or not a string")
    if not data["id"].strip():
        raise ValueError("'id' is empty")
    if not data["plan_name"].isidentifier():
        raise ValueError(f"plan_name {data['plan_name']!r} is not a Python identifier")
    try:
        datetime.fromisoformat(data["created"].replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'created' {data['created']!r} is not ISO-8601") from None
    params = data.get("params")
    if not isinstance(params, dict):
        raise ValueError("'params' missing or not an object")
    for name in params:
        if not str(name).isidentifier():
            raise ValueError(f"param name {name!r} is not a Python identifier")
    re_line = data.get("re_line", "")
    if re_line is None:
        re_line = ""
    if not isinstance(re_line, str):
        raise ValueError("'re_line' is not a string")
    known = {"schema", "id", "created", "source", "plan_name", "params",
             "re_line", "notes", "rationale"}
    return Proposal(
        path=path, id=data["id"], created=data["created"], source=data["source"],
        plan_name=data["plan_name"], params=dict(params), notes=data["notes"],
        rationale=data["rationale"], re_line=re_line,
        extra={k: v for k, v in data.items() if k not in known},
    )


def read_proposal(path: str) -> Proposal:
    """Read + validate one file; raises ``ValueError`` (incl. bad JSON)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"unreadable: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from None
    return validate(data, path)


def signature(directory: str) -> tuple:
    """Cheap change-detector for the poll: sorted (name, mtime, size) of *.json."""
    try:
        out = []
        with os.scandir(directory) as it:
            for e in it:
                if e.is_file() and e.name.endswith(".json"):
                    st = e.stat()
                    out.append((e.name, st.st_mtime_ns, st.st_size))
        return tuple(sorted(out))
    except OSError:
        return ()


def scan(directory: str, log=None) -> list[Proposal]:
    """Pending proposals in `directory` (non-recursive; ``done/`` excluded),
    oldest first. A malformed file is skipped with a one-line `log(msg)`
    call and left in place."""
    log = log or (lambda msg: None)
    found: list[Proposal] = []
    for name, _m, _s in signature(directory):
        path = os.path.join(directory, name)
        try:
            found.append(read_proposal(path))
        except ValueError as exc:
            log(f"TRACE proposals: ignoring {name}: {exc}")
    found.sort(key=lambda p: (p.created, p.id))
    return found


def mark_done(proposal: Proposal) -> str:
    """Move the proposal file into ``<dir>/done/`` (never deletes; never
    overwrites -- a name clash gets a numeric suffix). Returns the new path."""
    done = os.path.join(os.path.dirname(proposal.path), DONE_SUBDIR)
    os.makedirs(done, exist_ok=True)
    base = os.path.basename(proposal.path)
    dest = os.path.join(done, base)
    stem, ext = os.path.splitext(base)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(done, f"{stem}.{n}{ext}")
        n += 1
    shutil.move(proposal.path, dest)
    return dest


def build_command(p: Proposal) -> str:
    """The ``RE(plan(k=v, ...))`` string handed to
    ``PlanRunnerPanel.load_from_command`` -- the same hook the queue's "Copy
    to form" and AutoPILOT's "Open in form" use. Built from ``params``
    (keyword args, which that parser restores); the ``re_line`` only decides
    RE-wrapping (a bare call stays bare). Only ever *loaded into the form*."""
    args = ", ".join(f"{k}={v!r}" for k, v in p.params.items())
    call = f"{p.plan_name}({args})"
    if p.re_line.strip() and not p.re_line.lstrip().startswith("RE("):
        return call
    return f"RE({call})"
