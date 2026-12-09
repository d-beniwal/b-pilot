"""8-ID-E experiment config files: measurement_info.yaml + sample_info.yaml.

**s8ide profile only.** Qt-free model behind ``s8ide_files_dialog.py``: it parses,
checks, expands and edits the two YAML files that 8id-bits'
``run_measurement_info()`` / ``run_dual_measurement_info()`` read
(``id8_common/plans/acquire/{master_plan,dual_master_plan}.py``). Schema notes:
``.context/s8ide_yaml/SCHEMA.md``.

Ground rules (see DECISIONS 2026-12-09):

* **The YAML files stay the source of truth.** Checks and the preview always
  parse the *text* with PyYAML ``safe_load`` (YAML 1.1), exactly as the kernel
  does, so what B-PILOT shows is what will run. Structured edits go through
  ruamel.yaml round-trip (optional dependency) so comments survive.
* **The kernel stays the authority.** These checks are an offline pre-check
  that mirrors 8id-bits' validators; :func:`kernel_helper_source` runs the
  real ones in the kernel against the chosen files.
* Duplicate mapping keys are detected here because ``safe_load`` silently
  keeps the *last* copy (and ruamel keeps the *first*) -- the kernel cannot
  see the loss. Structured editing is refused while any exist.
"""
from __future__ import annotations

import copy
import datetime as _dt
import difflib
import io
import os
import re
from dataclasses import dataclass, field

import yaml

try:  # optional: comment-preserving edits from the tables
    from ruamel.yaml import YAML as _RYAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq
    HAVE_RUAMEL = True
except Exception:  # noqa: BLE001
    _RYAML = None
    CommentedMap = CommentedSeq = None
    HAVE_RUAMEL = False


# ── profile gating ───────────────────────────────────────────────────────────

PROFILE = "s8ide"

#: Plans whose behaviour is driven by these files -> (measurement-file param,
#: sample-file param, schema), or None for a plan that takes no file argument.
FILE_PLANS: dict[str, tuple[str, str, str] | None] = {
    "run_measurement_info": ("measurement_info_file", "sample_info_file", "serial"),
    "run_dual_measurement_info": ("measurement_info_file", "sample_info_file", "dual"),
    "dry_run_dual_measurement_info": ("measurement_info_file", "sample_info_file", "dual"),
    "dry_run_measurement_info": None,   # no args on main: always the default files
    "select_sample": None,              # reads a hard-coded sample_info.yaml path
}
#: Plans that move hardware for a whole batch -> pre-run confirmation.
RUN_PLANS = {"run_measurement_info": "serial", "run_dual_measurement_info": "dual"}

DEFAULT_FILES = {
    "serial": "measurement_info.yaml",
    "dual": "dual_measurement_info.yaml",
    "sample": "sample_info.yaml",
}

#: Module the kernel helper imports (BITS package path on the 8id-bits tree).
KERNEL_MODULE = "id8_common.plans.acquire.master_plan"


def enabled(cfg_get) -> bool:
    """On for the s8ide profile unless ``measurement_files_enabled`` is False.

    ``None`` (the default) means *auto*: an existing workstation
    ``active_config.json`` never receives new keys from ``default_config.json``,
    so a plain ``False`` default would keep the feature off there forever.
    """
    flag = cfg_get("measurement_files_enabled")
    if flag is None:
        return cfg_get("beamline") == PROFILE
    return bool(flag)


def default_dir(cfg_get) -> str:
    """``measurement_files_dir`` or ``<bluesky_root>/src/user_plans`` (the
    kernel's ``USER_PLAN_DIR``); falls back to the home directory."""
    d = (cfg_get("measurement_files_dir") or "").strip()
    if d:
        return os.path.expanduser(d)
    root = (cfg_get("bluesky_root") or "").strip()
    if root:
        cand = os.path.join(os.path.expanduser(root), "src", "user_plans")
        if os.path.isdir(cand):
            return cand
    return os.path.expanduser("~")


