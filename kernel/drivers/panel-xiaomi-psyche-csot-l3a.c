// SPDX-License-Identifier: GPL-2.0-only
/*
 * Xiaomi 12X (psyche) CSOT 6.28" 1080x2400 60/90/120Hz AMOLED DSC Panel
 * Target stock panel: qcom,mdss_dsi_l3a_mp_42_02_0a_dsc_cmd
 *
 * Board-specific DCS initialization sequence and timings.
 * Mainline DPU DSC uses 8-bpc (0x89 in CSOT 0x91 + 8-bpc VESA PPS) to avoid
 * upstream QCOM DPU 10-bit slice-boundary artifacts.
 */

#include <linux/backlight.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/jiffies.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/regulator/consumer.h>
#include <linux/spinlock.h>
#include <linux/workqueue.h>

#include <video/mipi_display.h>

#include <drm/display/drm_dsc.h>
#include <drm/display/drm_dsc_helper.h>
#include <drm/drm_atomic_state_helper.h>
#include <drm/drm_connector.h>
#include <drm/drm_crtc.h>
#include <drm/drm_mipi_dsi.h>
#include <drm/drm_modes.h>
#include <drm/drm_panel.h>
#include <drm/drm_probe_helper.h>

struct csot_l3a_panel {
	struct drm_panel panel;
	struct mipi_dsi_device *dsi;
	struct drm_connector *connector;
	struct drm_dsc_config dsc;
	struct gpio_desc *reset_gpio;
	struct regulator_bulk_data *supplies;
	struct mutex lifecycle_lock;
	struct mutex lock;
	spinlock_t frame_lock;
	struct delayed_work backlight_work;
	struct mipi_dsi_frame_transfer frame;
	u64 enable_epoch;
	u64 checked_sequence;
	u64 frame_error_sequence;
	unsigned long enable_deadline;
	unsigned long settle_deadline;
	unsigned long next_restore;
	unsigned int restore_attempts;
	bool powered;
	/* The frame lock protects notifications, retry state and readiness. */
	bool frame_active;
	bool frame_registered;
	bool backlight_ready;
};

static const struct regulator_bulk_data csot_l3a_supplies[] = {
	{ .supply = "vddio" }, /* pm8150_l14: 1.80V */
	{ .supply = "dvdd" },  /* pm8150l_l2: 1.20V */
	{ .supply = "vci" },   /* pm8150l_l11: 3.00V */
};

static inline struct csot_l3a_panel *to_csot_l3a(struct drm_panel *panel)
{
	return container_of(panel, struct csot_l3a_panel, panel);
}

static void csot_l3a_reset(struct csot_l3a_panel *ctx)
{
	/* Assert active-low reset long enough for clean ABL splash handoff */
	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(10000, 12000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	msleep(40);
}

static int csot_l3a_get_vrefresh(struct csot_l3a_panel *ctx)
{
	struct drm_connector *conn = ctx->connector;
	const struct drm_display_mode *mode;

	if (conn && conn->state && conn->state->crtc && conn->state->crtc->state) {
		mode = &conn->state->crtc->state->adjusted_mode;
		if (mode->clock)
			return drm_mode_vrefresh(mode);
	}
	return 60;
}

static int csot_l3a_apply_rate_cmds(struct mipi_dsi_multi_context *dsi_ctx, int vrefresh)
{
	if (vrefresh >= 110) {
		/* Stock timing@2 (120Hz) */
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x2f, 0x02);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x00);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x6f, 0x09);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xc0, 0x20);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x02);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xcc, 0x30);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xce, 0x01);
		mipi_dsi_msleep(dsi_ctx, 10);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xcc, 0x00);
	} else if (vrefresh >= 80) {
		/* Stock timing@1 (90Hz) */
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x2f, 0x03);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x00);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x6f, 0x0a);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xc0, 0x01);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x02);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xcc, 0x30);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xce, 0x01);
		mipi_dsi_msleep(dsi_ctx, 10);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0xcc, 0x00);
	} else {
		/* Stock timing@0 (60Hz) */
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x2f, 0x01);
		mipi_dsi_dcs_write_seq_multi(dsi_ctx, 0x26, 0x01);
	}

	return dsi_ctx->accum_err;
}

