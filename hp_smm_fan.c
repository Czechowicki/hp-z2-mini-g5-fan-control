// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * hp_smm_fan - mechanizm zywego sterowania minimum obrotow CPU Fan na HP Z2
 * Mini G5, przez uchwyt SMM HP Thermal (potwierdzona sciezka HPSF + dzwonek
 * 0xfc0 + zbocze Super I/O LDN8/F7.bit7).
 *
 * To jest TYLKO mechanizm. Polityke (krzywa temperatura->obroty) realizuje
 * demon w userspace, piszac procent do debugfs. Nie ponawia transakcji
 * o nieznanym wyniku.
 *
 * debugfs /sys/kernel/debug/hp_smm_fan/ (root):
 *   set   zapis "0".."100" -> ustaw minimum % na kanale CPU (0) na zywo
 *         zapis "auto"      -> wyslij zadanie przywrocenia
 *   postmortem odczyt       -> zapisane probki po niepewnym wyniku
 *   timing odczyt           -> statystyki potwierdzen od zaladowania
 *   rpm   odczyt            -> biezace obroty CPU Fan
 *   min   odczyt            -> cache polecenia (-1 = start/auto, -2 = wynik nieznany)
 *
 * Przy wyladowaniu modul zleca AUTO, gdy znany jest ostatni zapis minimum.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <crypto/sha2.h>
#include <linux/ktime.h>
#include <linux/workqueue.h>
#include <linux/seq_file.h>
#include <linux/mm.h>
#include <linux/acpi.h>
#include <linux/debugfs.h>
#include <linux/delay.h>
#include <linux/dmi.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/irqflags.h>
#include <linux/module.h>
#include <linux/mutex.h>

#define HWM_BASE	0x900
#define HWM_LEN		0x100
#define HWM_BANK	(HWM_BASE + 0xff)
#define HWM_BANK_MASK	0x1f
#define SIO_IDX		0x2e
#define SIO_DATA	0x2f
#define SIO_LDN_REG	0x07
#define SIO_HWM_LDN	0x08
#define SIO_F7		0xf7

#define REG_DOORBELL	0xfc0
#define REG_TACH0	0x504
#define OP_MIN		0x09
#define OP_RESTORE	0x0a
#define MIN_AUTO	(-1)
#define MIN_UNKNOWN	(-2)

#define HPSF_PHYS	0xC3EF9000UL
#define HPSF_LEN	0xB0
#define HPSF_COUNT	0x26
#define HPSF_PAYLOAD	0x28
#define HPSF_PAYLOAD_MAX 126

#define AML_MUTEX	"\\_SB.WMIS.HHHM"
#define SIO_MUTEX       "\\_SB.PCI0.LPCB.SIO1.SIOM"
#define NORMAL_US       30000
#define LIMIT_US        100000
#define REG_C40         0xc40
#define REG_C50         0xc50
#define REG_MODE        0x358
#define REG_MIN         0x3d8
#define REG_MAX         0x3c8
#define AML_TIMEOUT	1000

/* Indicates timeout latching with the original one-write command interface. */
static u32 control_abi = 2;

static struct {
	u64 submitted, late, uncertain;
	u64 c50_low, preclear_high;
	u8 last_c50, last_preclear;
	s64 last_first_us;
	s64 last_us, max_us;
	unsigned int last_polls;
} timing;

/* Protected by g.lock. Each module instance can latch only one fault. */
static const unsigned int sample_ms[] = { 250, 1000, 5000 };
static struct {
	s64 started;
	unsigned int next;
	u8 op;
	bool active, unloading;
	char event[320];
	char samples[ARRAY_SIZE(sample_ms)][256];
} post;

static void observe_fault(struct work_struct *work);
static DECLARE_DELAYED_WORK(observation, observe_fault);

static struct {
	struct mutex lock;
	acpi_handle aml, sio;
	struct resource *region, *sio_region;
	void __iomem *hpsf;
	struct dentry *dir;
	int cur_min;	/* chronione przez g.lock */
} g;

