// SPDX-License-Identifier: GPL-2.0-only
/*
 * Samsung S5K5E9YX04 5MP Macro Camera Sensor Driver
 * Xiaomi 12X (psyche / SM8250).
 */
#include <linux/unaligned.h>
#include <linux/clk.h>
#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/module.h>
#include <linux/pm_runtime.h>
#include <linux/regulator/consumer.h>

#include <media/v4l2-ctrls.h>
#include <media/v4l2-fwnode.h>
#include <media/v4l2-subdev.h>

#define DRV_NAME "s5k5e9"
#define SENSOR_REG_MODE_SELECT	0x0100
#define SENSOR_MODE_STANDBY	0x00
#define SENSOR_MODE_STREAMING	0x01

#define SENSOR_REG_ID		0x0000
#define SENSOR_ID		0x559b

#define SENSOR_REG_EXP		0x0202
#define SENSOR_EXP_MIN		4
#define SENSOR_EXP_DEFAULT	0x0300

#define SENSOR_REG_AGAIN	0x0204
#define SENSOR_AGAIN_MIN	32
#define SENSOR_AGAIN_MAX	512
#define SENSOR_AGAIN_DEFAULT	32

#define SENSOR_INCLK_RATE	19200000
#define SENSOR_LINK_FREQ	438000000ULL
#define SENSOR_NUM_LANES	2

struct s5k5e9_reg {
	u16 address;
	u8 val;
};

struct s5k5e9_mode {
	u32 width;
	u32 height;
	u32 code;
	u32 hblank;
	u32 vblank;
	u64 pclk;
	u32 num_regs;
	const struct s5k5e9_reg *regs;
};

static const char * const s5k5e9_supply_names[] = {
	"dovdd", "avdd", "dvdd", "vaf"
};

struct s5k5e9 {
	struct device *dev;
	struct v4l2_subdev sd;
	struct media_pad pad;
	struct gpio_desc *reset_gpio;
	struct clk *inclk;
	struct regulator_bulk_data supplies[ARRAY_SIZE(s5k5e9_supply_names)];
	struct v4l2_ctrl_handler ctrl_handler;
	struct v4l2_ctrl *exp_ctrl;
	struct v4l2_ctrl *again_ctrl;
	struct v4l2_ctrl *vblank_ctrl;
	struct v4l2_ctrl *hblank_ctrl;
	struct v4l2_ctrl *pclk_ctrl;
	struct v4l2_ctrl *link_freq_ctrl;
	const struct s5k5e9_mode *cur_mode;
	struct mutex mutex;
};

static const s64 link_freq[] = { SENSOR_LINK_FREQ };

static const struct s5k5e9_reg s5k5e9_init_regs[] = {
	{ 0x0100, 0x00 },
	{ 0x3b45, 0x01 },
	{ 0x0b05, 0x01 },
	{ 0x392f, 0x01 },
	{ 0x3930, 0x00 },
	{ 0x3924, 0x7f },
	{ 0x3925, 0xfd },
	{ 0x3c08, 0xff },
	{ 0x3c09, 0xff },
	{ 0x3c31, 0xff },
	{ 0x3c32, 0xff },
	{ 0x3290, 0x10 },
	{ 0x3200, 0x01 },
	{ 0x3074, 0x06 },
	{ 0x3075, 0x2f },
	{ 0x308a, 0x20 },
	{ 0x308b, 0x08 },
	{ 0x308c, 0x0b },
	{ 0x3081, 0x07 },
	{ 0x307b, 0x85 },
	{ 0x307a, 0x0a },
	{ 0x3079, 0x0a },
	{ 0x306e, 0x71 },
	{ 0x306f, 0x28 },
	{ 0x301f, 0x20 },
	{ 0x3012, 0x4e },
	{ 0x306b, 0x9a },
	{ 0x3091, 0x16 },
	{ 0x30c4, 0x06 },
	{ 0x306a, 0x79 },
	{ 0x30b0, 0xff },
	{ 0x306d, 0x08 },
	{ 0x3084, 0x16 },
	{ 0x3070, 0x0f },
	{ 0x30c2, 0x05 },
	{ 0x3069, 0x87 },
	{ 0x3c0f, 0x00 },
	{ 0x3083, 0x14 },
	{ 0x3080, 0x08 },
	{ 0x3c34, 0xea },
	{ 0x3c35, 0x5c },
};

