// SPDX-License-Identifier: GPL-2.0-only
/*
 * Sony IMX766 50MP C-PHY Camera Sensor Driver (4-in-1 binned 4096x3072@30fps)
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

#define IMX766_REG_MODE_SELECT		0x0100
#define IMX766_MODE_STANDBY		0x00
#define IMX766_MODE_STREAMING		0x01

#define IMX766_REG_LPFR			0x0340

#define IMX766_REG_ID			0x0016
#define IMX766_ID			0x0766

#define IMX766_REG_EXPOSURE_CIT		0x0202
#define IMX766_EXPOSURE_MIN		8
#define IMX766_EXPOSURE_OFFSET		24
#define IMX766_EXPOSURE_STEP		1
#define IMX766_EXPOSURE_DEFAULT		0x0640

#define IMX766_REG_AGAIN		0x0204
#define IMX766_AGAIN_MIN		0
/* 14-bit reciprocal gain 16384 / (16384 - code); 16128 gives 64x. */
#define IMX766_AGAIN_MAX		16128
#define IMX766_AGAIN_STEP		1
#define IMX766_AGAIN_DEFAULT		0

#define IMX766_REG_HOLD			0x0104

#define IMX766_INCLK_RATE		19200000
#define IMX766_LINK_FREQ		835200000ULL
#define IMX766_NUM_DATA_LANES		3

struct imx766_reg {
	u16 address;
	u8 val;
};

struct imx766_reg_list {
	u32 num_of_regs;
	const struct imx766_reg *regs;
};

struct imx766_mode {
	u32 width;
	u32 height;
	u32 code;
	u32 hblank;
	u32 vblank;
	u32 vblank_min;
	u32 vblank_max;
	u64 pclk;
	u32 link_freq_idx;
	struct imx766_reg_list reg_list;
};

static const char * const imx766_supply_names[] = {
	"dovdd",
	"avdd",
	"dvdd",
	"custom1",
	"custom2",
	"vaf",
};

struct imx766 {
	struct device *dev;
	struct v4l2_subdev sd;
	struct media_pad pad;
	struct gpio_desc *reset_gpio;
	struct clk *inclk;
	struct regulator_bulk_data supplies[ARRAY_SIZE(imx766_supply_names)];
	struct v4l2_ctrl_handler ctrl_handler;
	struct v4l2_ctrl *link_freq_ctrl;
	struct v4l2_ctrl *pclk_ctrl;
	struct v4l2_ctrl *hblank_ctrl;
	struct v4l2_ctrl *vblank_ctrl;
	struct {
		struct v4l2_ctrl *exp_ctrl;
		struct v4l2_ctrl *again_ctrl;
	};
	const struct imx766_mode *cur_mode;
	struct mutex mutex;
};

static const s64 link_freq[] = {
	IMX766_LINK_FREQ,
};