static int csot_l3a_on(struct csot_l3a_panel *ctx, int vrefresh)
{
	struct mipi_dsi_device *dsi = ctx->dsi;
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = dsi };

	dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;

	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x6f, 0x05);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xbe, 0x8a);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x3b, 0x00, 0x14, 0x00, 0x1c);

	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x90, 0x01);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x91,
				     0x89, 0x28, 0x00, 0x0c, 0xc2, 0x00, 0x03, 0x1c,
				     0x01, 0x7e, 0x00, 0x0f, 0x08, 0xbb, 0x04, 0x3d,
				     0x10, 0xf0);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x03, 0x01);
	/* Keep the panel dark until a complete frame has reached it. */
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x51, 0x00, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, MIPI_DCS_WRITE_CONTROL_DISPLAY, 0x20);
	mipi_dsi_dcs_set_tear_on_multi(&dsi_ctx, MIPI_DSI_DCS_TEAR_MODE_VBLANK);
	mipi_dsi_dcs_set_column_address_multi(&dsi_ctx, 0x0000, 1080 - 1);
	mipi_dsi_dcs_set_page_address_multi(&dsi_ctx, 0x0000, 2400 - 1);

	csot_l3a_apply_rate_cmds(&dsi_ctx, vrefresh);

	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x01);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xc3, 0x9b, 0x01, 0x94, 0xd0, 0x22, 0x02, 0x00);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x07);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xc0, 0x05, 0x02);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xf0, 0x55, 0xaa, 0x52, 0x08, 0x01);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xce, 0x0c);

	mipi_dsi_dcs_exit_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);

	return dsi_ctx.accum_err;
}

static int csot_l3a_read_pwr(struct csot_l3a_panel *ctx, u8 *pwr)
{
	unsigned long saved_flags = ctx->dsi->mode_flags;
	int ret;

	*pwr = 0;
	ctx->dsi->mode_flags |= MIPI_DSI_MODE_LPM;
	ret = mipi_dsi_dcs_get_power_mode(ctx->dsi, pwr);
	ctx->dsi->mode_flags = saved_flags;
	return ret;
}

static int csot_l3a_prepare(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	struct device *dev = &ctx->dsi->dev;
	struct drm_dsc_picture_parameter_set pps;
	int vrefresh = csot_l3a_get_vrefresh(ctx);
	unsigned long flags;
	u8 pwr = 0;
	int attempt, ret;

	mutex_lock(&ctx->lifecycle_lock);
	mutex_lock(&ctx->lock);
	ctx->powered = false;
	spin_lock_irqsave(&ctx->frame_lock, flags);
	ctx->backlight_ready = false;
	spin_unlock_irqrestore(&ctx->frame_lock, flags);
	mutex_unlock(&ctx->lock);

	ret = regulator_bulk_enable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
	if (ret < 0)
		goto out;

	for (attempt = 0; attempt < 2; attempt++) {
		csot_l3a_reset(ctx);
		ret = csot_l3a_on(ctx, vrefresh);
		if (ret < 0)
			goto err_disable;

		ret = csot_l3a_read_pwr(ctx, &pwr);
		/* DISPLAY_ON is deliberately deferred to enable(). */
		if (!ret && (pwr & MIPI_DSI_DCS_POWER_MODE_SLEEP))
			break;
		dev_warn(dev, "wake attempt %d failed (%d, PWR=%02x)\n",
			 attempt + 1, ret, pwr);
	}

	if (ret < 0 || !(pwr & MIPI_DSI_DCS_POWER_MODE_SLEEP)) {
		dev_err(dev, "panel failed to wake after retries (PWR=%02x)\n", pwr);
		if (!ret)
			ret = -EIO;
		goto err_disable;
	}

	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	drm_dsc_pps_payload_pack(&pps, &ctx->dsc);
	ret = mipi_dsi_picture_parameter_set(ctx->dsi, &pps);
	if (ret < 0) {
		dev_err(dev, "Failed to transmit PPS: %d\n", ret);
		goto err_disable;
	}

	ret = mipi_dsi_compression_mode(ctx->dsi, true);
	if (ret < 0) {
		dev_err(dev, "Failed to enable compression mode: %d\n", ret);
		goto err_disable;
	}

	msleep(28);
	mutex_lock(&ctx->lock);
	ctx->powered = true;
	mutex_unlock(&ctx->lock);
	dev_info(dev, "prepared %dHz 8-bpc DSC (PWR=%02x)\n", vrefresh, pwr);
	ret = 0;
	goto out;

err_disable:
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
out:
	mutex_unlock(&ctx->lifecycle_lock);
	return ret;
}

