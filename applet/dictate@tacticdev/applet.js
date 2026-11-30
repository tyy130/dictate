// Dictate status applet (TACTICDEV).
// - Watches ~/.cache/dictate/state with a file monitor: no polling or timers
//   while idle; it only wakes when Dictate changes state.
// - Right-click > Configure opens the settings page. Changes are written to
//   Dictate's config.json and Dictate restarts (only if it was running).
const Applet = imports.ui.applet;
const PopupMenu = imports.ui.popupMenu;
const Settings = imports.ui.settings;
const Mainloop = imports.mainloop;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const ByteArray = imports.byteArray;
const Util = imports.misc.util;

const STATE_FILE = GLib.build_filenamev([
  GLib.get_user_cache_dir(),
  "dictate",
  "state",
]);
// The installed applet dir is a symlink into the project's applet/ folder;
// follow it so the project can live anywhere.
const APP_DIR = (() => {
  const link = GLib.build_filenamev([
    GLib.get_user_data_dir(), "cinnamon", "applets", "dictate@tacticdev",
  ]);
  try {
    const target = GLib.file_read_link(link);
    return GLib.path_get_dirname(GLib.path_get_dirname(target));
  } catch (e) {
    return GLib.build_filenamev([GLib.get_home_dir(), "Workspace", "Dev", "dictate"]);
  }
})();
const CONFIG_FILE = GLib.build_filenamev([APP_DIR, "config.json"]);
const LOG_FILE = GLib.build_filenamev([APP_DIR, "dictate.log"]);
const AUTOSTART_LINK = GLib.build_filenamev([
  GLib.get_user_config_dir(),
  "systemd",
  "user",
  "default.target.wants",
  "dictate.service",
]);

// Keys mirrored 1:1 between the settings page and config.json
const CONFIG_KEYS = [
  "hotkey",
  "audio_feedback",
  "model",
  "language",
  "strip_fillers",
  "spoken_punctuation",
];

const LOOK = {
  ready: {
    icon: "audio-input-microphone-symbolic",
    color: "rgba(251,251,254,0.80)",
    tip: "Dictate: ready",
  },
  recording: {
    icon: "audio-input-microphone-symbolic",
    color: "#E5534B",
    tip: "Dictate: recording",
  },
  locked: {
    icon: "media-record-symbolic",
    color: "#E5534B",
    tip: "Dictate: recording (locked), press the hotkey to stop",
  },
  transcribing: {
    icon: "audio-input-microphone-symbolic",
    color: "#4B90ED",
    tip: "Dictate: transcribing",
  },
  off: {
    icon: "microphone-disabled-symbolic",
    color: "rgba(251,251,254,0.35)",
    tip: "Dictate is off",
  },
};

function readJson(path) {
  try {
    let [ok, bytes] = GLib.file_get_contents(path);
    if (ok) return JSON.parse(ByteArray.toString(bytes));
  } catch (e) {
    /* missing or invalid */
  }
  return {};
}

class DictateApplet extends Applet.IconApplet {
  constructor(metadata, orientation, panelHeight, instanceId) {
    super(orientation, panelHeight, instanceId);
    this.setAllowedLayout(Applet.AllowedLayout.BOTH);
    this._state = null;
    this._saveId = 0;
    this._loading = true;

    this._initSettings(metadata.uuid, instanceId);
    this._initMenu(orientation);

    let file = Gio.File.new_for_path(STATE_FILE);
    try {
      file.get_parent().make_directory_with_parents(null);
    } catch (e) {
      /* exists */
    }
    this._monitor = file.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
    this._monitorId = this._monitor.connect("changed", () => this._read());
    this._read();
  }

  // ---- settings page <-> config.json ----

  _initSettings(uuid, instanceId) {
    this.settings = new Settings.AppletSettings(this, uuid, instanceId);
    let onChange = () => this._queueSave();
    for (let key of CONFIG_KEYS) this.settings.bind(key, key, onChange);
    this.settings.bind("preferred_mic", "preferred_mic", onChange);
    this.settings.bind("autostart", "autostart", () => this._applyAutostart());

    // config.json is the source of truth: show its values on the page
    let cfg = readJson(CONFIG_FILE);
    for (let key of CONFIG_KEYS) {
      if (cfg[key] !== undefined && cfg[key] !== this[key])
        this.settings.setValue(key, cfg[key]);
    }
    let mics = Array.isArray(cfg.preferred_mics) ? cfg.preferred_mics : [];
    this._savedMic = mics.length ? mics[0] : "";
    this.settings.setValue("preferred_mic", this._savedMic);
    this.settings.setValue(
      "autostart",
      GLib.file_test(AUTOSTART_LINK, GLib.FileTest.EXISTS),
    );
    this._loading = false;
    this._refreshMics();
  }

