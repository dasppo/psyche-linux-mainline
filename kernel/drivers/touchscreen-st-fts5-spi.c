// SPDX-License-Identifier: GPL-2.0-only
/*
 * STMicroelectronics FingerTip S5 (FTS5 / fts_521) SPI Touchscreen driver
 *
 * SPI framing and power sequencing for the Xiaomi 12X (psyche):
 *   - SPI Mode 0, 8-bit words, up to 7 MHz, two-transfer writeReadU8UX with
 *     single dummy byte on reads (0xA7 SysInfo, 0x87 event FIFO)
 *   - Super-resolution 16-bit LE coordinates (0..10800 x 0..24000)
 *   - DRM panel follower power sequencing to prevent blank/unblank lockups
 */

#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/input.h>
#include <linux/input/mt.h>
#include <linux/input/touchscreen.h>
#include <linux/interrupt.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/pm.h>
#include <linux/regulator/consumer.h>
#include <linux/spi/spi.h>

#include <drm/drm_panel.h>

#define FTS5_CMD_READ_EVENT		0x87
#define FTS5_CMD_SCAN_MODE		0xA0
#define FTS5_CMD_SYS_CMD		0xA4
#define FTS5_CMD_SYSINFO_READ		0xA7
#define FTS5_CMD_HW_RESET		0xFA

#define FTS5_SCAN_MODE_ACTIVE		0x00
#define FTS5_SCAN_SETTING_OFF		0x00
#define FTS5_SCAN_SETTING_ON		0x01

#define FTS5_EVENT_SIZE			8
#define FTS5_MAX_EVENTS			32
#define FTS5_MAX_FINGERS		10
#define FTS5_SYSINFO_LEN		208
#define FTS5_SPI_MAX_HZ			7000000
#define FTS5_BUF_SIZE			(FTS5_EVENT_SIZE * FTS5_MAX_EVENTS + 8)

#define FTS5_EVT_NONE			0x0
#define FTS5_EVT_ENTER_POINT		0x1
#define FTS5_EVT_MOTION_POINT		0x2
#define FTS5_EVT_LEAVE_POINT		0x3

struct st_fts5_ts {
	struct spi_device *spi;
	struct input_dev *input;
	struct touchscreen_properties prop;
	struct gpio_desc *reset_gpio;
	struct regulator_bulk_data supplies[2];
	struct drm_panel_follower panel_follower;
	struct mutex lock;

	u8 *tx_buf;
	u8 *rx_buf;

	int irq;
	bool following_panel;
	bool powered;
	bool irq_enabled;
	bool super_res;
};

static int st_fts5_spi_write(struct st_fts5_ts *ts, const u8 *data, size_t len)
{
	if (len > FTS5_BUF_SIZE)
		return -EINVAL;

	memcpy(ts->tx_buf, data, len);
	return spi_write(ts->spi, ts->tx_buf, len);
}

static int st_fts5_spi_write_read(struct st_fts5_ts *ts, const u8 *cmd,
				  size_t cmd_len, u8 *rx, size_t rx_len,
				  bool dummy_byte)
{
	size_t total_rx = rx_len + (dummy_byte ? 1 : 0);
	struct spi_transfer xfers[2] = { };
	struct spi_message msg;
	int ret;

	if (cmd_len > FTS5_BUF_SIZE || total_rx > FTS5_BUF_SIZE)
		return -EINVAL;

	memcpy(ts->tx_buf, cmd, cmd_len);
	xfers[0].tx_buf = ts->tx_buf;
	xfers[0].len = cmd_len;
	xfers[1].rx_buf = ts->rx_buf;
	xfers[1].len = total_rx;

	spi_message_init(&msg);
	spi_message_add_tail(&xfers[0], &msg);
	spi_message_add_tail(&xfers[1], &msg);

	ret = spi_sync(ts->spi, &msg);
	if (ret)
		return ret;

	memcpy(rx, ts->rx_buf + (dummy_byte ? 1 : 0), rx_len);
	return 0;
}

