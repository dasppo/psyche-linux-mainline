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
#include <linux/module.h>
#include <linux/of.h>
#include <linux/regulator/consumer.h>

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
	/* Keep the panel dark until DSC is configured and the bridge is enabled. */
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
	u8 pwr = 0;
	int attempt, ret;

	ret = regulator_bulk_enable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
	if (ret < 0)
		return ret;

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
	dev_info(dev, "prepared %dHz 8-bpc DSC (PWR=%02x)\n", vrefresh, pwr);
	return 0;

err_disable:
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
	return ret;
}

static int csot_l3a_enable(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };
	u8 expected = MIPI_DSI_DCS_POWER_MODE_SLEEP | MIPI_DSI_DCS_POWER_MODE_DISPLAY;
	u8 pwr;
	int ret;

	if (!panel->prepared)
		return -EIO;

	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	mipi_dsi_dcs_set_display_on_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 50);
	ret = dsi_ctx.accum_err;
	if (ret < 0)
		goto err_display_off;

	ret = csot_l3a_read_pwr(ctx, &pwr);
	if (ret < 0)
		goto err_display_off;

	if ((pwr & expected) != expected) {
		dev_err(&ctx->dsi->dev, "panel failed to enable (PWR=%02x)\n", pwr);
		ret = -EIO;
		goto err_display_off;
	}

	/* drm_panel_enable() restores the requested backlight after this returns. */
	return 0;

err_display_off:
	mipi_dsi_dcs_set_display_off(ctx->dsi);
	return ret;
}

static int csot_l3a_disable(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	ctx->dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;

	mipi_dsi_dcs_set_display_off_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 20);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);

	return dsi_ctx.accum_err;
}

static int csot_l3a_unprepare(struct drm_panel *panel)
{
	struct csot_l3a_panel *ctx = to_csot_l3a(panel);

	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(csot_l3a_supplies), ctx->supplies);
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
	u16 brightness = backlight_get_brightness(bl);
	int ret;

	dsi->mode_flags &= ~MIPI_DSI_MODE_LPM;
	ret = mipi_dsi_dcs_set_display_brightness_large(dsi, brightness);
	if (ret < 0)
		dev_err(&dsi->dev, "Failed to set brightness %u: %d\n", brightness, ret);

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

	ret = mipi_dsi_detach(dsi);
	if (ret < 0)
		dev_err(&dsi->dev, "Failed to detach from DSI host: %d\n", ret);

	drm_panel_remove(&ctx->panel);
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
