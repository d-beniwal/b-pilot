#!/bin/bash

# starter_scripts/bits_8ide.sh
# ---------------------------------------------------------------------------
# BITS variant of mpe.sh, for the APS 8-ID-E **BITS** instrument
# (the `8id-bits` checkout, package `id8_common`) rather than the
# `mpe_bluesky` tree.  Same mechanism as bits_3idc.sh -- only the package, the
# default conda env, and the optional Data Management setup differ.
#
# Two things differ from the MPE starter:
#
#  1. **Environment.**  The kernel runs in conda env `8idbits_bpilot` -- the env
#     whose editable install of `id8-bits` points at THIS checkout, not at the
#     production /home/beams10/8IDIUSER/bluesky tree.  Override with
#     BPILOT_KERNEL_ENV.  The generic BLUESKY_CONDA_ENV is deliberately NOT
#     honored: ~/.bash_aliases exports it (bluesky_2024_3) for the legacy
#     blueskyStarter.sh, so every shell -- and therefore the GUI and this
#     script -- inherits it, and it silently sent the kernel to the wrong env
#     (ModuleNotFoundError: id8_common / apsbits).  If the env cannot be
#     activated this script now STOPS (see fail_start) instead of carrying on
#     with whatever python it happens to be running under.
#  2. **No IPython profile.**  MPE relies on an `ipython --profile=bluesky`
#     whose startup script does the collection import.  8-ID has no such
#     profile -- its own starter just runs
#     `ipython -i -c "from <pkg>.startup import *"`.  So this starts a plain
#     ipykernel and runs `from id8_common.startup import *` itself, via
#     --IPKernelApp.exec_lines (see the kernel-launch section at the bottom).
#  3. **nest_asyncio is applied here too**, ahead of that import — same
#     section.
#
# 8-ID's own starter sources APS Data Management's `dm.setup.sh` first.  This
# one does too, but only if the file exists (override the location with
# DM_SETUP_FILE) and never fails the launch over it.  The default is the
# current 8-ID station, /home/dm_id/etc/dm.setup.sh.  (The old
# /home/dm/etc/dm.setup.sh is the retired 8IDI station: it prints "no longer
# supported", fails on a missing /home/dm/opt/conda, and still exports the old
# DM_STATION_NAME=8IDI settings -- iconfig.yml in 8id-bits still names it, but
# nothing reads that key.)
#
# The MPE starter's dm_experiment/setup_file bookkeeping is deliberately NOT
# reproduced: those files drive `instrument/session_logs.py`, which does not
# exist in a BITS instrument.  The arguments are still accepted (and echoed)
# so the calling convention stays identical to the MPE starter's.
#
# Usage:
#   bits_8ide.sh <dm_experiment> <setup_file> <connection_file> <screen_session>
#
# Lives in the GUI bundle's starter_scripts/ dir, alongside mpe.sh.
# ---------------------------------------------------------------------------

# b-pilot's own variable on purpose -- NOT BLUESKY_CONDA_ENV (see note 1 above).
DEFAULT_ENV=8idbits_bpilot
export ENV_NAME="${BPILOT_KERNEL_ENV:-${DEFAULT_ENV}}"

# Abort the launch with a reason that survives.  B-PILOT starts this script with
# stdout/stderr discarded and, when no kernel appears, can only report the
# generic "kernel did not write its connection file".  So the reason is also
# written next to the connection file:
#     ~/.bluesky_pilot/<beamline>/starter_error.log
fail_start () {  # $1 = reason
    echo "ERROR: $1" >&2
    if [ -n "${CONNECTION_FILE}" ]; then
        printf '%s  bits_8ide.sh: %s\n' "$(date '+%F %T')" "$1" \
            > "$(dirname "${CONNECTION_FILE}")/starter_error.log" 2>/dev/null
    fi
    exit 3
}


# ── environment activation (same probe order as the MPE starter) ────────────

pick () {  # activate ENV_NAME using (conda) from given arg
    ARG="${1}"
    if [ "${ARG}" == "" ]; then
        return 1
    fi
    if [ -d "${ARG}" ]; then
        pick "${ARG}/bin/conda"
        if [ "${cmd_base}" != "" ]; then
            return 0
        fi
        return 1
    fi
    CMD=$(which ${ARG})
    if [ "${CMD}" == "" ]; then
        return 1
    fi
    if [ -x "${CMD}" ]; then
        match_env_name=$( \
            ${CMD} env list \
            | grep "^[ ]*${ENV_NAME} " \
            | awk '{print $1}' \
        )
        if [ "${match_env_name}" != "" ]; then
            cmd_base=$(basename "${CMD}")
            case "${cmd_base}" in
                conda | mamba)
                    source "$(dirname ${CMD})/activate" base
                    "${cmd_base}" activate "${ENV_NAME}"
                    return 0
                    ;;
                *)
                    return 1
                    ;;
            esac
        fi
    fi
    return 2
}

pick_environment_executable () {  # Activate the environment (first hit wins)
    pick "/APSshare/miniconda/x86_64" \
    || pick "${HOME}" \
    || pick "conda" \
    || pick "/opt/miniconda3" \
    || pick "${HOME}/Apps/miniconda" \
    || pick "${HOME}/anaconda3" \
    || pick "${HOME}/Apps/anaconda"

    echo "==> CONDA_PREFIX=${CONDA_PREFIX}"
    # Success means conda actually landed in ENV_NAME -- a conda that merely
    # listed the env but failed to activate it must not count.
    if [ "${cmd_base}" != "" ] && [ "$(basename "${CONDA_PREFIX:-}")" == "${ENV_NAME}" ]; then
        echo "$(which python) -- $(python --version)"
        return 0
    fi
    echo "Could not activate environment: '${ENV_NAME}'"
    return 3
}