/* Same order as the supervised 8755 trial. Both locks have finite waits. */
static int lock_hw(u16 timeout)
{
	acpi_status st;

	mutex_lock(&g.lock);
	st = acpi_acquire_mutex(g.sio, NULL, timeout);
	if (ACPI_FAILURE(st)) {
		mutex_unlock(&g.lock);
		return -EBUSY;
	}
	st = acpi_acquire_mutex(g.aml, NULL, timeout);
	if (ACPI_FAILURE(st)) {
		acpi_release_mutex(g.sio, NULL);
		mutex_unlock(&g.lock);
		return -EBUSY;
	}
	return 0;
}

static void unlock_hw(void)
{
	acpi_release_mutex(g.aml, NULL);
	acpi_release_mutex(g.sio, NULL);
	mutex_unlock(&g.lock);
}

static u8 hwm_r(u16 reg)
{
	u8 bank = (reg >> 8) & HWM_BANK_MASK, prev, v;
	unsigned long f;

	local_irq_save(f);
	prev = inb(HWM_BANK);
	if (prev != bank)
		outb(bank, HWM_BANK);
	v = inb(HWM_BASE + (reg & 0xff));
	if (prev != bank)
		outb(prev, HWM_BANK);
	local_irq_restore(f);
	return v;
}

static u16 hwm_rw(u16 reg)
{
	return hwm_r(reg) | (hwm_r(reg + 1) << 8);
}

static void doorbell_w(u8 val)
{
	u8 bank = (REG_DOORBELL >> 8) & HWM_BANK_MASK, prev;
	unsigned long f;

	local_irq_save(f);
	prev = inb(HWM_BANK);
	if (prev != bank)
		outb(bank, HWM_BANK);
	outb(val, HWM_BASE + (REG_DOORBELL & 0xff));
	if (prev != bank)
		outb(prev, HWM_BANK);
	local_irq_restore(f);
}

static u8 sio_f7_read(void)
{
	unsigned long f;
	u8 idx, ldn, v;

	local_irq_save(f);
	idx = inb(SIO_IDX);
	outb(SIO_LDN_REG, SIO_IDX);
	ldn = inb(SIO_DATA);
	if (ldn != SIO_HWM_LDN)
		outb(SIO_HWM_LDN, SIO_DATA);
	outb(SIO_F7, SIO_IDX);
	v = inb(SIO_DATA);
	if (ldn != SIO_HWM_LDN) {
		outb(SIO_LDN_REG, SIO_IDX);
		outb(ldn, SIO_DATA);
	}
	outb(idx, SIO_IDX);
	local_irq_restore(f);
	return v;
}

static void sio_f7_write(u8 val, u8 *observed)
{
	unsigned long f;
	u8 idx, ldn;

	local_irq_save(f);
	idx = inb(SIO_IDX);
	outb(SIO_LDN_REG, SIO_IDX);
	ldn = inb(SIO_DATA);
	if (ldn != SIO_HWM_LDN)
		outb(SIO_HWM_LDN, SIO_DATA);
	outb(SIO_F7, SIO_IDX);
	/* On the falling write only, sample the already selected byte.
	 * The result never determines what we write or whether we retry.
	 */
	if (observed)
		*observed = inb(SIO_DATA);
	outb(val, SIO_DATA);
	if (ldn != SIO_HWM_LDN) {
		outb(SIO_LDN_REG, SIO_IDX);
		outb(ldn, SIO_DATA);
	}
	outb(idx, SIO_IDX);
	local_irq_restore(f);
}

/* Targets are relative to the original submission. No lock is held
 * between samples. A busy AML mutex skips this sample without a retry.
 */
static void queue_observation_locked(void)
{
	s64 remaining;

	if (!post.active || post.unloading || post.next >= ARRAY_SIZE(sample_ms))
		return;
	remaining = (s64)sample_ms[post.next] * 1000 -
		    div_s64(ktime_get_ns() - post.started, 1000);
	if (!schedule_delayed_work(&observation,
				   remaining > 0 ? usecs_to_jiffies(remaining) + 1 : 0)) {
		post.active = false;
		pr_err("postmortem scheduling failed, writes remain disabled\n");
	}
}

