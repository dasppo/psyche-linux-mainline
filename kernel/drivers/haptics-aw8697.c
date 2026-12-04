// SPDX-License-Identifier: GPL-2.0-only
/*
 * Awinic AW8697 LRA Haptic Driver for Xiaomi 12X (psyche)
 *
 * Implemented cleanly against the AW8697 datasheet register map and mainline
 * input-ff memless rumble framework (modeled after drivers/input/misc/aw86927.c).
 */

#include <linux/bitfield.h>
#include <linux/bits.h>
#include <linux/delay.h>
#include <linux/gpio/consumer.h>
#include <linux/i2c.h>
#include <linux/input.h>
#include <linux/interrupt.h>
#include <linux/module.h>
#include <linux/pm.h>
#include <linux/regmap.h>
#include <linux/types.h>

#define AW8697_REG_ID			0x00
#define AW8697_CHIPID			0x97
#define AW8697_SOFTRST_VAL		0xaa

#define AW8697_REG_SYSINT		0x02
#define AW8697_SYSINT_BSTERR		BIT(7)
#define AW8697_SYSINT_OV		BIT(6)
#define AW8697_SYSINT_UVL		BIT(5)
#define AW8697_SYSINT_OC		BIT(2)
#define AW8697_SYSINT_OT		BIT(1)
#define AW8697_SYSINT_DONE		BIT(0)

#define AW8697_REG_SYSINTM		0x03
#define AW8697_SYSINTM_DEFAULT		0xff
#define AW8697_SYSINTM_ENABLE_FAULTS	(AW8697_SYSINTM_DEFAULT & \
					 ~(AW8697_SYSINT_BSTERR | \
					   AW8697_SYSINT_OV | \
					   AW8697_SYSINT_UVL | \
					   AW8697_SYSINT_OC | \
					   AW8697_SYSINT_OT))

#define AW8697_REG_SYSCTRL		0x04
#define AW8697_SYSCTRL_WAVDAT_MODE_MASK	GENMASK(7, 6)
#define AW8697_SYSCTRL_WAVDAT_24K	1
#define AW8697_SYSCTRL_EN_RAMINIT	BIT(5)
#define AW8697_SYSCTRL_PLAY_MODE_MASK	GENMASK(3, 2)
#define AW8697_SYSCTRL_PLAY_MODE_RAM	0
#define AW8697_SYSCTRL_BST_MODE		BIT(1)
#define AW8697_SYSCTRL_STANDBY		BIT(0)

#define AW8697_REG_GO			0x05
#define AW8697_GO_BIT			BIT(0)

#define AW8697_REG_WAVSEQ1		0x07
#define AW8697_REG_WAVSEQ2		0x08
#define AW8697_WAVSEQ_MASK		GENMASK(6, 0)

#define AW8697_REG_WAVLOOP1		0x0f
#define AW8697_WAVLOOP1_SEQ1_MASK	GENMASK(7, 4)
#define AW8697_WAVLOOP_INF		0x0f

#define AW8697_REG_DBGCTRL		0x20
#define AW8697_DBGCTRL_INTMODE_MASK	GENMASK(3, 2)
#define AW8697_DBGCTRL_INTMODE_POS_EDGE	2

#define AW8697_REG_BASE_ADDRH		0x21
#define AW8697_REG_BASE_ADDRL		0x22
#define AW8697_RAM_BASE_ADDR		0x0800

#define AW8697_REG_BSTCFG		0x34
#define AW8697_BSTCFG_PEAK_MASK		GENMASK(2, 0)
#define AW8697_BSTCFG_PEAK_2P5A		3

#define AW8697_REG_DATDBG		0x39
#define AW8697_GAIN_MAX			0x80

#define AW8697_REG_RAMADDRH		0x40
#define AW8697_REG_RAMADDRL		0x41
#define AW8697_REG_RAMDATA		0x42

struct aw8697_sram_header {
	u8 version;
	__be16 start_address;
	__be16 end_address;
} __packed;

/*
 * 170 Hz-compatible single-cycle sine wave at 24 kHz SRAM playback rate
 * (~141 samples; two's complement amplitude capped conservatively at +/-84).
 */