static void st_fts5_set_irq(struct st_fts5_ts *ts, bool enable)
{
	if (enable == ts->irq_enabled)
		return;

	/*
	 * Callers hold ts->lock, which the IRQ thread also needs. A pending
	 * thread checks powered after acquiring it, so mask without waiting.
	 * Managed IRQ teardown drains the thread before input, buffers and ts
	 * are released.
	 */
	if (enable)
		enable_irq(ts->irq);
	else
		disable_irq_nosync(ts->irq);

	ts->irq_enabled = enable;
}

static void st_fts5_drain_fifo(struct st_fts5_ts *ts)
{
	u8 cmd = FTS5_CMD_READ_EVENT;
	u8 evt[FTS5_EVENT_SIZE];
	int i;

	for (i = 0; i < FTS5_MAX_EVENTS; i++) {
		if (st_fts5_spi_write_read(ts, &cmd, 1, evt, sizeof(evt), true))
			break;
		if (evt[0] == 0x00 || evt[0] == 0xFF)
			break;
	}
}

static int st_fts5_read_sysinfo(struct st_fts5_ts *ts)
{
	static const u8 load_sysinfo_cmd[] = { FTS5_CMD_SYS_CMD, 0x06, 0x01 };
	static const u8 read_sysinfo_cmd[] = { FTS5_CMD_SYSINFO_READ, 0x00, 0x00 };
	u8 sysinfo[32] = { };
	int ret;

	ret = st_fts5_spi_write(ts, load_sysinfo_cmd, sizeof(load_sysinfo_cmd));
	if (ret)
		return ret;

	msleep(20);
	st_fts5_drain_fifo(ts);

	ret = st_fts5_spi_write_read(ts, read_sysinfo_cmd,
				     sizeof(read_sysinfo_cmd),
				     sysinfo, sizeof(sysinfo), true);
	if (ret)
		return ret;

	if (sysinfo[0] != 0xA5 || sysinfo[1] != 0x01) {
		dev_warn(&ts->spi->dev,
			 "unexpected SysInfo header %02x %02x (%*ph)\n",
			 sysinfo[0], sysinfo[1], 16, sysinfo);
		return -EIO;
	}

	dev_info(&ts->spi->dev,
		 "ST FTS5 ready: header=%02x%02x fw=%02x%02x cfg=%02x%02x res=%ux%u\n",
		 sysinfo[0], sysinfo[1], sysinfo[2], sysinfo[3],
		 sysinfo[8], sysinfo[9],
		 ts->prop.max_x, ts->prop.max_y);
	return 0;
}

static int st_fts5_enable_scan(struct st_fts5_ts *ts)
{
	static const u8 scan_off[] = {
		FTS5_CMD_SCAN_MODE, FTS5_SCAN_MODE_ACTIVE, FTS5_SCAN_SETTING_OFF
	};
	static const u8 scan_on[] = {
		FTS5_CMD_SCAN_MODE, FTS5_SCAN_MODE_ACTIVE, FTS5_SCAN_SETTING_ON
	};
	int ret;

	ret = st_fts5_spi_write(ts, scan_off, sizeof(scan_off));
	if (ret)
		return ret;

	msleep(50);
	st_fts5_drain_fifo(ts);

	return st_fts5_spi_write(ts, scan_on, sizeof(scan_on));
}

