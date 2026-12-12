"""Control HR650X chassis fans from BMC CPU and local NVIDIA GPU readings."""
import argparse
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass

import yaml

LOG = logging.getLogger("hr650x")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate(config):
    if not isinstance(config, Mapping) or not isinstance(config.get("ipmi"), Mapping):
        raise ValueError("ipmi must contain host and username")
    ipmi = config["ipmi"]
    for key in ("host", "username"):
        if not isinstance(ipmi.get(key), str) or not ipmi[key].strip():
            raise ValueError(f"missing ipmi.{key}")
    if not os.environ.get("IPMI_PASSWORD") and not (
        isinstance(ipmi.get("password"), str) and ipmi["password"]
    ):
        raise ValueError("set IPMI_PASSWORD or ipmi.password")

    bands = config.get("fan_speeds")
    if not isinstance(bands, list) or not bands:
        raise ValueError("fan_speeds must be a nonempty list")
    previous_end = None
    previous_speed = 0
    for band in bands:
        bounds = band.get("temp_range") if isinstance(band, Mapping) else None
        if not isinstance(bounds, list) or len(bounds) != 2 or not all(map(number, bounds)):
            raise ValueError("each temp_range needs two finite numbers")
        low, high = bounds
        if low >= high or (previous_end is not None and previous_end != low):
            raise ValueError("fan bands must be ordered, contiguous and nonempty")
        speed = band.get("speed")
        if type(speed) is not int or not previous_speed <= speed <= 100:
            raise ValueError("fan speeds must increase or stay level within 0..100")
        previous_end, previous_speed = high, speed

    gpus = config.get("gpus", "all")
    if gpus != "all" and not (isinstance(gpus, list) and
                              all(type(i) is int and i >= 0 for i in gpus) and
                              len(set(gpus)) == len(gpus)):
        raise ValueError("gpus must be all or a list of distinct NVML indices")
    cpus = config.get("cpu_sensors")
    if cpus is not None and not (isinstance(cpus, list) and cpus and
                                 all(isinstance(s, str) and s.strip() for s in cpus)):
        raise ValueError("cpu_sensors must be a nonempty list of sensor names")
    for key, default in (("poll_seconds", 10), ("timeout_seconds", 15), ("cooldown_seconds", 30)):
        value = config.get(key, default)
        if not number(value) or value < 0 or (key != "cooldown_seconds" and value == 0):
            raise ValueError(f"invalid {key}")
    return config


def run_ipmi(config, args):
    ipmi = config["ipmi"]
    env = os.environ.copy()
    env["IPMI_PASSWORD"] = env.get("IPMI_PASSWORD") or ipmi["password"]
    cmd = ["ipmitool", "-I", "lanplus", "-H", ipmi["host"], "-U", ipmi["username"], "-E", *args]
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, errors="replace",
                                timeout=config.get("timeout_seconds", 15), check=True)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"IPMI {args[0]} timed out") from None
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"IPMI {args[0]} exited with status {error.returncode}") from None
    except OSError as error:
        raise RuntimeError(f"could not start ipmitool: {error.strerror}") from None
    return result.stdout


def cpu_temperatures(output, expected=None):
    readings = dict.fromkeys(expected or [])
    for line in output.splitlines():
        fields = [field.strip() for field in line.split("|")]
        name = fields[0]
        if expected is not None:
            if name not in expected:
                continue
        elif "cpu" not in name.lower() or "temp" not in name.lower():
            continue
        temp = None
        if len(fields) >= 3 and fields[2].lower() == "degrees c":
            try:
                value = float(fields[1])
                if math.isfinite(value):
                    temp = value
            except ValueError:
                pass
        readings[name] = temp
    return readings or {"CPU temperature": None}


def gpu_temperatures(selection):
    if selection == []:
        return {}
    try:
        import pynvml as nv
    except ImportError:
        raise RuntimeError("NVIDIA Python bindings unavailable") from None
    try:
        nv.nvmlInit()
        try:
            indices = range(nv.nvmlDeviceGetCount()) if selection == "all" else selection
            readings = {}
            for index in indices:
                name = f"GPU {index}"
                try:
                    handle = nv.nvmlDeviceGetHandleByIndex(index)
                    readings[name] = nv.nvmlDeviceGetTemperature(handle, nv.NVML_TEMPERATURE_GPU)
                except nv.NVMLError:
                    readings[name] = None
            return readings or {"GPU discovery": None}
        finally:
            nv.nvmlShutdown()
    except nv.NVMLError as error:
        raise RuntimeError(f"NVML: {error}") from None


@dataclass
class FanState:
    speed: int = None
    lower_since: float = None

    def stabilize(self, target, now, delay):
        if self.speed is None or target >= self.speed:
            self.lower_since = None
            return target
        if self.lower_since is None:
            self.lower_since = now
        if now - self.lower_since >= delay:
            self.lower_since = None
            return target
        return self.speed


def poll(config, state, dry_run):
    try:
        readings = cpu_temperatures(run_ipmi(config, ["sensor"]), config.get("cpu_sensors"))
    except RuntimeError as error:
        LOG.error("%s", error)
        readings = {"CPU telemetry": None}
    try:
        readings.update(gpu_temperatures(config.get("gpus", "all")))
    except RuntimeError as error:
        LOG.error("%s", error)
        readings["GPU telemetry"] = None

    missing = [name for name, value in readings.items() if value is None]
    target = 100
    if missing:
        reason = "missing " + ", ".join(missing)
    else:
        hottest = max(readings, key=readings.get)
        temp = readings[hottest]
        reason = f"{hottest} at {temp:g}°C outside configured curve"
        for band in config["fan_speeds"]:
            low, high = band["temp_range"]
            if low <= temp < high:
                target = band["speed"]
                reason = f"{hottest} at {temp:g}°C in [{low:g}, {high:g})"
                break
    speed = state.stabilize(target, time.monotonic(), config.get("cooldown_seconds", 30))
    values = ", ".join(f"{k}={v:g}°C" if v is not None else f"{k}=unavailable"
                       for k, v in readings.items())
    LOG.log(logging.WARNING if missing else logging.INFO,
            "%s | %s | target=%d%% %s=%d%%", values, reason, target,
            "preview" if dry_run else "requested", speed)
    if not dry_run:
        try:
            run_ipmi(config, ["raw", "0x2e", "0x30", "00", "00", str(speed)])
        except RuntimeError as error:
            LOG.error("Fan write unconfirmed: %s", error)
            return False
        LOG.info("BMC accepted %d%%", speed)
    state.speed = speed
    return not missing


def main(argv=None, diagnostic=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=os.getenv("FAN_CONFIG", "HR650X.yaml"))
    parser.add_argument("--dry-run", action="store_true", help="preview without writing to the BMC")
    parser.add_argument("--once", action="store_true", help="run one poll and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = None
    last_text = None
    state = FanState()
    while True:
        try:
            raw = args.config.read_text(encoding="utf-8")
            if raw != last_text:
                updated = validate(yaml.safe_load(raw))
                if config is None or config["ipmi"]["host"] != updated["ipmi"]["host"]:
                    state = FanState()
                config, last_text = updated, raw
        except (OSError, UnicodeError, ValueError, yaml.YAMLError, OverflowError) as error:
            # YAML exceptions may contain lines with credentials.
            LOG.error("Configuration error in %s (%s)", args.config,
                      str(error) if type(error) is ValueError else type(error).__name__)
            if config is None:
                return 2
        healthy = poll(config, state, args.dry_run or diagnostic)
        if args.once or diagnostic:
            return 0 if healthy else 1
        time.sleep(config.get("poll_seconds", 10))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
