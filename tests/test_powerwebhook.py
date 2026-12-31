import logging
import threading
import time

import pytest
from flask import Blueprint, Flask, jsonify

import octoprint_powerwebhook as plugin_module


class FakeSettings:
    def __init__(self, **values):
        self.values = values

    def get(self, path):
        key = ".".join(path) if isinstance(path, (list, tuple)) else path
        return self.values.get(key)

    def get_int(self, path):
        value = self.get(path)
        if value is None:
            return None
        return int(value)


class FakeResponse:
    status_code = 200

    def raise_for_status(self):
        pass


class FakePrinter:
    def __init__(self):
        self.operational = False
        self.printing = False
        self.paused = False
        self.error = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.connect_sets_operational = True

    def is_operational(self):
        return self.operational

    def is_printing(self):
        return self.printing

    def is_paused(self):
        return self.paused

    def is_error(self):
        return self.error

    def get_state_string(self):
        if self.operational:
            return "Operational"
        return "Offline"

    def connect(self):
        self.connect_calls += 1
        if self.connect_sets_operational:
            self.operational = True

    def disconnect(self):
        self.disconnect_calls += 1
        self.operational = False


class FakePluginManager:
    def __init__(self):
        self.messages = []

    def send_plugin_message(self, identifier, payload):
        self.messages.append((identifier, payload))


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def webhook_calls(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(plugin_module.requests, "post", fake_post)
    return calls


@pytest.fixture
def printer():
    return FakePrinter()


@pytest.fixture
def plugin(printer, webhook_calls):
    instance = plugin_module.PowerWebhookPlugin()
    instance._settings = FakeSettings(
        webhook_url="http://power.local/hook",
        connect_delay=0,
        connect_timeout=2,
        idle_timeout_minutes=15,
    )
    instance._printer = printer
    instance._logger = logging.getLogger("powerwebhook-tests")
    instance._identifier = "powerwebhook"
    instance._plugin_manager = FakePluginManager()
    yield instance
    instance.on_shutdown()


def call_api(plugin, command, data=None):
    with Flask(__name__).app_context():
        result = plugin.on_api_command(command, data or {})
    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code
    return response.get_json(), status


def test_ui_power_on_sends_webhook_and_connects(plugin, printer, webhook_calls):
    response, status = call_api(plugin, "power_on")

    assert status == 200
    assert webhook_calls[0]["json"] == {"action": "power_on", "reason": "ui"}
    assert response["powered_on"] is True
    assert wait_for(lambda: printer.connect_calls == 1)
    assert printer.is_operational()


def test_ui_power_off_sends_webhook_and_disconnects(plugin, printer, webhook_calls):
    printer.operational = True

    response, status = call_api(plugin, "power_off")

    assert status == 200
    assert webhook_calls[-1]["json"] == {"action": "power_off", "reason": "ui"}
    assert response["powered_on"] is False
    assert printer.disconnect_calls == 1
    assert not printer.is_operational()


def test_configured_connection_delay_is_respected(printer, webhook_calls):
    instance = plugin_module.PowerWebhookPlugin()
    instance._settings = FakeSettings(
        webhook_url="http://power.local/hook",
        connect_delay=60,
        connect_timeout=2,
        idle_timeout_minutes=15,
    )
    instance._printer = printer
    instance._logger = logging.getLogger("powerwebhook-tests")

    assert instance._power_on("ui")
    time.sleep(0.1)
    assert printer.connect_calls == 0

    # Speed the pending timer up for the test.
    with instance._state_lock:
        instance._connect_timer.cancel()
        instance._connect_timer = None
        instance._schedule_connect_locked()
    instance.on_shutdown()


def test_power_on_without_webhook_url_fails(plugin, printer):
    plugin._settings.values["webhook_url"] = ""

    assert plugin._power_on("ui") is False
    assert not plugin._powered_on
    with plugin._state_lock:
        assert plugin._connect_timer is None


def test_webhook_failure_returns_502_and_does_not_schedule_connect(
    plugin, printer, monkeypatch
):
    def failing_post(*args, **kwargs):
        raise RuntimeError("unreachable")

    monkeypatch.setattr(plugin_module.requests, "post", failing_post)

    response, status = call_api(plugin, "power_on")

    assert status == 502
    assert response["error"]
    assert not plugin._powered_on
    with plugin._state_lock:
        assert plugin._connect_timer is None


def test_power_off_webhook_failure_keeps_printer_connected(
    plugin, printer, monkeypatch
):
    printer.operational = True

    def failing_post(*args, **kwargs):
        raise RuntimeError("unreachable")

    monkeypatch.setattr(plugin_module.requests, "post", failing_post)

    response, status = call_api(plugin, "power_off")

    assert status == 502
    assert response["error"]
    assert printer.disconnect_calls == 0
    assert printer.is_operational()


def make_upload_app(plugin, printer):
    app = Flask(__name__)
    api = Blueprint("api", __name__)

    @api.route("/files/<target>", methods=["POST"], endpoint="uploadGcodeFile")
    def upload(target):
        return jsonify(
            ok=True,
            operational=printer.is_operational(),
            printing=printer.is_printing(),
        )

    for handler in plugin.get_before_request_handlers():
        api.before_request(handler)
    app.register_blueprint(api, url_prefix="/api")
    return app


def test_print_upload_powers_on_connects_then_continues(
    plugin, printer, webhook_calls
):
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    response = client.post("/api/files/local", data={"print": "true"})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["ok"] is True
    assert payload["operational"] is True
    assert webhook_calls == [
        {
            "url": "http://power.local/hook",
            "json": {"action": "power_on", "reason": "upload"},
            "timeout": plugin_module._WEBHOOK_TIMEOUT,
        }
    ]
    assert printer.connect_calls == 1


def test_upload_without_print_flag_is_not_intercepted(plugin, printer, webhook_calls):
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    response = client.post("/api/files/local", data={})

    assert response.status_code == 200
    assert response.get_json()["operational"] is False
    assert webhook_calls == []
    assert printer.connect_calls == 0


def test_print_upload_when_already_operational_is_not_intercepted(
    plugin, printer, webhook_calls
):
    printer.operational = True
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    response = client.post("/api/files/local", data={"print": "true"})

    assert response.status_code == 200
    assert webhook_calls == []
    assert printer.connect_calls == 0


def test_print_upload_while_printing_is_not_intercepted(
    plugin, printer, webhook_calls
):
    printer.operational = True
    printer.printing = True
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    response = client.post("/api/files/local", data={"print": "true"})

    assert response.status_code == 200
    assert webhook_calls == []
    assert printer.connect_calls == 0


def test_print_upload_with_webhook_failure_returns_502(
    plugin, printer, monkeypatch
):
    def failing_post(*args, **kwargs):
        raise RuntimeError("unreachable")

    monkeypatch.setattr(plugin_module.requests, "post", failing_post)
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    response = client.post("/api/files/local", data={"print": "true"})

    assert response.status_code == 502
    assert "error" in response.get_json()
    assert printer.connect_calls == 0


def test_print_upload_times_out_if_printer_never_connects(
    plugin, printer, webhook_calls
):
    printer.connect_sets_operational = False
    plugin._settings.values["connect_delay"] = 0
    plugin._settings.values["connect_timeout"] = 1
    app = make_upload_app(plugin, printer)
    client = app.test_client()

    started = time.monotonic()
    response = client.post("/api/files/local", data={"print": "true"})
    elapsed = time.monotonic() - started

    assert response.status_code == 504
    assert "error" in response.get_json()
    assert printer.connect_calls == 1
    assert elapsed >= 0.9


def test_idle_power_off_triggers_after_timeout(plugin, printer, webhook_calls):
    printer.operational = True
    plugin._settings.values["idle_timeout_minutes"] = 1
    with plugin._state_lock:
        plugin._last_activity = time.monotonic() - 61
        plugin._idle_off_armed = True

    plugin._check_idle()

    assert webhook_calls[-1]["json"] == {"action": "power_off", "reason": "idle"}
    assert not plugin._powered_on
    assert printer.disconnect_calls == 1

    # A second check must not send a second request.
    call_count = len(webhook_calls)
    plugin._check_idle()
    assert len(webhook_calls) == call_count


def test_idle_power_off_not_triggered_while_printing(plugin, printer, webhook_calls):
    printer.operational = True
    printer.printing = True
    plugin._settings.values["idle_timeout_minutes"] = 1
    with plugin._state_lock:
        plugin._last_activity = time.monotonic() - 61
        plugin._idle_off_armed = True

    plugin._check_idle()

    assert webhook_calls == []
    assert printer.disconnect_calls == 0


def test_idle_timer_restarts_when_printer_becomes_idle(plugin, printer, webhook_calls):
    printer.operational = True
    printer.printing = True
    plugin._settings.values["idle_timeout_minutes"] = 1
    with plugin._state_lock:
        plugin._last_activity = time.monotonic() - 61
        plugin._idle_off_armed = True

    plugin._check_idle()

    with plugin._state_lock:
        assert plugin._last_activity > time.monotonic() - 1
    assert webhook_calls == []


def test_polling_does_not_reset_idle_timer_but_other_gcode_does(
    plugin, printer, webhook_calls
):
    plugin._settings.values["idle_timeout_minutes"] = 1
    old_activity = time.monotonic() - 61
    with plugin._state_lock:
        plugin._last_activity = old_activity
        plugin._idle_off_armed = True

    for gcode in ("M105", "m105", "M27"):
        plugin.on_gcode_sending(None, "sending", gcode, None, gcode)
        with plugin._state_lock:
            assert plugin._last_activity == old_activity

    plugin.on_gcode_sending(None, "sending", "G1 X10", None, "G1")
    with plugin._state_lock:
        assert plugin._last_activity > old_activity
        assert plugin._idle_off_armed is True


def test_idle_timeout_zero_disables_idle_power_off(plugin, printer, webhook_calls):
    printer.operational = True
    plugin._settings.values["idle_timeout_minutes"] = 0
    with plugin._state_lock:
        plugin._last_activity = time.monotonic() - 100000
        plugin._idle_off_armed = True

    plugin._check_idle()

    assert webhook_calls == []


def test_error_event_sends_immediate_power_off_with_error_message(
    plugin, printer, webhook_calls
):
    printer.operational = True

    plugin.on_event("Error", {"error": "Thermal runaway", "reason": "firmware"})

    assert wait_for(
        lambda: any(call["json"].get("action") == "power_off" for call in webhook_calls)
    )
    payload = webhook_calls[-1]["json"]
    assert payload == {
        "action": "power_off",
        "reason": "error",
        "error_message": "Thermal runaway",
    }
    assert wait_for(lambda: printer.disconnect_calls == 1)


def test_error_shortly_after_power_off_is_suppressed(plugin, printer, webhook_calls):
    printer.operational = True
    plugin._power_off("idle")
    call_count = len(webhook_calls)

    plugin.on_event("Error", {"error": "Connection closed"})
    time.sleep(0.1)

    assert len(webhook_calls) == call_count


def test_connected_event_resets_idle_timer(plugin, printer):
    plugin._settings.values["idle_timeout_minutes"] = 1
    with plugin._state_lock:
        plugin._last_activity = time.monotonic() - 61
        plugin._idle_off_armed = False

    plugin.on_event("Connected", {})

    with plugin._state_lock:
        assert plugin._last_activity > time.monotonic() - 1
        assert plugin._idle_off_armed is True


def test_gcode_error_event_without_error_string_uses_fallback(
    plugin, printer, webhook_calls
):
    plugin.on_event("Error", {})

    assert wait_for(lambda: len(webhook_calls) == 1)
    assert webhook_calls[0]["json"]["error_message"] == "Printer reported an error"


def test_status_contains_power_and_printer_information(plugin, printer):
    printer.operational = True
    plugin._powered_on = True

    status = plugin._get_status()

    assert status["powered_on"] is True
    assert status["printer_connected"] is True
    assert status["printer_state"] == "Operational"
    assert "connect_pending" in status


def test_settings_defaults_and_template_configs():
    instance = plugin_module.PowerWebhookPlugin()

    defaults = instance.get_settings_defaults()
    assert defaults["connect_delay"] == 10
    assert defaults["idle_timeout_minutes"] == 15
    assert defaults["webhook_url"] == ""

    types = [config["type"] for config in instance.get_template_configs()]
    assert types == ["navbar", "settings"]
    assert instance.get_assets() == {
        "js": ["js/powerwebhook.js"],
        "css": ["css/powerwebhook.css"],
    }


def test_plugin_hooks_are_registered():
    assert "octoprint.comm.protocol.gcode.sending" in plugin_module.__plugin_hooks__
    assert "octoprint.server.api.before_request" in plugin_module.__plugin_hooks__
