"""Uncovered input shapes for the AMD SMI edge-temperature sentinel (issue #24 family).

The rule in amdsmi.py: an edge critical limit of exactly zero means the sensor is unsupported,
so the current reading is unknown (None), never 0; a measured current of 0 with a supported
(nonzero) limit stays 0. The covered shapes live in test_core.py
(test_amdsmi_matches_pci_and_handles_partial_metrics keeps the value when the wrapper's
enum has no CRITICAL; test_amdsmi_unsupported_sensor_and_power_cap_do_not_hide_valid_zeros
covers limit==0 -> None and CURRENT=0 with a supported limit -> 0).

These fixtures demonstrate parser behavior for shapes no existing test exercises. They do
not establish what a real device reports; that needs hardware.
"""
from __future__ import annotations

import math
import unittest
from types import SimpleNamespace

from gputaskman.amdsmi import AmdSmi
from gputaskman.collector import Snapshot
from gputaskman.dxgi import Adapter
from gputaskman.report import to_dict

GiB = 1 << 30


def amd_adapter():
    return Adapter(1, "AMD", 0x1002, 8 * GiB, 0, False, (3, 0, 0))


def api_with_temp(metric):
    """Minimal AMD SMI wrapper stub: one GPU at 0000:03:00.0; the temp metric delegates to `metric`."""
    return SimpleNamespace(
        amdsmi_init=lambda: None, amdsmi_shut_down=lambda: None,
        amdsmi_get_processor_handles=lambda: ["gpu"],
        amdsmi_get_gpu_device_bdf=lambda h: "0000:03:00.0",
        AmdSmiTemperatureType=SimpleNamespace(EDGE=1),
        AmdSmiTemperatureMetric=SimpleNamespace(CURRENT=1, CRITICAL=2),
        amdsmi_get_temp_metric=metric,
    )


