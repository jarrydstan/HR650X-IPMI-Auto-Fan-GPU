import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pynvml
import yaml

import drive_temperatures as storage
import ipmi_manager as fan


BASE = Path(__file__).with_name("HR650X.yaml").read_text()
ROW = "CPU1 Temp | 81 | degrees C | ok | 5.000"


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.config = yaml.safe_load(BASE)
        self.cfg_env = patch.dict(os.environ, {"IPMI_PASSWORD": "test-only"})
        self.cfg_env.start()
        self.addCleanup(self.cfg_env.stop)

    def test_cpu_columns(self):
        for value, unit, expected in [
            ("81", "degrees C", 81), ("34.75", "degrees C", 34.75),
            ("na", "degrees C", None), ("nan", "degrees C", None),
            ("98", "degrees F", None),
        ]:
            with self.subTest(value=value, unit=unit):
                row = f"CPU1 Temp | {value} | {unit} | ok | 5.000"
                self.assertEqual(fan.cpu_temperatures(row, ["CPU1 Temp", "CPU2 Temp"]),
                                 {"CPU1 Temp": expected, "CPU2 Temp": None})

    def test_nvml_discovery_and_loss(self):
        with patch.object(pynvml, "nvmlInit"), patch.object(pynvml, "nvmlShutdown") as close, \
             patch.object(pynvml, "nvmlDeviceGetCount", return_value=2), \
             patch.object(pynvml, "nvmlDeviceGetHandleByIndex", side_effect=lambda i: i), \
             patch.object(pynvml, "nvmlDeviceGetTemperature",
                          side_effect=[35, 85, pynvml.NVMLError_NotFound()]):
            self.assertEqual(fan.gpu_temperatures("all"), {"GPU 0": 35, "GPU 1": 85})
            self.assertEqual(fan.gpu_temperatures([1]), {"GPU 1": None})
            self.assertEqual(fan.gpu_temperatures([]), {})
            self.assertEqual(close.call_count, 2)

    def test_preview_and_gpu_driven_control(self):
        with patch.object(fan, "run_ipmi", return_value=ROW) as ipmi, \
             patch.object(fan, "gpu_temperatures", return_value={"GPU 0": 36}):
            state = fan.FanState()
            self.assertTrue(fan.poll(self.config, state, True))
            self.assertEqual(state.speed, 100)
            ipmi.assert_called_once_with(self.config, ["sensor"])
        with patch.object(fan, "run_ipmi", return_value=ROW.replace("81", "33")) as ipmi, \
             patch.object(fan, "gpu_temperatures", return_value={"GPU 0": 36, "GPU 1": 65}):
            self.assertTrue(fan.poll(self.config, fan.FanState(), False))
            self.assertEqual(ipmi.call_args.args[1][-1], "80")

    def test_failures_and_recovery(self):
        state = fan.FanState(10)
        with patch.object(fan, "run_ipmi", side_effect=[RuntimeError("timeout"),
                         RuntimeError("write failed"), ROW, ""]), \
             patch.object(fan, "gpu_temperatures", side_effect=[{}, RuntimeError("driver offline")]):
            self.assertFalse(fan.poll(self.config, state, False))
            self.assertEqual(state.speed, 10)
            self.assertFalse(fan.poll(self.config, state, False))
            self.assertEqual(state.speed, 100)

    def test_cooling_delay(self):
        state = fan.FanState(50)
        decisions = []
        for target, now in [(20, 1), (80, 2), (50, 3), (50, 32), (20, 33)]:
            state.speed = state.stabilize(target, now, 30)
            decisions.append(state.speed)
        self.assertEqual(decisions, [50, 80, 80, 80, 20])

    def test_invalid_curves(self):
        for low, high, speed in [(41, 45, 14), (39, 45, 14), (40, 39, 14),
                                 (40, 45, 5), (40, 45, 101)]:
            self.config["fan_speeds"][1] = {"temp_range": [low, high], "speed": speed}
            with self.assertRaises(ValueError):
                fan.validate(self.config)

    def test_reload_retains_previous_then_adopts_valid_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "config.yaml")
            path.write_text(BASE)
            edits = iter(["ipmi: [", BASE.replace("poll_seconds: 10", "poll_seconds: 12")])
            def advance(_seconds):
                edit = next(edits, None)
                if edit is None:
                    raise KeyboardInterrupt
                path.write_text(edit)
            with patch.object(fan, "poll", return_value=True) as poll, \
                 patch.object(fan.time, "sleep", side_effect=advance), self.assertRaises(KeyboardInterrupt):
                fan.main(["--config", str(path), "--dry-run"])
            self.assertEqual([c.args[0]["poll_seconds"] for c in poll.call_args_list], [10, 10, 12])

    def test_subprocess_timeout_and_secret(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ipmitool", 15)) as run:
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                fan.run_ipmi(self.config, ["sensor"])
            cmd = run.call_args.args[0]
            self.assertIn("-E", cmd)
            self.assertNotIn("test-only", cmd)
            self.assertEqual(run.call_args.kwargs["env"]["IPMI_PASSWORD"], "test-only")

    def test_component_and_drive_curves_choose_highest_demand(self):
        self.config.update({
            "cpu_sensors": ["CPU1 Temp"],
            "bmc_sensors": {"Inlet_Temp": "inlet", "PCH_Temp": "board"},
            "gpu_curve": "nvme",
            "drives": {"bay-1": {"device": "/dev/disk/by-id/ata-example", "curve": "drive"}},
        })
        config = fan.validate(self.config)
        output = "\n".join((ROW.replace("81", "52"), "Inlet_Temp | 33 | degrees C", "PCH_Temp | 70 | degrees C"))
        with patch.object(fan, "run_ipmi", return_value=output) as ipmi, \
             patch.object(fan, "gpu_temperatures", return_value={"GPU 0": 53}), \
             patch.object(storage, "smart_temperature", return_value=45) as smart:
            state = fan.FanState()
            with self.assertLogs("hr650x") as logs:
                self.assertTrue(fan.poll(config, state, True))
            self.assertIn("Drive bay-1 at 45°C", logs.output[-1])
            self.assertEqual(state.speed, 80)
            ipmi.assert_called_once_with(config, ["sensor"])
            smart.assert_called_once_with(config["drives"]["bay-1"], 5)

            smart.return_value = None
            with self.assertLogs("hr650x") as logs:
                self.assertFalse(fan.poll(config, state, True))
            self.assertIn("missing Drive bay-1", logs.output[-1])
            self.assertEqual(state.speed, 100)

    def test_missing_bmc_component_and_unknown_curve(self):
        self.config.update({"bmc_sensors": {"PCH_Temp": "unknown"}, "gpus": []})
        with self.assertRaisesRegex(ValueError, "bmc_sensors.PCH_Temp"):
            fan.validate(self.config)
        self.config["bmc_sensors"]["PCH_Temp"] = "board"
        fan.validate(self.config)
        with patch.object(fan, "run_ipmi", return_value=ROW), self.assertLogs("hr650x") as logs:
            state = fan.FanState(20)
            self.assertFalse(fan.poll(self.config, state, True))
            self.assertEqual(state.speed, 100)
            self.assertIn("missing PCH_Temp", logs.output[-1])

    def test_smart_json_formats_and_access_failure(self):
        device = {"device": "/dev/sda", "smart_type": "sat"}
        cases = [
            ({"temperature": {"current": 37}}, 0, 37),
            ({"scsi_temperature": {"current": 40}}, 8, 40),
            ({"temperature": {"current": 44}, "nvme_smart_health_information_log": {
                "temperature": 44, "temperature_sensors": [None, 57, 255]}}, 0, 57),
            ({"temperature": {"current": True}}, 0, None),
        ]
        for payload, status, expected in cases:
            with self.subTest(payload=payload), patch.object(subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], status, json.dumps(payload))
                self.assertEqual(storage.smart_temperature(device, 5), expected)
                self.assertEqual(run.call_args.args[0], ["smartctl", "--json", "--attributes", "--device", "sat", "/dev/sda"])
                self.assertNotIn("IPMI_PASSWORD", run.call_args.kwargs["env"])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "")), \
             self.assertLogs("hr650x"):
            self.assertIsNone(storage.read_drive_temperature("test", device, 5))

    def test_hwmon_uses_millidegrees_and_rejects_ambiguous_pattern(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            sensor = path / "hwmon3"
            sensor.mkdir()
            (sensor / "temp1_input").write_text("38500\n")
            (sensor / "temp2_input").write_text("48000\n")
            pattern = str(path / "hwmon*" / "temp*_input")
            self.assertEqual(storage.hwmon_temperature(pattern), 48)
            other = path / "hwmon7"
            other.mkdir()
            (other / "temp1_input").write_text("33000\n")
            with self.assertRaisesRegex(ValueError, "more than one device"):
                storage.hwmon_temperature(pattern)

    def test_remote_drive_snapshot_fresh_missing_and_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive-temperatures.json"
            self.config.update({
                "gpus": [],
                "drives": {"host-nvme": {"remote": True, "curve": "nvme"}},
                "drive_snapshot": {"path": str(path), "max_age_seconds": 30},
            })
            fan.validate(self.config)
            storage.write_snapshot(path, {"Drive host-nvme": 58}, 1000)
            with patch.object(fan, "run_ipmi", return_value=ROW.replace("81", "33")), \
                 patch.object(storage, "time") as clock:
                clock.time.side_effect = [1010, 1031, 1010]
                state = fan.FanState()
                self.assertTrue(fan.poll(self.config, state, True))
                self.assertEqual(state.speed, 80)
                stale = storage.snapshot_temperatures(self.config["drive_snapshot"], ["host-nvme"])
                self.assertEqual(stale, {"Drive host-nvme": None})
                missing = storage.snapshot_temperatures(self.config["drive_snapshot"], ["another-nvme"])
                self.assertEqual(missing, {"Drive another-nvme": None})


if __name__ == "__main__":
    unittest.main()