/* Called with frame_lock held; no DSI commands run in notification context. */
static void csot_l3a_queue_backlight_locked(struct csot_l3a_panel *ctx)
{
	unsigned long delay = 0;

	if (!ctx->frame_active || ctx->backlight_ready ||
	    !ctx->frame.sequence || ctx->frame.status)
		return;

	/* After the bounded retry window, only a new successful frame may retry. */
	if ((ctx->restore_attempts >= 3 ||
	     time_after_eq(jiffies, ctx->enable_deadline)) &&
	    ctx->frame.sequence <= ctx->checked_sequence)
		return;

	if (time_before(jiffies, ctx->settle_deadline))
		delay = ctx->settle_deadline - jiffies;
	if (time_before(jiffies, ctx->next_restore) &&
	    time_before(jiffies + delay, ctx->next_restore))
		delay = ctx->next_restore - jiffies;

	/* Do not postpone the settling timer on every frame of an active stream. */
	schedule_delayed_work(&ctx->backlight_work, delay);
}

static void csot_l3a_frame_transfer(void *data,
				  const struct mipi_dsi_frame_transfer *event)
{
	struct csot_l3a_panel *ctx = data;
	unsigned long flags;

	spin_lock_irqsave(&ctx->frame_lock, flags);
	if (!ctx->frame_active || event->epoch != ctx->enable_epoch ||
	    !event->sequence || event->sequence <= ctx->frame.sequence)
		goto out;

	if (event->status) {
		ctx->frame_error_sequence = event->sequence;
	} else if (!ctx->frame.sequence || ctx->frame.status) {
		/* This is panel settling after proven transfer, not proof of transfer. */
		ctx->settle_deadline = jiffies + msecs_to_jiffies(50);
	}
	ctx->frame = *event;
	csot_l3a_queue_backlight_locked(ctx);
out:
	spin_unlock_irqrestore(&ctx->frame_lock, flags);
}

static void csot_l3a_backlight_work(struct work_struct *work)
{
	struct csot_l3a_panel *ctx = container_of(to_delayed_work(work),
						struct csot_l3a_panel, backlight_work);
	u8 expected = MIPI_DSI_DCS_POWER_MODE_SLEEP | MIPI_DSI_DCS_POWER_MODE_DISPLAY;
	unsigned long flags;
	u64 epoch, error_sequence;
	bool ready = false;
	u8 pwr = 0;
	int ret;

	/* Lock order is panel mutex, then frame spinlock. */
	mutex_lock(&ctx->lock);
	spin_lock_irqsave(&ctx->frame_lock, flags);
	if (!ctx->powered || !ctx->frame_active || ctx->backlight_ready ||
	    !ctx->frame.sequence || ctx->frame.status)
		goto unlock;
	if (time_before(jiffies, ctx->settle_deadline) ||
	    time_before(jiffies, ctx->next_restore)) {
		csot_l3a_queue_backlight_locked(ctx);
		goto unlock;
	}
	if ((ctx->restore_attempts >= 3 ||
	     time_after_eq(jiffies, ctx->enable_deadline)) &&
	    ctx->frame.sequence <= ctx->checked_sequence)
		goto unlock;

	epoch = ctx->enable_epoch;
	error_sequence = ctx->frame_error_sequence;
	ctx->checked_sequence = ctx->frame.sequence;
	if (ctx->restore_attempts < 3)
		ctx->restore_attempts++;
	ctx->next_restore = jiffies + msecs_to_jiffies(250);
	spin_unlock_irqrestore(&ctx->frame_lock, flags);

	ret = csot_l3a_read_pwr(ctx, &pwr);
	spin_lock_irqsave(&ctx->frame_lock, flags);
	if (ctx->frame_active && ctx->enable_epoch == epoch &&
	    ctx->frame_error_sequence == error_sequence && !ctx->frame.status &&
	    time_after_eq(jiffies, ctx->settle_deadline) &&
	    !ret && (pwr & expected) == expected) {
		ctx->backlight_ready = true;
		ready = true;
	} else {
		/* Preserve DISPLAY_ON/TE so a later normal transfer can recover. */
		csot_l3a_queue_backlight_locked(ctx);
	}
	spin_unlock_irqrestore(&ctx->frame_lock, flags);
	mutex_unlock(&ctx->lock);

	if (ready) {
		/* The core applies the current request and its current blanking state. */
		ret = backlight_update_status(ctx->panel.backlight);
		if (ret < 0)
			dev_err_ratelimited(&ctx->dsi->dev,
					    "failed to restore backlight: %d\n", ret);
	} else if (ret < 0 || (pwr & expected) != expected) {
		dev_warn_ratelimited(&ctx->dsi->dev,
				     "panel not ready (%d, PWR=%02x); keeping brightness zero\n",
				     ret, pwr);
	}
	return;

unlock:
	spin_unlock_irqrestore(&ctx->frame_lock, flags);
	mutex_unlock(&ctx->lock);
}

