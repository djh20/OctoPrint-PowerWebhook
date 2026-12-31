$(function() {
    function PowerWebhookViewModel(parameters) {
        var self = this;

        self.settings = parameters[0];

        self.poweredOn = ko.observable(false);
        self.connectPending = ko.observable(false);
        self.printerConnected = ko.observable(false);
        self.printerState = ko.observable("Unknown");
        self.requestInProgress = ko.observable(false);
        self.errorMessage = ko.observable("");

        self.statusText = ko.pureComputed(function() {
            var powerText;
            if (self.connectPending()) {
                powerText = "Power: ON (connecting...)";
            } else {
                powerText = "Power: " + (self.poweredOn() ? "ON" : "OFF");
            }
            return powerText + " | Printer: " + (self.printerState() || "Unknown");
        });

        self.tooltipText = ko.pureComputed(function() {
            if (self.errorMessage()) {
                return self.statusText() + " | " + self.errorMessage();
            }
            return self.statusText();
        });

        self._applyStatus = function(status) {
            if (!status) {
                return;
            }
            self.poweredOn(!!status.powered_on);
            self.connectPending(!!status.connect_pending);
            self.printerConnected(!!status.printer_connected);
            self.printerState(status.printer_state || "Unknown");
        };

        self.refreshStatus = function() {
            if (!window.OctoPrint || !OctoPrint.simpleApiGet) {
                return;
            }
            OctoPrint.simpleApiGet("powerwebhook").done(self._applyStatus);
        };

        self._handleFailure = function(xhr) {
            var message = "Request failed";
            if (xhr && xhr.responseJSON) {
                message = xhr.responseJSON.error || xhr.responseJSON.message || message;
            } else if (xhr && xhr.statusText) {
                message = xhr.statusText;
            }
            self.errorMessage(message);
            if (window.PNotify) {
                new PNotify({
                    title: "Power Webhook",
                    text: message,
                    type: "error",
                    hide: true
                });
            }
        };

        self._runCommand = function(command) {
            if (self.requestInProgress()) {
                return;
            }
            self.requestInProgress(true);
            self.errorMessage("");
            OctoPrint.simpleApiCommand("powerwebhook", command)
                .done(function(response) {
                    self._applyStatus(response);
                })
                .fail(self._handleFailure)
                .always(function() {
                    self.requestInProgress(false);
                });
        };

        self.powerOn = function() {
            self._runCommand("power_on");
        };

        self.powerOff = function() {
            if (!window.confirm("Are you sure you want to power off the printer?")) {
                return;
            }
            self._runCommand("power_off");
        };

        self.onDataUpdaterPluginMessage = function(plugin, data) {
            if (plugin !== "powerwebhook") {
                return;
            }
            self._applyStatus(data);
        };

        self.onStartup = function() {
            self.refreshStatus();
            if (self._statusTimer) {
                window.clearInterval(self._statusTimer);
            }
            self._statusTimer = window.setInterval(self.refreshStatus, 5000);
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: PowerWebhookViewModel,
        dependencies: ["settingsViewModel"],
        elements: ["#navbar_plugin_powerwebhook", "#settings_plugin_powerwebhook"]
    });
});