static const struct imx766_reg imx766_init_regs[] = {
	{ 0x0136, 0x13 },
	{ 0x0137, 0x33 },
	{ 0x32d2, 0x01 },
	{ 0x86a9, 0x4e },
	{ 0x33f0, 0x09 },
	{ 0x33f1, 0x09 },
	{ 0x0111, 0x03 },
	{ 0x0101, 0x03 },
	{ 0x0106, 0x01 },
	{ 0x33d3, 0x01 },
	{ 0x3892, 0x01 },
	{ 0x4c14, 0x00 },
	{ 0x4c15, 0x07 },
	{ 0x4c16, 0x00 },
	{ 0x4c17, 0x1b },
	{ 0x4c1a, 0x00 },
	{ 0x4c1b, 0x03 },
	{ 0x4c1c, 0x00 },
	{ 0x4c1d, 0x00 },
	{ 0x4c1e, 0x00 },
	{ 0x4c1f, 0x02 },
	{ 0x4c20, 0x00 },
	{ 0x4c21, 0x5f },
	{ 0x4c26, 0x00 },
	{ 0x4c27, 0x43 },
	{ 0x4c28, 0x00 },
	{ 0x4c29, 0x09 },
	{ 0x4c2a, 0x00 },
	{ 0x4c2b, 0x4a },
	{ 0x4c2c, 0x00 },
	{ 0x4c2d, 0x00 },
	{ 0x4c2e, 0x00 },
	{ 0x4c2f, 0x02 },
	{ 0x4c30, 0x00 },
	{ 0x4c31, 0xc6 },
	{ 0x4c3e, 0x00 },
	{ 0x4c3f, 0x55 },
	{ 0x4c52, 0x00 },
	{ 0x4c53, 0x97 },
	{ 0x4cb4, 0x00 },
	{ 0x4cb5, 0x55 },
	{ 0x4cc8, 0x00 },
	{ 0x4cc9, 0x97 },
	{ 0x4d04, 0x00 },
	{ 0x4d05, 0x4f },
	{ 0x4d74, 0x00 },
	{ 0x4d75, 0x55 },
	{ 0x4f06, 0x00 },
	{ 0x4f07, 0x5f },
	{ 0x4f48, 0x00 },
	{ 0x4f49, 0xc6 },
	{ 0x544a, 0xff },
	{ 0x544b, 0xff },
	{ 0x544e, 0x01 },
	{ 0x544f, 0xbd },
	{ 0x5452, 0xff },
	{ 0x5453, 0xff },
	{ 0x5456, 0x00 },
	{ 0x5457, 0xa5 },
	{ 0x545a, 0xff },
	{ 0x545b, 0xff },
	{ 0x545e, 0x00 },
	{ 0x545f, 0xa5 },
	{ 0x5496, 0x00 },
	{ 0x5497, 0xa2 },
	{ 0x54f6, 0x01 },
	{ 0x54f7, 0x55 },
	{ 0x54f8, 0x01 },
	{ 0x54f9, 0x61 },
	{ 0x5670, 0x00 },
	{ 0x5671, 0x85 },
	{ 0x5672, 0x01 },
	{ 0x5673, 0x77 },
	{ 0x5674, 0x01 },
	{ 0x5675, 0x2f },
	{ 0x5676, 0x02 },
	{ 0x5677, 0x55 },
	{ 0x5678, 0x00 },
	{ 0x5679, 0x85 },
	{ 0x567a, 0x01 },
	{ 0x567b, 0x77 },
	{ 0x567c, 0x01 },
	{ 0x567d, 0x2f },
	{ 0x567e, 0x02 },
	{ 0x567f, 0x55 },
	{ 0x5680, 0x00 },
	{ 0x5681, 0x85 },
	{ 0x5682, 0x01 },
	{ 0x5683, 0x77 },
	{ 0x5684, 0x01 },
	{ 0x5685, 0x2f },
	{ 0x5686, 0x02 },
	{ 0x5687, 0x55 },
	{ 0x5688, 0x00 },
	{ 0x5689, 0x85 },
	{ 0x568a, 0x01 },
	{ 0x568b, 0x77 },
	{ 0x568c, 0x01 },
	{ 0x568d, 0x2f },
	{ 0x568e, 0x02 },
	{ 0x568f, 0x55 },
	{ 0x5690, 0x01 },
	{ 0x5691, 0x7a },
	{ 0x5692, 0x02 },
	{ 0x5693, 0x6c },
	{ 0x5694, 0x01 },
	{ 0x5695, 0x35 },
	{ 0x5696, 0x02 },
	{ 0x5697, 0x5b },
	{ 0x5698, 0x01 },
	{ 0x5699, 0x7a },
	{ 0x569a, 0x02 },
	{ 0x569b, 0x6c },
	{ 0x569c, 0x01 },
	{ 0x569d, 0x35 },
	{ 0x569e, 0x02 },
	{ 0x569f, 0x5b },
	{ 0x56a0, 0x01 },
	{ 0x56a1, 0x7a },
	{ 0x56a2, 0x02 },
	{ 0x56a3, 0x6c },
	{ 0x56a4, 0x01 },
	{ 0x56a5, 0x35 },
	{ 0x56a6, 0x02 },
	{ 0x56a7, 0x5b },
	{ 0x56a8, 0x01 },
	{ 0x56a9, 0x80 },
	{ 0x56aa, 0x02 },
	{ 0x56ab, 0x72 },
	{ 0x56ac, 0x01 },
	{ 0x56ad, 0x2f },
	{ 0x56ae, 0x02 },
	{ 0x56af, 0x55 },
	{ 0x5902, 0x0e },
	{ 0x5a69, 0x01 },
	{ 0x5d90, 0x03 },
	{ 0x5d91, 0x0a },
	{ 0x5d92, 0x1f },
	{ 0x5d93, 0x05 },
	{ 0x5d97, 0x1f },
	{ 0x5d9a, 0x06 },
	{ 0x5d9c, 0x1f },
	{ 0x5da1, 0x1f },
	{ 0x5da6, 0x1f },
	{ 0x5da8, 0x1f },
	{ 0x5dab, 0x1f },
	{ 0x5e3e, 0x00 },
	{ 0x5e3f, 0x00 },
	{ 0x5e41, 0x00 },
	{ 0x5e48, 0x00 },
	{ 0x5e49, 0x00 },
	{ 0x5e4a, 0x00 },
	{ 0x5e4c, 0x00 },
	{ 0x5e4d, 0x00 },
	{ 0x5e4e, 0x00 },
	{ 0x6026, 0x03 },
	{ 0x6028, 0x03 },
	{ 0x602a, 0x03 },
	{ 0x602c, 0x03 },
	{ 0x602f, 0x03 },
	{ 0x6036, 0x03 },
	{ 0x6038, 0x03 },
	{ 0x603a, 0x03 },
	{ 0x603c, 0x03 },
	{ 0x603f, 0x03 },
	{ 0x6074, 0x19 },
	{ 0x6076, 0x19 },
	{ 0x6078, 0x19 },
	{ 0x607a, 0x19 },
	{ 0x607d, 0x19 },
	{ 0x6084, 0x32 },
	{ 0x6086, 0x32 },
	{ 0x6088, 0x32 },
	{ 0x608a, 0x32 },
	{ 0x608d, 0x32 },
	{ 0x62f9, 0x14 },
	{ 0x630d, 0x0d },
	{ 0x6317, 0x0d },
	{ 0x6352, 0x00 },
	{ 0x6353, 0x5f },
	{ 0x6366, 0x00 },
	{ 0x6367, 0x5f },
	{ 0x63b2, 0x00 },
	{ 0x63b3, 0xc6 },
	{ 0x63c6, 0x00 },
	{ 0x63c7, 0xc6 },
	{ 0x8bdb, 0x02 },
	{ 0x8bde, 0x02 },
	{ 0x8be1, 0x2d },
	{ 0x8be4, 0x00 },
	{ 0x8be5, 0x00 },
	{ 0x8be6, 0x01 },
	{ 0x9002, 0x14 },
	{ 0x9200, 0xb5 },
	{ 0x9201, 0x9e },
	{ 0x9202, 0xb5 },
	{ 0x9203, 0x42 },
	{ 0x9204, 0xb5 },
	{ 0x9205, 0x43 },
	{ 0x9206, 0xbd },
	{ 0x9207, 0x20 },
	{ 0x9208, 0xbd },
	{ 0x9209, 0x22 },
	{ 0x920a, 0xbd },
	{ 0x920b, 0x23 },
	{ 0xb5d7, 0x10 },
	{ 0xbd24, 0x00 },
	{ 0xbd25, 0x00 },
	{ 0xbd26, 0x00 },
	{ 0xbd27, 0x00 },
	{ 0xbd28, 0x00 },
	{ 0xbd29, 0x00 },
	{ 0xbd2a, 0x00 },
	{ 0xbd2b, 0x00 },
	{ 0xbd2c, 0x32 },
	{ 0xbd2d, 0x70 },
	{ 0xbd2e, 0x25 },
	{ 0xbd2f, 0x30 },
	{ 0xbd30, 0x3b },
	{ 0xbd31, 0xe0 },
	{ 0xbd32, 0x69 },
	{ 0xbd33, 0x40 },
	{ 0xbd34, 0x25 },
	{ 0xbd35, 0x90 },
	{ 0xbd36, 0x58 },
	{ 0xbd37, 0x00 },
	{ 0xbd38, 0x00 },
	{ 0xbd39, 0x00 },
	{ 0xbd3a, 0x00 },
	{ 0xbd3b, 0x00 },
	{ 0xbd3c, 0x32 },
	{ 0xbd3d, 0x70 },
	{ 0xbd3e, 0x25 },
	{ 0xbd3f, 0x90 },
	{ 0xbd40, 0x58 },
	{ 0xbd41, 0x00 },
	{ 0x793b, 0x01 },
	{ 0xacc6, 0x00 },
	{ 0xacf5, 0x00 },
	{ 0x793b, 0x00 },
	{ 0x1f04, 0xb3 },
	{ 0x1f05, 0x01 },
	{ 0x1f06, 0x07 },
	{ 0x1f07, 0x66 },
	{ 0x1f08, 0x01 },
	{ 0x4d18, 0x00 },
	{ 0x4d19, 0x9d },
	{ 0x4d88, 0x00 },
	{ 0x4d89, 0x97 },
	{ 0x5c57, 0x0a },
	{ 0x5d94, 0x1f },
	{ 0x5d9e, 0x1f },
	{ 0x33f2, 0x01 },
	{ 0x1f04, 0xa3 },
	{ 0x1f05, 0x01 },
	{ 0x4d18, 0x00 },
	{ 0x4d19, 0xb1 },
	{ 0x4d88, 0x00 },
	{ 0x4d89, 0xab },
	{ 0x5c57, 0x09 },
	{ 0x5d94, 0x0a },
	{ 0x5d9e, 0x0a },
	{ 0x60c6, 0x36 },
	{ 0x60c8, 0x36 },
	{ 0x60d6, 0x36 },
	{ 0x60d8, 0x36 },
	{ 0x33f2, 0x02 },
	{ 0x1f08, 0x00 },
};