# ── known detector modes (8id-bits main, ad_acq.ACQ_MODES) ───────────────────
# Offline fallback only; replaced by the kernel's own table after a kernel dry
# run (kernel_helper_source returns it). Mode names differ between 8id-bits
# branches (ZDT vs ZDT2bit), so an unknown pair is a WARNING offline.

KNOWN_MODES: dict[str, dict[str, dict]] = {
    "eiger4M": {
        "Internal Series": {"needs_acq_period": False, "min_acq_time": None},
        "External Enable": {"needs_acq_period": True, "min_acq_time": None},
    },
    "lambda2M": {
        "Internal": {"needs_acq_period": False, "min_acq_time": None},
        "External": {"needs_acq_period": True, "min_acq_time": None},
    },
    "rigaku3M": {
        "ZDT": {"needs_acq_period": False, "min_acq_time": 20e-6},
        "ZDT4bit": {"needs_acq_period": False, "min_acq_time": 40e-6},
        "ZDT8bit": {"needs_acq_period": False, "min_acq_time": 80e-6},
    },
    "rigaku3M_epics": {
        "EPICS": {"needs_acq_period": False, "min_acq_time": 0.01},
    },
}
#: validate_timing's hard-coded shutter rule (acq_time and acq_period >= 0.1 s).
SHUTTER_FLOOR = {("eiger4M", "External Enable"): 0.1, ("lambda2M", "External"): 0.1}
#: dual_acq.DUAL_LEGS on main (the trio branch adds lambda2M/Internal).
DUAL_LEGS = {("eiger4M", "Internal Series"), ("rigaku3M_epics", "EPICS"), ("lambda2M", "Internal")}

VALID_ANALYSIS = ("Multitau", "Twotime", "Both")
SERIAL_REQUIRED = ("detector", "mode", "att_level", "acq_time", "num_frames",
                   "num_repeats", "sample_move", "qmap_file")
DUAL_REQUIRED = ("att_level", "num_repeats", "sample_move", "detectors")
LEG_REQUIRED = ("device", "mode", "acq_time", "num_frames", "qmap_file")
SAMPLE_REQUIRED = ("sample_name", "header")
MOTION_FIELDS = ("inner_motor", "outer_motor", "inner_center", "outer_center",
                 "inner_range", "outer_range", "inner_pts", "outer_pts")

#: Column order for the editing tables (extra keys are appended).
PROTOCOL_COLUMNS = ("detector", "mode", "att_level", "acq_time", "acq_period",
                    "num_frames", "num_repeats", "wait_time", "sample_move",
                    "position_reset", "analysis_type", "qmap_file")
DUAL_PROTOCOL_COLUMNS = ("att_level", "num_repeats", "wait_time", "sample_move",
                         "position_reset", "detectors")
SAMPLE_COLUMNS = ("sample_name", "header") + MOTION_FIELDS
RUN_COLUMNS = ("name", "samples", "sample_range", "protocols", "repeats", "loop_order")


# ── parsing ──────────────────────────────────────────────────────────────────

@dataclass
class Issue:
    level: str          # "error" | "warning"
    file: str           # "measurement" | "sample"
    message: str
    line: int | None = None   # 1-based

    def __str__(self) -> str:
        where = f"{self.file}" + (f":{self.line}" if self.line else "")
        return f"[{self.level}] {where}  {self.message}"


class _DupKeyLoader(yaml.SafeLoader):
    """SafeLoader that records duplicate mapping keys (``safe_load`` keeps the
    last one silently). Values are constructed exactly as ``safe_load`` does."""

    def __init__(self, stream):
        super().__init__(stream)
        self.duplicates: list[tuple[str, int, int]] = []   # (key, line, first_line)

    def construct_mapping(self, node, deep=False):
        seen: dict = {}
        for key_node, _ in node.value:
            try:
                key = self.construct_object(key_node, deep=True)
                hash(key)
            except Exception:  # noqa: BLE001
                continue
            line = key_node.start_mark.line + 1
            if key in seen:
                self.duplicates.append((str(key), line, seen[key]))
            else:
                seen[key] = line
        return super().construct_mapping(node, deep=deep)


