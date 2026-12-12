FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ipmitool openssh-client smartmontools && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY --chmod=0444 pyproject.toml uv.lock ./
RUN --mount=type=secret,id=build_ca,target=/etc/ssl/certs/ca-certificates.crt UV_SYSTEM_CERTS=true uv sync --locked --no-cache --no-managed-python
COPY --chmod=0444 ipmi_manager.py ipmi_temps.py drive_temperatures.py ./
ENV FAN_CONFIG=/config/HR650X.yaml PYTHONDONTWRITEBYTECODE=1 NVIDIA_DRIVER_CAPABILITIES=utility
USER 65534:65534
ENTRYPOINT ["uv", "run", "--offline", "--no-cache", "--no-sync", "ipmi_manager.py"]
CMD ["--dry-run", "--once"]
