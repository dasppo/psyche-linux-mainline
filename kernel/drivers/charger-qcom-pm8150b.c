// SPDX-License-Identifier: GPL-2.0-only
/*
 * Copyright (c) 2024, Teguh Sobirin <teguh@sobir.in>.
 * Copyright (c) 2026, psyche-mainline-linux contributors.
 *
 * Qualcomm PM8150B SMB5 Switch-Mode Battery Charger driver for Xiaomi 12X (psyche).
 * Derived from qcom_smbx / qcom_pm8150b_charger with strict SMB5 register scaling:
 *   - SMB5 FLOAT_VOLTAGE_CFG (0x1070): 3.60 V base + 10 mV/LSB, hard-clamped <= 4.48 V.
 *   - Leaves Type-C (0x1500) and OTG VBUS (0x1100) registers solely to pm8150b_typec/vbus.
 *   - Exposes upstream POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR (auto / inhibit-charge).
 */

#include <linux/bits.h>
#include <linux/devm-helpers.h>
#include <linux/iio/consumer.h>
#include <linux/interrupt.h>
#include <linux/kernel.h>
#include <linux/minmax.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_wakeirq.h>
#include <linux/power_supply.h>
#include <linux/regmap.h>
#include <linux/types.h>
#include <linux/workqueue.h>

/* clang-format off */
#define BATTERY_CHARGER_STATUS_1			0x06
#define BATTERY_CHARGER_STATUS_MASK			GENMASK(2, 0)

#define BATTERY_CHARGER_STATUS_2			0x07
#define VBATT_GTET_INHIBIT_BIT				BIT(5)
#define CHARGER_ERROR_STATUS_BAT_OV_BIT			BIT(1)

#define BATTERY_CHARGER_STATUS_7_REG			0x0D
#define BAT_TEMP_STATUS_HOT_SOFT_BIT			BIT(5)
#define BAT_TEMP_STATUS_COLD_SOFT_BIT			BIT(4)
#define BAT_TEMP_STATUS_TOO_HOT_BIT			BIT(3)
#define BAT_TEMP_STATUS_TOO_COLD_BIT			BIT(2)

#define CHARGING_ENABLE_CMD				0x42
#define CHARGING_ENABLE_CMD_BIT				BIT(0)

#define PRE_CHARGE_CURRENT_CFG				0x60
#define PRE_CHARGE_CURRENT_SETTING_MASK			GENMASK(2, 0)

#define FAST_CHARGE_CURRENT_CFG				0x61
#define FAST_CHARGE_CURRENT_SETTING_MASK		GENMASK(7, 0)

#define FLOAT_VOLTAGE_CFG				0x70
#define FLOAT_VOLTAGE_SETTING_MASK			GENMASK(7, 0)

#define CHARGE_RCHG_SOC_THRESHOLD_CFG_REG		0x7D
#define CHARGE_RCHG_SOC_THRESHOLD_CFG_MASK		GENMASK(7, 0)

#define AICL_STATUS					0x108
#define AICL_INPUT_CURRENT_LIMIT_MASK			GENMASK(7, 0)

#define APSD_STATUS					0x307
#define APSD_DTC_STATUS_DONE_BIT			BIT(0)

#define APSD_RESULT_STATUS				0x308
#define APSD_RESULT_STATUS_MASK				GENMASK(6, 0)
#define QC_3P0_BIT					BIT(6)
#define QC_2P0_BIT					BIT(5)
#define FLOAT_CHARGER_BIT				BIT(4)
#define DCP_CHARGER_BIT					BIT(3)
#define CDP_CHARGER_BIT					BIT(2)
#define OCP_CHARGER_BIT					BIT(1)
#define SDP_CHARGER_BIT					BIT(0)

#define USBIN_INT_RT_STS_OFFSET				0x310
#define USBIN_PLUGIN_RT_STS_BIT				BIT(4)

#define USBIN_CMD_IL					0x340
#define USBIN_SUSPEND_BIT				BIT(0)

#define CMD_APSD					0x341
#define APSD_RERUN_BIT					BIT(0)

#define CMD_ICL_OVERRIDE				0x342
#define ICL_OVERRIDE_BIT				BIT(0)

#define TYPE_C_CFG					0x358
#define BC1P2_START_ON_CC_BIT				BIT(7)

