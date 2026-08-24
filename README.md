# SOLIX Virtual Meter for Home Assistant

A configurable Home Assistant add-on that aggregates arbitrary power sensors and exposes the result through:

- a local Shelly Pro 3EM-compatible HTTP/RPC surface;
- a `/healthz` endpoint suitable for a Home Assistant REST sensor;
- an included automation blueprint that safely drives an Anker SOLIX Solarbank 2 output-power entity from the aggregate.

The project was built to combine loads measured by different ecosystems (Anker, Shelly, Zigbee, Matter, etc.) without double counting.

> **Important:** the Shelly API implementation is local-only. It does not create a manufacturer-provisioned Shelly Cloud identity and will therefore remain offline in cloud integrations that require a real Shelly device. For Anker SOLIX, the verified working route is the included direct Home Assistant controller blueprint.

## Features

- Add and subtract arbitrary Home Assistant sensor entities.
- Reject `unknown`, `unavailable`, non-numeric, non-finite, and stale values.
- Clamp the aggregate to a configured safe range.
- Hold the last value only briefly during a complete Home Assistant API outage, then fail to zero.
- Local Shelly Gen2-style GET and JSON-RPC endpoints.
- Health metadata (`ok`, error, update time, and per-entity contributions).
- Fail-safe SOLIX controller with cloud/admin/error/mode guards, stale-data checks, deadband, output limits, rate limiting, and bounded steps.
- No external Python dependencies.

## Installation

1. In Home Assistant, open **Settings → Add-ons → Add-on Store**.
2. Add this GitHub repository as a custom add-on repository.
3. Install **SOLIX Virtual Meter**.
4. Configure `include_entities` and, if needed, `subtract_entities`.
5. Choose a unique locally administered unicast `device_mac` for each installation. Do not copy a real Shelly device identity.
6. Start the add-on and check its log and `http://<home-assistant-ip>/healthz`.

The add-on uses host networking and listens on port 80 by default. Change `listen_port` if that port is already occupied.

## Add-on configuration

```yaml
include_entities:
  - sensor.whole_home_power
  - sensor.workshop_power
subtract_entities:
  - sensor.workshop_power_already_in_whole_home
poll_interval: 1.0
stale_after: 180
api_failure_hold: 5
min_power: 0
max_power: 800
listen_port: 80
device_name: SOLIX Virtual Meter
device_mac: 02A1B2C3D4E5
device_ip: 192.0.2.10
wifi_ssid: Home Network
```

`device_ip` and `wifi_ssid` are descriptive fields returned by the emulated Shelly API; they do not configure networking.

### Aggregation semantics

```text
aggregate = clamp(sum(include_entities) - sum(subtract_entities), min_power, max_power)
```

An invalid or stale individual entity contributes zero. If the Home Assistant API itself fails, the previous aggregate is retained for at most `api_failure_hold` seconds and then becomes zero.

## Endpoints

- `GET /healthz`
- `GET /shelly`
- `GET /rpc/Shelly.GetDeviceInfo`
- `GET /rpc/EM.GetStatus?id=0`
- `GET /rpc/Shelly.GetStatus`
- `POST /rpc` and `POST /rpc/`
- `GET /status` (legacy-compatible summary)

The service has no HTTP authentication. Expose it only on a trusted LAN; do not port-forward it to the internet.

## Direct SOLIX control

Copy `anker_virtual_meter_controller_blueprint.yaml` to:

```text
/config/blueprints/automation/<namespace>/anker_virtual_meter_controller.yaml
```

Create a REST sensor from `/healthz`, preserving these attributes:

- `ok`
- `error`
- `updated_at`

Then instantiate the blueprint with the entities exposed by the Anker SOLIX Home Assistant integration:

- aggregate demand sensor;
- output-power `number` entity;
- system-administration `binary_sensor`;
- usage-mode `select`;
- cloud-state sensor;
- error-code sensor.

Before enabling the automation, verify the exact entities and supported mode on your installation. Use a conservative maximum output and retain a tested rollback path. The blueprint refuses to act unless administration is enabled, cloud state is `online`, error code is `0`, the required mode is active, and the aggregate health data is current and valid.

## Shelly Cloud limitation

The local RPC surface can be discovered by local clients, but a genuine Shelly Cloud online state requires manufacturer-issued provisioning credentials and an authenticated cloud connection. This project deliberately does not copy device keys, impersonate an existing Shelly, or claim cloud connectivity. Setting a local JSON field to `connected: true` would not make the device online in Shelly's backend.

## Development

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile anker_virtual_meter/server.py

docker build -t solix-virtual-meter-test anker_virtual_meter
```

## Compatibility and trademarks

Tested with Home Assistant add-on environments on `amd64` and `aarch64` and with the entity model provided by the community Anker SOLIX integration. Firmware and cloud APIs can change; verify behavior before relying on it for energy control.

This project is independent and is not affiliated with or endorsed by Anker Innovations, Shelly Group, or Home Assistant. Anker, SOLIX, Shelly, and Home Assistant are trademarks of their respective owners.

## License

MIT — see [LICENSE](LICENSE).