class EdgeTemperatureSentinelTests(unittest.TestCase):
    def test_critical_call_returning_none_keeps_the_measured_current(self):
        # The wrapper returns None for CRITICAL (limit unverifiable) and reports a current
        # temperature. The zero-limit rule cannot fire, so the measured value is kept and no
        # unsupported note is added. Synthetic: parser behavior only.
        api = api_with_temp(lambda h, sensor, m: 47 if m == 1 else None)
        provider = AmdSmi(amd_adapter(), [amd_adapter()], api)
        self.addCleanup(provider.close)
        sample = provider.sample()
        self.assertEqual(sample.temp, 47)
        self.assertNotIn("unsupported", provider.status)

    def test_non_numeric_current_readings_are_unknown(self):
        # CURRENT returns a non-numeric sentinel ("N/A", bool, NaN, inf) while the limit is
        # supported. Expected: unknown (None) -- never 0, never a formatted string. Synthetic:
        # the power-path fixtures in test_core.py already use "N/A" strings for this wrapper.
        for bad in ("N/A", True, math.nan, math.inf):
            api = api_with_temp(lambda h, sensor, m, bad=bad: bad if m == 1 else 90)
            with self.subTest(current=bad):
                provider = AmdSmi(amd_adapter(), [amd_adapter()], api)
                self.addCleanup(provider.close)
                self.assertIsNone(provider.sample().temp)

    def test_raising_current_metric_is_unknown_not_zero(self):
        # amdsmi_get_temp_metric raises for CURRENT (vendor wrappers signal unsupported
        # metrics with exceptions) while CRITICAL works. _call() swallows the exception;
        # expected: temp stays None, never 0. Synthetic.
        def metric(h, sensor, m):
            if m == 1:
                raise RuntimeError("amdsmi_get_temp_metric: unsupported metric")
            return 90

        provider = AmdSmi(amd_adapter(), [amd_adapter()], api_with_temp(metric))
        self.addCleanup(provider.close)
        sample = provider.sample()
        self.assertIsNone(sample.temp)
        # End to end: unknown reaches JSON as null in the device section, not 0.
        snap = Snapshot(taken=0.0, adapter=amd_adapter(), adapters=[amd_adapter()], nv=sample,
                        driver="", cuda="", vram_total=8 * GiB, vram_used=None, shared_used=None)
        self.assertIsNone(to_dict(snap)["device"]["temp"])

    def test_oversized_int_and_unsigned_sentinels_are_rejected(self):
        from types import SimpleNamespace
        from gputaskman import amdsmi

        self.assertIsNone(amdsmi._number(10**400))

        for bad in ((1 << 32) - 1, (1 << 64) - 1, 10**400):
            with self.subTest(temp=bad):
                api = api_with_temp(lambda h, sensor, m, bad=bad: bad if m == 1 else 90)
                provider = AmdSmi(amd_adapter(), [amd_adapter()], api)
                self.addCleanup(provider.close)
                self.assertIsNone(provider.sample().temp)

        vram_api = SimpleNamespace(
            AmdSmiMemoryType=SimpleNamespace(VRAM=0),
            amdsmi_get_gpu_memory_total=lambda _h, _t: (1 << 64) - 1,
            amdsmi_get_gpu_memory_usage=lambda _h, _t: (1 << 64) - 1,
        )
        self.assertEqual(amdsmi._read_vram_bytes(vram_api, "gpu"), (None, None))

    def test_activity_percentages_and_metrics_uint16_power_sentinels(self):
        def make_api(activity, metrics):
            return SimpleNamespace(
                amdsmi_init=lambda: None, amdsmi_shut_down=lambda: None,
                amdsmi_get_processor_handles=lambda: ["gpu"],
                amdsmi_get_gpu_device_bdf=lambda _h: "0000:03:00.0",
                amdsmi_get_gpu_activity=lambda _h: activity,
                amdsmi_get_gpu_metrics_info=lambda _h: metrics,
            )

        p = AmdSmi(amd_adapter(), [amd_adapter()], make_api(
            {"gfx_activity": 65535, "umc_activity": 101},
            {"current_socket_power": 0xFFFF, "average_socket_power": 0xFFFF,
             "average_gfx_activity": 0xFFFF, "average_umc_activity": 101},
        ))
        self.addCleanup(p.close)
        s = p.sample()
        self.assertIsNone(s.util_gpu)
        self.assertIsNone(s.util_mem)
        self.assertIsNone(s.power_w)

        p_ok = AmdSmi(amd_adapter(), [amd_adapter()], make_api(
            {"gfx_activity": 0, "umc_activity": 100},
            {"current_socket_power": 0xFFFF, "average_socket_power": 42},
        ))
        self.addCleanup(p_ok.close)
        s_ok = p_ok.sample()
        self.assertEqual((s_ok.util_gpu, s_ok.util_mem, s_ok.power_w), (0, 100, 42))

    def test_power_info_rejects_u16_sentinel_and_falls_back_to_metrics_for_util_mem(self):
        api = SimpleNamespace(
            amdsmi_init=lambda: None,
            amdsmi_shut_down=lambda: None,
            amdsmi_get_processor_handles=lambda: ["gpu"],
            amdsmi_get_gpu_device_bdf=lambda _h: "0000:03:00.0",
            amdsmi_get_gpu_activity=lambda _h: {"gfx_activity": 25, "umc_activity": 0xFFFF},
            amdsmi_get_power_info=lambda _h: {"current_socket_power": 0xFFFF, "average_socket_power": 42},
            amdsmi_get_gpu_metrics_info=lambda _h: {"average_umc_activity": 15},
        )
        p = AmdSmi(amd_adapter(), [amd_adapter()], api)
        self.addCleanup(p.close)
        s = p.sample()
        self.assertEqual((s.power_w, s.util_gpu, s.util_mem), (42, 25, 15))


if __name__ == "__main__":
    unittest.main()