def parse_text(text: str, which: str):
    """Parse like the kernel. Returns ``(data, issues)``; ``data`` is None on a
    syntax error."""
    issues: list[Issue] = []
    loader = _DupKeyLoader(text)
    try:
        data = loader.get_single_data()
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        msg = str(getattr(exc, "problem", None) or exc).strip()
        issues.append(Issue("error", which, f"YAML syntax: {msg}", line))
        return None, issues
    finally:
        loader.dispose()
    for key, line, first in loader.duplicates:
        issues.append(Issue(
            "error", which,
            f"duplicate key '{key}' (first at line {first}); the kernel silently "
            f"uses only the LAST copy", line))
    if data is None:
        data = {}
    if not isinstance(data, dict):
        issues.append(Issue("error", which, "top level must be a mapping"))
        return None, issues
    return data, issues


def has_duplicates(issues: list[Issue]) -> bool:
    return any("duplicate key" in i.message for i in issues)


def key_line(text: str, key: str, parent: str | None = None) -> int | None:
    """Best-effort 1-based line of ``key:`` (optionally after ``parent:``)."""
    start = 0
    if parent:
        m = re.search(rf"(?m)^\s*{re.escape(parent)}\s*:", text)
        if m:
            start = m.end()
    m = re.search(rf"(?m)^\s*-?\s*{re.escape(str(key))}\s*:", text[start:])
    return text.count("\n", 0, start + m.start()) + 1 if m else None


# ── expansion (mirrors master_plan.expand_measurements) ──────────────────────

def schema_of(meas: dict) -> str:
    protos = meas.get("protocols") or {}
    if isinstance(protos, dict) and any(isinstance(p, dict) and "detectors" in p
                                        for p in protos.values()):
        return "dual"
    return "serial"


def _run_samples(run: dict) -> list[int]:
    if "samples" in run:
        s = run["samples"]
        return [int(x) for x in (s if isinstance(s, list) else [s])]
    if "sample_range" in run:
        a, b = run["sample_range"][0], run["sample_range"][1]
        return list(range(int(a), int(b) + 1))
    raise ValueError("needs either samples or sample_range")


def _run_protocols(run: dict) -> list[str]:
    p = run.get("protocols")
    if p is None:
        raise ValueError("needs protocols")
    return [p] if isinstance(p, str) else [str(x) for x in p]


def expand(meas: dict) -> list[dict]:
    """runs x samples x protocols x repeats, in loop_order. Raises ValueError
    with the same rules as the kernel (undefined protocol, duplicate pair...)."""
    protocols = meas.get("protocols") or {}
    runs = meas.get("runs")
    if not isinstance(runs, list):
        raise ValueError("'runs' must be a list of run blocks")
    glob_order = meas.get("loop_order", "sample_major")
    seen: set = set()
    out: list[dict] = []
    for i, run in enumerate(runs, 1):
        if not isinstance(run, dict):
            raise ValueError(f"run block {i} is not a mapping")
        name = run.get("name", "unnamed_run")
        samples, pnames = _run_samples(run), _run_protocols(run)
        for s in samples:
            for p in pnames:
                if (s, p) in seen:
                    raise ValueError(f"duplicate assignment sample {s} x protocol {p} "
                                     f"(run '{name}'); use repeats instead")
                seen.add((s, p))
        reps = int(run.get("repeats", 1))
        if reps < 1:
            raise ValueError(f"run '{name}': repeats must be >= 1")
        for p in pnames:
            if p not in protocols:
                raise ValueError(f"run '{name}': protocol '{p}' is not defined")
        order = run.get("loop_order", glob_order)
        if order == "sample_major":
            pairs = [(s, p) for s in samples for p in pnames]
        elif order == "protocol_major":
            pairs = [(s, p) for p in pnames for s in samples]
        else:
            raise ValueError("loop_order must be sample_major or protocol_major")
        for r in range(1, reps + 1):
            for s, p in pairs:
                m = copy.deepcopy(protocols[p]) if isinstance(protocols[p], dict) else {}
                m.update(sample_index=s, protocol_name=p, run_name=name, run_repeat=r)
                if r > 1:
                    m["position_reset"] = "no"
                out.append(m)
    return out


