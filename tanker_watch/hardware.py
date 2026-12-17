from __future__ import annotations

import json
import logging
import os
import ctypes
from pathlib import Path
# This module invokes only the fixed Windows PowerShell binary and static script below.
import subprocess  # nosec B404
import threading
from time import monotonic
from typing import Any


LOG = logging.getLogger(__name__)

_WINDOWS_TEMPERATURE_SCRIPT = r"""
$cpu = $null
$gpu = $null
try {
  $zones = Get-CimInstance Win32_PerfFormattedData_Counters_ThermalZoneInformation -ErrorAction Stop |
    Where-Object { $_.HighPrecisionTemperature -gt 0 }
  if ($zones) {
    $cpu = ($zones | ForEach-Object { ($_.HighPrecisionTemperature / 10) - 273.15 } |
      Measure-Object -Maximum).Maximum
  }
} catch {}
try {
  $smiPath = Join-Path ([Environment]::GetFolderPath('System')) 'nvidia-smi.exe'
  if (Test-Path -LiteralPath $smiPath -PathType Leaf) {
    $values = @(& $smiPath --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>$null |
      ForEach-Object { if ($_ -match '^\s*([0-9]+(?:\.[0-9]+)?)') { [double]$Matches[1] } })
    if ($values.Count -gt 0) { $gpu = ($values | Measure-Object -Maximum).Maximum }
  }
} catch {}
[ordered]@{cpu=$cpu;gpu=$gpu} | ConvertTo-Json -Compress
"""


def _valid_temperature(value: Any) -> float | None:
    try:
        temperature = float(value)
    except (TypeError, ValueError):
        return None
    return round(temperature, 1) if 0 < temperature < 150 else None


def parse_temperature_payload(payload: str) -> dict[str, float | None]:
    try:
        data = json.loads(payload.strip())
    except (json.JSONDecodeError, AttributeError):
        return {"cpu_temperature_c": None, "gpu_temperature_c": None}
    return {
        "cpu_temperature_c": _valid_temperature(data.get("cpu")),
        "gpu_temperature_c": _valid_temperature(data.get("gpu")),
    }


def read_windows_temperatures() -> dict[str, float | None]:
    empty = {"cpu_temperature_c": None, "gpu_temperature_c": None}
    if os.name != "nt":
        return empty
    system_directory_buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(  # type: ignore[attr-defined]
        system_directory_buffer,
        len(system_directory_buffer),
    )
    if length <= 0 or length >= len(system_directory_buffer):
        return empty
    system_directory = Path(system_directory_buffer.value)
    powershell = (
        system_directory
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    if not powershell.is_file():
        return empty
    try:
        # The executable path and every argument are fixed; no request data reaches this call.
        completed = subprocess.run(  # nosec B603
            [
                str(powershell),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _WINDOWS_TEMPERATURE_SCRIPT,
            ],
            capture_output=True,
            text=True,
            timeout=7,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return empty
    return parse_temperature_payload(completed.stdout) if completed.returncode == 0 else empty


class HardwareTemperatureMonitor:
    """Poll slow Windows hardware sensors off the inference thread."""

    def __init__(self, refresh_seconds: float = 10.0) -> None:
        self._refresh_seconds = max(2.0, refresh_seconds)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._values: dict[str, float | None] = {
            "cpu_temperature_c": None,
            "gpu_temperature_c": None,
        }
        self._updated_at: float | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="hardware-temperatures",
            daemon=True,
        )

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            values = read_windows_temperatures()
            with self._lock:
                self._values = values
                self._updated_at = monotonic()
            self._stop.wait(self._refresh_seconds)

    def snapshot(self) -> dict[str, float | None]:
        with self._lock:
            values = dict(self._values)
            updated_at = self._updated_at
        values["temperature_sensor_age_seconds"] = (
            round(max(0.0, monotonic() - updated_at), 1)
            if updated_at is not None
            else None
        )
        return values

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=8)
