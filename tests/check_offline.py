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

if not __debug__:
    raise SystemExit("Assertions required")

source = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fan_daemon", source / "fan-daemon.py")
daemon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daemon)


def kernel_check(temp):
    driver = (source / "hp_smm_fan.c").read_text()
    functions = []
    for name in ("lock_hw", "unlock_hw", "sio_f7_read", "sio_f7_write", "queue_observation_locked",
                 "observe_fault", "smm_cmd_locked", "apply_setting", "hp_smm_fan_exit"):
        start = re.search(r"^static (?:int |u8 |void |void __exit )" + name + r"\([^;\n]*\)\n\{", driver, re.M)
        end = driver.index("\n}", start.start())
        functions.append(driver[start.start():end+2])
    stubs = """
#include <assert.h>
#define ARRAY_SIZE(x) (sizeof(x) / sizeof((x)[0]))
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
typedef unsigned long long u64;
#define REG_C40 0xc40
#define REG_C50 0xc50
#define SIO_IDX 0x2e
#define SIO_DATA 0x2f
#define SIO_LDN_REG 7
#define SIO_HWM_LDN 8
#define SIO_F7 0xf7
#define local_irq_save(f) ((f)=1)
#define local_irq_restore(f) assert((f)==1)
static int c50=0xc0, c40=0, early_clear, idx_=0xa5, ldn_=3, high, low, f7reads;

static int mismatch, triggered, foreign, same, fail_second, depth, raw_override=-1;
#define ktime_get_ns() (clock_us*1000)
#define div_s64(a,b) ((a)/(b))
#define udelay(us) (clock_us+=(us)+jump)
#define usleep_range(lo,hi) (clock_us+=(lo))
#define wmb() ((void)0)
#define debugfs_remove_recursive(dir) ((void)0)
#define acpi_os_unmap_memory(mem, len) ((void)0)
#define release_region(addr, len) ((void)0)
static u8 payload[HPSF_LEN], doorbell;
static int submissions, busy, acknowledge, locked, writes, reads, in_sample;
static struct { u8 *hpsf; int cur_min, region, dir, sio_region, lock, sio, aml; } g = {payload, MIN_AUTO, 1, 1, 1, 0, 1, 2};
static void writeb(u8 v, u8 *p) { assert(locked && !in_sample); ++writes; *p=v; }
static void writew(u16 v, u8 *p) { assert(locked && !in_sample); ++writes; *p=v; p[1]=v>>8; }
static u8 hwm_r(int r) {
    assert(locked);
    ++reads; if (r==REG_MODE) return 0x54;
    if (r==REG_C40) { assert(in_sample); return c40; }
    if (r==REG_C50) return c50;
    if (r==REG_MAX) return 120;
    if (r==REG_MIN && raw_override>=0) return raw_override;
    if (r==REG_MIN) return !same && clock_us==0 ? 60 : (mismatch ? 71 : 72);
    if (r==4) return 1;
    assert(r==REG_DOORBELL);
    if (ready_us && clock_us>=ready_us) doorbell=0;
    if (doorbell && foreign) return 0x80;
    return doorbell;
}
static void doorbell_w(u8 op) { assert(locked && !in_sample); ++submissions; doorbell=op; }
static u8 inb(int port) {
    assert(locked);
    if (port==SIO_IDX) return idx_;
    assert(port==SIO_DATA);
    if (idx_==SIO_LDN_REG) return ldn_;
    assert(idx_==SIO_F7 && ldn_==8);
    ++reads; ++f7reads;
    return triggered;
}
static void outb(u8 v,int port) {
    assert(locked);
    if (port==SIO_IDX) { idx_=v; return; }
    assert(port==SIO_DATA);
    if (idx_==SIO_LDN_REG) { ldn_=v; return; }
    assert(!in_sample && idx_==SIO_F7 && ldn_==8);
    ++writes;
    assert((triggered & 127)==(v & 127));
    triggered=v;
    if (v&128) {
        assert(high==low); high++;
        if (early_clear) triggered&=127;
    } else {
        assert(high==low+1); low++;
        if (acknowledge) doorbell=0;
    }
}
typedef int acpi_status;
#define AML_TIMEOUT 1000
#define ACPI_FAILURE(s) ((s)!=0)
#include <stddef.h>
static void mutex_lock(int *p) { assert(p==&g.lock && !locked && !depth); locked=1; }
static void mutex_unlock(int *p) { assert(p==&g.lock && locked && !depth); locked=0; }
static int acpi_acquire_mutex(int id, void *name, int wait) {
    assert(!name && wait==(in_sample ? 0 : 1000) && locked && id==depth+1);
    if (busy || (id==2 && fail_second)) return 1;
    depth++; return 0;
}
static void acpi_release_mutex(int id, void *name) {
    assert(!name && locked && id==depth && depth>0); depth--;
}
"""
    post_start = driver.index("static const unsigned int sample_ms")
    post_end = driver.index("static void observe_fault(", post_start)
    timing_end = driver.index("} timing;") + len("} timing;")
    stubs += driver[driver.rindex("static struct {",0,timing_end):timing_end] + "\n"
    stubs += driver[post_start:post_end]
    stubs += """
#include <stdio.h>
#include <string.h>
#define scnprintf snprintf
#define usecs_to_jiffies(us) (us)
struct work_struct { int fake; };
static int observation, queued;
static s64 scheduled;
static int schedule_delayed_work(int *which, s64 delay) {
    assert(which==&observation && locked && g.cur_min==MIN_UNKNOWN && !queued);
    queued=1; scheduled=clock_us+delay; return 1;
}
static void cancel_delayed_work_sync(int *which) {
    assert(which==&observation && !locked); queued=0;
}
"""
    cases = """
static void sample(s64 target_us) {
    int before=submissions, before_writes=writes;
    assert(queued && !locked && scheduled<=target_us+1);
    clock_us=target_us; queued=0; in_sample=1;
    observe_fault(NULL);
    in_sample=0;
    assert(!locked && !depth && g.cur_min==MIN_UNKNOWN);
    assert(submissions==before && writes==before_writes);
}
static void reset_post(void) {
    assert(!queued && !locked && !depth);
    memset(&post,0,sizeof(post));
    clock_us=0; ready_us=0; doorbell=0; g.cur_min=25;
    triggered=0; same=0; foreign=0; busy=0; acknowledge=0;
}

int main(void) {
    acknowledge=1; early_clear=1;
    assert(apply_setting(60)==0 && submissions==1 && g.cur_min==60);
    assert(payload[HPSF_PAYLOAD]==60);
    assert(high==1 && low==1 && f7reads==2 && idx_==0xa5 && ldn_==3);
    assert(timing.last_first_us==50 && timing.last_preclear==0 && timing.last_c50==0xc0);
    assert(!timing.c50_low && !timing.preclear_high);
    early_clear=0;
    busy=1;
    assert(apply_setting(50)==-EBUSY && submissions==1 && g.cur_min==60);
    busy=0; fail_second=1;
    assert(apply_setting(50)==-EBUSY && !locked && !depth && submissions==1);
    fail_second=0; doorbell=8;
    assert(apply_setting(50)==-EBUSY && doorbell==8 && submissions==1 && g.cur_min==60);
    doorbell=0;
    assert(apply_setting(MIN_AUTO)==0 && submissions==2 && g.cur_min==MIN_AUTO);
    assert(payload[HPSF_PAYLOAD]==1);
    hp_smm_fan_exit(); assert(submissions==2); reset_post();
    acknowledge=0;
    assert(apply_setting(50)==-ETIMEDOUT && submissions==3 && g.cur_min==MIN_UNKNOWN);
    assert(doorbell==OP_MIN && queued && scheduled==250001);
    sample(250001);
    assert(strstr(post.samples[0],"db=0x9 db_end=0x9") && queued && scheduled==1000001);
    ready_us=500000;
    sample(1000001);
    assert(strstr(post.samples[1],"db=0 db_end=0") && queued && scheduled==5000001);
    sample(5000001);
    assert(!queued && post.next==3 && strstr(post.samples[2],"raw=72"));
    assert(timing.uncertain==1 && timing.submitted==3);

    doorbell=0; acknowledge=1; /* Late firmware completion. */
    assert(apply_setting(60)==-EUCLEAN && apply_setting(MIN_AUTO)==-EUCLEAN);
    hp_smm_fan_exit(); assert(submissions==3); reset_post();
    g.cur_min=50; acknowledge=0; /* Independent restore-timeout case. */
    assert(apply_setting(MIN_AUTO)==-ETIMEDOUT && doorbell==OP_RESTORE);
    assert(g.cur_min==MIN_UNKNOWN && submissions==4);
    assert(queued); hp_smm_fan_exit(); assert(submissions==4 && !locked && !queued);
    reset_post();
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
    assert(!queued);
    reset_post();
    assert(apply_setting(26)==-ETIMEDOUT && queued && submissions==12);
    assert(strstr(post.event,"prior=25 raw_before=60"));
    int saved_reads=reads;
    fail_second=1; sample(250001); fail_second=0;
    assert(reads==saved_reads && strstr(post.samples[0],"lock_busy"));
    sample(1400000);
    assert(reads==saved_reads && strstr(post.samples[1],"skipped=timing"));
    triggered=129; sample(5000001);
    assert(strstr(post.samples[2],"f7=0x81") && !queued && doorbell==OP_MIN);
    reset_post();
    assert(apply_setting(26)==-ETIMEDOUT && queued && submissions==13);
    foreign=1; sample(250001);
    assert(!queued && strstr(post.samples[0],"foreign_db="));
    assert(apply_setting(MIN_AUTO)==-EUCLEAN && submissions==13);
    reset_post();
    /* Replay one 25 -> 26 request with synthetic raw counts 30 and 31.
       Both a changed minimum and an unchanged minimum must stay latched. */
    for (int changed=0; changed<=1; ++changed) {
        raw_override=30; triggered=1;
        assert(apply_setting(26)==-ETIMEDOUT && queued && submissions==14+changed);
        assert(strstr(post.event,"op=0x9 value=26 prior=25 raw_before=30"));
        assert(strstr(post.event,"doorbell=0x9 f7_before=0x1 pending_seen=1"));
        sample(250001);
        assert(strstr(post.samples[0],"f7=0x1 raw=30"));
        doorbell=0; raw_override=30+changed;
        sample(1000001); sample(5000001);
        assert(strstr(post.samples[2],changed ? "db_end=0 f7=0x1 raw=31" : "db_end=0 f7=0x1 raw=30"));
        assert(apply_setting(26)==-EUCLEAN && apply_setting(MIN_AUTO)==-EUCLEAN);
        assert(!queued && submissions==14+changed);
        reset_post();
    }
    /* Simulate a 30% to 20% timeout with independent C50 and F7 states.
       Each case is a fresh instance, never retry the latched transaction. */
    for (int i=0; i<4; ++i) {
        g.cur_min=30; raw_override=36; triggered=1; early_clear=i&1;
        c50=(i&2)?0x40:0xc0; c40=i&1?128:0;
        ldn_=i&1?8:3;
        u64 n50=timing.c50_low, nhigh=timing.preclear_high;
        int r=f7reads;
        assert(apply_setting(20)==-ETIMEDOUT && queued && submissions==16+i);
        assert(f7reads==r+2 && triggered==1 && high==submissions && low==submissions);
        assert(timing.c50_low==n50+((i&2)?1:0));
        assert(timing.preclear_high==nhigh+!early_clear);
        assert(timing.last_c50==c50 && timing.last_preclear==(early_clear?1:129));
        assert(strstr(post.event,"op=0x9 value=20 prior=30 raw_before=36"));
        assert(strstr(post.event,early_clear?"f7_preclear=0x1 first_us=50":"f7_preclear=0x81 first_us=50"));
        assert(strstr(post.event,i&2?"c50_before=0x40":"c50_before=0xc0"));
        sample(255000); sample(1010000); sample(5050000);
        for (int j=0; j<3; ++j) {
            assert(strstr(post.samples[j],"db=0x9 db_end=0x9 f7=0x1 raw=36 mode=0x54 scale=120 enabled=1"));
            assert(strstr(post.samples[j],i&2?"c50=0x40":"c50=0xc0"));
            assert(strstr(post.samples[j],i&1?"c40=0x80":"c40=0 "));
        }
        assert(!queued && idx_==0xa5 && ldn_==(i&1?8:3));
        assert(apply_setting(20)==-EUCLEAN && apply_setting(MIN_AUTO)==-EUCLEAN);
        assert(submissions==16+i && g.cur_min==MIN_UNKNOWN && doorbell==9);
        reset_post();
    }
    /* The two new observations are independent of acceptance of an early ACK. */
    acknowledge=1; early_clear=0; c50=0x40; raw_override=36;
    u64 previous_low=timing.c50_low, previous_high=timing.preclear_high;
    assert(apply_setting(20)==0 && submissions==20 && g.cur_min==20);
    assert(timing.c50_low==previous_low+1 && timing.preclear_high==previous_high+1);
    assert(timing.last_preclear==128 && timing.last_c50==64);
    acknowledge=0;
    hp_smm_fan_exit(); /* Timeout issuing AUTO during unload must never queue work. */
    assert(submissions==21 && high==21 && low==21 && !queued && !locked && g.cur_min==MIN_UNKNOWN);
    return 0;
}
"""
    code = temp / "transaction.c"
    binary = temp / "transaction"
    code.write_text(stubs + "\n".join(functions) + cases)
    subprocess.run(["gcc", "-std=c11", "-Wno-unused-parameter", "-Wall", "-Wextra", "-Werror", str(code), "-o", str(binary)],check=True)
    subprocess.run([str(binary)],check=True)


