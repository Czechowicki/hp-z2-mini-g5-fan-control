# How it works

This is a writeup of how the CPU fan on an HP Z2 Mini G5 (board 8755) can be
driven from a running Linux system. It documents the interface of hardware I
own, for interoperability. It contains **no HP firmware, no disassembly, and no
HP code** — only the externally observable interface and the register addresses
needed to use it.

## The problem

The embedded controller / Super-I/O hardware monitor (a Nuvoton device in the
NPCD318 family) runs the CPU fan on a firmware curve. Three things make it hard
to override from the OS:

1. **Write-lock.** The hardware-monitor register window exposes a lock bit; with
   it set, writes from the OS to the fan registers are ignored. Only code running
   in SMM (System Management Mode) clears it.
2. **No OS knob.** There is no ACPI method or sysfs attribute that raises the fan
   floor. `hp-wmi-sensors` is read-only for fan RPM.
3. **BIOS setting applies only at boot.** The BIOS *"Increase Idle Fan Speed"* /
   fan-floor option exists, but it is written to NVRAM and takes effect at the
   next reboot — useless for dynamic control, and it wears flash.

## Firmware route

The driver implements the thermal SMM request found during analysis of HP
firmware and diagnostic software. Diagnostic menu availability varies. On the
reviewed board the Linux transaction can be observed through the CPU fan
tachometer and the acknowledged minimum command.

## The interface

Three pieces of hardware cooperate for one fan command:

### 1. The SMM command region (`HPSF`)

An ACPI `SystemMemory` operation region (named `HPSF` in the DSDT) lives at a
fixed physical address and holds the command buffer the SMM handler reads:

| Offset | Size | Meaning |
|--------|------|---------|
| `+0x26` | word | payload byte count |
| `+0x28` | 126 bytes | payload (per-channel values) |

On this machine the region is at physical `0xC3EF9000`, length `0xB0`. It is
ACPI NVS / reserved memory, so the kernel maps it with `acpi_os_map_memory()`
(plain `ioremap()` refuses reserved RAM with `-ENOMEM`).

### 2. The doorbell (hardware-monitor register `0xfc0`)

The hardware monitor is reached through a banked I/O window at ports
`0x900`–`0x9FF`, with the bank selector at `0x9FF` (register address = bank in
the high byte, offset in the low byte). Register `0xfc0` is the **doorbell**: you
write the operation code there, and the SMM handler clears it back to `0x00` as
an acknowledgement.

Operation codes observed:

| Op | Meaning | Payload |
|----|---------|---------|
| `0x09` | set per-channel minimum | `payload[channel] = percent` (`0xff` = leave channel alone) |
| `0x0a` | restore snapshot / AUTO | `payload = 1` |

CPU fan is channel `0`. Tachometer for channel 0 is read at register `0x504`.

### 3. The SMI trigger (Super-I/O LDN8, register `0xf7` bit 7)

Early tests on the reviewed board saw no acknowledgement with the doorbell
alone. The working sequence also pulses bit 7 of register `0xf7` in Super I/O
logical device 8, reached through the `0x2e`/`0x2f` index/data pair. The exact
hardware route to SMM and the delivery of any individual request remain
unverified.

### Serialization

The driver reserves the HWM range and the Super I/O index/data ports at
load time. For each transaction it takes the module lock, then the ACPI
mutexes `\_SB.PCI0.LPCB.SIO1.SIOM` and `\_SB.WMIS.HHHM`, in that order.
It releases them in reverse order. A failed acquisition returns `EBUSY`
before submission. Local interrupts are disabled only for the short I/O
sequences. These locks coordinate cooperating callers. They cannot guarantee
exclusive access against firmware.

## The transaction

1. For a minimum request, sample the CPU channel's raw minimum. For both
   operations, read C50 and require an idle doorbell and a low trigger bit
   before writing the shared buffer. The C50 value is diagnostic only.
2. Write the byte count at `HPSF+0x26` and the payload at `HPSF+0x28`.
3. Start the monotonic timer and write the operation code to doorbell `0xfc0`.
4. Set bit 7 of Super I/O `LDN8/0xf7`, wait a nominal 50 µs, read F7 and
   clear bit 7 using the original register value. The extra read can extend
   the pulse if the bit is still high.
5. Poll for completion without resubmitting the command. The waiting thread
   sleeps between polls.

## Acknowledgement and timeout

