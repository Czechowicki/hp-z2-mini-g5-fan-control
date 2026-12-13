# hp-z2-mini-g5-fan-control

A Linux driver and a temperature-based CPU fan curve for the HP Z2 Mini G5.
The daemon reads the CPU package temperature and asks HP firmware to change the
minimum fan speed. Firmware can raise the fan above that minimum. Your curve
lives in `/etc/hp-fan.conf`.

## Version 1.2 (ABI 2)

This experimental driver targets **HP 8755**, BIOS **S50 Ver. 01.04.20**
and the matching DSDT. The DKMS package targets x86-64 Ubuntu
`6.8.0-N-generic` kernels with **N >= 155**. Only 155 has been tested with 1.2.

- The driver reserves the Super I/O ports and takes both ACPI mutexes before
  accessing the controller. It submits each command once.
- A cleared request normally counts as acknowledged within 30 ms. From 30 ms
  to under 100 ms, a minimum request also needs evidence of the pending
  command and a matching change in the CPU channel. Late AUTO remains ambiguous.
- The daemon raises the minimum at the next sample. Before lowering it, the
  requested minimum must stay at least five percentage points below the last
  acknowledged request for 12 seconds. The default sample interval is 3 seconds.
- On a control error the daemon logs local diagnostics and exits with status 79.
  The service suppresses automatic restarts for this exit code. The module
  blocks further commands when completion is uncertain.

**Early hardware results.** On Ubuntu 24.04 with kernel `6.8.0-155-generic`,
the 1.2 module recorded six submissions, zero late matches and zero uncertain
outcomes. The longest observed interval was 1,368 µs. Long-term reliability,
the cause of earlier timeouts and cooling under load remain unverified.

## Earlier DKMS migration for the kernel-specific ABI 2 bundle

The migration to **DKMS 1.1.1** was confirmed on the same board and BIOS with
kernel **6.8.0-149-generic** on 2026-11-06. The status tool reported
`DKMS_ABI2_ACTIVE`, `control_abi: 2` and the matched daemon. Its cached minimum
was **22%**; this status did not measure RPM or validate cooling under load.

The [migration package](migrations/abi2-dkms-1.1.1) preserves the working 147
installation and existing curve, stages the same ABI 2 code for 149, and enables
DKMS builds for subsequent **6.8.0-N-generic kernels with N >= 149** on x86-64.
It does not reload the running module or restart the fan service during staging.

The [migration instructions](docs/DKMS-MIGRATION.md) apply only to that
earlier 147-to-149 upgrade. The archived bundle installs 1.1.1. Keep its tools
for recovery. This repository does not include a 1.2 upgrade for bundle-managed
installations.

## Install from source on Ubuntu

Use the top-level installer only for ordinary source installations. It
refuses bundle-managed systems and custom service overrides. Use the reviewed
board, firmware and DSDT, and install headers for the running kernel. If Secure
Boot is enabled, your kernel must trust the DKMS signing key.

```bash
sudo apt install dkms build-essential linux-headers-$(uname -r)
git clone https://github.com/Czechowicki/hp-z2-mini-g5-fan-control.git
cd hp-z2-mini-g5-fan-control
sudo ./install.sh
```

The installer stages DKMS **1.2** for the running kernel, checks which module is
selected on disk, refreshes its initramfs when present, and enables `hp-fan.service`.
It keeps the existing curve and earlier DKMS sources. Schedule a reboot into the
staged kernel after the installer reports success. From the new boot, check:

```bash
cat /sys/module/hp_smm_fan/version              # expected: 1.2
sudo cat /sys/kernel/debug/hp_smm_fan/timing
sudo cat /sys/kernel/debug/hp_smm_fan/control_abi  # expected: 2
systemctl is-active hp-fan.service                # expected: active
sudo cat /sys/kernel/debug/hp_smm_fan/min         # last acknowledged request
```

