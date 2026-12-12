# Lenovo HR650X fan controller

Set chassis fan speed from CPU, NVIDIA GPU, BMC component, and storage temperatures. BMC readings and fan writes use IPMI LANplus. GPU readings come from the local NVIDIA driver through NVML. Drive temperatures come from SMART, Linux hwmon, or a fresh snapshot from the machine that sees the drives.

**For a VM with GPU passthrough, run the controller inside the guest.** Point `ipmi.host` at the management address of the physical chassis containing that GPU. The guest needs a working NVIDIA driver and a route to the BMC on UDP 623. Guest vCPU temperature sensors and a local IPMI device are unnecessary. Bare-metal Linux uses the same setup. For Docker, run the engine on the Linux machine or VM that sees the GPU.

## Configure and preview

Start from the repository directory. The commands below use Bash.

```bash
mkdir -p config
cp HR650X.yaml config/HR650X.yaml
read -rsp 'BMC password: ' IPMI_PASSWORD && echo
export IPMI_PASSWORD
```

Edit `config/HR650X.yaml` with the BMC host and username. The account needs sensor access for previews and permission to send the HR650X OEM fan command for live control. The environment password takes precedence over the legacy YAML `ipmi.password` field. Keep credentials outside version control.

- **GPU VM or bare metal** — Run `nvidia-smi -L` inside the guest or host. Set `gpus: [0]` for a single required GPU or list each required NVML index. The default `all` samples every currently visible GPU and requires at least one. Explicit indices also detect a drop below the expected device count.
- **CPU-only deployment** — Set `gpus: []`. This runs without a GPU or NVIDIA driver.
- **CPU inventory** — The default discovers BMC sensor names containing both “CPU” and “Temp”. Run the preview, then set `cpu_sensors` to the exact names for the installed CPUs. This detects a missing sensor row and lets you exclude an empty socket. A sensor listed as unavailable is never treated as zero.

### Chassis and storage temperature curves

`fan_speeds` is the default curve for CPU and GPU readings. To give the GPUs a separate curve, define one under `fan_curves` and reference its name with `gpu_curve`. Under `bmc_sensors`, map each additional IPMI sensor name to its curve. An explicit mapping can also override the default curve for a CPU sensor. Under `drives`, give each physical disk a stable label, one telemetry source, and a curve. The controller evaluates the readings against their respective curves and uses the highest requested fan speed.

The sample `HR650X.yaml` contains example curves and mappings for inlet, outlet, chipset, memory, CPU voltage regulators, NIC, PSUs, SATA/SAS drives, and NVMe. Copy the `fan_curves` block into an existing config before enabling any mappings. To find exact names, list the BMC’s sensors with a password prompt:

```bash
ipmitool -I lanplus -H '<BMC-address>' -U '<username>' -a sensor
```

Add only installed sensors that report degrees Celsius. For example, a chassis with unavailable `NVME_Temp` and `RAID_Temp` can use per-drive temperatures from the operating system instead. Every enabled input is required. Validate the example bands against the hardware’s limits and check the fan RPM and temperatures under sustained CPU, GPU, and storage load before using the curve unattended.

#### Drives visible to the controller

For direct SMART, install `smartmontools` on the native host. Identify SATA, SAS, NVMe, or RAID pass-through devices with `sudo smartctl --scan-open`. Prefer `/dev/disk/by-id/` paths so changes in Linux device numbering don’t silently select another disk. Test each physical drive with `smartctl --json --attributes <device>` as the account that will run the controller. If `--scan-open` identifies a required `-d` argument, use the corresponding `smart_type` setting (for example `sat` or `megaraid,0`). The controller requests SMART attributes without starting tests or changing drive settings. Some disks may spin up during a poll.

```yaml
drives:
  bay-1:
    device: /dev/disk/by-id/ata-REPLACE_ME
    curve: drive
  boot-nvme:
    device: /dev/disk/by-id/nvme-REPLACE_ME
    curve: nvme
```

Alternatively, replace `device` with `hwmon` and an absolute `/sys/` path or glob for one physical device’s `temp*_input` files. An NVMe controller can publish a composite temperature and individual temperature sensors. Both readers use the hottest available temperature. Linux’s `drivetemp` driver provides `temp1_input` for supported SATA drives. Find the device-specific paths using `readlink -f /sys/class/hwmon/hwmon*`. Anchor each pattern to the device so it cannot select another drive after a reboot. For example, `/sys/devices/<device-path>/hwmon/hwmon*/temp*_input` allows the hwmon index to change.