static void observe_fault(struct work_struct *work)
{
	int ret = lock_hw(0);
	unsigned int i;
	s64 elapsed;
	char *line;

	if (ret)
		mutex_lock(&g.lock);
	if (post.unloading || !post.active || g.cur_min != MIN_UNKNOWN ||
	    post.next >= ARRAY_SIZE(sample_ms))
		goto out;

	i = post.next++;
	line = post.samples[i];
	elapsed = div_s64(ktime_get_ns() - post.started, 1000);
	if (ret || elapsed < (s64)sample_ms[i] * 1000 ||
	    elapsed > (s64)sample_ms[i] * 1000 + 200000) {
		scnprintf(line, sizeof(post.samples[i]),
			  "target_ms=%u at_us=%lld skipped=%s",
			  sample_ms[i], elapsed, ret ? "lock_busy" : "timing");
	} else {
		u8 db = hwm_r(REG_DOORBELL);

		if (db && db != post.op) {
			scnprintf(line, sizeof(post.samples[i]),
				  "target_ms=%u at_us=%lld foreign_db=%#x stopped",
				  sample_ms[i], elapsed, db);
			post.active = false;
		} else {
			/* The accessors select and restore bank/index/LDN. Never
			 * write F7, the command, the payload or the fan settings.
			 */
			u8 f7 = sio_f7_read();
			u8 mode = hwm_r(REG_MODE);
			u8 scale = hwm_r(REG_MAX);
			u8 raw = hwm_r(REG_MIN);
			u8 enabled = hwm_r(0x004) & 1;
			u8 c40 = hwm_r(REG_C40);
			u8 c50 = hwm_r(REG_C50);
			u8 end = hwm_r(REG_DOORBELL);

			if (end && end != post.op)
				post.active = false;
			scnprintf(line, sizeof(post.samples[i]),
				  "target_ms=%u at_us=%lld db=%#x db_end=%#x f7=%#x raw=%u mode=%#x scale=%u enabled=%u c40=%#x c50=%#x%s",
				  sample_ms[i], elapsed, db, end, f7, raw, mode,
				  scale, enabled, c40, c50, post.active ? "" : " stopped");
		}
	}
	pr_warn("postmortem %s\n", line);
	queue_observation_locked();
out:
	if (ret)
		mutex_unlock(&g.lock);
	else
		unlock_hw();
}

/* One submission. No retry, forced clear or payload reuse on uncertainty.
 * Times are observations on the OS clock, not a deadline imposed on SMM.
 */
