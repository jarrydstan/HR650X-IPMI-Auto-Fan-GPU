"""Read drive temperatures locally or publish them for a remote controller."""
import argparse
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from glob import glob
from pathlib import Path, PurePosixPath
from uuid import uuid4

import yaml

LOG = logging.getLogger("hr650x")


def validate_drives(drives, allow_remote=False):
    if not isinstance(drives, Mapping):
        raise ValueError("drives must map names to drive settings")
    for name, drive in drives.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(drive, Mapping):
            raise ValueError("each drive needs a name and settings")
        sources = {"device", "hwmon"}
        if allow_remote:
            sources.add("remote")
        if len(drive.keys() & sources) != 1 or ("remote" in drive and not allow_remote):
            raise ValueError(f"drives.{name} must specify exactly one source: {', '.join(sorted(sources))}")
        if "remote" in drive and drive["remote"] is not True:
            raise ValueError(f"drives.{name}.remote must be true")
        if "device" in drive:
            device = drive["device"]
            if not isinstance(device, str) or not device.startswith("/dev/") or "\0" in device:
                raise ValueError(f"drives.{name}.device must be an absolute /dev/ path")
            if "smart_type" in drive:
                smart_type = drive["smart_type"]
                if not isinstance(smart_type, str) or not smart_type.strip() or "\0" in smart_type:
                    raise ValueError(f"drives.{name}.smart_type must be a smartctl device type")
        elif "hwmon" in drive:
            path = drive["hwmon"]
            if (not isinstance(path, str) or not path.startswith("/sys/") or "\0" in path
                    or not Path(path).name.startswith("temp") or not Path(path).name.endswith("_input")
                    or ".." in Path(path).parts):
                raise ValueError(f"drives.{name}.hwmon must match temperature input files under /sys/")
        if "smart_type" in drive and "device" not in drive:
            raise ValueError(f"drives.{name}.smart_type requires a SMART device")


def valid_temperature(value):
    return type(value) in (int, float) and -40 <= value <= 200 and math.isfinite(value)


def smart_temperature(drive, timeout):
    cmd = ["smartctl", "--json", "--attributes"]
    if "smart_type" in drive:
        cmd.extend(["--device", drive["smart_type"]])
    cmd.append(drive["device"])
    env = os.environ.copy()
    env.pop("IPMI_PASSWORD", None)
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, errors="replace", timeout=timeout)
    # The low bits indicate command-line, device access, or SMART command errors.
    # Health and history flags can coexist with a usable current temperature.
    if result.returncode < 0 or result.returncode & 0b111:
        raise ValueError(f"smartctl failed with exit status {result.returncode}")
    data = json.loads(result.stdout)
    if not isinstance(data, Mapping):
        raise ValueError("smartctl returned an invalid JSON object")
    temperature = data.get("temperature")
    nvme_log = data.get("nvme_smart_health_information_log")
    if not isinstance(temperature, Mapping):
        temperature = data.get("scsi_temperature")
    values = [temperature.get("current")] if isinstance(temperature, Mapping) else []
    if isinstance(nvme_log, Mapping):
        values.append(nvme_log.get("temperature"))
        sensors = nvme_log.get("temperature_sensors")
        if isinstance(sensors, list):
            values.extend(sensors)
    return max((value for value in values if valid_temperature(value)), default=None)


def hwmon_temperature(pattern):
    paths = [Path(path) for path in sorted(glob(pattern))]
    if not paths:
        return None
    if len({path.parent.resolve() for path in paths}) > 1:
        raise ValueError("hwmon pattern matched more than one device")
    values = [int(path.read_text(encoding="ascii")) / 1000 for path in paths]
    return max(values) if all(map(valid_temperature, values)) else None


def read_drive_temperature(name, drive, timeout):
    try:
        temperature = (hwmon_temperature(drive["hwmon"]) if "hwmon" in drive
                       else smart_temperature(drive, timeout))
    except subprocess.TimeoutExpired:
        LOG.error("Drive %s temperature check timed out", name)
    except (OSError, ValueError, OverflowError) as error:
        LOG.error("Drive %s temperature check failed: %s", name, error)
    else:
        if temperature is None:
            LOG.error("Drive %s has no usable temperature reading", name)
        return temperature
    return None


def drive_temperatures(drives, timeout):
    if not drives:
        return {}
    # Keep slow disks from serializing the entire poll; cap concurrent commands.
    with ThreadPoolExecutor(max_workers=min(len(drives), 8)) as pool:
        pending = {f"Drive {name}": pool.submit(read_drive_temperature, name, drive, timeout)
                   for name, drive in drives.items()}
        return {name: future.result() for name, future in pending.items()}


def snapshot_temperatures(settings, drives):
    if not drives:
        return {}
    readings = dict.fromkeys(f"Drive {name}" for name in drives)
    try:
        data = json.loads(Path(settings["path"]).read_text(encoding="utf-8"))
        if not isinstance(data, Mapping) or not isinstance(data.get("temperatures"), Mapping):
            raise ValueError("invalid snapshot format")
        timestamp = data.get("sampled_at")
        now = time.time()
        if type(timestamp) not in (int, float) or not now - settings["max_age_seconds"] <= timestamp <= now:
            raise ValueError("snapshot timestamp is stale or in the future")
        temperatures = data["temperatures"]
        for name in readings:
            value = temperatures.get(name)
            if valid_temperature(value):
                readings[name] = value
    except (OSError, ValueError) as error:
        LOG.error("Drive snapshot unavailable: %s", error)
    return readings