#define USBIN_OPTIONS_1_CFG				0x362
#define BC1P2_SRC_DETECT_BIT				BIT(3)

#define USBIN_LOAD_CFG					0x365
#define ICL_OVERRIDE_AFTER_APSD_BIT			BIT(4)

#define USBIN_ICL_OPTIONS				0x366
#define USBIN_MODE_CHG_BIT				BIT(0)

#define USBIN_CURRENT_LIMIT_CFG				0x370
#define USBIN_CURRENT_LIMIT_MASK			GENMASK(7, 0)

#define USBIN_AICL_OPTIONS_CFG				0x380
#define SUSPEND_ON_COLLAPSE_USBIN_BIT			BIT(7)
#define USBIN_AICL_PERIODIC_RERUN_EN_BIT		BIT(4)
#define USBIN_AICL_ADC_EN_BIT				BIT(3)
#define USBIN_AICL_EN_BIT				BIT(2)

#define BARK_BITE_WDOG_PET				0x643
#define BARK_BITE_WDOG_PET_BIT				BIT(0)

#define WD_CFG						0x651
#define WATCHDOG_TRIGGER_AFP_EN_BIT			BIT(7)
#define BARK_WDOG_INT_EN_BIT				BIT(6)
#define BITE_WDOG_INT_EN_BIT				BIT(5)
#define WDOG_TIMER_EN_ON_PLUGIN_BIT			BIT(1)
#define WDOG_TIMER_EN_BIT				BIT(0)

#define SNARL_BARK_BITE_WD_CFG				0x653

#define AICL_RERUN_TIME_CFG				0x661
#define AICL_RERUN_TIME_MASK				GENMASK(1, 0)

/* Conservative initial USBIN limits (uA); writable up to PSYCHE_MAX_USBIN_UA */
#define SDP_CURRENT_UA					500000
#define CDP_CURRENT_UA					1500000
#define DCP_CURRENT_UA					1500000
#define PSYCHE_MAX_USBIN_UA				3000000
#define PSYCHE_INIT_FCC_UA				1500000

/* SMB5 represents USBIN/FCC current in 50 mA increments and FV in 10 mV from 3.60 V */
#define CURRENT_SCALE_FACTOR				50000
#define SMB5_FLOAT_VOLTAGE_MIN_UV			3600000
#define SMB5_FLOAT_VOLTAGE_MAX_UV			4480000
#define SMB5_FLOAT_VOLTAGE_STEP_UV			10000
/* clang-format on */

enum charger_status {
	INHIBIT_CHARGE = 0,
	TRICKLE_CHARGE,
	PRE_CHARGE,
	FULLON_CHARGE,
	TAPER_CHARGE,
	TERMINATE_CHARGE,
	PAUSE_CHARGE,
	DISABLE_CHARGE,
};

struct smb5_register {
	u16 addr;
	u8 mask;
	u8 val;
};

struct smb5_chip {
	struct device *dev;
	const char *name;
	unsigned int base;
	struct regmap *regmap;
	struct power_supply_battery_info *batt_info;

	struct delayed_work status_change_work;
	int cable_irq;

	struct iio_channel *usb_in_i_chan;
	struct iio_channel *usb_in_v_chan;

	struct power_supply *chg_psy;
	/* Serializes user requests, source detection and USB attach handling. */
	struct mutex current_limit_lock;
	unsigned int user_current_limit_ua;
	unsigned int charger_current_limit_ua;
};

static enum power_supply_property smb5_properties[] = {
	POWER_SUPPLY_PROP_MANUFACTURER,
	POWER_SUPPLY_PROP_MODEL_NAME,
	POWER_SUPPLY_PROP_CURRENT_MAX,
	POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_HEALTH,
	POWER_SUPPLY_PROP_ONLINE,
	POWER_SUPPLY_PROP_USB_TYPE,
	POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR,
};

static int smb5_get_prop_usb_online(struct smb5_chip *chip, int *val)
{
	unsigned int stat;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + USBIN_INT_RT_STS_OFFSET, &stat);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't read USBIN_RT_STS rc=%d\n", rc);
		return rc;
	}

	*val = (stat & USBIN_PLUGIN_RT_STS_BIT) ? 1 : 0;
	return 0;
}