static int st_fts5_power_up_and_init(struct st_fts5_ts *ts)
{
	static const u8 hw_reset[] = {
		FTS5_CMD_HW_RESET, 0x20, 0x00, 0x00, 0x24, 0x81
	};
	int ret;

	if (ts->powered)
		return 0;

	if (ts->reset_gpio)
		gpiod_set_value_cansleep(ts->reset_gpio, 1);

	ret = regulator_enable(ts->supplies[0].consumer);
	if (ret)
		return ret;
	usleep_range(2000, 3000);

	ret = regulator_enable(ts->supplies[1].consumer);
	if (ret)
		goto err_vdd;
	usleep_range(5000, 7000);

	if (ts->reset_gpio) {
		msleep(12);
		gpiod_set_value_cansleep(ts->reset_gpio, 0);
	} else {
		st_fts5_spi_write(ts, hw_reset, sizeof(hw_reset));
	}
	msleep(65);

	st_fts5_drain_fifo(ts);

	ret = st_fts5_read_sysinfo(ts);
	if (ret) {
		/* Retry once after software reset in case IC needed extra settle time */
		st_fts5_spi_write(ts, hw_reset, sizeof(hw_reset));
		msleep(70);
		st_fts5_drain_fifo(ts);
		ret = st_fts5_read_sysinfo(ts);
		if (ret)
			goto err_power;
	}

	ret = st_fts5_enable_scan(ts);
	if (ret)
		goto err_power;

	ts->powered = true;
	st_fts5_set_irq(ts, true);
	return 0;

err_power:
	if (ts->reset_gpio)
		gpiod_set_value_cansleep(ts->reset_gpio, 1);
	regulator_disable(ts->supplies[1].consumer);
err_vdd:
	regulator_disable(ts->supplies[0].consumer);
	return ret;
}

static void st_fts5_release_all_touches(struct st_fts5_ts *ts)
{
	int i;

	for (i = 0; i < FTS5_MAX_FINGERS; i++) {
		input_mt_slot(ts->input, i);
		input_mt_report_slot_state(ts->input, MT_TOOL_FINGER, false);
	}
	input_mt_sync_frame(ts->input);
	input_sync(ts->input);
}

static void st_fts5_power_down(struct st_fts5_ts *ts)
{
	static const u8 scan_off[] = {
		FTS5_CMD_SCAN_MODE, FTS5_SCAN_MODE_ACTIVE, FTS5_SCAN_SETTING_OFF
	};

	if (!ts->powered)
		return;

	st_fts5_set_irq(ts, false);
	st_fts5_spi_write(ts, scan_off, sizeof(scan_off));
	st_fts5_release_all_touches(ts);

	if (ts->reset_gpio)
		gpiod_set_value_cansleep(ts->reset_gpio, 1);

	regulator_disable(ts->supplies[1].consumer);
	regulator_disable(ts->supplies[0].consumer);
	ts->powered = false;
}

static void st_fts5_process_event(struct st_fts5_ts *ts, const u8 *evt)
{
	u8 ev_id = evt[0] >> 4;
	u8 touch_id = evt[1] >> 4;
	u8 touch_type = evt[1] & 0x0f;
	u16 x, y;

	if (touch_id >= FTS5_MAX_FINGERS)
		return;

	if (ev_id == FTS5_EVT_LEAVE_POINT) {
		input_mt_slot(ts->input, touch_id);
		input_mt_report_slot_state(ts->input, MT_TOOL_FINGER, false);
		return;
	}

	if (ev_id != FTS5_EVT_ENTER_POINT && ev_id != FTS5_EVT_MOTION_POINT)
		return;

	if (touch_type < 1 || touch_type > 5)
		return;

	if (ts->super_res) {
		x = evt[2] | (evt[3] << 8);
		y = evt[4] | (evt[5] << 8);
	} else {
		x = ((evt[3] & 0x0f) << 8) | evt[2];
		y = (evt[4] << 4) | (evt[3] >> 4);
	}

	input_mt_slot(ts->input, touch_id);
	input_mt_report_slot_state(ts->input, MT_TOOL_FINGER, true);
	touchscreen_report_pos(ts->input, &ts->prop, x, y, true);
}

