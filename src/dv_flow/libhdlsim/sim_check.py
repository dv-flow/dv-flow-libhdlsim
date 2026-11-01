#****************************************************************************
#* sim_check.py
#*
#* Copyright 2023-2025 Matthew Ballance and Contributors
#*
#* Licensed under the Apache License, Version 2.0 (the "License"); you may
#* not use this file except in compliance with the License.
#* You may obtain a copy of the License at:
#*
#*   http://www.apache.org/licenses/LICENSE-2.0
#*
#* Unless required by applicable law or agreed to in writing, software
#* distributed under the License is distributed on an "AS IS" BASIS,
#* WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#* See the License for the specific language governing permissions and
#* limitations under the License.
#*
#****************************************************************************
"""Check pytasks: turn a SimRunResult into an interpreted TestResult verdict.

`SimCheck`    -- generic base: verdict from the simulator exit code AND the
                 log's simulator diagnostics (`uvm_log_parser.parse_sim_log`):
                 a simulator can fail an assertion and still exit 0.
`SimUVMCheck` -- UVM specialization: the exit code is NOT the verdict (a UVM
                 `$finish` exits 0 with UVM_ERROR>0), so it parses the UVM log
                 (`uvm_log_parser.parse_uvm_log`) for the authoritative verdict
                 -- the UVM summary plus the simulator's own diagnostics, since
                 a clean summary does not cover an SVA failure.

Both run with `rundir: inherit`, so `input.rundir` is the SAME directory the
SimRun wrote its `sim.log` into. The verdict travels as *data* (a TestResult):
on a non-pass the task emits an Error marker for visibility but still returns
status 0, so one failing case does not abort a suite -- the suite's
SimSuiteReport is the CI gate. Only an infrastructure failure (no SimRunResult
input, or a missing sim log) fails the task itself. Both checks need the log.
"""

import json
import os
import re
from dv_flow.mgr import FileSet, TaskDataResult
from dv_flow.libhdlsim import cov, sim_stats
from dv_flow.libhdlsim.uvm_log_parser import parse_uvm_log, parse_sim_log


def _maps(result):
    """(stats, runinfo) copied off a SimRunResult, tolerating an older producer
    that carries neither."""
    def _m(name):
        v = getattr(result, name, None)
        return dict(v) if isinstance(v, dict) else {}
    return _m("stats"), _m("runinfo")


def _artifact_fields(a):
    """(filetype, basedir, files) tolerating a FileSet object OR a dict (the
    latter can occur if an artifact crossed a serialization boundary)."""
    if isinstance(a, dict):
        return a.get("filetype"), a.get("basedir"), list(a.get("files") or [])
    return (getattr(a, "filetype", None),
            getattr(a, "basedir", None),
            list(getattr(a, "files", None) or []))


def _as_fileset(a):
    """Normalize an artifact back to a FileSet for the TestResult output."""
    if isinstance(a, FileSet):
        return a
    ft, bd, files = _artifact_fields(a)
    kwargs = dict(filetype=ft, basedir=bd, files=files)
    attrs = a.get("attributes") if isinstance(a, dict) else getattr(a, "attributes", None)
    if attrs:
        kwargs["attributes"] = list(attrs)
    return FileSet(**kwargs)


# Log-derived tallies copied into a TestResult's `stats`, so a suite totals
# them like every other metric.
_TALLY_KEYS = ("errors", "warnings", "fatals", "infos",
               "sim_errors", "sim_fatals", "assertion_failures")


def _severity_stats(parsed, uvm=True):
    """Log-derived tallies as `stats` keys. A generic check has no UVM
    tallies, so it reports only the simulator's."""
    keys = _TALLY_KEYS if uvm else _TALLY_KEYS[4:]
    return {k: parsed[k] for k in keys if k in parsed}


# Simulator-diagnostic categories (sim_diag) as std Diagnostic categories.
_DIAG_CATEGORY = {"assertion": "sva", "check": "sim", "tool": "tool", "uvm": "uvm"}

# Legacy artifact roles (renamed in the std vocabulary).
_ROLE_RENAMES = {"trace": "waves", "stats": "data"}

# sim_stats keys published as metrics (when measured).
_STAT_METRICS = ("walltime_s", "cpu_total_s", "maxrss_mb", "sim_mem_mb",
                 "simtime_s", "sim_speed_s_per_s", "cycles", "transactions")

_SIMTIME_RE = re.compile(r"^\s*([0-9.]+(?:[eE][-+]?[0-9]+)?)\s*([a-z]+)\s*$")


