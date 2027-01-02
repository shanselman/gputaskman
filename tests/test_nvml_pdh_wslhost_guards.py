import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gputaskman import nvml as nvml_mod
from gputaskman import pdh, wslhost
from gputaskman.pdh import AdapterGpu


class NvmlPdhWslhostGuardsTests(unittest.TestCase):
    def test_nvml_unreadable_throttle_returns_none_not_empty_list(self):
        def unsupported(_h):
            raise RuntimeError("not supported")

        api = SimpleNamespace(
            NVML_TEMPERATURE_GPU=0,
            NVML_CLOCK_SM=0,
            NVML_CLOCK_MEM=1,
            NVML_CLOCK_VIDEO=2,
            NVML_PCIE_UTIL_RX_BYTES=0,
            NVML_PCIE_UTIL_TX_BYTES=1,
            nvmlMemory_v2=2,
            nvmlInit=lambda: None,
            nvmlShutdown=lambda: None,
            nvmlDeviceGetCount=lambda: 1,
            nvmlDeviceGetHandleByIndex=lambda _i: "h0",
            nvmlSystemGetDriverVersion=lambda: "550.0",
            nvmlSystemGetCudaDriverVersion_v2=lambda: 12040,
            nvmlDeviceGetName=lambda _h: "RTX 4090",
            nvmlDeviceGetPciInfo=lambda _h: SimpleNamespace(busId=b"0000:01:00.0"),
            nvmlDeviceGetDriverModel=lambda _h: (0, 0),
            nvmlDeviceGetMemoryInfo=lambda *_a: SimpleNamespace(total=24 << 30, used=1 << 30, free=23 << 30, reserved=0),
            nvmlDeviceGetUtilizationRates=lambda _h: None,
            nvmlDeviceGetEncoderUtilization=lambda _h: None,
            nvmlDeviceGetDecoderUtilization=lambda _h: None,
            nvmlDeviceGetTemperature=lambda *_a: None,
            nvmlDeviceGetPowerUsage=lambda _h: None,
            nvmlDeviceGetEnforcedPowerLimit=lambda _h: None,
            nvmlDeviceGetFanSpeed=lambda _h: None,
            nvmlDeviceGetPerformanceState=lambda _h: None,
            nvmlDeviceGetClockInfo=lambda *_a: None,
            nvmlDeviceGetMaxClockInfo=lambda *_a: None,
            nvmlDeviceGetPcieThroughput=lambda *_a: None,
            nvmlDeviceGetCurrPcieLinkGeneration=lambda _h: None,
            nvmlDeviceGetCurrPcieLinkWidth=lambda _h: None,
            nvmlDeviceGetCurrentClocksEventReasons=unsupported,
            nvmlDeviceGetCurrentClocksThrottleReasons=unsupported,
            nvmlDeviceGetCudaComputeCapability=lambda _h: None,
        )
        with patch.object(nvml_mod, "N", api):
            reader = nvml_mod.Nvml()
            try:
                dev = reader.sample()[0]
            finally:
                reader.close()
        self.assertIsNone(dev.throttle)

    def test_pdh_validators_reject_bool_and_oversized_int(self):
        self.assertFalse(pdh.valid_memory_counter(True))
        self.assertFalse(pdh.valid_memory_counter(False))
        self.assertFalse(pdh.valid_engine_counter(True))
        self.assertFalse(pdh.valid_engine_counter(False))
        self.assertFalse(pdh.valid_engine_counter(10**400))
        self.assertTrue(pdh.valid_memory_counter(0))
        self.assertTrue(pdh.valid_engine_counter(50.0))

    def test_wslhost_rejects_bool_and_oversized_int_without_overflow(self):
        sample = wslhost.HostSample(taken=1.0, adapters={1: AdapterGpu(dedicated=1024.0)})
        self.assertIsNone(wslhost.match_adapter(sample, True))
        self.assertIsNone(wslhost.match_adapter(sample, 10**400))
        tracker = wslhost.ContextTracker(path="/nonexistent/cache.json", boot_id="b")
        res, _status = tracker.update(1, [0.0], [(42, 10**400), (43, True)], now=10.0)
        self.assertIsInstance(res, dict)
        self.assertEqual(tracker.starts, {})

    def test_nvml_bounds_percentages_pstate_pcie_and_power(self):
        def make_api(*, util, enc, dec, fan, pstate, pcie_gen, pcie_width, power, power_limit):
            return SimpleNamespace(
                NVML_TEMPERATURE_GPU=0,
                NVML_CLOCK_SM=0,
                NVML_CLOCK_MEM=1,
                NVML_CLOCK_VIDEO=2,
                NVML_PCIE_UTIL_RX_BYTES=0,
                NVML_PCIE_UTIL_TX_BYTES=1,
                nvmlMemory_v2=2,
                nvmlInit=lambda: None,
                nvmlShutdown=lambda: None,
                nvmlDeviceGetCount=lambda: 1,
                nvmlDeviceGetHandleByIndex=lambda _i: "h0",
                nvmlSystemGetDriverVersion=lambda: "550.0",
                nvmlSystemGetCudaDriverVersion_v2=lambda: 12040,
                nvmlDeviceGetName=lambda _h: "RTX 4090",
                nvmlDeviceGetPciInfo=lambda _h: SimpleNamespace(busId=b"0000:01:00.0"),
                nvmlDeviceGetDriverModel=lambda _h: (0, 0),
                nvmlDeviceGetMemoryInfo=lambda *_a: SimpleNamespace(total=24 << 30, used=1 << 30, free=23 << 30, reserved=0),
                nvmlDeviceGetUtilizationRates=lambda _h: SimpleNamespace(gpu=util[0], memory=util[1]),
                nvmlDeviceGetEncoderUtilization=lambda _h: enc,
                nvmlDeviceGetDecoderUtilization=lambda _h: dec,
                nvmlDeviceGetTemperature=lambda *_a: None,
                nvmlDeviceGetPowerUsage=lambda _h: power,
                nvmlDeviceGetEnforcedPowerLimit=lambda _h: power_limit,
                nvmlDeviceGetFanSpeed=lambda _h: fan,
                nvmlDeviceGetPerformanceState=lambda _h: pstate,
                nvmlDeviceGetClockInfo=lambda *_a: None,
                nvmlDeviceGetMaxClockInfo=lambda *_a: None,
                nvmlDeviceGetPcieThroughput=lambda *_a: None,
                nvmlDeviceGetCurrPcieLinkGeneration=lambda _h: pcie_gen,
                nvmlDeviceGetCurrPcieLinkWidth=lambda _h: pcie_width,
                nvmlDeviceGetCurrentClocksEventReasons=lambda _h: None,
                nvmlDeviceGetCurrentClocksThrottleReasons=lambda _h: None,
                nvmlDeviceGetCudaComputeCapability=lambda _h: None,
            )

        bad_api = make_api(
            util=(101, 0xFFFFFFFF), enc=(255, 1000), dec=(-1, 1000), fan=0xFFFFFFFF,
            pstate=32, pcie_gen=0, pcie_width=0xFFFFFFFF, power=0xFFFFFFFF, power_limit=-1,
        )
        with patch.object(nvml_mod, "N", bad_api):
            reader = nvml_mod.Nvml()
            try:
                bad_dev = reader.sample()[0]
            finally:
                reader.close()
        for field in ("util_gpu", "util_mem", "enc", "dec", "fan", "pstate",
                      "pcie_gen", "pcie_width", "power_w", "power_limit_w"):
            self.assertIsNone(getattr(bad_dev, field), f"{field} should be None")

        ok_api = make_api(
            util=(0, 100), enc=(0, 1000), dec=(100, 1000), fan=0,
            pstate=0, pcie_gen=4, pcie_width=16, power=0, power_limit=350000,
        )
        with patch.object(nvml_mod, "N", ok_api):
            reader = nvml_mod.Nvml()
            try:
                ok_dev = reader.sample()[0]
                ok_api.nvmlDeviceGetFanSpeed = lambda _h: 105
                self.assertEqual(reader.sample()[0].fan, 105)
            finally:
                reader.close()
        self.assertEqual(
            (ok_dev.util_gpu, ok_dev.util_mem, ok_dev.enc, ok_dev.dec, ok_dev.fan,
             ok_dev.pstate, ok_dev.pcie_gen, ok_dev.pcie_width, ok_dev.power_w, ok_dev.power_limit_w),
            (0, 100, 0, 100, 0, 0, 4, 16, 0.0, 350.0),
        )

    def test_nvml_rejects_uint32_sentinel_for_temp_clocks_and_pcie_throughput(self):
        sentinel = (1 << 32) - 1
        api = SimpleNamespace(
            NVML_TEMPERATURE_GPU=0,
            NVML_CLOCK_SM=0,
            NVML_CLOCK_MEM=1,
            NVML_CLOCK_VIDEO=2,
            NVML_PCIE_UTIL_RX_BYTES=0,
            NVML_PCIE_UTIL_TX_BYTES=1,
            nvmlMemory_v2=2,
            nvmlInit=lambda: None,
            nvmlShutdown=lambda: None,
            nvmlDeviceGetCount=lambda: 1,
            nvmlDeviceGetHandleByIndex=lambda _i: "h0",
            nvmlSystemGetDriverVersion=lambda: "550.0",
            nvmlSystemGetCudaDriverVersion_v2=lambda: 12040,
            nvmlDeviceGetName=lambda _h: "GPU",
            nvmlDeviceGetPciInfo=lambda _h: SimpleNamespace(busId=b"0000:01:00.0"),
            nvmlDeviceGetDriverModel=lambda _h: (0, 0),
            nvmlDeviceGetMemoryInfo=lambda *_a: None,
            nvmlDeviceGetUtilizationRates=lambda _h: None,
            nvmlDeviceGetEncoderUtilization=lambda _h: None,
            nvmlDeviceGetDecoderUtilization=lambda _h: None,
            nvmlDeviceGetTemperature=lambda _h, _s: sentinel,
            nvmlDeviceGetPowerUsage=lambda _h: None,
            nvmlDeviceGetEnforcedPowerLimit=lambda _h: None,
            nvmlDeviceGetFanSpeed=lambda _h: None,
            nvmlDeviceGetPerformanceState=lambda _h: None,
            nvmlDeviceGetClockInfo=lambda _h, _c: sentinel,
            nvmlDeviceGetMaxClockInfo=lambda _h, _c: sentinel,
            nvmlDeviceGetPcieThroughput=lambda _h, _c: sentinel,
            nvmlDeviceGetCurrPcieLinkGeneration=lambda _h: None,
            nvmlDeviceGetCurrPcieLinkWidth=lambda _h: None,
            nvmlDeviceGetCurrentClocksEventReasons=lambda _h: None,
            nvmlDeviceGetCurrentClocksThrottleReasons=lambda _h: None,
            nvmlDeviceGetCudaComputeCapability=lambda _h: None,
        )
        with patch.object(nvml_mod, "N", api):
            reader = nvml_mod.Nvml()
            try:
                dev = reader.sample()[0]
            finally:
                reader.close()
        for field in ("temp", "sm_clock", "sm_clock_max", "mem_clock", "video_clock", "pcie_rx_kbs", "pcie_tx_kbs"):
            self.assertIsNone(getattr(dev, field), f"{field} should be None")


if __name__ == "__main__":
    unittest.main()