static int smb5_apsd_get_charger_type(struct smb5_chip *chip, int *val)
{
	unsigned int apsd_stat, stat;
	int usb_online = 0;
	int rc;

	rc = smb5_get_prop_usb_online(chip, &usb_online);
	if (!usb_online) {
		*val = POWER_SUPPLY_USB_TYPE_UNKNOWN;
		return rc;
	}

	rc = regmap_read(chip->regmap, chip->base + APSD_STATUS, &apsd_stat);
	if (rc < 0)
		return rc;

	if (!(apsd_stat & APSD_DTC_STATUS_DONE_BIT))
		return -EAGAIN;

	rc = regmap_read(chip->regmap, chip->base + APSD_RESULT_STATUS, &stat);
	if (rc < 0)
		return rc;

	stat &= APSD_RESULT_STATUS_MASK;

	if (stat & CDP_CHARGER_BIT)
		*val = POWER_SUPPLY_USB_TYPE_CDP;
	else if (stat & (DCP_CHARGER_BIT | OCP_CHARGER_BIT | FLOAT_CHARGER_BIT |
			 QC_2P0_BIT | QC_3P0_BIT))
		*val = POWER_SUPPLY_USB_TYPE_DCP;
	else
		*val = POWER_SUPPLY_USB_TYPE_SDP;

	return 0;
}

static int smb5_get_charge_behaviour(struct smb5_chip *chip, int *val)
{
	unsigned int chg_en = 0;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + CHARGING_ENABLE_CMD, &chg_en);
	if (rc < 0)
		return rc;

	*val = (chg_en & CHARGING_ENABLE_CMD_BIT) ?
		POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO :
		POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE;
	return 0;
}

static int smb5_set_charge_behaviour(struct smb5_chip *chip, int val)
{
	u8 reg_val;

	switch (val) {
	case POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO:
		reg_val = CHARGING_ENABLE_CMD_BIT;
		break;
	case POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE:
		reg_val = 0;
		break;
	default:
		return -EINVAL;
	}

	return regmap_update_bits(chip->regmap, chip->base + CHARGING_ENABLE_CMD,
				  CHARGING_ENABLE_CMD_BIT, reg_val);
}

static int smb5_get_prop_status(struct smb5_chip *chip, int *val)
{
	unsigned char stat[2];
	int usb_online = 0;
	int rc;

	rc = smb5_get_prop_usb_online(chip, &usb_online);
	if (!usb_online) {
		*val = POWER_SUPPLY_STATUS_DISCHARGING;
		return rc;
	}

	rc = regmap_bulk_read(chip->regmap,
			      chip->base + BATTERY_CHARGER_STATUS_1, &stat, 2);
	if (rc < 0) {
		dev_err(chip->dev, "Failed to read charging status ret=%d\n", rc);
		return rc;
	}

	if (stat[1] & (VBATT_GTET_INHIBIT_BIT | CHARGER_ERROR_STATUS_BAT_OV_BIT)) {
		*val = POWER_SUPPLY_STATUS_NOT_CHARGING;
		return 0;
	}

	switch (stat[0] & BATTERY_CHARGER_STATUS_MASK) {
	case TRICKLE_CHARGE:
	case PRE_CHARGE:
	case FULLON_CHARGE:
	case TAPER_CHARGE:
		*val = POWER_SUPPLY_STATUS_CHARGING;
		return 0;
	case DISABLE_CHARGE:
	case PAUSE_CHARGE:
		*val = POWER_SUPPLY_STATUS_NOT_CHARGING;
		return 0;
	case TERMINATE_CHARGE:
	case INHIBIT_CHARGE:
		*val = POWER_SUPPLY_STATUS_FULL;
		return 0;
	default:
		*val = POWER_SUPPLY_STATUS_UNKNOWN;
		return 0;
	}
}

static inline int smb5_get_current_limit(struct smb5_chip *chip,
					 int *val)
{
	unsigned int raw;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + AICL_STATUS, &raw);

	if (rc >= 0)
		*val = (raw & AICL_INPUT_CURRENT_LIMIT_MASK) * CURRENT_SCALE_FACTOR;
	return rc;
}