static irqreturn_t st_fts5_irq_thread(int irq, void *dev_id)
{
	struct st_fts5_ts *ts = dev_id;
	u8 cmd = FTS5_CMD_READ_EVENT;
	u8 fifo[FTS5_EVENT_SIZE * FTS5_MAX_EVENTS];
	u8 prev[3] = { };
	int left, total, i, ret;

	mutex_lock(&ts->lock);
	if (!ts->powered) {
		mutex_unlock(&ts->lock);
		return IRQ_HANDLED;
	}

	ret = st_fts5_spi_write_read(ts, &cmd, 1, fifo, FTS5_EVENT_SIZE, true);
	if (ret) {
		dev_err_ratelimited(&ts->spi->dev, "FIFO header read failed: %d\n", ret);
		mutex_unlock(&ts->lock);
		return IRQ_HANDLED;
	}

	left = fifo[7] & 0x1f;
	if (left > FTS5_MAX_EVENTS - 1)
		left = FTS5_MAX_EVENTS - 1;

	if (left > 0) {
		ret = st_fts5_spi_write_read(ts, &cmd, 1,
					     fifo + FTS5_EVENT_SIZE,
					     left * FTS5_EVENT_SIZE, true);
		if (ret) {
			dev_err_ratelimited(&ts->spi->dev,
					    "FIFO tail read failed (%d): %d\n",
					    left, ret);
			mutex_unlock(&ts->lock);
			return IRQ_HANDLED;
		}
	}

	total = 1 + left;
	for (i = 0; i < total; i++) {
		const u8 *e = &fifo[i * FTS5_EVENT_SIZE];

		if (e[0] == 0x00)
			break;
		if (prev[0] == 0x53 && prev[1] == 0x02 && prev[2] == 0x18) {
			memset(prev, 0, sizeof(prev));
			continue;
		}
		st_fts5_process_event(ts, e);
		prev[0] = e[0];
		prev[1] = e[1];
		prev[2] = e[2];
	}

	input_mt_sync_frame(ts->input);
	input_sync(ts->input);
	mutex_unlock(&ts->lock);
	return IRQ_HANDLED;
}

static int st_fts5_panel_prepared(struct drm_panel_follower *follower)
{
	struct st_fts5_ts *ts = container_of(follower, struct st_fts5_ts,
					     panel_follower);
	int ret;

	mutex_lock(&ts->lock);
	ret = st_fts5_power_up_and_init(ts);
	mutex_unlock(&ts->lock);
	return ret;
}

static int st_fts5_panel_unpreparing(struct drm_panel_follower *follower)
{
	struct st_fts5_ts *ts = container_of(follower, struct st_fts5_ts,
					     panel_follower);

	mutex_lock(&ts->lock);
	st_fts5_power_down(ts);
	mutex_unlock(&ts->lock);
	return 0;
}

static const struct drm_panel_follower_funcs st_fts5_panel_follower_funcs = {
	.panel_prepared = st_fts5_panel_prepared,
	.panel_unpreparing = st_fts5_panel_unpreparing,
};

static int st_fts5_suspend(struct device *dev)
{
	struct st_fts5_ts *ts = dev_get_drvdata(dev);

	if (ts->following_panel)
		return 0;

	mutex_lock(&ts->lock);
	st_fts5_power_down(ts);
	mutex_unlock(&ts->lock);
	return 0;
}

static int st_fts5_resume(struct device *dev)
{
	struct st_fts5_ts *ts = dev_get_drvdata(dev);
	int ret;

	if (ts->following_panel)
		return 0;

	mutex_lock(&ts->lock);
	ret = st_fts5_power_up_and_init(ts);
	mutex_unlock(&ts->lock);
	return ret;
}

static DEFINE_SIMPLE_DEV_PM_OPS(st_fts5_pm_ops, st_fts5_suspend, st_fts5_resume);

static void st_fts5_power_down_action(void *data)
{
	struct st_fts5_ts *ts = data;

	mutex_lock(&ts->lock);
	st_fts5_power_down(ts);
	mutex_unlock(&ts->lock);
}