Use hwmon or the snapshot method below if the systemd service account or unprivileged container lacks direct SMART access. For a container, the selected sysfs files must be visible and readable inside it. The snapshot can be placed in the existing read-only configuration mount. A bind-mounted file replaced on the host can keep the old inode inside a container, so mount the directory containing the snapshot.

#### Drives visible only to the storage host

Run the collector on the host that has access to the physical drives. Create a separate YAML file with your `drives` mapping and local `device` or `hwmon` settings. The collector needs no BMC credentials or fan curves. It takes a snapshot immediately, then repeats every 10 seconds by default. Use `--once` to collect and, when configured, upload one snapshot.

```bash
uv run --locked drive_temperatures.py --config storage.yaml --output /absolute/path/drive-temperatures.json
```

To have the collector upload each snapshot automatically, install the OpenSSH client on the storage host and use a guest account with SFTP access and write permission in the snapshot directory. Set up SSH key authentication for the account that runs the collector. Put the guest address and the private key's path in an SSH config file kept on the storage host. The collector uses that file or the current user's default SSH config. For example:

```sshconfig
Host fan-guest
    HostName 192.0.2.10
    User jarryd
    IdentityFile /home/storage-user/.ssh/hr650x-telemetry
    IdentitiesOnly yes
```

Install the matching public key for the guest account. As the collector user, verify the guest's SSH host key fingerprint and test the connection with `sftp -F /absolute/path/collector-ssh.conf fan-guest`. The collector requires an already trusted host key and uses noninteractive public-key authentication. You can also use an SSH agent available to the collector user. Keep the private key on the storage host and use an SSH `IdentityFile` reference in place of a password in YAML.

Add this optional top-level section to `storage.yaml`:

```yaml
transfer:
  destination: fan-guest
  ssh_config: /absolute/path/collector-ssh.conf  # Omit for the default SSH config
  remote_path: /home/jarryd/HR650X-IPMI-Auto-Fan-GPU/config/drive-temperatures.json
  timeout_seconds: 8
```

The upload stages the file beside the destination and uses the OpenSSH SFTP server's atomic replace support. Run one collector per destination. An upload failure is logged and retried with fresh readings on the next poll. A one-shot run reports an error if the upload fails. The local snapshot remains available. The guest file is owner-readable by default. If the fan controller reads through a shared group, set `file_mode: "0640"` and give the guest directory the appropriate group and setgid bit so uploaded files inherit that group.

The guest config below uses the same drive labels and reads the upload destination. For a Docker controller, use the corresponding path inside the mounted directory, such as `/config/drive-temperatures.json`. For the supplied systemd unit, use an upload directory outside `/home` that is readable by the service account. Keep the host and guest clocks in sync, and set the age limit above the expected polling and transfer delay.

```yaml
drive_snapshot:
  path: /home/jarryd/HR650X-IPMI-Auto-Fan-GPU/config/drive-temperatures.json
  max_age_seconds: 45
drives:
  bay-1:
    remote: true
    curve: drive
  boot-nvme:
    remote: true
    curve: nvme
```

A missing snapshot, stale timestamp, or missing drive reading triggers the same 100% fallback as an unavailable local sensor. Without the `transfer` section the collector writes only the local file, which you can deliver through a separate transfer process.

### Native Linux

#### Install uv

For a native deployment, install uv inside the Linux VM or host that runs the controller. The Docker image already includes uv. On Debian or Ubuntu, install the system packages first:

```bash
sudo apt-get install curl ca-certificates ipmitool
```

Run Astral’s installer as your regular user. Add its default binary directory to the current shell’s search path, then verify the installation:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