static int smb5_get_input_current_limit(struct smb5_chip *chip, int *val)
{
	unsigned int raw;
	int rc;

	/* Read the programmed ceiling, independently of the AICL result. */
	rc = regmap_read(chip->regmap, chip->base + USBIN_CURRENT_LIMIT_CFG, &raw);
	if (rc >= 0)
		*val = (raw & USBIN_CURRENT_LIMIT_MASK) * CURRENT_SCALE_FACTOR;
	return rc;
}

/* Caller holds current_limit_lock across programming and readback. */
static int smb5_write_current_limit(struct smb5_chip *chip)
{
	unsigned int limit_ua;
	int applied_ua, rc;
	u8 raw;

	limit_ua = min(chip->user_current_limit_ua, chip->charger_current_limit_ua);
	raw = limit_ua / CURRENT_SCALE_FACTOR;
	rc = regmap_write(chip->regmap, chip->base + USBIN_CURRENT_LIMIT_CFG, raw);
	if (rc < 0)
		return rc;

	rc = smb5_get_input_current_limit(chip, &applied_ua);
	if (rc < 0)
		return rc;
	if (applied_ua != raw * CURRENT_SCALE_FACTOR)
		return -EIO;
	return 0;
}

static int smb5_set_current_limit(struct smb5_chip *chip, int val)
{
	unsigned int previous_ua;
	int rc, restore_rc;

	if (val < 0 || val > PSYCHE_MAX_USBIN_UA)
		return -EINVAL;

	mutex_lock(&chip->current_limit_lock);
	previous_ua = chip->user_current_limit_ua;
	chip->user_current_limit_ua = val;
	rc = smb5_write_current_limit(chip);
	/* A partial failure must not discard a requested lower ceiling. */
	if (rc < 0) {
		chip->user_current_limit_ua = min_t(unsigned int, previous_ua, val);
		restore_rc = smb5_write_current_limit(chip);
		if (restore_rc < 0)
			dev_err(chip->dev, "Couldn't restore USBIN ceiling: %d\n",
				restore_rc);
	}
	mutex_unlock(&chip->current_limit_lock);
	return rc;
}

static void smb5_status_change_work(struct work_struct *work)
{
	unsigned int charger_type = POWER_SUPPLY_USB_TYPE_UNKNOWN;
	unsigned int current_ua;
	int usb_online = 0;
	int count, rc;
	struct smb5_chip *chip;

	chip = container_of(work, struct smb5_chip, status_change_work.work);

	mutex_lock(&chip->current_limit_lock);
	rc = smb5_get_prop_usb_online(chip, &usb_online);
	if (rc < 0 || !usb_online)
		goto out;

	for (count = 0; count < 3; count++) {
		rc = smb5_apsd_get_charger_type(chip, &charger_type);
		if (rc != -EAGAIN)
			break;
		msleep(100);
	}

	if (rc < 0 && rc != -EAGAIN) {
		dev_err(chip->dev, "get charger type failed: %d\n", rc);
		goto out;
	}

	if (rc < 0) {
		regmap_update_bits(chip->regmap, chip->base + CMD_APSD,
				   APSD_RERUN_BIT, APSD_RERUN_BIT);
		schedule_delayed_work(&chip->status_change_work,
				      msecs_to_jiffies(1000));
		goto out;
	}

	switch (charger_type) {
	case POWER_SUPPLY_USB_TYPE_CDP:
		current_ua = CDP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_DCP:
		current_ua = DCP_CURRENT_UA;
		break;
	case POWER_SUPPLY_USB_TYPE_SDP:
	default:
		current_ua = SDP_CURRENT_UA;
		break;
	}

	chip->charger_current_limit_ua = current_ua;
	rc = smb5_write_current_limit(chip);
	if (rc < 0) {
		dev_err(chip->dev, "Couldn't apply USBIN current limit: %d\n", rc);
		goto out;
	}
	mutex_unlock(&chip->current_limit_lock);
	power_supply_changed(chip->chg_psy);
	return;

out:
	mutex_unlock(&chip->current_limit_lock);
}

static int smb5_get_iio_chan(struct smb5_chip *chip, struct iio_channel *chan,
			     int *val)
{
	int usb_online = 0;
	int rc;

	rc = smb5_get_prop_usb_online(chip, &usb_online);
	if (rc < 0)
		return rc;
	if (!usb_online) {
		*val = 0;
		return 0;
	}

	if (IS_ERR(chan))
		return PTR_ERR(chan);

	return iio_read_channel_processed(chan, val);
}

