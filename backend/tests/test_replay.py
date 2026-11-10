"""frontend/static/replay.js — playing a recorded run back, sped up, in node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPLAY = Path(__file__).resolve().parents[2] / "frontend" / "static" / "replay.js"
_NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(_NODE is None, reason="node is not installed")

_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const opts = JSON.parse(process.env.REPLAY_OPTS);
vm.runInThisContext(fs.readFileSync(opts.path, 'utf8'), { filename: 'replay.js' });
const seen = [];
const ctrl = new AbortController();
const t0 = Date.now();
if (opts.abortAfterMs != null) setTimeout(() => ctrl.abort(), opts.abortAfterMs);
globalThis.replayRun(opts.steps, (step) => seen.push([step.stage, Date.now() - t0]),
                     { targetMs: opts.targetMs, minStepMs: opts.minStepMs, signal: ctrl.signal })
  .then(() => process.stdout.write(JSON.stringify({ seen, total: Date.now() - t0 })));
"""


def _replay(steps, target_ms=200, min_step_ms=10, abort_after_ms=None):
    env = {"REPLAY_OPTS": json.dumps({
        "path": str(_REPLAY), "steps": steps, "targetMs": target_ms,
        "minStepMs": min_step_ms, "abortAfterMs": abort_after_ms,
    })}
    proc = subprocess.run([_NODE, "-e", _HARNESS], env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_STEPS = [
    {"stage": "fetch", "message": "", "t": 0},
    {"stage": "ledger", "message": "", "t": 60},
    {"stage": "draft:news", "message": "", "t": 120},
    {"stage": "done", "message": "", "t": 180},
]


def test_every_step_is_rendered_in_order():
    out = _replay(_STEPS)
    assert [s for s, _ in out["seen"]] == ["fetch", "ledger", "draft:news", "done"]


def test_a_three_minute_run_is_squeezed_into_the_target():
    out = _replay(_STEPS, target_ms=200)
    assert 150 <= out["total"] <= 600


def test_each_step_gets_at_least_the_minimum():
    steps = [{"stage": f"s{i}", "message": "", "t": 0.001 * i} for i in range(5)]
    out = _replay(steps, target_ms=10, min_step_ms=40)
    times = [t for _, t in out["seen"]]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= 30


def test_abort_skips_the_rest():
    out = _replay(_STEPS, target_ms=3000, abort_after_ms=100)
    assert len(out["seen"]) < len(_STEPS)
    assert out["total"] < 1500


def test_no_steps_resolves_at_once():
    out = _replay([])
    assert out["seen"] == [] and out["total"] < 200
