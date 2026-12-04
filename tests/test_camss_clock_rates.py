# SPDX-License-Identifier: GPL-3.0-only
"""Check CAMSS clock tables and range ownership without compiling the kernel."""

import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATCH_NAME = "0017-camss-sm8250-shared-clock-rates.patch"
PATCH = (ROOT / "kernel/patches" / PATCH_NAME).read_text()


def patch_sources(patch, before=False):
    """Read the combined diff's separate C files, including context."""
    sources = {}
    prefix = "-" if before else "+"
    for match in re.finditer(
            r"^diff --git a/\S+ b/(\S+)\n(.*?)(?=^diff --git|\Z)",
            patch, re.M | re.S):
        lines = [line[1:] for line in match[2].splitlines()
                 if line.startswith((" ", prefix))
                 and not line.startswith(("---", "+++"))]
        source = "\n".join(lines)
        sources[Path(match[1]).name] = re.sub(
            r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
    return sources


SOURCES = patch_sources(PATCH)


def block(source, pattern):
    match = re.search(pattern + r"\s*\{", source)
    if match is None:
        raise AssertionError(f"Missing source block for {pattern}")
    start, depth = match.end(), 1
    for end in range(start, len(source)):
        depth += (source[end] == "{") - (source[end] == "}")
        if not depth:
            return source[start:end]
    raise AssertionError(f"Incomplete source block for {pattern}")


def body(name):
    source = block(SOURCES["camss-vfe.c"],
                   r"\b" + name + r"\([^;{}]*\)")
    return re.sub(r"\s+", " ", source).strip()


def clock_resources(table):
    source = block(SOURCES["camss.c"], r"\b" + table + r"\[\]\s*=")
    resources = []
    depth, start = 0, 0
    for end, character in enumerate(source):
        if character == "{":
            if depth == 0:
                start = end + 1
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                entry = source[start:end]
                names = re.findall(r'"([^"]+)"', block(entry, r"\.clock\s*="))
                groups = re.findall(r"\{([^{}]*)\}",
                                    block(entry, r"\.clock_rate\s*="))
                rates = [tuple(int(value.strip()) for value in group.split(",")
                               if value.strip()) for group in groups]
                if len(names) != len(rates) or len(names) != len(set(names)):
                    raise AssertionError(f"Misaligned clock names/rates in {table}")
                resources.append(dict(zip(names, rates)))
    if len(resources) != 4:
        raise AssertionError(f"Expected four resources in {table}")
    return resources


def clock_names(function, vfe_id):
    source = body(function)
    formatted = {match[1]: match[2] % vfe_id for match in re.finditer(
        r'snprintf\((\w+), sizeof\(\1\), "([^"]+)", vfe->id\);', source)}
    expression = re.search(r"return \((.*?)\);", source)
    if expression is None:
        raise AssertionError(f"Missing clock matcher return in {function}")
    names = set()
    for term in expression[1].split(" || "):
        match = re.fullmatch(r'!strcmp\(clock->name, ("[^"]+"|\w+)\)', term)
        if match is None:
            raise AssertionError(f"Review changed clock matcher {term}")
        name = match[1]
        names.add(name[1:-1] if name.startswith('"') else formatted[name])
    return names


def selected_level(levels, minimum, core):
    """Evaluate the source selector after checking its supported branches."""
    source = body("vfe_set_clock_rates")
    selector = re.search(
        r"for \(j = 0; j < clock->nfreqs; j\+\+\) "
        r"if \(min_rate (<|<=) clock->freq\[j\]\) break;", source)
    if selector is None:
        raise AssertionError("Review changed VFE clock level selection")
    overflow = block(source, r"if \(j == clock->nfreqs\)")
    overflow = re.sub(r"dev_err\([^;]*\);", "", overflow)
    overflow = re.sub(r"\s+", " ", overflow).strip()
    if not re.fullmatch(
            r"if \(vfe_match_core_clock_name\(vfe, clock\)\) "
            r"\{ return -EINVAL; \} j = clock->nfreqs - 1;", overflow):
        raise AssertionError("Core overspeed must fail; auxiliary clocks must clamp")
    if "if (min_rate == 0) j = clock->nfreqs - 1;" not in source:
        raise AssertionError("Missing highest-level fallback without a pixel rate")
    for level in levels:
        accepts = minimum < level if selector[1] == "<" else minimum <= level
        if accepts:
            return levels[-1] if minimum == 0 else level
    if core:
        raise ValueError("VFE core overspeed")
    return levels[-1]


class CamssClockRates(unittest.TestCase):
    def test_patch_is_registered_in_the_staging_stack(self):
        tree = ast.parse((ROOT / "tools/stage_mainline_kernel.py").read_text())
        stacks = [ast.literal_eval(node.value) for node in tree.body
                  if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "PATCHES"
                          for target in node.targets)]
        self.assertEqual(len(stacks), 1)
        self.assertEqual(stacks[0].count(PATCH_NAME), 1)

    def test_camnoc_branch_has_effective_provider_supported_levels(self):
        for index, clocks in enumerate(clock_resources("vfe_res_8250")):
            with self.subTest(vfe=index):
                self.assertNotIn("camnoc_axi_src", clocks)
                self.assertEqual(clocks.get("camnoc_axi"), (300000000, 400000000),
                                 "CAMNOC branch must request 300/400 MHz")
                self.assertEqual(clocks["slow_ahb_src"], (19200000, 80000000))
                self.assertEqual(clocks["cpas_ahb"], (19200000,))

    def test_csid_only_enables_shared_core_and_areg_clocks(self):
        csids = clock_resources("csid_res_8250")
        vfes = clock_resources("vfe_res_8250")
        for index, clocks in enumerate(csids):
            core = f"vfe{index}" if index < 2 else "vfe_lite"
            with self.subTest(csid=index):
                self.assertEqual(clocks[core], (0,),
                                 "CSID must not lower a running VFE core")
                if index < 2:
                    self.assertEqual(clocks[f"vfe{index}_areg"], (0,),
                                     "AREG rate must be owned by the VFE")
                self.assertEqual(list(clocks.values())[:2],
                                 [(400000000,), (400000000,)])
        for index, clocks in enumerate(vfes):
            with self.subTest(vfe=index):
                if index < 2:
                    self.assertEqual(clocks[f"vfe{index}_areg"], (400000000,))
                    self.assertEqual(clocks[f"vfe{index}"],
                                     (350000000, 475000000, 576000000, 680000000),
                                     "Sensorless fallback must fit the 680 MHz provider")
                else:
                    self.assertEqual(clocks["vfe_lite"], (400000000, 480000000))

    def test_core_overspeed_and_auxiliary_clamp_are_distinct(self):
        for index in (0, 3):
            with self.subTest(vfe=index):
                cores = {f"vfe{index}", f"vfe_lite{index}", "vfe_lite"}
                self.assertEqual(clock_names("vfe_match_core_clock_name", index), cores)
                self.assertEqual(clock_names("vfe_match_clock_names", index),
                                 cores | {f"vfe{index}_areg",
                                          "camnoc_axi", "camnoc_rt_axi"})
        clocks = clock_resources("vfe_res_8250")[0]
        with self.assertRaisesRegex(ValueError, "core overspeed"):
            selected_level(clocks["vfe0"], 681000000, core=True)
        self.assertEqual(selected_level(clocks["camnoc_axi"], 681000000, core=False),
                         400000000)
        self.assertEqual(selected_level(clocks["vfe0_areg"], 681000000, core=False),
                         400000000)

    def test_largest_line_demand_is_shared_by_set_and_check(self):
        source = body("vfe_get_min_clock_rate")
        self.assertIn("u64 min_rate = 0;", source)
        self.assertRegex(source, r"if \(camss_get_pixel_clock\("
                         r"&vfe->line\[i\]\.subdev\.entity, &pixel_clock\[i\]\)\) "
                         r"pixel_clock\[i\] = 0;")
        self.assertRegex(source, r"if \(i == VFE_LINE_PIX\) "
                         r"\{ tmp = pixel_clock\[i\]; \} else \{.*"
                         r"camss_format_get_bpp\(.*"
                         r"tmp = pixel_clock\[i\] \* bpp / 64; \}")
        self.assertRegex(source, r"if \(min_rate < tmp\) min_rate = tmp; \} "
                         r"camss_add_clock_margin\(&min_rate\); return min_rate;")
        self.assertEqual(source.count("camss_add_clock_margin("), 1)
        for name in ("vfe_set_clock_rates", "vfe_check_clock_rates"):
            with self.subTest(function=name):
                function = body(name)
                self.assertEqual(function.count("vfe_get_min_clock_rate(vfe)"), 1)
                self.assertLess(function.index("vfe_get_min_clock_rate(vfe)"),
                                function.index("for (i = 0;"))

    def test_sensor_and_tpg_select_reachable_levels(self):
        clocks = clock_resources("vfe_res_8250")[0]
        for sensor in ("imx766", "ov32b40"):
            source = (ROOT / "kernel/drivers/media-i2c" / f"{sensor}.c").read_text()
            pixel_clock = re.search(r"\.pclk\s*=\s*(\d+)ULL", source)
            self.assertIsNotNone(pixel_clock, f"Missing public {sensor} pixel rate")
            minimum = int(pixel_clock[1]) * 10 // 64 * 105 // 100
            with self.subTest(sensor=sensor):
                self.assertEqual(selected_level(clocks["vfe0"], minimum, core=True),
                                 350000000)
                self.assertEqual(selected_level(clocks["camnoc_axi"], minimum, core=False),
                                 300000000)
        # An unlinked test generator has no sensor pixel-rate control.
        for index, clocks in enumerate(clock_resources("vfe_res_8250")):
            core = f"vfe{index}" if index < 2 else "vfe_lite"
            with self.subTest(tpg_vfe=index):
                self.assertEqual(selected_level(clocks[core], 0, core=True),
                                 680000000 if index < 2 else 480000000)
                self.assertEqual(selected_level(clocks["camnoc_axi"], 0, core=False),
                                 400000000)

    def test_minimum_range_uses_nominal_level_and_returns_errors(self):
        source = body("vfe_set_clock_rates")
        self.assertIn("if (vfe_match_clock_names(vfe, clock) && "
                      "vfe_check_clock_levels(clock)) {", source)
        self.assertRegex(source,
                         r"rate = clk_round_rate\(clock->clk, clock->freq\[j\]\); "
                         r"if \(rate < 0\) \{.*?return -EINVAL; \} "
                         r"ret = clk_set_rate_range\(clock->clk, clock->freq\[j\], ULONG_MAX\); "
                         r"if \(ret < 0\) \{.*?return ret; \}")
        self.assertEqual(source.count("clk_set_rate_range("), 1)
        self.assertNotIn("clk_set_rate(", source)

    def test_running_vfe_checks_core_demand_and_clamped_auxiliary_demand(self):
        source = body("vfe_check_clock_rates")
        auxiliary = block(source, r"if \(!vfe_match_core_clock_name\(vfe, clock\)\)")
        self.assertRegex(auxiliary, r"max_rate = clk_round_rate\(clock->clk, "
                         r"clock->freq\[clock->nfreqs - 1\]\); "
                         r"if \(max_rate < 0\) return max_rate; "
                         r"req_rate = min_t\(u64, min_rate, max_rate\);")
        self.assertEqual(source.count("req_rate = min_rate;"), 1)
        self.assertEqual(source.count("req_rate = min_t("), 1)
        self.assertRegex(source, r"rate = clk_get_rate\(clock->clk\); "
                         r"if \(rate < req_rate\) return -EBUSY;")
        self.assertNotRegex(source, r"\bclk_(?:set|drop)_")

    def test_release_preserves_other_consumers_minimum_ranges(self):
        source = body("vfe_release_clock_rates")
        self.assertRegex(source,
                         r"if \(!vfe_match_clock_names\(vfe, clock\) \|\| "
                         r"!vfe_check_clock_levels\(clock\)\) continue; "
                         r"clk_drop_range\(clock->clk\); "
                         r"rate = clk_round_rate\(clock->clk, clock->freq\[0\]\); "
                         r"if \(rate > 0\) clk_set_rate\(clock->clk, rate\);")
        self.assertEqual(source.count("clk_drop_range("), 1)
        self.assertEqual(source.count("clk_set_rate("), 1)
        request = re.search(r"clk_set_rate_range\(clock->clk, ([^,]+), ULONG_MAX\)",
                            body("vfe_set_clock_rates"))
        self.assertIsNotNone(request)
        levels = clock_resources("vfe_res_8250")[0]["camnoc_axi"]
        first = selected_level(levels, 350000000, core=False)
        nominal = selected_level(levels, 200000000, core=False)
        # Rounding sees both consumers, but each range must retain its own floor.
        rounded = max(first, nominal)
        floors = {"first": first,
                  "remaining": {"clock->freq[j]": nominal, "rate": rounded}[request[1]]}
        self.assertEqual(max(floors.values()), 400000000)
        del floors["first"]
        self.assertEqual(max(levels[0], *floors.values()), 300000000,
                         "Dropping the 400 MHz consumer must restore the 300 MHz request")

    def test_partial_power_on_and_last_put_release_ranges(self):
        get = body("vfe_get")
        first_get = block(get, r"if \(vfe->power_count == 0\)")
        for call in (r"vfe_set_clock_rates\(vfe\)",
                     r"camss_enable_clocks\([^;]+\)"):
            with self.subTest(failure=call):
                self.assertRegex(first_get, r"ret = " + call +
                                 r"; if \(ret < 0\) goto error_release_rates;")
        self.assertRegex(first_get, r"ret = vfe_reset\(vfe\); "
                         r"if \(ret < 0\) goto error_reset;")
        self.assertRegex(get,
                         r"error_reset: camss_disable_clocks\([^;]+\); "
                         r"error_release_rates: vfe_release_clock_rates\(vfe\); "
                         r"pm_runtime_put_sync\([^;]+\); "
                         r"error_domain_off: vfe->res->hw_ops->pm_domain_off\(vfe\); "
                         r"error_pm_domain: mutex_unlock\(&vfe->power_lock\); return ret;")
        self.assertRegex(get, r"\} else \{ ret = vfe_check_clock_rates\(vfe\); "
                         r"if \(ret < 0\) goto error_pm_domain; \} vfe->power_count\+\+;")
        self.assertEqual(get.count("vfe_release_clock_rates(vfe)"), 1)
        put = body("vfe_put")
        last_put = block(put, r"else if \(vfe->power_count == 1\)")
        self.assertRegex(last_put, r"camss_disable_clocks\([^;]+\); "
                         r"vfe_release_clock_rates\(vfe\); pm_runtime_put_sync\([^;]+\); "
                         r"vfe->res->hw_ops->pm_domain_off\(vfe\);")
        self.assertEqual(put.count("vfe_release_clock_rates(vfe)"), 1)
        self.assertRegex(put, r"if \(vfe->power_count == 0\) \{[^{}]*goto exit;")
        self.assertRegex(put, r"\} vfe->power_count--; exit: "
                         r"mutex_unlock\(&vfe->power_lock\);$")


if __name__ == "__main__":
    unittest.main()