static int smb5_get_prop_health(struct smb5_chip *chip, int *val)
{
	int rc;
	unsigned int stat;

	rc = regmap_read(chip->regmap, chip->base + BATTERY_CHARGER_STATUS_2,
			 &stat);
	if (rc < 0)
		return rc;

	if (stat & CHARGER_ERROR_STATUS_BAT_OV_BIT) {
		*val = POWER_SUPPLY_HEALTH_OVERVOLTAGE;
		return 0;
	}

	rc = regmap_read(chip->regmap, chip->base + BATTERY_CHARGER_STATUS_7_REG,
			 &stat);
	if (rc < 0)
		return rc;

	if (stat & BAT_TEMP_STATUS_TOO_COLD_BIT)
		*val = POWER_SUPPLY_HEALTH_COLD;
	else if (stat & BAT_TEMP_STATUS_TOO_HOT_BIT)
		*val = POWER_SUPPLY_HEALTH_OVERHEAT;
	else if (stat & BAT_TEMP_STATUS_COLD_SOFT_BIT)
		*val = POWER_SUPPLY_HEALTH_COOL;
	else if (stat & BAT_TEMP_STATUS_HOT_SOFT_BIT)
		*val = POWER_SUPPLY_HEALTH_WARM;
	else
		*val = POWER_SUPPLY_HEALTH_GOOD;

	return 0;
}

static int smb5_get_property(struct power_supply *psy,
			     enum power_supply_property psp,
			     union power_supply_propval *val)
{
	struct smb5_chip *chip = power_supply_get_drvdata(psy);

	switch (psp) {
	case POWER_SUPPLY_PROP_MANUFACTURER:
		val->strval = "Qualcomm";
		return 0;
	case POWER_SUPPLY_PROP_MODEL_NAME:
		val->strval = chip->name;
		return 0;
	case POWER_SUPPLY_PROP_CURRENT_MAX:
		return smb5_get_current_limit(chip, &val->intval);
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
		return smb5_get_input_current_limit(chip, &val->intval);
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		return smb5_get_iio_chan(chip, chip->usb_in_i_chan, &val->intval);
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		return smb5_get_iio_chan(chip, chip->usb_in_v_chan, &val->intval);
	case POWER_SUPPLY_PROP_ONLINE:
		return smb5_get_prop_usb_online(chip, &val->intval);
	case POWER_SUPPLY_PROP_STATUS:
		return smb5_get_prop_status(chip, &val->intval);
	case POWER_SUPPLY_PROP_HEALTH:
		return smb5_get_prop_health(chip, &val->intval);
	case POWER_SUPPLY_PROP_USB_TYPE:
		return smb5_apsd_get_charger_type(chip, &val->intval);
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return smb5_get_charge_behaviour(chip, &val->intval);
	default:
		return -EINVAL;
	}
}

static int smb5_set_property(struct power_supply *psy,
			     enum power_supply_property psp,
			     const union power_supply_propval *val)
{
	struct smb5_chip *chip = power_supply_get_drvdata(psy);

	switch (psp) {
	case POWER_SUPPLY_PROP_CURRENT_MAX:
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
		return smb5_set_current_limit(chip, val->intval);
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return smb5_set_charge_behaviour(chip, val->intval);
	default:
		return -EINVAL;
	}
}

static int smb5_property_is_writable(struct power_supply *psy,
				     enum power_supply_property psp)
{
	switch (psp) {
	case POWER_SUPPLY_PROP_CURRENT_MAX:
	case POWER_SUPPLY_PROP_INPUT_CURRENT_LIMIT:
	case POWER_SUPPLY_PROP_CHARGE_BEHAVIOUR:
		return 1;
	default:
		return 0;
	}
}

static irqreturn_t smb5_handle_batt_overvoltage(int irq, void *data)
{
	struct smb5_chip *chip = data;
	unsigned int status;
	int rc;

	rc = regmap_read(chip->regmap, chip->base + BATTERY_CHARGER_STATUS_2,
			 &status);
	if (rc < 0) {
		dev_err_ratelimited(chip->dev,
				    "Couldn't read battery overvoltage status: %d\n", rc);
		power_supply_changed(chip->chg_psy);
		return IRQ_HANDLED;
	}

	if (status & CHARGER_ERROR_STATUS_BAT_OV_BIT) {
		dev_err(chip->dev, "battery overvoltage detected\n");
		power_supply_changed(chip->chg_psy);
	}

	return IRQ_HANDLED;
}

