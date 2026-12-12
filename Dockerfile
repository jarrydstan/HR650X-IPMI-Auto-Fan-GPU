FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ipmitool && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=build_ca,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir -r requirements.txt
COPY --chmod=0444 ipmi_manager.py ipmi_temps.py ./
ENV FAN_CONFIG=/config/HR650X.yaml PYTHONDONTWRITEBYTECODE=1 NVIDIA_DRIVER_CAPABILITIES=utility
USER 65534:65534
ENTRYPOINT ["python", "/app/ipmi_manager.py"]
CMD ["--dry-run", "--once"]