static int smm_cmd_locked(u8 op, u16 count, const u8 *payload, unsigned int plen)
{
	u8 f7, doorbell, previous_raw = 0xff, c50, preclear;
	unsigned int i, polls = 0;
	s64 elapsed, started;
	bool saw_pending = false;

	if (op == OP_MIN)
		previous_raw = hwm_r(REG_MIN);
	/* C50 is telemetry only. C40 is sampled only by the fault worker. */
	c50 = hwm_r(REG_C50);
	if (hwm_r(REG_DOORBELL))
		return -EBUSY;
	f7 = sio_f7_read();
	if (f7 & 0x80) {
		pr_err("SIO trigger already high, command not submitted\n");
		return -EBUSY;
	}
	writew(count, g.hpsf + HPSF_COUNT);
	for (i = 0; i < HPSF_PAYLOAD_MAX; i++)
		writeb(i < plen ? payload[i] : 0x00, g.hpsf + HPSF_PAYLOAD + i);
	wmb();

	started = ktime_get_ns();
	timing.submitted++;
	doorbell_w(op);
	sio_f7_write(f7 | 0x80, NULL);
	udelay(50);
	sio_f7_write(f7 & ~0x80, &preclear);

	for (;;) {
		doorbell = hwm_r(REG_DOORBELL);
		polls++;
		elapsed = div_s64(ktime_get_ns() - started, 1000);
		if (polls == 1) {
			timing.last_first_us = elapsed;
			timing.last_c50 = c50;
			timing.last_preclear = preclear;
			if (!(c50 & 0x80))
				timing.c50_low++;
			if (preclear & 0x80)
				timing.preclear_high++;
		}
		timing.last_us = elapsed;
		timing.last_polls = polls;
		if (elapsed > timing.max_us)
			timing.max_us = elapsed;
		if (doorbell && doorbell != op)
			break;
		if (elapsed >= LIMIT_US)
			break;
		if (!doorbell) {
			if (elapsed < NORMAL_US) {
				pr_debug("ack op=%#x value=%u elapsed_us=%lld polls=%u\n",
					 op, payload[0], elapsed, polls);
				return 0;
			}
			/* Late clear is ambiguous without corroborating CPU state.
			 * Use only the tested scale and mode. AUTO has no such proof.
			 */
			if (op == OP_MIN && saw_pending && previous_raw <= 120 &&
			    previous_raw != payload[0] * 120U / 100U &&
			    (hwm_r(0x004) & 1) && hwm_r(REG_MODE) == 0x54 &&
			    hwm_r(REG_MAX) == 120 &&
			    hwm_r(REG_MIN) == payload[0] * 120U / 100U &&
			    !hwm_r(REG_DOORBELL) && !(sio_f7_read() & 0x80) &&
			    ktime_get_ns() - started < LIMIT_US * 1000LL) {
				timing.late++;
				pr_warn("late clear CPU matched value=%u prior=%d elapsed_us=%lld polls=%u\n",
					payload[0], g.cur_min, elapsed, polls);
				return 0;
			}
			break;
		}
		saw_pending = true;
		if (elapsed < NORMAL_US)
			usleep_range(400, 550);
		else
			usleep_range(1000, 1500);
	}
	timing.uncertain++;
	post.started = started;
	post.op = op;
	post.active = !post.unloading && doorbell == op && elapsed >= LIMIT_US;
	scnprintf(post.event, sizeof(post.event),
		  "op=%#x value=%u prior=%d raw_before=%d elapsed_us=%lld polls=%u doorbell=%#x f7_before=%#x pending_seen=%d observe=%d c50_before=%#x f7_preclear=%#x first_us=%lld",
		  op, payload[0], g.cur_min, op == OP_MIN ? (int)previous_raw : -1,
		  elapsed, polls, doorbell, f7, saw_pending, post.active,
		  c50, preclear, timing.last_first_us);
	pr_err("uncertain %s\n", post.event);
	return -ETIMEDOUT;
}

static int apply_setting(int minimum)
{
	bool restore = minimum == MIN_AUTO;
	u8 payload = restore ? 1 : minimum;
	int ret;

	ret = lock_hw(AML_TIMEOUT);
	if (ret)
		return ret;

	if (g.cur_min == MIN_UNKNOWN) {
		ret = -EUCLEAN;
	} else {
		ret = smm_cmd_locked(restore ? OP_RESTORE : OP_MIN, 1, &payload, 1);
		if (!ret)
			g.cur_min = minimum;
		else if (ret == -ETIMEDOUT) {
			g.cur_min = MIN_UNKNOWN;
			queue_observation_locked();
			pr_err("SMM completion unknown; control writes disabled for this module instance\n");
		}
	}
	unlock_hw();
	return ret;
}

static ssize_t set_write(struct file *file, const char __user *ubuf,
			 size_t count, loff_t *ppos)
{
	char buf[16];
	char *value;
	int ret, v;

	if (!count || count >= sizeof(buf))
		return -EINVAL;
	if (copy_from_user(buf, ubuf, count))
		return -EFAULT;
	if (memchr(buf, '\0', count))
		return -EINVAL;
	buf[count] = '\0';
	value = strim(buf);
	if (!strcmp(value, "auto"))
		v = MIN_AUTO;
	else if (kstrtoint(value, 10, &v) || v < 0 || v > 100)
		return -EINVAL;
	ret = apply_setting(v);
	return ret ? ret : count;
}

static const struct file_operations set_fops = {
	.owner = THIS_MODULE,
	.open = simple_open,
	.write = set_write,
	.llseek = noop_llseek,
};