static irqreturn_t smb5_handle_usb_plugin(int irq, void *data)
{
	struct smb5_chip *chip = data;
	int rc;

	/* Use the SDP ceiling until the newly attached source is identified. */
	mutex_lock(&chip->current_limit_lock);
	chip->charger_current_limit_ua = SDP_CURRENT_UA;
	rc = smb5_write_current_limit(chip);
	mutex_unlock(&chip->current_limit_lock);
	if (rc < 0)
		dev_err(chip->dev, "Couldn't reset USBIN current limit: %d\n", rc);
	power_supply_changed(chip->chg_psy);
	schedule_delayed_work(&chip->status_change_work,
			      msecs_to_jiffies(1500));

	return IRQ_HANDLED;
}

static irqreturn_t smb5_handle_usb_icl_change(int irq, void *data)
{
	struct smb5_chip *chip = data;

	power_supply_changed(chip->chg_psy);
	return IRQ_HANDLED;
}

static irqreturn_t smb5_handle_wdog_bark(int irq, void *data)
{
	struct smb5_chip *chip = data;
	int rc;

	power_supply_changed(chip->chg_psy);

	rc = regmap_write(chip->regmap, chip->base + BARK_BITE_WDOG_PET,
			  BARK_BITE_WDOG_PET_BIT);
	if (rc < 0)
		dev_err(chip->dev, "Couldn't pet the dog rc=%d\n", rc);

	return IRQ_HANDLED;
}

static const struct power_supply_desc smb5_psy_desc = {
	.name = "pm8150b_charger",
	.type = POWER_SUPPLY_TYPE_USB,
	.usb_types = BIT(POWER_SUPPLY_USB_TYPE_SDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_CDP) |
		     BIT(POWER_SUPPLY_USB_TYPE_DCP) |
		     BIT(POWER_SUPPLY_USB_TYPE_UNKNOWN),
	.charge_behaviours = BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_AUTO) |
			     BIT(POWER_SUPPLY_CHARGE_BEHAVIOUR_INHIBIT_CHARGE),
	.properties = smb5_properties,
	.num_properties = ARRAY_SIZE(smb5_properties),
	.get_property = smb5_get_property,
	.set_property = smb5_set_property,
	.property_is_writeable = smb5_property_is_writable,
};

/*
 * Safe PM8150B SMB5 initialization:
 * Does NOT touch 0x1500 Type-C or 0x1100 OTG_CFG (owned by qcom_pmic_typec & vbus).
 */
static const struct smb5_register smb5_init_seq[] = {
	{ .addr = USBIN_CMD_IL, .mask = USBIN_SUSPEND_BIT, .val = 0 },
	{ .addr = AICL_RERUN_TIME_CFG, .mask = AICL_RERUN_TIME_MASK, .val = 0 },
	{ .addr = TYPE_C_CFG, .mask = BC1P2_START_ON_CC_BIT, .val = 0 },
	{ .addr = CHARGE_RCHG_SOC_THRESHOLD_CFG_REG,
	  .mask = CHARGE_RCHG_SOC_THRESHOLD_CFG_MASK,
	  .val = 98 },
	/* Set conservative initial fast-charge current (1.5 A) before enabling */
	{ .addr = FAST_CHARGE_CURRENT_CFG,
	  .mask = FAST_CHARGE_CURRENT_SETTING_MASK,
	  .val = PSYCHE_INIT_FCC_UA / CURRENT_SCALE_FACTOR },
	{ .addr = CHARGING_ENABLE_CMD,
	  .mask = CHARGING_ENABLE_CMD_BIT,
	  .val = CHARGING_ENABLE_CMD_BIT },
	{ .addr = USBIN_OPTIONS_1_CFG,
	  .mask = BC1P2_SRC_DETECT_BIT,
	  .val = BC1P2_SRC_DETECT_BIT },
	{ .addr = USBIN_ICL_OPTIONS,
	  .mask = USBIN_MODE_CHG_BIT,
	  .val = USBIN_MODE_CHG_BIT },
	{ .addr = CMD_ICL_OVERRIDE,
	  .mask = ICL_OVERRIDE_BIT,
	  .val = 0 },
	{ .addr = USBIN_LOAD_CFG,
	  .mask = ICL_OVERRIDE_AFTER_APSD_BIT,
	  .val = 0 },
	/* Disable SMB5 charger watchdog so host charging is controlled cleanly */
	{ .addr = SNARL_BARK_BITE_WD_CFG, .mask = 0xff, .val = 0 },
	{ .addr = WD_CFG,
	  .mask = WATCHDOG_TRIGGER_AFP_EN_BIT | BARK_WDOG_INT_EN_BIT |
		  BITE_WDOG_INT_EN_BIT | WDOG_TIMER_EN_ON_PLUGIN_BIT |
		  WDOG_TIMER_EN_BIT,
	  .val = 0 },
	{ .addr = USBIN_AICL_OPTIONS_CFG,
	  .mask = USBIN_AICL_PERIODIC_RERUN_EN_BIT | USBIN_AICL_ADC_EN_BIT |
		  USBIN_AICL_EN_BIT | SUSPEND_ON_COLLAPSE_USBIN_BIT,
	  .val = USBIN_AICL_PERIODIC_RERUN_EN_BIT | USBIN_AICL_ADC_EN_BIT |
		 USBIN_AICL_EN_BIT | SUSPEND_ON_COLLAPSE_USBIN_BIT },
};

