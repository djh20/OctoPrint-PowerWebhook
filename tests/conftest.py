import logging
import os
import sys
import types

# The plugin imports OctoPrint modules at import time. Provide lightweight stubs
# so the unit tests can run without a full OctoPrint installation.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class _PluginBase:
    def __init__(self):
        self._plugin_manager = None
        self._printer = None
        self._identifier = "powerwebhook"
        self._logger = logging.getLogger("powerwebhook-tests")


class SettingsPlugin(_PluginBase):
    pass


class AssetPlugin(_PluginBase):
    pass


class TemplatePlugin(_PluginBase):
    pass


class SimpleApiPlugin(_PluginBase):
    pass


class EventHandlerPlugin(_PluginBase):
    pass


class StartupPlugin(_PluginBase):
    pass


class ShutdownPlugin(_PluginBase):
    pass


class Events:
    ERROR = "Error"
    CONNECTED = "Connected"
    DISCONNECTED = "Disconnected"


if "octoprint" not in sys.modules:
    octoprint = types.ModuleType("octoprint")
    plugin_mod = types.ModuleType("octoprint.plugin")
    events_mod = types.ModuleType("octoprint.events")

    plugin_mod.SettingsPlugin = SettingsPlugin
    plugin_mod.AssetPlugin = AssetPlugin
    plugin_mod.TemplatePlugin = TemplatePlugin
    plugin_mod.SimpleApiPlugin = SimpleApiPlugin
    plugin_mod.EventHandlerPlugin = EventHandlerPlugin
    plugin_mod.StartupPlugin = StartupPlugin
    plugin_mod.ShutdownPlugin = ShutdownPlugin
    events_mod.Events = Events

    octoprint.plugin = plugin_mod
    octoprint.events = events_mod

    sys.modules["octoprint"] = octoprint
    sys.modules["octoprint.plugin"] = plugin_mod
    sys.modules["octoprint.events"] = events_mod