The last command should print a version such as `uv 0.13.9`. Other Linux distributions can use the same installer after installing curl, CA certificates, and ipmitool with their package manager. [Astral’s installation guide](https://docs.astral.sh/uv/getting-started/installation/)

#### Run the preview

From the checkout, install the dependencies recorded in `uv.lock` and preview the fan decision:

```bash
uv sync --locked
uv run --locked ipmi_manager.py --config config/HR650X.yaml --dry-run --once
```

Check every expected CPU and GPU, the hottest sensor, its fan band, and the proposed speed. Exercise the GPU under a familiar workload with `--dry-run` for a continuous preview. The diagnostic command `uv run --locked ipmi_temps.py --config config/HR650X.yaml` always performs a single read-only poll. To start live control in the foreground:

```bash
uv run --locked ipmi_manager.py --config config/HR650X.yaml
```

### Docker and Compose

For GPU access install the NVIDIA Container Toolkit on the Docker host (inside the guest for passthrough), configure the NVIDIA runtime for Docker, and restart the engine. The GPU override uses Compose 2.30 or newer. The container runs unprivileged and uses the network to reach the BMC. Its user needs read access to the mounted configuration directory and file. Keep the password in the environment when using the sample mount. If the copied YAML is owner-readable only, grant container UID 65534 read access to the file and traversal access to the mounted directory, for example with a filesystem ACL.

```bash
docker build -t hr650x-fan:local .
docker compose -f compose.yaml -f compose.gpu.yaml run --rm fan --dry-run --once
# After verifying the preview, start live control
docker compose -f compose.yaml -f compose.gpu.yaml up -d
docker compose logs -f fan
```

For CPU-only Compose deployments, use `compose.yaml` alone and set `gpus: []`. Compose mounts `./config` read-only. Set `FAN_CONFIG_DIR` to use another directory. The service restarts with the Docker engine. To stop it, run `docker compose -f compose.yaml -f compose.gpu.yaml down` (omit the GPU file for CPU-only).

With Docker alone, the image’s default command performs a single preview:

```bash
docker run --rm --gpus all -e IPMI_PASSWORD \
  -v "$PWD/config:/config:ro" hr650x-fan:local
```

Append `--config /config/HR650X.yaml` for continuous live control. Omit `--gpus all` for a CPU-only configuration. If a build host uses an internal TLS inspection CA, supply its trusted bundle with `docker build --secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt -t hr650x-fan:local .`.

### Native service at boot

The supplied systemd service runs as `hr650x-fan`. The install step uses your distribution’s Python 3.8+ at `/usr/bin/python3`, so the service can use its environment with home directories protected. After validating the native preview, run these commands from the checkout:

```bash
sudo useradd --system --no-create-home --user-group hr650x-fan
sudo install -d /opt/hr650x-fan /etc/hr650x-fan
sudo install -m 0755 "$(command -v uv)" /opt/hr650x-fan/uv
sudo install -m 0644 ipmi_manager.py ipmi_temps.py drive_temperatures.py pyproject.toml uv.lock /opt/hr650x-fan/
sudo /opt/hr650x-fan/uv sync --directory /opt/hr650x-fan --locked --python /usr/bin/python3
sudo install -m 0640 -g hr650x-fan config/HR650X.yaml /etc/hr650x-fan/
sudo install -m 0600 /dev/null /etc/hr650x-fan/environment
sudoedit /etc/hr650x-fan/environment
```

In the environment file, set `IPMI_PASSWORD` using systemd EnvironmentFile quoting. For GPU deployments verify `sudo -u hr650x-fan nvidia-smi -L` succeeds. Grant the service account the GPU device group required by your guest driver if necessary. Stop any foreground or Compose controller for this chassis before starting the service.

```bash
sudo install -m 0644 deploy/hr650x-fan.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hr650x-fan
journalctl -fu hr650x-fan
```

To upgrade an existing service, stop it during a maintenance window, repeat the commands that install uv and the project files and run `uv sync --locked` in `/opt/hr650x-fan`. Keep your existing service account, YAML, and environment file. Install the updated unit, run `sudo systemctl daemon-reload`, and start the service again.

## Control and failure behavior

- Lower band edges are inclusive and upper edges exclusive. A reading outside its curve requests 100%. Bands must be contiguous with nondecreasing speeds. Review the example speeds for your chassis and workload.
- A hotter target applies on the next poll. Lowering the last accepted speed requires a continuously lower target for `cooldown_seconds` (default 30). The first healthy poll after startup applies its target immediately. Preview simulates the same decisions.
- An unavailable required sensor targets 100% on that poll. IPMI and SMART calls have separate timeouts. Live mode logs whether the BMC accepted the write and retries on subsequent polls. Acknowledgment confirms the command, not measured RPM. Check chassis fan RPM when commissioning live control.
- The loop reloads edits to the config and retains the last valid configuration if an edit fails validation. Logs go to stderr, the journal, or Docker logs. Single-poll exit codes are 0 for healthy telemetry and a successful action, 1 for degraded telemetry or a failed write, and 2 for invalid startup configuration.
- Run one live controller per chassis. VM shutdown, pause, loss of BMC connectivity, or process termination can leave the last manual fan setting active. Verify the BMC’s independent thermal protection and the vendor recovery procedure before relying on a guest for unattended control. The OEM command is specific to the HR650X; verify compatibility separately for other chassis.

## Tests

Run `uv run --locked -m unittest -v` from the checkout. The suite uses simulated IPMI, NVML, and drive readings and sends no hardware commands.