static const struct imx766_reg imx766_4096x3072_regs[] = {
	{ 0x0112, 0x0a },
	{ 0x0113, 0x0a },
	{ 0x0114, 0x02 },
	{ 0x0342, 0x3d },
	{ 0x0343, 0x00 },
	{ 0x0340, 0x0c },
	{ 0x0341, 0x98 },
	{ 0x0344, 0x00 },
	{ 0x0345, 0x00 },
	{ 0x0346, 0x00 },
	{ 0x0347, 0x00 },
	{ 0x0348, 0x1f },
	{ 0x0349, 0xff },
	{ 0x034a, 0x17 },
	{ 0x034b, 0xff },
	{ 0x0900, 0x01 },
	{ 0x0901, 0x22 },
	{ 0x0902, 0x08 },
	{ 0x3005, 0x02 },
	{ 0x3120, 0x04 },
	{ 0x3121, 0x01 },
	{ 0x3200, 0x41 },
	{ 0x3201, 0x41 },
	{ 0x32d6, 0x00 },
	{ 0x0408, 0x00 },
	{ 0x0409, 0x00 },
	{ 0x040a, 0x00 },
	{ 0x040b, 0x00 },
	{ 0x040c, 0x10 },
	{ 0x040d, 0x00 },
	{ 0x040e, 0x0c },
	{ 0x040f, 0x00 },
	{ 0x034c, 0x10 },
	{ 0x034d, 0x00 },
	{ 0x034e, 0x0c },
	{ 0x034f, 0x00 },
	{ 0x0301, 0x05 },
	{ 0x0303, 0x04 },
	{ 0x0305, 0x03 },
	{ 0x0306, 0x01 },
	{ 0x0307, 0x27 },
	{ 0x030b, 0x04 },
	{ 0x030d, 0x02 },
	{ 0x030e, 0x01 },
	{ 0x030f, 0x5c },
	{ 0x30cb, 0x00 },
	{ 0x30cc, 0x10 },
	{ 0x30cd, 0x00 },
	{ 0x30ce, 0x03 },
	{ 0x30cf, 0x00 },
	{ 0x319c, 0x01 },
	{ 0x3800, 0x01 },
	{ 0x3801, 0x01 },
	{ 0x3802, 0x02 },
	{ 0x3847, 0x03 },
	{ 0x38b0, 0x00 },
	{ 0x38b1, 0x00 },
	{ 0x38b2, 0x00 },
	{ 0x38b3, 0x00 },
	{ 0x38c4, 0x01 },
	{ 0x38c5, 0x2c },
	{ 0x4c3a, 0x02 },
	{ 0x4c3b, 0xd2 },
	{ 0x4c68, 0x04 },
	{ 0x4c69, 0x7e },
	{ 0x4cf8, 0x07 },
	{ 0x4cf9, 0x9e },
	{ 0x4db8, 0x08 },
	{ 0x4db9, 0x98 },
	{ 0x0202, 0x0c },
	{ 0x0203, 0x68 },
	{ 0x0224, 0x01 },
	{ 0x0225, 0xf4 },
	{ 0x313a, 0x01 },
	{ 0x313b, 0xf4 },
	{ 0x3803, 0x00 },
	{ 0x3804, 0x17 },
	{ 0x3805, 0xc0 },
	{ 0x0204, 0x00 },
	{ 0x0205, 0x00 },
	{ 0x020e, 0x01 },
	{ 0x020f, 0x00 },
	{ 0x0216, 0x00 },
	{ 0x0217, 0x00 },
	{ 0x0218, 0x01 },
	{ 0x0219, 0x00 },
	{ 0x313c, 0x00 },
	{ 0x313d, 0x00 },
	{ 0x313e, 0x01 },
	{ 0x313f, 0x00 },
	{ 0x0860, 0x01 },
	{ 0x0861, 0x2d },
	{ 0x0862, 0x01 },
	{ 0x0863, 0x2d },
	{ 0x30b4, 0x01 },
	{ 0x3066, 0x00 },
	{ 0x3067, 0x30 },
	{ 0x3068, 0x00 },
	{ 0x3069, 0x30 },
};

