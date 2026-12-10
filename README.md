[![home-assistant-thermex](https://img.shields.io/github/v/release/hsk-dk/home-assistant-thermex?display_name=release&style=plastic&labelColor=green)](https://github.com/hsk-dk/home-assistant-thermex) [![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=plastic)](https://github.com/hacs/integration) [![downloads](https://img.shields.io/github/downloads/hsk-dk/home-assistant-thermex/total?style=plastic&label=Total%20downloads)](https://github.com/hsk-dk/home-assistant-thermex) [![Buy me a coffee](https://img.shields.io/static/v1?label=Buy%20me%20a%20coffee&message=and%20say%20thanks&color=orange&logo=buymeacoffee&logoColor=white&style=plastic)](https://www.buymeacoffee.com/hskdk)

# Thermex Hood Integration

This custom component integrates Thermex extractor hoods into Home Assistant, providing comprehensive control over lighting, fan speed, filter monitoring, and advanced automation features.

---

<!-- ha-marketplace:exclude-start -->
## Installation
[![Open your Home Assistant instance and open this repository in the Marketplace (HACS before 2026.11).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=hsk-dk&repository=home-assistant-thermex&category=integration)

Install through the Home Assistant **Marketplace** (Settings → Marketplace, Home Assistant 2026.11 and newer) by searching for "Thermex Hood Integration". On earlier versions, use [HACS](https://hacs.xyz/) the same way.
<!-- ha-marketplace:exclude-end -->

---

## Setup

### Prerequisites

- A Thermex extractor hood supporting [voicelink](https://thermex.eu/advice-and-guidance/all-options/voicelink)
- The hood connected to your Wi-Fi with the **Thermex Remote** phone app, on a network Home Assistant can reach

### API Setup

In the **Thermex Remote** app:

1. Check the software version on the **ⓘ** tab (minimum required: 1.30/1.10):

   ![Check software version](https://github.com/user-attachments/assets/d5a0f1ad-e006-4d50-9a16-9d79af83f132)

2. On the **gears** tab, tap **Smart Home**, type a password under **Password** and tap **OK**. This is the API password Home Assistant asks for:

   ![Enable API](https://github.com/user-attachments/assets/c80412a1-1f13-4f23-b347-01a2cd9c2202)
   ![Set password](https://github.com/user-attachments/assets/2bc877bb-490f-4272-afdf-2f059b35dd1c)

3. Find the hood's IP address in your router's list of connected devices, under a name starting with `Thermex-ESP`, and reserve that address for it there. You do not need it if Home Assistant offers the hood under **Discovered**.

### Adding the integration

1. Download the integration. Home Assistant 2026.11 and newer then opens the setup by itself (if a repair asks for a restart, restart first). With HACS on earlier versions, restart Home Assistant. If the setup is not open, go to Settings → Devices & Services → Add Integration → **Thermex Hood**. After an update, always restart.
2. Enter your extractor hood IP address and API password, and tick **Enable Decolight** if your model has the Decolight (it can be changed later under Configure). If Home Assistant sees the hood on your network (it announces itself as `Thermex-ESP`), it is offered automatically under **Discovered**, and only the API password is needed.
3. Optionally change the options later under **Configure** on the integration entry:
   - **Enable Decolight**: turns the Decolight controls on (if your model supports it)
   - **Grease filter cleaning notice after (runtime hours)**: 1-1000 hours (default: 30)
   - **Grease filter cleaning notice after (days since reset)**: 1-365 days (default: 90)
   - **Delayed turn-off timer (minutes)**: 1-120 minutes (default: 10)

---

## Features

### Core Functionality
- **Fan Control**: Full speed control with preset modes (Low, Medium, High, Boost)
- **Light Control**: Main hood lighting and Decolight control (if supported)
- **Filter Monitoring**: Real-time filter usage tracking with customizable alerts
- **Connection Monitoring**: Real-time connection status with automatic reconnection

### Advanced Features
- **Delayed Turn-Off**: Manual activation of delayed fan turn-off with configurable timer (1-120 minutes)
- **Runtime Tracking**: Persistent filter runtime tracking with reset functionality
- **Dual Filter Alerts**: Monitor both runtime hours (default: 30h) and days since reset (default: 90 days)
- **Automatic Reconnection**: Built-in watchdog monitors connection and automatically reconnects on failures
- **Real-time Updates**: Changes made with the hood's remote show up at once; changes made by another program connected to the hood show up within about 30 seconds
- **Diagnostic Support**: Built-in diagnostics for troubleshooting (Settings → Devices → Thermex Hood → Download Diagnostics)
- **Multi-language Support**: Full localisation in English, Danish, Swedish, Norwegian, Finnish, German and Spanish

### Entities Created
- **Fan Entity**: `fan.thermex_hood` with speed presets and runtime attributes
- **Light Entities**: Main light and Decolight (if enabled)
- **Sensors**: 
  - Grease filter runtime hours, and hours until the next cleaning (counts down from the alert threshold)
  - Days until the next cleaning (counts down from the days threshold; the cleaning notice goes on when either the hours or the days run out)
  - Connection status (diagnostic, disabled by default)
  - Last reset time, and days since it
  - Delayed turn-off time (when the fan will be switched off)
- **Binary Sensor**: Filter cleaning alert (hours and days thresholds)
- **Event**: Delayed turn-off (finished, cancelled or failed)
- **Buttons**: 
  - Reset filter time (press twice within 10 seconds: the first press only asks for confirmation, to avoid resetting by mistake. Home Assistant records the first press as a press of the button, so the button's own timestamp is not proof of a reset; the "Last grease filter time reset" sensor is. Automations and scripts should use the `thermex_api.reset_runtime` action, which resets at once)
  - Start delayed turn-off
  - Cancel delayed turn-off

### How it behaves

- **Fan levels** are the four presets Low, Medium, High and Boost (25 / 50 / 75 / 100 %). There is no "off" preset: turn the fan off. Turning it on without a level uses the level it had last.
- **Entity IDs** are made from the names when the hood is added, so they follow the language of Home Assistant at that moment (the fan is `fan.thermex_hood`). Look them up under Settings → Devices & Services → Thermex Hood before copying an example from here.
- **The filter time** starts counting the first time the fan runs after the integration is added (until then the reset date and the days since it are `unknown`). Time is only counted while Home Assistant can reach the hood: when the hood is offline the counting stops, and starts again with the first status after it is back. The running time is also saved when Home Assistant stops, and every ten minutes while the fan runs.
- **The fan's attributes** (`runtime_hours`, `delayed_off_remaining` and so on) change while the fan runs (the running time in steps of 0.1 hour, the countdown every minute), so the fan's state changes regularly. In an automation that triggers on the fan, use `to:` or an `attribute:`, or it fires all the time.
- **The delayed turn-off** survives a reload or restart of Home Assistant, but only if the fan is still running when Home Assistant is back. A turn-off that is missed, because Home Assistant was down or the hood out of reach when it was due, is still carried out if both are back within 15 minutes and the fan is running; after that it is dropped. While Home Assistant cannot see the hood it cannot tell whether someone has switched the fan off and on again, so a late turn-off can stop a fan that was just restarted.
- **A delayed turn-off is cancelled** when the fan is turned off by other means (remote, app), and when it is turned on or up again (from Home Assistant or the remote). Turning it down keeps the timer.
- **The *Delayed turn-off* event** (`event.thermex_hood_delayed_turn_off`) tells how a turn-off ended: `finished` (the timer turned the fan off), `cancelled` (by you, or the fan was switched off or turned up first) or `failed` (given up, so the fan may still be running). In an automation, ignore the change from `unavailable`, as in the example below.
- **While the hood is offline** the filter sensors keep their values, and the `reset_runtime` and `cancel_delayed_off` actions still work; `start_delayed_off` gives an error. If the hood cannot be reached when Home Assistant starts (or the integration is reloaded), all entities are unavailable until it answers; `reset_runtime` still works.

### Services Available
- `thermex_api.reset_runtime`: Reset the filter time (also available as button entity)
- `thermex_api.start_delayed_off`: Start delayed turn-off timer (also available as button entity). The optional `minutes` (1-120) sets the delay for this one run; without it the configured delay is used
- `thermex_api.cancel_delayed_off`: Cancel active delayed turn-off

All three actions target the Thermex fan entity. `start_delayed_off` returns an error if the fan is not running.

---

## Configuration

### Network and privacy

The integration talks to the hood directly on your local network, over a WebSocket on port 9999. Nothing goes through a cloud. The connection is not encrypted, so the API password crosses your network in clear text each time it connects: use a password you do not use anywhere else, and give the hood a fixed IP address (a reservation in your router), ideally on a network you trust.

### Changing the IP address or password

If the hood gets a new IP address (or you change the API password in the Thermex app), use
**Settings → Devices & Services → Thermex Hood → ⋮ → Reconfigure**. Entities, history and
automations are kept: they are identified by an internal ID, not by the IP address. Leave the
password empty to keep the current one. If the hood
rejects the stored password, Home Assistant also offers a re-authentication prompt.

A hood that was found by discovery is recognised by its MAC address. When your router gives it a new IP
address, Home Assistant shows it under **Settings → Devices & Services** and asks you to confirm before
it sends the API password to the new address. A hood added
by hand learns its MAC address the first time Home Assistant sees it on the network. Discovery relies
on the DHCP messages Home Assistant can see, so it needs Home Assistant to be on the same network as
the hood; if it is not offered, add the hood manually.


---

## Compatibility

- **Home Assistant**: Version **2026.2.0** or later
- **Thermex API**: Version **1.1** (WebSocket protocol)

## Known Supported Models

- Thermex hoods with [Voicelink](https://thermex.eu/advice-and-guidance/all-options/voicelink) technology
- Minimum software version: **1.30/1.10**

## Examples

Replace the entity IDs with your own (see *How it behaves*).

**Tell me when the filter needs cleaning**
```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.thermex_hood_filter_cleaning_needed
    from: "off"
    to: "on"
actions:
  - action: notify.notify
    data:
      message: "The grease filter on the hood needs cleaning."
```

**Turn the hood off after it has run for 15 minutes** (also if you change the speed meanwhile; the *delayed turn-off* is cancelled by turning the speed up)
```yaml
triggers:
  - trigger: state
    entity_id: fan.thermex_hood
    to: "on"
    for:
      minutes: 15
actions:
  - action: fan.turn_off
    target:
      entity_id: fan.thermex_hood
```

**Tell me if a delayed turn-off failed**
```yaml
triggers:
  - trigger: state
    entity_id: event.thermex_hood_delayed_turn_off
    not_from: "unavailable"
conditions:
  - condition: state
    entity_id: event.thermex_hood_delayed_turn_off
    attribute: event_type
    state: "failed"
actions:
  - action: notify.notify
    data:
      message: "The hood fan could not be turned off."
```

**Reset the filter time when you say you have cleaned it** (a script, for example for a dashboard button; the action resets at once, while the button entity asks twice)
```yaml
sequence:
  - action: thermex_api.reset_runtime
    target:
      entity_id: fan.thermex_hood
```

## Troubleshooting

### Common Issues

1. **Connection failed when adding the hood**:
   - Verify the hood IP address and the API password
   - Check that the API is enabled in the Thermex app
   - Check that Home Assistant can reach the hood on port 9999 (same network or routed)
   - Check that the hood software is at least version 1.30/1.10
2. **Entities unavailable or connection drops**:
   - The fan and lights become unavailable while the hood is offline and recover automatically; the integration reconnects by itself
   - A hood that loses power or drops off the network without closing the connection is detected by the connection watchdog, marked unavailable and reconnected
   - If the hood keeps closing the connection right after it opens, the integration waits longer between attempts (5 seconds, doubling up to 60) and only logs at debug level after the first few; it goes back to normal as soon as a connection holds
   - After an hour offline, a notice appears under **Settings → System → Repairs** with things to check; it goes away when the hood is back
   - The *Connection status* sensor (diagnostic, disabled by default) shows the state and why the last connection was lost
   - Set the log level to debug (see below) and check the Home Assistant log for details
3. **Filter alert not working**:
   - The integration sends no message by itself: the *Filter cleaning needed* sensor turns on. To be told, use an automation like the first one under [Examples](#examples)
   - Check the hours and days limits in the integration options
   - Runtime is only counted while the fan runs
   - The alert triggers when EITHER the hours OR the days limit is exceeded
   - Use the reset button or the `thermex_api.reset_runtime` action after you have cleaned the filter

### Removing the integration

Go to Settings → Devices & Services → Thermex Hood → ⋮ → **Delete**. The entities, the device and the stored filter time are removed with it, so a hood you add again starts from zero. To change the address or the password, use **Reconfigure** instead, which keeps them. Then remove the files from `custom_components/thermex_api` (or uninstall it in the Marketplace or HACS) and restart Home Assistant.

### Debug Information

For a bug report, collect both of these under **Settings → Devices & Services → Thermex Hood**:

- **Debug log:** choose **Enable debug logging**, make the problem happen, then choose **Disable debug logging**. The log file is downloaded.
- **Diagnostics:** choose **⋮ → Download diagnostics** next to the hood. The password and addresses are removed.

If the problem happens while Home Assistant starts, turn on debug logging in `configuration.yaml` instead and restart:
```yaml
logger:
  logs:
    custom_components.thermex_api: debug
```

---

<!-- ha-marketplace:exclude-start -->
## Development

### Running Tests

This integration includes a comprehensive test suite with unit and integration tests.

#### Install Test Dependencies
```bash
pip install -r requirements_test.txt
```

#### Run Tests
```bash
# Run all tests
pytest

# Run with coverage report
pytest --cov --cov-report=html

# Run specific test file
pytest tests/test_runtime_manager.py
```

See [tests/README.md](tests/README.md) for detailed testing documentation.

### CI/CD

The project uses GitHub Actions for automated testing:
- **Tests**: Run on every push and PR
- **Coverage**: Automatic coverage reports on PRs
- **Code Validation**: Ruff, mypy (against the latest Home Assistant), Hassfest and HACS validation

---

## Contributing

Issues and feature requests are welcome! Please use the [GitHub Issues](https://github.com/hsk-dk/home-assistant-thermex/issues) page.

### Development Workflows

This repository uses automated workflows for release management:

- **📖 [Complete Workflows Guide](WORKFLOWS_GUIDE.md)** - Detailed documentation for developers and maintainers
- **🚀 [Quick Reference](WORKFLOWS_QUICKREF.md)** - Quick lookup for common tasks

#### For Contributors
1. Use proper branch naming: `feature/new-sensor`, `fix/bug-description`
2. Start PR titles with `feat:`, `fix:`, `docs:` or `chore:`; the title is what the release notes show

#### For Maintainers
- **Creating Releases**: Use the automated workflows in GitHub Actions
- **Release Notes**: Drafted from PR titles
- **Pre-releases**: Available for testing new features

See the [workflows documentation](WORKFLOWS_GUIDE.md) for complete details on titles, labels, and release processes.

<!-- ha-marketplace:exclude-end -->

## Support

**Problems and questions:** [open an issue](https://github.com/hsk-dk/home-assistant-thermex/issues/new/choose), with the debug log and diagnostics described under [Debug Information](#debug-information).

This integration is maintained in my spare time and tested on my own hood. If it is useful to you, a coffee is a nice way to say thanks. Bug reports and test results are just as welcome.

[![Buy me a coffee](https://img.shields.io/static/v1?label=Buy%20me%20a%20coffee&message=and%20say%20thanks&color=orange&logo=buymeacoffee&logoColor=white&style=plastic)](https://www.buymeacoffee.com/hskdk)