# ── checks ───────────────────────────────────────────────────────────────────

def _yes_no(v):
    if v is True:
        return "yes"
    if v is False:
        return "no"
    if isinstance(v, str) and v.strip().lower() in ("yes", "no"):
        return v.strip().lower()
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def mode_info(modes: dict, det, mode):
    return (modes.get(det) or {}).get(mode)


def estimate_s(m: dict, modes: dict) -> float | None:
    """Kernel's dry-run estimate: (period*frames + wait) * repeats. Dual: the
    slowest leg per repeat (legs overlap)."""
    try:
        wait = float(m.get("wait_time", 0) or 0)
        reps = int(m["num_repeats"])
        if "detectors" in m:
            per = max(float(l.get("acq_period") or l["acq_time"]) * int(l["num_frames"])
                      for l in m["detectors"])
        else:
            info = mode_info(modes, m.get("detector"), m.get("mode")) or {}
            period = m.get("acq_period") if info.get("needs_acq_period") else None
            per = float(period if period is not None else m["acq_time"]) * int(m["num_frames"])
        return (per + wait) * reps
    except Exception:  # noqa: BLE001
        return None


def _check_serial_protocol(name, p, modes, level, add):
    for f in SERIAL_REQUIRED:
        if f not in p:
            add(level, f"protocol '{name}': missing {f}")
    for f in ("sample_move", "position_reset"):
        if f in p and _yes_no(p[f]) is None:
            add(level, f"protocol '{name}': {f} must be yes or no (got {p[f]!r})")
    if "analysis_type" in p and p["analysis_type"] not in VALID_ANALYSIS:
        add(level, f"protocol '{name}': analysis_type must be one of "
                   f"{', '.join(VALID_ANALYSIS)} (got {p['analysis_type']!r})")
    for f in ("num_frames", "num_repeats"):
        if f in p and (_num(p[f]) is None or _num(p[f]) < 1):
            add(level, f"protocol '{name}': {f} must be >= 1")
    det, mode = p.get("detector"), p.get("mode")
    acq = _num(p.get("acq_time"))
    if "acq_time" in p and (acq is None or acq <= 0):
        add(level, f"protocol '{name}': acq_time must be > 0")
    if det is None or mode is None:
        return
    info = mode_info(modes, det, mode)
    if info is None:
        known = ", ".join(sorted((modes.get(det) or {}))) or "unknown detector"
        add("warning", f"protocol '{name}': {det} / {mode} is not a known mode "
                       f"(known: {known}); the kernel dry run is authoritative")
        return
    mn = info.get("min_acq_time")
    if acq is not None and mn is not None and acq < mn:
        add(level, f"protocol '{name}': {det} {mode} needs acq_time >= {mn:g} s (got {acq:g})")
    if info.get("needs_acq_period"):
        per = _num(p.get("acq_period"))
        if "acq_period" not in p:
            add(level, f"protocol '{name}': {det} {mode} needs acq_period")
        elif per is None or per <= 0:
            add(level, f"protocol '{name}': acq_period must be > 0")
        else:
            if acq is not None and per < acq:
                add(level, f"protocol '{name}': acq_period must be >= acq_time")
            floor = SHUTTER_FLOOR.get((det, mode))
            if floor and ((acq is not None and acq < floor) or per < floor):
                add(level, f"protocol '{name}': {det} {mode} drives the shutter per frame; "
                           f"acq_time and acq_period must both be >= {floor:g} s")
    elif "acq_period" in p:
        add("warning", f"protocol '{name}': acq_period is ignored for {det} {mode} "
                       f"(set equal to acq_time)")


