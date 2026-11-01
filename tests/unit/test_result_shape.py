"""hdlsim's verdict items in the std.Result shape (dv-flow-mgr results).

Every emitted case is a std.TestResult; the verdict table becomes named
checks that never disagree with the parsed verdict; diagnostics point into
the log; artifact roles use the std vocabulary."""
import glob
import os
import types
import asyncio

import pytest

from dv_flow.mgr import PackageLoader, FileSet
from dv_flow.mgr.task_graph_builder import TaskGraphBuilder
from dv_flow.mgr.task_run_ctxt import TaskRunCtxt
from dv_flow.mgr.type_match import is_a
from dv_flow.mgr.results import api as R
from dv_flow.mgr.results.convert import to_node
from dv_flow.mgr.results.lineage import type_lineage
from dv_flow.mgr.results.summary import compute_summary
from dv_flow.libhdlsim.sim_check import SimUVMCheck, SimCheck, SimSuiteReport
from dv_flow.libhdlsim.uvm_log_parser import parse_uvm_log, parse_sim_log

DATA = os.path.join(os.path.dirname(__file__), "data")
UVM_LOGS = sorted(glob.glob(os.path.join(DATA, "uvm_logs", "*.log")))
DIAG_LOGS = sorted(glob.glob(os.path.join(DATA, "diag", "*.log")))
STD_ROLES = {"log", "report", "waves", "cov", "netlist", "checkpoint", "image",
             "data", "profile", "other"}

# Verdict-table rows the committed corpus does not cover.
SYNTH = {
    "summary_nonzero_exit.log": ("--- UVM Report Summary ---\n"
                                 "UVM_ERROR :    0\nUVM_FATAL :    0\n$finish\n", 3),
    "test_failed_banner.log": ("--- UVM Report Summary ---\nUVM_ERROR :    0\n"
                               "UVM_FATAL :    0\n** TEST FAILED **\n", 0),
    "uvm_fatal.log": ("UVM_FATAL /x/tb.sv(9) @ 100: uvm_test_top [CFG] no config\n"
                      "--- UVM Report Summary ---\nUVM_ERROR :    0\n"
                      "UVM_FATAL :    1\n", 0),
    "finished_no_summary.log": ("hello\n$finish called\n", 0),
}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("shape")
    pkg = PackageLoader().load_rgy(["std", "hdlsim"])
    b = TaskGraphBuilder(pkg, str(tmp))

    class _Resolver:
        @staticmethod
        def findType(name):
            return b._findType(pkg, name)
    loader = _Resolver
    ctxt = TaskRunCtxt(runner=b, ctxt=None, rundir=str(tmp))
    synth = []
    for name, (text, rs) in SYNTH.items():
        p = tmp / name
        p.write_text(text)
        synth.append((str(p), rs))
    return loader, b, ctxt, synth


def _run(b, ctxt, log, status=0, uvm=True, name="case0"):
    fs = [FileSet(filetype="simLog", basedir=os.path.dirname(log),
                  files=[os.path.basename(log)], attributes=["role=log"]),
          FileSet(filetype="simTrace", basedir=os.path.dirname(log),
                  files=["waves.fst"], attributes=["role=trace"]),
          FileSet(filetype="simStats", basedir=os.path.dirname(log),
                  files=["sim_stats.json"], attributes=["role=stats"])]
    srr = b.mkDataItem("hdlsim.SimRunResult", status=status, sim="vlt", mode="test",
                       walltime_s=0.5, artifacts=fs,
                       stats={"walltime_s": 0.5, "simtime": "608us", "maxrss_mb": 12.0})
    inp = types.SimpleNamespace(
        inputs=[srr], name="pkg." + name, rundir=os.path.dirname(log),
        params=types.SimpleNamespace(name=name, testname="t_test", uvm=uvm))
    out = asyncio.run((SimUVMCheck if uvm else SimCheck)(ctxt, inp))
    assert out.status == 0
    return out.output[0]


def _corpus(env):
    _, _, _, synth = env
    return [(p, 0) for p in UVM_LOGS] + [(p, 0) for p in DIAG_LOGS] + synth


def test_case_is_a_std_test_result(env):
    loader, b, ctxt, _ = env
    tr = _run(b, ctxt, UVM_LOGS[0])
    assert tr.type == "hdlsim.TestResult"
    assert is_a(tr.type, "std.TestResult", loader.findType)
    assert type_lineage(tr.type, loader.findType) == [
        "hdlsim.TestResult", "std.TestResult", "std.Result"]
    assert tr.task == "pkg.case0"


@pytest.mark.parametrize("uvm", [True, False])
def test_verdict_unchanged_and_explained(env, uvm):
    """Over the whole log corpus: the TestResult's status is the parser's,
    finish() over the checks gives it back, and a non-pass has a non-pass
    check."""
    _, b, ctxt, _ = env
    for log, rs in _corpus(env):
        for status in sorted({rs, 0, 1}):
            parsed = (parse_uvm_log if uvm else parse_sim_log)(log, run_status=status)
            tr = _run(b, ctxt, log, status=status, uvm=uvm)
            assert tr.status == parsed["status"], (log, status)
            assert tr.passed == parsed["passed"]
            again = R.finish({"status": parsed["status"],
                              "checks": [dict(c) for c in tr.checks]})
            assert again["status"] == parsed["status"], (log, status, tr.checks)
            if tr.status != "pass":
                assert any(c["status"] != "pass" for c in tr.checks), (log, status)
                assert tr.msg, (log, status)
            else:
                assert all(c["status"] == "pass" for c in tr.checks)