static const struct s5k5e9_reg s5k5e9_2592x1944_regs[] = {
	{ 0x0100, 0x00 },
	{ 0x0136, 0x13 },
	{ 0x0137, 0x33 },
	{ 0x0305, 0x03 },
	{ 0x0306, 0x00 },
	{ 0x0307, 0x59 },
	{ 0x030d, 0x03 },
	{ 0x030e, 0x00 },
	{ 0x030f, 0x89 },
	{ 0x3c1f, 0x00 },
	{ 0x3c17, 0x00 },
	{ 0x0112, 0x0a },
	{ 0x0113, 0x0a },
	{ 0x0114, 0x01 },
	{ 0x0820, 0x03 },
	{ 0x0821, 0x6c },
	{ 0x0822, 0x00 },
	{ 0x0823, 0x00 },
	{ 0x3929, 0x0f },
	{ 0x3941, 0x0b },
	{ 0x3942, 0x41 },
	{ 0x3c0a, 0x05 },
	{ 0x0344, 0x00 },
	{ 0x0345, 0x08 },
	{ 0x0346, 0x00 },
	{ 0x0347, 0x08 },
	{ 0x0348, 0x0a },
	{ 0x0349, 0x27 },
	{ 0x034a, 0x07 },
	{ 0x034b, 0x9f },
	{ 0x034c, 0x0a },
	{ 0x034d, 0x20 },
	{ 0x034e, 0x07 },
	{ 0x034f, 0x98 },
	{ 0x0900, 0x00 },
	{ 0x0901, 0x00 },
	{ 0x0381, 0x01 },
	{ 0x0383, 0x01 },
	{ 0x0385, 0x01 },
	{ 0x0387, 0x01 },
	{ 0x0101, 0x00 },
	{ 0x0340, 0x07 },
	{ 0x0341, 0xee },
	{ 0x0342, 0x0c },
	{ 0x0343, 0x28 },
	{ 0x0200, 0x0b },
	{ 0x0201, 0x9c },
	{ 0x0202, 0x00 },
	{ 0x0203, 0x02 },
	{ 0x30b8, 0x2e },
	{ 0x30ba, 0x36 },
};

static const struct s5k5e9_mode supported_mode = {
	.width = 2592,
	.height = 1944,
	.code = MEDIA_BUS_FMT_SGRBG10_1X10,
	.hblank = 520,
	.vblank = 86,
	.pclk = 190000000ULL,
	.num_regs = ARRAY_SIZE(s5k5e9_2592x1944_regs),
	.regs = s5k5e9_2592x1944_regs,
};

static inline struct s5k5e9 *to_s5k5e9(struct v4l2_subdev *sd)
{
	return container_of(sd, struct s5k5e9, sd);
}

static int s5k5e9_read_reg(struct s5k5e9 *s, u16 reg, u32 len, u32 *val)
{
	struct i2c_client *client = v4l2_get_subdevdata(&s->sd);
	struct i2c_msg msgs[2];
	u8 addr_buf[2];
	u8 data_buf[4] = { 0 };
	int ret;

	put_unaligned_be16(reg, addr_buf);
	msgs[0].addr = client->addr;
	msgs[0].flags = 0;
	msgs[0].len = 2;
	msgs[0].buf = addr_buf;
	msgs[1].addr = client->addr;
	msgs[1].flags = I2C_M_RD;
	msgs[1].len = len;
	msgs[1].buf = &data_buf[4 - len];

	ret = i2c_transfer(client->adapter, msgs, 2);
	if (ret != 2)
		return -EIO;

	*val = get_unaligned_be32(data_buf);
	return 0;
}