static const struct imx766_mode supported_mode = {
	.width = 4096,
	.height = 3072,
	/* imx766_init_regs sets 0x0101 = 0x03 (H+V flip), turning RGGB into BGGR. */
	.code = MEDIA_BUS_FMT_SBGGR10_1X10,
	.hblank = 11520,
	.vblank = 152,
	.vblank_min = 152,
	.vblank_max = 0xffff - 3072,
	.pclk = 1510400000ULL,
	.link_freq_idx = 0,
	.reg_list = {
		.num_of_regs = ARRAY_SIZE(imx766_4096x3072_regs),
		.regs = imx766_4096x3072_regs,
	},
};

static inline struct imx766 *to_imx766(struct v4l2_subdev *sd)
{
	return container_of(sd, struct imx766, sd);
}

static int imx766_read_reg(struct imx766 *imx766, u16 reg, u32 len, u32 *val)
{
	struct i2c_client *client = v4l2_get_subdevdata(&imx766->sd);
	struct i2c_msg msgs[2];
	u8 addr_buf[2];
	u8 data_buf[4] = { 0 };
	int ret;

	if (len > 4)
		return -EINVAL;

	put_unaligned_be16(reg, addr_buf);
	msgs[0].addr = client->addr;
	msgs[0].flags = 0;
	msgs[0].len = sizeof(addr_buf);
	msgs[0].buf = addr_buf;

	msgs[1].addr = client->addr;
	msgs[1].flags = I2C_M_RD;
	msgs[1].len = len;
	msgs[1].buf = &data_buf[4 - len];

	ret = i2c_transfer(client->adapter, msgs, ARRAY_SIZE(msgs));
	if (ret != ARRAY_SIZE(msgs))
		return -EIO;

	*val = get_unaligned_be32(data_buf);
	return 0;
}

