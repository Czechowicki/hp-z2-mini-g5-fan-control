"""Exercise the SMM command and daemon error paths with RAM-backed fakes."""
import contextlib
import importlib.util
import io
import errno
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from unittest.mock import patch

source = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fan_daemon", source / "fan-daemon.py")
daemon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daemon)


def kernel_check(temp):
    driver = (source / "hp_smm_fan.c").read_text()
    functions = []
    for name in ("lock_hw", "unlock_hw", "smm_cmd_locked", "apply_setting", "hp_smm_fan_exit"):
        start = re.search(r"^static (?:int |void |void __exit )" + name + r"\(", driver, re.M)
        end = driver.index("\n}", start.start())
        functions.append(driver[start.start():end+2])
    stubs = """
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#define __exit
typedef unsigned char u8;
typedef unsigned short u16;
#define MIN_AUTO (-1)
#define MIN_UNKNOWN (-2)
#define OP_MIN 9
#define OP_RESTORE 10
#define HPSF_COUNT 0x26
#define HPSF_PAYLOAD 0x28
#define HPSF_PAYLOAD_MAX 126
#define HPSF_LEN 0xb0
#define HWM_LEN 0x100
#define HWM_BASE 0x900
#define REG_DOORBELL 0xfc0
#define pr_err(...) ((void)0)
#define pr_debug(...) ((void)0)
#define pr_warn(...) ((void)0)
#define REG_MODE 0x358
#define REG_MIN 0x3d8
#define REG_MAX 0x3c8
#define NORMAL_US 30000
#define LIMIT_US 100000
typedef long long s64;
static s64 clock_us, ready_us, jump;
static struct { s64 submitted, late, uncertain, last_us, max_us, last_polls; } timing;
static int mismatch, triggered, foreign, same, fail_second, depth;
#define ktime_get_ns() (clock_us*1000)
#define div_s64(a,b) ((a)/(b))
#define udelay(us) (clock_us+=(us)+jump)
#define usleep_range(lo,hi) (clock_us+=(lo))
#define wmb() ((void)0)
#define debugfs_remove_recursive(dir) ((void)0)
#define acpi_os_unmap_memory(mem, len) ((void)0)
#define release_region(addr, len) ((void)0)
static u8 payload[HPSF_LEN], doorbell;
static int submissions, busy, acknowledge, locked;
static struct { u8 *hpsf; int cur_min, region, dir, sio_region, lock, sio, aml; } g = {payload, MIN_AUTO, 1, 1, 1, 0, 1, 2};
static void writeb(u8 v, u8 *p) { assert(locked); *p=v; }
static void writew(u16 v, u8 *p) { assert(locked); *p=v; p[1]=v>>8; }
static u8 hwm_r(int r) {
    assert(locked);
    if (r==REG_MODE) return 0x54;
    if (r==REG_MAX) return 120;
    if (r==REG_MIN) return !same && clock_us==0 ? 60 : (mismatch ? 71 : 72);
    if (r==4) return 1;
    assert(r==REG_DOORBELL);
    if (ready_us && clock_us>=ready_us) doorbell=0;
    if (doorbell && foreign) return 0x80;
    return doorbell;
}
static void doorbell_w(u8 op) { assert(locked); ++submissions; doorbell=op; }
static u8 sio_f7_read(void) { assert(locked); return triggered; }
static void sio_f7_write(u8 v) { assert(locked); if (v==0 && acknowledge) doorbell=0; }
typedef int acpi_status;
#define AML_TIMEOUT 1000
#define ACPI_FAILURE(s) ((s)!=0)
#include <stddef.h>
static void mutex_lock(int *p) { assert(p==&g.lock && !locked && !depth); locked=1; }
static void mutex_unlock(int *p) { assert(p==&g.lock && locked && !depth); locked=0; }
static int acpi_acquire_mutex(int id, void *name, int wait) {
    assert(!name && wait==1000 && locked && id==depth+1);
    if (busy || (id==2 && fail_second)) return 1;
    depth++; return 0;
}
static void acpi_release_mutex(int id, void *name) {
    assert(!name && locked && id==depth && depth>0); depth--;
}
"""
    cases = """
int main(void) {
    acknowledge=1;
    assert(apply_setting(60)==0 && submissions==1 && g.cur_min==60);
    assert(payload[HPSF_PAYLOAD]==60);
    busy=1;
    assert(apply_setting(50)==-EBUSY && submissions==1 && g.cur_min==60);
    busy=0; fail_second=1;
    assert(apply_setting(50)==-EBUSY && !locked && !depth && submissions==1);
    fail_second=0; doorbell=8;
    assert(apply_setting(50)==-EBUSY && doorbell==8 && submissions==1 && g.cur_min==60);
    doorbell=0;
    assert(apply_setting(MIN_AUTO)==0 && submissions==2 && g.cur_min==MIN_AUTO);
    assert(payload[HPSF_PAYLOAD]==1);
    hp_smm_fan_exit(); assert(submissions==2);
    acknowledge=0;
    assert(apply_setting(50)==-ETIMEDOUT && submissions==3 && g.cur_min==MIN_UNKNOWN);
    assert(doorbell==OP_MIN);
    doorbell=0; acknowledge=1; /* Late firmware completion. */
    assert(apply_setting(60)==-EUCLEAN && apply_setting(MIN_AUTO)==-EUCLEAN);
    hp_smm_fan_exit(); assert(submissions==3);
    g.cur_min=50; acknowledge=0; /* Independent restore-timeout case. */
    assert(apply_setting(MIN_AUTO)==-ETIMEDOUT && doorbell==OP_RESTORE);
    assert(g.cur_min==MIN_UNKNOWN && submissions==4);
    hp_smm_fan_exit(); assert(submissions==4 && !locked);
    triggered=128; g.cur_min=50; doorbell=0;
    assert(apply_setting(60)==-EBUSY && submissions==4 && !locked);
    triggered=0; clock_us=0; ready_us=40000;
    assert(apply_setting(60)==0 && g.cur_min==60 && submissions==5);
    assert(clock_us>=40000 && clock_us<42000);
    mismatch=1; clock_us=0;
    assert(apply_setting(60)==-ETIMEDOUT && g.cur_min==MIN_UNKNOWN && submissions==6);
    mismatch=0; clock_us=0; g.cur_min=60;
    assert(apply_setting(MIN_AUTO)==-ETIMEDOUT && submissions==7 && g.cur_min==MIN_UNKNOWN);
    clock_us=0; ready_us=100000; g.cur_min=50;
    assert(apply_setting(60)==-ETIMEDOUT && g.cur_min==MIN_UNKNOWN && submissions==8);
    clock_us=0; ready_us=30000; jump=40000; g.cur_min=50; doorbell=0;
    assert(apply_setting(60)==-ETIMEDOUT && submissions==9 && g.cur_min==MIN_UNKNOWN);
    jump=0; foreign=1; ready_us=0; g.cur_min=50; doorbell=0;
    assert(apply_setting(60)==-ETIMEDOUT && submissions==10 && g.cur_min==MIN_UNKNOWN);
    assert(apply_setting(60)==-EUCLEAN && submissions==10);
    assert(timing.submitted==10 && timing.late==1 && timing.uncertain==7);
    assert(timing.max_us>=100000 && timing.last_polls==1);
    foreign=0; same=1; ready_us=40000; clock_us=0; g.cur_min=60; doorbell=0;
    assert(apply_setting(60)==-ETIMEDOUT && submissions==11 && g.cur_min==MIN_UNKNOWN);
    assert(!depth && !locked && timing.late==1 && timing.uncertain==8);
    return 0;
}
"""
    code = temp / "transaction.c"
    binary = temp / "transaction"
    code.write_text(stubs + "\n".join(functions) + cases)
    subprocess.run(["gcc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(code), "-o", str(binary)],check=True)
    subprocess.run([str(binary)],check=True)


def daemon_case(temp, temps, *, fail=None, stop_after=None, once=False, abi="2"):
    control = temp / "set"
    control.touch()
    (temp / "control_abi").write_text(abi)
    conf = temp / "curve"
    conf.write_text("50 50\n60 60\n")
    calls, handlers = [], {}
    def write(value):
        calls.append(value)
        if value == fail:
            raise OSError("injected failure")
        if len(calls) == stop_after:
            handlers[signal.SIGTERM](None, None)
    # All device and sensor I/O is directed to mocks or this temporary directory.
    options = ["fan-daemon.py", "--config", str(conf), "--interval", "0.00001"]
    if once:
        options.append("--once")
    with patch.object(daemon, "SET", str(control)), patch.object(daemon, "write_set", write), \
         patch.object(daemon, "coretemp_path", return_value="fixture"), \
         patch.object(daemon, "read_temp", side_effect=temps), patch.object(sys, "argv", options), \
         patch.object(signal, "signal", side_effect=lambda sig, cb:handlers.update({sig:cb})), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        status = daemon.main()
    return status, calls


with tempfile.TemporaryDirectory() as d:
    temp = Path(d)
    kernel_check(temp)
    (temp / "timing").write_text("submitted=1 uncertain=1 last_us=100100 polls=120")
    with patch.object(daemon, "SET", str(temp / "set")), patch.object(daemon.time, "monotonic", return_value=2):
        for err in (errno.ETIMEDOUT, errno.EBUSY):
            with contextlib.redirect_stderr(io.StringIO()) as log:
                daemon.report_failure(65, 50, 45, OSError(err, "fixture"), 1.9)
            record = json.loads(log.getvalue().removeprefix("hp-fan failure "))
            assert record["errno"] == err and record["write_ms"] == 100
            if err == errno.ETIMEDOUT:
                assert record["observed_us"] == 100100 and record["polls"] == 120
            else:
                assert "observed_us" not in record and "polls" not in record
    policy = daemon.FloorPolicy(5)
    assert not policy.due(70, 55, 0)
    assert not policy.due(70, 55, 9)
    assert policy.due(70, 71, 10)
    assert not policy.due(71, 55, 12)
    assert not policy.due(71, 69, 21)
    assert not policy.due(71, 55, 22)
    assert policy.due(71, 55, 34)
    assert policy.due(55, 100, 35)
    assert daemon_case(temp,[50,51,50,55],stop_after=3)==(0,[50,51,55,"auto"])
    assert daemon_case(temp,[50,51],fail=51)==(79,[50,51])
    assert daemon_case(temp,[50,None])==(79,[50,"auto"])
    assert daemon_case(temp,[50,None],fail="auto")==(79,[50,"auto"])
    assert daemon_case(temp,[50],once=True)==(0,[50])
    assert daemon_case(temp,[],abi="1")==(79,[])
    for text in ("40 20\ninvalid\n90 80\n", "40 20\n40 80\n", "40 80\n80 40\n"):
        conf=temp/"invalid"
        conf.write_text(text)
        assert daemon.load_curve(conf) is None
print("PASS: RAM-backed SMM transactions, timeout latch, late/foreign responses, daemon and curve")