def _check_dual_protocol(name, p, modes, level, add):
    for f in DUAL_REQUIRED:
        if f not in p:
            add(level, f"protocol '{name}': missing {f}")
    legs = p.get("detectors")
    if not isinstance(legs, list) or not legs:
        if "detectors" in p:
            add(level, f"protocol '{name}': detectors must be a non-empty list")
        return
    owners = 0
    for j, leg in enumerate(legs, 1):
        if not isinstance(leg, dict):
            add(level, f"protocol '{name}': leg {j} is not a mapping")
            continue
        for f in LEG_REQUIRED:
            if f not in leg:
                add(level, f"protocol '{name}': leg {j} missing {f}")
        pair = (leg.get("device"), leg.get("mode"))
        if None not in pair and pair not in DUAL_LEGS:
            add("warning", f"protocol '{name}': leg {j} {pair[0]} / {pair[1]} is not a "
                           f"known parallel leg; the kernel dry run is authoritative")
        if _yes_no(leg.get("shutter_owner")) == "yes":
            owners += 1
    if len(legs) > 1 and owners != 1:
        add(level, f"protocol '{name}': exactly one leg must set shutter_owner: yes "
                   f"(found {owners})")


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)   # expanded measurements
    total_s: float = 0.0
    schema: str = "serial"
    meas: dict | None = None
    samp: dict | None = None

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "warning"]


def get_sample(samp: dict, index: int) -> dict | None:
    samples = (samp or {}).get("samples") or {}
    raw = samples.get(f"sample_{index}")
    if not isinstance(raw, dict):
        return None
    merged = dict((samp or {}).get("defaults") or {})
    merged.update(raw)
    return merged


def check(meas_text: str, samp_text: str, modes: dict | None = None) -> Report:
    """Offline pre-check of both files, plus the expanded preview."""
    modes = modes or KNOWN_MODES
    rep = Report()
    meas, mi = parse_text(meas_text, "measurement")
    samp, si = parse_text(samp_text, "sample")
    rep.issues += mi + si
    rep.meas, rep.samp = meas, samp
    if meas is None:
        return rep
    rep.schema = schema_of(meas)

    def adder(which, text):
        def add(level, msg, key=None, parent=None):
            rep.issues.append(Issue(level, which, msg,
                                    key_line(text, key, parent) if key else None))
        return add

    madd, sadd = adder("measurement", meas_text), adder("sample", samp_text)

    protocols = meas.get("protocols")
    if not isinstance(protocols, dict):
        madd("error", "'protocols' must be a mapping of protocol recipes")
        protocols = {}
    if meas.get("loop_order", "sample_major") not in ("sample_major", "protocol_major"):
        madd("error", "loop_order must be sample_major or protocol_major", "loop_order")
    runs = meas.get("runs")
    referenced: set[str] = set()
    if not isinstance(runs, list) or not runs:
        madd("error", "'runs' must be a non-empty list of run blocks", "runs")
        runs = []
    for i, run in enumerate(runs, 1):
        if not isinstance(run, dict):
            continue
        try:
            referenced.update(_run_protocols(run))
        except ValueError:
            pass

    check_proto = _check_dual_protocol if rep.schema == "dual" else _check_serial_protocol
    for name, p in protocols.items():
        level = "error" if name in referenced else "warning"
        if not isinstance(p, dict):
            madd(level, f"protocol '{name}' is not a mapping", name, "protocols")
            continue
        check_proto(name, p, modes, level,
                    lambda lv, msg, _n=name: madd(lv, msg + ("" if lv == "error" or _n in referenced
                                                              else "  (not used by any run)"),
                                                  _n, "protocols"))

    if samp is not None:
        samples = samp.get("samples")
        if not isinstance(samples, dict):
            sadd("error", "'samples' must be a mapping of sample_<N> entries", "samples")
        else:
            for key in samples:
                if not re.fullmatch(r"sample_\d+", str(key)):
                    sadd("error", f"sample key '{key}' must look like sample_<number>", key)

    try:
        rep.items = expand(meas)
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        madd("error", f"runs: {exc}")
        return rep

    # A duplicate key nothing runs is a warning for this batch (table editing
    # stays locked regardless -- see the dialog); one a run uses is an error.
    used = referenced | {f"sample_{m['sample_index']}" for m in rep.items}
    for i in rep.issues:
        if "duplicate key" in i.message:
            key = i.message.split("'")[1]
            if key not in used and key not in ("runs", "protocols", "samples", "defaults"):
                i.level = "warning"
                i.message += " (not used by any run)"

    motion_checked: set = set()
    for m in rep.items:
        s_idx = m["sample_index"]
        sample = get_sample(samp, s_idx) if samp is not None else None
        m["_sample_name"] = (sample or {}).get("sample_name", "")
        if samp is not None and sample is None:
            if ("missing", s_idx) not in motion_checked:
                motion_checked.add(("missing", s_idx))
                sadd("error", f"sample_{s_idx} is used by run '{m['run_name']}' but not defined")
        elif sample is not None and ("fields", s_idx) not in motion_checked:
            motion_checked.add(("fields", s_idx))
            for f in SAMPLE_REQUIRED:
                if f not in sample:
                    sadd("error", f"sample_{s_idx}: missing {f}", f"sample_{s_idx}")
        if sample is not None and _yes_no(m.get("sample_move")) == "yes" \
                and ("motion", s_idx) not in motion_checked:
            motion_checked.add(("motion", s_idx))
            missing = [f for f in MOTION_FIELDS if f not in sample]
            if missing:
                sadd("error", f"sample_{s_idx}: protocol '{m['protocol_name']}' moves the "
                              f"sample but these fields are missing: {', '.join(missing)}",
                     f"sample_{s_idx}")
            for f in ("inner_pts", "outer_pts"):
                if f in sample and (_num(sample[f]) is None or _num(sample[f]) < 1):
                    sadd("error", f"sample_{s_idx}: {f} must be >= 1", f"sample_{s_idx}")
        est = estimate_s(m, modes)
        m["_est_s"] = est
        rep.total_s += est or 0.0
    return rep


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    mnt, sec = divmod(rem, 60)
    if h:
        return f"{h} h {mnt:02d} min"
    if mnt:
        return f"{mnt} min {sec:02d} s"
    return f"{seconds:.3g} s" if seconds < 10 else f"{sec} s"