static int rpm_get(void *data, u64 *val)
{
	int ret = lock_hw(AML_TIMEOUT);

	if (ret)
		return ret;
	*val = hwm_rw(REG_TACH0);
	unlock_hw();
	return 0;
}
DEFINE_DEBUGFS_ATTRIBUTE(rpm_fops, rpm_get, NULL, "%llu\n");

static int min_get(void *data, u64 *val)
{
	mutex_lock(&g.lock);
	*val = (u64)(s64)g.cur_min;
	mutex_unlock(&g.lock);
	return 0;
}
DEFINE_DEBUGFS_ATTRIBUTE(min_fops, min_get, NULL, "%lld\n");

static int timing_show(struct seq_file *seq, void *unused)
{
	mutex_lock(&g.lock);
	seq_printf(seq, "submitted=%llu late_matched=%llu uncertain=%llu last_us=%lld max_us=%lld polls=%u "
		   "c50_low=%llu preclear_high=%llu c50_before=%#x f7_preclear=%#x first_us=%lld\n",
		   timing.submitted, timing.late, timing.uncertain, timing.last_us,
		   timing.max_us, timing.last_polls, timing.c50_low, timing.preclear_high,
		   timing.last_c50, timing.last_preclear, timing.last_first_us);
	mutex_unlock(&g.lock);
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(timing);

/* The debugfs reader never triggers new hardware I/O. */
static int postmortem_show(struct seq_file *seq, void *unused)
{
	unsigned int i;

	mutex_lock(&g.lock);
	seq_printf(seq, "%s\n", post.event[0] ? post.event : "no_fault");
	for (i = 0; i < post.next; i++)
		seq_printf(seq, "%s\n", post.samples[i]);
	mutex_unlock(&g.lock);
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(postmortem);

static int qualify_dsdt(void)
{
	static const u8 expected[SHA256_DIGEST_SIZE] = {
		0x88,0x06,0x7a,0x83,0xdc,0x0a,0x13,0xb1,0xb0,0x7d,0x4e,0x16,0xd1,0x7d,0xdf,0xb0,
		0xf9,0x7e,0x2b,0x30,0x02,0x45,0x4e,0x8c,0xa9,0x98,0x5d,0xaf,0x4d,0x04,0x0e,0x97
	};
	static const u8 region[] = {0x5b,0x80,'H','P','S','F',0x00,0x0c,
								0x00,0x90,0xef,0xc3,0x0c,0xb0,0,0,0};
	struct acpi_table_header *table;
	acpi_handle handle;
	acpi_object_type type;
	u8 digest[SHA256_DIGEST_SIZE], sum = 0;
	unsigned int i;
	int ret = -ENODEV;

	if (ACPI_FAILURE(acpi_get_table(ACPI_SIG_DSDT, 0, &table)))
		return -ENODEV;
	if (table->length != 146334)
		goto out;
	for (i = 0; i < table->length; i++)
		sum += ((u8 *)table)[i];
	if (sum || memcmp((u8 *)table + 0x2d06, region, sizeof(region)))
		goto out;
	sha256((u8 *)table, table->length, digest);
	if (!memcmp(digest, expected, sizeof(expected)))
		ret = 0;
out:
	acpi_put_table(table);
	if (ret)
		return ret;
	if (ACPI_FAILURE(acpi_get_handle(NULL, "\\HPSF", &handle)) ||
		ACPI_FAILURE(acpi_get_type(handle, &type)) || type != ACPI_TYPE_REGION)
		return -ENODEV;
	if (region_intersects(HPSF_PHYS, HPSF_LEN, IORESOURCE_MEM,
						  IORES_DESC_ACPI_NV_STORAGE) != REGION_INTERSECTS)
		return -ENODEV;
	return 0;
}

static int __init hp_smm_fan_init(void)
{
	acpi_object_type type;
	int ret;
	if (!dmi_match(DMI_SYS_VENDOR, "HP") || !dmi_match(DMI_BOARD_NAME, "8755") ||
		!dmi_match(DMI_PRODUCT_NAME, "HP Z2 Mini G5 Workstation") ||
		!dmi_match(DMI_BIOS_VERSION, "S50 Ver. 01.04.20"))
		return -ENODEV;
	ret = qualify_dsdt();
	if (ret)
		return ret;
	if (ACPI_FAILURE(acpi_get_handle(NULL, AML_MUTEX, &g.aml)) ||
		ACPI_FAILURE(acpi_get_type(g.aml, &type)) || type != ACPI_TYPE_MUTEX ||
		ACPI_FAILURE(acpi_get_handle(NULL, SIO_MUTEX, &g.sio)) ||
		ACPI_FAILURE(acpi_get_type(g.sio, &type)) || type != ACPI_TYPE_MUTEX)
		return -ENODEV;
	mutex_init(&g.lock);
	g.cur_min = MIN_AUTO;
	g.region = request_region(HWM_BASE, HWM_LEN, KBUILD_MODNAME);
	if (!g.region)
		return -EBUSY;
	g.sio_region = request_region(SIO_IDX, 2, KBUILD_MODNAME);
	if (!g.sio_region) {
		release_region(HWM_BASE, HWM_LEN);
		return -EBUSY;
	}
	g.hpsf = acpi_os_map_memory(HPSF_PHYS, HPSF_LEN);
	if (!g.hpsf) {
		pr_err("nie zmapowano HPSF\n");
		release_region(SIO_IDX, 2);
		release_region(HWM_BASE, HWM_LEN);
		return -ENOMEM;
	}

	g.dir = debugfs_create_dir(KBUILD_MODNAME, NULL);
	if (IS_ERR_OR_NULL(g.dir)) {
		int err = g.dir ? PTR_ERR(g.dir) : -ENOMEM;

		acpi_os_unmap_memory(g.hpsf, HPSF_LEN);
		release_region(SIO_IDX, 2);
		release_region(HWM_BASE, HWM_LEN);
		return err;
	}
	debugfs_create_u32("control_abi", 0400, g.dir, &control_abi);
	if (IS_ERR_OR_NULL(debugfs_create_file("min", 0444, g.dir, NULL, &min_fops)) ||
	    IS_ERR_OR_NULL(debugfs_create_file("rpm", 0444, g.dir, NULL, &rpm_fops)) ||
	    IS_ERR_OR_NULL(debugfs_create_file("timing", 0400, g.dir, NULL, &timing_fops)) ||
	    IS_ERR_OR_NULL(debugfs_create_file("postmortem", 0400, g.dir, NULL, &postmortem_fops)) ||
	    IS_ERR_OR_NULL(debugfs_create_file("set", 0200, g.dir, NULL, &set_fops))) {
		debugfs_remove_recursive(g.dir);
		acpi_os_unmap_memory(g.hpsf, HPSF_LEN);
		release_region(SIO_IDX, 2);
		release_region(HWM_BASE, HWM_LEN);
		return -ENOMEM;
	}

	pr_info("1.4 ready, ABI 2, single submission, observation limit %u us\n", LIMIT_US);
	return 0;
}
module_init(hp_smm_fan_init);

static void __exit hp_smm_fan_exit(void)
{
	debugfs_remove_recursive(g.dir);
	mutex_lock(&g.lock);
	post.unloading = true;
	mutex_unlock(&g.lock);
	cancel_delayed_work_sync(&observation);
	if (g.cur_min >= 0 && apply_setting(MIN_AUTO))
		pr_err("restore request failed during unload\n");
	if (g.cur_min == MIN_UNKNOWN)
		pr_err("unloading with unknown firmware state\n");
	if (g.hpsf)
		acpi_os_unmap_memory(g.hpsf, HPSF_LEN);
	if (g.sio_region)
		release_region(SIO_IDX, 2);
	if (g.region)
		release_region(HWM_BASE, HWM_LEN);
}
module_exit(hp_smm_fan_exit);

MODULE_DESCRIPTION("HP Z2 Mini G5 - zywe sterowanie min obrotow CPU przez uchwyt SMM");
MODULE_VERSION("1.4");
MODULE_LICENSE("GPL");