def daemon_case(temp, temps, *, curve="50 50\n60 60\n", fail=None, stop_after=None, once=False, abi="2"):
    control = temp / "set"
    control.touch()
    (temp / "control_abi").write_text(abi)
    conf = temp / "curve"
    conf.write_text(curve)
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
    (temp / "timing").write_text("submitted=1 uncertain=1 last_us=100100 polls=120 "
                                 "c50_low=0 preclear_high=1 c50_before=0xc0 f7_preclear=0x81 first_us=80")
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
    assert policy.due(None, 25, 0, 50)
    assert not policy.due(25, 26, 3, 51)
    assert not policy.due(25, 25, 6, 50)
    assert not policy.due(25, 26, 9, 51)
    assert not policy.due(25, 26, 12, 51)
    assert policy.due(25, 26, 15, 51)
    assert not policy.due(26, 27, 18, 52)
    assert policy.due(26, 27, 21, 55)
    assert policy.due(25, 27, 24, 52)
    assert policy.due(30, 31, 27, 54)
    assert daemon_case(temp,[50,51,50,51,52],curve="50 25\n60 35\n",
                       stop_after=2)==(0,[25,27,"auto"])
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
print("PASS: RAM-backed SMM transactions, F7 and C50 telemetry, timeout latch, late/foreign responses, delayed observation, unload and curve")