# ── kernel dry run ───────────────────────────────────────────────────────────
# Defined silently in the user's kernel (ConsolePanel.run_silent), then called
# through ConsolePanel.query_values so the result comes back as a literal dict.
# Uses 8id-bits' OWN functions, so it validates exactly what the run will.

KERNEL_FUNC = "__bpilot_s8ide_dry_run"


def kernel_helper_source(module: str = KERNEL_MODULE) -> str:
    return f'''
def {KERNEL_FUNC}(meas_path, samp_path, check_hardware=False):
    import importlib
    out = {{"ok": True, "error": None, "items": [], "total_s": 0.0, "modes": None}}
    try:
        mp = importlib.import_module({module!r})
        out["modes"] = {{d: {{m: {{"needs_acq_period": bool(i.get("needs_acq_period")),
                                  "min_acq_time": i.get("min_acq_time")}}
                             for m, i in ms.items()}}
                        for d, ms in mp.ACQ_MODES.items()}}
        si = mp.read_yaml(samp_path)
        mi = mp.read_yaml(meas_path)
        ms = mp.expand_measurements(mi)
    except Exception as e:
        out["ok"] = False
        out["error"] = type(e).__name__ + ": " + str(e)
        return out
    keys = ("run_name", "protocol_name", "run_repeat", "sample_index", "detector",
            "mode", "att_level", "acq_time", "num_frames", "num_repeats")
    for m in ms:
        item = {{k: m.get(k) for k in keys}}
        item = {{k: (v if isinstance(v, (str, int, float, bool, type(None))) else str(v))
                for k, v in item.items()}}
        try:
            s = mp.get_sample(si, int(m["sample_index"]))
            item["sample_name"] = str(s.get("sample_name", ""))
            mp.normalize_measurement(m)
            mp.validate_detector_mode(m)
            mp.validate_detector_position_overrides(m)
            mp.validate_analysis_type(m)
            mp.validate_timing(m)
            mp.validate_counts(m)
            if check_hardware:
                mp.validate_required_devices_connected(m)
                mp.validate_sample_motion(m, s)
            est = (float(m["acq_period"]) * int(m["num_frames"])
                   + float(m.get("wait_time", 0))) * int(m["num_repeats"])
            item["est_s"] = est
            item["error"] = None
            out["total_s"] += est
        except Exception as e:
            item["error"] = type(e).__name__ + ": " + str(e)
            out["ok"] = False
        out["items"].append(item)
    return out
'''