def _std_diagnostics(parsed, log_path):
    """The parsed UVM report lines and simulator diagnostics as std
    Diagnostic maps: `loc` is the log line, `src_loc` the source the message
    is about. UVM lines first; the Result keeps the most severe first."""
    from dv_flow.mgr.results.convert import convert_diagnostic
    ret = []
    for d in list(parsed.get("uvm_diagnostics") or []) + list(parsed.get("diagnostics") or []):
        dd = dict(d)
        dd["category"] = _DIAG_CATEGORY.get(dd.get("category"), dd.get("category") or "sim")
        dg = convert_diagnostic(dd, log_path)
        if "loc" in dg and log_path:
            dg["loc"].setdefault("path", log_path)
        ret.append(dg)
    return ret


def _std_metrics(parsed, stats, run_status, uvm):
    """Counts the checks read, plus the run's measurements, with units and
    directions from the std metric registry."""
    from dv_flow.mgr.results import api as R
    m = {}
    if uvm:
        m["uvm_errors"] = R.metric(parsed["errors"], name="uvm_errors")
        m["uvm_fatals"] = R.metric(parsed["fatals"], name="uvm_fatals")
        m["uvm_warnings"] = R.metric(parsed["warnings"], name="uvm_warnings")
    m["sim_errors"] = R.metric(parsed["sim_errors"], name="sim_errors")
    m["sim_fatals"] = R.metric(parsed["sim_fatals"], name="sim_fatals")
    m["assertion_failures"] = R.metric(parsed["assertion_failures"], name="assertion_failures")
    m["sim_exit"] = R.metric(run_status or 0, name="sim_exit")
    for k in _STAT_METRICS:
        v = stats.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            m[k] = R.metric(v, name=k)
    simtime = stats.get("simtime")
    if isinstance(simtime, str):
        mt = _SIMTIME_RE.match(simtime)
        if mt:
            m["simtime"] = R.metric(float(mt.group(1)), mt.group(2), "none", "Sim time")
    for k in cov.KINDS:
        v = stats.get("cov_%s_pct" % k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            m["cov_%s_pct" % k] = R.metric(v, name="cov_%s_pct" % k)
    return m


def verdict_checks(parsed, run_status, uvm=True):
    """The verdict table (`uvm_log_parser`) as named checks, so a failure
    says which rule failed. Built so that no check is worse than the parsed
    verdict -- `results.api.finish()` over them gives back the same status --
    and so that every non-pass verdict has at least one non-pass check."""
    from dv_flow.mgr.results import api as R
    st = parsed["status"]
    rs = run_status or 0
    ret = []

    def count(name, metric, value):
        ret.append(R.check(name, "pass" if not value else "fail", metric, "==", 0,
                           value=value))

    if uvm:
        count("uvm_errors", "uvm_errors", parsed["errors"])
        count("uvm_fatals", "uvm_fatals", parsed["fatals"])
    count("sim_errors", "sim_errors", parsed["sim_errors"])
    count("sim_fatals", "sim_fatals", parsed["sim_fatals"])
    count("assertions", "assertion_failures", parsed["assertion_failures"])

    # A nonzero exit is a verdict input; it is `error` (no clean verdict)
    # only when nothing else explains the run.
    exit_st = "pass" if rs == 0 else ("error" if st == "error" else "fail")
    ret.append(R.check("sim_exit", exit_st, "sim_exit", "==", 0, value=rs))

    if uvm:
        if parsed.get("saw_summary"):
            if parsed.get("test_failed"):
                ret.append(R.check("test_done", "fail", msg="UVM reported ** TEST FAILED **"))
            else:
                ret.append(R.check("test_done", "pass", msg="UVM report summary seen"))
        else:
            if parsed.get("crash"):
                why = "the simulator crashed before the UVM report"
            elif st == "timeout":
                why = "no $finish: the run did not complete"
            elif st == "fail" and not (parsed["errors"] or parsed["fatals"] or parsed["sim_errors"]
                                       or parsed["sim_fatals"]):
                why = "a $fatal ended the run before the UVM report"
            else:
                why = "no UVM report summary"
            ret.append(R.check("test_done", "error" if st == "error" else "fail", msg=why))
    return ret


def _diag_text(d):
    head = "[%s] " % d["code"] if d.get("code") else ""
    return head + (d.get("msg") or d.get("message") or "")


def headline(parsed, run_status, uvm=True):
    """The one-line `msg` of a non-passing case: the first UVM error, else
    the first simulator diagnostic, else why the run gave no verdict."""
    if parsed["status"] == "pass":
        return ""
    ud = parsed.get("uvm_diagnostics") or []
    if uvm and (parsed["errors"] or parsed["fatals"]):
        fatal = bool(parsed["fatals"])
        n = parsed["fatals"] if fatal else parsed["errors"]
        want = "fatal" if fatal else "error"
        first = next((d for d in ud if d["severity"] == want), ud[0] if ud else None)
        text = "%s x%d" % ("UVM_FATAL" if fatal else "UVM_ERROR", n)
        if first is not None:
            text += ": " + _diag_text(first)
        return text
    if parsed.get("first_failure"):
        return parsed["first_failure"]
    if parsed.get("test_failed"):
        return "UVM reported ** TEST FAILED **"
    if parsed.get("crash"):
        return "simulator crashed"
    if parsed["status"] == "timeout":
        return "no $finish: the run did not complete"
    if run_status:
        return "simulator exited with status %d" % run_status
    if uvm and not parsed.get("saw_summary"):
        return "no UVM report summary"
    return parsed["status"]


def _std_artifact(a):
    """A FileSet with the std role names (trace -> waves, stats -> data)."""
    fs = _as_fileset(a)
    attrs = list(getattr(fs, "attributes", None) or [])
    changed = False
    for i, at in enumerate(attrs):
        if isinstance(at, str) and at.startswith("role="):
            role = at[5:]
            if role in _ROLE_RENAMES:
                attrs[i] = "role=%s" % _ROLE_RENAMES[role]
                changed = True
    if changed:
        fs = FileSet(filetype=fs.filetype, basedir=fs.basedir, files=list(fs.files),
                     attributes=attrs)
    return fs


def mk_test_result(ctxt, parsed, result, name, testname, uvm=True,
                   log_path=None, task=None, rundir=None):
    """The TestResult for a parsed log (see `uvm_log_parser`) and the
    SimRunResult it came from. Shared by SimUVMCheck, SimCheck and
    SimUVMCase so the three record a verdict the same way.

    It is a `std.TestResult`: the parsed verdict is `status`, the verdict
    table is `checks`, the first error is `msg`, and the counts and
    measurements are `metrics`. The hdlsim fields (`errors`, `sim_errors`,
    `stats` ...) are filled as before."""
    from dv_flow.mgr.results import api as R
    stats, runinfo = _maps(result)
    stats.update(_severity_stats(parsed, uvm))
    kw = dict(errors=parsed["errors"], warnings=parsed["warnings"],
              fatals=parsed["fatals"]) if uvm else {}
    run_status = getattr(result, "status", 0)

    # Identity and reproduction handles; the std JUnit/CTRF renderers carry a
    # case's scalar attrs as <properties> / `extra`.
    attrs = {"sim": getattr(result, "sim", "")}
    if testname:
        attrs["testname"] = testname
    for k in ("seed", "seed_source", "sim_version", "host", "start_time", "finish_reason"):
        if runinfo.get(k) not in (None, ""):
            attrs[k] = runinfo[k]
    covinfo = runinfo.get("cov")
    if isinstance(covinfo, dict) and covinfo.get("level"):
        attrs["cov_level"] = covinfo["level"]

    counts = {"errors": (parsed["errors"] if uvm else 0) + parsed["sim_errors"],
              "fatals": (parsed["fatals"] if uvm else 0) + parsed["sim_fatals"]}
    if uvm:
        counts["warnings"] = parsed["warnings"]
        counts["infos"] = parsed.get("infos", 0)

    # NOTE: `name` is reserved by mkDataItem (the item node-name); set fields
    # after construction.
    tr = ctxt.mkDataItem(
        "hdlsim.TestResult",
        testname=testname, sim=getattr(result, "sim", ""),
        status=parsed["status"], passed=parsed["passed"],
        msg=headline(parsed, run_status, uvm),
        run_status=run_status,
        sim_errors=parsed["sim_errors"], sim_fatals=parsed["sim_fatals"],
        assertion_failures=parsed["assertion_failures"],
        diagnostics=_std_diagnostics(parsed, log_path),
        checks=verdict_checks(parsed, run_status, uvm),
        metrics=_std_metrics(parsed, stats, run_status, uvm),
        counts=counts, attrs=attrs,
        seed=int(runinfo.get("seed", 0) or 0),
        walltime_s=getattr(result, "walltime_s", 0.0), stats=stats,
        runinfo=runinfo, artifacts=[_std_artifact(a) for a in _artifacts(result)],
        **kw)
    tr.name = name
    tr.task = task or getattr(ctxt, "name", "") or ""
    tr.rundir = rundir or runinfo.get("rundir", "") or ""
    for k, key in (("start_time", "start_time"), ("end_time", "end_time")):
        if runinfo.get(key):
            setattr(tr, k, str(runinfo[key]))
    R.finish(tr)
    # Distinct identity so a suite's per-case TestResults are not deduped by
    # (src, seq) when gathered by the report (get_in_params dedups on that key).
    tr.src = name
    return tr


def fail_reason(parsed, run_status):
    """One line saying why a case did not pass -- the UVM tallies, then the
    simulator's own diagnostics, which a clean UVM summary does not cover."""
    parts = []
    if parsed.get("errors") or parsed.get("fatals"):
        parts.append("UVM_ERROR=%d UVM_FATAL=%d" % (parsed["errors"], parsed["fatals"]))
    if parsed.get("sim_errors") or parsed.get("sim_fatals"):
        parts.append("sim errors=%d fatals=%d (assertions=%d)" % (
            parsed["sim_errors"], parsed["sim_fatals"], parsed["assertion_failures"]))
    parts.append("exit=%d" % (run_status or 0))
    text = " ".join(parts)
    if parsed.get("first_failure"):
        text += "; first: %s" % parsed["first_failure"]
    return text


def _find_result(inputs):
    for it in inputs:
        if getattr(it, "type", None) == "hdlsim.SimRunResult":
            return it
    return None


def _artifacts(result):
    return getattr(result, "artifacts", None) or []


def _locate_log(result, rundir):
    """Path to the sim log: prefer the SimRunResult's simLog artifact, fall
    back to `<shared rundir>/sim.log` (run + check share the rundir). Only
    returns a path that actually exists on disk."""
    for a in _artifacts(result):
        ft, bd, files = _artifact_fields(a)
        if ft == "simLog" and files:
            cand = os.path.join(bd or rundir, files[0])
            if os.path.isfile(cand):
                return cand
    cand = os.path.join(rundir, "sim.log")
    return cand if os.path.isfile(cand) else None


def _case_name(input):
    """A distinct, human-traceable case name. Prefers the `name` param; when
    that is empty (e.g. a matrix cell whose deferred `${{ name }}` does not
    resolve at runtime) falls back to the per-instance rundir basename, which
    is guaranteed distinct per case. This distinctness matters: the report
    gathers TestResults keyed by (src, seq), so two cases with the same name/src
    would be deduped to one (get_in_params)."""
    nm = getattr(input.params, "name", "")
    if nm:
        return nm
    rd = getattr(input, "rundir", "") or ""
    if rd:
        return os.path.basename(rd.rstrip("/"))
    return getattr(input, "name", "")


async def SimUVMCheck(ctxt, input) -> TaskDataResult:
    result = _find_result(input.inputs)
    if result is None:
        ctxt.error("SimUVMCheck: no SimRunResult input")
        return TaskDataResult(status=1)

    run_status = getattr(result, "status", 0)
    name = _case_name(input)
    testname = getattr(input.params, "testname", "")

    log_path = _locate_log(result, input.rundir)
    if log_path is None:
        # A missing log is an infrastructure failure, not a test verdict.
        ctxt.error("SimUVMCheck: sim log not found (rundir=%s)" % input.rundir)
        return TaskDataResult(status=1)

    parsed = parse_uvm_log(log_path, run_status=run_status)
    tr = mk_test_result(ctxt, parsed, result, name, testname,
                        log_path=log_path, task=input.name, rundir=input.rundir)

    if not parsed["passed"]:
        # Verdict-as-data: a normal fail is reported via `info`, NOT an error
        # marker. An Error marker would mark this (compound) cell failed and its
        # TestResult would be dropped from a suite's matrix aggregation; the
        # gate is SimSuiteReport. (Infra failures above DO error.)
        ctxt.info("Test '%s' (%s) %s: %s" % (
            name, testname, parsed["status"], fail_reason(parsed, run_status)))

    # Verdict-as-data: task status is 0 so a suite keeps running.
    return TaskDataResult(status=0, output=[tr])


async def SimCheck(ctxt, input) -> TaskDataResult:
    # Dispatch on the `uvm` param so a single check task serves both flavors:
    # SimUVMCase sets `uvm: true` (a plain uses-chain param override, which
    # works) rather than overriding the check SUBTASK (a compound-subtask
    # override across a uses boundary does not compose -- see
    # dv-flow-mgr/docs/proposals/list_manipulation.md P2b).
    if getattr(input.params, "uvm", False):
        return await SimUVMCheck(ctxt, input)

    result = _find_result(input.inputs)
    if result is None:
        ctxt.error("SimCheck: no SimRunResult input")
        return TaskDataResult(status=1)

    run_status = getattr(result, "status", 0)
    name = _case_name(input)

    # The exit code alone is not the verdict: a simulator can report a failed
    # assertion and exit 0. So the log is required, as it is for SimUVMCheck.
    log_path = _locate_log(result, input.rundir)
    if log_path is None:
        ctxt.error("SimCheck: sim log not found (rundir=%s)" % input.rundir)
        return TaskDataResult(status=1)

    parsed = parse_sim_log(log_path, run_status=run_status)
    tr = mk_test_result(ctxt, parsed, result, name,
                        getattr(input.params, "testname", ""), uvm=False,
                        log_path=log_path, task=input.name, rundir=input.rundir)

    if not parsed["passed"]:
        # Verdict-as-data (see SimUVMCheck): report via info, not an error
        # marker, so the cell's output survives suite aggregation.
        ctxt.info("Sim '%s' %s: %s" % (
            name, parsed["status"], fail_reason(parsed, run_status)))

    return TaskDataResult(status=0, output=[tr])


def _first_diag(r):
    """The first simulator diagnostic a TestResult recorded, as one line.
    Reads the std Diagnostic shape (msg, src_loc) and the older hdlsim one
    (message, file/line)."""
    diags = [d for d in (getattr(r, "diagnostics", None) or [])
             if isinstance(d, dict) and d.get("category") != "uvm"]
    d = diags[0] if diags else None
    if d is None:
        return ""
    src = d.get("src_loc") if isinstance(d.get("src_loc"), dict) else {}
    loc = src.get("path") or d.get("file", "")
    line = src.get("line", d.get("line"))
    if loc and line is not None:
        loc = "%s:%s" % (loc, line)
    head = "[%s]" % ",".join(x for x in (d.get("severity"), d.get("code")) if x)
    text = " ".join(x for x in (head, d.get("hier") or loc,
                                d.get("msg") or d.get("message")) if x)
    if d.get("time"):
        text += " @ %s" % d["time"]
    if loc and d.get("hier"):
        text += " (%s)" % loc
    return text


def _case_counts(r):
    """'errors=1 fatals=0', plus the simulator's diagnostics when there are
    any. Tolerates a TestResult produced before those fields existed."""
    text = "errors=%d fatals=%d" % (getattr(r, "errors", 0) or 0,
                                    getattr(r, "fatals", 0) or 0)
    se = getattr(r, "sim_errors", 0) or 0
    sf = getattr(r, "sim_fatals", 0) or 0
    if se or sf:
        text += " sim_errors=%d sim_fatals=%d assertions=%d" % (
            se, sf, getattr(r, "assertion_failures", 0) or 0)
    return text


def _case_reason(r):
    """Why a case did not pass, in one line: counts, then the first
    simulator diagnostic (what explains a fail with UVM_ERROR=0)."""
    first = _first_diag(r)
    return _case_counts(r) + (("; first: %s" % first) if first else "")


def _find_results(inputs):
    return [it for it in inputs
            if getattr(it, "type", None) == "hdlsim.TestResult"]


async def SimSuiteReport(ctxt, input) -> TaskDataResult:
    """Aggregate a suite's TestResults into a SuiteResult and gate CI.

    Consumes every TestResult produced by the suite's cases (a matrix task's
    output aggregates all body cells), rolls up pass/fail/error counts, prints a
    summary, and -- crucially -- sets the task status NONZERO iff any case did
    not pass. That status is the suite's CI gate.
    """
    results = _find_results(input.inputs)
    total = len(results)
    passed = sum(1 for r in results if getattr(r, "passed", False))
    errored = sum(1 for r in results
                  if not getattr(r, "passed", False)
                  and getattr(r, "status", "") in ("error", "timeout"))
    failed = total - passed - errored

    agg = sim_stats.aggregate([_case_stats(r) for r in results])

    sr = mk_suite_result(ctxt, input, results, agg,
                         total=total, passed=passed, failed=failed, errored=errored,
                         tree=_suite_tree(ctxt, input.inputs, results))

    # Human-readable summary line + per-failure detail.
    ctxt.info("Suite: %d/%d passed (%d failed, %d errored)" % (
        passed, total, failed, errored))
    _report_stats(ctxt, results, agg)
    for r in results:
        if not getattr(r, "passed", False):
            ctxt.error("  %-24s %-8s %s (%s)" % (
                getattr(r, "name", "?"),
                getattr(r, "status", "?"),
                _case_reason(r),
                getattr(r, "testname", "")))

    status = 0 if (failed == 0 and errored == 0) else 1

    # A suite that ran NO cases must not report success. Zero failures out of
    # zero tests satisfies every other check here, so without this a mistyped
    # selector, an empty suite, or a miswired `needs:` all present as a green
    # run -- the one outcome a test gate must never produce quietly.
    if total == 0:
        ctxt.error(
            "no tests ran: the suite produced no TestResult. Check the "
            "selection, and that this task's needs actually emit test results.")
        status = 1

    output = [sr]
    if total and getattr(input, "rundir", None):
        rep = _write_report_json(ctxt, input, results, agg,
                                 dict(total=total, passed=passed,
                                      failed=failed, errored=errored))
        if rep is not None:
            output.append(rep)
            sr.artifacts.append(_as_artifact(rep, "data"))
    # Read defensively: the report is also driven directly from unit tests with
    # a minimal stand-in input, and a missing `params`/`rundir` there must not
    # look like a suite failure.
    want_junit = getattr(getattr(input, "params", None), "junit", True)
    want_ctrf = getattr(getattr(input, "params", None), "ctrf", True)
    rf = None
    if (want_junit or want_ctrf) and total and getattr(input, "rundir", None):
        try:
            rf = suite_record(ctxt, input, sr)
        except Exception as e:
            ctxt.info("could not build the suite record: %s" % e)
    if rf is not None and want_junit:
        junit = _write_junit(ctxt, input, rf)
        if junit is not None:
            output.append(junit)
            sr.artifacts.append(_as_artifact(junit, "report", "JUnit"))
    if rf is not None and want_ctrf:
        ctrf = _write_ctrf(ctxt, input, rf)
        if ctrf is not None:
            output.append(ctrf)
            sr.artifacts.append(_as_artifact(ctrf, "report", "CTRF"))

    return TaskDataResult(status=status, output=output)


def _suite_tree(ctxt, inputs, results):
    """The suite's children: the `std.SuiteResult`s of the `std.TestSuite`
    collectors among the inputs (each holding its cases), plus any case no
    suite holds. Without collectors this is just the cases."""
    from dv_flow.mgr.results.collect import runtime_resolver, top_results
    suites = [it for it in inputs if getattr(it, "type", None) == "std.SuiteResult"]
    if not suites:
        return list(results)
    return top_results(list(suites) + list(results), runtime_resolver(ctxt))


def mk_suite_result(ctxt, input, results, agg, total, passed, failed, errored,
                    tree=None):
    """The suite as a `std.SuiteResult`: the cases are `children`, the
    status is the worst case (`error` when no case ran), `passed` is a bool
    and the pass count is `counts.pass` (and `npassed`)."""
    from dv_flow.mgr.results import api as R
    task = getattr(input, "name", "") or ""
    sr = ctxt.mkDataItem(
        "hdlsim.SuiteResult",
        total=total, npassed=passed, failed=failed, errored=errored,
        children=list(tree if tree is not None else results), results=list(results),
        stats=agg)
    sr.name = task.rsplit(".", 1)[-1] if task else "suite"
    sr.task = task
    sr.rundir = getattr(input, "rundir", "") or ""
    if total == 0:
        sr.status = "error"
        sr.msg = "no tests ran"
    else:
        bad = failed + errored
        sr.msg = ("all %d passed" % total) if bad == 0 else \
            "%d of %d failed" % (bad, total)
    for k in ("walltime_s", "cpu_total_s", "maxrss_mb_max", "simtime_s"):
        v = agg.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            name = k[:-4] if k.endswith("_max") else k
            sr.metrics[k] = R.metric(v, name=name)
    R.finish(sr)
    return sr


def _case_stats(r):
    """A case's `stats` map, falling back to the one metric every result has
    (walltime) for a TestResult produced before stats existed."""
    s = getattr(r, "stats", None)
    if isinstance(s, dict) and s:
        return dict(s)
    wall = getattr(r, "walltime_s", None)
    return {"walltime_s": wall} if isinstance(wall, (int, float)) else {}


def _fmt(v):
    return ("%.2f" % v) if isinstance(v, float) else str(v)


def _report_stats(ctxt, results, agg):
    """Print the suite's resource summary plus the slowest cases.

    The slowest-case list is the part people act on: a suite's total runtime is
    usually a handful of outliers, and naming them is what turns a number into
    a next step.
    """
    if not agg:
        return

    def _line(label, fields):
        """fields: (display-label, key, formatter) -- emitted only if present."""
        parts = ["%s=%s" % (lbl, fn(agg[k])) for lbl, k, fn in fields if k in agg]
        if parts:
            ctxt.info("  %-9s %s" % (label, "  ".join(parts)))

    _secs = lambda v: "%ss" % _fmt(v)
    _mb = lambda v: "%sMB" % _fmt(v)

    _line("walltime", [("total", "walltime_s", _secs),
                       ("mean", "walltime_s_mean", _secs),
                       ("max", "walltime_s_max", _secs)])
    _line("cpu", [("total", "cpu_total_s", _secs),
                  ("max", "cpu_total_s_max", _secs)])
    _line("memory", [("peak-rss", "maxrss_mb_max", _mb),
                     ("sim-peak", "sim_mem_mb_max", _mb)])
    _line("simtime", [("total", "simtime_s", sim_stats.format_time_s),
                      ("max", "simtime_s_max", sim_stats.format_time_s)])
    _line("severity", [("errors", "errors", _fmt),
                       ("warnings", "warnings", _fmt),
                       ("fatals", "fatals", _fmt)])
    _line("sim-diag", [("errors", "sim_errors", _fmt),
                       ("fatals", "sim_fatals", _fmt),
                       ("assertions", "assertion_failures", _fmt)])
    # Best single case per kind -- not a merged figure (see sim_stats).
    _line("coverage", [(k, "cov_%s_pct_max" % k, lambda v: "%s%%" % _fmt(v))
                       for k in cov.KINDS])

    ranked = sorted(
        ((getattr(r, "walltime_s", 0.0) or 0.0, getattr(r, "name", "?"))
         for r in results), reverse=True)
    if len(ranked) > 1 and ranked[0][0] > 0:
        ctxt.info("  slowest   %s" % ", ".join(
            "%s (%.2fs)" % (nm, wt) for wt, nm in ranked[:3]))


def _write_report_json(ctxt, input, results, agg, counts):
    """Write `report.json`: the machine-readable suite record.

    Everything the run knew -- verdict, metrics, provenance -- in one file per
    suite, so an external dashboard or a trend job never has to re-parse logs.
    """
    path = os.path.join(input.rundir, "report.json")
    doc = {
        "suite": getattr(input, "name", ""),
        # The run record (rundir/out/<run-id>/results.json) holds this and
        # more for every run; report.json is kept for one release.
        "superseded_by": "results.json",
        "timestamp": sim_stats.utcnow(),
        "counts": counts,
        "stats": agg,
        "cases": [{
            "name": getattr(r, "name", ""),
            "testname": getattr(r, "testname", ""),
            "sim": getattr(r, "sim", ""),
            "status": getattr(r, "status", ""),
            "passed": bool(getattr(r, "passed", False)),
            "run_status": getattr(r, "run_status", 0),
            "errors": getattr(r, "errors", 0) or 0,
            "fatals": getattr(r, "fatals", 0) or 0,
            "sim_errors": getattr(r, "sim_errors", 0) or 0,
            "sim_fatals": getattr(r, "sim_fatals", 0) or 0,
            "assertion_failures": getattr(r, "assertion_failures", 0) or 0,
            "diagnostics": list(getattr(r, "diagnostics", None) or []),
            "stats": _case_stats(r),
            "runinfo": (dict(getattr(r, "runinfo", None))
                        if isinstance(getattr(r, "runinfo", None), dict) else {}),
        } for r in results],
    }
    try:
        with open(path, "w") as fp:
            json.dump(doc, fp, indent=2, sort_keys=True, default=str)
            fp.write("\n")
    except Exception as e:
        # A report-format failure must not change the suite's verdict.
        ctxt.info("could not write report.json: %s" % e)
        return None
    return FileSet(src=input.name, filetype="simReportJson",
                   basedir=input.rundir, files=["report.json"])


def _legacy_case_fill(d):
    """A case dict from a TestResult built without the std fields (an older
    producer, or a hand-built one): its handles and measurements are in
    `runinfo`/`stats`, which is where the old JUnit/CTRF writers read them."""
    if "std.TestResult" not in (d.get("types") or []):
        return
    runinfo = d.get("runinfo") if isinstance(d.get("runinfo"), dict) else {}
    stats = d.get("stats") if isinstance(d.get("stats"), dict) else {}
    attrs = d.setdefault("attrs", {})
    for k in ("sim", "sim_version", "seed", "seed_source", "host", "start_time",
              "finish_reason", "testname"):
        v = runinfo.get(k, d.get(k) if k in ("sim", "testname") else None)
        if v not in (None, "") and k not in attrs:
            attrs[k] = v
    covinfo = runinfo.get("cov")
    if isinstance(covinfo, dict) and covinfo.get("level"):
        attrs.setdefault("cov_level", covinfo["level"])
    if stats:
        parsed = {"errors": d.get("errors", 0) or 0, "fatals": d.get("fatals", 0) or 0,
                  "warnings": d.get("warnings", 0) or 0,
                  "sim_errors": d.get("sim_errors", 0) or 0,
                  "sim_fatals": d.get("sim_fatals", 0) or 0,
                  "assertion_failures": d.get("assertion_failures", 0) or 0}
        for k, m in _std_metrics(parsed, stats, d.get("run_status", 0), True).items():
            d.setdefault("metrics", {}).setdefault(k, m)
    elif d.get("walltime_s"):
        from dv_flow.mgr.results import api as R
        d.setdefault("metrics", {}).setdefault(
            "walltime_s", R.metric(d["walltime_s"], name="walltime_s"))
    if d.get("status") != "pass" and not d.get("msg"):
        class _R(object):
            pass
        r = _R()
        r.__dict__.update(d)
        d["msg"] = _case_reason(r)


def _as_artifact(fs, role, label=None):
    """A copy of a report FileSet with a role, for the SuiteResult's
    artifacts: a task downstream of a `tests` root reaches the files through
    the Result (the root's port carries only Results)."""
    attrs = ["role=%s" % role] + (["label=%s" % label] if label else [])
    return FileSet(src=fs.src, filetype=fs.filetype, basedir=fs.basedir,
                   files=list(fs.files), attributes=attrs)


def suite_record(ctxt, input, sr):
    """The suite as a one-off run record, for the std renderers."""
    from dv_flow.mgr.results.collect import runtime_resolver
    from dv_flow.mgr.results.convert import to_dict
    from dv_flow.mgr.results.model import ResultNode, ResultsFile, RunInfo
    from dv_flow.mgr.results.summary import compute_summary
    resolve = runtime_resolver(ctxt)
    d = to_dict(sr, resolve)

    starts, ends = [], []

    def visit(n):
        _legacy_case_fill(n)
        ri = n.get("runinfo") if isinstance(n.get("runinfo"), dict) else {}
        if ri.get("start_time"):
            starts.append(str(ri["start_time"]))
        if ri.get("end_time"):
            ends.append(str(ri["end_time"]))
        for c in n.get("children") or []:
            visit(c)
    visit(d)
    node = ResultNode.model_validate(to_dict(d, resolve))
    run = RunInfo(id="", root=getattr(input, "name", "") or "",
                  start_time=min(starts) if starts else None,
                  end_time=max(ends) if ends else None)
    return ResultsFile(run=run, summary=compute_summary(node), result=node)


def _write_rendering(ctxt, input, rf, fname, filetype, fmt):
    """Write `fname` in the task rundir with the std renderer `fmt` (junit /
    ctrf). A report-format failure must not change the suite's verdict."""
    from dv_flow.mgr.results.render import render
    path = os.path.join(input.rundir, fname)
    try:
        text = render(rf, fmt)
        with open(path, "w") as fp:
            fp.write(text)
    except Exception as e:
        ctxt.info("could not write %s: %s" % (fname, e))
        return None
    return FileSet(src=input.name, filetype=filetype,
                   basedir=input.rundir, files=[fname])


def _write_junit(ctxt, input, rf):
    """`junit.xml`: the one report format CI systems read natively. Rendered
    by dv-flow-mgr's std JUnit renderer (failures are `<failure>`, inconclusive
    runs `<error>`; seed, sim and metrics are `<properties>`). The run record
    writes the same rendering for a whole run (`results.formats: [junit]`)."""
    return _write_rendering(ctxt, input, rf, "junit.xml", "junitXml", "junit")


def _write_ctrf(ctxt, input, rf):
    """`ctrf.json`, for the CI reporters that build a job summary or PR
    comment. Rendered by the std CTRF renderer (spec version 0.0.0, as
    dv-flow-libhdllint uses): one `failed` status, the fail/error/timeout
    distinction in `rawStatus`, seed/sim/metrics in `extra`."""
    return _write_rendering(ctxt, input, rf, "ctrf.json", "ctrfJson", "ctrf")