static int s5k5e9_write_reg(struct s5k5e9 *s, u16 reg, u32 len, u32 val)
{
	struct i2c_client *client = v4l2_get_subdevdata(&s->sd);
	u8 buf[6];
	int ret;

	put_unaligned_be16(reg, buf);
	put_unaligned_be32(val << (8 * (4 - len)), buf + 2);
	ret = i2c_master_send(client, buf, len + 2);
	return ret == len + 2 ? 0 : -EIO;
}

static int s5k5e9_write_regs(struct s5k5e9 *s, const struct s5k5e9_reg *regs, u32 n)
{
	u32 i;
	int ret;

	for (i = 0; i < n; i++) {
		ret = s5k5e9_write_reg(s, regs[i].address, 1, regs[i].val);
		if (ret)
			return ret;
	}
	return 0;
}

static int s5k5e9_set_ctrl(struct v4l2_ctrl *ctrl)
{
	struct s5k5e9 *s = container_of(ctrl->handler, struct s5k5e9, ctrl_handler);
	int ret;

	ret = pm_runtime_get_if_in_use(s->dev);
	if (ret <= 0)
		return ret;

	ret = 0;
	switch (ctrl->id) {
	case V4L2_CID_EXPOSURE:
		ret = s5k5e9_write_reg(s, SENSOR_REG_EXP, 2, ctrl->val);
		break;
	case V4L2_CID_ANALOGUE_GAIN:
		ret = s5k5e9_write_reg(s, SENSOR_REG_AGAIN, 2, ctrl->val);
		break;
	case V4L2_CID_VBLANK:
		break;
	default:
		ret = -EINVAL;
	}

	pm_runtime_put(s->dev);
	return ret;
}

static const struct v4l2_ctrl_ops s5k5e9_ctrl_ops = {
	.s_ctrl = s5k5e9_set_ctrl,
};

static int s5k5e9_enum_mbus_code(struct v4l2_subdev *sd,
				 struct v4l2_subdev_state *sd_state,
				 struct v4l2_subdev_mbus_code_enum *code)
{
	if (code->index > 0)
		return -EINVAL;
	code->code = supported_mode.code;
	return 0;
}

static int s5k5e9_enum_frame_size(struct v4l2_subdev *sd,
				  struct v4l2_subdev_state *sd_state,
				  struct v4l2_subdev_frame_size_enum *fsize)
{
	if (fsize->index > 0 || fsize->code != supported_mode.code)
		return -EINVAL;
	fsize->min_width = supported_mode.width;
	fsize->max_width = supported_mode.width;
	fsize->min_height = supported_mode.height;
	fsize->max_height = supported_mode.height;
	return 0;
}

static void s5k5e9_fill_fmt(const struct s5k5e9_mode *m, struct v4l2_subdev_format *fmt)
{
	fmt->format.width = m->width;
	fmt->format.height = m->height;
	fmt->format.code = m->code;
	fmt->format.field = V4L2_FIELD_NONE;
	fmt->format.colorspace = V4L2_COLORSPACE_RAW;
	fmt->format.ycbcr_enc = V4L2_YCBCR_ENC_DEFAULT;
	fmt->format.quantization = V4L2_QUANTIZATION_DEFAULT;
	fmt->format.xfer_func = V4L2_XFER_FUNC_NONE;
}

static int s5k5e9_get_fmt(struct v4l2_subdev *sd,
			  struct v4l2_subdev_state *sd_state,
			  struct v4l2_subdev_format *fmt)
{
	struct s5k5e9 *s = to_s5k5e9(sd);

	mutex_lock(&s->mutex);
	if (fmt->which == V4L2_SUBDEV_FORMAT_TRY)
		fmt->format = *v4l2_subdev_state_get_format(sd_state, fmt->pad);
	else
		s5k5e9_fill_fmt(s->cur_mode, fmt);
	mutex_unlock(&s->mutex);
	return 0;
}

