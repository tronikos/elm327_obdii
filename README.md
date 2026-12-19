# elm327_obdii

[![PyPI Version](https://img.shields.io/pypi/v/elm327-obdii.svg)](https://pypi.org/project/elm327-obdii/)
[![Python Versions](https://img.shields.io/pypi/pyversions/elm327-obdii.svg)](https://pypi.org/project/elm327-obdii/)
[![Pytest](https://github.com/tronikos/elm327_obdii/actions/workflows/pytest.yml/badge.svg)](https://github.com/tronikos/elm327_obdii/actions/workflows/pytest.yml)
[![Pre-commit](https://github.com/tronikos/elm327_obdii/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/tronikos/elm327_obdii/actions/workflows/pre-commit.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A Python 3.12+ library for reading vehicle diagnostic data from ELM327 Bluetooth Low Energy (BLE) OBD-II adapters.

Framework-agnostic core powering the [ELM327 OBD-II BLE integration for Home Assistant](https://github.com/tronikos/elm327_obdii_ble).

## Features

- **BLE transport with dynamic GATT discovery**: Connects via `bleak` + `bleak-retry-connector` and automatically discovers read/write serial characteristics when non-standard UUIDs are used.
- **Standard OBD-II Mode 01 PIDs**: Scans ECU-supported PIDs and decodes standard parameters (RPM, speed, coolant temperature, fuel level, etc.) via `py-obdii`.
- **Community vehicle profiles**: Fetches and imports vehicle-specific custom PIDs at runtime from [OBDb](https://github.com/OBDb) (800+ models) and [WiCAN](https://github.com/meatpiHQ/wican-fw) (90+ profiles).
- **11-bit and 29-bit CAN addressing**: Manages `ATSH`, `ATCP`, `ATCRA`, `ATCEA` (extended addressing), `ATSP7`, and `ATFCSH`/`ATFCSD`/`ATFCSM1` flow control, plus ISO 15765-2 multi-frame reassembly.
- **Structured `fmt` decoder**: Safe, eval-free bit-field extraction with Motorola/Intel byte order, signed two's complement, linear scaling, clamping, null sentinels, and enumerations.
- **12V battery-protection polling state machine**: Hysteresis voltage gating via `AT RV` (`CAR_ON`, `GRACE_PERIOD`, `CAR_OFF`, `OUT_OF_RANGE`) so parked vehicles are not drained.
- **Standalone CLI**: Built-in interactive setup wizard and polling tool (`python -m elm327_obdii`).

## Installation

Requires Python 3.12 or newer.

```bash
pip install elm327_obdii
```

## Quick Start

### Polling Standard and Custom PIDs

```python
import asyncio
import bleak
from elm327_obdii import (
    RECOMMENDED_DEFAULTS,
    Poller,
    PollerConfig,
    ProfileConfig,
)

# Common ELM327 BLE serial UUIDs (TransportBLE falls back to dynamic GATT
# discovery automatically if your adapter uses different characteristics).
UUID_WRITE = "0000fff2-0000-1000-8000-00805f9b34fb"
UUID_READ = "0000fff1-0000-1000-8000-00805f9b34fb"


async def main() -> None:
    ble_device = await bleak.BleakScanner.find_device_by_address("AA:BB:CC:DD:EE:FF")
    if ble_device is None:
        raise RuntimeError("Adapter not found")

    config = PollerConfig(
        profile=ProfileConfig(standard_pids=list(RECOMMENDED_DEFAULTS)),
        atrv_supported=True,
        voltage_check_enabled=True,
        voltage_on=13.1,
        voltage_off=13.0,
        grace_seconds=30,
    )
    poller = Poller(config)
    loop = asyncio.get_running_loop()

    connected = await asyncio.to_thread(
        poller.connect, ble_device, loop, UUID_WRITE, UUID_READ
    )
    if not connected:
        raise RuntimeError("Could not connect to adapter")

    try:
        result = await asyncio.to_thread(poller.poll_once)
        print(f"State: {result.state.value}, Voltage: {result.voltage}")
        print(f"Data: {result.data}")
    finally:
        await asyncio.to_thread(poller.disconnect)


asyncio.run(main())
```

### Probing an Adapter

Use `probe_adapter` to verify BLE connectivity, discover actual GATT UUIDs, check `AT RV` battery-voltage support, and scan supported Mode 01 PIDs:

```python
import asyncio
import bleak
from elm327_obdii import probe_adapter


async def probe(address: str) -> None:
    device = await bleak.BleakScanner.find_device_by_address(address)
    if device is None:
        return
    result = await asyncio.to_thread(
        probe_adapter,
        device,
        asyncio.get_running_loop(),
        "0000fff2-0000-1000-8000-00805f9b34fb",
        "0000fff1-0000-1000-8000-00805f9b34fb",
        10.0,
    )
    print(result.success, result.uuid_write, result.uuid_read)
    print("Supported PIDs:", result.scanned_supported)
```

### Fetching and Importing Community Profiles

#### OBDb (recommended for EVs and modern multi-ECU vehicles)

`fetch_obdb_vehicles` paginates the `OBDb` GitHub organization via the GitHub REST API. Set `GITHUB_TOKEN` or `GH_TOKEN` in the environment (or pass `token=...`) to avoid GitHub's 60 req/hr unauthenticated rate limit.

```python
import aiohttp
from elm327_obdii import (
    extract_obdb_model_years,
    fetch_obdb_repo_default_json,
    fetch_obdb_vehicles,
    import_obdb_profile,
)


async def load_obdb_profile(make: str, model: str, year: int | None = None):
    async with aiohttp.ClientSession() as session:
        vehicles = await fetch_obdb_vehicles(session)
        repo = vehicles[(make, model)]
        repo_default = await fetch_obdb_repo_default_json(
            session, make, model, repo=repo
        )
    if repo_default is None:
        return None
    available_years = extract_obdb_model_years(repo_default)
    print("Model years with differing definitions:", available_years)
    return import_obdb_profile(
        repo_default=repo_default,
        selected_year=year,
        make=make,
        model=model,
    )
```

#### WiCAN

```python
import aiohttp
from elm327_obdii import fetch_wican_profiles, import_wican_profile


async def load_wican_profile(car_model: str):
    async with aiohttp.ClientSession() as session:
        profiles = await fetch_wican_profiles(session)
    return import_wican_profile(profiles[car_model])
```

## Structured `fmt` Formula Format

Custom PIDs decode responses using a JSON-serializable `fmt` dictionary applied to the **clean payload** (data bytes only, after CAN header, ISO-TP PCI bytes, mode echo, and PID echo have been stripped). Bit numbering is Motorola (MSB-first within each byte, `bix = 0` is bit 7 of byte 0).

| Key | Type | Required | Description |
| --- | --- | --- | --- |
| `bix` | `int` | Yes | Zero-based bit offset into the clean payload (`>= 0`). |
| `len` | `int` | Yes | Field width in bits (`1..64`). |
| `mul` | `float` | No | Multiplier applied to raw integer (`default: 1`). |
| `div` | `float` | No | Divisor applied to raw integer (`default: 1`, must not be `0`). |
| `add` | `float` | No | Offset added after `raw * mul / div` (`default: 0`). |
| `sign` | `bool` | No | Interpret extracted bits as two's complement signed integer. |
| `blsb` | `bool` | No | Reverse byte order before extraction (Intel / little-endian). |
| `min` / `max` | `float` | No | Inclusive clamp bounds applied to scaled numeric values. |
| `nullmin` / `nullmax` | `float` | No | Inclusive sentinel bounds: values `<= nullmin` or `>= nullmax` return `None`. |
| `map` | `dict[str, str]` | No | Integer-string lookup table for enumeration signals (returns `str` or `None`). |

Helper functions `validate_fmt`, `evaluate_fmt`, `make_fmt_evaluator`, `parse_formula_string`, `fmt_to_string`, `form_input_to_fmt`, and `form_input_to_fmt_from_hybrid` are exported at the top level of `elm327_obdii`.

## Polling State Machine

When `atrv_supported` and `voltage_check_enabled` are enabled, `Poller.poll_once()` queries `AT RV` before running the query plan:

| State (`PollingState`) | Meaning |
| --- | --- |
| `out_of_range` | Initial state before a vehicle is detected (or after `poller.reset_state()`). |
| `car_on` | Voltage is at or above threshold (`voltage_on` when waking from `car_off`, `voltage_off` otherwise); full query plan runs. |
| `grace_period` | Voltage dropped below `voltage_off` for less than `grace_seconds`; query plan still runs to handle brief dips. |
| `car_off` | Voltage stayed below `voltage_off` past `grace_seconds`; query plan is skipped so callers can disconnect and slow down polling. |

Calling `poller.disconnect()` closes the BLE link and resets connection-scoped adapter state while preserving `poller.state`. Call `poller.reset_state()` to return the state machine to `PollingState.OUT_OF_RANGE`.

## CLI Usage

Run the built-in CLI against any BLE OBD-II adapter:

```bash
python -m elm327_obdii
```

### First Run — Setup Wizard

When `~/.elm327_obdii_config.json` does not exist yet, the CLI launches an interactive wizard:

1. **Scan** for nearby BLE adapters.
2. **Select** an adapter from the numbered list.
3. **Choose a vehicle profile**:
   - `None` — standard Mode 01 PIDs only (`RECOMMENDED_DEFAULTS`).
   - `WiCAN` — fetches `vehicle_profiles.json` and lets you pick a model.
   - `OBDb` — fetches the OBDb catalog from GitHub (respects `GITHUB_TOKEN`/`GH_TOKEN`) and walks through make, model, and year selection.
4. **Probe** the adapter to confirm `AT RV` support and discover GATT UUIDs.
5. **Save** the configuration to `~/.elm327_obdii_config.json`.

### Subsequent Runs — Polling Loop

```text
--- poll #1 ---
state:    car_on
voltage:  14.23 V
success:  True
data:
  ENGINE_SPEED: 1500.0
  FUEL_LEVEL: 87.5
(sleeping 10.0s until next poll)
```

The poll interval adapts automatically (~10s while `car_on`, ~5 min while `car_off`). Press `Ctrl+C` to disconnect and exit.

### Command-line Flags

| Flag | Description |
| --- | --- |
| `-d`, `--debug` | Enable `DEBUG` logging for `elm327_obdii` and `obdii`. |
| `-c PATH`, `--config PATH` | Path to the config file (default: `~/.elm327_obdii_config.json`). |
| `--reconfigure` | Re-run the setup wizard and overwrite the saved config on success. |
| `--no-profile` | Ignore the saved profile and poll only `RECOMMENDED_DEFAULTS`. |
| `--interval SECONDS` | Override the poll interval in seconds. |
| `--once` | Poll once and exit instead of looping. |
| `--list-pids` | Print every PID in the query plan and exit without connecting. |

### Config File Format

```json
{
  "address": "AA:BB:CC:DD:EE:FF",
  "uuid_read": "0000fff1-0000-1000-8000-00805f9b34fb",
  "uuid_write": "0000fff2-0000-1000-8000-00805f9b34fb",
  "atrv_supported": true,
  "voltage_check": true,
  "voltage_on": 13.1,
  "voltage_off": 13.0,
  "grace_seconds": 30,
  "profile": {
    "standard_pids": ["FUEL_LEVEL"],
    "custom_pids": [
      {
        "id": "EGOLF_HVBAT_SOC",
        "name": "HV battery charge",
        "mode": "22",
        "query": "028C",
        "fmt": {"bix": 0, "len": 8, "mul": 100, "div": 255, "min": 0, "max": 100},
        "can_header": "7E5",
        "can_filter": "7ED",
        "unit": "%",
        "device_class": "battery",
        "state_class": "measurement"
      }
    ]
  }
}
```

The `profile` block is the serialized form of `ProfileConfig.to_dict()`.

## Data Sources and Licensing

The library fetches vehicle profile definitions at runtime from:

- [OBDb](https://github.com/OBDb) — community-maintained database of 800+ vehicle models by OBDb contributors, licensed under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).
- [WiCAN](https://github.com/meatpiHQ/wican-fw) — `meatpiHQ/wican-fw` repository with 90+ vehicle profiles, licensed under [GPL-3.0](https://www.gnu.org/licenses/gpl-3.0.html).

Fetched profile data remains subject to those upstream licenses. This library is licensed under Apache 2.0 and does not bundle or redistribute upstream profiles.

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[test]"

# Run unit tests with coverage
pytest --cov=elm327_obdii --cov-report=term-missing

# Run live network tests against OBDb and WiCAN (GITHUB_TOKEN recommended)
GITHUB_TOKEN=... pytest -m network --run-network

# Install and run pre-commit hooks (ruff, mypy, yamllint, markdownlint, codespell)
python -m pip install pre-commit
pre-commit install
pre-commit run --all-files
```

## License

Apache License 2.0 — see [LICENSE](LICENSE) for details.

The offline test fixtures in `tests/fixtures/obdb_egolf/` are sourced from the [OBDb Volkswagen e-Golf repository](https://github.com/OBDb/Volkswagen-e-Golf) and are licensed under [CC-BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). See [tests/fixtures/obdb_egolf/README.md](tests/fixtures/obdb_egolf/README.md) for details.