/* lifecycle_lock serializes enable, cancellation and teardown. */
static void csot_l3a_cancel_backlight(struct csot_l3a_panel *ctx)
{
	unsigned long flags;
	u64 epoch;
	bool active;

	spin_lock_irqsave(&ctx->frame_lock, flags);
	epoch = ctx->enable_epoch;
	active = ctx->frame_registered;
	ctx->frame_active = false;
	ctx->frame_registered = false;
	ctx->backlight_ready = false;
	spin_unlock_irqrestore(&ctx->frame_lock, flags);

	/* Drain the producer before work; neither panel nor frame lock is held. */
	if (active)
		mipi_dsi_unregister_frame_transfer(ctx->dsi, epoch);
	cancel_delayed_work_sync(&ctx->backlight_work);
}

static int csot_l3a_enable(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	unsigned long flags;
	u64 epoch;
	int ret;

	mutex_lock(&ctx->lifecycle_lock);
	if (!panel->prepared) {
		ret = -EIO;
		goto out;
	}
	csot_l3a_cancel_backlight(ctx);

	spin_lock_irqsave(&ctx->frame_lock, flags);
	epoch = ++ctx->enable_epoch;
	if (!epoch)
		epoch = ++ctx->enable_epoch;
	ctx->frame = (struct mipi_dsi_frame_transfer) {
		.epoch = epoch,
		.status = -EINPROGRESS,
	};
	ctx->frame_error_sequence = 0;
	ctx->checked_sequence = 0;
	ctx->restore_attempts = 0;
	ctx->enable_deadline = jiffies + msecs_to_jiffies(1000);
	ctx->settle_deadline = jiffies;
	ctx->next_restore = jiffies;
	ctx->frame_active = true;
	spin_unlock_irqrestore(&ctx->frame_lock, flags);

	/* Subscribe before DISPLAY_ON; only a later normal kickoff can qualify. */
	ret = mipi_dsi_register_frame_transfer(ctx->dsi, csot_l3a_frame_transfer,
					     ctx, epoch);
	if (ret)
		goto cancel;

	spin_lock_irqsave(&ctx->frame_lock, flags);
	ctx->frame_registered = true;
	spin_unlock_irqrestore(&ctx->frame_lock, flags);

	mutex_lock(&ctx->lock);
	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	ret = mipi_dsi_dcs_set_display_brightness_large(ctx->dsi, 0);
	if (ret >= 0)
		ret = mipi_dsi_dcs_set_display_on(ctx->dsi);
	if (ret < 0)
		mipi_dsi_dcs_set_display_off(ctx->dsi);
	mutex_unlock(&ctx->lock);
	if (ret < 0)
		goto cancel;

	/* Never wait here: MSM starts the transfer after panel enable returns. */
	ret = 0;
	goto out;
cancel:
	csot_l3a_cancel_backlight(ctx);
out:
	mutex_unlock(&ctx->lifecycle_lock);
	return ret;
}

static int csot_l3a_disable(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	mutex_lock(&ctx->lifecycle_lock);
	csot_l3a_cancel_backlight(ctx);
	mutex_lock(&ctx->lock);
	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;

	mipi_dsi_dcs_set_display_off_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 20);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);
	mutex_unlock(&ctx->lock);
	mutex_unlock(&ctx->lifecycle_lock);

	return dsi_ctx.accum_err;
}

static int csot_l3a_unprepare(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);

	mutex_lock(&ctx->lifecycle_lock);
	csot_l3a_cancel_backlight(ctx);
	mutex_lock(&ctx->lock);
	ctx->powered = false;
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
	mutex_unlock(&ctx->lock);
	mutex_unlock(&ctx->lifecycle_lock);
	return 0;
}

