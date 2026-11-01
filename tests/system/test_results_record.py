"""A real simulator run recorded by dv-flow-mgr's run recorder: two
SimUVMCase runs (one passing, one failing) under a SimSuiteReport. The
record validates against the results schema, and the failure points at the
UVM_ERROR line of the failing case's sim.log."""
import asyncio
import json
import os

import jsonschema
import pytest

from dv_flow.mgr import PackageLoader, TaskSetRunner
from dv_flow.mgr.task_graph_builder import TaskGraphBuilder
from dv_flow.mgr.results.model import results_json_schema
from dv_flow.mgr.results.recorder import ResultsRecorder

import shutil

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "unit", "data", "simrun")
SIMS = ["vlt"] if shutil.which("verilator") else []


@pytest.mark.parametrize("sim", SIMS)
def test_uvm_pass_fail_record(tmpdir, sim):
    rundir = os.path.join(str(tmpdir), "rundir")
    pkg = PackageLoader().load_rgy(["std", "hdlsim", "hdlsim.%s" % sim])
    b = TaskGraphBuilder(pkg, rundir)
    runner = TaskSetRunner(rundir, builder=b)

    class _R:
        @staticmethod
        def findType(n):
            return b._findType(pkg, n)

    src = b.mkTaskNode("std.FileSet", name="src", type="systemVerilogSource",
                       base=DATA_DIR, include="simrun_uvm.sv")
    img = b.mkTaskNode("hdlsim.%s.SimImage" % sim, name="img", needs=[src],
                       top=["simrun_uvm"])
    ok = b.mkTaskNode("hdlsim.%s.SimUVMCase" % sim, name="ok", needs=[img],
                      testname="ok_test")
    bad = b.mkTaskNode("hdlsim.%s.SimUVMCase" % sim, name="bad", needs=[img],
                       testname="bad_test", plusargs=["fail"])
    suite = b.mkTaskNode("hdlsim.SimSuiteReport", name="suite", needs=[ok, bad])

    rec = ResultsRecorder(runner, [suite], rundir, "20261031-000000",
                          resolve=_R.findType)
    runner.add_event_listener(rec.event)
    asyncio.run(runner.run(suite))
    assert runner.status != 0          # the suite report is the CI gate
    rec.record()

    with open(rec.path) as f:
        d = json.load(f)
    jsonschema.validate(d, results_json_schema())

    r = d["result"]
    assert r["type"] == "hdlsim.SuiteResult"
    assert r["types"] == ["hdlsim.SuiteResult", "std.SuiteResult", "std.Result"]
    # the gated suite failure is accounted for by the SuiteResult itself
    assert not any(c["name"] == "_tasks" for c in r.get("children", []))
    s = d["summary"]
    assert s["status"] == "fail"
    assert s["counts"]["total"] == 2 and s["counts"]["pass"] == 1 and s["counts"]["fail"] == 1
    assert len(s["failures"]) == 1
    f = s["failures"][0]
    assert f["path"].endswith("/bad_test") or f["path"].endswith("/bad")
    assert f["msg"].startswith("UVM_ERROR x2")
    assert [c["name"] for c in f["checks"]] == ["uvm_errors"]
    log = f["log"]
    with open(log["path"]) as lf:
        line = lf.read().splitlines()[log["line"] - 1]
    assert line.startswith("UVM_ERROR @ 10:")