static int s5k5e9_set_fmt(struct v4l2_subdev *sd,
			  struct v4l2_subdev_state *sd_state,
			  struct v4l2_subdev_format *fmt)
{
	struct s5k5e9 *s = to_s5k5e9(sd);

	mutex_lock(&s->mutex);
	s5k5e9_fill_fmt(&supported_mode, fmt);
	if (fmt->which == V4L2_SUBDEV_FORMAT_TRY)
		*v4l2_subdev_state_get_format(sd_state, fmt->pad) = fmt->format;
	else
		s->cur_mode = &supported_mode;
	mutex_unlock(&s->mutex);
	return 0;
}

static int s5k5e9_init_state(struct v4l2_subdev *sd, struct v4l2_subdev_state *sd_state)
{
	struct v4l2_subdev_format fmt = { 0 };

	fmt.which = sd_state ? V4L2_SUBDEV_FORMAT_TRY : V4L2_SUBDEV_FORMAT_ACTIVE;
	s5k5e9_fill_fmt(&supported_mode, &fmt);
	return s5k5e9_set_fmt(sd, sd_state, &fmt);
}

static int s5k5e9_set_stream(struct v4l2_subdev *sd, int enable)
{
	struct s5k5e9 *s = to_s5k5e9(sd);
	int ret = 0;

	mutex_lock(&s->mutex);
	if (enable) {
		ret = pm_runtime_resume_and_get(s->dev);
		if (ret)
			goto err_unlock;
		ret = s5k5e9_write_regs(s, s5k5e9_init_regs, ARRAY_SIZE(s5k5e9_init_regs));
		if (ret)
			goto err_pm;
		usleep_range(2000, 3000);
		ret = s5k5e9_write_regs(s, s->cur_mode->regs, s->cur_mode->num_regs);
		if (ret)
			goto err_pm;
		ret = __v4l2_ctrl_handler_setup(s->sd.ctrl_handler);
		if (ret)
			goto err_pm;
		ret = s5k5e9_write_reg(s, SENSOR_REG_MODE_SELECT, 1, SENSOR_MODE_STREAMING);
		if (ret)
			goto err_pm;
	} else {
		ret = s5k5e9_write_reg(s, SENSOR_REG_MODE_SELECT, 1, SENSOR_MODE_STANDBY);
		pm_runtime_put(s->dev);
	}
	mutex_unlock(&s->mutex);
	return ret;

err_pm:
	pm_runtime_put(s->dev);
err_unlock:
	mutex_unlock(&s->mutex);
	return ret;
}

static const struct v4l2_subdev_video_ops s5k5e9_video_ops = {
	.s_stream = s5k5e9_set_stream,
};

static const struct v4l2_subdev_pad_ops s5k5e9_pad_ops = {
	.enum_mbus_code = s5k5e9_enum_mbus_code,
	.enum_frame_size = s5k5e9_enum_frame_size,
	.get_fmt = s5k5e9_get_fmt,
	.set_fmt = s5k5e9_set_fmt,
};

static const struct v4l2_subdev_ops s5k5e9_subdev_ops = {
	.video = &s5k5e9_video_ops,
	.pad = &s5k5e9_pad_ops,
};

static const struct v4l2_subdev_internal_ops s5k5e9_internal_ops = {
	.init_state = s5k5e9_init_state,
};

static int s5k5e9_power_on(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct s5k5e9 *s = to_s5k5e9(sd);
	int ret;

	ret = regulator_bulk_enable(ARRAY_SIZE(s5k5e9_supply_names), s->supplies);
	if (ret)
		return ret;
	gpiod_set_value_cansleep(s->reset_gpio, 0);
	ret = clk_prepare_enable(s->inclk);
	if (ret) {
		gpiod_set_value_cansleep(s->reset_gpio, 1);
		regulator_bulk_disable(ARRAY_SIZE(s5k5e9_supply_names), s->supplies);
		return ret;
	}
	usleep_range(10000, 12000);
	return 0;
}