static const struct drm_display_mode csot_l3a_modes[] = {
	{
		/* 60Hz (stock timing@0; preferred safe default) */
		.clock = (1080 + 260 + 125 + 260) * (2400 + 260 + 121 + 260) * 60 / 1000,
		.hdisplay = 1080,
		.hsync_start = 1080 + 260,
		.hsync_end = 1080 + 260 + 125,
		.htotal = 1080 + 260 + 125 + 260,
		.vdisplay = 2400,
		.vsync_start = 2400 + 260,
		.vsync_end = 2400 + 260 + 121,
		.vtotal = 2400 + 260 + 121 + 260,
		.width_mm = 65,
		.height_mm = 145,
		.type = DRM_MODE_TYPE_DRIVER | DRM_MODE_TYPE_PREFERRED,
	},
	{
		/* 90Hz (stock timing@1) */
		.clock = (1080 + 120 + 100 + 120) * (2400 + 200 + 110 + 200) * 90 / 1000,
		.hdisplay = 1080,
		.hsync_start = 1080 + 120,
		.hsync_end = 1080 + 120 + 100,
		.htotal = 1080 + 120 + 100 + 120,
		.vdisplay = 2400,
		.vsync_start = 2400 + 200,
		.vsync_end = 2400 + 200 + 110,
		.vtotal = 2400 + 200 + 110 + 200,
		.width_mm = 65,
		.height_mm = 145,
		.type = DRM_MODE_TYPE_DRIVER,
	},
	{
		/* 120Hz (stock timing@2) */
		.clock = (1080 + 70 + 76 + 72) * (2400 + 82 + 80 + 82) * 120 / 1000,
		.hdisplay = 1080,
		.hsync_start = 1080 + 70,
		.hsync_end = 1080 + 70 + 76,
		.htotal = 1080 + 70 + 76 + 72,
		.vdisplay = 2400,
		.vsync_start = 2400 + 82,
		.vsync_end = 2400 + 82 + 80,
		.vtotal = 2400 + 82 + 80 + 82,
		.width_mm = 65,
		.height_mm = 145,
		.type = DRM_MODE_TYPE_DRIVER,
	},
};

static int csot_l3a_get_modes(struct drm_panel *panel,
			      struct drm_connector *connector)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	int count = 0;

	ctx->connector = connector;

	for (unsigned int i = 0; i < ARRAY_SIZE(csot_l3a_modes); i++) {
		struct drm_display_mode *m = drm_mode_duplicate(connector->dev,
								&csot_l3a_modes[i]);
		if (!m)
			return -ENOMEM;
		drm_mode_set_name(m);
		drm_mode_probed_add(connector, m);
		count++;
	}

	return count;
}

static const struct drm_panel_funcs csot_l3a_panel_funcs = {
	.prepare = csot_l3a_prepare,
	.enable = csot_l3a_enable,
	.disable = csot_l3a_disable,
	.unprepare = csot_l3a_unprepare,
	.get_modes = csot_l3a_get_modes,
};

static int csot_l3a_bl_update_status(struct backlight_device *bl)
{
	struct mipi_dsi_device *dsi = bl_get_data(bl);
	struct csot_l3a_panel *ctx = mipi_dsi_get_drvdata(dsi);
	u16 brightness = backlight_get_brightness(bl);
	unsigned long flags;
	bool ready;
	int ret = 0;

	mutex_lock(&ctx->lock);
	if (!ctx->powered)
		goto out;
	spin_lock_irqsave(&ctx->frame_lock, flags);
	ready = ctx->frame_active && ctx->backlight_ready;
	spin_unlock_irqrestore(&ctx->frame_lock, flags);
	if (!ready)
		brightness = 0;

	dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	ret = mipi_dsi_dcs_set_display_brightness_large(dsi, brightness);
	if (ret < 0) {
		dev_err_ratelimited(&dsi->dev, "Failed to set brightness %u: %d\n",
				    brightness, ret);
		if (ready) {
			spin_lock_irqsave(&ctx->frame_lock, flags);
			ctx->backlight_ready = false;
			csot_l3a_queue_backlight_locked(ctx);
			spin_unlock_irqrestore(&ctx->frame_lock, flags);
			/* A failed restore may have partially reached the panel. */
			mipi_dsi_dcs_set_display_brightness_large(dsi, 0);
		}
	}
out:
	mutex_unlock(&ctx->lock);
	return ret;
}