static const u8 aw8697_sine_wave[] = {
	0x00, 0x04, 0x07, 0x0b, 0x0f, 0x13, 0x16, 0x1a, 0x1d, 0x21, 0x24, 0x28,
	0x2b, 0x2e, 0x31, 0x34, 0x37, 0x3a, 0x3d, 0x3f, 0x42, 0x44, 0x46, 0x48,
	0x4a, 0x4c, 0x4d, 0x4f, 0x50, 0x51, 0x52, 0x53, 0x54, 0x54, 0x54, 0x54,
	0x54, 0x53, 0x52, 0x51, 0x50, 0x4f, 0x4d, 0x4c, 0x4a, 0x48, 0x46, 0x44,
	0x42, 0x3f, 0x3d, 0x3a, 0x37, 0x34, 0x31, 0x2e, 0x2b, 0x28, 0x24, 0x21,
	0x1d, 0x1a, 0x16, 0x13, 0x0f, 0x0b, 0x07, 0x04, 0x00, 0xfc, 0xf9, 0xf5,
	0xf1, 0xed, 0xea, 0xe6, 0xe3, 0xdf, 0xdc, 0xd8, 0xd5, 0xd2, 0xcf, 0xcc,
	0xc9, 0xc6, 0xc3, 0xc1, 0xbe, 0xbc, 0xba, 0xb8, 0xb6, 0xb4, 0xb3, 0xb1,
	0xb0, 0xaf, 0xae, 0xad, 0xac, 0xac, 0xac, 0xac, 0xac, 0xad, 0xae, 0xaf,
	0xb0, 0xb1, 0xb3, 0xb4, 0xb6, 0xb8, 0xba, 0xbc, 0xbe, 0xc1, 0xc3, 0xc6,
	0xc9, 0xcc, 0xcf, 0xd2, 0xd5, 0xd8, 0xdc, 0xdf, 0xe3, 0xe6, 0xea, 0xed,
	0xf1, 0xf5, 0xf9, 0xfc
};

static const struct aw8697_sram_header aw8697_sram_hdr = {
	.version = 0x01,
	.start_address = cpu_to_be16(AW8697_RAM_BASE_ADDR +
				     sizeof(struct aw8697_sram_header)),
	.end_address = cpu_to_be16(AW8697_RAM_BASE_ADDR +
				   sizeof(struct aw8697_sram_header) +
				   ARRAY_SIZE(aw8697_sine_wave) - 1),
};

struct aw8697_data {
	struct device *dev;
	struct regmap *regmap;
	struct input_dev *input_dev;
	struct gpio_desc *reset_gpio;
	struct work_struct play_work;
	u16 level;
};

static const struct regmap_config aw8697_regmap_config = {
	.reg_bits = 8,
	.val_bits = 8,
	.cache_type = REGCACHE_NONE,
	.max_register = 0x80,
};

static int aw8697_stop(struct aw8697_data *haptics)
{
	unsigned int val;
	int err;

	err = regmap_write(haptics->regmap, AW8697_REG_GO, 0);
	if (err)
		return err;

	err = regmap_read_poll_timeout(haptics->regmap, AW8697_REG_GO, val,
				       !(val & AW8697_GO_BIT), 1000, 50000);
	if (err)
		dev_dbg(haptics->dev, "GO clear timeout, forcing standby\n");

	return regmap_update_bits(haptics->regmap, AW8697_REG_SYSCTRL,
				  AW8697_SYSCTRL_STANDBY,
				  AW8697_SYSCTRL_STANDBY);
}

static int aw8697_play_ram(struct aw8697_data *haptics, u16 level)
{
	u8 gain;
	int err;

	err = regmap_write(haptics->regmap, AW8697_REG_GO, 0);
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_SYSCTRL,
				 AW8697_SYSCTRL_PLAY_MODE_MASK |
				 AW8697_SYSCTRL_BST_MODE |
				 AW8697_SYSCTRL_STANDBY,
				 FIELD_PREP(AW8697_SYSCTRL_PLAY_MODE_MASK,
					    AW8697_SYSCTRL_PLAY_MODE_RAM) |
				 AW8697_SYSCTRL_BST_MODE);
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_WAVSEQ1,
				 AW8697_WAVSEQ_MASK, 1);
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_WAVSEQ2,
				 AW8697_WAVSEQ_MASK, 0);
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_WAVLOOP1,
				 AW8697_WAVLOOP1_SEQ1_MASK,
				 FIELD_PREP(AW8697_WAVLOOP1_SEQ1_MASK,
					    AW8697_WAVLOOP_INF));
	if (err)
		return err;

	gain = clamp_t(u32, ((u32)level * AW8697_GAIN_MAX) / 0xffffU,
		       1, AW8697_GAIN_MAX);
	err = regmap_write(haptics->regmap, AW8697_REG_DATDBG, gain);
	if (err)
		return err;

	return regmap_write(haptics->regmap, AW8697_REG_GO, AW8697_GO_BIT);
}