static int s5k5e9_power_off(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct s5k5e9 *s = to_s5k5e9(sd);

	clk_disable_unprepare(s->inclk);
	gpiod_set_value_cansleep(s->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(s5k5e9_supply_names), s->supplies);
	return 0;
}

static int s5k5e9_probe(struct i2c_client *client)
{
	struct v4l2_fwnode_device_properties props;
	struct s5k5e9 *s;
	struct fwnode_handle *ep;
	struct v4l2_fwnode_endpoint bus_cfg = { .bus_type = V4L2_MBUS_CSI2_DPHY };
	u32 chip_id = 0;
	unsigned int i;
	int ret;

	s = devm_kzalloc(&client->dev, sizeof(*s), GFP_KERNEL);
	if (!s)
		return -ENOMEM;

	s->dev = &client->dev;
	v4l2_i2c_subdev_init(&s->sd, client, &s5k5e9_subdev_ops);
	s->sd.internal_ops = &s5k5e9_internal_ops;

	s->reset_gpio = devm_gpiod_get_optional(s->dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(s->reset_gpio))
		return PTR_ERR(s->reset_gpio);

	s->inclk = devm_v4l2_sensor_clk_get(s->dev, NULL);
	if (IS_ERR(s->inclk))
		return PTR_ERR(s->inclk);
	if (clk_get_rate(s->inclk) != SENSOR_INCLK_RATE)
		return -EINVAL;

	for (i = 0; i < ARRAY_SIZE(s5k5e9_supply_names); i++)
		s->supplies[i].supply = s5k5e9_supply_names[i];
	ret = devm_regulator_bulk_get(s->dev, ARRAY_SIZE(s5k5e9_supply_names), s->supplies);
	if (ret)
		return ret;

	ep = fwnode_graph_get_next_endpoint(dev_fwnode(s->dev), NULL);
	if (!ep)
		return -ENXIO;
	ret = v4l2_fwnode_endpoint_alloc_parse(ep, &bus_cfg);
	fwnode_handle_put(ep);
	if (ret)
		return ret;
	v4l2_fwnode_endpoint_free(&bus_cfg);

	mutex_init(&s->mutex);
	ret = s5k5e9_power_on(s->dev);
	if (ret)
		goto err_mutex;

	ret = s5k5e9_read_reg(s, SENSOR_REG_ID, 2, &chip_id);
	if (ret || chip_id != SENSOR_ID) {
		dev_err(s->dev, "chip id mismatch: expected %#x got %#x (ret=%d)\n",
			SENSOR_ID, chip_id, ret);
		ret = ret ?: -ENXIO;
		goto err_power;
	}
	dev_info(s->dev, "detected s5k5e9 (%#x)\n", chip_id);

	s->cur_mode = &supported_mode;
	ret = v4l2_ctrl_handler_init(&s->ctrl_handler, 8);
	if (ret)
		goto err_power;
	s->ctrl_handler.lock = &s->mutex;
	s->exp_ctrl = v4l2_ctrl_new_std(&s->ctrl_handler, &s5k5e9_ctrl_ops,
					V4L2_CID_EXPOSURE, SENSOR_EXP_MIN,
					supported_mode.height + supported_mode.vblank - 16,
					1, SENSOR_EXP_DEFAULT);
	s->again_ctrl = v4l2_ctrl_new_std(&s->ctrl_handler, &s5k5e9_ctrl_ops,
					  V4L2_CID_ANALOGUE_GAIN, SENSOR_AGAIN_MIN,
					  SENSOR_AGAIN_MAX, 1, SENSOR_AGAIN_DEFAULT);
	s->vblank_ctrl = v4l2_ctrl_new_std(&s->ctrl_handler, &s5k5e9_ctrl_ops,
					   V4L2_CID_VBLANK, supported_mode.vblank,
					   supported_mode.vblank, 1, supported_mode.vblank);
	if (s->vblank_ctrl)
		s->vblank_ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	s->pclk_ctrl = v4l2_ctrl_new_std(&s->ctrl_handler, &s5k5e9_ctrl_ops,
					 V4L2_CID_PIXEL_RATE, supported_mode.pclk,
					 supported_mode.pclk, 1, supported_mode.pclk);
	s->link_freq_ctrl = v4l2_ctrl_new_int_menu(&s->ctrl_handler, &s5k5e9_ctrl_ops,
						   V4L2_CID_LINK_FREQ, 0, 0, link_freq);
	if (s->link_freq_ctrl)
		s->link_freq_ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	s->hblank_ctrl = v4l2_ctrl_new_std(&s->ctrl_handler, &s5k5e9_ctrl_ops,
					   V4L2_CID_HBLANK, 0, 0xffff, 1,
					   supported_mode.hblank);
	if (s->hblank_ctrl)
		s->hblank_ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	if (s->ctrl_handler.error) {
		ret = s->ctrl_handler.error;
		goto err_ctrl;
	}

	ret = v4l2_fwnode_device_parse(s->dev, &props);
	if (ret)
		goto err_ctrl;

	ret = v4l2_ctrl_new_fwnode_properties(&s->ctrl_handler,
					      &s5k5e9_ctrl_ops, &props);
	if (ret)
		goto err_ctrl;

	s->sd.ctrl_handler = &s->ctrl_handler;

	s->sd.flags |= V4L2_SUBDEV_FL_HAS_DEVNODE;
	s->sd.entity.function = MEDIA_ENT_F_CAM_SENSOR;
	v4l2_i2c_subdev_set_name(&s->sd, client, DRV_NAME, NULL);
	s->pad.flags = MEDIA_PAD_FL_SOURCE;
	ret = media_entity_pads_init(&s->sd.entity, 1, &s->pad);
	if (ret)
		goto err_ctrl;

	ret = v4l2_async_register_subdev_sensor(&s->sd);
	if (ret)
		goto err_entity;

	pm_runtime_set_active(s->dev);
	pm_runtime_enable(s->dev);
	pm_runtime_idle(s->dev);
	return 0;

err_entity:
	media_entity_cleanup(&s->sd.entity);
err_ctrl:
	v4l2_ctrl_handler_free(&s->ctrl_handler);
err_power:
	s5k5e9_power_off(s->dev);
err_mutex:
	mutex_destroy(&s->mutex);
	return ret;
}

