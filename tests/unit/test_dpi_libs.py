import os
import shutil
import subprocess
import asyncio
import pytest
from dv_flow.mgr import TaskListenerLog, TaskSetRunner, PackageLoader
from dv_flow.mgr.task_graph_builder import TaskGraphBuilder
from .sims import get_available_sims

SIMS = get_available_sims(only=("vlt",))


@pytest.mark.skipif(shutil.which("gcc") is None or shutil.which("ar") is None,
                    reason="needs gcc and ar")
@pytest.mark.parametrize("from_env", [False, True])
@pytest.mark.parametrize("sim", SIMS)
def test_dpilibs_keep_other_libs(tmpdir, monkeypatch, sim, from_env):
    """`dpilibs` are linked in addition to the libraries Verilator's makefile
    names (-LDFLAGS; the archive of a bundled constraint solver) and to
    USER_LDLIBS in the environment, not instead of them."""

    data_dir = os.path.join(os.path.dirname(__file__), "data/dpi_libs")
    tmp = str(tmpdir)

    def cc(*args):
        subprocess.run(args, cwd=tmp, check=True)

    cc("gcc", "-shared", "-fPIC", "-o", "libshr.so", os.path.join(data_dir, "shr.c"))
    cc("gcc", "-c", "-fPIC", "-o", "arc.o", os.path.join(data_dir, "arc.c"))
    cc("ar", "rcs", "libarc.a", "arc.o")
    archive = os.path.join(tmp, "libarc.a")

    args = []
    if from_env:
        monkeypatch.setenv("USER_LDLIBS", archive)
    else:
        monkeypatch.delenv("USER_LDLIBS", raising=False)
        args = ["-LDFLAGS", archive]

    def marker_listener(marker):
        raise Exception("marker")

    rundir = os.path.join(tmp, 'rundir')
    runner = TaskSetRunner(rundir)
    builder = TaskGraphBuilder(
        PackageLoader(marker_listeners=[marker_listener]).load_rgy(
            ['std', 'hdlsim.%s' % sim]),
        rundir)
    runner.builder = builder

    top = builder.mkTaskNode(
        'std.FileSet',
        name="top",
        type="systemVerilogSource",
        base=data_dir,
        include="top.sv")

    sim_img = builder.mkTaskNode(
        'hdlsim.%s.SimImage' % sim,
        name="sim_img",
        needs=[top],
        top=["top"],
        args=args,
        dpilibs=[os.path.join(tmp, "libshr.so")])

    sim_run = builder.mkTaskNode(
        'hdlsim.%s.SimRun' % sim,
        name="sim_run",
        needs=[sim_img])

    runner.add_listener(TaskListenerLog().event)
    out = asyncio.run(runner.run(sim_run))

    assert runner.status == 0

    rundir_fs = [fs for fs in out.output
                 if fs.type == 'std.FileSet' and fs.filetype == "simRunDir"]
    assert len(rundir_fs) == 1
    with open(os.path.join(rundir_fs[0].basedir, "sim.log")) as f:
        sim_log = f.read()
    assert "RES: shr=11 arc=22" in sim_log
    assert "RES: rand ok" in sim_log
