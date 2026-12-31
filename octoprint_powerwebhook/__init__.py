# coding=utf-8
"""OctoPrint plugin that controls the printer power supply through a webhook."""

from __future__ import absolute_import, division, print_function, unicode_literals

import logging
import re
import threading
import time

import flask
import requests

import octoprint.plugin
from octoprint.events import Events

__plugin_name__ = "Power Webhook"
__plugin_package__ = "octoprint_powerwebhook"
__plugin_version__ = "0.1.3"
__plugin_description__ = (
    "Controls the printer power supply through a webhook, connects after power on, "
    "powers off when idle and on printer errors, and prepares the printer before "
    "print-after-upload requests."
)
__plugin_author__ = "djh20"
__plugin_license__ = "MIT"
__plugin_pythoncompat__ = ">=3.7,<4"

_WEBHOOK_TIMEOUT = 10
_TRUE_VALUES = {"true", "1", "yes", "y"}
_POLLING_GCODES = {"M105", "M27"}
_ERROR_POWER_OFF_COOLDOWN = 10.0
_UPLOAD_PATH_RE = re.compile(r"^/api/files/[^/]+/?$")


class PowerWebhookPlugin(
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.SimpleApiPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
):
    def __init__(self):
        super(PowerWebhookPlugin, self).__init__()

        self._logger = logging.getLogger(__name__)
        self._identifier = "powerwebhook"

        self._state_lock = threading.RLock()
        self._powered_on = False
        self._idle_off_armed = True
        self._last_activity = time.monotonic()
        self._connect_timer = None
        self._last_power_off_at = 0.0

        self._stop_event = threading.Event()
        self._monitor_thread = None

    # ~~ SettingsPlugin

    def get_settings_defaults(self):
        return {
            "webhook_url": "",
            "connect_delay": 10,
            "idle_timeout_minutes": 15,
            "connect_timeout": 60,
        }

    # ~~ TemplatePlugin / AssetPlugin

    def get_template_configs(self):
        return [
            {
                "type": "navbar",
                "template": "powerwebhook_navbar.jinja2",
                "custom_bindings": False,
            },
            {
                "type": "settings",
                "name": "Power Webhook",
                "template": "powerwebhook_settings.jinja2",
                "custom_bindings": False,
            },
        ]

    def get_assets(self):
        return {
            "js": ["js/powerwebhook.js"],
            "css": ["css/powerwebhook.css"],
        }

    # ~~ SimpleApiPlugin

    def get_api_commands(self):
        return {
            "power_on": [],
            "power_off": [],
            "status": [],
        }

    def is_api_protected(self):
        return True

    def on_api_command(self, command, data):
        if command == "power_on":
            if not self._power_on("ui"):
                return flask.jsonify(error="Failed to send POWER ON webhook"), 502
        elif command == "power_off":
            if not self._power_off("ui"):
                return flask.jsonify(error="Failed to send POWER OFF webhook"), 502
        return flask.jsonify(self._get_status())

    def on_api_get(self, request):
        return flask.jsonify(self._get_status())

    # ~~ StartupPlugin / ShutdownPlugin

    def on_after_startup(self):
        with self._state_lock:
            self._last_activity = time.monotonic()
            self._idle_off_armed = True
        self._start_monitor()
        self._logger.info("Power Webhook plugin started")

    def on_plugin_enabled(self):
        self._start_monitor()

    def on_plugin_disabled(self):
        self._stop_monitor()

    def on_shutdown(self):
        self._stop_monitor()

    def _start_monitor(self):
        with self._state_lock:
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return
            self._stop_event.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop,
                name="powerwebhook-monitor",
                daemon=True,
            )
            self._monitor_thread.start()

    def _stop_monitor(self):
        self._stop_event.set()
        with self._state_lock:
            self._cancel_connect_timer_locked()
            thread = self._monitor_thread
            self._monitor_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    # ~~ EventHandlerPlugin

    def on_event(self, event, payload):
        if event == Events.ERROR:
            payload = payload or {}
            error_message = (
                payload.get("error")
                or payload.get("message")
                or "Printer reported an error"
            )
            with self._state_lock:
                suppress = (
                    self._last_power_off_at > 0
                    and time.monotonic() - self._last_power_off_at
                    < _ERROR_POWER_OFF_COOLDOWN
                )
            if suppress:
                self._logger.debug(
                    "Ignoring printer error shortly after POWER OFF: %s", error_message
                )
                return
            # Do not block the event queue while the webhook is sent.
            threading.Thread(
                target=self._power_off,
                args=("error",),
                kwargs={"error_message": str(error_message)},
                name="powerwebhook-error-off",
                daemon=True,
            ).start()
        elif event == Events.CONNECTED:
            with self._state_lock:
                self._last_activity = time.monotonic()
                self._idle_off_armed = True
            self._broadcast_status()
        elif event == Events.DISCONNECTED:
            self._broadcast_status()

    # ~~ Hooks

    def on_gcode_sending(
        self,
        comm_instance,
        phase,
        cmd,
        cmd_type,
        gcode,
        subcode=None,
        tags=None,
        *args,
        **kwargs
    ):
        """Reset the idle timer on real GCODE activity, ignoring status polling."""
        if gcode and str(gcode).upper() in _POLLING_GCODES:
            return None

        with self._state_lock:
            self._last_activity = time.monotonic()
            self._idle_off_armed = True
        return None

    def get_before_request_handlers(self, *args, **kwargs):
        return [self._before_api_request]

    def _before_api_request(self, *args, **kwargs):
        """Hold a print-after-upload request until the printer is powered and ready."""
        try:
            request = flask.request
            if not self._is_print_upload_request(request):
                return None
        except Exception:
            self._logger.exception(
                "Could not inspect API request for print-after-upload handling"
            )
            return None

        printer = self._printer
        if printer is None:
            return None

        try:
            if (
                printer.is_operational()
                and not printer.is_printing()
                and not printer.is_paused()
            ):
                # Printer is already ready, nothing to do.
                return None
            if printer.is_printing() or printer.is_paused():
                # Let OctoPrint handle the upload normally; it will not start a print
                # while the current job is still running.
                return None
        except Exception:
            self._logger.exception("Could not determine printer state for upload")

        self._logger.info(
            "Received file upload with print=true while printer is not operational; "
            "powering on and waiting for connection"
        )
        try:
            if not self._power_on_for_upload():
                return (
                    flask.jsonify(error="Failed to send POWER ON webhook"),
                    502,
                )
            if not self._wait_until_printer_ready():
                return (
                    flask.jsonify(
                        error="Timed out waiting for the printer to power on and connect"
                    ),
                    504,
                )
        except Exception:
            self._logger.exception("Error while handling print-after-upload request")
            return (
                flask.jsonify(error="Internal error while preparing the printer"),
                500,
            )
        return None

    # ~~ Power handling

    def _power_on(self, reason):
        with self._state_lock:
            self._last_power_off_at = 0.0

        if not self._send_webhook("power_on", reason=reason):
            return False

        with self._state_lock:
            self._powered_on = True
            self._last_activity = time.monotonic()
            self._idle_off_armed = True
            delay = self._schedule_connect_locked()

        self._logger.info(
            "POWER ON requested (%s); connecting to printer in %s seconds",
            reason,
            delay,
        )
        self._broadcast_status()
        return True

    def _power_on_for_upload(self):
        with self._state_lock:
            already_powered = self._powered_on
            connect_pending = self._connect_timer is not None

        if already_powered and connect_pending:
            self._logger.info("Power on already in progress; waiting for connection")
            return True
        return self._power_on("upload")

    def _power_off(self, reason, error_message=None):
        with self._state_lock:
            previous_powered_on = self._powered_on
            previous_armed = self._idle_off_armed
            self._cancel_connect_timer_locked()
            self._idle_off_armed = False
            self._last_activity = time.monotonic()

        if reason == "error":
            self._logger.warning(
                "Printer error reported (%s); sending POWER OFF webhook", error_message
            )
        elif reason == "idle":
            self._logger.info("Printer idle; sending POWER OFF webhook")
        else:
            self._logger.info("POWER OFF requested (%s); sending POWER OFF webhook", reason)

        success = self._send_webhook(
            "power_off", reason=reason, error_message=error_message
        )
        if not success:
            with self._state_lock:
                self._powered_on = previous_powered_on
                self._idle_off_armed = previous_armed
            self._broadcast_status()
            return False

        with self._state_lock:
            self._powered_on = False
            self._last_power_off_at = time.monotonic()

        self._disconnect_printer()
        self._broadcast_status()
        return True

    def _send_webhook(self, action, reason=None, error_message=None):
        try:
            url = (self._settings.get(["webhook_url"]) or "").strip()
        except Exception:
            self._logger.exception("Could not read webhook URL from settings")
            return False

        if not url:
            self._logger.warning(
                "Webhook URL is not configured; cannot send %s request", action
            )
            return False

        payload = {"action": action}
        if reason:
            payload["reason"] = reason
        if error_message is not None:
            payload["error_message"] = error_message

        try:
            response = requests.post(url, json=payload, timeout=_WEBHOOK_TIMEOUT)
            response.raise_for_status()
        except Exception:
            self._logger.exception(
                "Failed to send %s webhook to %s (payload: %s)", action, url, payload
            )
            return False

        self._logger.info(
            "Sent %s webhook to %s (payload: %s, HTTP %s)",
            action,
            url,
            payload,
            response.status_code,
        )
        return True

    # ~~ Connection handling

    def _schedule_connect_locked(self):
        self._cancel_connect_timer_locked()
        delay = self._get_int_setting("connect_delay", 10, minimum=0)
        timer = threading.Timer(delay, self._scheduled_connect)
        timer.daemon = True
        self._connect_timer = timer
        timer.start()
        return delay

    def _cancel_connect_timer_locked(self):
        timer = self._connect_timer
        self._connect_timer = None
        if timer is not None:
            timer.cancel()

    def _scheduled_connect(self):
        with self._state_lock:
            if self._connect_timer is not threading.current_thread():
                return
            self._connect_timer = None
            if not self._powered_on:
                return

        self._connect_printer()
        self._broadcast_status()

    def _connect_printer(self):
        printer = self._printer
        if printer is None:
            return

        try:
            if printer.is_operational() or printer.is_printing() or printer.is_paused():
                self._logger.debug(
                    "Printer is already connected; skipping automatic connect"
                )
                return
        except Exception:
            self._logger.exception("Could not check printer connection state")

        try:
            self._logger.info("Connecting to printer after POWER ON")
            printer.connect()
        except Exception:
            self._logger.exception("Automatic connection to printer failed")

    def _disconnect_printer(self):
        printer = self._printer
        if printer is None:
            return

        try:
            connected = (
                printer.is_operational()
                or printer.is_printing()
                or printer.is_paused()
                or getattr(printer, "is_error", lambda: False)()
            )
        except Exception:
            connected = False

        if not connected:
            return

        try:
            self._logger.info("Disconnecting from printer after POWER OFF")
            printer.disconnect()
        except Exception:
            self._logger.exception("Could not disconnect from printer after POWER OFF")

    def _wait_until_printer_ready(self):
        delay = self._get_int_setting("connect_delay", 10, minimum=0)
        connect_timeout = self._get_int_setting("connect_timeout", 60, minimum=1)
        deadline = time.monotonic() + delay + connect_timeout

        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return False
            if self._printer_is_ready(self._printer):
                self._logger.info(
                    "Printer is connected and operational; continuing print upload"
                )
                return True
            with self._state_lock:
                if not self._powered_on:
                    # Power was turned off again while waiting.
                    return False
            if self._stop_event.wait(0.25):
                return False
        return False

    # ~~ Idle handling

    def _monitor_loop(self):
        while not self._stop_event.wait(1.0):
            try:
                self._check_idle()
            except Exception:
                self._logger.exception("Error in idle power-off monitor")

    def _check_idle(self):
        idle_minutes = self._get_int_setting("idle_timeout_minutes", 15, minimum=0)
        if idle_minutes <= 0:
            return

        timeout = idle_minutes * 60
        now = time.monotonic()
        with self._state_lock:
            if not self._idle_off_armed:
                return
            if now - self._last_activity < timeout:
                return

        if not self._printer_is_ready(self._printer):
            # The printer is busy, paused, or disconnected. Once it becomes idle,
            # the full idle duration should start from that point, not from the
            # last GCODE command (e.g. for prints from SD or after a long pause).
            with self._state_lock:
                self._last_activity = time.monotonic()
            return

        with self._state_lock:
            if not self._idle_off_armed:
                return
            if time.monotonic() - self._last_activity < timeout:
                return
            self._idle_off_armed = False

        self._logger.info(
            "Printer has been idle for at least %s minutes", idle_minutes
        )
        self._power_off("idle")

    # ~~ Helpers

    @staticmethod
    def _printer_is_ready(printer):
        if printer is None:
            return False
        try:
            return bool(
                printer.is_operational()
                and not printer.is_printing()
                and not printer.is_paused()
            )
        except Exception:
            return False

    @staticmethod
    def _is_print_upload_request(request):
        if request.method != "POST":
            return False

        endpoint = getattr(request, "endpoint", None) or ""
        path = getattr(request, "path", "") or ""
        if endpoint:
            if endpoint != "api.uploadGcodeFile":
                return False
        elif not _UPLOAD_PATH_RE.match(path):
            return False

        values = request.values
        if "foldername" in values:
            return False

        print_value = values.get("print")
        if print_value is None:
            return False
        return str(print_value).strip().lower() in _TRUE_VALUES

    def _get_int_setting(self, key, default, minimum=None):
        try:
            value = self._settings.get_int([key])
        except Exception:
            value = None
        if value is None:
            value = default
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = default
        if minimum is not None and value < minimum:
            value = minimum
        return value

    def _get_status(self):
        printer = self._printer
        printer_state = "Unknown"
        printer_connected = False
        if printer is not None:
            try:
                printer_state = printer.get_state_string() or "Unknown"
            except Exception:
                printer_state = "Unknown"
            try:
                printer_connected = bool(
                    printer.is_operational()
                    or printer.is_printing()
                    or printer.is_paused()
                    or getattr(printer, "is_error", lambda: False)()
                )
            except Exception:
                printer_connected = False

        with self._state_lock:
            return {
                "powered_on": self._powered_on,
                "connect_pending": self._connect_timer is not None,
                "printer_connected": printer_connected,
                "printer_state": printer_state,
            }

    def _broadcast_status(self):
        try:
            plugin_manager = getattr(self, "_plugin_manager", None)
            if plugin_manager is not None:
                plugin_manager.send_plugin_message(
                    self._identifier, self._get_status()
                )
        except Exception:
            self._logger.debug("Could not broadcast status update", exc_info=True)


__plugin_implementation__ = PowerWebhookPlugin()

__plugin_hooks__ = {
    "octoprint.comm.protocol.gcode.sending": __plugin_implementation__.on_gcode_sending,
    "octoprint.server.api.before_request": __plugin_implementation__.get_before_request_handlers,
}