static void s5k5e9_remove(struct i2c_client *client)
{
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct s5k5e9 *s = to_s5k5e9(sd);

	v4l2_async_unregister_subdev(sd);
	media_entity_cleanup(&sd->entity);
	v4l2_ctrl_handler_free(&s->ctrl_handler);
	pm_runtime_disable(&client->dev);
	if (!pm_runtime_status_suspended(&client->dev))
		s5k5e9_power_off(&client->dev);
	pm_runtime_set_suspended(&client->dev);
	mutex_destroy(&s->mutex);
}

static const struct dev_pm_ops s5k5e9_pm_ops = {
	SET_RUNTIME_PM_OPS(s5k5e9_power_off, s5k5e9_power_on, NULL)
};

static const struct of_device_id s5k5e9_of_match[] = {
	{ .compatible = "samsung,s5k5e9" },
	{ }
};
MODULE_DEVICE_TABLE(of, s5k5e9_of_match);

static struct i2c_driver s5k5e9_driver = {
	.probe = s5k5e9_probe,
	.remove = s5k5e9_remove,
	.driver = {
		.name = DRV_NAME,
		.pm = &s5k5e9_pm_ops,
		.of_match_table = s5k5e9_of_match,
	},
};
module_i2c_driver(s5k5e9_driver);

MODULE_DESCRIPTION("Samsung S5K5E9YX04 5MP Macro Camera Sensor Driver");
MODULE_LICENSE("GPL");