def kernel_call_expr(meas_path: str, samp_path: str, check_hardware: bool = False) -> str:
    return f"{KERNEL_FUNC}({meas_path!r}, {samp_path!r}, check_hardware={bool(check_hardware)})"


# ── saving ───────────────────────────────────────────────────────────────────

def backup_path(path: str, now: _dt.datetime | None = None) -> str:
    stamp = (now or _dt.datetime.now()).strftime("%Y%m%d_%H%M%S")
    return f"{path}.bak_{stamp}"


def save_with_backup(path: str, text: str) -> str | None:
    """Write ``text`` to ``path``; copy the previous content to
    ``<path>.bak_<YYYYmmdd_HHMMSS>`` first. Returns the backup path (None for a
    new file). Writes via a temp file + rename so a crash can't truncate."""
    bak = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
        if old == text:
            return None
        bak = backup_path(path)
        with open(bak, "w", encoding="utf-8") as fh:
            fh.write(old)
    tmp = f"{path}.tmp_bpilot"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return bak


def unified_diff(old: str, new: str, name: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        fromfile=f"{name} (on disk)", tofile=f"{name} (edited)"))


# ── comment-preserving structured edits (ruamel.yaml) ────────────────────────

def _ryaml():
    y = _RYAML()                     # round-trip
    y.allow_duplicate_keys = True    # load anyway; editing is refused when dups exist
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def parse_cell(text: str):
    """Table cell -> YAML value (YAML 1.2 via ruamel, so ``no`` stays the
    string ``no`` and is written back as typed). Empty -> None (= remove)."""
    text = (text or "").strip()
    if text == "":
        return None
    if not HAVE_RUAMEL:
        return yaml.safe_load(text)
    try:
        return _ryaml().load(text)
    except Exception:  # noqa: BLE001
        return text


