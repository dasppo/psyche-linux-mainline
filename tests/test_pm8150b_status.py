# SPDX-License-Identifier: GPL-3.0-only
"""Check SMB5 status decoding and read-error guards without a compiler."""

from pathlib import Path
import re
import unittest


SOURCE = (Path(__file__).resolve().parents[1] /
          "kernel/drivers/charger-qcom-pm8150b.c").read_text()
CODE = re.sub(r"/\*.*?\*/|//[^\n]*", "", SOURCE, flags=re.S)


def body(name):
    match = re.search(r"\b" + name + r"\s*\([^;{}]*\)\s*\{", CODE)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, depth = match.end(), 1
    for end in range(start, len(CODE)):
        depth += (CODE[end] == "{") - (CODE[end] == "}")
        if not depth:
            return re.sub(r"\s+", " ", CODE[start:end]).strip()
    raise AssertionError(f"Unclosed function {name}")


def status_table():
    enum = re.search(r"enum charger_status\s*\{([^}]+)\}", CODE)
    if enum is None:
        raise AssertionError("Missing charger status encodings")
    encodings, value = {}, 0
    for entry in enum[1].split(","):
        if not entry.strip():
            continue
        item = re.fullmatch(r"\s*(\w+)\s*(?:=\s*(0x[\da-fA-F]+|\d+))?\s*", entry)
        if item is None:
            raise AssertionError(f"Unsupported status encoding {entry}")
        if item[2] is not None:
            value = int(item[2], 0)
        encodings[item[1]] = value
        value += 1

    source = body("smb5_get_prop_status")
    switch = re.search(r"switch \(stat\[0\] & BATTERY_CHARGER_STATUS_MASK\) \{(.*)\}$",
                       source)
    if switch is None:
        raise AssertionError("Missing masked status decoding")
    table = {}
    for cases, result in re.findall(
            r"((?:case \w+: )+)\*val = (POWER_SUPPLY_STATUS_\w+); return 0;", switch[1]):
        for name in re.findall(r"case (\w+):", cases):
            encoding = encodings[name]
            if encoding in table:
                raise AssertionError(f"Duplicate status encoding {encoding}")
            table[encoding] = result.removeprefix("POWER_SUPPLY_STATUS_")
    return table


class PM8150BStatusTests(unittest.TestCase):
    def test_automatic_inhibit_encoding_reports_full(self):
        self.assertEqual(status_table().get(0), "FULL")

    def test_pause_encoding_reports_not_charging(self):
        self.assertEqual(status_table().get(6), "NOT_CHARGING")

    def test_active_terminated_and_disabled_encodings(self):
        table = status_table()
        self.assertEqual(set(table), set(range(8)))
        for raw, expected in ((1, "CHARGING"), (2, "CHARGING"),
                              (3, "CHARGING"), (4, "CHARGING"),
                              (5, "FULL"), (7, "NOT_CHARGING")):
            with self.subTest(raw=raw):
                self.assertEqual(table[raw], expected)

    def test_status_property_reads_the_smb5_status_register(self):
        self.assertRegex(CODE, r"#define BATTERY_CHARGER_STATUS_1\s+0x06\b")
        self.assertRegex(CODE, r"#define BATTERY_CHARGER_STATUS_MASK\s+GENMASK\(2, 0\)")
        self.assertIn("case POWER_SUPPLY_PROP_STATUS: "
                      "return smb5_get_prop_status(chip, &val->intval);",
                      body("smb5_get_property"))
        self.assertIn("regmap_bulk_read(chip->regmap, "
                      "chip->base + BATTERY_CHARGER_STATUS_1, &stat, 2)",
                      body("smb5_get_prop_status"))

    def test_online_read_errors_propagate_before_status_decoding(self):
        online = body("smb5_get_prop_usb_online")
        self.assertRegex(online, r"rc = regmap_read\([^;]+; if \(rc < 0\) \{ "
                                 r"dev_err\([^;]+; return rc; \} \*val =")
        status = body("smb5_get_prop_status")
        self.assertIn("int usb_online = 0;", status)
        self.assertIn("rc = smb5_get_prop_usb_online(chip, &usb_online); "
                      "if (!usb_online) { *val = POWER_SUPPLY_STATUS_DISCHARGING; "
                      "return rc; } rc = regmap_bulk_read(", status)

    def test_status_read_errors_propagate_before_using_status_bytes(self):
        self.assertRegex(body("smb5_get_prop_status"),
                         r"rc = regmap_bulk_read\([^;]+; if \(rc < 0\) \{ "
                         r"dev_err\([^;]+; return rc; \} if \(stat\[1\]")

    def test_overvoltage_remains_not_charging_before_state_decoding(self):
        status = body("smb5_get_prop_status")
        self.assertRegex(status,
                         r"if \(stat\[1\] & \(VBATT_GTET_INHIBIT_BIT \| "
                         r"CHARGER_ERROR_STATUS_BAT_OV_BIT\)\) \{ "
                         r"\*val = POWER_SUPPLY_STATUS_NOT_CHARGING; return 0; \} switch")

    def test_charge_behaviour_reports_command_read_errors(self):
        self.assertRegex(body("smb5_get_charge_behaviour"),
                         r"rc = regmap_read\(chip->regmap, "
                         r"chip->base \+ CHARGING_ENABLE_CMD, &chg_en\); "
                         r"if \(rc < 0\) return rc; \*val =")
        self.assertTrue(body("smb5_set_charge_behaviour").endswith(
            "return regmap_update_bits(chip->regmap, chip->base + CHARGING_ENABLE_CMD, "
            "CHARGING_ENABLE_CMD_BIT, reg_val);"))


if __name__ == "__main__":
    unittest.main()