static const struct backlight_ops csot_l3a_bl_ops = {
	.update_status = csot_l3a_bl_update_status,
};

static struct backlight_device *
csot_l3a_create_backlight(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	const struct backlight_properties props = {
		.type = BACKLIGHT_RAW,
		.brightness = 2048,
		.max_brightness = 4095,
	};

	return devm_backlight_device_register(dev, dev_name(dev), dev, dsi,
					      &csot_l3a_bl_ops, &props);
}

static int csot_l3a_probe(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	struct csot_l3a_panel *ctx;
	int ret;

	ctx = devm_drm_panel_alloc(dev, struct csot_l3a_panel, panel,
				   &csot_l3a_panel_funcs,
				   DRM_MODE_CONNECTOR_DSI);
	if (IS_ERR(ctx))
		return PTR_ERR(ctx);

	ret = devm_regulator_bulk_get_const(dev,
					    ARRAY_SIZE(csot_l3a_supplies),
					    csot_l3a_supplies,
					    &ctx->supplies);
	if (ret < 0)
		return dev_err_probe(dev, ret, "Failed to get regulators\n");

	ctx->reset_gpio = devm_gpiod_get(dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(ctx->reset_gpio))
		return dev_err_probe(dev, PTR_ERR(ctx->reset_gpio),
				     "Failed to get reset-gpios\n");

	ctx->dsi = dsi;
	mutex_init(&ctx->lifecycle_lock);
	mutex_init(&ctx->lock);
	spin_lock_init(&ctx->frame_lock);
	INIT_DELAYED_WORK(&ctx->backlight_work, csot_l3a_backlight_work);
	mipi_dsi_set_drvdata(dsi, ctx);

	dsi->lanes = 4;
	dsi->format = MIPI_DSI_FMT_RGB888;
	dsi->mode_flags = MIPI_DSI_CLOCK_NON_CONTINUOUS;

	ctx->panel.prepare_prev_first = true;
	ctx->panel.backlight = csot_l3a_create_backlight(dsi);
	if (IS_ERR(ctx->panel.backlight))
		return dev_err_probe(dev, PTR_ERR(ctx->panel.backlight),
				     "Failed to create backlight\n");

	drm_panel_add(&ctx->panel);

	dsi->dsc = &ctx->dsc;
	ctx->dsc.dsc_version_major = 1;
	ctx->dsc.dsc_version_minor = 1;
	ctx->dsc.slice_height = 12;
	ctx->dsc.slice_width = 1080;
	ctx->dsc.slice_count = 1;
	ctx->dsc.bits_per_component = 8;
	ctx->dsc.bits_per_pixel = 8 << 4;
	ctx->dsc.block_pred_enable = true;

	ret = mipi_dsi_attach(dsi);
	if (ret < 0) {
		drm_panel_remove(&ctx->panel);
		return dev_err_probe(dev, ret, "Failed to attach to DSI host\n");
	}

	return 0;
}

static void csot_l3a_remove(struct mipi_dsi_device *dsi)
{
	struct csot_l3a_panel *ctx = mipi_dsi_get_drvdata(dsi);
	int ret;

	mutex_lock(&ctx->lifecycle_lock);
	csot_l3a_cancel_backlight(ctx);
	ret = mipi_dsi_detach(dsi);
	if (ret < 0)
		dev_err(&dsi->dev, "Failed to detach from DSI host: %d\n", ret);

	drm_panel_remove(&ctx->panel);
	mutex_unlock(&ctx->lifecycle_lock);
}

static const struct of_device_id csot_l3a_of_match[] = {
	{ .compatible = "xiaomi,psyche-csot-l3a-dsc" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, csot_l3a_of_match);

static struct mipi_dsi_driver csot_l3a_driver = {
	.probe = csot_l3a_probe,
	.remove = csot_l3a_remove,
	.driver = {
		.name = "panel-xiaomi-psyche-csot-l3a",
		.of_match_table = csot_l3a_of_match,
	},
};
module_mipi_dsi_driver(csot_l3a_driver);

MODULE_DESCRIPTION("DRM driver for Xiaomi 12X (psyche) CSOT 60/90/120Hz DSC AMOLED panel");
MODULE_LICENSE("GPL");