static void aw8697_play_work(struct work_struct *work)
{
	struct aw8697_data *haptics =
		container_of(work, struct aw8697_data, play_work);
	u16 level = READ_ONCE(haptics->level);
	int err;

	if (level)
		err = aw8697_play_ram(haptics, level);
	else
		err = aw8697_stop(haptics);

	if (err)
		dev_err(haptics->dev, "haptics command failed: %d\n", err);
}

static int aw8697_haptics_play(struct input_dev *dev, void *data,
			       struct ff_effect *effect)
{
	struct aw8697_data *haptics = input_get_drvdata(dev);
	u16 level = effect->u.rumble.strong_magnitude;

	if (!level)
		level = effect->u.rumble.weak_magnitude;

	if (haptics->level == level)
		return 0;

	WRITE_ONCE(haptics->level, level);
	schedule_work(&haptics->play_work);
	return 0;
}

static void aw8697_close(struct input_dev *input)
{
	struct aw8697_data *haptics = input_get_drvdata(input);

	WRITE_ONCE(haptics->level, 0);
	cancel_work_sync(&haptics->play_work);
	aw8697_stop(haptics);
}

static void aw8697_hw_reset(struct aw8697_data *haptics)
{
	if (!haptics->reset_gpio)
		return;

	gpiod_set_value_cansleep(haptics->reset_gpio, 1);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(haptics->reset_gpio, 0);
	usleep_range(8000, 9000);
}

static int aw8697_ram_init(struct aw8697_data *haptics)
{
	u8 base_h = (AW8697_RAM_BASE_ADDR >> 8) & 0x1f;
	u8 base_l = AW8697_RAM_BASE_ADDR & 0xff;
	int err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_SYSCTRL,
				 AW8697_SYSCTRL_STANDBY |
				 AW8697_SYSCTRL_EN_RAMINIT,
				 AW8697_SYSCTRL_EN_RAMINIT);
	if (err)
		return err;

	usleep_range(1000, 1500);

	err = regmap_write(haptics->regmap, AW8697_REG_BASE_ADDRH, base_h);
	if (err)
		return err;
	err = regmap_write(haptics->regmap, AW8697_REG_BASE_ADDRL, base_l);
	if (err)
		return err;
	err = regmap_write(haptics->regmap, AW8697_REG_RAMADDRH, base_h);
	if (err)
		return err;
	err = regmap_write(haptics->regmap, AW8697_REG_RAMADDRL, base_l);
	if (err)
		return err;

	err = regmap_noinc_write(haptics->regmap, AW8697_REG_RAMDATA,
				 &aw8697_sram_hdr, sizeof(aw8697_sram_hdr));
	if (err)
		return err;

	err = regmap_noinc_write(haptics->regmap, AW8697_REG_RAMDATA,
				 aw8697_sine_wave, sizeof(aw8697_sine_wave));
	if (err)
		return err;

	return regmap_update_bits(haptics->regmap, AW8697_REG_SYSCTRL,
				  AW8697_SYSCTRL_EN_RAMINIT |
				  AW8697_SYSCTRL_STANDBY,
				  AW8697_SYSCTRL_STANDBY);
}

static irqreturn_t aw8697_irq(int irq, void *data)
{
	struct aw8697_data *haptics = data;
	unsigned int status;
	int err;

	err = regmap_read(haptics->regmap, AW8697_REG_SYSINT, &status);
	if (err)
		return IRQ_NONE;

	if (status & (AW8697_SYSINT_BSTERR | AW8697_SYSINT_OV |
		      AW8697_SYSINT_UVL | AW8697_SYSINT_OC |
		      AW8697_SYSINT_OT))
		dev_warn_ratelimited(haptics->dev,
				     "aw8697 fault IRQ: SYSINT=0x%02x\n",
				     status);

	return IRQ_HANDLED;
}