def test_checks_are_named(env):
    _, b, ctxt, _ = env
    tr = _run(b, ctxt, os.path.join(DATA, "uvm_logs", "fail_uvm_error.log"))
    names = [c["name"] for c in tr.checks]
    assert names == ["uvm_errors", "uvm_fatals", "sim_errors", "sim_fatals",
                     "assertions", "sim_exit", "test_done"]
    failing = {c["name"]: c for c in tr.checks if c["status"] == "fail"}
    assert set(failing) == {"uvm_errors"}
    assert failing["uvm_errors"]["value"] == 3
    assert tr.metrics["uvm_errors"]["value"] == 3.0
    assert tr.msg.startswith("UVM_ERROR x3: [MISCOMPARE] channel 0")


def test_diagnostics_point_into_the_log(env):
    _, b, ctxt, _ = env
    log = os.path.join(DATA, "uvm_logs", "fail_uvm_error.log")
    tr = _run(b, ctxt, log)
    assert tr.diagnostics
    for d in tr.diagnostics:
        assert d["loc"]["path"] == log
        assert isinstance(d["loc"]["line"], int)
        assert "msg" in d and "message" not in d
    d0 = tr.diagnostics[0]
    assert d0["category"] == "uvm"
    assert d0["src_loc"] == {"path": "/home/x/tests/wb_dma_scoreboard.svh", "line": 120}
    with open(log) as f:
        assert "UVM_ERROR" in f.read().splitlines()[d0["loc"]["line"] - 1]


def test_sim_diag_categories(env):
    _, b, ctxt, _ = env
    tr = _run(b, ctxt, os.path.join(DATA, "diag", "vcs_sva_default.log"), uvm=False)
    cats = {d["category"] for d in tr.diagnostics}
    assert cats <= {"sva", "sim", "tool"} and cats


def test_roles(env):
    _, b, ctxt, _ = env
    tr = _run(b, ctxt, UVM_LOGS[0])
    roles = set()
    for a in tr.artifacts:
        roles |= {x[5:] for x in a.attributes if x.startswith("role=")}
    assert roles == {"log", "waves", "data"}
    assert roles <= STD_ROLES


def test_metrics_have_units(env):
    _, b, ctxt, _ = env
    tr = _run(b, ctxt, UVM_LOGS[0])
    assert tr.metrics["walltime_s"]["unit"] == "s"
    assert tr.metrics["maxrss_mb"]["unit"] == "MB"
    assert tr.metrics["simtime"] == {"value": 608.0, "unit": "us", "better": "none",
                                     "label": "Sim time"}
    assert tr.stats["walltime_s"] == 0.5          # alias kept


def test_suite_summary_points_at_uvm_error(env):
    loader, b, ctxt, _ = env
    good = _run(b, ctxt, os.path.join(DATA, "uvm_logs", "pass_sw_copy.log"), name="good")
    bad = _run(b, ctxt, os.path.join(DATA, "uvm_logs", "fail_uvm_error.log"), name="bad")
    out = asyncio.run(SimSuiteReport(ctxt, types.SimpleNamespace(
        inputs=[good, bad], name="pkg.uvm-tests", rundir="")))
    sr = out.output[0]
    assert is_a(sr.type, "std.SuiteResult", loader.findType)
    assert sr.passed is False and sr.npassed == 1 and sr.counts["pass"] == 1
    node = to_node(sr, loader.findType)
    s = compute_summary(node)
    assert s.counts["total"] == 2 and s.counts["fail"] == 1
    f = s.failures[0]
    assert f.path == "uvm-tests/bad"
    assert f.log.line == 2
    assert [c.name for c in f.checks] == ["uvm_errors"]


def test_rollup_parity_with_sim_stats():
    """std's metric roll-up matches libhdlsim's suite `stats` aggregation
    for every key both know: same rule, same `<key>`/`_max`/`_mean` values."""
    from dv_flow.mgr.results.registry import lookup
    from dv_flow.mgr.results.rollup import metric_rule, rollup_metrics
    from dv_flow.libhdlsim import sim_stats
    shared = [k for k, (_u, agg, _d) in sim_stats.STAT_KEYS.items()
              if lookup(k) is not None and agg in ("sum", "max")]
    assert {"walltime_s", "cpu_total_s", "maxrss_mb", "simtime_s"} <= set(shared)
    for k in shared:
        assert metric_rule(k) == sim_stats.STAT_KEYS[k][1], k
    cases = [{k: 1.0 + i * 0.37 for k in shared} for i in range(4)]
    old = sim_stats.aggregate(cases)
    new = rollup_metrics([{"metrics": c} for c in cases], detail=True)
    for k, v in old.items():
        base = k[:-4] if k.endswith("_max") else k[:-5] if k.endswith("_mean") else k
        if base in shared:
            assert new[k]["value"] == v, k