def write_snapshot(path, readings, sampled_at):
    # Write beside the destination so replacement is atomic on the same filesystem.
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            json.dump({"sampled_at": sampled_at, "temperatures": readings}, output)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sftp_path(path):
    path = str(path)
    if any(character in path for character in "\0\r\n"):
        raise ValueError("SFTP paths must fit on one line and cannot contain NUL")
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def validate_transfer(settings):
    if not isinstance(settings, Mapping):
        raise ValueError("transfer must contain SFTP settings")
    unknown = settings.keys() - {"destination", "remote_path", "ssh_config", "timeout_seconds", "file_mode"}
    if unknown:
        raise ValueError("unknown transfer setting; use an SSH config for connection and key settings")
    destination = settings.get("destination")
    if not isinstance(destination, str) or not re.fullmatch(r"(?:[\w.-]+@)?[A-Za-z0-9_][A-Za-z0-9_.-]*", destination):
        raise ValueError("transfer.destination must be an SSH alias or user@hostname")
    remote_path = settings.get("remote_path")
    if (not isinstance(remote_path, str) or not remote_path.startswith("/")
            or remote_path.rsplit("/", 1)[-1] in ("", ".", "..")):
        raise ValueError("transfer.remote_path must be an absolute file path in the guest")
    sftp_path(remote_path)
    if "ssh_config" in settings:
        ssh_config = settings["ssh_config"]
        if not isinstance(ssh_config, str) or not ssh_config.startswith("/") or "\0" in ssh_config:
            raise ValueError("transfer.ssh_config must be an absolute local file path")
    timeout = settings.get("timeout_seconds", 8)
    if type(timeout) not in (int, float) or timeout <= 0 or not math.isfinite(timeout):
        raise ValueError("transfer.timeout_seconds must be positive and finite")
    if settings.get("file_mode", "0600") not in ("0600", "0640"):
        raise ValueError('transfer.file_mode must be "0600" or "0640"')


def upload_snapshot(path, settings, staging_path):
    timeout = settings.get("timeout_seconds", 8)
    mode = settings.get("file_mode", "0600")
    destination = settings["destination"]
    local = sftp_path(path.absolute())
    staging = sftp_path(staging_path)
    remote = sftp_path(settings["remote_path"])
    batch = f"put {local} {staging}\nchmod {mode} {staging}\nrename {staging} {remote}\n"
    cmd = ["sftp", "-b", "-", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "PreferredAuthentications=publickey", "-o", "ForwardAgent=no",
           "-o", f"ConnectTimeout={math.ceil(timeout)}"]
    if "ssh_config" in settings:
        cmd.extend(["-F", settings["ssh_config"]])
    cmd.extend(["--", destination])
    env = os.environ.copy()
    env.pop("IPMI_PASSWORD", None)
    try:
        result = subprocess.run(cmd, input=batch, env=env, capture_output=True, text=True,
                                errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        LOG.error("Drive snapshot upload to %s timed out", destination)
        return False
    except OSError as error:
        LOG.error("Could not start SFTP: %s", error)
        return False
    if result.returncode:
        LOG.error("Drive snapshot upload to %s failed: %s", destination,
                  result.stderr.strip() or f"SFTP exited with status {result.returncode}")
        return False
    LOG.info("Uploaded drive snapshot to %s:%s", destination, settings["remote_path"])
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="storage host YAML with a drives mapping")
    parser.add_argument("--output", type=Path, required=True, help="destination for the drive snapshot")
    parser.add_argument("--once", action="store_true", help="write one snapshot, upload if configured, and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        if not isinstance(config, Mapping) or not config.get("drives"):
            raise ValueError("config must contain a nonempty drives mapping")
        drives = config["drives"]
        validate_drives(drives)
        transfer = config.get("transfer")
        staging_path = None
        if "transfer" in config:
            validate_transfer(transfer)
            sftp_path(args.output.absolute())
            remote = PurePosixPath(transfer["remote_path"])
            staging_path = remote.with_name(f".{remote.name}.{uuid4().hex}.tmp")
        interval = config.get("poll_seconds", 10)
        timeout = config.get("drive_timeout_seconds", 5)
        for name, value in (("poll_seconds", interval), ("drive_timeout_seconds", timeout)):
            if type(value) not in (int, float) or value <= 0 or not math.isfinite(value):
                raise ValueError(f"invalid {name}")
    except (OSError, ValueError, OverflowError, yaml.YAMLError) as error:
        detail = type(error).__name__ if isinstance(error, yaml.YAMLError) else str(error)
        LOG.error("Drive collector configuration error: %s", detail)
        return 2
    while True:
        sampled_at = time.time()
        readings = drive_temperatures(drives, timeout)
        try:
            write_snapshot(args.output, readings, sampled_at)
        except OSError as error:
            LOG.error("Could not publish drive snapshot: %s", error)
            return 1
        uploaded = staging_path is None or upload_snapshot(args.output, transfer, staging_path)
        if args.once:
            return int(not uploaded or any(value is None for value in readings.values()))
        time.sleep(interval)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
