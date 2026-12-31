# OctoPrint Power Webhook

A small OctoPrint plugin that switches the printer's power supply through a webhook and manages the printer connection around it.

## Features

- **Power ON/OFF buttons** in the OctoPrint top bar. The OFF button asks for confirmation first.
- **Automatic connection** to the printer after a configurable delay (default: 10 seconds) following a POWER ON request.
- **Print-after-upload handling**: a file upload with `print=true` that arrives while the printer is not operational is held while the plugin sends POWER ON, connects, and waits for the printer to become ready. The upload then continues normally and OctoPrint starts the print.
- **Idle power off** after a configurable duration (default: 15 minutes). GCODE activity resets the timer; standard OctoPrint polling commands (`M105` and `M27`) do not.
- **Immediate power off on printer errors** (for example thermal runaway). The webhook request includes the reported `error_message`.

## Installation

### Via the OctoPrint plugin manager

Build the plugin archive (or download one from the GitHub releases page):

```bash
python -m build
```

Then in OctoPrint open **Settings > Plugin Manager > Get New Plugins** and use **"... from an uploaded file"** to upload `dist/octoprint_powerwebhook-<version>-py3-none-any.whl` (or the `.tar.gz` archive). Restart OctoPrint and configure the plugin under **Settings > Power Webhook**.

### Into OctoPrint's Python environment

```bash
/path/to/octoprint/venv/bin/pip install "https://github.com/djh20/OctoPrint-PowerWebhook/archive/refs/heads/main.zip"
```

Restart OctoPrint, then enable **Power Webhook** in the plugin manager and configure it under **Settings > Power Webhook**.

### Development install

```bash
git clone https://github.com/djh20/OctoPrint-PowerWebhook.git
/path/to/octoprint/venv/bin/pip install -e OctoPrint-PowerWebhook
```

Run the unit tests with:

```bash
pip install pytest flask requests
pytest
```

## Settings

| Setting | Default | Description |
| --- | --- | --- |
| Webhook URL | *(empty)* | URL that receives the HTTP POST requests. Must be configured for the plugin to work. |
| Connect delay (seconds) | `10` | Delay between sending POWER ON and attempting to connect to the printer. |
| Connection timeout (seconds) | `60` | Additional time to wait for the connection to become operational (used when holding print-after-upload requests). |
| Idle power off (minutes) | `15` | Idle duration before POWER OFF is sent. Set to `0` to disable idle power off. |

## Webhook requests

The plugin sends `POST` requests with a JSON body (`Content-Type: application/json`).

Power on:

```json
{
  "action": "power_on",
  "reason": "ui"
}
```

`reason` is `"ui"` for the top-bar button or `"upload"` when triggered by a print-after-upload request.

Power off:

```json
{
  "action": "power_off",
  "reason": "error",
  "error_message": "Thermal runaway"
}
```

`reason` is one of `"ui"`, `"idle"`, or `"error"`. `error_message` is only included for `"error"` requests. Any non-2xx response or network error is logged as a failure.

The plugin does not require a particular webhook receiver; it just needs to respond with a 2xx status after switching the power.

## Behavior details

- **Upload interception**: the plugin listens on OctoPrint's API `before_request` hook and matches `POST /api/files/<target>` requests with `print=true`. If the printer is already ready, the request is untouched. If it is printing or paused, it is untouched as well and OctoPrint's normal behavior applies. If it is offline/not operational, the request is held until the printer becomes operational or `connect_delay + connect_timeout` expires. A webhook failure returns HTTP 502, and a connection timeout returns HTTP 504, so the upload is not silently started without a printer.
- **Idle detection** only triggers while the printer is operational and neither printing nor paused. Sending any non-polling GCODE keeps resetting the timer, and the countdown starts fresh when the printer transitions back to idle (for example after a print finishes). After POWER OFF, the plugin disconnects from the printer so OctoPrint does not stay attached to a powered-down machine.
- **Error handling** listens for OctoPrint's `Error` event. The POWER OFF request is sent from a separate thread so the event queue is not blocked. Errors occurring within 10 seconds of a successful POWER OFF are ignored to avoid a duplicate request caused by the power cut itself.
- **Authentication**: the plugin's simple API endpoints require a logged-in OctoPrint user.

## Releasing

Releases are created manually with the **Release** GitHub Actions workflow:

1. Bump `__plugin_version__` in `octoprint_powerwebhook/__init__.py` and the version in `setup.py` to the same value, commit, and push to `main`.
2. In GitHub open **Actions > Release > Run workflow** on `main` (or run `gh workflow run release.yml --ref main`).
3. The workflow checks that it is running on `main`, verifies both version strings match, and fails if tag/release `v<version>` already exists. It then runs the tests, builds the wheel and source distribution, creates tag `v<version>`, and creates a draft GitHub release with both archives attached.
4. Review and publish the draft from the repository's Releases page.

The workflow does not bump versions itself, and it must be run from `main`.

## License

MIT