A clear observed before 30 ms acknowledges the command. A different nonzero
operation code makes the outcome uncertain immediately. From 30 ms to under
100 ms the driver accepts a clear only for a minimum request if all of the
following checks pass.

- The driver saw the submitted operation pending before the clear.
- The CPU channel is enabled, mode is `0x54`, and scale is 120.
- The prior raw minimum was in range and differs from the expected value.
  Readback must equal `floor(percent * 120 / 100)`.
- The doorbell is still clear, the trigger is low and the final check finishes
  before 100 ms.

The observation window cannot force SMM to return or bound Linux scheduling
latency. An uncertain outcome, including late AUTO, returns `ETIMEDOUT`,
sets `min=-2` and blocks further writes for this module instance. The module
does not clear a pending request or send AUTO on unload in that state.
After an acknowledged minimum, an orderly shutdown requests AUTO.
Acknowledgement alone cannot establish full restoration or actual RPM.

## Timing fields

The SMM handler checks bit 7 of both C40 and C50 before reading the doorbell.
Its acknowledgement path clears the doorbell and can clear F7 bit 7. The
driver samples the registers at different times. It cannot determine which
code cleared a bit or what the handler saw.

| Field in `timing` | Meaning |
|---|---|
| `c50_before` | C50 byte before the latest submission. |
| `f7_preclear` | F7 byte immediately before the driver's falling write. |
| `first_us` | Time from the start of submission to the first doorbell poll, including the pulse and any scheduling delay. |
| `c50_low` | Submissions with bit 7 clear in `c50_before`. |
| `preclear_high` | Submissions with bit 7 set in `f7_preclear`. |

When `submitted=0`, there is no latest sample. Both counters include minimum
and AUTO requests, including uncertain outcomes. Compare the counts with
`submitted` during normal operation and after a fault. Neither counter is
an error count. The driver never writes C40 or C50.

## After a timeout

The `postmortem` debugfs file starts with `no_fault`. An uncertain outcome
replaces that line with the request, its last observation and the values of
`c50_before`, `f7_preclear` and `first_us` for that submission. When the
submitted opcode is still visible at the timeout, `observe=1` indicates
that the request qualifies for follow-up. The driver returns the error
without waiting for the follow-up work. A worker targets 250, 1,000 and
5,000 ms from the original submission. Module unload cancels pending work.

| Field | Interpretation |
|---|---|
| `target_ms`, `at_us` | Scheduled offset and actual sample start, in different units. |
| `db`, `db_end` | Doorbell before and after the channel reads. A change during sampling makes the values harder to correlate. |
| `f7` | Trigger register at the sample instant. It cannot establish whether an earlier edge caused an SMI. |
| `c40`, `c50` | Delayed register samples. These cannot reconstruct the values at handler entry. |
| `raw_before`, `raw` | Raw minimum before the command and at the sample. AUTO has no baseline and uses -1. |
| `mode`, `scale`, `enabled` | CPU channel settings needed to interpret the raw value. |
| `skipped` | A busy ACPI mutex or a sample outside the window from the target to 200 ms later. |
| `stopped` | A different nonzero opcode ended observation. |

The worker releases locks between observations. Register access temporarily
selects and restores the bank, index and logical device. The worker leaves
the trigger, doorbell, command payload and fan settings untouched. Reading
the debugfs file performs no additional hardware I/O. Samples are snapshots.
A later clear or matching raw value cannot prove that the request completed
or that fan speed changed. The write lockout remains in force.

## Verifying on your own machine

The `tools/` modules reproduce the path in isolation so you can confirm the
register map before trusting the main module:

- `hp_smm_probe` — read-only: reads RPM and the doorbell, no SMI.
- `hp_smm_fire` — fires the SMI with an empty command to confirm the trigger.
- `hp_smm_apply` — sets a minimum, observes RPM for a few seconds, restores.
  `insmod hp_smm_apply.ko apply=1 percent=60 hold_sec=8`

All of them carry the same DMI guard and refuse to load on other boards.

## Scope and caveats

- Addresses here (`0xC3EF9000`, `0xfc0`, `0x504`, the `0xf7` bit, the mutex path)
  are specific to board 8755 / BIOS S50. On another board or a very different BIOS
  the DSDT names and the SMM region address can differ. The 1.4 module and installer check
  the product, board, BIOS version and DSDT digest.
- This is unofficial and unsupported by HP. Use at your own risk.