static int imx766_write_reg(struct imx766 *imx766, u16 reg, u32 len, u32 val)
{
	struct i2c_client *client = v4l2_get_subdevdata(&imx766->sd);
	u8 buf[6];
	int ret;

	if (len > 4)
		return -EINVAL;

	put_unaligned_be16(reg, buf);
	put_unaligned_be32(val << (8 * (4 - len)), buf + 2);
	ret = i2c_master_send(client, buf, len + 2);
	if (ret != len + 2)
		return -EIO;

	return 0;
}

static int imx766_write_regs(struct imx766 *imx766,
			     const struct imx766_reg *regs, u32 len)
{
	u32 i;
	int ret;

	for (i = 0; i < len; i++) {
		ret = imx766_write_reg(imx766, regs[i].address, 1, regs[i].val);
		if (ret)
			return ret;
	}

	return 0;
}

static int imx766_update_exp_gain(struct imx766 *imx766, u32 exposure, u32 gain,
				  u32 vblank)
{
	u32 lpfr;
	int ret_hold;
	int ret;

	lpfr = vblank + imx766->cur_mode->height;

	ret = imx766_write_reg(imx766, IMX766_REG_HOLD, 1, 1);
	if (ret)
		return ret;

	ret = imx766_write_reg(imx766, IMX766_REG_LPFR, 2, lpfr);
	if (ret)
		goto err_release;

	ret = imx766_write_reg(imx766, IMX766_REG_EXPOSURE_CIT, 2, exposure);
	if (ret)
		goto err_release;

	ret = imx766_write_reg(imx766, IMX766_REG_AGAIN, 2, gain);

err_release:
	ret_hold = imx766_write_reg(imx766, IMX766_REG_HOLD, 1, 0);
	return ret ? ret : ret_hold;
}

static int imx766_set_ctrl(struct v4l2_ctrl *ctrl)
{
	struct imx766 *imx766 =
		container_of(ctrl->handler, struct imx766, ctrl_handler);
	s64 old_exposure_max = imx766->exp_ctrl->maximum;
	u32 vblank = imx766->vblank_ctrl->cur.val;
	int ret;

	if (ctrl->id == V4L2_CID_VBLANK) {
		vblank = ctrl->val;
		ret = __v4l2_ctrl_modify_range(imx766->exp_ctrl,
					       IMX766_EXPOSURE_MIN,
					       ctrl->val +
					       imx766->cur_mode->height -
					       IMX766_EXPOSURE_OFFSET,
					       IMX766_EXPOSURE_STEP,
					       IMX766_EXPOSURE_DEFAULT);
		if (ret)
			goto out;
	}

	ret = pm_runtime_get_if_in_use(imx766->dev);
	if (ret <= 0)
		goto out;

	switch (ctrl->id) {
	case V4L2_CID_VBLANK:
		/* VBLANK is outside the exposure/gain cluster. */
		ret = imx766_update_exp_gain(imx766, imx766->exp_ctrl->cur.val,
					     imx766->again_ctrl->cur.val, vblank);
		break;
	case V4L2_CID_EXPOSURE:
		ret = imx766_update_exp_gain(imx766, imx766->exp_ctrl->val,
					     imx766->again_ctrl->val, vblank);
		break;
	default:
		ret = -EINVAL;
	}

	pm_runtime_put(imx766->dev);
out:
	/* A rejected VBLANK must keep the previous exposure limit. */
	if (ret && ctrl->id == V4L2_CID_VBLANK)
		__v4l2_ctrl_modify_range(imx766->exp_ctrl, IMX766_EXPOSURE_MIN,
					 old_exposure_max, IMX766_EXPOSURE_STEP,
					 IMX766_EXPOSURE_DEFAULT);
	return ret;
}

static const struct v4l2_ctrl_ops imx766_ctrl_ops = {
	.s_ctrl = imx766_set_ctrl,
};

static int imx766_enum_mbus_code(struct v4l2_subdev *sd,
				 struct v4l2_subdev_state *sd_state,
				 struct v4l2_subdev_mbus_code_enum *code)
{
	if (code->index > 0)
		return -EINVAL;
	code->code = supported_mode.code;
	return 0;
}

