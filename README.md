# xbloom-py

Async Python library for [xBloom Studio](https://xbloom.com) coffee brewers:
the BLE protocol, recipe validation, over-the-air firmware updates, the
optional cloud account API, and the community recipe hub.

Unofficial, and not affiliated with or endorsed by xBloom. See
[Disclaimer](#disclaimer).

## Install

```bash
pip install xbloom-py            # pure-python core: spec, recipes, validation
pip install "xbloom-py[ble]"     # + local Bluetooth control
pip install "xbloom-py[cloud]"   # + cloud account, recipe sync, firmware check, community hub
pip install "xbloom-py[all]"     # everything
```

Import as `xbloom`:

```python
from xbloom import spec, recipe_validate
```

Dependencies are declared with lower bounds only and no upper pins, so the
package drops into an environment that already pins these without fighting it.

## What is in it

| Module | Needs | What it does |
|---|---|---|
| `spec` | — | Machine constants: ranges, enums, pattern and unit maps. The single source of truth. |
| `recipe_validate` | — | Validate and normalise recipe dictionaries. |
| `brew_scale` | — | Scale a recipe's dose and water. |
| `models` | — | Recipe and reading dataclasses. |
| `exceptions` | — | `XBloomError`, `XBloomAPIError`. |
| `ble` | `[ble]` at runtime | Frame encoding/decoding, ACK-gated send/confirm, packet builders. |
| `mode_listener` | `[ble]` at runtime | Live knob and scale event stream. |
| `client` | `[cloud]` | Share-link recipe fetching. |
| `cloud` | `[cloud]` | Account login, recipe CRUD, the app's Trending, For You and Tea recipes, firmware version check. |
| `community` | `[cloud]` at runtime | Search and read the community recipe hub, without signing in. |

`ble` and `mode_listener` import their Bluetooth dependencies lazily, so
they can be imported for packet construction with no extras installed.

## Development

```bash
uv sync --all-extras
uv run pytest
```

The suite runs without extras too; `test_cloud.py` is skipped when `aiohttp`
and `cryptography` are absent.

## Disclaimer

This is an independent, community project. It is **not affiliated with,
authorized, or endorsed by xBloom**. "xBloom" is used only to say which machine
this talks to. It communicates with the machine over its local BLE protocol,
worked out for interoperability, which may change at any time with a firmware
update and break this library without warning.

The software is provided **as is, without warranty of any kind**, express or
implied. You use it at your own risk, and the authors and contributors are not
liable for any damage, loss, or injury resulting from its use. See the
[Firmware updates](#firmware-updates) section for the risk that matters most.

## License

MIT