static int smb5_init_hw(struct smb5_chip *chip)
{
	int rc, i;

	for (i = 0; i < ARRAY_SIZE(smb5_init_seq); i++) {
		rc = regmap_update_bits(chip->regmap,
					chip->base + smb5_init_seq[i].addr,
					smb5_init_seq[i].mask,
					smb5_init_seq[i].val);
		if (rc < 0)
			return dev_err_probe(chip->dev, rc,
					     "%s: init command %d failed\n",
					     __func__, i);
	}
	return 0;
}

static int smb5_init_irq(struct smb5_chip *chip, int *irq, const char *name,
			 irqreturn_t (*handler)(int irq, void *data))
{
	int irqnum;
	int rc;

	irqnum = platform_get_irq_byname(to_platform_device(chip->dev), name);
	if (irqnum < 0)
		return irqnum;

	rc = devm_request_threaded_irq(chip->dev, irqnum, NULL, handler,
				       IRQF_ONESHOT, name, chip);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc, "Couldn't request irq %s\n",
				     name);

	if (irq)
		*irq = irqnum;

	return 0;
}

static int smb5_probe(struct platform_device *pdev)
{
	struct power_supply_config supply_config = {};
	struct power_supply_desc *desc;
	struct smb5_chip *chip;
	int rc, irq, fv_uv, fv_sel;

	chip = devm_kzalloc(&pdev->dev, sizeof(*chip), GFP_KERNEL);
	if (!chip)
		return -ENOMEM;

	chip->dev = &pdev->dev;
	chip->name = pdev->name;
	mutex_init(&chip->current_limit_lock);
	/* Keep APSD conservative until userspace explicitly raises the user cap. */
	chip->user_current_limit_ua = SDP_CURRENT_UA;
	chip->charger_current_limit_ua = SDP_CURRENT_UA;

	chip->regmap = dev_get_regmap(pdev->dev.parent, NULL);
	if (!chip->regmap)
		return dev_err_probe(chip->dev, -ENODEV,
				     "failed to locate the regmap\n");

	rc = device_property_read_u32(chip->dev, "reg", &chip->base);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc,
				     "Couldn't read base address\n");

	chip->usb_in_v_chan = devm_iio_channel_get(chip->dev, "usb_in_v_div_16");
	if (IS_ERR(chip->usb_in_v_chan))
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_v_chan),
				     "Couldn't get usb_in_v_div_16 IIO channel\n");

	chip->usb_in_i_chan = devm_iio_channel_get(chip->dev, "usb_in_i_uv");
	if (IS_ERR(chip->usb_in_i_chan))
		return dev_err_probe(chip->dev, PTR_ERR(chip->usb_in_i_chan),
				     "Couldn't get usb_in_i_uv IIO channel\n");

	supply_config.drv_data = chip;
	supply_config.fwnode = pdev->dev.fwnode;

	desc = devm_kzalloc(chip->dev, sizeof(smb5_psy_desc), GFP_KERNEL);
	if (!desc)
		return -ENOMEM;
	memcpy(desc, &smb5_psy_desc, sizeof(smb5_psy_desc));
	desc->name = devm_kasprintf(chip->dev, GFP_KERNEL, "%s-charger",
				    (const char *)device_get_match_data(chip->dev));
	if (!desc->name)
		return -ENOMEM;

	chip->chg_psy = devm_power_supply_register(chip->dev, desc, &supply_config);
	if (IS_ERR(chip->chg_psy))
		return dev_err_probe(chip->dev, PTR_ERR(chip->chg_psy),
				     "failed to register power supply\n");

	rc = power_supply_get_battery_info(chip->chg_psy, &chip->batt_info);
	if (rc)
		return dev_err_probe(chip->dev, rc,
				     "Failed to get battery info\n");

	if (chip->batt_info->voltage_max_design_uv <= 0)
		return dev_err_probe(chip->dev, -EINVAL,
				     "Missing voltage-max-design-microvolt\n");

	/* Program SMB5 float voltage BEFORE enabling charger hardware */
	fv_uv = clamp_t(int, chip->batt_info->voltage_max_design_uv,
			SMB5_FLOAT_VOLTAGE_MIN_UV, SMB5_FLOAT_VOLTAGE_MAX_UV);
	fv_sel = (fv_uv - SMB5_FLOAT_VOLTAGE_MIN_UV) / SMB5_FLOAT_VOLTAGE_STEP_UV;
	rc = regmap_update_bits(chip->regmap, chip->base + FLOAT_VOLTAGE_CFG,
				FLOAT_VOLTAGE_SETTING_MASK, fv_sel);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc, "Couldn't set float voltage\n");

	dev_info(chip->dev, "SMB5 float voltage clamped to %d uV (sel=0x%02x)\n",
		 SMB5_FLOAT_VOLTAGE_MIN_UV + fv_sel * SMB5_FLOAT_VOLTAGE_STEP_UV,
		 fv_sel);

	mutex_lock(&chip->current_limit_lock);
	rc = smb5_write_current_limit(chip);
	if (!rc)
		rc = smb5_init_hw(chip);
	mutex_unlock(&chip->current_limit_lock);
	if (rc < 0)
		return rc;

	rc = devm_delayed_work_autocancel(chip->dev, &chip->status_change_work,
					  smb5_status_change_work);
	if (rc)
		return dev_err_probe(chip->dev, rc,
				     "Failed to init status change work\n");

	rc = smb5_init_irq(chip, &irq, "bat-ov", smb5_handle_batt_overvoltage);
	if (rc < 0)
		return rc;

	rc = smb5_init_irq(chip, &chip->cable_irq, "usbin-plugin",
			   smb5_handle_usb_plugin);
	if (rc < 0)
		return rc;

	rc = smb5_init_irq(chip, &irq, "usbin-icl-change",
			   smb5_handle_usb_icl_change);
	if (rc < 0)
		return rc;

	rc = smb5_init_irq(chip, &irq, "wdog-bark", smb5_handle_wdog_bark);
	if (rc < 0)
		return rc;

	devm_device_init_wakeup(chip->dev);
	rc = dev_pm_set_wake_irq(chip->dev, chip->cable_irq);
	if (rc < 0)
		return dev_err_probe(chip->dev, rc, "Couldn't set wake irq\n");

	platform_set_drvdata(pdev, chip);
	schedule_delayed_work(&chip->status_change_work, 0);

	return 0;
}

static const struct of_device_id smb5_match_id_table[] = {
	{ .compatible = "qcom,pm8150b-charger", .data = "pm8150b" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, smb5_match_id_table);

static struct platform_driver qcom_spmi_smb5 = {
	.probe = smb5_probe,
	.driver = {
		.name = "qcom-pm8150b-charger",
		.of_match_table = smb5_match_id_table,
	},
};

module_platform_driver(qcom_spmi_smb5);

MODULE_AUTHOR("Teguh Sobirin <teguh@sobir.in>");
MODULE_DESCRIPTION("Qualcomm PM8150B SMB5 Charger Driver");
MODULE_LICENSE("GPL");