The `timing` file reports counters since module load. `submitted` counts
commands, `late_matched` counts accepted late minimums and `uncertain` counts
ambiguous outcomes. `last_us` and `max_us` measure elapsed time to the last
doorbell observation for the latest and slowest commands. `polls` is the
poll count for the latest command. Scheduling delays can affect these times.

The `min` file holds the cached minimum request. Read the tachometer separately
to check actual fan speed. A value of `-1` means initial state or acknowledged
AUTO. **If `min=-2` or `uncertain>0`, stop issuing commands.** Preserve kernel
and service logs. Do not retry AUTO, restart the service or reload the module
to clear the fault. Unloading discards the fault latch without resolving the
firmware state.

## Offline regression tests

With Python 3 and GCC installed, run `python3 -IB tests/check_offline.py`.
The harness exercises the driver transaction code in memory and simulates
daemon inputs. It does not load a kernel module or access the fan controller.

## The fan curve

Edit **`/etc/hp-fan.conf`** — one `temperature percent` pair per line. The daemon
reloads it automatically within a few seconds; **no restart needed**. If you save
an invalid file it keeps the previous curve and logs a warning, so you can't lock
yourself out with a typo.

```
# CPU package temp (°C)   fan minimum (%)
50   20     # <=50 C: quiet at idle
60   35
70   52
80   72
87   90
93  100     # >=93 C: maximum
```

Between points the daemon interpolates linearly. Values below the first
temperature use the first percentage; above the last, the last. Add as many
points as you like (minimum two, `0<=temp<=120`, `0<=percent<=100`).
Temperatures must be distinct. The minimum must stay level or increase with
temperature. A malformed line invalidates the whole curve. Higher requests
apply at the next sample. The `--step` deadband applies to decreases.

To stop curve control on an ordinary source installation: `sudo systemctl disable --now hp-fan`
then `sudo modprobe -r hp_smm_fan` on a normal shutdown. An ambiguous command
requires review. Reloading the module discards its in-memory fault latch.

## Manual control (without the daemon)

```bash
sudo modprobe hp_smm_fan
echo 60   | sudo tee /sys/kernel/debug/hp_smm_fan/set   # floor = 60%
echo auto | sudo tee /sys/kernel/debug/hp_smm_fan/set   # back to firmware AUTO
```

## Layout

| Path | What |
|------|------|
| `hp_smm_fan.c` | The kernel module (the mechanism). GPL-2.0-or-later. |
| `fan-daemon.py` | Userspace daemon (the policy: temp→speed curve). |
| `hp-fan.conf` | Editable curve, installed to `/etc/hp-fan.conf`. |
| `hp-fan.service` | systemd unit. |
| `Makefile`, `dkms.conf`, `install.sh` | Build & DKMS install. |
| `tools/` | Read-only probe + diagnostic modules used to verify the path. |
| `migrations/abi2-dkms-1.1.1/` | Verified 147-bundle to 149 DKMS migration, preserved package and offline tests. |
| `docs/HOW-IT-WORKS.md` | The reverse-engineering writeup. |

## How it works (short version)

The module acquires the `SIOM` and `HHHM` ACPI mutexes,
writes a small command buffer into the HP SMM command region,
rings the hardware-monitor doorbell register, and pulses the Super-I/O event bit
that raises the SMI. The SMM handler — which, unlike the OS, is allowed to lift
the hardware-monitor write-lock — applies the requested fan minimum. The driver uses this transaction to request a fan minimum while Linux is running.
Full details, register map and safety reasoning in
[docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md).

## Contributors

- [Czechowicki](https://github.com/Czechowicki) maintains the project and tested fan control on the HP Z2 Mini G5.
- [Claude](https://github.com/claude) helped develop the original SMM driver and fan curve daemon.
- [OpenAI Codex](https://github.com/codex) contributed the ABI 2 timeout handling, daemon shutdown fixes, and offline regression tests.

## License

GPL-2.0-or-later. See [LICENSE](LICENSE). This is independent, interoperability
work for hardware I own; it ships no HP firmware, no BIOS images, and no HP code.