static int st_fts5_spi_probe(struct spi_device *spi)
{
	struct st_fts5_ts *ts;
	int ret;

	if (!spi->irq)
		return dev_err_probe(&spi->dev, -EINVAL, "missing IRQ\n");

	spi->mode = SPI_MODE_0;
	spi->bits_per_word = 8;
	if (!spi->max_speed_hz || spi->max_speed_hz > FTS5_SPI_MAX_HZ)
		spi->max_speed_hz = FTS5_SPI_MAX_HZ;
	ret = spi_setup(spi);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "spi_setup failed\n");

	ts = devm_kzalloc(&spi->dev, sizeof(*ts), GFP_KERNEL);
	if (!ts)
		return -ENOMEM;

	ts->spi = spi;
	ts->irq = spi->irq;
	ts->super_res = true;
	mutex_init(&ts->lock);
	spi_set_drvdata(spi, ts);

	ts->tx_buf = devm_kzalloc(&spi->dev, FTS5_BUF_SIZE, GFP_KERNEL);
	ts->rx_buf = devm_kzalloc(&spi->dev, FTS5_BUF_SIZE, GFP_KERNEL);
	if (!ts->tx_buf || !ts->rx_buf)
		return -ENOMEM;

	ts->supplies[0].supply = "vdd";
	ts->supplies[1].supply = "avdd";
	ret = devm_regulator_bulk_get(&spi->dev, ARRAY_SIZE(ts->supplies),
				      ts->supplies);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "failed to get regulators\n");

	ts->reset_gpio = devm_gpiod_get_optional(&spi->dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(ts->reset_gpio))
		return dev_err_probe(&spi->dev, PTR_ERR(ts->reset_gpio),
				     "failed to get reset GPIO\n");

	ts->input = devm_input_allocate_device(&spi->dev);
	if (!ts->input)
		return -ENOMEM;

	ts->input->name = "STMicroelectronics FTS5 Touchscreen";
	ts->input->id.bustype = BUS_SPI;
	ts->input->dev.parent = &spi->dev;

	input_set_abs_params(ts->input, ABS_MT_POSITION_X, 0, 10800, 0, 0);
	input_set_abs_params(ts->input, ABS_MT_POSITION_Y, 0, 24000, 0, 0);
	touchscreen_parse_properties(ts->input, true, &ts->prop);

	ret = input_mt_init_slots(ts->input, FTS5_MAX_FINGERS,
				  INPUT_MT_DIRECT | INPUT_MT_DROP_UNUSED);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "input_mt_init_slots failed\n");

	ret = input_register_device(ts->input);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "input_register_device failed\n");

	ret = devm_request_threaded_irq(&spi->dev, spi->irq, NULL,
					st_fts5_irq_thread,
					IRQF_ONESHOT | IRQF_NO_AUTOEN,
					dev_name(&spi->dev), ts);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "request_threaded_irq failed\n");

	if (drm_is_panel_follower(&spi->dev)) {
		ts->following_panel = true;
		ts->panel_follower.funcs = &st_fts5_panel_follower_funcs;
		ret = devm_drm_panel_add_follower(&spi->dev, &ts->panel_follower);
		if (ret)
			return dev_err_probe(&spi->dev, ret,
					     "failed to register panel follower\n");
		return 0;
	}

	mutex_lock(&ts->lock);
	ret = st_fts5_power_up_and_init(ts);
	mutex_unlock(&ts->lock);
	if (ret)
		return dev_err_probe(&spi->dev, ret, "FTS5 init failed\n");

	return devm_add_action_or_reset(&spi->dev, st_fts5_power_down_action, ts);
}

static const struct of_device_id st_fts5_of_match[] = {
	{ .compatible = "xiaomi,psyche-st-fts5-spi" },
	{ .compatible = "st,fts5-spi" },
	{ }
};
MODULE_DEVICE_TABLE(of, st_fts5_of_match);

static const struct spi_device_id st_fts5_spi_id[] = {
	{ "psyche-st-fts5-spi" },
	{ "fts5-spi" },
	{ }
};
MODULE_DEVICE_TABLE(spi, st_fts5_spi_id);

static struct spi_driver st_fts5_spi_driver = {
	.driver = {
		.name = "st-fts5-spi",
		.of_match_table = st_fts5_of_match,
		.pm = pm_sleep_ptr(&st_fts5_pm_ops),
	},
	.id_table = st_fts5_spi_id,
	.probe = st_fts5_spi_probe,
};
module_spi_driver(st_fts5_spi_driver);

MODULE_DESCRIPTION("STMicroelectronics FTS5 SPI Touchscreen Driver for Xiaomi 12X");
MODULE_LICENSE("GPL");