static int aw8697_probe(struct i2c_client *client)
{
	struct aw8697_data *haptics;
	unsigned int chip_id;
	int err;

	haptics = devm_kzalloc(&client->dev, sizeof(*haptics), GFP_KERNEL);
	if (!haptics)
		return -ENOMEM;

	haptics->dev = &client->dev;
	i2c_set_clientdata(client, haptics);
	INIT_WORK(&haptics->play_work, aw8697_play_work);

	haptics->regmap = devm_regmap_init_i2c(client, &aw8697_regmap_config);
	if (IS_ERR(haptics->regmap))
		return dev_err_probe(haptics->dev, PTR_ERR(haptics->regmap),
				     "failed to init regmap\n");

	haptics->reset_gpio = devm_gpiod_get_optional(haptics->dev, "reset",
						      GPIOD_OUT_HIGH);
	if (IS_ERR(haptics->reset_gpio))
		return dev_err_probe(haptics->dev, PTR_ERR(haptics->reset_gpio),
				     "failed to get reset gpio\n");

	aw8697_hw_reset(haptics);

	err = regmap_write(haptics->regmap, AW8697_REG_ID, AW8697_SOFTRST_VAL);
	if (err)
		return dev_err_probe(haptics->dev, err,
				     "failed software reset\n");
	usleep_range(3000, 3500);

	err = regmap_read(haptics->regmap, AW8697_REG_ID, &chip_id);
	if (err)
		return dev_err_probe(haptics->dev, err,
				     "failed to read chip id\n");

	if (chip_id != AW8697_CHIPID)
		return dev_err_probe(haptics->dev, -ENODEV,
				     "unexpected chip id 0x%02x\n", chip_id);

	err = regmap_update_bits(haptics->regmap, AW8697_REG_SYSCTRL,
				 AW8697_SYSCTRL_WAVDAT_MODE_MASK,
				 FIELD_PREP(AW8697_SYSCTRL_WAVDAT_MODE_MASK,
					    AW8697_SYSCTRL_WAVDAT_24K));
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_BSTCFG,
				 AW8697_BSTCFG_PEAK_MASK,
				 FIELD_PREP(AW8697_BSTCFG_PEAK_MASK,
					    AW8697_BSTCFG_PEAK_2P5A));
	if (err)
		return err;

	err = regmap_update_bits(haptics->regmap, AW8697_REG_DBGCTRL,
				 AW8697_DBGCTRL_INTMODE_MASK,
				 FIELD_PREP(AW8697_DBGCTRL_INTMODE_MASK,
					    AW8697_DBGCTRL_INTMODE_POS_EDGE));
	if (err)
		return err;

	err = regmap_write(haptics->regmap, AW8697_REG_SYSINTM,
			   AW8697_SYSINTM_DEFAULT);
	if (err)
		return err;

	err = aw8697_ram_init(haptics);
	if (err)
		return dev_err_probe(haptics->dev, err,
				     "failed to init aw8697 sram\n");

	if (client->irq > 0) {
		err = regmap_write(haptics->regmap, AW8697_REG_SYSINTM,
				   AW8697_SYSINTM_ENABLE_FAULTS);
		if (err)
			return err;

		err = devm_request_threaded_irq(haptics->dev, client->irq, NULL,
						aw8697_irq, IRQF_ONESHOT,
						"aw8697-haptics", haptics);
		if (err)
			return dev_err_probe(haptics->dev, err,
					     "failed to request irq\n");
	}

	haptics->input_dev = devm_input_allocate_device(haptics->dev);
	if (!haptics->input_dev)
		return -ENOMEM;

	haptics->input_dev->name = "aw8697-haptics";
	haptics->input_dev->close = aw8697_close;
	input_set_drvdata(haptics->input_dev, haptics);
	input_set_capability(haptics->input_dev, EV_FF, FF_RUMBLE);

	err = input_ff_create_memless(haptics->input_dev, NULL,
				      aw8697_haptics_play);
	if (err)
		return dev_err_probe(haptics->dev, err,
				     "failed to create ff device\n");

	err = input_register_device(haptics->input_dev);
	if (err)
		return dev_err_probe(haptics->dev, err,
				     "failed to register input device\n");

	dev_info(haptics->dev, "AW8697 LRA haptics ready (chip_id=0x%02x)\n",
		 chip_id);
	return 0;
}

static int aw8697_suspend(struct device *dev)
{
	struct aw8697_data *haptics = dev_get_drvdata(dev);

	WRITE_ONCE(haptics->level, 0);
	cancel_work_sync(&haptics->play_work);
	return aw8697_stop(haptics);
}

static DEFINE_SIMPLE_DEV_PM_OPS(aw8697_pm_ops, aw8697_suspend, NULL);

static const struct of_device_id aw8697_of_match[] = {
	{ .compatible = "awinic,aw8697" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, aw8697_of_match);

static struct i2c_driver aw8697_driver = {
	.driver = {
		.name = "aw8697-haptics",
		.of_match_table = aw8697_of_match,
		.pm = pm_sleep_ptr(&aw8697_pm_ops),
	},
	.probe = aw8697_probe,
};
module_i2c_driver(aw8697_driver);

MODULE_DESCRIPTION("Awinic AW8697 LRA Haptics Driver");
MODULE_LICENSE("GPL");