def cell_text(value) -> str:
    """YAML value -> one-line table cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, dict)):
        return yaml.safe_dump(_plain(value), default_flow_style=True, width=10**6,
                              sort_keys=False).strip()
    return str(value)


def _plain(v):
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, (bool, int, float)) or v is None:
        return v
    return str(v)


class EditDoc:
    """One file's ruamel round-trip document. Mutate, then :meth:`dump`."""

    def __init__(self, text: str) -> None:
        if not HAVE_RUAMEL:
            raise RuntimeError("ruamel.yaml is not installed")
        self._y = _ryaml()
        self.data = self._y.load(text) if text.strip() else CommentedMap()
        if self.data is None:
            self.data = CommentedMap()

    def dump(self) -> str:
        buf = io.StringIO()
        self._y.dump(self.data, buf)
        return buf.getvalue()

    # generic helpers --------------------------------------------------------
    def section(self, name: str, kind=dict):
        node = self.data.get(name)
        if node is None:
            node = CommentedMap() if kind is dict else CommentedSeq()
            self.data[name] = node
        return node

    @staticmethod
    def set_field(mapping, key: str, text: str) -> None:
        """Set ``mapping[key]`` from cell text; empty text removes the key."""
        val = parse_cell(text)
        if val is None:
            if key in mapping:
                del mapping[key]
            return
        mapping[key] = val

    @staticmethod
    def rename_key(mapping, old: str, new: str) -> None:
        """Rename keeping position (and the comments attached to the entry)."""
        if old == new:
            return
        if new in mapping:
            raise ValueError(f"'{new}' already exists")
        keys = list(mapping.keys())
        pos = keys.index(old)
        val = mapping.pop(old)
        mapping.insert(pos, new, val)

    @staticmethod
    def duplicate_entry(mapping, key: str, new_key: str) -> None:
        if new_key in mapping:
            raise ValueError(f"'{new_key}' already exists")
        keys = list(mapping.keys())
        mapping.insert(keys.index(key) + 1, new_key, copy.deepcopy(_strip_comments(mapping[key])))

    # protocols ----------------------------------------------------------------
    def protocols(self):
        return self.section("protocols")

    # runs -----------------------------------------------------------------------
    def runs(self):
        return self.section("runs", list)

    @staticmethod
    def set_run_field(run, key: str, text: str) -> None:
        text = (text or "").strip()
        if key in ("samples", "sample_range"):
            if not text:
                run.pop(key, None)
                return
            nums = [int(x) for x in re.split(r"[,\s]+", text.strip("[] ")) if x]
            seq = CommentedSeq(nums)
            seq.fa.set_flow_style()
            run[key] = seq
            other = "sample_range" if key == "samples" else "samples"
            run.pop(other, None)
        elif key == "protocols":
            names = [x for x in re.split(r"[,\s]+", text.strip("[] ")) if x]
            run["protocols"] = CommentedSeq(names)
        else:
            EditDoc.set_field(run, key, text)

    def add_run(self, name: str, samples: list[int], protocols: list[str]) -> None:
        run = CommentedMap()
        run["name"] = name
        seq = CommentedSeq(samples)
        seq.fa.set_flow_style()
        run["samples"] = seq
        run["protocols"] = CommentedSeq(protocols)
        run["repeats"] = 1
        self.runs().append(run)

    # samples ----------------------------------------------------------------------
    def samples(self):
        return self.section("samples")

    def defaults(self):
        return self.section("defaults")

    def next_sample_key(self) -> str:
        nums = [int(m.group(1)) for k in self.samples()
                if (m := re.fullmatch(r"sample_(\d+)", str(k)))]
        return f"sample_{(max(nums) + 1) if nums else 1}"


def _strip_comments(node):
    """Deep copy without ruamel comment attachments (a duplicated entry should
    not repeat the original's trailing comment block)."""
    if isinstance(node, dict):
        m = CommentedMap()
        for k, v in node.items():
            m[k] = _strip_comments(v)
        return m
    if isinstance(node, list):
        s = CommentedSeq([_strip_comments(x) for x in node])
        if getattr(node, "fa", None) is not None and node.fa.flow_style():
            s.fa.set_flow_style()
        return s
    return node


# ── parsing a plan command (pre-run confirmation) ────────────────────────────

def files_from_command(command: str, cfg_get) -> tuple[str, str, str, str] | None:
    """For a ``run_measurement_info(...)``-style command return
    ``(plan, schema, measurement_path, sample_path)``; None for anything else.
    A path that is not a plain string literal (the default constant) resolves
    to the default file in :func:`default_dir` -- the kernel's USER_PLAN_DIR."""
    import ast

    for line in command.splitlines():
        line = line.strip()
        if not line or line.startswith(("from ", "import ", "#")):
            continue
        try:
            tree = ast.parse(line, mode="eval")
        except SyntaxError:
            continue
        call = tree.body
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) \
                and call.func.id == "RE" and call.args and isinstance(call.args[0], ast.Call):
            call = call.args[0]
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
            continue
        plan = call.func.id
        if plan not in RUN_PLANS:
            continue
        schema = RUN_PLANS[plan]
        d = default_dir(cfg_get)
        meas = os.path.join(d, DEFAULT_FILES[schema])
        samp = os.path.join(d, DEFAULT_FILES["sample"])
        args = {kw.arg: kw.value for kw in call.keywords}
        for pos, name in zip(call.args, ("measurement_info_file", "sample_info_file")):
            args.setdefault(name, pos)
        for name, node in args.items():
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if name == "measurement_info_file":
                    meas = os.path.expanduser(node.value)
                elif name == "sample_info_file":
                    samp = os.path.expanduser(node.value)
        return plan, schema, meas, samp
    return None


def read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None