# ── arguments ───────────────────────────────────────────────────────────────

if [ "$#" -lt 2 ]; then
    echo "Usage: $0 <dm_experiment> <setup_file> <connection_file> <screen_session>"
    exit 1
fi

DM_EXPERIMENT="$1"
SETUP_FILE="$2"
CONNECTION_FILE="$3"
SCREEN_NAME="$4"

# Clear the previous failure note, if any, so a stale one can't mislead.
if [ -n "${CONNECTION_FILE}" ]; then
    rm -f "$(dirname "${CONNECTION_FILE}")/starter_error.log" 2>/dev/null
fi

# Recorded for the operator's benefit only -- a BITS instrument has no
# user_defaults/dm_experiment.txt for these to be written into.
echo "==> experiment '${DM_EXPERIMENT:-<unset>}', setup '${SETUP_FILE:-<unset>}'"

# ── APS Data Management (optional, never fatal) ─────────────────────────────
DM_SETUP="${DM_SETUP_FILE:-/home/dm_id/etc/dm.setup.sh}"
if [ -f "${DM_SETUP}" ]; then
    echo "==> sourcing DM setup: ${DM_SETUP}"
    source "${DM_SETUP}" || echo "==> WARNING: DM setup failed; continuing without it."
else
    echo "==> no DM setup file at ${DM_SETUP}; continuing without it."
fi

# ── activate the environment ────────────────────────────────────────────────
# No fallback to the current python: a kernel in the wrong env comes up looking
# healthy and only fails later at `from id8_common.startup import *`.
pick_environment_executable \
    || fail_start "could not activate conda env '${ENV_NAME}' (CONDA_PREFIX='${CONDA_PREFIX}'); no kernel was started. Check 'conda env list' for '${ENV_NAME}', or set BPILOT_KERNEL_ENV to another env."

# ── start the KERNEL (not a REPL) in a detached screen session ──────────────
# No --profile: this starter runs the instrument import itself via
# --IPKernelApp.exec_lines (see below).
if [ -z "${CONNECTION_FILE}" ] || [ -z "${SCREEN_NAME}" ]; then
    echo "ERROR: connection file and screen session name are required."
    exit 2
fi

# ── startup commands run inside the kernel (--IPKernelApp.exec_lines) ───────
# These run in the kernel's IPython USER namespace at init, so the names they
# bind are visible to every later console cell. `python -c "from x import *"`
# ahead of launch_new_instance() does NOT work for this: IPython builds a fresh
# `__main__` for the shell and the launcher's own namespace is discarded
# (verified -- the names silently vanish). exec_lines is the mechanism.
#
# 1. nest_asyncio -- apsbits' `make_devices()` is synchronous and calls
#    `asyncio.run()`, illegal inside the event loop ipykernel already runs in
#    its main thread. make_devices swallows the RuntimeError and only logs it,
#    so the session comes up with an EMPTY oregistry and dies much later on the
#    first `oregistry[...]` lookup (`ComponentNotFound: 'eiger2'`) -- three
#    steps downstream of the real cause. Applying nest_asyncio makes the loop
#    reentrant. 8-ID's own starter (`ipython -i -c ...`) never needed it: terminal
#    IPython has no running loop during a plain statement. Must precede (2).
# 2. The instrument import itself, replacing B-PILOT's `bluesky_startup`
#    profile setting (now blank for this profile).
#
# Both live here rather than in the profile config because they describe how
# this kernel is brought up, not a beamline preference -- and because a
# starter change actually ships with a `git pull`, whereas a profile change
# never reaches a workstation that already has an active_config.json (see
# .context/DECISIONS.md, 2026-09-03 5th entry).
#
# ⚠ TRADE-OFF, deliberate: exec_lines run before any client can connect, so
# their output is published to iopub with nobody subscribed and is DISCARDED --
# it reaches neither B-PILOT's console nor this screen session. A failing
# import leaves the kernel up and apparently healthy. If devices are missing,
# re-run the import by hand in the B-PILOT console to see the real traceback.
# Verified against ipykernel 7.3.0.
if python -c "import nest_asyncio" 2>/dev/null; then
    EXEC_LINES='["import nest_asyncio; nest_asyncio.apply()", "from id8_common.startup import *"]'
else
    EXEC_LINES='["from id8_common.startup import *"]'
    echo "==> WARNING: 'nest_asyncio' is not installed in env '${ENV_NAME}'."
    echo "    apsbits' device loading will fail and the session will start"
    echo "    with NO devices (surfacing later as ComponentNotFound)."
    echo "    Fix:  conda activate ${ENV_NAME} && pip install nest_asyncio"
fi

echo "==> starting ipykernel in screen '${SCREEN_NAME}' at ${CONNECTION_FILE}"
echo "==> kernel startup lines: ${EXEC_LINES}"
screen -dmS "${SCREEN_NAME}" bash -c \
    "python -X frozen_modules=off -m ipykernel_launcher -f '${CONNECTION_FILE}' --IPKernelApp.exec_lines='${EXEC_LINES}'"