static int imx766_enum_frame_size(struct v4l2_subdev *sd,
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

static void imx766_fill_pad_format(const struct imx766_mode *mode,
				   struct v4l2_subdev_format *fmt)
{
	fmt->format.width = mode->width;
	fmt->format.height = mode->height;
	fmt->format.code = mode->code;
	fmt->format.field = V4L2_FIELD_NONE;
	fmt->format.colorspace = V4L2_COLORSPACE_RAW;
	fmt->format.ycbcr_enc = V4L2_YCBCR_ENC_DEFAULT;
	fmt->format.quantization = V4L2_QUANTIZATION_DEFAULT;
	fmt->format.xfer_func = V4L2_XFER_FUNC_NONE;
}

static int imx766_get_pad_format(struct v4l2_subdev *sd,
				 struct v4l2_subdev_state *sd_state,
				 struct v4l2_subdev_format *fmt)
{
	struct imx766 *imx766 = to_imx766(sd);

	mutex_lock(&imx766->mutex);
	if (fmt->which == V4L2_SUBDEV_FORMAT_TRY)
		fmt->format = *v4l2_subdev_state_get_format(sd_state, fmt->pad);
	else
		imx766_fill_pad_format(imx766->cur_mode, fmt);
	mutex_unlock(&imx766->mutex);

	return 0;
}

static int imx766_set_pad_format(struct v4l2_subdev *sd,
				 struct v4l2_subdev_state *sd_state,
				 struct v4l2_subdev_format *fmt)
{
	struct imx766 *imx766 = to_imx766(sd);
	const struct imx766_mode *mode = &supported_mode;

	mutex_lock(&imx766->mutex);
	imx766_fill_pad_format(mode, fmt);
	if (fmt->which == V4L2_SUBDEV_FORMAT_TRY)
		*v4l2_subdev_state_get_format(sd_state, fmt->pad) = fmt->format;
	else
		imx766->cur_mode = mode;
	mutex_unlock(&imx766->mutex);

	return 0;
}

static int imx766_init_state(struct v4l2_subdev *sd,
			     struct v4l2_subdev_state *sd_state)
{
	struct v4l2_subdev_format fmt = { 0 };

	fmt.which = sd_state ? V4L2_SUBDEV_FORMAT_TRY : V4L2_SUBDEV_FORMAT_ACTIVE;
	imx766_fill_pad_format(&supported_mode, &fmt);
	return imx766_set_pad_format(sd, sd_state, &fmt);
}

static int imx766_start_streaming(struct imx766 *imx766)
{
	const struct imx766_reg_list *reg_list = &imx766->cur_mode->reg_list;
	int ret;

	ret = imx766_write_regs(imx766, imx766_init_regs,
				ARRAY_SIZE(imx766_init_regs));
	if (ret) {
		dev_err(imx766->dev, "failed to write init regs\n");
		return ret;
	}

	ret = imx766_write_regs(imx766, reg_list->regs, reg_list->num_of_regs);
	if (ret) {
		dev_err(imx766->dev, "failed to write mode regs\n");
		return ret;
	}

	ret = __v4l2_ctrl_handler_setup(imx766->sd.ctrl_handler);
	if (ret)
		return ret;

	usleep_range(5000, 6000);

	return imx766_write_reg(imx766, IMX766_REG_MODE_SELECT,
				1, IMX766_MODE_STREAMING);
}

static int imx766_stop_streaming(struct imx766 *imx766)
{
	return imx766_write_reg(imx766, IMX766_REG_MODE_SELECT,
				1, IMX766_MODE_STANDBY);
}

static int imx766_set_stream(struct v4l2_subdev *sd, int enable)
{
	struct imx766 *imx766 = to_imx766(sd);
	int ret = 0;

	mutex_lock(&imx766->mutex);
	if (enable) {
		ret = pm_runtime_resume_and_get(imx766->dev);
		if (ret)
			goto err_unlock;
		ret = imx766_start_streaming(imx766);
		if (ret)
			goto err_power_off;
	} else {
		ret = imx766_stop_streaming(imx766);
		pm_runtime_put(imx766->dev);
	}
	mutex_unlock(&imx766->mutex);
	return ret;

err_power_off:
	pm_runtime_put(imx766->dev);
err_unlock:
	mutex_unlock(&imx766->mutex);
	return ret;
}

static int imx766_detect(struct imx766 *imx766)
{
	u32 val = 0;
	int ret;

	ret = imx766_read_reg(imx766, IMX766_REG_ID, 2, &val);
	if (ret)
		return ret;

	if (val != IMX766_ID) {
		dev_err(imx766->dev, "chip id mismatch: expected %#x got %#x\n",
			IMX766_ID, val);
		return -ENXIO;
	}

	dev_info(imx766->dev, "detected Sony IMX766 (%#x)\n", val);
	return 0;
}

static int imx766_parse_hw_config(struct imx766 *imx766)
{
	struct fwnode_handle *fwnode = dev_fwnode(imx766->dev);
	struct v4l2_fwnode_endpoint bus_cfg = {
		.bus_type = V4L2_MBUS_CSI2_CPHY
	};
	struct fwnode_handle *ep;
	unsigned long rate;
	unsigned int i;
	int ret;

	if (!fwnode)
		return -ENXIO;

	imx766->reset_gpio = devm_gpiod_get_optional(imx766->dev, "reset",
						     GPIOD_OUT_HIGH);
	if (IS_ERR(imx766->reset_gpio))
		return PTR_ERR(imx766->reset_gpio);

	imx766->inclk = devm_v4l2_sensor_clk_get(imx766->dev, NULL);
	if (IS_ERR(imx766->inclk))
		return dev_err_probe(imx766->dev, PTR_ERR(imx766->inclk),
				     "could not get inclk\n");

	rate = clk_get_rate(imx766->inclk);
	if (rate != IMX766_INCLK_RATE) {
		dev_err(imx766->dev, "inclk frequency mismatch: %lu\n", rate);
		return -EINVAL;
	}

	for (i = 0; i < ARRAY_SIZE(imx766_supply_names); i++)
		imx766->supplies[i].supply = imx766_supply_names[i];

	ret = devm_regulator_bulk_get(imx766->dev,
				      ARRAY_SIZE(imx766_supply_names),
				      imx766->supplies);
	if (ret)
		return ret;

	ep = fwnode_graph_get_next_endpoint(fwnode, NULL);
	if (!ep)
		return -ENXIO;

	ret = v4l2_fwnode_endpoint_alloc_parse(ep, &bus_cfg);
	fwnode_handle_put(ep);
	if (ret)
		return ret;

	if (bus_cfg.bus.mipi_csi2.num_data_lanes != IMX766_NUM_DATA_LANES) {
		dev_err(imx766->dev, "unexpected C-PHY trio count: %d\n",
			bus_cfg.bus.mipi_csi2.num_data_lanes);
		ret = -EINVAL;
		goto done_ep;
	}

	if (!bus_cfg.nr_of_link_frequencies) {
		ret = -EINVAL;
		goto done_ep;
	}

done_ep:
	v4l2_fwnode_endpoint_free(&bus_cfg);
	return ret;
}

static const struct v4l2_subdev_video_ops imx766_video_ops = {
	.s_stream = imx766_set_stream,
};

static const struct v4l2_subdev_pad_ops imx766_pad_ops = {
	.enum_mbus_code = imx766_enum_mbus_code,
	.enum_frame_size = imx766_enum_frame_size,
	.get_fmt = imx766_get_pad_format,
	.set_fmt = imx766_set_pad_format,
};

static const struct v4l2_subdev_ops imx766_subdev_ops = {
	.video = &imx766_video_ops,
	.pad = &imx766_pad_ops,
};

static const struct v4l2_subdev_internal_ops imx766_internal_ops = {
	.init_state = imx766_init_state,
};

static int imx766_power_on(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct imx766 *imx766 = to_imx766(sd);
	int ret;

	ret = regulator_bulk_enable(ARRAY_SIZE(imx766_supply_names),
				    imx766->supplies);
	if (ret < 0)
		return ret;

	gpiod_set_value_cansleep(imx766->reset_gpio, 0);

	ret = clk_prepare_enable(imx766->inclk);
	if (ret) {
		gpiod_set_value_cansleep(imx766->reset_gpio, 1);
		regulator_bulk_disable(ARRAY_SIZE(imx766_supply_names),
				       imx766->supplies);
		return ret;
	}

	usleep_range(10000, 12000);
	return 0;
}

static int imx766_power_off(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct imx766 *imx766 = to_imx766(sd);

	clk_disable_unprepare(imx766->inclk);
	gpiod_set_value_cansleep(imx766->reset_gpio, 1);
	regulator_bulk_disable(ARRAY_SIZE(imx766_supply_names),
			       imx766->supplies);
	return 0;
}

static int imx766_init_controls(struct imx766 *imx766)
{
	struct v4l2_fwnode_device_properties props;
	struct v4l2_ctrl_handler *ctrl_hdlr = &imx766->ctrl_handler;
	const struct imx766_mode *mode = imx766->cur_mode;
	u32 lpfr = mode->vblank + mode->height;
	int ret;

	ret = v4l2_ctrl_handler_init(ctrl_hdlr, 8);
	if (ret)
		return ret;

	ctrl_hdlr->lock = &imx766->mutex;

	imx766->exp_ctrl = v4l2_ctrl_new_std(ctrl_hdlr, &imx766_ctrl_ops,
					     V4L2_CID_EXPOSURE,
					     IMX766_EXPOSURE_MIN,
					     lpfr - IMX766_EXPOSURE_OFFSET,
					     IMX766_EXPOSURE_STEP,
					     IMX766_EXPOSURE_DEFAULT);
	imx766->again_ctrl = v4l2_ctrl_new_std(ctrl_hdlr, &imx766_ctrl_ops,
					       V4L2_CID_ANALOGUE_GAIN,
					       IMX766_AGAIN_MIN,
					       IMX766_AGAIN_MAX,
					       IMX766_AGAIN_STEP,
					       IMX766_AGAIN_DEFAULT);
	imx766->vblank_ctrl = v4l2_ctrl_new_std(ctrl_hdlr, &imx766_ctrl_ops,
						V4L2_CID_VBLANK,
						mode->vblank_min,
						mode->vblank_max,
						1, mode->vblank);
	imx766->pclk_ctrl = v4l2_ctrl_new_std(ctrl_hdlr, &imx766_ctrl_ops,
					      V4L2_CID_PIXEL_RATE,
					      mode->pclk, mode->pclk,
					      1, mode->pclk);
	imx766->link_freq_ctrl = v4l2_ctrl_new_int_menu(ctrl_hdlr,
							&imx766_ctrl_ops,
							V4L2_CID_LINK_FREQ,
							ARRAY_SIZE(link_freq) - 1,
							mode->link_freq_idx,
							link_freq);
	if (imx766->link_freq_ctrl)
		imx766->link_freq_ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;

	imx766->hblank_ctrl = v4l2_ctrl_new_std(ctrl_hdlr, &imx766_ctrl_ops,
						V4L2_CID_HBLANK,
						mode->hblank, mode->hblank,
						1, mode->hblank);
	if (imx766->hblank_ctrl)
		imx766->hblank_ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;

	if (ctrl_hdlr->error) {
		v4l2_ctrl_handler_free(ctrl_hdlr);
		return ctrl_hdlr->error;
	}

	ret = v4l2_fwnode_device_parse(imx766->dev, &props);
	if (ret)
		goto err_ctrl;

	ret = v4l2_ctrl_new_fwnode_properties(ctrl_hdlr, &imx766_ctrl_ops,
					      &props);
	if (ret)
		goto err_ctrl;

	v4l2_ctrl_cluster(2, &imx766->exp_ctrl);
	imx766->sd.ctrl_handler = ctrl_hdlr;
	return 0;

err_ctrl:
	v4l2_ctrl_handler_free(ctrl_hdlr);
	return ret;
}

static int imx766_probe(struct i2c_client *client)
{
	struct imx766 *imx766;
	int ret;

	imx766 = devm_kzalloc(&client->dev, sizeof(*imx766), GFP_KERNEL);
	if (!imx766)
		return -ENOMEM;

	imx766->dev = &client->dev;
	v4l2_i2c_subdev_init(&imx766->sd, client, &imx766_subdev_ops);
	imx766->sd.internal_ops = &imx766_internal_ops;

	ret = imx766_parse_hw_config(imx766);
	if (ret)
		return ret;

	mutex_init(&imx766->mutex);

	ret = imx766_power_on(imx766->dev);
	if (ret)
		goto err_mutex;

	ret = imx766_detect(imx766);
	if (ret)
		goto err_power_off;

	imx766->cur_mode = &supported_mode;

	ret = imx766_init_controls(imx766);
	if (ret)
		goto err_power_off;

	imx766->sd.flags |= V4L2_SUBDEV_FL_HAS_DEVNODE;
	imx766->sd.entity.function = MEDIA_ENT_F_CAM_SENSOR;
	v4l2_i2c_subdev_set_name(&imx766->sd, client, "imx766", NULL);

	imx766->pad.flags = MEDIA_PAD_FL_SOURCE;
	ret = media_entity_pads_init(&imx766->sd.entity, 1, &imx766->pad);
	if (ret)
		goto err_ctrl;

	ret = v4l2_async_register_subdev_sensor(&imx766->sd);
	if (ret < 0)
		goto err_entity;

	pm_runtime_set_active(imx766->dev);
	pm_runtime_enable(imx766->dev);
	pm_runtime_idle(imx766->dev);
	return 0;

err_entity:
	media_entity_cleanup(&imx766->sd.entity);
err_ctrl:
	v4l2_ctrl_handler_free(imx766->sd.ctrl_handler);
err_power_off:
	imx766_power_off(imx766->dev);
err_mutex:
	mutex_destroy(&imx766->mutex);
	return ret;
}

static void imx766_remove(struct i2c_client *client)
{
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct imx766 *imx766 = to_imx766(sd);

	v4l2_async_unregister_subdev(sd);
	media_entity_cleanup(&sd->entity);
	v4l2_ctrl_handler_free(sd->ctrl_handler);
	pm_runtime_disable(&client->dev);
	if (!pm_runtime_status_suspended(&client->dev))
		imx766_power_off(&client->dev);
	pm_runtime_set_suspended(&client->dev);
	mutex_destroy(&imx766->mutex);
}

static const struct dev_pm_ops imx766_pm_ops = {
	SET_RUNTIME_PM_OPS(imx766_power_off, imx766_power_on, NULL)
};

static const struct of_device_id imx766_of_match[] = {
	{ .compatible = "sony,imx766" },
	{ }
};
MODULE_DEVICE_TABLE(of, imx766_of_match);

static struct i2c_driver imx766_driver = {
	.probe = imx766_probe,
	.remove = imx766_remove,
	.driver = {
		.name = "imx766",
		.pm = &imx766_pm_ops,
		.of_match_table = imx766_of_match,
	},
};
module_i2c_driver(imx766_driver);

MODULE_DESCRIPTION("Sony IMX766 C-PHY camera sensor driver");
MODULE_LICENSE("GPL");