  // Fill the "Preferred microphone" dropdown with the mics connected now.
  // Values are PipeWire source names; Dictate matches them as substrings.
  _refreshMics() {
    Util.spawnCommandLineAsyncIO("pactl -f json list sources", (stdout) => {
      let sources = [];
      try {
        sources = JSON.parse(stdout);
      } catch (e) {
        return;
      }
      let options = { "System default": "" };
      let current = this.preferred_mic || "";
      let currentListed = current === "";
      for (let s of sources) {
        if (!s.name || s.name.endsWith(".monitor")) continue;
        let label = s.name.startsWith("alsa_input.pci")
          ? "Built-in microphone"
          : s.description || s.name;
        while (options[label] !== undefined) label += " ";
        options[label] = s.name;
        if (current && s.name.toLowerCase().includes(current.toLowerCase())) {
          // upgrade a partial saved value (e.g. "Live_Streamer_CAM") to the full name
          if (current !== s.name) {
            this._loading = true;
            this.settings.setValue("preferred_mic", s.name);
            this._loading = false;
            current = s.name;
          }
          currentListed = true;
        }
      }
      if (!currentListed) options[current + " (not connected)"] = current;
      this.settings.setOptions("preferred_mic", options);
    });
  }

  _queueSave() {
    if (this._loading) return;
    if (this._saveId) Mainloop.source_remove(this._saveId);
    // batch quick successive changes into one write and one restart
    this._saveId = Mainloop.timeout_add(700, () => {
      this._saveId = 0;
      this._save();
      return false;
    });
  }

  _save() {
    let cfg = readJson(CONFIG_FILE);
    for (let key of CONFIG_KEYS) {
      // never write an unset value over a real one
      if (this[key] !== undefined && this[key] !== null) cfg[key] = this[key];
    }
    let mic = (this.preferred_mic || "").trim();
    cfg.preferred_mics = mic ? [mic] : [];
    try {
      GLib.file_set_contents(CONFIG_FILE, JSON.stringify(cfg, null, 2) + "\n");
    } catch (e) {
      global.logError("dictate@tacticdev: could not write config.json: " + e);
      return;
    }
    // apply by restarting, but only if Dictate is currently running
    Util.spawn([
      "sh",
      "-c",
      "systemctl --user is-active -q dictate.service && systemctl --user restart dictate.service",
    ]);
  }

  _applyAutostart() {
    if (this._loading) return;
    Util.spawn([
      "systemctl",
      "--user",
      this.autostart ? "enable" : "disable",
      "dictate.service",
    ]);
  }

  // settings-page buttons
  restartService() {
    Util.spawn(["systemctl", "--user", "restart", "dictate.service"]);
  }
  openLog() {
    Util.spawn(["xdg-open", LOG_FILE]);
  }
  openConfig() {
    Util.spawn(["xdg-open", CONFIG_FILE]);
  }

  // ---- panel menu ----

  _initMenu(orientation) {
    this.menuManager = new PopupMenu.PopupMenuManager(this);
    this.menu = new Applet.AppletPopupMenu(this, orientation);
    this.menuManager.addMenu(this.menu);
    this._status = new PopupMenu.PopupMenuItem("", { reactive: false });
    this.menu.addMenuItem(this._status);
    this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this._toggle = this.menu.addAction("Start Dictate", () => {
      let verb = this._state && this._state !== "off" ? "stop" : "start";
      Util.spawn(["systemctl", "--user", verb, "dictate.service"]);
    });
    this.menu.addAction("Settings", () => this.configureApplet());
    this.menu.addAction("Open log", () => this.openLog());
  }

  // ---- state from the daemon ----

  _read() {
    let state = "off";
    try {
      let [ok, bytes] = GLib.file_get_contents(STATE_FILE);
      if (ok) state = ByteArray.toString(bytes).trim() || "off";
    } catch (e) {
      /* no file yet */
    }
    if (!LOOK[state]) state = "off";
    if (state === this._state) return;
    this._state = state;
    let look = LOOK[state];
    this.set_applet_icon_symbolic_name(look.icon);
    // inline style: panel theme rules would override a class-based color
    if (this._applet_icon)
      this._applet_icon.set_style("color: " + look.color + ";");
    let hk = (this.hotkey || "ctrl+space")
      .replace(/\+/g, " + ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
    let tip = state === "ready" ? `Dictate: hold ${hk} to dictate` : look.tip;
    this.set_applet_tooltip(tip);
    this._status.label.text = tip;
    this._toggle.label.text =
      state === "off" ? "Start Dictate" : "Stop Dictate";
  }

  on_applet_clicked() {
    if (!this.menu.isOpen) this._refreshMics();
    this.menu.toggle();
  }

  on_applet_removed_from_panel() {
    if (this._saveId) Mainloop.source_remove(this._saveId);
    if (this._monitor) {
      this._monitor.disconnect(this._monitorId);
      this._monitor.cancel();
      this._monitor = null;
    }
    if (this.settings) this.settings.finalize();
  }
}

function main(metadata, orientation, panelHeight, instanceId) {
  return new DictateApplet(metadata, orientation, panelHeight, instanceId);
}
