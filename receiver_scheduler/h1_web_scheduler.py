#!/usr/bin/env python3
"""
Web-based scheduler interface for H1 Receiver.
Provides an interactive HTML/JavaScript UI for managing observation schedules.

Run with: python h1_web_scheduler.py
Then open: http://localhost:5000 on the scheduler host.
The SRT controller web UI is normally at http://192.168.50.120/, on the private
point-to-point Ethernet link between the observatory computer and the controller.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import glob
import collections
import io
import queue
import signal
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, asdict
from typing import Optional
from pathlib import Path
from flask import Flask, jsonify, request, send_from_directory
import logging
import logging.handlers
import math
import urllib.request
import urllib.error
import urllib.parse

# The observatory's surveyed position, written down in exactly one place.
from observatory import SITE_HEIGHT_M, SITE_LAT_DEG, SITE_LON_DEG, beam_fwhm_deg

# Naming and placing recordings. Shared with b210_h1_receiver, which rolls its
# own files and must land them in the same folder under the same convention -
# the scheduler cannot import the receiver back (it pulls in GNU Radio at
# module scope), so the convention lives in a module they can both have.
import observation_files
import solar_reference
import clocks
import thunderbolt
# The one place the power meters' centre frequency is written down.
from tuning import POWER_METER_CENTER_HZ
import numpy as np

_POWER_METER_CENTER_MHZ = POWER_METER_CENTER_HZ / 1e6

try:
    import ephem
    EPHEM_AVAILABLE = True
except ImportError:
    EPHEM_AVAILABLE = False

# Logging setup - logs to both console and rotating file
LOG_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(LOG_DIR, "scheduler.log")

log = logging.getLogger("scheduler")
log.setLevel(logging.DEBUG)

_fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

_console = logging.StreamHandler()
_console.setLevel(logging.INFO)
_console.setFormatter(_fmt)
log.addHandler(_console)

_file = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=3)
_file.setLevel(logging.DEBUG)
_file.setFormatter(_fmt)
log.addHandler(_file)

# The scan modules keep their own loggers, and handlers were only ever attached
# to this one - so everything they said went nowhere. That is tolerable for a
# ten-minute Sun raster watched from the page, and not for a horizon scan that
# runs for an hour and a half unattended overnight: the per-azimuth results and
# the "extending the cut upwards" lines are precisely what someone reads the
# next morning to find out what happened.
for _module in ("sun_scan", "horizon_scan"):
    _module_log = logging.getLogger(_module)
    _module_log.setLevel(logging.INFO)
    _module_log.addHandler(_console)
    _module_log.addHandler(_file)

# Suppress noisy Flask/werkzeug request logs
logging.getLogger('werkzeug').setLevel(logging.WARNING)

# Configuration
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEDULE_FILE = os.path.join(_SCRIPT_DIR, "h1_schedule.json")
CONFIG_FILE = os.path.join(_SCRIPT_DIR, "scheduler_config.json")
RECEIVER_SCRIPT = os.path.join(_SCRIPT_DIR, "b210_h1_receiver.py")
# The web simulator, served from this app so the two share an origin.
SIMULATOR_DIR = os.path.join(os.path.dirname(_SCRIPT_DIR), "astro_simulator", "web")

# Default configuration - overridden by scheduler_config.json if present
_DEFAULT_CONFIG = {
    "banner_name": "H1 Receiver Scheduler",
    # Blank: the banner shows the telescope's own figures instead (beam and
    # T_sys from the calibrations in force; shared.js loadBanner). The old
    # default, "Hydrogen Line (21cm) Observation Manager", undersold a
    # telescope that also folds pulsars, maps the horizon and monitors the Sun.
    "banner_subtitle": "",
    # The controller sits on a private link owned by this host (issue #10), so
    # this address is ours permanently rather than the observatory LAN's to
    # renumber. The fallbacks are mDNS over the same link and the controller's
    # own WiFi AP, which stays up regardless of the Ethernet settings.
    "srt_controller_url": "http://192.168.50.120",
    "srt_controller_fallback_urls": [
        "http://srt-controller.local",
        "http://192.168.4.1",
    ],
    "slew_timeout": 300,
    "homing_timeout": 300,
    "calibration_home_before_scan": True,
    "position_tolerance": 0.5,
    "python_path": "",
    "data_output_folder": os.path.join(_SCRIPT_DIR, "data"),
    "log_lines": 100,
    "sound_enabled": True,
    "platformio_path": "",
    "firmware_update_env": "wt32-eth01-ota",
    "receiver_python_path": "/home/astro/radioconda/bin/python",
    # Which radio a run started from the Observe tab uses (b210 means the
    # B200; the label predates knowing which it was). An entry that names its
    # own sdr_type - the schedule form, the Sun scan, the horizon scan - keeps it.
    "sdr_type": "b210",
    # The true site, identical to OBSERVER_LAT/OBSERVER_LON in
    # esp32_controller_arduino/src/config.h and to sun_scan.py.
    "observer_lat": SITE_LAT_DEG,
    "observer_lon": SITE_LON_DEG,
    "observer_elevation": 50,
    "min_elevation": 10.0,
    # The continuum power meter: the band Sun scans, calibration days and
    # horizon scans measure total power over. None means the default in
    # tuning.py (1417.25 MHz, 2.4 MHz wide: clear of H I at any velocity).
    # Set on the Configuration tab since 2026-10-02; until then the Sun Scan
    # tab carried its own boxes for them.
    "power_meter_center_mhz": None,
    "power_meter_bandwidth_mhz": None,
    # The fixed instrument (issue #27): the B200's tuning is not a
    # per-observation choice. These are the numbers every scheduled
    # observation records with, and they are normally never touched; the
    # defaults and the reasoning are in tuning.py. Unset (None) means the
    # default. Shown read-only on the Settings tab.
    "receiver_lo_hz": None,
    "receiver_sample_rate_hz": None,
    "receiver_gain_db": None,
    "receiver_wide_channels": None,
    "receiver_h1_band_hz": None,
    "receiver_h1_channels": None,
    # The pilot (issue #30): the B200's TX as the gain and passband
    # reference, part of the instrument. Unset means pilot.PILOT_DEFAULTS.
    "receiver_pilot_enabled": None,
    # Pulsar mode's own band (b210_h1_receiver H1_PULSAR_RATE/H1_PULSAR_LO).
    # It needs no H I line. Measured 2026-09-26 with 64 channels stowed: the
    # chain is flat to 2 dB over 1397.5-1428 MHz and every 0.5 MHz channel is
    # radiometric, so one summed channel at 32 Msps is 28 MHz effective -
    # 1.9x the S/N of the fixed instrument's 8 MHz. It overflows about once
    # in five minutes on an idle host (each re-timed from the radio's time
    # marks); 16 Msps at 1410 MHz (14.7 MHz effective) ran clean.
    "pulsar_sample_rate_hz": 32e6,
    "pulsar_lo_hz": 1413e6,
    "receiver_pilot_burst_interval_s": None,
    "receiver_pilot_max_duty_cycle": None,
    "receiver_pilot_burst_amplitude": None,
    "receiver_pilot_tx_gain_db": None,
    # The carrier's amplitude is exposed beside the transmit gain because the
    # two are not independent: they share one TX chain, so raising the gain
    # raises the carrier - which runs in every science record - along with the
    # comb. Changing one without the other is the mistake this key exists to
    # make avoidable.
    "receiver_pilot_tone_amplitude": None,
    # `obstruction_sectors` used to live here: a hand-entered
    # [az_min, az_max, min_sun_alt] list, in practice the single blanket entry
    # [[45, 120, 30]] read off one calibration day. It was always a stand-in
    # for a measurement nobody had yet, and it was retired on 2026-08-25 once
    # the measurement existed. Everything that consumed it now derives its
    # sectors from the measured horizon profile instead (horizon_store), which
    # knows each azimuth separately rather than averaging a whole quadrant into
    # one number - the eastern floors it replaced range from 15 to 30 deg.
    #
    # The consumers still take sector triples, so they stayed pure functions of
    # what they are handed; only the source changed.
    # Whether to check pointing against the *measured* horizon profile (see
    # horizon_store) rather than only the flat min_elevation and the hand-
    # entered sectors above. On by default, and advisory by design: it says
    # what is behind the trees and never refuses. A profile can be months old -
    # the trees will have grown or been cut since - so stopping an observation
    # on the word of a stale measurement is worse than knowingly taking a
    # contaminated one. Each tab and each scheduled observation carries its own
    # copy so one can be turned off without turning off the rest.
    "respect_local_horizon": True,
    # Track the Sun whenever nothing else wants the telescope (issue #44).
    # Off by default: it makes the host busy most of a summer day.
    "sun_monitor": False,
    # Record B0329+54 in pulsar mode whenever it is clear of the measured
    # horizon and nothing is booked, ahead of the Sun monitor: from when it
    # comes out from behind the horizon each day (it is circumpolar here, but
    # hidden ~6 h a day by the northern obstruction, and that moves 2 h a month
    # round the clock), for at most pulsar_monitor_hours. Off by default.
    "pulsar_monitor": False,
    "pulsar_monitor_hours": 16,
    # Which monitor has the telescope when both want it: "pulsar" (the
    # pulsar's window ends a Sun run) or "sun" (a clear Sun ends a pulsar
    # run). Bookings and anything started by hand outrank both.
    "monitor_priority": "pulsar",
    # Retired from the Configuration tab 2026-10-02: the window always follows
    # the pulsar. The start time is only the fallback with no horizon profile
    # measured (nothing then hides the pulsar to mark an emergence); the mode
    # key is ignored and kept so an older config file still loads.
    "pulsar_monitor_window": "follow",
    "pulsar_monitor_start": "20:00",
    # The Trimble Thunderbolt's serial status (TSIP), read by thunderbolt.py.
    # A missing device is looked for every 30 s, so plugging the adapter in
    # needs no restart. /dev/thunderbolt is the name a udev rule gives the
    # adapter (docs/HOST_REBUILD.md); /dev/ttyUSB0 also works until then.
    "thunderbolt_device": "/dev/thunderbolt",
    "thunderbolt_baud": 9600,
    # Safety camera: a USB webcam watching the dish. One frame per request, on
    # demand - see /api/camera/snapshot.
    "camera_device": "/dev/video0",
    "camera_resolution": "640x480",
    # Which PipeWire node to capture from. Empty means the default video
    # source, which is right while there is only one camera on the machine.
    "camera_pipewire_target": "",
    # V4L2 controls set on the device before each capture, as {name: value}.
    # This camera exposes no exposure control at all - its auto-exposure is
    # firmware-internal - and left to itself it meters the dark treeline and
    # blows the overcast sky to solid white (35% of pixels clipped at 255,
    # measured 2026-08-27). Brightness is the one control that pulls it back:
    # a settled sweep showed clipping collapsing to 0 only at <= -56, so -64
    # (the minimum) is the default. Names match the V4L2 control names exactly
    # (see the Camera tab / v4l2-ctl --list-ctrls); unknown names are ignored,
    # so a camera with a real exposure control can be tuned here instead.
    # Gamma 300 (default 150) lifts the shadows the -64 brightness crushes -
    # trees and foreground go near-black otherwise - without raising the
    # highlights back into blowout: a settled sweep held clipping at 0 while the
    # 5th-percentile level rose from 2 to 6. It reads as lower contrast.
    "camera_controls": {"Brightness": -64, "Gamma": 300},
}


def load_config() -> dict:
    """Load config from JSON file, merged with defaults."""
    cfg = dict(_DEFAULT_CONFIG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                cfg.update(json.load(f))
        except Exception as e:
            log.error("Error loading config: %s", e)
    return cfg


def save_config(cfg: dict):
    """Save config to JSON file."""
    with open(CONFIG_FILE, 'w') as f:
        json.dump(cfg, f, indent=2)
    log.info("Configuration saved")


def observation_sdr(obs: dict) -> str:
    """The radio an entry records with: its own sdr_type if it names one,
    else the configured default (the Observe tab sends none)."""
    return str(obs.get("sdr_type") or get_config_value("sdr_type") or "b210")


def get_config_value(key: str):
    """Get a single config value."""
    return load_config().get(key, _DEFAULT_CONFIG.get(key))


# Guards the mutable controller settings below. They are written from Flask
# request threads (the config POST) and from whichever thread happens to make
# the API call that promotes a working fallback URL, while the scheduler thread
# reads them continuously.
controller_settings_lock = threading.RLock()

# Load initial config
_config = load_config()
SRT_CONTROLLER_URL = _config["srt_controller_url"] or None
SRT_SLEW_TIMEOUT = _config["slew_timeout"]
SRT_POSITION_TOLERANCE = _config["position_tolerance"]
PYTHON_PATH = _config["python_path"] or None
ESP32_FIRMWARE_DIR = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", "esp32_controller_arduino"))
FIRMWARE_UPDATE_ENV = _config.get("firmware_update_env", "wt32-eth01-ota")
RADIOCONDA_REEXEC_ENV = "H1_SCHEDULER_RADIOCONDA_REEXEC"

# How long a preempting scheduled observation waits for a cancelled Sun
# scan / calibration day to release the SDR before giving up on this
# attempt (the scheduler retries, subject to the start-failure backoff).
SUN_SCAN_PREEMPT_TIMEOUT = 600

# Before a pointing model is pushed to the telescope, the mount tilt has to be
# measured rather than merely fitted, and the model has to describe the scans.
# Sun positions from a single half-day leave the tilts degenerate with the
# constant offsets, which shows up as low significance rather than as a
# geometry failure.
CALDAY_MIN_TILT_SIGNIFICANCE = 3.0
CALDAY_MAX_REDUCED_CHI_SQUARED = 4.0

firmware_update_lock = threading.Lock()
firmware_update_state = {
    "running": False,
    "success": None,
    "started_at": None,
    "finished_at": None,
    "returncode": None,
    "message": "",
    "output": [],
}


def _normalize_controller_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return url.strip().rstrip("/") or None


def _controller_url_candidates() -> list[str]:
    cfg = load_config()
    with controller_settings_lock:
        current = SRT_CONTROLLER_URL
    # The configured direct link comes before the sticky last-worked URL. They
    # are usually the same host reached two ways - 192.168.50.120 is the IP,
    # srt-controller.local its mDNS alias - so preferring whichever last answered
    # made a single transient timeout flip `current` to the slow mDNS name and
    # flap between the two forever (293 recovered-timeout warnings on 2026-08-27).
    # Trying the configured IP first settles it; `current` still follows, so a
    # genuine failover to the WiFi AP (192.168.4.1) is preserved.
    candidates = [
        os.environ.get("SRT_CONTROLLER_URL"),
        cfg.get("srt_controller_url"),
        current,
    ]
    candidates.extend(cfg.get("srt_controller_fallback_urls", []))

    urls = []
    seen = set()
    for url in candidates:
        normalized = _normalize_controller_url(url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)
    return urls

app = Flask(__name__)


# The controller page as a remote browser sees it: through the ssh forward of
# the controller to 127.0.0.1:8080, the address the scheduler page's Open
# Controller tries first. Its buttons that call the scheduler (Update firmware
# among them) were refused from there until 2026-10-02 - the reply carried no
# CORS header and the page said "Scheduler is not responding".
CONTROLLER_FORWARD_ORIGINS = ("http://127.0.0.1:8080", "http://localhost:8080")


@app.after_request
def add_cors_headers(response):
    """Allow the ESP32-served control page to call this local scheduler API.

    Only the configured controller origins are allowed - a wildcard here
    would let any web page open in a browser on this machine drive the
    scheduler (including the firmware-update endpoint).
    """
    origin = _normalize_controller_url(request.headers.get("Origin"))
    if origin and (origin in _controller_url_candidates() or origin in CONTROLLER_FORWARD_ORIGINS):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


# =============================================================================
# SRT Telescope Controller Integration
# =============================================================================

def dms_to_decimal(deg: int, min: int, sec: float, is_ra: bool = False) -> float:
    """Convert degrees/minutes/seconds to decimal.

    For RA (is_ra=True): input is hours/minutes/seconds, output is decimal hours.
    For Dec/Alt/Az/Galactic: input and output are degrees.
    """
    sign = -1 if deg < 0 else 1
    decimal = abs(deg) + min / 60.0 + sec / 3600.0
    return sign * decimal


# Quiet logging of the controller link (2026-10-02). A request that times out
# on 192.168.50.120 and succeeds on srt-controller.local (the same controller
# under its mDNS name) used to write three lines - the miss, "reachable at
# .local", then "reachable at .120" on the next call: 54 pairs on 10-02, all
# noise. Now a recovered miss is only counted, and a line is written when it
# means something: the controller answering again after a total failure, a
# fallback to a different network path (the WiFi AP), or an hour with an
# unusual number of recovered misses.
_CONTROLLER_ALIAS_HOSTS = ("192.168.50.120", "srt-controller.local")
CONTROLLER_RETRY_REPORT = 10          # recovered misses in an hour worth a line
_controller_link = {"down": False, "retries": 0, "hour": None}


def _same_route(a: Optional[str], b: Optional[str]) -> bool:
    """True for two URLs of the controller over the private link (its IP and
    its mDNS name), which are one route, not a failover."""
    if a == b:
        return True
    return bool(a and b and any(h in a for h in _CONTROLLER_ALIAS_HOSTS)
                and any(h in b for h in _CONTROLLER_ALIAS_HOSTS))


def _note_controller_retry(n: int = 1) -> None:
    hour = time.strftime("%Y-%m-%d %H")
    with controller_settings_lock:
        if _controller_link["hour"] != hour:
            if (_controller_link["hour"] is not None
                    and _controller_link["retries"] >= CONTROLLER_RETRY_REPORT):
                log.info("SRT controller: %d requests in the hour from %s:00 needed a second try",
                         _controller_link["retries"], _controller_link["hour"])
            _controller_link.update(hour=hour, retries=0)
        _controller_link["retries"] += n


# The controller's own event list in the scheduler's log (2026-12-02).
# The controller keeps its last 24 events (/diag, this_boot.events) and an
# hourly time sync fills half of them, so a day later nothing says whether
# anyone used the controller's page: on 12-01 the altitude counter went wrong
# during a pulsar run with visitors on site, and the events of that evening
# had rolled off by the time anyone looked. controller_events_watch() copies
# each new event once - not the time syncs, and not the echo of a command the
# scheduler itself sent, which its own log line already records. About a
# dozen events a day reach the list; on a quiet day none are copied.
CONTROLLER_READ_ENDPOINTS = frozenset((
    "/status", "/tracking", "/diag", "/serial/log", "/pointing", "/ephemeris",
    "/time/status", "/ping", "/network", "/settings", "/offset"))   # with no arguments: /offset?alt= is a command
CONTROLLER_EVENT_OWN_BEFORE_S = 8.0     # an event this soon after one of our commands is its echo
CONTROLLER_EVENT_OWN_AFTER_S = 2.0      # ... or this soon before (the two clocks differ by under a second)
CONTROLLER_EVENT_SKIP = ("NTP resync", "Clock sync recovered", "Browser time sync")
_own_commands: collections.deque = collections.deque(maxlen=400)
_controller_events_seen = {"events": None}


def _controller_event_unix(event: str, now_unix: float) -> Optional[float]:
    """The UTC instant of an event line 'HH:MM:SS text': the latest such
    time of day not after now (the list carries no date)."""
    try:
        hh, mm, ss = int(event[0:2]), int(event[3:5]), int(event[6:8])
    except (ValueError, IndexError):
        return None
    day = datetime.fromtimestamp(now_unix, timezone.utc).replace(hour=hh, minute=mm, second=ss, microsecond=0)
    t = day.timestamp()
    return t - 86400.0 if t > now_unix + 120.0 else t


def new_controller_events(events: list, seen: Optional[list]) -> list:
    """The events in `events` that come after the last one in `seen`. With
    nothing seen yet (a scheduler start) none are new: the list is taken as
    read. If the last seen event is no longer in the list it has rolled
    right through, and all of it is new."""
    events = [str(e) for e in (events or [])]
    if seen is None:
        return []
    if not seen:
        return events
    last = seen[-1]
    for i in range(len(events) - 1, -1, -1):
        if events[i] == last:
            return events[i + 1:]
    return events


def controller_events_watch(diag: Optional[dict] = None, now_unix: Optional[float] = None):
    """Copy the controller's new events into the log; called once a minute
    from controller_watchdog."""
    now_unix = time.time() if now_unix is None else now_unix
    if diag is None:
        diag = srt_api_call("/diag")
    events = ((diag or {}).get("this_boot") or {}).get("events")
    if not isinstance(events, list):
        return
    fresh = new_controller_events(events, _controller_events_seen["events"])
    _controller_events_seen["events"] = [str(e) for e in events]
    with process_lock:
        observing = current_process is not None and current_process.poll() is None
    ours = list(_own_commands)
    for ev in fresh:
        if any(word in ev for word in CONTROLLER_EVENT_SKIP):
            continue
        t = _controller_event_unix(ev, now_unix)
        if t is not None and any(-CONTROLLER_EVENT_OWN_AFTER_S <= t - c <= CONTROLLER_EVENT_OWN_BEFORE_S for c in ours):
            continue                                    # the echo of our own command
        # What is left the scheduler did not ask for: the controller acting on
        # its own (a hold at the altitude limit, a refused drive target), or
        # somebody at its page. During an observation that is worth a warning.
        log.log(logging.WARNING if observing else logging.INFO,
                "SRT controller event, not the scheduler's: %s UTC%s", ev[:8], ev[8:])


def srt_api_call(endpoint: str, params: Optional[dict] = None,
                 json_body: Optional[dict] = None,
                 timeout: int = 3) -> Optional[dict]:
    """Make an API call to the SRT controller.

    With json_body the call is a POST carrying that document. The controller
    takes the pointing model that way rather than as query arguments: it is a
    document with a schema, applied whole or not at all, and a URL that a proxy
    or a browser can truncate is the wrong carrier for that.

    Returns JSON response as dict, or None on error.
    """
    global SRT_CONTROLLER_URL

    candidates = _controller_url_candidates()
    if not candidates:
        return None
    if params or json_body is not None or endpoint.split("?")[0] not in CONTROLLER_READ_ENDPOINTS:
        _own_commands.append(time.time())      # see controller_events_watch

    data = None
    headers = {}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"

    last_error = None
    for base_url in candidates:
        url = f"{base_url}{endpoint}"
        if params:
            url += "?" + urllib.parse.urlencode(params)

        t_start = time.monotonic()
        try:
            request = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read().decode(errors="replace")
                result = json.loads(payload, strict=False)
                with controller_settings_lock:
                    was_down = _controller_link["down"]
                    _controller_link["down"] = False
                    changed = not _same_route(base_url, SRT_CONTROLLER_URL)
                    SRT_CONTROLLER_URL = base_url
                if was_down:
                    log.info("SRT controller reachable again at %s", base_url)
                elif changed:
                    log.info("SRT controller now reached at %s", base_url)
                if last_error is not None:
                    _note_controller_retry()
                return result
        except urllib.error.HTTPError as e:
            # The controller answers a rejected request with a 4xx and a JSON
            # body saying why. urlopen raises before the caller ever sees it, so
            # it is read here - "Term IE is 45.000 deg" is worth relaying, and a
            # host that answered at all is not one to fail over from.
            try:
                result = json.loads(e.read().decode(errors="replace"), strict=False)
            except Exception:
                last_error = e
                log.debug("SRT API error via %s: %s", base_url, e)
                continue
            log.warning("SRT API rejected %s: %s", endpoint,
                        result.get("error", result))
            return result
        except Exception as e:
            last_error = e
            # A single candidate timing out is expected and usually recovered by
            # the next one (the controller stalls briefly under concurrent load,
            # issue #1): counted when the next succeeds (_note_controller_retry),
            # and only the total failure below is worth a line. 10-20 an hour
            # from 2026-09-30, with the controller's loop never over 0.6 s.
            continue

    with controller_settings_lock:
        first = not _controller_link["down"]
        _controller_link["down"] = True
    # Once per outage: a controller that stays away would otherwise write this
    # on every poll.
    (log.warning if first else log.debug)("SRT connection error after trying %s: %s",
                                          ", ".join(candidates), last_error)
    return None


def srt_get_settings() -> Optional[dict]:
    """Get controller settings (observer location, home position, etc)."""
    return srt_api_call("/settings")


def sync_observer_from_controller():
    """Fetch observer location from the SRT controller and update config."""
    if not SRT_CONTROLLER_URL:
        return
    settings = srt_get_settings()
    if not settings:
        return
    lat = settings.get('observer_lat')
    lon = settings.get('observer_lon')
    if lat is not None and lon is not None:
        cfg = load_config()
        if cfg.get('observer_lat') != lat or cfg.get('observer_lon') != lon:
            cfg['observer_lat'] = lat
            cfg['observer_lon'] = lon
            save_config(cfg)
            log.info("Observer location synced from controller: lat=%.6f lon=%.6f", lat, lon)


# The Due reports the encoder counter at the stop on each homing (issue #24)
# and the controller keeps the last report in /status "last_homing". Two
# numbers per axis: the *first approach* is the counter at the stop - a fixed
# switch-detection offset (the normal range below; alt -1.0 / az -0.5 in 155 of
# 279 homings to 2026-10-02, as often an hour after the last homing as hours
# after) PLUS any count error accumulated since the previous homing. Only the
# departure from the normal range is drift: reading -1.0/-0.5 as "a degree of
# drift" was made four times before the wording was fixed (2026-10-02). The
# *re-approach* after the 5 deg back-off is the repeatability. Read for the
# operator, because the report is only useful if someone looks at it: on
# 2026-09-08 a homing landed one pulse (0.5 deg) off the zero the pointing
# model was fitted to - a Sun track sawtoothed for an hour before anyone knew -
# and the same homing's altitude first approach was a false stall 55 deg above
# the stop (first +49.0, re-approach -50.5) on a fast descent from the stow.
# Neither number reads 0 on a perfect homing, and each has a pulse or two of
# geometry in it, so the judgement is against a normal *range*, not a value.
# The zero is set on the first positive-going edge *off* the stop, the
# single-channel encoder counts the first pulse after a reversal early, the
# axis coasts a little past the creep that finds the edge, and azimuth
# absorbs backlash pulses on reversal: so a clean homing after travel reads
# the stop -2 (alt) to -3 (az) pulses on the first approach (2026-08-27, flat
# across 0/5/10 reversals), and one started from the zero itself reads 0 to
# +1 (2026-09-08, three in a row). The re-approach reads a constant -1.0 on
# both axes: it follows two reversals (into the back-off, then back toward
# the stop), and after each one the first pulse arrives early, by the width
# over which the reed switch is closed, so the counter is a pulse ahead per
# reversal by the time the stop is reached - -2 pulses, every time, from the
# geometry alone. (A coasting-pulse miscount was suspected first; letting the
# coast finish before the re-approach, kept in the Due as hygiene, changed
# nothing - verified 2026-09-08 12:13 UTC.) Benign for the zero, which is set
# afterwards. What the report *can* show is a false stall (tens of degrees)
# and gross count loss (many pulses): warn beyond the range plus a pulse and
# a half, and say which. A one-pulse landing on the other edge is invisible
# here; only a Sun scan sees that.
#
# Per axis since 2026-10-30, so either can be moved alone. After the dish was
# turned on its alt shaft (10-29) the alt first approach read -3.0 (10-29
# 16:41) and -2.5 (10-30 11:17), taken at first for a new switch offset; the
# next two (12:40, 13:40, from verified zeros) read the old -1.0 / -0.5, so
# the range stayed where it was. The Due's first approach now creeps to 7.5 deg
# below the zero (HOMING_FIRST_CREEP_FLOOR_PULSES), so if the offset ever does
# move, this is the only number to change - no flash.
HOMING_FIRST_NORMAL_DEG = {"alt": (-2.0, 0.5),   # after travel ... from the zero itself
                           "az": (-2.0, 0.5)}
HOMING_SECOND_NORMAL_DEG = (-1.0, 0.0)     # two early reversal pulses ... none
HOMING_WARN_DEG = 0.75             # beyond the range by more than a pulse and a half
HOMING_FALSE_STALL_DEG = 5.0       # a reading this large is a false stall or gross loss


def _beyond_range(value: float, lo_hi) -> float:
    """How far `value` lies outside [lo, hi]; 0 inside it."""
    lo, hi = lo_hi
    return (value - lo) if value < lo else (value - hi) if value > hi else 0.0


def homing_drift(first: dict) -> dict:
    """The count drift since the previous homing, per axis, from the
    first-approach counters: their departure from the normal range, 0 within
    it. This, not the raw reading, is what accumulated."""
    return {axis: _beyond_range(float(v), HOMING_FIRST_NORMAL_DEG[axis])
            for axis, v in (first or {}).items() if v is not None and axis in HOMING_FIRST_NORMAL_DEG}


def describe_homing_first(first: dict) -> str:
    """The first-approach reading in words a reader cannot mistake: the raw
    counters, the normal range, and whether anything lies outside it."""
    if not first:
        return "not captured"
    raw = "Alt=%s Az=%s" % (("%.1f" % first["alt"]) if "alt" in first else "?",
                            ("%.1f" % first["az"]) if "az" in first else "?")
    ranges = "alt %+.1f..%+.1f, az %+.1f..%+.1f" % (HOMING_FIRST_NORMAL_DEG["alt"] + HOMING_FIRST_NORMAL_DEG["az"])
    drift = {k: v for k, v in homing_drift(first).items() if v}
    if not drift:
        return "%s, inside the normal %s deg: no count drift" % (raw, ranges)
    return "%s, outside the normal %s deg: count drift %s" % (
        raw, ranges, ", ".join("%s %+.1f deg" % (k, v) for k, v in sorted(drift.items())))
_homing_report_logged_utc = 0


def assess_homing_report(report, due_status: Optional[str] = None) -> Optional[dict]:
    """Judge the controller's last-homing report. None if there is none.

    Returns level 'ok', 'warn' or 'pending', a one-line summary, and the
    numbers. due_status is the Due's state word from /status ('status'): a
    reading missing while the Due is not homing is a lost line, not a homing
    in progress (2026-10-02: the alt re-approach line was lost on the wire and
    the banner said "Homing in progress" for the rest of the day). Without it
    a gap is taken as in progress, as before.
    """
    if not isinstance(report, dict) or report.get("utc") is None:
        return None
    def num(key):
        v = report.get(key)
        return float(v) if isinstance(v, (int, float)) else None
    first = {"az": num("az_error_first_deg"), "alt": num("alt_error_first_deg")}
    second = {"az": num("az_error_second_deg"), "alt": num("alt_error_second_deg")}
    when = datetime.fromtimestamp(int(report["utc"]), timezone.utc).strftime("%H:%M UTC")
    # A Due that met both switches at creep on the first approach and captured
    # the azimuth cut edge skips the re-approach (#33): the second-approach
    # fields are then null by design, not because the homing is still running.
    skipped = bool(report.get("reapproach_skipped"))
    gap = any(v is None for v in first.values()) or (not skipped and any(v is None for v in second.values()))
    homing_now = due_status is None or "homing" in str(due_status).lower()
    if gap and homing_now:
        # The controller stamps the report as the homing starts and fills the
        # numbers in as each axis reaches its stop: a gap means it is running.
        return {"level": "pending", "summary": f"Homing in progress since {when}",
                "utc": int(report["utc"]),
                "az_first": first["az"], "alt_first": first["alt"],
                "az_second": second["az"], "alt_second": second["alt"]}
    beyond = _beyond_range
    if report.get("from_unknown"):
        # The Due started this homing without a known position - it had been
        # reset (every flash, every power cycle), or the previous homing was
        # interrupted - so the first approach measured only where its counter
        # began. Nothing to judge; the zero it set is as good as any.
        def raw(v):
            return "?" if v is None else f"{v:+.1f}"
        return {"level": "ok",
                "summary": (f"Last homing {when}: from an unknown position (the Due had restarted "
                            f"or a homing was interrupted), so the counters show where it started, "
                            f"not drift (raw first approach az {raw(first['az'])}, alt {raw(first['alt'])})"),
                "utc": int(report["utc"]), "from_unknown": True,
                "az_first": first["az"], "alt_first": first["alt"],
                "az_second": second["az"], "alt_second": second["alt"]}
    problems, readings, lost = [], [], []
    for axis in ("az", "alt"):
        f, s = first[axis], second[axis]
        if f is None:
            lost.append(f"{axis} first approach")
        if s is None and not skipped:
            lost.append(f"{axis} re-approach")
        readings.append(f"{axis} " + ("?" if f is None else f"{f:+.1f}") + "/"
                        + (("skipped" if skipped else "?") if s is None else f"{s:+.1f}"))
        if f is None:
            continue
        error = beyond(f, HOMING_FIRST_NORMAL_DEG[axis])  # counts lost or gained since the previous homing
        landing = beyond(s, HOMING_SECOND_NORMAL_DEG) if s is not None else 0.0   # re-approach against its usual range
        if (f <= -HOMING_FALSE_STALL_DEG and s is not None and abs(landing) <= HOMING_WARN_DEG):
            # Met the switch far BELOW the counter's zero, and the re-approach
            # then read normally: the counter had run that far from the mount
            # since the previous homing and this homing has put it right. Not
            # a stall, which stops short of the switch and reads above it.
            # 2026-12-02: alt -8.0 / -0.5 after a pulsar run that had lost the
            # pulsar, reported as "alt false stall".
            problems.append(f"{axis} COUNT DRIFT of {abs(error):.1f} deg since the previous homing "
                            f"(first approach {f:+.1f}, normal {HOMING_FIRST_NORMAL_DEG[axis][0]:+.1f}.."
                            f"{HOMING_FIRST_NORMAL_DEG[axis][1]:+.1f}; re-approach {s:+.1f}, normal): the mount "
                            f"was that far {'above' if axis == 'alt' else 'beyond'} where it reported; "
                            f"this homing has re-zeroed it, what was observed since the previous one was mispointed")
        elif abs(f) >= HOMING_FALSE_STALL_DEG or (s is not None and abs(s) >= HOMING_FALSE_STALL_DEG):
            problems.append(f"{axis} false stall (first {f:+.1f}, re-approach "
                            + ("skipped" if s is None else f"{s:+.1f}") + ")")
        elif abs(error) > HOMING_WARN_DEG:
            problems.append(f"{axis} first approach {f:+.1f}, {abs(error):.1f} beyond its normal "
                            f"{HOMING_FIRST_NORMAL_DEG[axis][0]:+.1f}..{HOMING_FIRST_NORMAL_DEG[axis][1]:+.1f}: counts "
                            f"{'gained' if error > 0 else 'lost'} since the previous homing")
        elif abs(landing) > HOMING_WARN_DEG:
            problems.append(f"{axis} re-approach {s:+.1f}, {abs(landing):.1f} beyond its normal "
                            f"{HOMING_SECOND_NORMAL_DEG[0]:+.1f}..{HOMING_SECOND_NORMAL_DEG[1]:+.1f}")
    level = "warn" if problems else "ok"
    detail = "raw counters first/re-approach " + ", ".join(readings) + (
        "; re-approach skipped: both axes met the switch at creep" if skipped else "") + (
        "; reading lost on the serial link: " + ", ".join(lost) if lost else "")
    summary = f"Last homing {when}: " + ("; ".join(problems) + " (" + detail + ")" if problems
                                        else "normal, no count drift (" + detail + ")")
    return {"level": level, "summary": summary, "utc": int(report["utc"]),
            "az_first": first["az"], "alt_first": first["alt"],
            "az_second": second["az"], "alt_second": second["alt"]}


def _note_homing_report(status: Optional[dict]) -> None:
    """Log a suspect homing once, whichever path fetched the status."""
    global _homing_report_logged_utc
    if not status:
        return
    verdict = assess_homing_report(status.get("last_homing"), status.get("status"))
    if verdict is None or verdict["level"] == "pending" or verdict["utc"] == _homing_report_logged_utc:
        return
    _homing_report_logged_utc = verdict["utc"]
    if verdict["level"] == "warn":
        log.warning("%s - the encoder zero may not be where the pointing model expects; "
                    "a Sun scan will show where it landed", verdict["summary"])
    else:
        log.info(verdict["summary"])


def srt_get_status() -> Optional[dict]:
    """Get current telescope status (position, tracking, etc)."""
    status = srt_api_call("/status")
    _note_homing_report(status)
    return status


def srt_get_tracking() -> Optional[dict]:
    """Get current tracking state."""
    return srt_api_call("/tracking")


def srt_point_telescope(obs: dict) -> bool:
    """Command the telescope to point at the observation's target coordinates.

    Converts DMS coordinates to decimal and calls the appropriate ESP32 endpoint
    based on the coordinate system.

    Returns True if command was sent successfully.
    """
    if not SRT_CONTROLLER_URL:
        log.info("SRT controller URL not configured - skipping telescope control")
        return True  # Don't block observation if telescope control disabled

    coord_system = obs.get('coord_system', 'altaz')
    drift_frame = obs.get('drift_frame', 'radec')

    # Convert DMS to decimal
    coord1 = dms_to_decimal(
        obs.get('coord1_deg', 0),
        obs.get('coord1_min', 0),
        obs.get('coord1_sec', 0.0),
        is_ra=(coord_system == 'radec'
               or (coord_system == 'drift' and drift_frame == 'radec'))
    )
    coord2 = dms_to_decimal(
        obs.get('coord2_deg', 0),
        obs.get('coord2_min', 0),
        obs.get('coord2_sec', 0.0),
        is_ra=False
    )

    # Call appropriate endpoint based on coordinate system
    if coord_system == 'altaz':
        # Alt/Az: use direct control (no tracking needed for fixed position)
        endpoint = "/direct"
        params = {"alt": coord1, "az": coord2}
        log.info("SRT commanding telescope to Alt=%.2f° Az=%.2f°", coord1, coord2)

    elif coord_system == 'radec':
        # RA/Dec: use tracking mode (follows as Earth rotates)
        endpoint = "/track/radec"
        params = {"ra": coord1, "dec": coord2}
        log.info("SRT commanding telescope to track RA=%.3fh Dec=%.2f°", coord1, coord2)

    elif coord_system == 'pulsar':
        # A pulsar entry is B0329+54 (pulsar_fold.B0329, the one pulsar this
        # dish can fold); the mount tracks its J2000 position like any RA/Dec
        # target.
        import pulsar_fold
        psr = pulsar_fold.lookup(obs.get('object_name') or pulsar_fold.PULSAR_NAME)
        if psr is None:
            log.error("Pulsar mode folds B0329+54 only, not '%s'", obs.get('object_name', ''))
            return False
        endpoint = "/track/radec"
        params = {"ra": psr['ra_deg'] / 15.0, "dec": psr['dec_deg']}
        log.info("SRT commanding telescope to track %s (RA=%.3fh Dec=%.2f°)",
                 psr['name'], psr['ra_deg'] / 15.0, psr['dec_deg'])

    elif coord_system == 'galactic':
        # Galactic: use tracking mode
        endpoint = "/track/galactic"
        params = {"l": coord1, "b": coord2}
        log.info("SRT commanding telescope to track Gal l=%.2f° b=%.2f°", coord1, coord2)

    elif coord_system == 'object':
        # Named solar system object: use dedicated endpoint
        object_name = obs.get('object_name', '').lower()
        if object_name == 'sun':
            endpoint = "/track/sun"
            params = {}
            log.info("SRT commanding telescope to track the Sun")
        elif object_name == 'moon':
            endpoint = "/track/moon"
            params = {}
            log.info("SRT commanding telescope to track the Moon")
        else:
            log.error("SRT unknown object: %s", object_name)
            return False

    elif coord_system == 'drift':
        # Drift scan: park the dish where the source will be at the slot
        # mid-point (the beam-crossing time T) and leave tracking off.
        beam_time = drift_beam_time(obs)
        pointing = compute_drift_pointing(drift_frame, coord1, coord2, beam_time,
                                          obs.get('object_name', ''))
        if pointing is None:
            log.error("SRT drift scan requires PyEphem on the scheduler host")
            return False
        alt, az = pointing
        if not (DRIFT_MIN_ALT <= alt <= DRIFT_MAX_ALT and 0.0 <= az <= DRIFT_MAX_AZ):
            log.error("SRT drift pointing unreachable: Alt=%.2f° Az=%.2f° at %s",
                      alt, az, beam_time.strftime('%Y-%m-%d %H:%M'))
            return False
        # The mount parks on a 0.5 deg drive grid, so "where the source is at
        # T" is not somewhere it can park. Park instead on the grid point the
        # source's track passes closest to, and record when it does: the
        # crossing is then exact in time and the miss is only across the
        # drift. Needs the controller's model to place the grid on the sky.
        park = plan_drift_parking(obs, beam_time, srt_pointing_terms())
        if park is not None:
            alt, az = park['true_alt'], park['true_az']
            obs['drift_drive_alt'] = park['drive_alt']
            obs['drift_drive_az'] = park['drive_az']
            obs['drift_crossing_time'] = _crossing_time_str(park['crossing'])
            obs['drift_crossing_offset_deg'] = round(park['offset_deg'], 3)
            log.info("SRT drift scan: parking on drive grid Alt=%.1f Az=%.1f; the source "
                     "crosses it at %s, %.3f deg off beam centre (%+.0f s from T)",
                     park['drive_alt'], park['drive_az'],
                     park['crossing'].strftime('%H:%M:%S'), park['offset_deg'],
                     (park['crossing'] - beam_time).total_seconds())
        else:
            log.warning("SRT drift scan: controller pointing model not readable - parking "
                        "at the source's position at T; the controller will round it "
                        "by up to a quarter of a degree per axis")
        # Stash the computed pointing so it lands in the observation metadata
        obs['drift_beam_time'] = beam_time.strftime('%Y-%m-%d %H:%M')
        obs['drift_alt'] = round(alt, 3)
        obs['drift_az'] = round(az, 3)
        endpoint = "/direct"
        params = {"alt": alt, "az": az}
        log.info("SRT drift scan: fixed pointing Alt=%.2f° Az=%.2f°, beam crossing at %s",
                 alt, az, beam_time.strftime('%H:%M'))

    elif coord_system == 'satellite':
        # Satellite: tracking thread handles continuous updates
        log.info("SRT satellite mode - tracking thread will send updates")
        return True

    else:
        log.error("SRT unknown coordinate system: %s", coord_system)
        return False

    result = srt_api_call(endpoint, params)
    if result and result.get('ok'):
        log.info("SRT command accepted")
        return True
    else:
        log.error("SRT command failed: %s", result)
        return False


# The mount quantises to half a degree (two encoder pulses per degree), so
# arrival cannot be judged more tightly than that. 0.6 leaves a little margin
# over one quantum without being loose enough to accept the wrong target.
def horizon_obstruction_sectors(cfg=None, respect=None, margin_deg=None):
    """Obstruction sectors derived from the measured horizon.

    The single source of obstruction knowledge since the hand-entered sectors
    were retired. Returns an empty list when no horizon has been measured,
    which means nothing is excluded - the honest answer when nothing is known,
    and the reason a site should run a horizon scan before trusting a
    calibration.

    `margin_deg` is how far above the measured floor the *beam centre* has to
    sit. It defaults to the full beamwidth; callers pointing something with
    more reach than a single beam pass a larger one - see
    `sun_raster_obstruction_sectors`.
    """
    cfg = cfg if cfg is not None else load_config()
    if respect is None:
        respect = bool(cfg.get("respect_local_horizon", True))
    if not respect:
        return []
    import horizon_store
    profile = horizon_store.load_active()
    if not profile:
        return []
    return horizon_store.horizon_sectors(profile, margin_deg=margin_deg)


def sun_raster_obstruction_sectors(cfg=None, n=None, spacing_deg=None):
    """Obstruction sectors for a Sun raster, from its centre alone.

    Used in exactly one place: excluding already-recorded scans from the
    pointing fit. Scan records store `sun_alt_deg` and `sun_az_deg` but not the
    raster's `n` or spacing, so the geometry cannot be reconstructed and the
    extent has to be an allowance added to the Sun's position instead. Anything
    checking a raster it is *about* to drive should enumerate the points
    instead - `sun_scan.raster_obstruction` - which is exact, and which is what
    the calibration day and the Sun scan both do.

    The allowance below is that approximation.

    A raster is not a single pointing. The lowest row sits (n-1)/2 * spacing
    below the Sun, so the Sun's own altitude clearing the trees is not enough -
    the bottom of the raster has to clear them too, or the foliage climbs into
    the lower rows, puts a ramp under the source and drags the fitted centroid
    down into it. That is what happened on 2026-08-20: four scans at Sun
    altitudes of 18-29 deg in the east fitted 0.5-1.2 deg low while evening
    scans at the *same altitudes* in the west were clean.

    This is the whole content of the retired sectors' 30 deg eastern floor.
    That number was read off a calibration day with the raster folded in, and
    dropping to a beam-only margin when the sectors went would have quietly
    readmitted exactly those scans. Here the same allowance is computed from
    the raster geometry rather than remembered as a constant.
    """
    cfg = cfg if cfg is not None else load_config()
    if n is None:
        n = 5
    if spacing_deg is None:
        spacing_deg = 1.5
    import horizon_store
    half_extent = max(0.0, (float(n) - 1.0) / 2.0 * float(spacing_deg))
    return horizon_obstruction_sectors(
        cfg, margin_deg=horizon_store.beam_margin_deg() + half_extent)


def local_horizon_warning(alt_deg=None, az_deg=None, respect=None):
    """Say whether this sky position is behind the measured horizon.

    Returns a sentence, or None when the position is clear, when no horizon has
    been measured, or when the caller has the check switched off.

    Called with no position, it reads where the dish actually is from /status -
    `true_alt`/`true_az`, the sky frame, which is the frame the horizon was
    measured in. Doing it that way rather than converting each observation's
    own coordinates means one code path serves alt/az, RA/Dec, galactic and
    named objects alike, with no second ephemeris to disagree with the
    controller's.

    Advisory only. It never prevents anything - see `respect_local_horizon` in
    the default config for why.
    """
    if respect is None:
        respect = bool(get_config_value("respect_local_horizon"))
    if not respect:
        return None
    import horizon_store
    profile = horizon_store.load_active()
    if not profile:
        return None
    if alt_deg is None or az_deg is None:
        status = srt_get_status()
        if not status:
            return None
        alt_deg = status.get("true_alt", status.get("alt"))
        az_deg = status.get("true_az", status.get("az"))
        if alt_deg is None or az_deg is None:
            return None
    return horizon_store.horizon_warning(profile, float(alt_deg), float(az_deg))


SRT_ARRIVAL_TOLERANCE_DEG = 0.6

# Nothing is accepted as "arrived" until this long after the command. The
# controller does not begin moving the instant it answers, and its reported
# target lags the command as well, so an immediate check sees the mount sitting
# still on the *previous* target and calls that success. See the docstring.
SRT_SLEW_START_GRACE_S = 5.0


def _az_difference(a: float, b: float) -> float:
    """Smallest angle between two azimuths, across the 0/360 join."""
    return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0)


# Sky-frame arrival tolerance. The drive quantises to half a degree, the
# pointing model contributes a little more, and nothing here needs to resolve
# better than that.
SRT_SKY_TOLERANCE_DEG = 1.0


def _sky_separation_deg(ra1_h, dec1_deg, ra2_h, dec2_deg) -> float:
    """Angle between two sky positions. RA in hours, declination in degrees."""
    ra1 = math.radians(float(ra1_h) * 15.0)
    ra2 = math.radians(float(ra2_h) * 15.0)
    d1, d2 = math.radians(float(dec1_deg)), math.radians(float(dec2_deg))
    cos_sep = (math.sin(d1) * math.sin(d2)
               + math.cos(d1) * math.cos(d2) * math.cos(ra1 - ra2))
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep))))


def srt_wait_for_slew(timeout: Optional[int] = None,
                      cancel_event: Optional[threading.Event] = None) -> bool:
    """Wait until the telescope has actually reached what it was told to.

    Polls /status until the reported drive position matches the drive target the
    controller is holding, and it is no longer slewing, for two consecutive
    polls.

    Checking the position matters, and this function used not to. It returned as
    soon as `is_slewing` was false, which is false for the first couple of
    seconds after any command because the mount has not started moving yet. On
    2026-08-24 a calibration commanded to l=36 b=40 - alt 33, azimuth 108 -
    reported "slew complete in 2.0s" with the mount still parked at alt 75,
    azimuth 286 from the previous target, and the recording then ran while the
    dish swept fifty degrees across the sky. Every scheduled observation went
    through the same check, so this was never only a calibration problem.

    Judged drive against drive: /status reports the mount's drive position and
    the drive target it is holding, and comparing a drive reading against a sky
    target would be out by the whole pointing model, so the slew would never be
    seen to finish. For a tracking target the reported target moves with the sky,
    which is correct - "arrived" then means keeping up with it.

    Returns True on arrival, False on timeout, error, or cancellation. A
    controller too old to report its target falls back to the flag alone, and
    says so, because refusing to observe at all would be worse.
    """
    if not SRT_CONTROLLER_URL:
        return True

    timeout = timeout or SRT_SLEW_TIMEOUT
    start_time = time.time()
    log.info("SRT waiting for slew to complete...")

    settled = 0
    warned_no_target = False
    while time.time() - start_time < timeout:
        if cancel_event is not None and cancel_event.is_set():
            log.info("SRT slew wait aborted")
            return False

        status = srt_get_status()
        if status:
            elapsed = time.time() - start_time
            is_slewing = bool(status.get('is_slewing', False))
            alt = status.get('alt')
            az = status.get('az')
            target_alt = status.get('target_alt')
            target_az = status.get('target_az')

            # While tracking, the honest question is whether the dish points at
            # what it has been told to track, and both halves of that are
            # available live: /status gives the RA/Dec the dish is on, /tracking
            # gives the RA/Dec it has adopted. Neither lags a command, because
            # the controller sets its tracking target synchronously inside the
            # request handler, before answering. The drive-frame target does
            # lag - it is scraped from the Due's status line - and while the
            # mount was still following the *previous* target it kept reporting
            # that one, so a drive-frame comparison agreed with itself and
            # called a fifty-degree error an arrival.
            tracking = srt_get_tracking() or {}
            if tracking.get('enabled') and status.get('ra') is not None:
                try:
                    sep = _sky_separation_deg(status['ra'], status['dec'],
                                              tracking['ra'], tracking['dec'])
                except (TypeError, ValueError, KeyError):
                    sep = float('inf')
                arrived = not is_slewing and sep <= SRT_SKY_TOLERANCE_DEG
                if arrived and elapsed >= 1.0:
                    settled += 1
                    if settled >= 2:
                        log.info("SRT arrived in %.1fs - %.2f deg from the "
                                 "tracked target, drive Alt=%.2f Az=%.2f",
                                 elapsed, sep, float(alt or 0), float(az or 0))
                        return True
                else:
                    settled = 0
                time.sleep(1.0)
                continue

            if target_alt is None or target_az is None:
                if not warned_no_target:
                    log.warning("SRT controller does not report its target, so "
                                "arrival cannot be verified - falling back to "
                                "the slewing flag alone")
                    warned_no_target = True
                arrived = not is_slewing
                d_alt = d_az = float('nan')
            else:
                try:
                    d_alt = abs(float(alt) - float(target_alt))
                    d_az = _az_difference(az, target_az)
                except (TypeError, ValueError):
                    d_alt = d_az = float('inf')
                arrived = (not is_slewing
                           and d_alt <= SRT_ARRIVAL_TOLERANCE_DEG
                           and d_az <= SRT_ARRIVAL_TOLERANCE_DEG)

            # The grace period is the whole point: without it the very first
            # poll sees a mount that has not started moving and calls it done.
            if arrived and elapsed >= SRT_SLEW_START_GRACE_S:
                settled += 1
                if settled >= 2:
                    log.info("SRT arrived in %.1fs - drive Alt=%.2f Az=%.2f "
                             "(%.2f, %.2f from target)",
                             elapsed, float(alt or 0), float(az or 0), d_alt, d_az)
                    return True
            else:
                settled = 0

        time.sleep(1.0)

    status = srt_get_status() or {}
    tracking = srt_get_tracking() or {}
    if tracking.get('enabled') and status.get('ra') is not None:
        try:
            sep = _sky_separation_deg(status['ra'], status['dec'],
                                      tracking['ra'], tracking['dec'])
        except (TypeError, ValueError, KeyError):
            sep = float('nan')
        log.warning("SRT timeout waiting for slew: still %.2f deg from %s, at "
                    "drive Alt=%s Az=%s", sep,
                    tracking.get('target_name') or 'the tracked target',
                    status.get('alt'), status.get('az'))
    else:
        log.warning("SRT timeout waiting for slew: at Alt=%s Az=%s, target Alt=%s Az=%s",
                    status.get('alt'), status.get('az'),
                    status.get('target_alt'), status.get('target_az'))
    return False


def srt_go_position(name: str, alt: float, az: float) -> bool:
    """Send telescope to a named position.

    Stow goes through /go-home, not /direct. Parking is mechanical - "leave the
    mount here" - so the controller holds settings.stowAlt/stowAz in DRIVE
    coordinates and deliberately bypasses the pointing model on that path.
    /direct takes a TRUE sky position and applies the model, so stowing through
    it puts the stow in the wrong frame. At the default zenith stow that is not
    academic: azimuth is degenerate at the pole and the model's tan(alt) term
    asks for a ~10 deg azimuth correction that moves the beam by nothing, so the
    dish parked at drive azimuth 170 instead of 180 and swung 10 deg to get
    there. Using /go-home also honours whatever stow the controller is actually
    configured with, rather than assuming the 90/180 default.
    """
    if not SRT_CONTROLLER_URL:
        return True
    if name == "home":
        result = srt_api_call("/home")
    elif name == "stow":
        result = srt_api_call("/go-home")
    else:
        result = srt_api_call("/direct", {"alt": alt, "az": az})
    if result and result.get('ok'):
        if name == "home":
            log.info("Telescope running the physical homing sequence")
        else:
            log.info("Telescope going to %s (Alt=%.1f° Az=%.1f°)", name, alt, az)
        if name == "stow":
            _stow_owed.update(since=None, attempts=0)
        return True
    else:
        if name == "stow":
            # Not left there: the controller goes on tracking whatever it was
            # tracking, with the scheduler calling the telescope idle
            # (2026-11-26). stow_retry() sends it again until it lands.
            if _stow_owed["since"] is None:
                _stow_owed.update(since=time.time(), attempts=1, last=time.time())
            log.error("Failed to send telescope to stow: %s - the controller may still be "
                      "tracking; the stow will be sent again every %d s", result, STOW_RETRY_S)
        else:
            log.error("Failed to send telescope to %s: %s", name, result)
        return False


# A stow the controller never received (srt_go_position), and how it is retried.
STOW_RETRY_S = 10               # between attempts
STOW_RETRY_GIVE_UP_S = 1800     # a link down for half an hour needs a person, not a loop
_stow_owed = {"since": None, "attempts": 0, "last": 0.0}


def stow_retry():
    """Send again a stow the controller did not receive, from the scheduler's
    loop, until it lands, something else takes the mount, or half an hour
    has passed.

    On 2026-11-26 the link to the controller was dropping three packets in
    four (an upgraded NetworkManager fighting its own old dnsmasq). The Sun
    monitor's stow at 13:09 failed, once, and that was the end of it: the
    dish followed the Sun for another three quarters of an hour while the
    page said Idle, until the controller parked itself at its own horizon."""
    if _stow_owed["since"] is None or not SRT_CONTROLLER_URL:
        return
    now = time.time()
    if now - _stow_owed["last"] < STOW_RETRY_S:
        return
    with process_lock:
        taken = observation_starting or (current_process is not None and current_process.poll() is None)
    claimant = "an observation is starting or recording" if taken else hardware_in_use()
    if claimant:
        log.info("Stow no longer owed: %s", claimant)
        _stow_owed.update(since=None, attempts=0)
        return
    if now - _stow_owed["since"] > STOW_RETRY_GIVE_UP_S:
        log.error("Stow NOT sent after %d attempts in %d min - the controller cannot be reached; "
                  "the mount is wherever the controller left it", _stow_owed["attempts"],
                  STOW_RETRY_GIVE_UP_S // 60)
        _stow_owed.update(since=None, attempts=0)
        return
    _stow_owed["last"] = now
    _stow_owed["attempts"] += 1
    result = srt_api_call("/go-home")
    if result and result.get("ok"):
        log.info("Telescope going to stow: sent on attempt %d, %.0f s after the first failed",
                 _stow_owed["attempts"], now - _stow_owed["since"])
        _stow_owed.update(since=None, attempts=0)


# What the mount is doing while the scheduler holds nothing: read every
# MOUNT_WATCH_S by mount_watch(), served by /api/status as 'mount'.
MOUNT_WATCH_S = 15
_mount_seen = {"at": 0.0, "tracking": None, "target": "", "warned": False}


def mount_watch():
    """While nothing of the scheduler's holds the mount, ask the controller
    whether it is tracking anyway, so the page does not say Idle over a dish
    that is following the sky - a stop that never arrived, or a target set
    from the controller's own page, which the scheduler cannot see. Reports;
    does not stop it: a person may have put it there."""
    if not SRT_CONTROLLER_URL:
        return
    now = time.time()
    if now - _mount_seen["at"] < MOUNT_WATCH_S:
        return
    with process_lock:
        ours = observation_starting or (current_process is not None and current_process.poll() is None)
    if ours or hardware_in_use():
        _mount_seen.update(at=now, tracking=None, target="", warned=False)
        return
    _mount_seen["at"] = now
    tr = srt_get_tracking()
    if tr is None:
        _mount_seen.update(tracking=None, target="")
        return
    tracking = bool(tr.get("enabled"))
    _mount_seen.update(tracking=tracking, target=str(tr.get("target_name") or ""))
    if tracking and not _mount_seen["warned"]:
        log.warning("The scheduler holds nothing, but the controller is tracking %s%s",
                    _mount_seen["target"] or "a target",
                    " (a stow is owed and being retried)" if _stow_owed["since"] is not None
                    else " - set from the controller's page, or a stop that did not arrive")
        _mount_seen["warned"] = True
    elif not tracking:
        _mount_seen["warned"] = False


def mount_status() -> dict:
    """For /api/status: is the mount tracking with the scheduler idle, and is
    a stow still owed. `tracking` is None when it is not being watched (the
    scheduler has the mount) or the controller did not answer."""
    return {"tracking": _mount_seen["tracking"], "target": _mount_seen["target"],
            "stow_owed": _stow_owed["since"] is not None, "stow_attempts": _stow_owed["attempts"]}


HOME_CONFIRM_S = 2.0        # how long to wait for the controller to log the HOME it sent


def _serial_log_keys(entries) -> set:
    return {(e.get("time"), e.get("dir"), str(e.get("msg", "")).strip())
            for e in (entries or []) if isinstance(e, dict)}


def srt_issue_home(retries: int = 1) -> dict:
    """Send /home and confirm the controller actually put HOME on the Due's
    serial line, re-issuing once if it did not.

    The controller logs every command it sends (`/serial/log`, dir "TX"), so
    the proof that a HOME left the ESP32 is a new TX HOME entry after the
    request. Twice on 2026-09-14 a /home was answered ok and no homing
    followed (issue #34); not reproduced since, so this is insurance rather
    than a fix - and it makes a recurrence show in the log as a fact rather
    than a timeout. A controller whose log cannot be read is not held up:
    the caller's wait for the homing catches a lost command as before.
    """
    before = _serial_log_keys(srt_api_call("/serial/log"))
    result = None
    for attempt in range(retries + 1):
        result = srt_api_call("/home")
        if not (result and result.get("ok")):
            raise RuntimeError(f"SRT controller rejected the homing command: {result}")
        deadline = time.time() + HOME_CONFIRM_S
        seen = before
        while time.time() < deadline:
            entries = srt_api_call("/serial/log")
            if not isinstance(entries, list):
                return result                    # log unreadable: nothing to confirm against
            seen = _serial_log_keys(entries)
            if any(d == "TX" and m.upper() == "HOME" for (_t, d, m) in seen - before):
                return result
            time.sleep(0.25)
        log.warning("Calibration: controller answered /home but its serial log shows no HOME "
                    "sent to the Due within %.0f s%s", HOME_CONFIRM_S,
                    " - re-issuing" if attempt < retries else "")
        before = seen
    return result


def srt_home_and_wait(timeout: int = 300,
                      cancel_event: Optional[threading.Event] = None) -> dict:
    """Run the Due physical homing sequence and wait for a new Ready state."""
    srt_issue_home()

    log.info("Calibration: physical homing sequence requested")
    started = False
    started_at = time.time()
    last_status = None
    while time.time() - started_at < timeout:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Sun scan cancelled during telescope homing")
        status = srt_get_status()
        if status:
            last_status = status
            state = str(status.get("status", "")).strip().lower()
            if status.get("fault_active") or state == "fault":
                detail = status.get("fault") or status.get("status") or "unknown fault"
                raise RuntimeError(f"Telescope homing failed: {detail}")
            if state == "homing":
                started = True
            elif started and state == "ready" and not status.get("is_slewing", False):
                log.info("Calibration: physical homing complete at drive Alt=%.2f° Az=%.2f°",
                         float(status.get("alt", 0.0)), float(status.get("az", 0.0)))
                return status
        if not started and time.time() - started_at >= 10:
            raise RuntimeError(
                "Telescope did not begin the physical homing sequence; "
                f"last controller status was {last_status}")
        time.sleep(0.5)

    raise RuntimeError(
        f"Telescope homing timed out after {timeout}s; last status was {last_status}")


_HOMING_LIMIT_MESSAGES = {"Homing: Azimuth limit reached": "az",
                          "Homing: Altitude limit reached": "alt"}
_HOMING_POSITION_RE = re.compile(r"Alt:(-?\d+(?:\.\d+)?)\s+Az:(-?\d+(?:\.\d+)?)")
# The Due (issue #24, since the firmware carrying this) prints the counter on
# the limit line itself: "Homing: Azimuth limit reached at -2 pulses
# (-1.00 deg)". Reading it from here is robust; the preceding-status-line
# scrape below is the fallback for firmware that predates it.
_HOMING_LIMIT_RE = re.compile(
    r"Homing: (Azimuth|Altitude) limit reached(?: at -?\d+ pulses \((-?\d+(?:\.\d+)?) deg\))?")
# Since 2026-10-27 the Due counts an encoder edge only while that axis's
# motor is driven or coasting (the drives are worms, so the mount cannot
# move otherwise), and each homing reports the edges it kept out since the
# last one. A night of 12 such edges on altitude is what cost the 10-26/27
# pulsar run. Any is worth a warning: none should ever arrive.
_HOMING_IGNORED_RE = re.compile(r"Homing: Encoder edges ignored since the last homing "
                                r"\(motor off\): az (\d+), alt (\d+)")


def homing_ignored_edges(messages: list) -> Optional[dict]:
    """{'az': n, 'alt': m} from the homing's report of the encoder edges kept
    out of the counters since the last homing, or None from a Due too old to
    print it (or a line the serial log lost)."""
    for msg in messages:
        m = _HOMING_IGNORED_RE.search(msg)
        if m:
            return {"az": int(m.group(1)), "alt": int(m.group(2))}
    return None


def homing_az_zero(messages: list) -> Optional[str]:
    """Which azimuth zero the homing took, from the Due's own lines:
    'cut_edge' (the first edge after the switch's current cut - the normal
    zero), 'fallback' (no edge followed the cut, so the first edge of the
    positive creep was used), or None when neither line was captured.

    The two are different zeros. The fallback sits about 0.37 deg of sky from
    the cut-edge one: the Sun-monitor tracks after the fallback homings of
    2026-11-11 and 11-26 read -0.39 and -0.35 deg in cross-elevation against
    the days either side, a 6% sawtooth on the Sun. Four of 36 homings to
    2026-11-26 were fallbacks, and every one was logged as normal."""
    kind = None
    for msg in messages:
        if "Az zero on the first edge after the current cut" in msg:
            kind = "cut_edge"
        elif "Az zero on first edge of the creep (fallback" in msg or "Az no edge followed the current cut" in msg:
            kind = "fallback"
    return kind


def _homing_counters_from_status(status: dict) -> dict:
    """The homing error the controller latched on /status (issue #24), in the
    same shape _homing_counters returns, or None if the controller does not
    carry it. `last_homing` is null until a homing has been reported."""
    lh = (status or {}).get("last_homing")
    if not isinstance(lh, dict):
        return None
    out = {"first": {}, "second": {}}
    for phase, a, z in (("first", "alt_error_first_deg", "az_error_first_deg"),
                        ("second", "alt_error_second_deg", "az_error_second_deg")):
        if lh.get(a) is not None:
            out[phase]["alt"] = float(lh[a])
        if lh.get(z) is not None:
            out[phase]["az"] = float(lh[z])
    return out if out["first"] or out["second"] else None


def _homing_counters(messages: list) -> dict:
    """What the encoder counters read as each axis hit its stop, per approach.

    Each axis reaches its stop twice - the first approach, from wherever the
    mount was, and the re-approach after backing off 5 degrees. The first
    reading is the switch-detection offset plus any count drift since the
    previous homing (homing_drift separates them); the second is the
    repeatability of the stop itself.

    The number comes from the "limit reached" line when the firmware prints it
    (issue #24). Otherwise it is the last `Alt:… Az:…` status line before that
    line, which the Due emits all the way into the stop - robust only while
    that line is still in the controller's 30-line serial buffer, which is why
    the firmware printing it directly is the real fix. Returns
    {'first': {'alt': x, 'az': y}, 'second': {...}}, an axis missing where
    neither was captured.
    """
    out = {"first": {}, "second": {}}
    last_pos = None
    for msg in messages:
        pos = _HOMING_POSITION_RE.search(msg)
        if pos:
            last_pos = (float(pos.group(1)), float(pos.group(2)))
        limit = _HOMING_LIMIT_RE.match(msg.strip())
        if not limit:
            continue
        axis = "az" if limit.group(1) == "Azimuth" else "alt"
        if limit.group(2) is not None:                    # printed on the line
            reading = float(limit.group(2))
        elif last_pos is not None:                        # scraped from status
            reading = last_pos[1] if axis == "az" else last_pos[0]
        else:
            continue
        phase = "first" if axis not in out["first"] else "second"
        out[phase][axis] = reading
    return out


# Every line the Due sent during each homing the scheduler runs, one file per
# homing. The counters alone are kept on /status, but the zeroing lines say
# where the azimuth reed edge sits against the switch's current cut ("cut->edge
# N ms") and the reed's level sequence on the creep, which is the only record of
# whether the encoder's edges are moving (2026-11-10: a cross-elevation offset
# growing 0.08 -> 0.17 deg over nine days, every homing normal).
HOMING_LOG_DIR = os.path.join(_SCRIPT_DIR, 'data', 'homing_logs')


def save_homing_printout(messages: list, when: Optional[datetime] = None) -> Optional[str]:
    """Write a homing's captured Due lines to HOMING_LOG_DIR and log its own
    `Homing:` lines; return the file's path, or None if nothing was written.

    Status lines are kept in the file (they carry the counter up to each
    stall) but not repeated into scheduler.log.
    """
    if not messages:
        return None
    for m in messages:
        if m.startswith("Homing"):
            log.info("Due: %s", m)
    when = when or datetime.now(timezone.utc)
    path = os.path.join(HOMING_LOG_DIR, "homing_%s.txt" % when.strftime("%Y%m%dT%H%M%SZ"))
    try:
        os.makedirs(HOMING_LOG_DIR, exist_ok=True)
        with open(path, "w") as fh:
            fh.write("\n".join(messages) + "\n")
    except OSError as e:
        log.warning("Homing printout not saved: %s", e)
        return None
    return path


# A homing that takes the fallback azimuth zero is run again, this many times
# at most: a minute each, against 0.37 deg of azimuth error for the whole run.
HOMING_FALLBACK_RETRIES = 2


def srt_home_with_report(timeout: int = 300,
                         cancel_event: Optional[threading.Event] = None) -> dict:
    """The physical homing, repeated while the Due reports the fallback
    azimuth zero (homing_az_zero), then reported as _srt_home_once does.

    The result's counters carry 'az_zero' and 'homing_attempts'. A homing
    still on the fallback after the retries is returned, not failed - the
    observation is worth more than the 0.37 deg - but it is logged as a
    warning, where it used to be called normal."""
    result = None
    for attempt in range(1, HOMING_FALLBACK_RETRIES + 2):
        result = _srt_home_once(timeout=timeout, cancel_event=cancel_event)
        counters = result.setdefault("counters", {})
        counters["homing_attempts"] = attempt
        if counters.get("az_zero") != "fallback":
            if attempt > 1:
                log.info("Homing: the azimuth zero is the cut edge on attempt %d", attempt)
            return result
        if attempt <= HOMING_FALLBACK_RETRIES:
            log.warning("Homing: the Due took the FALLBACK azimuth zero (no edge followed the "
                        "current cut), about 0.37 deg of sky from the normal one - homing again "
                        "(attempt %d of %d)", attempt + 1, HOMING_FALLBACK_RETRIES + 1)
    log.warning("Homing: still on the fallback azimuth zero after %d attempts; carrying on - "
                "expect the azimuth about 0.37 deg off (a sawtooth on a tracked Sun)",
                HOMING_FALLBACK_RETRIES + 1)
    return result


def _srt_home_once(timeout: int = 300,
                   cancel_event: Optional[threading.Event] = None) -> dict:
    """Run the physical homing and report what the counters read at the stops.

    The wait is srt_home_and_wait's; on top of it the controller's serial
    log is polled while the homing runs, because that buffer holds only the
    last 30 lines - fifteen seconds of status - and the reading at the stall
    is gone by the time the sequence finishes (learned the hard way on
    2026-08-26, when a homing run without this capture lost the one
    measurement it was for). Issue #24 is the Due printing the number itself.

    Returns the final /status plus a 'counters' entry from _homing_counters.
    """
    srt_issue_home()
    log.info("Physical homing sequence requested (both axes into their stops)")

    seen = set()
    messages = []

    def poll_serial():
        entries = srt_api_call("/serial/log")
        if not isinstance(entries, list):
            return
        for e in entries:
            if not isinstance(e, dict) or e.get("dir") != "RX":
                continue
            key = (e.get("time"), e.get("msg"))
            if key in seen:
                continue
            seen.add(key)
            messages.append(str(e.get("msg", "")))

    started = False
    started_at = time.time()
    last_status = None
    while time.time() - started_at < timeout:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled during telescope homing")
        poll_serial()
        status = srt_get_status()
        if status:
            last_status = status
            state = str(status.get("status", "")).strip().lower()
            if status.get("fault_active") or state == "fault":
                detail = status.get("fault") or status.get("status") or "unknown fault"
                raise RuntimeError(f"Telescope homing failed: {detail}")
            if state == "homing":
                started = True
            elif started and state == "ready" and not status.get("is_slewing", False):
                poll_serial()
                save_homing_printout(messages)
                # The controller latches the reported error on /status
                # (issue #24), which survives the status flood scrolling the
                # log; prefer it, and fall back to scraping the log for a
                # controller too old to carry it.
                counters = _homing_counters_from_status(status) or _homing_counters(messages)
                first, second = counters["first"], counters["second"]
                lh = status.get("last_homing") if isinstance(status.get("last_homing"), dict) else {}
                counters["from_unknown"] = bool(lh.get("from_unknown"))
                fmt = lambda d: ("Alt=%s Az=%s" % (
                    ("%.1f" % d["alt"]) if "alt" in d else "?",
                    ("%.1f" % d["az"]) if "az" in d else "?"))
                log.info("Homing complete at drive Alt=%.2f Az=%.2f. First approach %s. "
                         "Re-approach %s (repeatability)",
                         float(status.get("alt", 0.0)), float(status.get("az", 0.0)),
                         (describe_homing_first(first) if not counters["from_unknown"] else
                          "from an unknown position (the Due had restarted or a homing was "
                          "interrupted), so the counters (%s) are not drift" % fmt(first)),
                         fmt(second) if second else "skipped")
                if not first:
                    log.warning("Homing: the Due's limit messages were not captured from "
                                "/serial/log, so the count drift is unknown")
                ignored = homing_ignored_edges(messages)
                counters["ignored_edges"] = ignored
                if ignored is not None:
                    log.log(logging.WARNING if (ignored["az"] or ignored["alt"]) else logging.INFO,
                            "Homing: encoder edges ignored since the last homing, with the motor "
                            "off (spurious - each would have been half a degree of count error): "
                            "az %d, alt %d", ignored["az"], ignored["alt"])
                counters["az_zero"] = homing_az_zero(messages)
                return dict(status, counters=counters)
        if not started and time.time() - started_at >= 10:
            raise RuntimeError(
                "Telescope did not begin the physical homing sequence; "
                f"last controller status was {last_status}")
        time.sleep(0.5)

    raise RuntimeError(
        f"Telescope homing timed out after {timeout}s; last status was {last_status}")


def srt_stop_tracking() -> bool:
    """Stop telescope tracking."""
    if not SRT_CONTROLLER_URL:
        return True

    result = srt_api_call("/tracking/enable", {"enable": "0"})
    return bool(result and result.get('ok', False))


def _controller_host() -> Optional[str]:
    """Return the configured ESP32 host for PlatformIO OTA upload."""
    for url in _controller_url_candidates():
        parsed = urllib.parse.urlparse(url)
        if parsed.hostname:
            return parsed.hostname
    return None


def _find_platformio() -> Optional[str]:
    """Locate a PlatformIO CLI executable."""
    cfg = load_config()
    configured = cfg.get("platformio_path")
    if configured:
        return configured

    for name in ("pio", "platformio"):
        found = shutil.which(name)
        if found:
            return found

    candidates = [
        os.path.expanduser("~/.platformio/penv/bin/pio"),
        os.path.expanduser("~/.platformio/penv/Scripts/pio.exe"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _set_firmware_state(**kwargs):
    with firmware_update_lock:
        firmware_update_state.update(kwargs)


def _append_firmware_output(line: str):
    with firmware_update_lock:
        firmware_update_state["output"].append(line.rstrip())
        firmware_update_state["output"] = firmware_update_state["output"][-200:]


def keep_controller_elf(env_name: str) -> Optional[str]:
    """Copy the ELF of a build just flashed to the controller into
    data/controller_firmware/: current.elf (what decode_controller_backtrace
    reads) and a copy named by UTC time and commit. A panic's addresses mean
    something only against the exact build that was running. None if there is
    no ELF to keep."""
    import shutil
    src = os.path.join(ESP32_FIRMWARE_DIR, ".pio", "build", env_name, "firmware.elf")
    if not os.path.exists(src):
        return None
    os.makedirs(os.path.dirname(CONTROLLER_ELF), exist_ok=True)
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ESP32_FIRMWARE_DIR,
                                capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "."], cwd=ESP32_FIRMWARE_DIR,
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit, dirty = "unknown", ""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    shutil.copy2(src, os.path.join(os.path.dirname(CONTROLLER_ELF),
                                   "firmware_%s_%s%s.elf" % (stamp, commit, "-dirty" if dirty else "")))
    shutil.copy2(src, CONTROLLER_ELF)
    return CONTROLLER_ELF


def _run_firmware_update():
    """Build and upload ESP32 firmware over OTA in a background thread."""
    pio = _find_platformio()
    if not pio:
        _set_firmware_state(
            running=False,
            success=False,
            finished_at=datetime.now().isoformat(),
            returncode=None,
            message="PlatformIO CLI was not found. Set platformio_path in scheduler_config.json or install pio.",
        )
        return

    upload_host = _controller_host()
    if not upload_host:
        _set_firmware_state(
            running=False,
            success=False,
            finished_at=datetime.now().isoformat(),
            returncode=None,
            message="No SRT controller URL is configured for OTA upload.",
        )
        return

    env_name = load_config().get("firmware_update_env", FIRMWARE_UPDATE_ENV)
    cmd = [pio, "run", "-e", env_name, "-t", "upload", "--upload-port", upload_host]
    _set_firmware_state(message="Running: " + " ".join(cmd), output=[])
    log.info("Firmware update starting: %s", " ".join(cmd))

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=ESP32_FIRMWARE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            _append_firmware_output(line)
            log.info("firmware: %s", line.rstrip())
        returncode = proc.wait()
        success = returncode == 0
        _set_firmware_state(
            running=False,
            success=success,
            finished_at=datetime.now().isoformat(),
            returncode=returncode,
            message=(
                "Firmware upload complete. The ESP32 is rebooting; the controller website may be unavailable for up to about 100 seconds."
                if success else f"Firmware update failed with exit code {returncode}."
            ),
        )
        log.info("Firmware update %s", "complete" if success else f"failed ({returncode})")
        if success:
            kept = keep_controller_elf(env_name)
            log.info("Firmware update: %s", ("ELF kept for panic decoding as " + kept) if kept
                     else "no ELF found to keep - a panic's backtrace cannot be decoded")
    except Exception as exc:
        log.error("Firmware update error: %s", exc, exc_info=True)
        _set_firmware_state(
            running=False,
            success=False,
            finished_at=datetime.now().isoformat(),
            returncode=None,
            message=f"Firmware update error: {exc}",
        )


# =============================================================================
# Satellite Tracking (TLE)
# =============================================================================

def _get_observer() -> 'ephem.Observer':
    """Create a PyEphem Observer from config."""
    obs = ephem.Observer()
    obs.lat = str(get_config_value("observer_lat"))
    obs.lon = str(get_config_value("observer_lon"))
    obs.elevation = get_config_value("observer_elevation")
    return obs


# Mount limits used to sanity-check computed drift-scan pointings. Alt is
# clamped to the horizon and the mechanical 90 deg stop. Azimuth stops at 350:
# the cabling is strained beyond it, and the upper switch cut in at drive 352
# on 2026-10-01, so 350-360 is a dead zone (the controller's mount_az_max).
DRIFT_MIN_ALT = 0.0
DRIFT_MAX_ALT = 90.0
DRIFT_MAX_AZ = 350.0


def _local_to_ephem_utc(when_local: datetime) -> datetime:
    """Convert a naive local datetime to the naive UTC datetime PyEphem expects."""
    return when_local.astimezone().astimezone(timezone.utc).replace(tzinfo=None)


DRIFT_OBJECTS = {'sun': lambda: ephem.Sun(), 'moon': lambda: ephem.Moon(),
                 'jupiter': lambda: ephem.Jupiter()} if EPHEM_AVAILABLE else {}


def _drift_body(frame: str, coord1: float, coord2: float, object_name: str = ''):
    """The body a drift scan parks for: a fixed RA/Dec or l/b, or a solar
    system object by name - the Sun or Moon drifting through a parked beam,
    which ephem places at the crossing time like any other body. Added
    2026-08-26 after the Sun's galactic coordinates were computed by hand
    for a pointing test and came out pointing at the galactic centre."""
    if frame == 'object':
        name = str(object_name or '').strip().lower()
        if name not in DRIFT_OBJECTS:
            raise ValueError("no drift-scan object called %r (sun, moon, jupiter)" % object_name)
        return DRIFT_OBJECTS[name]()
    if frame == 'galactic':
        gal = ephem.Galactic(math.radians(coord1), math.radians(coord2),
                             epoch=ephem.J2000)
        eq = ephem.Equatorial(gal)
        ra, dec = eq.ra, eq.dec
    else:
        ra = math.radians(coord1 * 15.0)
        dec = math.radians(coord2)
    body = ephem.FixedBody()
    body._ra = ra
    body._dec = dec
    body._epoch = ephem.J2000
    return body


def observation_altaz_at(obs: dict, when_local: datetime) -> Optional[tuple]:
    """Where an observation's target sits at a given local time, in the sky frame.

    Returns (alt, az) in degrees, or None when the target has no position this
    code can work out - a satellite, whose window comes from its own pass
    prediction, or anything PyEphem is not available for.

    Note what "the target" means for the two parked modes. An alt/az
    observation and a drift scan both park the dish and leave it: the pointing
    does not change through the observation, so their answer is the same at
    every time asked. That is not a special case to code around, it just means
    a trim of one of those is all-or-nothing.
    """
    if not EPHEM_AVAILABLE:
        return None
    system = obs.get('coord_system', 'altaz')
    drift_frame = obs.get('drift_frame', 'radec')
    is_ra = (system == 'radec' or (system == 'drift' and drift_frame == 'radec'))
    coord1 = dms_to_decimal(obs.get('coord1_deg', 0), obs.get('coord1_min', 0),
                            obs.get('coord1_sec', 0.0), is_ra=is_ra)
    coord2 = dms_to_decimal(obs.get('coord2_deg', 0), obs.get('coord2_min', 0),
                            obs.get('coord2_sec', 0.0), is_ra=False)

    if system == 'altaz':
        return float(coord1), float(coord2)
    if system == 'drift':
        # Parked where the source will be at the beam-crossing time, which is
        # the middle of the scan - not at `when_local`.
        start = _observation_start_datetime(obs)
        if start is None:
            return None
        transit = start + timedelta(minutes=float(obs.get('duration_minutes', 30)) / 2.0)
        return compute_drift_pointing(drift_frame, coord1, coord2, transit,
                                      obs.get('object_name', ''))

    observer = _get_observer()
    observer.date = _local_to_ephem_utc(when_local)
    if system == 'object':
        name = str(obs.get('object_name', '')).strip().lower()
        bodies = {'sun': ephem.Sun, 'moon': ephem.Moon, 'jupiter': ephem.Jupiter,
                  'venus': ephem.Venus, 'mars': ephem.Mars, 'saturn': ephem.Saturn}
        maker = bodies.get(name)
        if maker is None:
            return None
        body = maker()
    elif system in ('radec', 'galactic'):
        body = _drift_body('galactic' if system == 'galactic' else 'radec',
                           coord1, coord2)
    elif system == 'pulsar':
        import pulsar_fold
        psr = pulsar_fold.lookup(obs.get('object_name') or pulsar_fold.PULSAR_NAME)
        if psr is None:
            return None
        body = _drift_body('radec', psr['ra_deg'] / 15.0, psr['dec_deg'])
    else:
        return None
    body.compute(observer)
    return math.degrees(body.alt), math.degrees(body.az)


def _observation_start_datetime(obs: dict) -> Optional[datetime]:
    """The observation's scheduled start as a naive local datetime."""
    date_str = obs.get('start_date') or datetime.now().strftime('%Y-%m-%d')
    time_str = obs.get('start_time') or ''
    try:
        return datetime.strptime("%s %s" % (date_str, time_str), '%Y-%m-%d %H:%M')
    except ValueError:
        return None


# How finely the visible window is searched. One minute is well below the rate
# at which anything moves through a 5 deg beam and keeps a whole night's search
# to a few hundred evaluations.
_HORIZON_TRIM_STEP_MIN = 1.0


def horizon_visible_window(obs: dict, profile=None, margin_deg=None):
    """The longest stretch of an observation's window with the target clear.

    Returns (start, duration_minutes, note) with the trimmed window, or
    (None, 0, note) when no part of it is clear. Returns the window unchanged
    when there is nothing to go on - no profile, no ephemeris, a satellite.

    The *longest clear stretch* rather than simply "clear at both ends",
    because the measured horizon is not a single altitude: a target can be
    clear at the start and the end of a window and pass behind a tower in
    between, and with the dome towers reaching 45 deg that is not hypothetical.
    Taking the longest run means the observation that comes out of it is clear
    throughout, and trimming an already-clear window is a no-op - which matters
    because the trim is applied to the stored entry and must not creep every
    time it is saved.
    """
    import horizon_store
    start = _observation_start_datetime(obs)
    duration = float(obs.get('duration_minutes', 30) or 0)
    if start is None or duration <= 0:
        return start, duration, None
    # Three kinds of observation are never trimmed, and each for its own
    # reason. A satellite's window comes from its own pass prediction. A
    # calibration day follows the Sun all day and already refuses to scan
    # through a configured sector. A horizon scan is the thing that *measures*
    # the horizon - trimming it against the last measurement would stop it
    # re-measuring wherever the sky was previously found blocked, which is
    # exactly where a pruning most needs re-measuring. An H I pointing
    # session moves between fields, each chosen clear of the profile when the
    # session starts (hi_pointing.plan_session); its entry's coordinates are
    # only the first of them.
    if obs.get('coord_system') in ('satellite', 'calibration', 'horizon') or obs.get('hi_pointing'):
        return start, duration, None
    profile = horizon_store.load_active() if profile is None else profile
    if not profile or not horizon_store.profile_floors(profile):
        return start, duration, None

    margin = (horizon_store.beam_margin_deg() if margin_deg is None
              else float(margin_deg))
    steps = max(2, int(math.ceil(duration / _HORIZON_TRIM_STEP_MIN)) + 1)
    clear = []
    for i in range(steps):
        offset = min(duration, i * _HORIZON_TRIM_STEP_MIN)
        pos = observation_altaz_at(obs, start + timedelta(minutes=offset))
        if pos is None:
            return start, duration, None
        alt, az = pos
        clear.append((offset, alt >= horizon_store.horizon_floor(profile, az) + margin))

    # Longest run of consecutive clear samples.
    best_from = best_to = None
    run_from = None
    for offset, ok in clear:
        if ok and run_from is None:
            run_from = offset
        if not ok and run_from is not None:
            if best_from is None or (offset - run_from) > (best_to - best_from):
                best_from, best_to = run_from, offset
            run_from = None
    if run_from is not None:
        last = clear[-1][0]
        if best_from is None or (last - run_from) > (best_to - best_from):
            best_from, best_to = run_from, last

    if best_from is None or best_to <= best_from:
        return None, 0.0, ("the target is behind the measured horizon for the "
                           "whole of this window")
    if best_from == 0.0 and best_to >= duration:
        return start, duration, None                     # already clear throughout

    note = ("trimmed to the %.0f min the target is clear of the measured "
            "horizon (was %.0f min from %s)"
            % (best_to - best_from, duration, start.strftime('%H:%M')))
    return start + timedelta(minutes=best_from), best_to - best_from, note


def apply_horizon_trim(obs: dict):
    """Rewrite an observation's window to the part with the target clear.

    Modifies and returns the observation. The stored entry carries the trimmed
    times so the schedule shows what will actually run; the trim is idempotent,
    because a window that is already clear throughout comes back unchanged.

    An observation with no clear window at all is left with its times intact
    and marked, so the scheduler can skip it and say why rather than silently
    running it into the trees.
    """
    if not obs.get('respect_local_horizon', True):
        obs.pop('horizon_note', None)
        obs.pop('horizon_blocked', None)
        return obs
    start, duration, note = horizon_visible_window(obs)
    if start is None:
        obs['horizon_blocked'] = True
        obs['horizon_note'] = note
        return obs
    obs['horizon_blocked'] = False
    if note:
        obs['start_date'] = start.strftime('%Y-%m-%d')
        obs['start_time'] = start.strftime('%H:%M')
        obs['duration_minutes'] = max(1, int(round(duration)))
        obs['horizon_note'] = note
    else:
        obs.pop('horizon_note', None)
    return obs


def compute_drift_pointing(frame: str, coord1: float, coord2: float,
                           when_local: datetime, object_name: str = '') -> Optional[tuple]:
    """Alt/Az (degrees) at which a source will sit at the given local time.

    This is the fixed pointing for a drift scan: park the dish there with
    tracking off and the source crosses beam centre at when_local.
    Returns None if PyEphem is unavailable.
    """
    if not EPHEM_AVAILABLE:
        return None
    observer = _get_observer()
    observer.date = _local_to_ephem_utc(when_local)
    body = _drift_body(frame, coord1, coord2, object_name)
    body.compute(observer)
    return math.degrees(body.alt), math.degrees(body.az)


def drift_beam_time(obs: dict, now: Optional[datetime] = None) -> datetime:
    """Beam-crossing time T of a drift entry: the mid-point of its scheduled slot.

    The slot is stored as start = T - window and duration = 2 * window, so the
    mid-point recovers T exactly. Deriving T from the *scheduled* slot (not the
    actual start) keeps the geometry correct on a late start, and makes daily
    repeats self-correcting: each day's pointing is recomputed for that day's T.
    """
    now = now or datetime.now()
    date_str = obs.get('start_date') or now.strftime('%Y-%m-%d')
    try:
        start = datetime.strptime(f"{date_str} {obs.get('start_time', '')}",
                                  '%Y-%m-%d %H:%M')
    except ValueError:
        start = now
    return start + timedelta(minutes=obs.get('duration_minutes', 30) / 2.0)


def _drift_track(obs: dict):
    """The source's true (alt, az) as a function of local time, for a drift entry."""
    drift_frame = obs.get('drift_frame', 'radec')
    coord1 = dms_to_decimal(obs.get('coord1_deg', 0), obs.get('coord1_min', 0),
                            obs.get('coord1_sec', 0.0), is_ra=(drift_frame == 'radec'))
    coord2 = dms_to_decimal(obs.get('coord2_deg', 0), obs.get('coord2_min', 0),
                            obs.get('coord2_sec', 0.0), is_ra=False)
    object_name = obs.get('object_name', '')

    def track(when_local: datetime):
        return compute_drift_pointing(drift_frame, coord1, coord2, when_local, object_name)
    return track


def srt_pointing_terms() -> Optional[dict]:
    """The pointing model the controller is applying, from its /pointing endpoint.

    Returns the term dict ({} for a controller with no model loaded, which
    still applies refraction), or None if it cannot be read - in which case
    the drive frame is unknown here and nothing may be assumed about it.
    """
    result = srt_api_call("/pointing")
    if not result or 'terms' not in result:
        return None
    if not result.get('loaded'):
        return {}
    try:
        return {k: float(v) for k, v in result['terms'].items()}
    except (TypeError, ValueError):
        return None


def plan_drift_parking(obs: dict, beam_time: datetime, terms: Optional[dict]) -> Optional[dict]:
    """Park a drift scan on the drive grid point its source passes closest to.

    Without the controller's model (`terms` None) the grid cannot be placed on
    the sky from here, so the answer is None and the caller parks at the
    source's position at T as before - the controller then rounds by up to a
    quarter of a degree per axis and the crossing time is only approximate.
    """
    if terms is None:
        return None
    import drift_park
    track = _drift_track(obs)
    if track(beam_time) is None:
        return None
    # Only grid points the mount can reach: inside the alt/az limits and
    # clear of the 350-360 deg azimuth dead zone. Without this a source that
    # transits through the dead zone (Cas A, due north at alt 87) parked on a
    # grid point at az 357.5, which the controller rejected.
    def reachable(drive_alt, drive_az):
        return (DRIFT_MIN_ALT <= drive_alt <= DRIFT_MAX_ALT
                and 0.0 <= drive_az <= DRIFT_MAX_AZ)
    return drift_park.choose_parking(track, beam_time, terms, reachable=reachable)


def _crossing_time_str(when: datetime) -> str:
    return when.strftime('%Y-%m-%d %H:%M:%S')


def confirm_drift_parking(obs: dict) -> None:
    """After the slew: where the mount actually parked, and when the source crosses it.

    The drive position reported by /status is compared with the grid point
    chosen at the start - a disagreement means the model copied into
    drift_park no longer matches the controller's, and is logged. The
    crossing time is then recomputed, model-free, from the true position the
    controller itself reports for the parked mount, so what goes in the file
    depends on the controller's transform and not on the copy.
    """
    status = srt_get_status()
    if not status or status.get('true_alt') is None or status.get('true_az') is None:
        return
    import drift_park
    planned = (obs.get('drift_drive_alt'), obs.get('drift_drive_az'))
    got = (status.get('alt'), status.get('az'))
    if planned[0] is not None and planned[1] is not None and None not in got:
        if abs(float(got[0]) - float(planned[0])) > 1e-6 or abs(float(got[1]) - float(planned[1])) > 1e-6:
            log.warning("SRT drift scan: parked at drive Alt=%.1f Az=%.1f, not the planned "
                        "Alt=%.1f Az=%.1f - the scheduler's copy of the pointing model "
                        "disagrees with the controller's", got[0], got[1], planned[0], planned[1])
    try:
        when, sep = drift_park.crossing_at(_drift_track(obs),
                                           float(status['true_alt']), float(status['true_az']),
                                           drift_beam_time(obs))
    except Exception as e:  # ephem quirks; the planned values stand
        log.warning("SRT drift scan: could not recompute the crossing from the parked "
                    "position: %s", e)
        return
    obs['drift_drive_alt'] = got[0]
    obs['drift_drive_az'] = got[1]
    obs['drift_crossing_time'] = _crossing_time_str(when)
    obs['drift_crossing_offset_deg'] = round(sep, 3)
    log.info("SRT drift scan: parked at drive Alt=%s Az=%s (true %.2f/%.2f); source crosses "
             "at %s, %.3f deg off beam centre", got[0], got[1],
             float(status['true_alt']), float(status['true_az']),
             when.strftime('%H:%M:%S'), sep)


def parse_tle(tle_text: str) -> tuple:
    """Parse TLE text into (name, line1, line2).

    Accepts 2-line or 3-line format (with or without name line).
    """
    lines = [l.strip() for l in tle_text.strip().splitlines() if l.strip()]
    if len(lines) == 3:
        return lines[0], lines[1], lines[2]
    elif len(lines) == 2:
        return "SATELLITE", lines[0], lines[1]
    else:
        raise ValueError(f"Expected 2 or 3 TLE lines, got {len(lines)}")


def predict_next_pass(tle_text: str) -> Optional[dict]:
    """Predict the next pass of a satellite above minimum elevation.

    Returns dict with rise/set times, max elevation, duration, etc.
    or None if no pass found.
    """
    if not EPHEM_AVAILABLE:
        return None

    name, line1, line2 = parse_tle(tle_text)
    sat = ephem.readtle(name, line1, line2)
    obs = _get_observer()
    min_el = get_config_value("min_elevation")

    # Search up to 24 hours ahead
    obs.date = ephem.now()
    for _ in range(48):  # up to 48 attempts to find a good pass
        try:
            rise_time, rise_az, max_time, max_el, set_time, set_az = obs.next_pass(sat)
        except Exception as e:
            log.error("Pass prediction error: %s", e)
            return None

        max_el_deg = math.degrees(max_el)
        if max_el_deg >= min_el:
            rise_dt = ephem.Date(rise_time).datetime()
            set_dt = ephem.Date(set_time).datetime()
            max_dt = ephem.Date(max_time).datetime()
            duration_min = (set_dt - rise_dt).total_seconds() / 60

            return {
                "name": name,
                "rise_time_utc": rise_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "rise_time_local": ephem.localtime(rise_time).strftime("%Y-%m-%d %H:%M:%S"),
                "rise_az": round(math.degrees(rise_az), 1),
                "max_time_utc": max_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "max_el": round(max_el_deg, 1),
                "set_time_utc": set_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "set_time_local": ephem.localtime(set_time).strftime("%Y-%m-%d %H:%M:%S"),
                "set_az": round(math.degrees(set_az), 1),
                "duration_minutes": round(duration_min, 1),
                "start_date": ephem.localtime(rise_time).strftime("%Y-%m-%d"),
                "start_time": ephem.localtime(rise_time).strftime("%H:%M"),
            }

        # Skip past this pass and try the next one
        obs.date = set_time + ephem.minute

    return None


# Satellite tracking thread
_sat_tracking_stop = threading.Event()
_sat_tracking_thread: Optional[threading.Thread] = None


def _satellite_tracking_loop(tle_text: str):
    """Background loop that sends alt/az updates every second for a satellite."""
    try:
        name, line1, line2 = parse_tle(tle_text)
        sat = ephem.readtle(name, line1, line2)
        obs = _get_observer()

        log.info("Satellite tracking started: %s", name)

        while not _sat_tracking_stop.is_set():
            obs.date = ephem.now()
            sat.compute(obs)
            alt_deg = math.degrees(sat.alt)
            az_deg = math.degrees(sat.az)

            if alt_deg > 0:
                srt_api_call("/direct", {"alt": round(alt_deg, 2), "az": round(az_deg, 2)})

            _sat_tracking_stop.wait(1.0)

        log.info("Satellite tracking stopped: %s", name)
    except Exception as e:
        log.error("Satellite tracking error: %s", e, exc_info=True)


def start_satellite_tracking(tle_text: str):
    """Start the satellite tracking background thread."""
    global _sat_tracking_thread
    stop_satellite_tracking()
    _sat_tracking_stop.clear()
    _sat_tracking_thread = threading.Thread(
        target=_satellite_tracking_loop, args=(tle_text,), daemon=True
    )
    _sat_tracking_thread.start()


def stop_satellite_tracking():
    """Stop the satellite tracking background thread."""
    global _sat_tracking_thread
    if _sat_tracking_thread and _sat_tracking_thread.is_alive():
        _sat_tracking_stop.set()
        _sat_tracking_thread.join(timeout=5)
    _sat_tracking_thread = None


def stop_booted_receiver():
    """Stop the receiver process that was launched from the scheduler page."""
    global receiver_boot_process
    with receiver_boot_lock:
        proc = receiver_boot_process
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    # Stopped on purpose, to free the B200: not an exit for the page to
    # report as "killed by SIGTERM".
    with receiver_boot_lock:
        if receiver_boot_process is proc:
            receiver_boot_process = None


def display_available() -> bool:
    """Whether the receiver GUI could open its window from this process.

    The GUI is Qt, and Qt with no display does not fail politely: it aborts
    (SIGABRT, exit -6) a second after starting, its message going to the
    scheduler's stdout, which is what both hand starts of 2026-10-11 did. A
    scheduler started from the desktop has DISPLAY or WAYLAND_DISPLAY; one
    started over ssh has neither.
    """
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def receiver_exit_reason(returncode: int) -> str:
    """Words for a receiver's exit status, for the page."""
    if returncode == 0:
        return "closed"
    if returncode < 0:
        try:
            return "killed by %s" % signal.Signals(-returncode).name
        except ValueError:
            return "killed by signal %d" % -returncode
    return "exit code %d" % returncode


def receiver_python_path() -> str:
    """Return the Python executable used by receiver processes."""
    cfg_path = (load_config().get("receiver_python_path") or "").strip()
    if cfg_path:
        if os.path.isabs(cfg_path) or os.sep in cfg_path:
            resolved = cfg_path
        else:
            radioconda_bin = "/home/astro/radioconda/bin"
            resolved = shutil.which(
                cfg_path,
                path=radioconda_bin + os.pathsep + os.environ.get("PATH", ""),
            ) or cfg_path
        default_receiver = _DEFAULT_CONFIG["receiver_python_path"]
        if resolved != default_receiver or os.path.exists(resolved):
            return resolved
        # The baked-in radioconda default is preferred, but only when present.
        # On other machines, fall through to legacy/current Python.
    radioconda_python = "/home/astro/radioconda/bin/python"
    if os.path.exists(radioconda_python):
        return radioconda_python
    if PYTHON_PATH:
        return PYTHON_PATH
    return sys.executable


def receiver_process_env(base_env: Optional[dict] = None, python_path: Optional[str] = None) -> dict:
    """Build an environment that matches the selected receiver Python."""
    env = dict(base_env or os.environ.copy())
    python_path = python_path or receiver_python_path()
    conda_prefix = os.path.dirname(os.path.dirname(python_path))
    if os.path.isdir(conda_prefix):
        env["CONDA_PREFIX"] = conda_prefix
        env["PATH"] = os.path.dirname(python_path) + os.pathsep + env.get("PATH", "")
    return env


def _same_executable(left: str, right: str) -> bool:
    """Compare two executable paths without requiring both to exist."""
    try:
        return os.path.samefile(left, right)
    except OSError:
        return os.path.abspath(left) == os.path.abspath(right)


def maybe_reexec_scheduler_under_receiver_python() -> bool:
    """Restart the scheduler under radioconda so Sun scans and SDR code import cleanly."""
    target = receiver_python_path()
    if os.environ.get(RADIOCONDA_REEXEC_ENV) == "1":
        return False
    if not target or not os.path.exists(target):
        log.warning("Receiver Python not found, staying on current interpreter: %s", target)
        return False
    if _same_executable(sys.executable, target):
        return False

    env = receiver_process_env(python_path=target)
    env[RADIOCONDA_REEXEC_ENV] = "1"
    script = os.path.abspath(__file__)
    print(f"Restarting scheduler under receiver Python: {target}", flush=True)
    os.execvpe(target, [target, script, *sys.argv[1:]], env)
    return True


def _proc_running(proc: Optional[subprocess.Popen]) -> bool:
    return proc is not None and proc.poll() is None


def receiver_status_snapshot() -> dict:
    """Return the active receiver process, whether manual or observation-owned."""
    with process_lock:
        obs_proc = current_process
        obs_running = _proc_running(obs_proc)
        obs_name = current_observation.get("name") if current_observation else None

    if obs_running:
        return {
            "success": True,
            "running": True,
            "source": "observation",
            "pid": obs_proc.pid,
            "returncode": None,
            "observation": obs_name,
            "python": receiver_python_path(),
            "scheduler_python": sys.executable,
        }

    global receiver_boot_exit_seen
    with receiver_boot_lock:
        boot_proc = receiver_boot_process
        boot_running = _proc_running(boot_proc)
        boot_returncode = None if boot_proc is None else boot_proc.poll()
        boot_pid = boot_proc.pid if boot_running else None
        if boot_returncode is not None:
            if receiver_boot_exit_seen is None:
                receiver_boot_exit_seen = time.time()
            elif time.time() - receiver_boot_exit_seen > RECEIVER_EXIT_SHOWN_S:
                boot_returncode = None

    return {
        "success": True,
        "running": boot_running,
        "source": "manual" if boot_running else "idle",
        "pid": boot_pid,
        "returncode": boot_returncode,
        "reason": None if boot_returncode is None else receiver_exit_reason(boot_returncode),
        "display": display_available(),
        "observation": None,
        "python": receiver_python_path(),
        "scheduler_python": sys.executable,
    }


# Current running observation
current_process: Optional[subprocess.Popen] = None
current_observation: Optional[dict] = None
observation_end_time: Optional[datetime] = None
process_lock = threading.Lock()
# Serialises the check-and-claim of the hardware across the receiver / Sun scan
# / calibration-day start endpoints. hardware_in_use() reads the claim flags but
# each endpoint set its flag only after spawning its thread, so two simultaneous
# starts could both pass every check (S11). Held only around the quick
# check-and-claim - never over slew or validation - and always the outermost
# lock (it may take process_lock / receiver_boot_lock inside, never the reverse).
hardware_start_lock = threading.Lock()
# True while start_observation is pointing/waiting for the slew with the
# lock released; start_abort lets stop_observation cancel that in-flight
# start. Both are only written under process_lock.
observation_starting = False
starting_observation_name = ''
# The entry being started, for /api/status: while the slew runs the receiver
# process does not exist yet, and reporting only the process left the page
# saying "Idle" for the length of the slew - a simulator booking, slotted
# from the minute it was made, then sat badged "Expired" until recording began
# (2026-09-08, a 91 s slew on a 2 min slot).
starting_observation: Optional[dict] = None
start_abort = threading.Event()
receiver_boot_process: Optional[subprocess.Popen] = None
receiver_boot_lock = threading.Lock()
# When the status first found the hand-started receiver gone. Its exit is
# reported for RECEIVER_EXIT_SHOWN_S after that and then forgotten: kept for
# the life of the process object, a GUI that aborted on 2026-10-11 still read
# "Stopped (-6)" on the page four days later.
receiver_boot_exit_seen: Optional[float] = None
RECEIVER_EXIT_SHOWN_S = 600
scheduler_running = True

# Sun scan state
sun_scan_thread: Optional[threading.Thread] = None
sun_scan_cancel = threading.Event()
sun_scan_state: dict = {
    "running": False,
    "progress": 0,
    "total": 0,
    "point_info": None,
    "result": None,
    "error": None,
    "image_path": None,
    # A standalone single scan is look-and-see: it is not added to the
    # pointing data unless the operator saves it (/api/sunscan/save). The
    # calibration day sets this True the moment it auto-saves each raster,
    # so the "Save to pointing data" button never offers to save one twice.
    "saved": False,
}

# Horizon scan state. A separate activity from the Sun scan but the same
# contract: it holds the SDR and the mount, so a scheduled observation
# preempts it, and it is cancellable between points.
horizon_thread: Optional[threading.Thread] = None
horizon_cancel = threading.Event()

# RF calibration: measuring the bandpass template and the counts-to-kelvin gain.
# Both own the SDR and the mount for a few minutes, so they take the same terms
# as the horizon scan - a scheduled observation preempts them, and they are
# cancellable. Kept separate from horizon_state because they can be re-run often
# and their results are small stored artefacts rather than a profile.
rf_thread: Optional[threading.Thread] = None
rf_cancel = threading.Event()
# The receiver a running RF calibration launched, so a scheduler shutdown can
# terminate it rather than orphan it on the radio (2026-08-26).
rf_receiver_process = None
rf_state: dict = {
    "running": False,
    "job": None,
    "stage": "",
    "target": None,
    "error": None,
    "started_utc": None,
    "result": None,
    # When the current timed stage will end, so the page can count down without
    # polling faster. None whenever the stage has no knowable duration - a slew
    # takes as long as it takes, and a fake countdown is worse than none.
    "stage_ends_utc": None,
    "stage_total_s": None,
    # Whether this run checks the pointing against the measured horizon, and
    # what it found. Advisory: the run proceeds either way.
    "respect_horizon": True,
    "horizon_warning": None,
}
horizon_state: dict = {
    "running": False,
    "progress": 0,
    "total": 0,
    "point_info": None,
    "profile": None,
    "error": None,
    "started_utc": None,
}

# Interference survey (interference_scan.py): the spectrum the front end passes
# against azimuth at one altitude, a site survey beside the horizon scan. Holds
# the SDR and the mount for an hour or more on the same terms as the horizon
# scan: a booking preempts it, it is cancellable between tunings, and what it
# has measured is saved even when stopped.
interference_thread: Optional[threading.Thread] = None
interference_cancel = threading.Event()
interference_state: dict = {
    "running": False,
    "progress": 0,
    "total": 0,
    "point_info": None,
    "error": None,
    "started_utc": None,
    "last_name": None,
}

# Calibration day state
cal_day_thread: Optional[threading.Thread] = None
cal_day_cancel = threading.Event()
cal_day_state: dict = {
    "running": False,
    "finished": False,
    "phase": "idle",
    "scans_completed": 0,
    "consecutive_failures": 0,
    "last_scan_error": None,
    "next_scan_time": None,
    "horizon_clear_eta": None,
    "interval_minutes": 30,
    "error": None,
}


# Default observation template
DEFAULT_OBSERVATION = {
    "name": "New Observation",
    "coord_system": "altaz",  # altaz, radec, galactic
    "coord1_deg": 45,         # Alt, RA (as degrees), or Gal Lon
    "coord1_min": 0,
    "coord1_sec": 0.0,
    "coord2_deg": 180,        # Az, Dec, or Gal Lat
    "coord2_min": 0,
    "coord2_sec": 0.0,
    "start_date": "",         # YYYY-MM-DD, empty = today
    "start_time": "12:00",
    "duration_minutes": 30,
    "center_freq_mhz": _POWER_METER_CENTER_MHZ,
    "bandwidth_mhz": 2.4,
    "gain_db": 30,
    "channels": 4096,
    "integration_time_s": 3.0,
    "filename": "",  # Auto-generated if empty
    "sdr_type": "b210",
    "end_action": "none",
    # Check the pointing against the measured horizon and say so in the log if
    # the target is behind the trees. Advisory - it never stops the run. On for
    # observations already saved as well as new ones, which is safe precisely
    # because it only ever warns.
    "respect_local_horizon": True,
    # Horizon scans (coord_system "horizon") have no target: they visit every
    # azimuth in turn, so these describe the sweep instead of a position.
    "horizon_az_start": 5.0,
    "horizon_az_end": 350.0,
    "horizon_az_step": 5.0,
    "horizon_alt_step": 5.0,
    "horizon_alt_start": 5.0,
    "horizon_alt_max": 60.0,
    "horizon_settle_s": 2.0,
    # Its own field rather than sharing integration_time_s with the sun scan:
    # a raster point wants seconds against a bright source, a horizon point
    # wants a couple against a step of order the system temperature, and one
    # field serving both means whichever was set last silently wins.
    "horizon_integration_s": 2.0,
    "enabled": True,
}


def find_clashes(schedule: list) -> list:
    """Check for overlapping enabled observations. Returns list of clash descriptions."""
    clashes = []
    # A dateless entry is not "today". Treating it as today made every leftover
    # entry without a date collide with whatever is genuinely scheduled for
    # today, so POST /api/schedule rejected saves for clashes that do not
    # exist - the save then failed while the UI reported success (S8).
    enabled = [obs for obs in schedule
               if obs.get('enabled', True)
               and obs.get('start_time')
               and obs.get('start_date')]
    for a_idx, a in enumerate(enabled):
        a_date = a['start_date']
        try:
            a_start = datetime.strptime(f"{a_date} {a['start_time']}", '%Y-%m-%d %H:%M')
        except ValueError:
            continue
        a_end = a_start + timedelta(minutes=a.get('duration_minutes', 30))
        for b_idx in range(a_idx + 1, len(enabled)):
            b = enabled[b_idx]
            b_date = b['start_date']
            try:
                b_start = datetime.strptime(f"{b_date} {b['start_time']}", '%Y-%m-%d %H:%M')
            except ValueError:
                continue
            b_end = b_start + timedelta(minutes=b.get('duration_minutes', 30))
            if a_start < b_end and b_start < a_end:
                clashes.append(f"'{a.get('name')}' and '{b.get('name')}'")
    return clashes


def load_schedule() -> list:
    """Load schedule from JSON file."""
    if os.path.exists(SCHEDULE_FILE):
        try:
            with open(SCHEDULE_FILE, 'r') as f:
                return json.load(f)
        except Exception as e:
            log.error("Error loading schedule: %s", e)
    return []


def save_schedule(schedule: list):
    """Save schedule to JSON file."""
    with open(SCHEDULE_FILE, 'w') as f:
        json.dump(schedule, f, indent=2)


def observations_folder() -> str:
    """The folder every recording goes in, created if it is not there yet."""
    folder = os.path.realpath(
        observation_files.observations_folder(
            get_config_value("data_output_folder")))
    os.makedirs(folder, exist_ok=True)
    return folder


def generate_filename(obs: dict) -> str:
    """Where this observation records: <observations>/YYYYMMDD_HHMMSS_<mode>.h5

    The name carries the time and whether the mount tracked or sat parked, and
    nothing else. The target name, the coordinates, the
    tuning and the calibration in force are all attributes inside the file, so
    putting any of them in the name only creates a second copy that can
    disagree with the first - after a rename, or after the schedule entry is
    edited. See observation_files for the reasoning and for why an `altaz`
    entry is a drift scan.

    An explicit filename from the operator still wins, and is still contained:
    relative subfolders are fine, absolute paths and ../ escapes are not.
    """
    folder = observations_folder()
    if obs.get('filename'):
        # An operator's name is a stem, not a full filename: "Cas A drift
        # scan" typed into the box produced a recording with no extension at
        # all (2026-08-26), invisible to every *.h5 listing - the notebook,
        # the Observe tab - while sitting right there in the folder.
        name = obs['filename'].strip()
        if not name.lower().endswith(('.h5', '.hdf5')):
            name += '.h5'
        candidate = os.path.realpath(os.path.join(folder, name))
        if candidate != folder and candidate.startswith(folder + os.sep):
            os.makedirs(os.path.dirname(candidate), exist_ok=True)
            return candidate
        log.warning("Ignoring output filename outside the observations folder: %r",
                    obs['filename'])
    return observation_files.observation_filename(
        folder, observation_files.observation_mode(obs))


def hardware_in_use():
    """What currently owns the SDR and the mount, or None if nothing does.

    One list, in one place. Each start path used to carry its own, grown an
    entry at a time, and they had drifted: on 2026-08-25 a Sun scan would start
    while a horizon scan was running, a calibration day would start while
    either a horizon scan or an RF calibration was, and a horizon scan would
    start during an RF calibration. Every one of those was refused in the
    opposite order, which is why none had been noticed - starting things in the
    habitual sequence works.

    The consequence is not a tidy error. The horizon scan drives the mount for
    two hours; a Sun scan begun alongside it rasters wherever the horizon scan
    has just moved to, both claim the B200, and the profile records whatever
    the mount happened to be pointing at.

    Deliberately does not cover a *scheduled* observation, which preempts the
    others rather than deferring to them - it is the only one whose slot cannot
    simply be re-run later.

    Acquires process_lock, so never call it while already holding it.
    """
    with process_lock:
        observing = current_process is not None and current_process.poll() is None
    if observing:
        return "an observation is recording"
    if sun_scan_state["running"]:
        return "a Sun scan is running"
    if cal_day_state["running"]:
        return "a calibration day is running"
    if horizon_state["running"]:
        return "a horizon scan is running"
    if interference_state["running"]:
        return "an interference survey is running"
    if rf_state["running"]:
        return "an RF calibration is running"
    # The manual receiver holds the B200 just as firmly as anything else, and
    # was missed when this matrix was first written on 2026-08-25 - the Sun
    # scan and calibration day happened to check it separately, so a horizon
    # scan or an RF calibration would start straight on top of it and both
    # would claim the device. Enumerating the *subsystems* rather than the
    # *claimants* is what let it through.
    with receiver_boot_lock:
        if _proc_running(receiver_boot_process):
            return "the receiver was started by hand and holds the B200"
    return None


def start_observation(obs: dict, duration_override: int = None) -> bool:
    """Start an observation.

    For calibration observations: runs repeated sun scans.
    For all others: commands telescope + starts SDR receiver.
    """
    global current_process, current_observation, observation_end_time
    global current_receiver_log
    global observation_starting, starting_observation_name, starting_observation

    # Calibration day: runs as a background thread, not a subprocess
    if obs.get('coord_system') == 'calibration':
        return _start_calibration_observation(obs, duration_override)

    # Horizon scan: likewise a thread, and likewise owns the SDR and the mount
    # for its whole run.
    if obs.get('coord_system') == 'horizon':
        return _start_horizon_observation(obs, duration_override)

    # An H I pointing session is an ordinary tracked recording whose fields
    # are chosen now, for the sky as it is at the start; the entry is pointed
    # at the first and the sequencer takes it through the rest.
    if obs.get('hi_pointing'):
        obs = prepare_hi_pointing(obs, duration_override)
        if obs is None:
            return False
        if duration_override:
            duration_override = obs['duration_minutes']   # cut to the plan, as the entry is

    # An observation whose window has no part with the target clear of the
    # measured horizon does not run. This is the one place the horizon stops
    # something outright, and it is a decision taken when the schedule was
    # saved - the entry is marked then, and this is where the mark is honoured.
    # A horizon scan is exempt above, and necessarily so: it is the thing that
    # measures the horizon, and would otherwise refuse to run wherever the last
    # measurement said the sky was blocked.
    if obs.get('horizon_blocked') and obs.get('respect_local_horizon', True):
        log.warning("Skipping %s: %s", obs.get('name', 'observation'),
                    obs.get('horizon_note') or "behind the measured horizon")
        return False

    # Claim the start under the lock, then do the slow telescope work
    # (pointing and the slew wait, potentially minutes) with the lock
    # released so /api/status and /api/stop stay responsive throughout.
    with process_lock:
        if current_process is not None and current_process.poll() is None:
            return False
        if observation_starting:
            return False
        # The Sun monitor takes the hardware only if nobody else has it. What
        # follows preempts the scans and stops a receiver started by hand, which
        # is right for a booking and wrong for the lowest claimant of all; its
        # tick checked hardware_in_use(), but a start can land between the two.
        if _is_monitor(obs) and (
                sun_scan_state["running"] or cal_day_state["running"]
                or horizon_state["running"] or rf_state["running"]
                or interference_state["running"]
                or _proc_running(receiver_boot_process)):
            return False
        observation_starting = True
        starting_observation_name = obs.get('name', '')
        starting_observation = dict(obs)
        start_abort.clear()

        # A manually started receiver is useful for warm-up/testing, but scheduled
        # observations need exclusive access to the SDR.
        stop_booted_receiver()

    satellite_tracking_started = False
    try:
        # A scheduled observation always wins over a running Sun scan or
        # calibration day: cancel it and wait for the SDR to be released.
        # Cancellation is only polled between grid points, so a slew plus
        # an integration can pass before it takes effect.
        if (sun_scan_state["running"] or cal_day_state["running"]
                or horizon_state["running"] or rf_state["running"]
                or interference_state["running"]):
            log.info("Scheduled observation preempts the running Sun scan/calibration/horizon scan/"
                     "RF calibration/interference survey")
            sun_scan_cancel.set()
            cal_day_cancel.set()
            horizon_cancel.set()
            rf_cancel.set()
            interference_cancel.set()
            deadline = time.time() + SUN_SCAN_PREEMPT_TIMEOUT
            while (sun_scan_state["running"] or cal_day_state["running"]
                   or horizon_state["running"] or rf_state["running"]
                   or interference_state["running"]):
                if start_abort.is_set():
                    log.info("Observation start aborted while waiting for the Sun scan to stop")
                    return False
                if time.time() >= deadline:
                    log.error("Sun scan did not release the SDR within %ds - aborting start",
                              SUN_SCAN_PREEMPT_TIMEOUT)
                    return False
                time.sleep(1)
            log.info("Sun scan/calibration stopped; continuing with the observation")

        # Home first if the entry asks for it: the encoder counts are only as
        # good as the last homing, and a scan that depends on absolute
        # pointing (a drift scan) is worth the three minutes. A homing that
        # fails or faults is a reason not to observe, not to carry on.
        if SRT_CONTROLLER_URL and obs.get('home_first'):
            try:
                report = srt_home_with_report(cancel_event=start_abort)
            except RuntimeError as e:
                if start_abort.is_set():
                    log.info("Observation start aborted during homing")
                else:
                    log.error("Homing before the observation failed: %s - aborting", e)
                return False
            obs['homing_counters'] = report.get('counters', {})
            obs['last_homed_unix'] = time.time()

        # Point telescope at target and wait for slew before recording
        if SRT_CONTROLLER_URL:
            if not srt_point_telescope(obs):
                log.error("SRT failed to command telescope - aborting observation")
                return False

            if obs.get('coord_system') == 'satellite':
                # Start satellite tracking thread (sends /direct every second)
                tle_text = obs.get('tle_text', '')
                if tle_text:
                    start_satellite_tracking(tle_text)
                    satellite_tracking_started = True
                else:
                    log.error("No TLE data for satellite observation")
                    return False
            elif not srt_wait_for_slew(cancel_event=start_abort):
                if start_abort.is_set():
                    log.info("Observation start aborted during slew")
                    return False
                log.warning("SRT slew timeout - starting observation at current position")
            elif obs.get('coord_system') == 'drift':
                confirm_drift_parking(obs)

        # Where the dish actually ended up, against the measured horizon. For
        # everything except a scheduled observation this only ever warns: the
        # profile may be months old and the trees will have moved since, so it
        # is here to be read afterwards when a spectrum looks warm rather than
        # to cancel the night. A scheduled observation has already had its
        # window trimmed to the visible part, so a warning here means the trim
        # could not find one, or the profile changed after it was scheduled.
        if SRT_CONTROLLER_URL:
            warning = local_horizon_warning(
                respect=obs.get('respect_local_horizon', True))
            if warning:
                log.warning("Local horizon: %s", warning)

        if start_abort.is_set():
            log.info("Observation start aborted")
            return False

        output_file = generate_filename(obs)
        env = os.environ.copy()
        env['H1_OUTPUT_FILE'] = output_file
        # The fixed instrument (issue #27): the tuning is not the entry's to
        # choose. Whatever an old entry still carries in center_freq_mhz,
        # bandwidth_mhz, channels or gain_db is ignored.
        #
        # One deliberate exception, `gain_db_override` (issue #35): a
        # linearity test needs the same source recorded at two receiver
        # gains without touching the instrument everything else is
        # calibrated for. The file records the gain it was made with, so the
        # bandpass and gain calibrations refuse it and it is reduced in
        # counts - which is what a beam-width comparison needs, and all it
        # is good for. Logged as a warning so it cannot pass for a normal run.
        env['H1_INSTRUMENT'] = json.dumps(instrument_for(obs))
        env['H1_INTEGRATION_TIME'] = str(obs.get('integration_time_s', 3.0))
        # A pulsar entry records the fast filterbank (b210_h1_receiver
        # PulsarRecorder) rather than spectra; the fold needs the catalogue
        # numbers, which travel in the file so it never depends on the
        # catalogue of the day it is reduced.
        pulsar_meta = {}
        if obs.get('coord_system') == 'pulsar':
            import pulsar_fold
            psr = pulsar_fold.lookup(obs.get('object_name') or pulsar_fold.PULSAR_NAME)
            if psr is None:
                log.error("Pulsar mode folds B0329+54 only, not '%s'", obs.get('object_name', ''))
                return False
            env['H1_MODE'] = 'pulsar'
            for key, var in (('pulsar_sample_rate_hz', 'H1_PULSAR_RATE'), ('pulsar_lo_hz', 'H1_PULSAR_LO')):
                val = get_config_value(key)
                if val not in (None, ''):
                    env[var] = str(float(val))
            pulsar_meta = {'pulsar_name': psr['name'], 'pulsar_period_s': psr['period_s'],
                           'pulsar_pdot': psr['pdot'], 'pulsar_pepoch_mjd': psr['pepoch_mjd'],
                           'pulsar_dm': psr['dm'], 'pulsar_ra_deg': psr['ra_deg'],
                           'pulsar_dec_deg': psr['dec_deg'], 'pulsar_s1400_mjy': psr['s1400_mjy']}
        env['H1_OBS_METADATA'] = json.dumps({
            'obs_name': obs.get('name', ''),
            # So the recordings list can file a Sun monitor run apart from a
            # booked Sun observation without trusting the name.
            'sun_monitor': bool(obs.get('sun_monitor')),
            # A pulsar monitor run, and the night it belongs to: the date its
            # window opened. A night interrupted by a booking comes in pieces,
            # and this is what puts them back together.
            'pulsar_monitor': bool(obs.get('pulsar_monitor')),
            'pulsar_session': obs.get('pulsar_session', ''),
            # An H I pointing session: the coordinates below are only its
            # first field; the fields and when each was taken are in
            # data/hi_pointing/<recording>.steps.json.
            'hi_pointing': bool(obs.get('hi_pointing')),
            # Free text from the schedule form. Lands as the `comment`
            # attribute - the receiver skips empty strings, so a recording
            # without one simply has no such attribute.
            'comment': obs.get('comment', ''),
            'coord_system': obs.get('coord_system', ''),
            # The same word the filename carries, so a renamed file still says
            # whether the mount was tracking. The name is a handle; this is the
            # record.
            'observation_mode': observation_files.observation_mode(obs),
            'object_name': obs.get('object_name', ''),
            'coord1_deg': obs.get('coord1_deg', 0),
            'coord1_min': obs.get('coord1_min', 0),
            'coord1_sec': obs.get('coord1_sec', 0.0),
            'coord2_deg': obs.get('coord2_deg', 0),
            'coord2_min': obs.get('coord2_min', 0),
            'coord2_sec': obs.get('coord2_sec', 0.0),
            'duration_minutes': obs.get('duration_minutes', 30),
            'start_date': obs.get('start_date', ''),
            'start_time': obs.get('start_time', ''),
            'tle_text': obs.get('tle_text', ''),
            'drift_frame': obs.get('drift_frame', ''),
            'drift_window_min': obs.get('drift_window_min', 0),
            'drift_beam_time': obs.get('drift_beam_time', ''),
            'drift_alt': obs.get('drift_alt', ''),
            'drift_az': obs.get('drift_az', ''),
            # The grid point the mount was parked on, when the source crosses
            # it, and by how much it misses beam centre - the crossing time
            # the plot marks and the fit should use, rather than the slot's
            # mid-point. Absent when the controller's model could not be
            # read at the start.
            # The pointing model in force, so the drive position the mount
            # was commanded to can be reconstructed afterwards - which is
            # what the tracking-scallop correction needs (scallop.py). The
            # model is refitted every few weeks, so a file that does not
            # carry its own is reduced against a later one and says so.
            'pointing_terms': _pointing_terms_json(),
            'drift_drive_alt': obs.get('drift_drive_alt', ''),
            'drift_drive_az': obs.get('drift_drive_az', ''),
            'drift_crossing_time': obs.get('drift_crossing_time', ''),
            'drift_crossing_offset_deg': obs.get('drift_crossing_offset_deg', ''),
            # Whether the mount was homed just before this recording. The
            # homing_count_error_* attributes are the RAW first-approach
            # counters (switch-detection offset plus drift; the old name is
            # kept so older readers still find them); homing_drift_* is the
            # drift alone, their departure from the normal range, 0 within
            # it (2026-10-02). Empty unless the entry asked for a homing.
            'homed_first': bool(obs.get('home_first', False)),
            'homing_count_error_alt_deg':
                (obs.get('homing_counters') or {}).get('first', {}).get('alt', ''),
            'homing_count_error_az_deg':
                (obs.get('homing_counters') or {}).get('first', {}).get('az', ''),
            # Empty when the homing started from an unknown position: its
            # counters are then where the counter began, not drift.
            'homing_drift_alt_deg': ('' if (obs.get('homing_counters') or {}).get('from_unknown') else
                homing_drift((obs.get('homing_counters') or {}).get('first', {})).get('alt', '')),
            'homing_drift_az_deg': ('' if (obs.get('homing_counters') or {}).get('from_unknown') else
                homing_drift((obs.get('homing_counters') or {}).get('first', {})).get('az', '')),
            # Which azimuth zero the homing took ('cut_edge' or 'fallback', the
            # latter ~0.37 deg of sky from the normal one - homing_az_zero),
            # and how many homings it took to get it.
            'homing_az_zero': (obs.get('homing_counters') or {}).get('az_zero') or '',
            'homing_attempts': (obs.get('homing_counters') or {}).get('homing_attempts', ''),
            **pulsar_meta,
            # The frequency reference's own account of itself at the start:
            # locked or in holdover, alarms, its 10 MHz and PPS estimates.
            # 'absent' when no Thunderbolt is being read - see thunderbolt.py.
            **thunderbolt.recording_attrs(_thunderbolt),
        })

        python_exe = receiver_python_path()
        if not os.path.exists(python_exe):
            log.error("Receiver Python not found: %s", python_exe)
            return False
        env = receiver_process_env(env, python_exe)
        cmd = [
            python_exe,
            RECEIVER_SCRIPT,
            # No GUI, and no Qt imported at all: an observation must not depend
            # on a display or on a desktop session, because the host is worked
            # over ssh and an unattended run at 03:00 has neither. The manual
            # receiver boot (/api/receiver/start) keeps the window - that is
            # what it is for.
            '--headless',
            '--sdr', observation_sdr(obs),
        ]

        # Give the receiver its own log file rather than letting it inherit the
        # scheduler's stdout. Inherited, its output lands wherever the
        # scheduler was launched from - which on 2026-08-23 meant a Qt
        # "could not connect to display" failure went to a file nobody opens,
        # while scheduler.log and the Log tab showed a clean start and no hint
        # that the receiver had died a second later.
        receiver_log_path = os.path.splitext(output_file)[0] + '.receiver.log'
        try:
            receiver_log = open(receiver_log_path, 'ab', buffering=0)
        except OSError as exc:
            log.warning("Cannot write the receiver log %s (%s); its output "
                        "will be lost", receiver_log_path, exc)
            receiver_log = None

        with process_lock:
            if start_abort.is_set():
                log.info("Observation start aborted")
                if receiver_log is not None:
                    receiver_log.close()
                return False
            try:
                current_process = subprocess.Popen(
                    cmd, env=env,
                    stdout=receiver_log or None,
                    stderr=subprocess.STDOUT if receiver_log else None,
                    cwd=os.path.abspath(os.path.join(_SCRIPT_DIR, "..")))
                current_receiver_log = receiver_log_path if receiver_log else None
            except Exception as e:
                log.error("Error starting observation: %s", e)
                if receiver_log is not None:
                    receiver_log.close()
                return False
            finally:
                # The child holds its own descriptor; ours is not needed and
                # would keep the file open across the whole observation.
                if receiver_log is not None:
                    receiver_log.close()
            now = datetime.now()
            duration = duration_override or obs.get('duration_minutes', 30)
            observation_end_time = now + timedelta(minutes=duration)
            current_observation = {
                **obs,
                'output_file': output_file,
                'started_at': now.isoformat(),
                'ends_at': observation_end_time.isoformat()
            }
            log.info("Started: %s (ends at %s)", obs.get('name'), observation_end_time.strftime('%H:%M:%S'))
            if obs.get('hi_pointing'):
                _start_hi_sequencer(output_file, obs.get('hi_pointing_plan') or [])
            # Tracking ownership passes to the running observation
            satellite_tracking_started = False
            return True
    finally:
        if satellite_tracking_started:
            # The start failed or was aborted after tracking began; don't
            # leave the tracking thread slewing the dish indefinitely.
            stop_satellite_tracking()
        with process_lock:
            observation_starting = False
            starting_observation_name = ''
            starting_observation = None


# The observation that most recently finished, so its file can still be found
# after current_observation has been cleared. One slot, in memory: it is a
# convenience for the Observe tab, and the files themselves remain the record.
last_observation: Optional[dict] = None
last_observation_lock = threading.Lock()

# Where the last finished observation is remembered across restarts. The plot
# is drawn on demand from this, so holding it only in memory meant every
# scheduler restart lost the ability to plot the run that had just finished -
# and restarts happen for unrelated reasons, in the middle of an observing
# session. It is a pointer to a file that is already on disk, so persisting it
# costs nothing and keeps the Observe tab useful across one.
LAST_OBSERVATION_FILE = os.path.join(_SCRIPT_DIR, 'last_observation.json')


def _save_last_observation(info: dict):
    try:
        with open(LAST_OBSERVATION_FILE, 'w') as f:
            json.dump(info, f, indent=2)
    except OSError as exc:
        log.warning("Could not remember the last observation: %s", exc)


_last_observation_gone_logged = set()


def _load_last_observation():
    """Recover the pointer, if the file it names is still there, and return
    it (None if not). The pilot status polls this every few seconds, so a
    missing file is reported once, not on every poll (2026-10-27: a deleted
    recording put the line in the log every 2 s)."""
    global last_observation
    try:
        with open(LAST_OBSERVATION_FILE) as f:
            info = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(info, dict) or not info.get('output_file'):
        return None
    if not os.path.exists(info['output_file']):
        if info['output_file'] not in _last_observation_gone_logged:
            _last_observation_gone_logged.add(info['output_file'])
            log.info("The last observation's file has gone: %s", info['output_file'])
        return None
    with last_observation_lock:
        recovered = last_observation is None or last_observation.get('output_file') != info['output_file']
        last_observation = info
    if recovered:
        log.info("Last observation recovered: %s", info.get('name') or info['output_file'])
    return info


# Where the running receiver's output is going, so its last words can be put
# into the operational record when it dies.
current_receiver_log: Optional[str] = None
_RECEIVER_LOG_TAIL_LINES = 12


def _log_receiver_output():
    """Copy the tail of the receiver's own log into scheduler.log.

    Only on an unexpected exit. The receiver is chatty in normal running and
    the whole point of giving it a file of its own was to keep that out of the
    operational record; what belongs there is why it stopped.
    """
    path = current_receiver_log
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, 'r', errors='replace') as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        log.warning("Could not read the receiver log %s: %s", path, exc)
        return
    tail = [ln for ln in lines if ln.strip()][-_RECEIVER_LOG_TAIL_LINES:]
    if not tail:
        log.error("The receiver wrote nothing to %s before exiting", path)
        return
    log.error("Last words from the receiver (%s):", path)
    for line in tail:
        log.error("    %s", line)


def _record_finished_observation(obs: Optional[dict]):
    """Remember where a finished observation put its data, and what shape it is."""
    global last_observation
    if not obs or not obs.get('output_file'):
        return
    # Calibration days and horizon scans write their own products and have no
    # spectra to plot; they end through their own paths anyway.
    if obs.get('coord_system') in ('calibration', 'horizon'):
        return
    drift = obs.get('coord_system') == 'drift'
    duration = obs.get('duration_minutes', 30)
    with last_observation_lock:
        last_observation = {
            'name': obs.get('name', ''),
            'output_file': obs['output_file'],
            'coord_system': obs.get('coord_system', ''),
            # Carried so a finished solar track can still be identified and its
            # flux re-derived: the live plot stays up after the run ends, and
            # needs both what it was pointed at and what it was tuned to.
            # Absent from anything recorded before 2026-08-25, which simply
            # reads as "not a solar track".
            'object_name': obs.get('object_name', ''),
            'center_freq_mhz': obs.get('center_freq_mhz'),
            'bandwidth_mhz': obs.get('bandwidth_mhz'),
            'channels': obs.get('channels'),
            'gain_db': obs.get('gain_db'),
            'mode': plot_mode_for(obs, 'drift' if drift else 'track'),
            # The scan is laid out so the source crosses beam centre at the
            # mid-point; the plot marks it there.
            'transit_minutes': (duration / 2.0) if drift else None,
            'drift_crossing_time': obs.get('drift_crossing_time', ''),
            'drift_crossing_offset_deg': obs.get('drift_crossing_offset_deg', ''),
            'started_at': obs.get('started_at'),
            # The end that was *planned*, kept alongside the one that happened.
            # A drift plot's time axis is the observation's window, and it must
            # not shrink to the data the moment the run finishes: a scan that
            # was stopped early should go on showing the stretch it never
            # reached, or the plot quietly redraws itself as a complete one.
            'ends_at': obs.get('ends_at'),
            'ended_at': datetime.now().isoformat(timespec='seconds'),
        }
        _save_last_observation(last_observation)
    # A receiver that died before opening its file leaves nothing behind, and
    # saying otherwise sends whoever reads this looking for a file that was
    # never written.
    if os.path.exists(obs['output_file']):
        log.info("Observation data left in %s", obs['output_file'])
    else:
        log.warning("No data file was written: %s does not exist",
                    obs['output_file'])


def srt_halt_mount() -> bool:
    """Stop both drives where they are and drop the tracking target.

    The controller's /stop/all: it clears the target, so tracking does not
    resume, and sends the Due STOP, which halts a slew mid-way. A STOP during
    a homing aborts it into FAULT_HOMING_ABORTED - the position is then
    unknown until the mount is reset and re-homed, which is the honest state.
    """
    if not SRT_CONTROLLER_URL:
        return True
    result = srt_api_call("/stop/all")
    ok = bool(result and result.get('ok', False))
    if ok:
        log.info("Mount stopped where it is (tracking cancelled)")
    else:
        log.warning("Could not stop the mount: the controller did not answer /stop/all")
    return ok


def stop_observation(halt: bool = False) -> bool:
    """Stop current observation.

    With `halt` - the operator's Stop button - the mount is stopped where it
    is, slewing or tracking, and the entry's end action (home or stow) is not
    carried out: Stop means stop, not "finish early". Without it - the slot
    ending, a monitor giving way, a booking preempting - the end action runs
    as before.
    """
    global current_process, current_observation, observation_end_time
    global current_receiver_log

    # Abort any in-flight start (pointing/slew wait runs outside the lock);
    # the starter notices within one poll cycle and abandons the launch.
    was_starting = observation_starting
    start_abort.set()

    end_actions = not halt
    # A scan thread drives the mount point by point, so it is told to cancel
    # first, or it could send the next point after the stop. Otherwise the
    # halt goes before anything that can take time (the receiver gets ten
    # seconds to close its file): the dish should stop when the button is
    # pressed.
    if halt and current_observation and \
            current_observation.get('coord_system') in ('calibration', 'horizon'):
        cal_day_cancel.set()
        sun_scan_cancel.set()
        horizon_cancel.set()
    if halt and (current_observation or was_starting):
        srt_halt_mount()

    # Handle calibration observations (thread-based, not subprocess)
    if current_observation and current_observation.get('coord_system') == 'calibration':
        name = current_observation.get('name', '?')
        end_action = current_observation.get('end_action', 'none')
        cal_day_cancel.set()
        sun_scan_cancel.set()
        if SRT_CONTROLLER_URL and end_actions and end_action == 'home':
            srt_go_position("home", 0, 0)
        elif SRT_CONTROLLER_URL and end_actions and end_action == 'stow':
            srt_go_position("stow", 90, 180)
        log.info("Stopped calibration: %s", name)
        with process_lock:            # the scheduler thread reads this pair under the lock (S6)
            current_observation = None
            observation_end_time = None
        return True

    # Horizon scan: same shape as the calibration branch above. A partial
    # profile is never saved, so stopping simply abandons the run.
    if current_observation and current_observation.get('coord_system') == 'horizon':
        name = current_observation.get('name', '?')
        end_action = current_observation.get('end_action', 'none')
        horizon_cancel.set()
        if SRT_CONTROLLER_URL and end_actions and end_action == 'home':
            srt_go_position("home", 0, 0)
        elif SRT_CONTROLLER_URL and end_actions and end_action == 'stow':
            srt_go_position("stow", 90, 180)
        log.info("Stopped horizon scan: %s", name)
        with process_lock:            # the scheduler thread reads this pair under the lock (S6)
            current_observation = None
            observation_end_time = None
        return True

    with process_lock:
        if current_process is None:
            return was_starting

        name = current_observation.get('name', '?') if current_observation else '?'

        if sys.platform == 'win32':
            current_process.terminate()
        else:
            current_process.send_signal(signal.SIGTERM)

        try:
            current_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            current_process.kill()
            current_process.wait()

        # Stop satellite tracking if active
        stop_satellite_tracking()

        # This booking's slot is finished with, however the run ended -
        # duration complete or stopped by hand. Without this a slot that was
        # still due restarted the run within ten seconds of a stop (issue
        # #25, twice on 2026-08-26), and a run started from the simulator
        # could not be listed in the schedule at all.
        key = _slot_key(current_observation)
        if key:
            finished_slots.add(key)

        # Return telescope to home/stow if requested (not on the Stop button)
        if SRT_CONTROLLER_URL and current_observation and end_actions:
            end_action = current_observation.get('end_action', 'none')
            if end_action == 'home':
                srt_go_position("home", 0, 0)
            elif end_action == 'stow':
                srt_go_position("stow", 90, 180)

        log.info("Stopped: %s", name)
        _record_finished_observation(current_observation)
        if current_observation and current_observation.get('beam_scan') \
                and current_observation.get('output_file'):
            # The drift scan that measures the beam reduces itself when it
            # ends; the result is adopted only if it meets beam_scan's bar.
            threading.Thread(target=_analyse_beam_scan,
                             args=(current_observation['output_file'],), daemon=True).start()
        if current_observation and current_observation.get('hi_pointing') \
                and current_observation.get('output_file'):
            # An H I pointing session reduces itself when it ends: a record
            # per field and the leave-one-out check, never adopted on its own.
            threading.Thread(target=update_hi_pointing,
                             args=(current_observation['output_file'],), daemon=True).start()
        if current_observation and current_observation.get('coord_system') == 'pulsar' \
                and current_observation.get('output_file'):
            # Every pulsar run adds its TOAs to the .tim when it ends, rather
            # than waiting for somebody to plot it.
            threading.Thread(target=update_pulsar_timing,
                             args=(current_observation['output_file'],), daemon=True).start()
        if current_observation and live_plot_kind(current_observation) == 'solar' \
                and current_observation.get('output_file'):
            # Every Sun track, monitor or booked, rewrites its day's solar
            # flux products (data/solar_flux/), so the folder is never behind.
            threading.Thread(target=update_solar_flux_export,
                             args=(current_observation['output_file'],), daemon=True).start()
        current_process = None
        current_observation = None
        current_receiver_log = None
        observation_end_time = None
        return True


def _start_calibration_observation(obs: dict, duration_override: int = None) -> bool:
    """Start a calibration day as a scheduled observation.

    Uses the calibration day thread but tracks it as a running observation
    so the scheduler knows it's active.
    """
    global current_observation, observation_end_time, cal_day_thread

    if cal_day_state["running"]:
        log.warning("Calibration day already running")
        return False

    with process_lock:
        if current_process is not None and current_process.poll() is None:
            log.warning("Receiver busy — cannot start calibration")
            return False

    # Calibration owns the SDR for the entire run, just like a normal scheduled
    # observation. Stop a receiver launched manually from the website first.
    stop_booted_receiver()

    duration = duration_override or obs.get('duration_minutes', 480)
    now = datetime.now()
    with process_lock:                # set the pair the scheduler thread reads locked (S6)
        observation_end_time = now + timedelta(minutes=duration)
        current_observation = {
            **obs,
            'started_at': now.isoformat(),
            'ends_at': observation_end_time.isoformat(),
        }

    raw_params = {
        "n": obs.get("cal_grid_n", 5),
        "grid_spacing_deg": obs.get("cal_spacing_deg", 1.5),
        "integration_time_s": obs.get("integration_time_s", 3.0),
        # an entry's own band if it has one, else the Configuration tab's
        "center_freq_mhz": obs.get("center_freq_mhz") or power_meter_band()[0],
        "bandwidth_mhz": obs.get("bandwidth_mhz") or power_meter_band()[1],
        "gain_db": obs.get("gain_db", 20),
        "sdr_type": obs.get("sdr_type", "b210"),
        # Starting guess for the raster's Gaussian fit, and the width the
        # demo Sun is drawn with: the measured beam, not a placeholder.
        "beam_fwhm_deg": beam_fwhm_deg(),
        "interval_minutes": obs.get("cal_interval_min", 30),
        "start_fresh": obs.get("cal_start_fresh", False),
        # The entry's own tickbox, as for every other booking. Unticked, the
        # rasters are driven whatever the measured horizon says - a check in a
        # gap the profile is too coarse to see (az 190-194 in the southern
        # trees, Sun alt 19, clean on 2026-10-31).
        "respect_local_horizon": obs.get("respect_local_horizon", True),
        # False keeps the scans for review instead of adding them to the
        # pointing data (a check of the model in force, not a calibration).
        "save": obs.get("cal_save", True),
    }
    try:
        params = _validate_sun_scan_params(raw_params, include_interval=True)
    except ValueError as exc:
        log.error("Invalid scheduled calibration parameters: %s", exc)
        with process_lock:
            current_observation = None
            observation_end_time = None
        return False
    params["scheduled"] = True

    cal_day_cancel.clear()
    cal_day_thread = threading.Thread(target=_run_calibration_day, args=(params,),
                                      daemon=True)
    cal_day_thread.start()

    log.info("Started calibration day: %s (ends at %s)",
             obs.get('name'), observation_end_time.strftime('%H:%M:%S'))
    return True


def _start_horizon_observation(obs: dict, duration_override: int = None) -> bool:
    """Start a horizon scan as a scheduled observation.

    The horizon is a twice-a-year measurement - after the trees are pruned, or
    once a season has changed what they block - and it wants a dark, dry, calm
    night rather than whoever happens to be awake. So it is schedulable on the
    same terms as the calibration day: a thread that owns the SDR and the mount,
    tracked as the running observation so the scheduler neither starts a second
    one nor restarts this one when it finishes.
    """
    global current_observation, observation_end_time, horizon_thread

    if horizon_state["running"]:
        log.warning("Horizon scan already running")
        return False

    with process_lock:
        if current_process is not None and current_process.poll() is None:
            log.warning("Receiver busy - cannot start the horizon scan")
            return False

    stop_booted_receiver()

    duration = duration_override or obs.get('duration_minutes', 180)
    now = datetime.now()
    with process_lock:                # set the pair the scheduler thread reads locked (S6)
        observation_end_time = now + timedelta(minutes=duration)
        current_observation = {
            **obs,
            'started_at': now.isoformat(),
            'ends_at': observation_end_time.isoformat(),
        }

    params = {
        "az_start": float(obs.get("horizon_az_start", 5.0)),
        "az_end": float(obs.get("horizon_az_end", 350.0)),
        "az_step": float(obs.get("horizon_az_step", 5.0)),
        "alt_step": float(obs.get("horizon_alt_step", 5.0)),
        "alt_start": float(obs.get("horizon_alt_start", 5.0)),
        "alt_max": float(obs.get("horizon_alt_max", 60.0)),
        "settle_s": float(obs.get("horizon_settle_s", 2.0)),
        "integration_time_s": float(obs.get("horizon_integration_s", 2.0)),
        # an entry's own band if it has one (a deliberate setting: narrower
        # costs nothing here), else the Configuration tab's
        "center_freq_mhz": float(obs.get("center_freq_mhz") or power_meter_band()[0]),
        "bandwidth_mhz": float(obs.get("bandwidth_mhz") or power_meter_band()[1]),
        "gain_db": float(obs.get("gain_db", 30)),
        "sdr_type": obs.get("sdr_type", "b210"),
    }

    horizon_cancel.clear()
    horizon_thread = threading.Thread(target=_run_horizon_scan, args=(params,),
                                      daemon=True)
    horizon_thread.start()

    log.info("Started horizon scan: %s (ends at %s)",
             obs.get('name'), observation_end_time.strftime('%H:%M:%S'))
    return True


# Consecutive failed or short-lived starts per schedule slot, keyed by
# (name, start_date, start_time). Only the scheduler thread touches this,
# so no lock is needed; manual starts through the API are never blocked.
MAX_START_FAILURES = 3
_failed_starts = {}


def _slot_key(obs: dict) -> tuple:
    return (obs.get('name', ''), obs.get('start_date', ''),
            obs.get('start_time', ''))


def _too_many_start_failures(obs: dict) -> bool:
    return _failed_starts.get(_slot_key(obs), 0) >= MAX_START_FAILURES


def _record_start_failure(obs: dict, reason: str):
    if len(_failed_starts) > 200:  # prune slots from past days
        _failed_starts.clear()
    key = _slot_key(obs)
    count = _failed_starts.get(key, 0) + 1
    _failed_starts[key] = count
    if count >= MAX_START_FAILURES:
        log.error("Giving up on '%s' for this slot after %d failed starts "
                  "(%s); fix the fault, then use Run Now to retry",
                  obs.get('name'), count, reason)
    else:
        log.warning("Start of '%s' failed (%s) - attempt %d/%d",
                    obs.get('name'), reason, count, MAX_START_FAILURES)


# Slots whose run has ended - completed or stopped - and must not be started
# again by the scheduler thread while the slot is still nominally due. Keyed
# by the booking's identity; pruned to the schedule whenever it changes.
finished_slots = set()


def _slot_key(obs):
    """(start_date, start_time, name) for a booking, or None for a run that
    carries no slot (Start Now from the Observe tab)."""
    if not obs or not obs.get('start_date') or not obs.get('start_time'):
        return None
    return (str(obs.get('start_date')), str(obs.get('start_time')), str(obs.get('name', '')))


def _same_booking(running, due, running_name=''):
    """Is the observation running the very booking that is due?

    By identity, not by name. Two bookings can share a name - the simulator
    names entries by target, so a scan started now and one due later are both
    "Drift scan l=184.6 b=-5.8" - and a name match here meant the second was
    taken to be already running and never started. Where both sides carry a
    start date and time they must agree; a run without them (Start Now from
    the Observe tab records none) can only be matched by name.
    """
    name = (running or {}).get('name', running_name)
    if name != due.get('name', ''):
        return False
    for key in ('start_date', 'start_time'):
        a, b = (running or {}).get(key), due.get(key)
        if a and b and a != b:
            return False
    return True


def retire_expired_entries(schedule: list, now: datetime) -> list:
    """Untick every dated entry whose slot has ended. Returns their names.

    A booking is for one slot; once the slot is over, its tick means
    nothing except that a later edit of the same entry could run it again
    by surprise, and a list of ticked past entries reads as a list of things
    still to come. So the scheduler unticks them itself (2026-09-14, at the
    operator's request), which is also how a finished run shows on the page.

    Only dated entries: an entry with a time and no date runs at that time
    every day and never expires. Judged by the slot's end, not by whether
    the run happened - a slot missed because the scheduler was down is over
    just the same. Mutates in place; the caller saves.
    """
    retired = []
    for obs in schedule:
        if not obs.get('enabled', True):
            continue
        if not obs.get('start_date') or not obs.get('start_time'):
            continue
        try:
            start = datetime.strptime(f"{obs['start_date']} {obs['start_time']}", '%Y-%m-%d %H:%M')
        except (TypeError, ValueError):
            continue
        end = start + timedelta(minutes=float(obs.get('duration_minutes', 30) or 0))
        if end <= now:
            obs['enabled'] = False
            retired.append(obs.get('name', ''))
    return retired


# =============================================================================
# Sun monitor (issue #44)
# =============================================================================
#
# A standing order rather than bookings: whenever nothing else wants the
# telescope and the Sun is clear of the measured horizon, track it. The result
# is a daily 1415 MHz flux series to set beside RSTN, and every day of it checks
# bandpass, gain, T_sys, beam and the antenna theorem against an outside
# standard. A year of it is ~16 GB.
#
# It is the lowest claimant of all. It never runs into a booking - its window
# ends before the next one starts - and anything started by hand stops it and
# keeps it off for SUN_MONITOR_HOLDOFF_MINUTES, because an operator who has just
# moved the dish or started a scan does not want it slewed back to the Sun five
# seconds later. It is an ordinary tracked observation (`coord_system:
# "object"`), so the files, the live plot and the reduction are those of any
# solar track; only `obs_name` says where it came from.
#
# Limitation: the scheduler cannot see a move made from the controller's own web
# page, so a goto there during a monitor run is followed by the mount while the
# recording goes on calling itself the Sun.
SUN_MONITOR_NAME = "Sun monitor"
SUN_MONITOR_MIN_MINUTES = 15       # a shorter clear stretch is not worth the slew
SUN_MONITOR_MAX_MINUTES = 12 * 60  # one run cannot outlast a summer day's clear sky
SUN_MONITOR_GUARD_MINUTES = 2      # the slew comes out of the window, and a margin
SUN_MONITOR_HOLDOFF_MINUTES = 30   # after anyone uses the telescope by hand
SUN_MONITOR_RETRY_MINUTES = 10     # after a start that failed or died early
SUN_MONITOR_COMMENT = "Sun monitor: the Sun tracked while the telescope is free."

sun_monitor_lock = threading.Lock()
sun_monitor_state = {"holdoff_until": None, "holdoff_reason": "", "waiting": ""}


def _sun_clear_minutes(now: datetime, profile, max_minutes: int, min_alt: float) -> int:
    """Whole minutes from `now` for which the Sun stays clear; 0 if it is not now.

    The same test the booking trim applies (`horizon_visible_window`): the full
    beam above the measured floor, since trees are a source, not a screen. With
    no profile measured only `min_alt` applies - nothing is invented.
    """
    if not EPHEM_AVAILABLE:
        return 0
    return _body_clear_minutes(now, ephem.Sun(), profile, max_minutes, min_alt)


def _body_clear_minutes(now: datetime, body, profile, max_minutes: int, min_alt: float) -> int:
    """_sun_clear_minutes for any ephem body."""
    if not EPHEM_AVAILABLE:
        return 0
    import horizon_store
    floors = bool(profile) and bool(horizon_store.profile_floors(profile))
    margin = horizon_store.beam_margin_deg()
    observer = _get_observer()
    sun = body
    for m in range(int(max_minutes) + 1):
        observer.date = _local_to_ephem_utc(now + timedelta(minutes=m))
        sun.compute(observer)
        alt, az = math.degrees(sun.alt), math.degrees(sun.az)
        floor = float(min_alt)
        if floors:
            floor = max(floor, horizon_store.horizon_floor(profile, az) + margin)
        if alt < floor:
            return m
    return int(max_minutes)


_sun_next_cache: dict = {}


def sun_monitor_next(now: datetime, profile, min_alt: float,
                     horizon_minutes: int = 26 * 60) -> Optional[datetime]:
    """When the Sun next gives a monitor run: `now` if it is clear for at
    least SUN_MONITOR_MIN_MINUTES plus the guard from now, else the first
    later minute that starts such a stretch, within `horizon_minutes`; None if
    none does. What a lower-priority pulsar monitor plans around when the Sun
    has priority (monitor_priority "sun"). Sampled at the minute, cached per
    minute, profile and floor."""
    if not EPHEM_AVAILABLE:
        return None
    key = (now.replace(second=0, microsecond=0), float(min_alt), int(horizon_minutes),
           hash(json.dumps(profile, sort_keys=True, default=str)))
    if key in _sun_next_cache:
        return _sun_next_cache[key]
    import horizon_store
    floors = bool(profile) and bool(horizon_store.profile_floors(profile))
    margin = horizon_store.beam_margin_deg()
    observer = _get_observer()
    sun = ephem.Sun()
    need = SUN_MONITOR_MIN_MINUTES + SUN_MONITOR_GUARD_MINUTES
    t0 = now.replace(second=0, microsecond=0)
    run = 0
    result = None
    for m in range(int(horizon_minutes) + need):
        observer.date = _local_to_ephem_utc(t0 + timedelta(minutes=m))
        sun.compute(observer)
        alt, az = math.degrees(sun.alt), math.degrees(sun.az)
        floor = float(min_alt)
        if floors:
            floor = max(floor, horizon_store.horizon_floor(profile, az) + margin)
        run = run + 1 if alt >= floor else 0
        if run >= need:
            start = m - need + 1
            result = now if start == 0 else t0 + timedelta(minutes=start)
            break
    if len(_sun_next_cache) > 64:
        _sun_next_cache.clear()
    _sun_next_cache[key] = result
    return result


def monitor_priority(cfg) -> str:
    """'pulsar' or 'sun': which monitor wins when both want the telescope."""
    return "sun" if str(cfg.get("monitor_priority", "pulsar")).lower() == "sun" else "pulsar"


def _next_booking_start(schedule, now: datetime) -> Optional[datetime]:
    """The start of the next enabled booking after `now`, or None."""
    best = None
    for obs in schedule:
        if not obs.get('enabled', True):
            continue
        if obs.get('horizon_blocked') and obs.get('respect_local_horizon', True):
            continue                      # start_observation will skip it
        start = _observation_start_datetime(obs)
        if start is not None and start > now and (best is None or start < best):
            best = start
    return best


def sun_monitor_plan(now: datetime, schedule, profile, min_alt: float,
                     pulsar_from: Optional[datetime] = None):
    """(minutes, reason): how long a monitor run starting now should last.

    Zero minutes, with the reason, when it should not start. Pure apart from
    the ephemeris, so the tests can hand it any sky and any schedule.
    `pulsar_from` is when the pulsar monitor next wants the telescope, which
    ends a Sun run like a booking does.
    """
    limit = SUN_MONITOR_MAX_MINUTES
    if pulsar_from is not None:
        limit = min(limit, int((pulsar_from - now).total_seconds() // 60)
                    - SUN_MONITOR_GUARD_MINUTES)
        if limit < SUN_MONITOR_MIN_MINUTES:
            return 0, "the pulsar monitor's window opens at %s" % pulsar_from.strftime('%H:%M')
    booking = _next_booking_start(schedule, now)
    if booking is not None:
        limit = min(limit, int((booking - now).total_seconds() // 60)
                    - SUN_MONITOR_GUARD_MINUTES)
        if limit < SUN_MONITOR_MIN_MINUTES:
            return 0, "the next booking starts at %s" % booking.strftime('%H:%M')
    clear = _sun_clear_minutes(now, profile, limit + SUN_MONITOR_GUARD_MINUTES, min_alt)
    if clear == 0:
        return 0, "the Sun is behind the horizon"
    minutes = min(limit, clear - SUN_MONITOR_GUARD_MINUTES)
    if minutes < SUN_MONITOR_MIN_MINUTES:
        return 0, "the Sun is clear for only %d min" % clear
    return minutes, ""


def sun_monitor_entry(now: datetime, minutes: int) -> dict:
    """The observation a monitor run is: an ordinary solar track."""
    return {
        'name': SUN_MONITOR_NAME, 'comment': SUN_MONITOR_COMMENT,
        'sun_monitor': True,
        'coord_system': 'object', 'object_name': 'sun',
        'coord1_deg': 0, 'coord1_min': 0, 'coord1_sec': 0.0,
        'coord2_deg': 0, 'coord2_min': 0, 'coord2_sec': 0.0,
        'start_date': now.strftime('%Y-%m-%d'), 'start_time': now.strftime('%H:%M'),
        'duration_minutes': int(minutes),
        # 3 s records: the scallop fit wants them, and the plots bin them down.
        'integration_time_s': 3.0,
        # Wait at the stow between runs rather than left following the Sun
        # down into the trees. Not when it gives way to someone - see
        # sun_monitor_yield.
        'end_action': 'stow', 'sdr_type': 'b210', 'enabled': True,
        # Homed first (issue #47): the count gained a pulse in altitude on
        # 09-23 and twice on 09-24, and in both axes on 09-25, each time
        # across a stow, and the monitor stows after every run. Three
        # minutes a run against a sawtooth over the whole of it.
        'respect_local_horizon': True, 'home_first': True,
    }


def _is_sun_monitor(obs) -> bool:
    return bool(obs) and bool(obs.get('sun_monitor'))


def _is_monitor(obs) -> bool:
    """A standing-order run (Sun or pulsar): gives way to anything by hand."""
    return _is_sun_monitor(obs) or _is_pulsar_monitor(obs)


def monitors_hold(reason: str, minutes: float = SUN_MONITOR_HOLDOFF_MINUTES):
    """Hold both standing orders off: someone is using the telescope."""
    sun_monitor_hold(reason, minutes)
    pulsar_monitor_hold(reason, minutes)


def sun_monitor_hold(reason: str, minutes: float = SUN_MONITOR_HOLDOFF_MINUTES):
    """Keep the monitor from starting for `minutes`."""
    until = datetime.now() + timedelta(minutes=minutes)
    with sun_monitor_lock:
        held = sun_monitor_state["holdoff_until"]
        if held is None or until > held:
            sun_monitor_state["holdoff_until"] = until
            sun_monitor_state["holdoff_reason"] = reason


def sun_monitor_yield(reason: str) -> bool:
    """Someone is using the telescope by hand: hold the monitor off, and stop it
    if it is what holds the hardware. True if it was stopped.

    Called at the top of every manual start path, before its own busy check,
    so the monitor never refuses anything - it is the one claimant that always
    gives way. Takes process_lock, so never call it while holding that.
    The pulsar monitor gives way the same way: a night in pieces combines,
    so an interruption costs only the time it takes.
    """
    monitors_hold(reason)
    with process_lock:
        mine = (_is_monitor(current_observation)
                or (observation_starting and _is_monitor(starting_observation)))
        # Whoever it gives way to is about to command the mount; a stow on
        # the way out would send it to the zenith first, for nothing.
        if mine and _is_monitor(current_observation):
            current_observation['end_action'] = 'none'
    if mine:
        log.info("Monitor run gives way: %s", reason)
        stop_observation()
    return mine


def sun_monitor_status() -> dict:
    cfg = load_config()
    now = datetime.now()
    with sun_monitor_lock:
        held = sun_monitor_state["holdoff_until"]
        reason = sun_monitor_state["holdoff_reason"]
        waiting = sun_monitor_state["waiting"]
    held = held if held is not None and held > now else None
    return {
        'enabled': bool(cfg.get('sun_monitor', False)),
        'holdoff_until': held.isoformat(timespec='seconds') if held else None,
        'holdoff_reason': reason if held else '',
        'waiting': waiting,
    }


def _sun_monitor_tick(now: datetime, schedule):
    """Start a monitor run if nothing else wants the telescope. Scheduler thread only."""
    cfg = load_config()
    if not cfg.get('sun_monitor', False):
        return
    with sun_monitor_lock:
        held = sun_monitor_state["holdoff_until"]
    if held is not None and now < held:
        return
    busy = hardware_in_use()
    if busy:
        return
    import horizon_store
    minutes, why = sun_monitor_plan(now, schedule, horizon_store.load_active(),
                                    float(cfg.get('min_elevation', 10.0)),
                                    pulsar_from=(None if monitor_priority(cfg) == "sun"
                                                 else _pulsar_monitor_next(now, cfg)))
    with sun_monitor_lock:
        changed = sun_monitor_state["waiting"] != why
        sun_monitor_state["waiting"] = why
    if minutes <= 0:
        if changed:
            log.info("Sun monitor waiting: %s", why)
        return
    log.info("Sun monitor: the telescope is idle and the Sun is clear - tracking it for %d min",
             minutes)
    if not start_observation(sun_monitor_entry(now, minutes)):
        log.warning("Sun monitor: the start failed; retrying in %d min",
                    SUN_MONITOR_RETRY_MINUTES)
        sun_monitor_hold("a start failed", SUN_MONITOR_RETRY_MINUTES)


# =============================================================================
# Pulsar monitor
# =============================================================================
#
# A standing order like the Sun monitor, one rank above it: B0329+54 in pulsar
# mode every day for `pulsar_monitor_hours`. It never sets here, but the
# northern obstruction hides it ~6 h a day, and that stretch moves round the
# clock through the year; the window either follows it ('follow': opens as
# the pulsar comes out from behind the measured horizon) or opens at
# `pulsar_monitor_start` ('clock'). With the PPS the folds are on an absolute
# phase, so a window that a booking or a hand-started job interrupts is not
# lost: each run stops short of whatever is booked, the monitor resumes for
# what is left of the window afterwards, and the pieces combine. Every piece
# carries `pulsar_session`, when its window opened, so a window is one
# session however many files it came in and whichever side of midnight they
# fall. Bookings preempt it and anything by hand makes it give way
# (sun_monitor_yield), exactly as for the Sun; over the Sun monitor it wins -
# a Sun run never starts into the window, and one running when the window
# opens is stopped for it.
PULSAR_MONITOR_NAME = "Pulsar monitor"
PULSAR_MONITOR_MIN_MINUTES = 30      # homing and slew cost ~5 min; less is not worth a file
PULSAR_MONITOR_GUARD_MINUTES = 2
PULSAR_MONITOR_RETRY_MINUTES = 10
PULSAR_MONITOR_COMMENT = "Pulsar monitor: B0329+54 in its daily window."

pulsar_monitor_lock = threading.Lock()
pulsar_monitor_state = {"holdoff_until": None, "holdoff_reason": "", "waiting": ""}


def _is_pulsar_monitor(obs) -> bool:
    return bool(obs) and bool(obs.get('pulsar_monitor'))


def pulsar_clock_window(now: datetime, start_hhmm: str, hours: float):
    """(opens, closes, open_now): the window containing `now`, else the next one.

    Windows are named by the day they open, so 20:00 for 16 h is one window
    from 20:00 to 12:00 the next day - never two halves of different days.
    """
    try:
        h, m = (int(x) for x in str(start_hhmm).split(':'))
    except ValueError:
        h, m = 20, 0
    hours = min(max(float(hours), 0.5), 23.5)     # windows must not overlap
    today = now.replace(hour=h % 24, minute=m % 60, second=0, microsecond=0)
    length = timedelta(hours=hours)
    for opens in (today - timedelta(days=1), today):
        if opens <= now < opens + length:
            return opens, opens + length, True
    opens = today if today > now else today + timedelta(days=1)
    return opens, opens + length, False


_follow_cache = {}


def _pulsar_blocked_minutes(t0: datetime, n: int, profile, min_alt: float):
    """Per minute from t0 for n minutes: is B0329+54 hidden (below min_alt, or
    within a full beam of the measured floor - the booking trim's test)?"""
    import horizon_store
    floors = bool(profile) and bool(horizon_store.profile_floors(profile))
    margin = horizon_store.beam_margin_deg()
    observer = _get_observer()
    body = _pulsar_body()
    out = []
    for m in range(n):
        observer.date = _local_to_ephem_utc(t0 + timedelta(minutes=m))
        body.compute(observer)
        alt, az = math.degrees(body.alt), math.degrees(body.az)
        floor = float(min_alt)
        if floors:
            floor = max(floor, horizon_store.horizon_floor(profile, az) + margin)
        out.append(alt < floor)
    return out


def pulsar_follow_window(now: datetime, hours: float, profile, min_alt: float):
    """(opens, closes, open_now) with the window opening when B0329+54 last
    came, or next comes, out from behind the horizon; closing `hours` later or
    when it goes behind again, whichever is first. None if nothing hides it
    (no profile, or a sky with no obstruction there) - then there is no
    emergence to follow and the caller falls back to the clock window.

    The track is sampled a minute at a time from 26 h before `now` to 26 h
    after, which always contains one whole clear stretch and the next
    emergence (the pulsar is hidden ~6 h in every sidereal day).
    """
    if not EPHEM_AVAILABLE:
        return None
    # Keyed by the profile's content (1.5 ms to hash), not its identity:
    # load_active() hands back a fresh object every call.
    key = (now.replace(second=0, microsecond=0), float(hours), float(min_alt),
           hash(json.dumps(profile, sort_keys=True, default=str)))
    if key in _follow_cache:
        return _follow_cache[key]
    t0 = now.replace(second=0, microsecond=0) - timedelta(hours=26)
    n = 52 * 60
    blocked = _pulsar_blocked_minutes(t0, n, profile, min_alt)
    starts = [i for i in range(1, n) if blocked[i - 1] and not blocked[i]]
    ends = [i for i in range(1, n) if not blocked[i - 1] and blocked[i]]
    result = None
    if starts:
        length = timedelta(hours=min(max(float(hours), 0.5), 23.5))
        i_now = 26 * 60
        for s in starts:
            opens = t0 + timedelta(minutes=s)
            end_i = next((e for e in ends if e > s), n)
            closes = min(opens + length, t0 + timedelta(minutes=end_i))
            if s <= i_now and now < closes:
                result = (opens, closes, now >= opens)
                break
            if s > i_now:
                result = (opens, closes, False)
                break
    if len(_follow_cache) > 64:
        _follow_cache.clear()
    _follow_cache[key] = result
    return result


def pulsar_window_for(now: datetime, cfg, profile, min_alt: float):
    """(opens, closes, open_now): the window opens when the pulsar comes out
    from behind the measured horizon and closes `pulsar_monitor_hours` later
    or when it goes behind again, whichever is first. Since 2026-10-02 that is
    the only mode (the Configuration tab's 'clock' choice and its start time
    were removed as confusing); `pulsar_monitor_start` survives only as the
    fallback when nothing hides the pulsar - no profile measured - so there is
    no emergence to follow."""
    hours = cfg.get('pulsar_monitor_hours', 16)
    w = pulsar_follow_window(now, hours, profile, min_alt)
    if w is not None:
        return w
    return pulsar_clock_window(now, cfg.get('pulsar_monitor_start', '20:00'), hours)


def _pulsar_monitor_next(now: datetime, cfg) -> Optional[datetime]:
    """When the pulsar monitor next wants the telescope: now, if its window is
    open; None if it is off."""
    if not cfg.get('pulsar_monitor', False):
        return None
    import horizon_store
    opens, _, open_now = pulsar_window_for(now, cfg, horizon_store.load_active(),
                                           float(cfg.get('min_elevation', 10.0)))
    return now if open_now else opens


def _pulsar_body():
    import pulsar_fold
    p = pulsar_fold.B0329
    body = ephem.FixedBody()
    body._ra = math.radians(p['ra_deg'])
    body._dec = math.radians(p['dec_deg'])
    body._epoch = ephem.J2000
    return body


def pulsar_session_name(opens: datetime) -> str:
    """A window's name: when it opened, to the minute. The date alone is not
    unique - a window that follows the pulsar moves 4 min a day, so once a
    year two open on one calendar date."""
    return opens.strftime('%Y-%m-%dT%H%M')


def pulsar_monitor_plan(now: datetime, schedule, profile, min_alt: float,
                        start_hhmm: str, hours: float, mode: str = "clock",
                        sun_from: Optional[datetime] = None):
    """(minutes, reason, session): how long a run starting now should last,
    and the window (session) it belongs to. Zero minutes, with the reason,
    when it should not start. `sun_from` is when the Sun monitor next wants
    the telescope, given only when the Sun has priority: it ends a pulsar run
    like a booking does."""
    cfg = {'pulsar_monitor_window': mode, 'pulsar_monitor_start': start_hhmm,
           'pulsar_monitor_hours': hours}
    opens, closes, open_now = pulsar_window_for(now, cfg, profile, min_alt)
    if not open_now:
        return 0, "the window opens at %s" % opens.strftime('%d %b %H:%M'), ""
    session = pulsar_session_name(opens)
    limit = int((closes - now).total_seconds() // 60)
    booking = _next_booking_start(schedule, now)
    if booking is not None:
        limit = min(limit, int((booking - now).total_seconds() // 60)
                    - PULSAR_MONITOR_GUARD_MINUTES)
    if sun_from is not None:
        limit = min(limit, int((sun_from - now).total_seconds() // 60)
                    - PULSAR_MONITOR_GUARD_MINUTES)
        if limit < PULSAR_MONITOR_MIN_MINUTES and (booking is None or sun_from <= booking):
            return 0, ("the Sun has priority while it is clear" if sun_from <= now
                       else "the Sun has priority from %s" % sun_from.strftime('%H:%M')), session
    if limit < PULSAR_MONITOR_MIN_MINUTES:
        return 0, ("the next booking starts at %s" % booking.strftime('%H:%M')
                   if booking is not None and booking < closes
                   else "the window closes at %s" % closes.strftime('%H:%M')), session
    if EPHEM_AVAILABLE:
        clear = _body_clear_minutes(now, _pulsar_body(), profile, limit, min_alt)
        if clear == 0:
            return 0, "B0329+54 is behind the horizon", session
        if clear < limit:
            limit = clear - PULSAR_MONITOR_GUARD_MINUTES
        if limit < PULSAR_MONITOR_MIN_MINUTES:
            return 0, "B0329+54 is clear for only %d min" % clear, session
    return limit, "", session


def pulsar_monitor_entry(now: datetime, minutes: int, session: str) -> dict:
    """A pulsar monitor run: an ordinary pulsar-mode entry, tagged with its session."""
    return {
        'name': PULSAR_MONITOR_NAME, 'comment': PULSAR_MONITOR_COMMENT,
        'pulsar_monitor': True, 'pulsar_session': session,
        'coord_system': 'pulsar', 'object_name': 'B0329+54',
        'coord1_deg': 0, 'coord1_min': 0, 'coord1_sec': 0.0,
        'coord2_deg': 0, 'coord2_min': 0, 'coord2_sec': 0.0,
        'start_date': now.strftime('%Y-%m-%d'), 'start_time': now.strftime('%H:%M'),
        'duration_minutes': int(minutes), 'integration_time_s': 3.0,
        # Homed first, as every pointed run after a stow is (issue #47).
        'end_action': 'stow', 'sdr_type': 'b210', 'enabled': True,
        'respect_local_horizon': True, 'home_first': True,
    }


def pulsar_monitor_hold(reason: str, minutes: float = SUN_MONITOR_HOLDOFF_MINUTES):
    until = datetime.now() + timedelta(minutes=minutes)
    with pulsar_monitor_lock:
        held = pulsar_monitor_state["holdoff_until"]
        if held is None or until > held:
            pulsar_monitor_state["holdoff_until"] = until
            pulsar_monitor_state["holdoff_reason"] = reason


def pulsar_monitor_status() -> dict:
    cfg = load_config()
    now = datetime.now()
    with pulsar_monitor_lock:
        held = pulsar_monitor_state["holdoff_until"]
        reason = pulsar_monitor_state["holdoff_reason"]
        waiting = pulsar_monitor_state["waiting"]
    held = held if held is not None and held > now else None
    window = None
    if cfg.get('pulsar_monitor', False):
        try:
            import horizon_store
            opens, closes, open_now = pulsar_window_for(
                now, cfg, horizon_store.load_active(), float(cfg.get('min_elevation', 10.0)))
            window = {'opens': opens.isoformat(timespec='minutes'),
                      'closes': closes.isoformat(timespec='minutes'), 'open': open_now}
        except Exception as exc:                          # noqa: BLE001 - status must answer
            window = {'error': str(exc)}
    return {
        'enabled': bool(cfg.get('pulsar_monitor', False)),
        'mode': cfg.get('pulsar_monitor_window', 'follow'),
        'start': cfg.get('pulsar_monitor_start', '20:00'),
        'hours': cfg.get('pulsar_monitor_hours', 16),
        'priority': monitor_priority(cfg),
        'window': window,
        'holdoff_until': held.isoformat(timespec='seconds') if held else None,
        'holdoff_reason': reason if held else '',
        'waiting': waiting,
    }


def _pulsar_monitor_tick(now: datetime, schedule) -> bool:
    """Start a pulsar monitor run if its window is open and nothing else wants
    the telescope. True if it started one (so the Sun monitor does not try
    the same tick). Scheduler thread only."""
    cfg = load_config()
    if not cfg.get('pulsar_monitor', False):
        return False
    with pulsar_monitor_lock:
        held = pulsar_monitor_state["holdoff_until"]
    if held is not None and now < held:
        return False
    if hardware_in_use():
        return False
    import horizon_store
    minutes, why, session = pulsar_monitor_plan(
        now, schedule, horizon_store.load_active(), float(cfg.get('min_elevation', 10.0)),
        cfg.get('pulsar_monitor_start', '20:00'), cfg.get('pulsar_monitor_hours', 16),
        cfg.get('pulsar_monitor_window', 'follow'),
        sun_from=_sun_monitor_wants(now, cfg))
    with pulsar_monitor_lock:
        changed = pulsar_monitor_state["waiting"] != why
        pulsar_monitor_state["waiting"] = why
    if minutes <= 0:
        if changed:
            log.info("Pulsar monitor waiting: %s", why)
        return False
    log.info("Pulsar monitor: recording B0329+54 for %d min (window of %s)", minutes, session)
    if not start_observation(pulsar_monitor_entry(now, minutes, session)):
        log.warning("Pulsar monitor: the start failed; retrying in %d min",
                    PULSAR_MONITOR_RETRY_MINUTES)
        pulsar_monitor_hold("a start failed", PULSAR_MONITOR_RETRY_MINUTES)
    return True


def _sun_monitor_wants(now: datetime, cfg) -> Optional[datetime]:
    """When the Sun monitor next wants the telescope, if it has priority and
    is on; else None (it then never limits the pulsar)."""
    if monitor_priority(cfg) != "sun" or not cfg.get('sun_monitor', False):
        return None
    with sun_monitor_lock:
        held = sun_monitor_state["holdoff_until"]
    if held is not None and now < held:
        return None
    import horizon_store
    return sun_monitor_next(now, horizon_store.load_active(), float(cfg.get('min_elevation', 10.0)))


def _sun_takes_over_from_pulsar(now: datetime) -> bool:
    """The Sun has priority and is clear while a pulsar monitor run holds the
    telescope (a run started before the setting changed, or one that outran
    its plan): stop it so the Sun tick can start. True if it did."""
    with process_lock:
        pulsar_running = (not observation_starting and current_process is not None
                          and current_process.poll() is None
                          and _is_pulsar_monitor(current_observation))
    if not pulsar_running:
        return False
    if _sun_monitor_wants(now, load_config()) != now:
        return False
    with process_lock:
        if _is_pulsar_monitor(current_observation):
            current_observation['end_action'] = 'none'   # the Sun homes and slews next
    log.info("Pulsar monitor gives way to the Sun monitor, which has priority")
    stop_observation()
    return True


def _pulsar_takes_over_from_sun(now: datetime) -> bool:
    """The pulsar window has opened while a Sun monitor run holds the
    telescope: stop the Sun run so the pulsar tick can start. True if it did."""
    with process_lock:
        sun_running = (not observation_starting and current_process is not None
                       and current_process.poll() is None
                       and _is_sun_monitor(current_observation))
    if not sun_running:
        return False
    cfg = load_config()
    if monitor_priority(cfg) == "sun":
        return False
    if _pulsar_monitor_next(now, cfg) != now:
        return False
    with pulsar_monitor_lock:
        held = pulsar_monitor_state["holdoff_until"]
    if held is not None and now < held:
        return False
    with process_lock:
        if _is_sun_monitor(current_observation):
            current_observation['end_action'] = 'none'   # the pulsar homes and slews next
    log.info("Sun monitor gives way to the pulsar monitor's window")
    stop_observation()
    return True


CONTROLLER_WATCH_S = 60            # how often the scheduler checks the controller
CONTROLLER_LOOP_STALL_MS = 10000   # a loop pass this old means the loop is stuck
_controller_watch = {"last": 0.0, "boot": None, "uptime": None, "stall_logged": False}


def _observation_is_tracked(obs: Optional[dict]) -> bool:
    """A running observation whose mount should be following the sky: the
    tracked coordinate systems and pulsar mode, not a drift scan."""
    if not obs:
        return False
    system = obs.get('coord_system', 'altaz')
    return system == 'pulsar' or system in observation_files.TRACKING_COORD_SYSTEMS - {'satellite'}


# The ELF of the controller firmware last flashed, kept by the flash step
# (docs/HOST_REBUILD.md), so a panic's return addresses can be named.
CONTROLLER_ELF = os.path.join(_SCRIPT_DIR, "data", "controller_firmware", "current.elf")
_ADDR2LINE = os.path.expanduser("~/.platformio/packages/toolchain-xtensa-esp32/bin/xtensa-esp32-elf-addr2line")


def decode_controller_backtrace(addrs, elf=CONTROLLER_ELF, tool=_ADDR2LINE):
    """'<addr> <function> <file:line>' for each address, or the bare
    addresses when the ELF or the tool is missing. The ELF must be the build
    that was running, or the names are wrong."""
    addrs = [str(a) for a in addrs]
    if not addrs:
        return []
    if not (os.path.exists(elf) and os.path.exists(tool)):
        return ["backtrace " + " ".join(addrs) + " (no ELF to decode it against)"]
    try:
        out = subprocess.run([tool, "-pfiaC", "-e", elf] + addrs, capture_output=True,
                             text=True, timeout=20).stdout.strip().splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        return ["backtrace " + " ".join(addrs) + " (addr2line failed: %s)" % exc]
    return out or ["backtrace " + " ".join(addrs)]


def planned_controller_restart(reset_reason: str, previous_boot: dict) -> str:
    """Why a controller restart was one we asked for, or '' if it was not:
    a software reset whose previous boot ended with a completed firmware
    update or a /restart request, and no panic on record."""
    if not previous_boot or previous_boot.get("panic") or "software" not in str(reset_reason):
        return ""
    for ev in reversed((previous_boot.get("events") or [])[-3:]):
        if "OTA update complete" in ev:
            return "firmware update"
        if "Restart requested" in ev:
            return "restart requested"
    return ""


def controller_watchdog():
    """Once a minute: has the controller restarted, is its loop alive, and -
    during a tracked observation - is it still tracking?

    On 2026-09-30 the controller stopped sending targets at 14:09 and rebooted
    at 14:35, and the scheduler went on recording blank sky as a Sun track
    until someone noticed. The controller now keeps a record that survives a
    reset (/diag, esp32_controller_arduino/src/diag.h); this reads it the moment
    a restart is seen, so the reason and the last loop stage land in
    scheduler.log while they are still there, and it re-points a tracked
    observation whose target the controller has lost, from a restart or
    anything else."""
    now = time.time()
    if now - _controller_watch["last"] < CONTROLLER_WATCH_S or not SRT_CONTROLLER_URL:
        return
    _controller_watch["last"] = now
    st = srt_api_call("/status")
    if not st:
        return
    up, boot = st.get("uptime_s"), st.get("boot")
    if up is not None:
        prev_up, prev_boot = _controller_watch["uptime"], _controller_watch["boot"]
        if prev_up is not None and (up < prev_up or (boot is not None and prev_boot is not None and boot != prev_boot)):
            diag = srt_api_call("/diag") or {}
            pb = diag.get("previous_boot") or {}
            why = planned_controller_restart(st.get("reset_reason", ""), pb)
            # A restart we asked for - a flash, a Restart - is the controller
            # doing as told, so the report goes at INFO; a panic, a watchdog
            # reset or anything unexplained stays an ERROR (2026-10-16: the
            # #53 flash had put twenty ERROR lines in the log).
            level = logging.INFO if why else logging.ERROR
            log.log(level, "SRT controller restarted (reset by %s; up %s s)%s", st.get("reset_reason", "?"), up,
                    " - planned: %s" % why if why else "")
            if pb:
                log.log(level, "  previous boot: up %s s, last loop stage '%s', last target sent %s s before, "
                        "longest loop pass %s ms, lowest free heap %s, smallest largest-block %s",
                        pb.get("uptime_s"), pb.get("last_stage"), pb.get("last_target_age_s"),
                        pb.get("max_loop_gap_ms"), pb.get("min_free_heap"), pb.get("min_max_alloc"))
                # the controller's own event times, which are UTC - the log's are local
                for ev in (pb.get("events") or [])[-12:]:
                    log.log(level, "    %s UTC%s", ev[:8], ev[8:])
                pn = pb.get("panic")
                if pn:
                    log.error("  panic: %s (%s, core %s) at %s", pn.get("reason"), pn.get("kind"),
                              pn.get("core"), pn.get("addr"))
                    for line in decode_controller_backtrace(pn.get("backtrace") or []):
                        log.error("    %s", line)
        _controller_watch["uptime"], _controller_watch["boot"] = up, boot
    try:
        controller_events_watch()
    except Exception as exc:                         # noqa: BLE001 - a log copy must not stop the watchdog
        log.debug("Controller events: %s", exc)
    age = st.get("loop_age_ms")
    if age is not None:
        if age > CONTROLLER_LOOP_STALL_MS and not _controller_watch["stall_logged"]:
            log.error("SRT controller loop has not run for %.0f s - it is stuck (the loop watchdog "
                      "restarts it at 30 s)", age / 1000.0)
            _controller_watch["stall_logged"] = True
        elif age <= CONTROLLER_LOOP_STALL_MS:
            _controller_watch["stall_logged"] = False
    with process_lock:
        obs = current_observation
        alive = current_process is not None and current_process.poll() is None
    if not (alive and _observation_is_tracked(obs)):
        return
    if _rehome["running"]:
        return                      # a mid-run homing: tracking is off on purpose
    tr = srt_api_call("/tracking")
    if tr is None or tr.get("enabled"):
        return
    log.error("SRT controller is not tracking '%s' although the observation is running - "
              "re-pointing it", obs.get('name', '?'))
    if not srt_point_telescope(obs):
        log.error("Re-pointing '%s' failed", obs.get('name', '?'))


# A long pulsar run is homed again every PULSAR_REHOME_HOURS. On 2026-12-01
# the altitude counter ran 7 deg from the mount during an 18 h run homed once
# at its start (the pulsar was gone after about three hours; the same on
# 2026-10-26/27), and nothing said so until the next day's homing. A homing
# from the track costs about a minute and a half of an 18 h fold, and its
# first-approach counters are a measurement of the drift every few hours,
# which is also the only way to learn WHEN the counts go.
PULSAR_REHOME_HOURS = 3.0
PULSAR_REHOME_MIN_LEFT_S = 20 * 60      # not when the run is nearly over
_rehome = {"running": False}


def pulsar_rehome_due(obs: Optional[dict], alive: bool, end_time: Optional[datetime],
                      now_unix: Optional[float] = None) -> bool:
    """Is it time to home a running pulsar observation again?"""
    if not (alive and obs and obs.get('coord_system') == 'pulsar' and obs.get('home_first')):
        return False
    if _rehome["running"] or not obs.get('last_homed_unix'):
        return False
    now_unix = time.time() if now_unix is None else now_unix
    if now_unix - float(obs['last_homed_unix']) < PULSAR_REHOME_HOURS * 3600.0:
        return False
    if end_time is not None and (end_time - datetime.now()).total_seconds() < PULSAR_REHOME_MIN_LEFT_S:
        return False
    return True


def _pulsar_rehome(obs: dict):
    """Home, report the counters, and put the mount back on the pulsar. The
    receiver goes on recording throughout: ninety seconds off the source is
    noise in the fold, and stopping it would cost a receiver start and its
    settling. Runs in its own thread, so the scheduler's loop is not held."""
    try:
        log.info("Pulsar run: homing again after %.1f h on the track",
                 (time.time() - float(obs.get('last_homed_unix') or time.time())) / 3600.0)
        report = srt_home_with_report()
        counters = report.get('counters', {})
        first = counters.get('first', {})
        drift = {k: v for k, v in homing_drift(first).items() if v}
        log.log(logging.WARNING if drift else logging.INFO,
                "Pulsar run: mid-run homing %s", describe_homing_first(first))
        try:
            with open(str(obs.get('output_file', '')) + ".rehome.jsonl", "a") as fh:
                fh.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                     "counters": counters, "drift_deg": homing_drift(first)}) + "\n")
        except OSError as exc:
            log.debug("Mid-run homing record not written: %s", exc)
        with process_lock:
            still = (current_observation is obs and current_process is not None
                     and current_process.poll() is None)
        if not still:
            log.info("Pulsar run ended during its homing; not re-pointing")
            return
        if not srt_point_telescope(obs):
            log.error("Pulsar run: re-pointing after the mid-run homing failed")
            return
        srt_wait_for_slew()
        log.info("Pulsar run: back on the pulsar after the mid-run homing")
    except RuntimeError as exc:
        log.error("Pulsar run: mid-run homing failed: %s", exc)
    finally:
        obs['last_homed_unix'] = time.time()
        _rehome["running"] = False


def pulsar_rehome_tick():
    """From the scheduler's loop: start a mid-run homing when one is due."""
    with process_lock:
        obs = current_observation
        alive = current_process is not None and current_process.poll() is None
        end_time = observation_end_time
    if not pulsar_rehome_due(obs, alive, end_time):
        return
    _rehome["running"] = True
    threading.Thread(target=_pulsar_rehome, args=(obs,), daemon=True).start()


def scheduler_thread():
    """Background thread that checks schedule and starts/stops observations."""
    global scheduler_running

    log.info("Background scheduler started")
    # Recover the pointer to the last finished observation, so a restart does
    # not cost the Observe tab its plot.
    _load_last_observation()
    last_schedule_seen = None

    while scheduler_running:
        try:
            now = datetime.now()
            schedule = load_schedule()
            retired = retire_expired_entries(schedule, now)
            if retired:
                log.info("Unticked %d expired booking(s): %s", len(retired), ", ".join(retired))
                save_schedule(schedule)

            # Say what is scheduled when it *changes*, and not otherwise.
            #
            # This used to dump the whole schedule every thirty seconds. The
            # file handler is at DEBUG, so all of it landed in scheduler.log -
            # some 8600 lines a day of the same two disabled calibration days,
            # in a file that rotates at 5 MB. It was not merely noise: it
            # evicted the actual history of what the telescope did, which is
            # what that file is for.
            #
            # A schedule that has not changed carries no information the last
            # line did not. A schedule that *has* changed is worth a permanent
            # record, so this is INFO rather than DEBUG - it is an operational
            # event, not a diagnostic.
            summary = tuple((obs.get('name'), obs.get('start_date', ''),
                             obs.get('start_time', ''), obs.get('enabled', True))
                            for obs in schedule)
            if summary != last_schedule_seen:
                if last_schedule_seen is not None:
                    log.info("Schedule changed: %d observation(s)", len(schedule))
                for name, date, at, enabled in summary:
                    log.info("  - %s: %s %s%s", name,
                             date or now.strftime('%Y-%m-%d'), at,
                             "" if enabled else " (disabled)")
                last_schedule_seen = summary
                # Forget finished slots that are no longer in the schedule -
                # deleted, or edited into a different booking.
                finished_slots.intersection_update(
                    {k for k in (_slot_key(o) for o in schedule) if k})

            # Check if current observation should end
            with process_lock:
                if observation_end_time and now >= observation_end_time:
                    log.info("Duration complete")

            if observation_end_time and now >= observation_end_time:
                stop_observation()

            try:
                controller_watchdog()
            except Exception as exc:                     # noqa: BLE001 - never stop the scheduler for it
                log.debug("Controller watchdog: %s", exc)
            try:
                stow_retry()
                mount_watch()
                pulsar_rehome_tick()
            except Exception as exc:                     # noqa: BLE001 - never stop the scheduler for it
                log.debug("Stow retry / mount watch: %s", exc)

            # A receiver that exits by itself ends the observation, whether or
            # not a schedule slot is still due.
            #
            # There is a branch further down that handles this, but only while
            # due_obs is set, so it never sees a Run Now observation - the kind
            # the Observe tab starts. On 2026-08-23 one of those died on
            # startup (no DISPLAY, so QApplication could not initialise) and
            # nothing reaped it: no stop, no end_action, no record for the
            # Observe tab, and the mount went on tracking a target for an
            # observation that had stopped existing. /api/status reported
            # "not running" over the top of all of it.
            #
            # Read the process under the lock and act outside it, because
            # stop_observation takes the same lock.
            with process_lock:
                proc = current_process
                starting = observation_starting
                dead_obs = dict(current_observation) if current_observation else None
            if proc is not None and not starting:
                returncode = proc.poll()
                if returncode is not None:
                    log.error("Receiver for '%s' exited on its own (return "
                              "code %s) - ending the observation",
                              (dead_obs or {}).get('name', '?'), returncode)
                    _log_receiver_output()
                    # Count it against the slot before clearing the state.
                    # Reaping here means the branch below no longer sees the
                    # dead process, so without this a scheduled observation
                    # whose receiver crashes on startup would be restarted
                    # every 5 s for the rest of its slot, slewing the telescope
                    # each time. _record_start_failure keys on
                    # (name, start_date, start_time), which a Run Now entry
                    # also has - blank date and time - and nothing consults for
                    # it, so counting is harmless there.
                    if dead_obs is not None:
                        _record_start_failure(dead_obs, "receiver exited early")
                        if _is_sun_monitor(dead_obs):
                            sun_monitor_hold("the receiver exited early",
                                             SUN_MONITOR_RETRY_MINUTES)
                        if _is_pulsar_monitor(dead_obs):
                            pulsar_monitor_hold("the receiver exited early",
                                                PULSAR_MONITOR_RETRY_MINUTES)
                    stop_observation()

            # Find which observation should be active right now
            due_obs = None
            due_scheduled = None
            due_remaining = None
            for obs in schedule:
                if not obs.get('enabled', True):
                    continue
                # A slot whose run has already ended is not due again.
                if _slot_key(obs) in finished_slots:
                    continue
                obs_date = obs.get('start_date', '')
                obs_time = obs.get('start_time', '')
                if not obs_time:
                    continue
                if not obs_date:
                    obs_date = now.strftime('%Y-%m-%d')
                try:
                    scheduled = datetime.strptime(f"{obs_date} {obs_time}", '%Y-%m-%d %H:%M')
                except ValueError:
                    continue
                duration_sec = obs.get('duration_minutes', 30) * 60
                end_time = scheduled + timedelta(seconds=duration_sec)
                diff = (now - scheduled).total_seconds()
                remaining_sec = (end_time - now).total_seconds()
                if diff >= 0 and remaining_sec > 60:
                    due_obs = obs
                    due_scheduled = scheduled
                    due_remaining = int(remaining_sec / 60)
                    break

            with process_lock:
                is_running = ((current_process is not None and current_process.poll() is None)
                              or observation_starting)
                if observation_starting:
                    running_name = starting_observation_name
                else:
                    running_name = current_observation.get('name', '') if current_observation else ''
            # Also count calibration day as running
            if not is_running and current_observation and current_observation.get('coord_system') == 'calibration':
                # A naturally completed/failed calibration remains owned by its
                # scheduled slot so the scheduler does not restart it repeatedly.
                is_running = cal_day_state["running"] or cal_day_state["finished"]
            # And the horizon scan, for the same reason: it finishes when it has
            # been round the sky, typically well inside its slot, and must not
            # then be started again from the top.
            if not is_running and current_observation and current_observation.get('coord_system') == 'horizon':
                is_running = horizon_state["running"] or bool(horizon_state["profile"])

            if due_obs:
                if is_running and _same_booking(current_observation, due_obs,
                                                running_name):
                    # Already running the correct observation
                    pass
                elif is_running:
                    # Preempt: stop current, start the one that's due
                    log.info("Preempting '%s' for '%s'", running_name, due_obs.get('name'))
                    stop_observation()
                    if not start_observation(due_obs, duration_override=due_remaining):
                        _record_start_failure(due_obs, "failed to start")
                else:
                    # A receiver that exited early has already been counted and
                    # cleaned up by the reaping above, which does it for every
                    # observation rather than only for one whose slot is still
                    # due. The backoff below is what stops a crash-looping
                    # receiver being respawned every 5 s (hammering the
                    # telescope with slews) for the rest of the slot.
                    if not _too_many_start_failures(due_obs):
                        diff = (now - due_scheduled).total_seconds()
                        if diff < 60:
                            log.info("Scheduled start: %s", due_obs.get('name'))
                        else:
                            log.info("Late start: %s (%dmin remaining)", due_obs.get('name'), due_remaining)
                        if not start_observation(due_obs, duration_override=due_remaining):
                            _record_start_failure(due_obs, "failed to start")
            elif not is_running:
                if monitor_priority(load_config()) == "sun":
                    # A Sun run that starts makes the pulsar tick see the
                    # hardware busy, so the order is all that is needed.
                    _sun_monitor_tick(now, schedule)
                    _pulsar_monitor_tick(now, schedule)
                elif not _pulsar_monitor_tick(now, schedule):
                    _sun_monitor_tick(now, schedule)
            else:
                _pulsar_takes_over_from_sun(now)
                _sun_takes_over_from_pulsar(now)

        except Exception as e:
            log.error("Scheduler error: %s", e, exc_info=True)

        time.sleep(5)  # Check every 5 seconds

    log.info("Background scheduler stopped")


# HTML Template
# The operator page lives in web/ as ordinary static files - index.html,
# app.css, app.js - and is served by the `index` and `page_asset` routes below.
#
# It used to be a 3184-line Python string right here, 41% of this file, holding
# 2144 lines of JavaScript. Keeping it in a string meant Python's escapes were
# applied to the JavaScript before the browser ever saw it, which cost two dead
# pages in two days: a stray apostrophe from a \' on 2026-08-24, and a \n
# written into an alert on 2026-08-25 that broke the string across lines. Both
# times every handler on the page died at once while the server went on
# answering in a millisecond.
#
# Editing the page no longer needs the scheduler restarted, either - the files
# are read from disk per request, so a browser refresh is enough.
PAGE_DIR = os.path.join(_SCRIPT_DIR, "web")


# =============================================================================
# Sun Scan Integration
# =============================================================================

def power_meter_band() -> tuple:
    """(centre MHz, bandwidth MHz) for the continuum power meter: the
    Configuration tab's values, or tuning.py's default for any unset or
    implausible one."""
    try:
        c = float(get_config_value("power_meter_center_mhz"))
        c = c if 1000.0 <= c <= 2000.0 else _POWER_METER_CENTER_MHZ
    except (TypeError, ValueError):
        c = _POWER_METER_CENTER_MHZ
    try:
        b = float(get_config_value("power_meter_bandwidth_mhz"))
        b = b if 0.02 <= b <= 8.0 else 2.4
    except (TypeError, ValueError):
        b = 2.4
    return c, b


def _validate_sun_scan_params(raw: dict, include_interval: bool = False) -> dict:
    """Validate and normalise values received from the calibration web forms."""
    if not isinstance(raw, dict):
        raise ValueError("Request body must be a JSON object")

    def number(key, default, minimum, maximum, integer=False):
        value = raw.get(key, default)
        try:
            parsed = int(value) if integer else float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(float(parsed)) or not minimum <= parsed <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
        return parsed

    params = {
        "n": number("n", 5, 3, 15, integer=True),
        "grid_spacing_deg": number("grid_spacing_deg", 1.5, 0.1, 10.0),
        "integration_time_s": number("integration_time_s", 3.0, 0.1, 60.0),
        "center_freq_mhz": number("center_freq_mhz", power_meter_band()[0], 0.001, 100000.0),
        "bandwidth_mhz": number("bandwidth_mhz", power_meter_band()[1], 0.01, 100.0),
        "gain_db": number("gain_db", 20.0, 0.0, 100.0),
        "beam_fwhm_deg": number("beam_fwhm_deg", beam_fwhm_deg(), 0.1, 30.0),
    }
    if params["n"] % 2 == 0:
        raise ValueError("n must be odd so the raster has a centre point")
    sdr_type = str(raw.get("sdr_type", "b210")).strip().lower()
    if sdr_type not in {"b210", "rtlsdr", "demo"}:
        raise ValueError("sdr_type must be b210, rtlsdr, or demo")
    params["sdr_type"] = sdr_type
    params["respect_local_horizon"] = bool(raw.get("respect_local_horizon", True))
    if include_interval:
        params["interval_minutes"] = number(
            "interval_minutes", 30, 5, 120, integer=True)
        # Start a fresh model: archive the stored scans and erase the
        # controller's model before the first raster (a new feed, a re-zeroed
        # encoder). Done by the day itself so nobody has to be at the keyboard
        # at nine to press Clear Data first.
        params["start_fresh"] = bool(raw.get("start_fresh", False))
        params["save"] = bool(raw.get("save", True))
    return params


def clear_pointing_everywhere():
    """Archive the stored Sun scans, empty the store, and erase the model the
    controller holds. Returns (controller_cleared, error).

    The two halves belong together: scans cleared with the model left in the
    controller, or the reverse, is a telescope whose record and behaviour
    disagree. The scans are archived by `sun_scan.clear_pointing_data`, never
    discarded - a superseded feed's geometry is worth keeping.
    """
    from sun_scan import clear_pointing_data
    clear_pointing_data()
    if not SRT_CONTROLLER_URL:
        return None, None
    result = srt_api_call("/pointing/clear")
    ok = bool(result and result.get("ok"))
    return ok, (None if ok else "the controller still holds its pointing model; response: %s" % (result,))

def _sun_scan_progress(idx, total, info):
    """Progress callback for sun_scan — updates global state."""
    sun_scan_state["progress"] = idx + 1
    sun_scan_state["total"] = total
    sun_scan_state["point_info"] = info


def _run_sun_scan(params: dict):
    """Run sun scan in a background thread."""
    global sun_scan_state
    sun_scan_state.update(running=True, progress=0, total=0,
                          point_info=None, result=None, error=None,
                          image_path=None, saved=False)
    try:
        from sun_scan import sun_scan as do_sun_scan

        cfg = load_config()
        data_folder = get_config_value("data_output_folder")
        os.makedirs(data_folder, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        image_path = os.path.join(data_folder, f"sun_scan_{timestamp}.png")

        controller_url = None
        if params.get("sdr_type", "b210") != "demo":
            status = srt_get_status()
            controller_url = _normalize_controller_url(SRT_CONTROLLER_URL)
            if not status or not controller_url:
                tried = ", ".join(_controller_url_candidates()) or "no configured URLs"
                raise RuntimeError(
                    f"Cannot reach the SRT controller for the Sun scan (tried: {tried})")
            if status.get("fault_active"):
                detail = status.get("fault") or status.get("status") or "unknown fault"
                raise RuntimeError(f"SRT controller reports a telescope fault: {detail}")
            log.info("Sun scan using SRT controller at %s", controller_url)
            if params.get("home_before_scan"):
                cal_day_state["phase"] = "homing"
                # With the report: the first-approach counters and the ignored
                # edges go in the log, as for a booking's home_first. The 10-31
                # raster's homing read alt -4.0 and nothing else was kept.
                srt_home_with_report(
                    timeout=int(cfg.get("homing_timeout", 300)),
                    cancel_event=sun_scan_cancel)
                cal_day_state["phase"] = "scanning"

        result = do_sun_scan(
            n=params.get("n", 5),
            grid_spacing_deg=params.get("grid_spacing_deg", 1.5),
            integration_time_s=params.get("integration_time_s", 3.0),
            srt_url=controller_url,
            lat=cfg.get("observer_lat"),
            lon=cfg.get("observer_lon"),
            elevation=cfg.get("observer_elevation", 50),
            sdr_type=params.get("sdr_type", "b210"),
            center_freq=params.get("center_freq_mhz", _POWER_METER_CENTER_MHZ) * 1e6,
            sample_rate=params.get("bandwidth_mhz", 2.4) * 1e6,
            gain=params.get("gain_db", 30.0),
            output_image=image_path,
            slew_timeout=cfg.get("slew_timeout", 300),
            position_tolerance=cfg.get("position_tolerance", 0.5),
            beam_fwhm_deg=params.get("beam_fwhm_deg", beam_fwhm_deg()),
            progress_callback=_sun_scan_progress,
            cancel_event=sun_scan_cancel,
        )

        # Convert numpy array to list for JSON serialisation
        result["power_grid"] = result["power_grid"].tolist()
        sun_scan_state["result"] = result
        sun_scan_state["image_path"] = image_path
        if not result.get("fit", {}).get("success"):
            fit_error = result.get("fit", {}).get("error") or "Gaussian fit quality checks failed"
            sun_scan_state["error"] = f"Sun scan fit rejected: {fit_error}"
            log.error("%s", sun_scan_state["error"])
            return
        log.info("Sun scan complete: dAlt=%+.3f° dAz=%+.3f°",
                 result["alt_error_deg"], result["az_error_deg"])
    except Exception as exc:
        log.error("Sun scan failed: %s", exc)
        sun_scan_state["error"] = str(exc)
    finally:
        sun_scan_state["running"] = False


def _run_horizon_scan(params: dict):
    """Map the obstructed horizon, in a worker thread."""
    from horizon_scan import (generate_horizon_plot, horizon_strip_scan,
                              save_horizon_profile)

    # The azimuth count is known before the first cut finishes, and the first
    # cut is the slowest one - it has no previous answer to start its window
    # from. Leaving total at zero until the first progress callback showed
    # "azimuth 0 of 0" for the first minute or two of a ninety-minute scan.
    az_start = params.get("az_start", 5.0)
    az_end = params.get("az_end", 350.0)
    az_step = params.get("az_step", 5.0)
    expected = max(1, int((az_end - az_start) / az_step) + 1)

    horizon_state.update(running=True, progress=0, total=expected, point_info=None,
                         profile=None, error=None,
                         started_utc=datetime.now(timezone.utc).isoformat())
    horizon_cancel.clear()
    try:
        def progress(idx, total, info):
            horizon_state.update(progress=idx + 1, total=total, point_info=info)

        profile = horizon_strip_scan(
            az_start=az_start,
            az_end=az_end,
            az_step=az_step,
            alt_start=params.get("alt_start", 5.0),
            alt_step=params.get("alt_step", 5.0),
            alt_max=params.get("alt_max", 60.0),
            settle_s=params.get("settle_s", 2.0),
            integration_time_s=params.get("integration_time_s", 2.0),
            home_every_strips=params.get("home_every_strips", 2),
            beam_fwhm_deg=params.get("beam_fwhm_deg", beam_fwhm_deg()),
            sdr_type=params.get("sdr_type", "b210"),
            center_freq=params.get("center_freq_mhz", _POWER_METER_CENTER_MHZ) * 1e6,
            # Bandwidth is a free choice here rather than a trade-off: at
            # 2.4 MHz and 0.5 s the radiometric precision is 9e-4, and at 1 MHz
            # it is 1.4e-3, against a sky-to-ground step of order 60%. Narrower
            # samples less spectrum either side of the protected 1420 MHz band,
            # so it is the safer choice against terrestrial RFI.
            sample_rate=params.get("bandwidth_mhz", 2.4) * 1e6,
            gain=params.get("gain_db", 30.0),
            srt_url=SRT_CONTROLLER_URL,
            slew_timeout=SRT_SLEW_TIMEOUT,
            position_tolerance=SRT_POSITION_TOLERANCE,
            progress_callback=progress,
            cancel_event=horizon_cancel,
        )
        save_horizon_profile(profile)
        horizon_state["profile"] = profile
        # The partial written after every strip is superseded by the archived
        # profile the moment the scan completes; leaving it behind is what
        # made the data folder read as if every scan had been abandoned.
        try:
            from horizon_scan import _partial_path
            started = datetime.fromisoformat(
                str(profile.get("started_utc", "")).replace("Z", "+00:00"))
            partial = _partial_path(started)
            if os.path.exists(partial):
                os.remove(partial)
        except (ValueError, OSError):
            pass
        data_folder = get_config_value("data_output_folder")
        os.makedirs(data_folder, exist_ok=True)
        try:
            generate_horizon_plot(profile,
                                  os.path.join(data_folder, "horizon_profile.png"))
        except Exception as exc:                      # noqa: BLE001
            log.warning("Could not generate the horizon plot: %s", exc)
        log.info("Horizon scan complete: %d azimuths in %.0f min",
                 profile["n_azimuths"], profile["duration_s"] / 60)
    except Exception as exc:                          # noqa: BLE001
        # A partial profile must never replace a complete one - that file is the
        # observatory's horizon - but throwing the measurements away is worse.
        # An abandoned run on 2026-08-21 would have discarded ninety minutes of
        # perfectly good cuts because the estimator was misbehaving, which is a
        # reason to reprocess them, not to lose them. So partials are kept
        # beside the real profile under their own name.
        partial = getattr(exc, "partial_profile", None)
        if partial and partial.get("entries"):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            path = os.path.join(_SCRIPT_DIR, f"horizon_partial_{stamp}.json")
            try:
                from horizon_scan import save_horizon_profile
                save_horizon_profile(partial, path)
                log.info("Kept %d azimuths from the abandoned scan in %s",
                         len(partial["entries"]), path)
            except Exception as save_exc:             # noqa: BLE001
                log.warning("Could not keep the partial horizon profile: %s", save_exc)
        log.error("Horizon scan failed: %s", exc)
        horizon_state["error"] = str(exc)
    finally:
        horizon_state["running"] = False


def interference_dir():
    """Where interference surveys are kept: data/interference_scans/."""
    return os.path.join(get_config_value("data_output_folder"), "interference_scans")


def _run_interference_scan(params: dict):
    """Survey the band against azimuth, in a worker thread; stow at the end."""
    import interference_scan as isc
    interference_cancel.clear()
    try:
        def progress(done, total, info):
            interference_state.update(progress=done, total=total, point_info=info)

        sdr = str(params.get("sdr_type", "b210"))
        path = isc.interference_scan(
            alt=float(params.get("alt", isc.DEFAULT_ALT)),
            az_start=float(params.get("az_start", isc.DEFAULT_AZ_START)),
            az_end=float(params.get("az_end", isc.DEFAULT_AZ_END)),
            az_step=float(params.get("az_step", isc.DEFAULT_AZ_STEP)),
            dwell_s=float(params.get("dwell_s", isc.DEFAULT_DWELL_S)),
            gain_db=float(params.get("gain_db", isc.DEFAULT_GAIN_DB)),
            sdr_type=sdr,
            srt_url=SRT_CONTROLLER_URL,
            home_first=bool(params.get("home_first", True)),
            out_dir=interference_dir(),
            slew_timeout=SRT_SLEW_TIMEOUT,
            position_tolerance=SRT_POSITION_TOLERANCE,
            progress_callback=progress,
            cancel_event=interference_cancel,
        )
        if path:
            interference_state["last_name"] = os.path.basename(path)[:-4]
        log.info("Interference survey finished: %s", path)
    except Exception as exc:                          # noqa: BLE001
        log.error("Interference survey failed: %s", exc)
        interference_state["error"] = str(exc)
    finally:
        interference_state["running"] = False
        # Stopped by a booking, it leaves the mount to the booking; otherwise
        # park, so the dish does not sit staring at the horizon.
        if (params.get("stow_after", True) and params.get("sdr_type") != "demo"
                and SRT_CONTROLLER_URL and not observation_starting):
            srt_go_position("stow", 90, 180)


def _horizon_clear_eta(lat, lon, elev, n, spacing, sectors,
                       step_min=2, max_min=360):
    """Predict when the Sun's raster next clears the measured horizon.

    Steps the Sun forward from now and returns the first *local* datetime at
    which every raster point is clear, or None if it does not clear within
    max_min (e.g. the Sun sets before rising above the obstruction). Advisory
    only - the scan itself re-checks the live position, so a stale prediction
    costs nothing.
    """
    from sun_scan import get_sun_altaz, raster_obstruction
    if not sectors:
        return None
    now_utc = datetime.now(timezone.utc)
    for m in range(step_min, max_min + 1, step_min):
        when = now_utc + timedelta(minutes=m)        # aware UTC; ephem treats it so
        alt, az = get_sun_altaz(lat, lon, elev, when)
        if alt < 5.0:
            continue
        if not raster_obstruction(alt, az, n, spacing, sectors):
            # Local naive, to match next_scan_time (the page reads both as local).
            return when.astimezone().replace(tzinfo=None)
    return None


SUN_SCAN_CHECK_DIR = os.path.join(_SCRIPT_DIR, 'data', 'sun_scan_checks')


def _keep_unsaved_sun_scan(result: dict) -> str:
    """Write a scan a calibration booking was told not to save (cal_save
    false) to data/sun_scan_checks/, named by its time, and return the path."""
    os.makedirs(SUN_SCAN_CHECK_DIR, exist_ok=True)
    stamp = re.sub(r'[^0-9T]', '', str(result.get("timestamp") or
                                       datetime.now(timezone.utc).isoformat()))[:15]
    path = os.path.join(SUN_SCAN_CHECK_DIR, 'sun_scan_%s.json' % stamp)
    with open(path, 'w') as fh:
        json.dump(result, fh, indent=1, default=str)
    return path


def _run_calibration_day(params: dict):
    """Run repeated sun scans at a fixed interval until sunset or cancelled."""
    from sun_scan import (get_sun_altaz, parse_obstruction_sectors,
                          raster_obstruction, raster_obstruction_over_scan,
                          save_scan_to_pointing_data)

    interval = params.get("interval_minutes", 30)
    cal_day_state.update(running=True, finished=False, phase="starting",
                         scans_completed=0, consecutive_failures=0,
                         last_scan_error=None, error=None,
                         interval_minutes=interval, next_scan_time=None,
                         horizon_clear_eta=None, start_fresh=None)
    cal_day_cancel.clear()

    if params.get("start_fresh"):
        # Before the first raster, never later: the day's scans then belong
        # to the new geometry alone. A controller that will not give up its
        # model is logged and not fatal - the scans record an absolute (T, D)
        # datum, so the fit does not depend on what the controller pointed
        # with, only the raster's centring does.
        try:
            cleared, err = clear_pointing_everywhere()
        except Exception as exc:                          # noqa: BLE001
            cleared, err = False, str(exc)
        note = ("scans archived and controller model cleared" if cleared
                else "scans archived; controller model NOT cleared (%s)" % err
                if cleared is False else "scans archived (no controller configured)")
        cal_day_state["start_fresh"] = note
        (log.warning if cleared is False else log.info)("Calibration day starts fresh: %s", note)

    try:
        while not cal_day_cancel.is_set():
            cfg = load_config()
            lat = cfg.get("observer_lat", 55.9)
            lon = cfg.get("observer_lon", -4.3)
            elev = cfg.get("observer_elevation", 50)
            cal_day_state["horizon_clear_eta"] = None

            # Check sun is up — wait for sunrise if not
            sun_alt, sun_az = get_sun_altaz(lat, lon, elev)
            if sun_alt < 5.0:
                # If sun has already been up and set, we're done for the day
                if cal_day_state["scans_completed"] > 0:
                    log.info("Calibration day: sun has set (%.1f°), finishing",
                             sun_alt)
                    cal_day_state["phase"] = "complete"
                    cal_day_state["finished"] = True
                    break
                # Otherwise wait for sunrise
                log.info("Calibration day: waiting for sun to rise (alt=%.1f°)",
                         sun_alt)
                cal_day_state["phase"] = "waiting_for_sunrise"
                cal_day_state["error"] = None
                while sun_alt < 5.0:
                    if cal_day_cancel.is_set():
                        return
                    time.sleep(30)
                    sun_alt, _ = get_sun_altaz(lat, lon, elev)
                log.info("Calibration day: sun is up (alt=%.1f°), starting scans",
                         sun_alt)
                continue

            # Skip the treeline. A scan taken through it is not a weak scan, it
            # is a wrong one - the foliage is a bright extended source under the
            # Sun and the Gaussian centroid slides into it - and it would be
            # saved looking as respectable as any other. Waiting costs one
            # interval; the fit would have to throw the scan out anyway.
            # Beam-only margin here, not the raster allowance: the raster's
            # reach is no longer an allowance to add, it is enumerated point by
            # point below. Adding both would count the extent twice.
            # A booking with "respect local horizon" unticked drives them anyway,
            # as /api/sunscan/start does.
            sectors = parse_obstruction_sectors(horizon_obstruction_sectors(cfg))
            # Now and at the end of the raster: the Sun moves ~0.6 deg over it.
            bad = params.get("respect_local_horizon", True) and raster_obstruction_over_scan(
                float(cfg.get("observer_lat", SITE_LAT_DEG)),
                float(cfg.get("observer_lon", SITE_LON_DEG)),
                float(cfg.get("observer_elevation", 50)),
                params.get("n", 5), params.get("grid_spacing_deg", 1.5),
                sectors, params.get("integration_time_s", 3.0))
            if bad:
                log.info("Calibration day: Sun %s at alt=%.1f° az=%.1f° would put a "
                         "raster point at alt=%.1f° az=%.1f° into the measured "
                         "horizon (%.1f° short); waiting for it to clear",
                         "at the end of the scan" if bad["at_end"] else "now",
                         bad["sun_alt_deg"], bad["sun_az_deg"], bad["alt_deg"],
                         bad["az_deg"], bad["shortfall_deg"])
                cal_day_state["phase"] = "waiting_for_clear_horizon"
                eta = _horizon_clear_eta(lat, lon, elev,
                                         params.get("n", 5),
                                         params.get("grid_spacing_deg", 1.5),
                                         sectors)
                cal_day_state["horizon_clear_eta"] = (
                    eta.isoformat() if eta else None)
                if cal_day_cancel.wait(60):
                    return
                continue

            # Wait for any running single scan to finish
            while sun_scan_state["running"]:
                if cal_day_cancel.is_set():
                    return
                time.sleep(1)

            # Run a scan. Hardware scans establish a physical limit reference
            # first. One rejected attempt is automatically re-homed and retried;
            # only the final outcome counts toward consecutive failures.
            scan_started_at = datetime.now()
            max_attempts = 2
            scan_params = dict(params)
            scan_params["home_before_scan"] = (
                params.get("sdr_type", "b210") != "demo"
                and bool(cfg.get("calibration_home_before_scan", True)))
            for attempt in range(1, max_attempts + 1):
                log.info("Calibration day: starting scan %d (attempt %d/%d)",
                         cal_day_state["scans_completed"] + 1, attempt, max_attempts)
                cal_day_state["phase"] = "scanning"
                sun_scan_cancel.clear()
                _run_sun_scan(scan_params)
                if cal_day_cancel.is_set():
                    return
                if sun_scan_state.get("result") and not sun_scan_state.get("error"):
                    break
                error = sun_scan_state.get("error") or "Sun scan produced no result"
                if attempt < max_attempts and not cal_day_cancel.is_set():
                    cal_day_state["last_scan_error"] = error
                    cal_day_state["phase"] = "retrying"
                    log.warning(
                        "Calibration day scan attempt rejected; re-homing and retrying: %s",
                        error)
                    time.sleep(2)

            # Save result to pointing data
            if sun_scan_state.get("result") and not sun_scan_state.get("error"):
                if params.get("save", True):
                    save_scan_to_pointing_data(sun_scan_state["result"])
                    sun_scan_state["saved"] = True
                else:
                    # A check, not a calibration: the whole result is kept for
                    # review and the pointing data is left alone. The latest
                    # can still be added from the Sun Scan tab.
                    kept = _keep_unsaved_sun_scan(sun_scan_state["result"])
                    log.info("Calibration day: scan kept for review, not added to the "
                             "pointing data: %s", kept)
                cal_day_state["scans_completed"] += 1
                cal_day_state["consecutive_failures"] = 0
                cal_day_state["last_scan_error"] = None
                log.info("Calibration day: scan %d complete",
                         cal_day_state["scans_completed"])
            else:
                error = sun_scan_state.get("error") or "Sun scan produced no result"
                cal_day_state["last_scan_error"] = error
                cal_day_state["consecutive_failures"] += 1
                log.error("Calibration day scan failed (%d/3): %s",
                          cal_day_state["consecutive_failures"], error)
                if cal_day_state["consecutive_failures"] >= 3:
                    raise RuntimeError(
                        f"Calibration stopped after 3 consecutive scan failures: {error}")

            # Keep a start-to-start cadence so slow scans do not accumulate
            # timing drift across the day.
            next_time = scan_started_at + timedelta(minutes=interval)
            cal_day_state["next_scan_time"] = next_time.isoformat()
            cal_day_state["phase"] = "waiting_for_next_scan"
            log.info("Calibration day: next scan at %s",
                     next_time.strftime("%H:%M:%S"))

            while datetime.now() < next_time:
                if cal_day_cancel.is_set():
                    return
                time.sleep(5)

    except Exception as exc:
        log.error("Calibration day error: %s", exc, exc_info=True)
        cal_day_state["error"] = str(exc)
        cal_day_state["phase"] = "error"
        cal_day_state["finished"] = True
    finally:
        cal_day_state["running"] = False
        cal_day_state["next_scan_time"] = None
        cal_day_state["horizon_clear_eta"] = None
        if cal_day_cancel.is_set() and cal_day_state["phase"] != "error":
            cal_day_state["phase"] = "stopped"
            cal_day_state["finished"] = True
        log.info("Calibration day ended (%d scans)",
                 cal_day_state["scans_completed"])


@app.route('/')
def index():
    """The operator page, as a static file.

    The banner name and subtitle are no longer rendered in; the page asks
    /api/config for them on load. That is what lets this be a plain file with
    no template engine between it and the browser.
    """
    return send_from_directory(PAGE_DIR, "index.html")


@app.route('/app.css')
@app.route('/js/<path:path>')
def page_asset(path=None):
    """The page's own stylesheet and scripts.

    send_from_directory contains the path itself, so a traversal out of web/
    404s rather than being served. Flask sends these with Cache-Control:
    no-cache, so the browser revalidates and an edit shows up on refresh.
    """
    name = ("js/" + path) if path else request.path.lstrip("/")
    return send_from_directory(PAGE_DIR, name)


@app.route('/docs/technical-article.pdf')
def technical_article_pdf():
    """The compiled technical article, linked from the Guide tab."""
    docs_dir = os.path.join(os.path.dirname(_SCRIPT_DIR), "docs")
    return send_from_directory(docs_dir, "SRT_Technical_Article.pdf")


@app.route('/simulator/')
@app.route('/simulator/<path:path>')
def simulator(path='index.html'):
    """Serve astro_simulator/web as static files.

    The page is a plain ES-module app that needs nothing but a file host, and
    serving it from here rather than beside it is the whole point: it is then
    same origin with this API, so the Realise button can command the telescope
    through /api/simulator/realise with no cross-origin request anywhere.

    send_from_directory contains the path itself (safe_join), so a traversal
    out of the simulator directory 404s rather than being served.
    """
    resp = send_from_directory(SIMULATOR_DIR, path)
    # The page gunzips the sky bundles itself, with DecompressionStream("gzip")
    # in js/main.js. Flask infers Content-Encoding: gzip from the .gz suffix,
    # which makes the browser decode them in transit - the page's own
    # decompression then fails on already-plain bytes, and the loading progress
    # counts a Content-Length that no longer describes what arrives. They have
    # to go out as opaque bytes.
    if path.endswith('.gz'):
        resp.headers.pop('Content-Encoding', None)
    return resp


# The last observation the simulator handed over, for the Observe tab to pick
# up. Held here rather than posted between browser frames so it survives a
# reload of either page and works whether the simulator is in the tab's iframe
# or open in a window of its own. One slot: it is the latest hand-off, not a
# queue. Written by the Realise endpoint, read by /api/observe/params.
observe_params = None
observe_params_lock = threading.Lock()

# What Realise is allowed to carry into an observation, with the bounds the
# receiver and the schedule form already impose. Anything outside them is
# clamped rather than rejected: the hand-off is a starting point the operator
# reviews on the Observe tab, and refusing the whole thing because one box was
# odd would be worse than handing over a sane value.
_OBSERVE_PARAM_LIMITS = {
    'center_freq_mhz': (1000.0, 2000.0),
    'bandwidth_mhz': (0.02, 8.0),
    'integration_time_s': (0.1, 3600.0),
    'channels': (2, 65536),
    'duration_minutes': (1.0, 1435.0),
}


def _clamped(name, value, default):
    lo, hi = _OBSERVE_PARAM_LIMITS[name]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    v = max(lo, min(hi, v))
    return int(round(v)) if isinstance(default, int) else v


_TARGET_NAME_MAX = 60


def _clean_target_name(raw):
    """A simulator target's name, fit to put in an entry name and a recording.

    It arrives from a web page and ends up in the schedule, the log and the
    HDF5 `obs_name` attribute, so it is stripped of control characters,
    collapsed to single spaces and capped. It never reaches a filename - those
    carry only the time and the mode, deliberately (`observation_files.py`) -
    so there is no path to traverse, but a newline in the scheduler log would
    still be a small forgery.
    """
    if not isinstance(raw, str):
        return ''
    # Non-printables become spaces rather than vanishing, so "Lock\nman" reads
    # as two words and not as one made-up one.
    cleaned = ''.join(ch if ch.isprintable() else ' ' for ch in raw)
    return ' '.join(cleaned.split())[:_TARGET_NAME_MAX]


def _record_observe_params(body, glon, glat, mode):
    """Store what the simulator was simulating, in observation terms."""
    global observe_params
    tau = _clamped('integration_time_s', body.get('integration_time_s'), 3.0)
    # Wrapped and clamped here as well as at the caller. What this stores is
    # what the Observe tab will hand to /api/start, so it has to be a valid
    # pointing on its own terms rather than because one caller happened to
    # normalise first.
    glon = glon % 360.0
    glat = max(-90.0, min(90.0, glat))
    params = {
        'mode': 'drift' if mode == 'cont' else 'spectrum',
        'l': round(glon, 4),
        'b': round(glat, 4),
        # The simulator's name for the target, when the operator picked one and
        # has not moved off it. Empty otherwise, and the Observe tab keeps its
        # own placeholder rather than inventing a name from coordinates.
        'name': _clean_target_name(body.get('target_name')),
        'center_freq_mhz': _clamped('center_freq_mhz',
                                    body.get('center_freq_mhz'), 1420.405752),
        'bandwidth_mhz': _clamped('bandwidth_mhz', body.get('bandwidth_mhz'), 2.4),
        'channels': _clamped('channels', body.get('channels'), 4096),
        # tau means two different things in the simulator, and each maps to a
        # different field here.
        #
        #   spectrum  sigma = (T_sys + T) / sqrt(npol . df . tau): the
        #             radiometer equation over the whole spectrum, so tau is
        #             the length of the observation. It sets the DURATION, and
        #             the receiver's per-spectrum integration is left to the
        #             tab - that is a recording granularity the simulation says
        #             nothing about. Averaging the run's spectra gives an
        #             effective integration of the duration either way, which
        #             is what reproduces the simulated noise.
        #
        #   drift     n = duration / tau: tau is the time per sample and the
        #             scan-length box is the duration. Both map straight
        #             across.
        'integration_time_s': tau if mode == 'cont' else None,
        'duration_minutes': (_clamped('duration_minutes',
                                      body.get('scan_minutes'), 240.0)
                             if mode == 'cont'
                             # Floored at a minute by _clamped: the scheduler
                             # will not take a slot with under 60 s left, and a
                             # shorter run integrates longer than the
                             # simulation did rather than less, so the noise
                             # can only come out better than shown.
                             else _clamped('duration_minutes', tau / 60.0, 1.0)),
        'source_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }
    with observe_params_lock:
        observe_params = params
    log.info("Realise: handed %s parameters to the Observe tab "
             "(f_c %.4f MHz, BW %.3f MHz, %d ch, %.1f min%s)",
             params['mode'], params['center_freq_mhz'],
             params['bandwidth_mhz'], params['channels'],
             params['duration_minutes'],
             f", tau {params['integration_time_s']:.2f} s"
             if params['integration_time_s'] else "")


@app.route('/api/observe/params', methods=['GET'])
def api_observe_params():
    """The observation parameters last handed over by the simulator's Realise.

    Returns {'available': False} until Realise has been pressed at least once
    since the scheduler started.
    """
    with observe_params_lock:
        if observe_params is None:
            return jsonify({'available': False})
        return jsonify({'available': True, 'params': dict(observe_params)})


# The most recent "fit model" result from the Observe tab, kept until it is
# applied or replaced. In memory only: it is a proposal, and the calibration
# in force stays in gain_calibration.json until someone applies it.
last_observe_fit = None
OBSERVE_FIT_PLOT = os.path.join(_SCRIPT_DIR, 'data', 'observe_fit.png')
OBSERVE_FIT_PDF = os.path.join(_SCRIPT_DIR, 'data', 'observe_fit.pdf')


@app.route('/api/observe/fit', methods=['POST'])
def api_observe_fit():
    """Fit the simulator to the last finished observation: gain and T_sys.

    The same fit the RF tab makes from a purpose-taken calibration field,
    applied to whatever was just observed - so any tracked spectrum of the
    plane doubles as a check on the calibration in force, and the drift with
    temperature (2.1% in eight hours on 2026-08-25) can be watched rather
    than discovered. The result is a proposal: reported, drawn over the data,
    and compared with the calibration in force; /api/observe/fit/apply makes
    it the calibration.

    Refused for what cannot be fitted honestly: a run still recording (the
    file is locked), a drift scan (it sweeps the sky, and the fit needs one
    direction), and the Sun or Moon (no H I model).
    """
    global last_observe_fit
    import observation_plot
    import rf_calibration

    chosen = (request.get_json(silent=True) or {}).get('file') or request.args.get('file')
    if chosen:
        try:
            info = _observation_info(chosen)
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 404
    else:
        with last_observation_lock:
            if last_observation is None:
                return jsonify({'success': False,
                                'error': 'No observation has finished yet'}), 404
            info = dict(last_observation)
    # A recording in progress is fitted on what it has so far - the file is
    # readable live (SWMR) - and says so in the result.
    live = bool(current_observation and current_observation.get('output_file')
                and os.path.realpath(current_observation['output_file'])
                    == os.path.realpath(info.get('output_file', '')))
    path = info.get('output_file', '')
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': 'the recording is missing: %s'
                        % os.path.basename(path)}), 404
    drift = observation_files.observation_mode(info) == 'drift'
    if info.get('coord_system') == 'object':
        return jsonify({'success': False,
                        'error': 'no H I model for the %s' % info.get('object_name', 'object')}), 400
    try:
        _, _, stamps, _, header = observation_plot.read_observation(path)
        when = (datetime.fromtimestamp(float(stamps[len(stamps) // 2]), tz=timezone.utc)
                if len(stamps) else datetime.now(timezone.utc))
        direction = observation_plot.observation_direction(header, when)
        if direction is None:
            return jsonify({'success': False,
                            'error': 'the recording does not say where it was pointed'}), 400
        glon, glat = direction
        if drift:
            # A drift scan is a total-power measurement: counts(t) against the
            # simulator's predicted drift curve, two parameters, no bandpass
            # template needed - the bandpass shape is a constant inside the
            # gain. See drift_fit. Reported and drawn, never applied as the
            # per-channel calibration, which it is not.
            import drift_fit
            cal = drift_fit.fit_total_power(path)
            observation_plot.plot_drift_fit(cal, OBSERVE_FIT_PLOT, pdf_path=OBSERVE_FIT_PDF)
        else:
            cal = rf_calibration.calibrate_observation(path, glon, glat)
            cal['source_file'] = os.path.basename(path)
            observation_plot.plot_gain_check(cal, OBSERVE_FIT_PLOT, pdf_path=OBSERVE_FIT_PDF)
        observe_pdfs['fit'] = (OBSERVE_FIT_PDF,
                               os.path.splitext(os.path.basename(path))[0] + '_fit.pdf')
    except KeyError as exc:
        # A recording without the product the fit needs - one from before
        # the fixed instrument asked for as continuum.
        return jsonify({'success': False, 'error': str(exc).strip('"\'')}), 400
    except (ValueError, RuntimeError) as exc:
        return jsonify({'success': False, 'error': str(exc)}), 409
    except Exception as exc:                              # noqa: BLE001
        log.error("Observe-tab fit failed: %s", exc, exc_info=True)
        return jsonify({'success': False, 'error': str(exc)}), 500
    last_observe_fit = cal
    in_force = rf_calibration.load_calibration() or {}
    compare = None
    if in_force.get('gain_counts_per_k'):
        compare = {
            'gain_ratio': cal['gain_counts_per_k'] / in_force['gain_counts_per_k'],
            't_sys_delta_k': cal['t_sys_k'] - in_force.get('t_sys_k', 0.0),
            'in_force_observed_utc': in_force.get('observed_utc'),
        }
    log.info("Observe-tab fit of %s: gain %.4g counts/K, T_sys %.1f K, "
             "correlation %.3f", os.path.basename(path), cal['gain_counts_per_k'],
             cal['t_sys_k'], cal.get('correlation', float('nan')))
    return jsonify({'success': True, 'fit': {
        'gain_counts_per_k': cal['gain_counts_per_k'],
        't_sys_k': cal['t_sys_k'],
        'correlation': cal.get('correlation'),
        'velocity_shift_km_s': cal.get('velocity_shift_km_s'),
        'residual_rms_k': cal.get('residual_rms_k'),
        'glon': glon, 'glat': glat,
        'source_file': cal['source_file'],
        'records_used': cal.get('records_used'),
        'approximate': cal.get('approximate'),
        'kind': cal.get('kind', 'spectral'),
        'live': live,
        # Only a per-channel fit can become the calibration in force, and
        # never one made on a recording that is still arriving.
        'applicable': cal.get('kind', 'spectral') != 'total_power' and not live,
    }, 'compare': compare,
       'trustworthy_shift': rf_calibration.trustworthy_velocity_shift(cal) is not None})


@app.route('/api/observe/fit/plot', methods=['GET'])
def api_observe_fit_plot():
    from flask import send_file
    if last_observe_fit is None or not os.path.exists(OBSERVE_FIT_PLOT):
        return jsonify({'success': False, 'error': 'no fit has been made yet'}), 404
    return send_file(OBSERVE_FIT_PLOT, mimetype='image/png', max_age=0)


@app.route('/api/observe/fit/apply', methods=['POST'])
def api_observe_fit_apply():
    """Make the last Observe-tab fit the calibration in force."""
    import rf_calibration
    if last_observe_fit is None:
        return jsonify({'success': False, 'error': 'no fit to apply'}), 404
    if last_observe_fit.get('kind') == 'total_power':
        return jsonify({'success': False,
                        'error': 'a total-power fit carries the bandpass shape '
                                 'inside its gain; it is not the per-channel '
                                 'calibration and cannot be applied as one'}), 400
    rf_calibration.save_calibration(last_observe_fit)
    log.info("RF calibration: applied the Observe-tab fit of %s (gain %.4g "
             "counts/K, T_sys %.1f K)", last_observe_fit.get('source_file'),
             last_observe_fit['gain_counts_per_k'], last_observe_fit['t_sys_k'])
    return jsonify({'success': True})


@app.route('/api/observe/last', methods=['GET'])
def api_observe_last():
    """Metadata for the observation that most recently finished."""
    with last_observation_lock:
        if last_observation is None:
            return jsonify({'available': False})
        info = dict(last_observation)
    info['available'] = True
    info['exists'] = os.path.exists(info['output_file'])
    info['filename'] = os.path.basename(info['output_file'])
    if info['exists']:
        try:
            info['size_bytes'] = os.path.getsize(info['output_file'])
        except OSError:
            info['size_bytes'] = None
    return jsonify(info)


# ---------------------------------------------------------------------------
# RF calibration: the bandpass template and the counts-to-kelvin gain
#
# Two short observations that both point somewhere, record a spectrum and fit
# something to it. They are here rather than in a script because the gain drifts,
# so the useful version of this is "calibrate now, from the web page", not a
# thing someone remembers to run from a shell.

RF_LOCKMAN_L, RF_LOCKMAN_B = 150.0, 53.0     # the H I minimum: an empty band

# How much hydrogen may lie *outside* the template's masked window before the
# direction is unfit to measure a bandpass in. Inside the window the line is
# masked and interpolated across, so it does no harm; outside it, the polynomial
# fits emission as instrument response and then subtracts it from every
# observation the template is ever applied to. The Lockman Hole runs 1.3 K at
# its peak and essentially nothing beyond the mask; the plane runs a hundred.
RF_BANDPASS_MAX_LINE_K = 1.5


def _rf_emission_outside_mask(glon, glat):
    """Model H I beyond the window the bandpass fit masks out.

    The number that matters is not the line peak - that is masked - but what
    survives past the mask edges, because that is what a template would absorb.
    """
    import numpy as np

    import bandpass
    import rf_calibration

    sim = rf_calibration.load_simulator()
    v_ms, t_a = sim.spectrum(float(glon), float(glat))[:2]
    freq = rf_calibration.H1_REST_FREQ_HZ * (1.0 - np.asarray(v_ms, float)
                                             / rf_calibration.C_M_S)
    outside = np.abs(freq - rf_calibration.H1_REST_FREQ_HZ) > bandpass.DEFAULT_LINE_MASK_HZ
    t_a = np.asarray(t_a, float)
    return {"peak_k": float(np.nanmax(t_a)),
            "outside_mask_k": float(np.nanmax(t_a[outside])) if outside.any() else 0.0}


def _rf_observe(name, glon, glat, duration_s, sdr_type="b210",
                integration_s=3.0, channels=4096, bandwidth_mhz=2.0, slew=True):
    """Record for a while and return the file, optionally pointing first.

    Uses the ordinary receiver path, headless, so the file carries the same
    tuning header any observation does - which is what lets the bandpass
    template match itself to the data later.

    With slew=False the dish is left exactly where it is. That is how the
    bandpass is measured: a template must be taken close in time *and* elevation
    to whatever it will reduce, and slewing to a fixed field guarantees the
    wrong elevation. The caller is then responsible for knowing where the dish
    points and whether that is somewhere a bandpass can honestly be measured.
    """
    obs = {
        "name": name,
        "coord_system": "galactic",
        "coord1_deg": glon, "coord1_min": 0, "coord1_sec": 0.0,
        "coord2_deg": glat, "coord2_min": 0, "coord2_sec": 0.0,
        "center_freq_mhz": 1420.405752,
        "bandwidth_mhz": bandwidth_mhz,
        "channels": channels,
        "integration_time_s": integration_s,
        "gain_db": 30,
        "sdr_type": sdr_type,
        "duration_minutes": max(1, int(round(duration_s / 60.0))),
    }

    if slew:
        rf_state["stage"] = "slewing to l=%.0f b=%.0f" % (glon, glat)
        if not srt_point_telescope(obs):
            raise RuntimeError("the telescope would not accept the pointing")
        if not srt_wait_for_slew(cancel_event=rf_cancel):
            if rf_cancel.is_set():
                raise RuntimeError("cancelled during the slew")
            log.warning("RF calibration: slew timed out, recording anyway")
    else:
        log.info("RF calibration: recording where the dish already points, "
                 "l=%.2f b=%.2f", glon, glat)

    # Worth saying loudly here: a gain calibration compares a measured
    # spectrum against a simulated one, and the simulator knows about the sky
    # but not about the treeline. Foliage in the beam adds a continuum the
    # model has no term for, so it lands in T_sys and the fitted gain rather
    # than being flagged as a bad field.
    warning = local_horizon_warning(respect=rf_state.get("respect_horizon", True))
    if warning:
        log.warning("RF calibration, local horizon: %s", warning)
        rf_state["horizon_warning"] = warning
    else:
        rf_state["horizon_warning"] = None

    out = os.path.join(_SCRIPT_DIR, "data",
                       "rf_%s_%s.h5" % (name.lower().replace(" ", "_"),
                                        datetime.now().strftime("%Y%m%d_%H%M%S")))
    os.makedirs(os.path.dirname(out), exist_ok=True)

    env = os.environ.copy()
    env["H1_OUTPUT_FILE"] = out
    env["H1_INSTRUMENT"] = json.dumps(instrument_in_force())
    env["H1_INTEGRATION_TIME"] = str(integration_s)
    env["H1_OBS_METADATA"] = json.dumps({
        "obs_name": name, "coord_system": "galactic",
        "coord1_deg": glon, "coord1_min": 0, "coord1_sec": 0.0,
        "coord2_deg": glat, "coord2_min": 0, "coord2_sec": 0.0,
    })
    python_exe = receiver_python_path()
    env = receiver_process_env(env, python_exe)

    rf_state["stage"] = "recording"
    rf_state["stage_total_s"] = float(duration_s)
    rf_state["stage_ends_utc"] = (
        datetime.now(timezone.utc) + timedelta(seconds=duration_s)
    ).isoformat(timespec="seconds")
    global rf_receiver_process
    # Its output goes to a log beside the recording, as an observation's
    # does: a receiver that could not open the radio says so there, and on
    # 2026-08-26 that message went to DEVNULL while a demo-noise fit was
    # stored as the gain.
    receiver_log = open(os.path.splitext(out)[0] + ".receiver.log", "w")
    proc = subprocess.Popen(
        [python_exe, RECEIVER_SCRIPT, "--sdr", sdr_type, "--headless"],
        env=env, cwd=_SCRIPT_DIR,
        stdout=receiver_log, stderr=subprocess.STDOUT)
    receiver_log.close()
    # Registered so a scheduler shutdown can take it down with it: the one
    # orphaned by a restart on 2026-08-26 kept the B200 for an hour and
    # every later run silently got demo noise.
    rf_receiver_process = proc
    try:
        deadline = time.time() + duration_s
        while time.time() < deadline:
            if rf_cancel.is_set():
                raise RuntimeError("cancelled while recording")
            if proc.poll() is not None:
                tail = ""
                try:
                    with open(os.path.splitext(out)[0] + ".receiver.log") as fh:
                        tail = " ".join(fh.read().strip().splitlines()[-3:])
                except OSError:
                    pass
                raise RuntimeError("the receiver exited early (%s)%s"
                                   % (proc.returncode, (": " + tail) if tail else ""))
            time.sleep(0.5)
    finally:
        rf_receiver_process = None
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)

    rf_state["stage_ends_utc"] = None
    rf_state["stage_total_s"] = None
    if not os.path.exists(out):
        raise RuntimeError("the receiver wrote no file")
    return out


def _run_rf_calibration(job, params):
    """Worker for both calibration jobs."""
    import bandpass
    import rf_calibration

    rf_state.update(running=True, job=job, stage="starting", error=None,
                    result=None, target=None, stage_ends_utc=None,
                    stage_total_s=None,
                    started_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    try:
        stop_booted_receiver()
        duration_s = float(params.get("duration_s", 120))
        sdr_type = params.get("sdr_type", "b210")

        if job == "bandpass":
            # Measures wherever the dish points - but where it points, not
            # where it is passing through. Pressed 23 s after "Go to Lockman
            # Hole" on 2026-08-26 it read the direction mid-slew, 12 deg
            # short, and refused the field for hydrogen that was not there.
            if SRT_CONTROLLER_URL:
                rf_state["stage"] = "waiting for the dish to arrive"
                if not srt_wait_for_slew(cancel_event=rf_cancel):
                    if rf_cancel.is_set():
                        raise RuntimeError("cancelled while waiting for the slew")
                    log.warning("RF calibration: slew wait timed out; measuring where the dish is")
            status = srt_get_status() or {}
            glon, glat = status.get("gal_l"), status.get("gal_b")
            if glon is None or glat is None:
                raise RuntimeError("the controller did not report where the "
                                   "dish is pointing, so the bandpass cannot be "
                                   "attributed to a direction")
            emission = _rf_emission_outside_mask(float(glon), float(glat))
            target = {"glon": float(glon), "glat": float(glat),
                      "alt_deg": status.get("alt"), "az_deg": status.get("az"),
                      "expected_peak_k": emission["peak_k"],
                      "outside_mask_k": emission["outside_mask_k"],
                      "why": "wherever the dish is: a template must match the "
                             "elevation and the hour of what it will reduce"}
            rf_state["target"] = target
            if emission["outside_mask_k"] > RF_BANDPASS_MAX_LINE_K:
                raise RuntimeError(
                    "l=%.1f b=%.1f has %.1f K of H I outside the masked window, "
                    "which the template would fit as instrument response and "
                    "then subtract from every observation. Point somewhere "
                    "emptier - the Lockman Hole, l=150 b=+52, runs 1.3 K."
                    % (glon, glat, emission["outside_mask_k"]))
            path = _rf_observe("Bandpass template", float(glon), float(glat),
                               duration_s, sdr_type, slew=False)
            rf_state["stage"] = "fitting the response"
            # Both products from the one recording (issue #27): the H I
            # template, and the continuum product's own.
            fitted = bandpass.fit_both_from_observation(
                path, "l=%.0f b=%+.0f" % (glon, glat))
            template, out = fitted["h1"]
            rf_state["result"] = {
                "kind": "bandpass",
                "degree": template["degree"],
                "band_mhz": 2 * template["u_scale_hz"] / 1e6,
                "residual_pct": 100 * template["fit_residual_rms"],
                "channels": template["n_channels_fitted"],
                "file": os.path.basename(path),
                "stored": os.path.basename(out),
                "glon": float(glon), "glat": float(glat),
                "alt_deg": status.get("alt"),
            }
            if "wide" in fitted:
                wide_t, wide_out = fitted["wide"]
                rf_state["result"]["wide"] = {
                    "residual_pct": 100 * wide_t["fit_residual_rms"],
                    "channels": wide_t["n_channels_fitted"],
                    "band_mhz": 2 * wide_t["u_scale_hz"] / 1e6,
                    "stored": os.path.basename(wide_out),
                }
            log.info("RF calibration: bandpass template refitted, residual %.3f%%%s",
                     100 * template["fit_residual_rms"],
                     ("; continuum product %.3f%%" % (100 * fitted["wide"][0]["fit_residual_rms"])
                      if "wide" in fitted else ""))

        elif job == "gain":
            cfg = load_config()
            if params.get("glon") is not None:
                # Chosen by the operator and still taken as given: a direction
                # can be worth calibrating on for reasons this does not know.
                # It is no longer taken *blind*, though - the skyline used to
                # be the thing only the operator could see, and since it was
                # measured the check below says what is behind the beam. It
                # warns rather than refuses, because the profile is a
                # measurement of something that grows.
                target = {"glon": params["glon"], "glat": params["glat"],
                          "chosen_by": "operator"}
                alt, az = rf_calibration._sky_position(
                    target["glon"], target["glat"], datetime.now(timezone.utc),
                    float(cfg.get("observer_lat", SITE_LAT_DEG)),
                    float(cfg.get("observer_lon", SITE_LON_DEG)),
                    float(cfg.get("observer_elevation", 50)))
                target["alt_deg"] = float(alt[0])
                target["az_deg"] = float(az[0])
                if target["alt_deg"] < 5.0:
                    raise RuntimeError(
                        "l=%.0f b=%.0f is at altitude %.1f - below the horizon"
                        % (target["glon"], target["glat"], target["alt_deg"]))
                behind = local_horizon_warning(
                    target["alt_deg"], target["az_deg"],
                    respect=rf_state.get("respect_horizon", True))
                if behind:
                    log.warning("RF calibration target chosen by hand is behind "
                                "the measured horizon: %s", behind)
                    rf_state["horizon_warning"] = behind
            else:
                rf_state["stage"] = "choosing a pointing"
                target = rf_calibration.calibration_target_now(
                    lat=float(cfg.get("observer_lat", SITE_LAT_DEG)),
                    lon=float(cfg.get("observer_lon", SITE_LON_DEG)),
                    elevation_m=float(cfg.get("observer_elevation", 50)),
                    obstruction_sectors=horizon_obstruction_sectors(cfg))
                if not target:
                    raise RuntimeError("nothing is above the lowest usable "
                                       "altitude right now, in any direction")
                if target.get("notes"):
                    log.warning("RF calibration target is compromised: %s",
                                "; ".join(target["notes"]))
            rf_state["target"] = target
            path = _rf_observe("Gain calibration", target["glon"], target["glat"],
                               duration_s, sdr_type)
            rf_state["stage"] = "fitting gain and system temperature"
            cal = rf_calibration.calibrate_observation(
                path, target["glon"], target["glat"])
            cal["target"] = target
            rf_calibration.save_calibration(cal)
            rf_state["result"] = {
                "kind": "gain",
                "gain_counts_per_k": cal["gain_counts_per_k"],
                "t_sys_k": cal["t_sys_k"],
                "t_sys_bound_active": cal["t_sys_bound_active"],
                "correlation": cal["correlation"],
                "residual_rms_k": cal["residual_rms_k"],
                "model_peak_k": cal["model_peak_k"],
                "file": os.path.basename(path),
            }
            log.info("RF calibration: gain %.4g counts/K, T_sys %.1f K "
                     "(l=%.0f b=%.0f, correlation %.3f)",
                     cal["gain_counts_per_k"], cal["t_sys_k"],
                     target["glon"], target["glat"], cal["correlation"])
        else:
            raise ValueError("unknown calibration job: %s" % job)

        rf_state["stage"] = "done"
    except Exception as exc:                              # noqa: BLE001
        rf_state["error"] = str(exc)
        rf_state["stage"] = "failed"
        log.error("RF calibration (%s) failed: %s", job, exc)
    finally:
        rf_state["running"] = False
        rf_state["stage_ends_utc"] = None
        rf_state["stage_total_s"] = None


# The Thunderbolt reader (thunderbolt.Monitor), started in main(); None in
# tests and until then, which the clock panel reports as "not configured".
_thunderbolt = None
_clock_cache = {}                 # name -> (monotonic, value)
CLOCK_CACHE_S = 20.0              # the host and controller clocks change slowly


def _cached_clock(name, compute):
    now = time.monotonic()
    hit = _clock_cache.get(name)
    if hit and now - hit[0] < CLOCK_CACHE_S:
        return hit[1]
    value = compute()
    _clock_cache[name] = (now, value)
    return value


# The Thunderbolt's long-term log: one row of statistics every 10 minutes,
# monthly CSVs, kept in git because they cannot be regenerated. It is what
# shows the reference degrading - the steering voltage walking as the
# oscillator ages, the strongest satellites' levels falling as an antenna or
# its cable fails (thunderbolt.Summary).
REFERENCE_LOG_DIR = os.path.join(_SCRIPT_DIR, "reference_log")


def _start_thunderbolt():
    """Start reading the Thunderbolt, logging each change of its state."""
    global _thunderbolt
    device = str(get_config_value("thunderbolt_device") or "")
    if not device:
        return
    def changed(level, text):
        (log.warning if level in ("bad", "stale", "warn") else log.info)("Reference: %s (%s)", text, level)
    _thunderbolt = thunderbolt.Monitor(device, int(get_config_value("thunderbolt_baud") or thunderbolt.BAUD),
                                       on_change=changed, log_dir=REFERENCE_LOG_DIR).start()


@app.route('/api/clock/survey', methods=['GET', 'POST'])
def api_clock_survey():
    """GET: the Thunderbolt's survey settings and progress. POST: restart its
    self-survey (TSIP 0x8E-A6), which replaces the antenna position it holds
    for timing with a fresh GPS average; timing is slightly degraded while it
    runs. The held position is logged first, so the old value is on record."""
    if _thunderbolt is None:
        return jsonify({"ok": False, "error": "no Thunderbolt monitor running"}), 400
    st = _thunderbolt.status()
    sup = st.get("supplemental") or {}
    info = {"ok": True, "survey_params": st.get("survey_params"),
            "survey_pct": sup.get("survey_pct"), "receiver_mode": sup.get("receiver_mode_text"),
            "held_position": ({"lat_deg": sup.get("lat_deg"), "lon_deg": sup.get("lon_deg"),
                               "alt_m_ellipsoid": sup.get("alt_m")} if sup else None)}
    if request.method == 'GET':
        return jsonify(info)
    if not sup:
        return jsonify({"ok": False, "error": "no status from the unit yet"}), 400
    log.warning("Thunderbolt: restarting the self-survey; the held position was %.7f %.7f, %.2f m "
                "(above the ellipsoid); settings %s", sup["lat_deg"], sup["lon_deg"], sup["alt_m"],
                st.get("survey_params"))
    if not _thunderbolt.send(thunderbolt.START_SURVEY):
        return jsonify({"ok": False, "error": "the unit is not connected"}), 400
    info["started"] = True
    return jsonify(info)


@app.route('/api/clock/cable-delay', methods=['POST'])
def api_clock_cable_delay():
    """Set the Thunderbolt's cable-delay compensation, {"ns": delay} for the
    antenna cable's delay (10 m of RG-58 at velocity factor 0.66: 50.5 ns).
    Written through the monitor (the port's only user), read back, and saved
    to EEPROM only if the unit reports the value just set."""
    if _thunderbolt is None:
        return jsonify({"ok": False, "error": "no Thunderbolt monitor running"}), 400
    try:
        ns = float((request.get_json(silent=True) or {}).get("ns"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "give the delay as {\"ns\": number}"}), 400
    if not 0.0 <= ns <= 2000.0:
        return jsonify({"ok": False, "error": "a cable delay of %.1f ns is not plausible" % ns}), 400
    cur = _thunderbolt.status().get("pps_config")
    if not cur:
        return jsonify({"ok": False, "error": "the unit's PPS settings have not been read yet"}), 400
    log.warning("Thunderbolt: cable delay compensation %.1f ns -> %.1f ns", -cur["cable_delay_ns"], ns)
    if not _thunderbolt.send(thunderbolt.set_cable_delay_packet(cur, ns)):
        return jsonify({"ok": False, "error": "the unit is not connected"}), 400
    deadline = time.time() + 15.0
    while time.time() < deadline:
        time.sleep(0.5)
        now = _thunderbolt.status().get("pps_config") or {}
        if abs(now.get("cable_delay_ns", 1e9) + ns) < 0.05:
            _thunderbolt.send(thunderbolt.SAVE_SETTINGS)
            log.warning("Thunderbolt: cable delay %.1f ns confirmed and saved to EEPROM", ns)
            return jsonify({"ok": True, "cable_delay_ns": ns, "saved": True, "pps_config": now})
    log.error("Thunderbolt: the cable delay did not read back within 15 s; not saved")
    return jsonify({"ok": False, "error": "did not read back; not saved"}), 504


@app.route('/api/clock/stability', methods=['GET'])
def api_clock_stability():
    """Modified Allan deviation of the Thunderbolt's PPS-offset record: the
    in-memory one-second record, and the long-term log's 10-minute means for
    tau >= 10 min. Computed only when the panel's button asks
    (clocks.stability)."""
    if _thunderbolt is None:
        return jsonify({"ok": False, "error": "no Thunderbolt monitor running"})
    return jsonify(clocks.stability(_thunderbolt.rows(), log_blocks=clocks.read_log(REFERENCE_LOG_DIR)))


@app.route('/api/clock', methods=['GET'])
def api_clock():
    """The three clocks for the banner and the clock panel: the Thunderbolt,
    this computer's NTP, the controller's NTP. `?history=1` adds the
    Thunderbolt's recent status for the traces."""
    tb = clocks.thunderbolt_clock(_thunderbolt)
    host = _cached_clock("host", clocks.host_clock)
    ctrl = _cached_clock("controller", lambda: clocks.controller_clock(srt_api_call("/time/status")))
    # The banner shows the worst of what is there: a Thunderbolt not yet
    # connected is a fact, not a fault, and must not colour the page.
    present = [c["level"] for c in (tb, host, ctrl) if c.get("level") != "absent"]
    out = {"overall": clocks.worst(present), "thunderbolt": tb, "host": host, "controller": ctrl}
    if request.args.get("history") and _thunderbolt is not None:
        out["history"] = _thunderbolt.history_points()
    return jsonify(out)


@app.route('/api/rf/status', methods=['GET'])
def api_rf_status():
    """Everything the RF calibration tab needs to draw itself."""
    import bandpass
    import rf_calibration

    template = bandpass.load_bandpass()
    cal = rf_calibration.load_calibration()
    return jsonify({
        "success": True,
        "state": rf_state,
        "bandpass": None if not template else {
            "created_utc": template.get("created_utc"),
            "source_name": template.get("source_name"),
            "degree": template.get("degree"),
            "band_mhz": template.get("u_scale_hz", 0) / 1e6,
            "residual_pct": 100 * template.get("fit_residual_rms", 0),
            "lo_mhz": template.get("config", {}).get("lo_hz", 0) / 1e6,
            "sample_rate_mhz": template.get("config", {}).get("sample_rate_hz", 0) / 1e6,
        },
        # The beam in force, for the simulator's beam box (main.js) and anyone
        # else who asks here for the calibration; None means the reference.
        "beam": __import__("observatory").measured_beam(),
        "gain": None if not cal else {
            "created_utc": cal.get("created_utc"),
            "observed_utc": cal.get("observed_utc"),
            "gain_counts_per_k": cal.get("gain_counts_per_k"),
            "t_sys_k": cal.get("t_sys_k"),
            "t_sys_bound_active": cal.get("t_sys_bound_active"),
            "t_sys_level": cal.get("t_sys_level"),
            "implied_loss_db": cal.get("implied_loss_db"),
            "implied_ppm": cal.get("implied_ppm"),
            "velocity_shift_km_s": cal.get("velocity_shift_km_s"),
            "correlation": cal.get("correlation"),
            "residual_rms_k": cal.get("residual_rms_k"),
            "glon": cal.get("glon"), "glat": cal.get("glat"),
        },
    })


@app.route('/api/rf/target', methods=['GET'])
def api_rf_target():
    """Directions worth calibrating against right now.

    Still a list rather than a choice, but the reason has changed. It used to
    be that the software did not know the skyline: the obstruction sectors
    described the eastern treeline and nothing else, so on 2026-08-24 the
    best-scoring direction came out at azimuth 15, straight into a dome tower.
    Since the horizon was measured the candidates are screened against it in
    every direction, and each one is returned with how far it clears the
    measured floor so the operator can see that rather than take it on trust.

    It stays a list because clearing the horizon is not the same as being a
    good calibration field, and because a profile is a measurement of a
    changing thing - the trees grow between scans.

    `?glon=&glat=` additionally evaluates one direction of the operator's own,
    which is what the typed boxes use.
    """
    import rf_calibration
    cfg = load_config()
    try:
        import observatory
        targets = rf_calibration.calibration_candidates_now(
            lat=float(cfg.get("observer_lat", SITE_LAT_DEG)),
            lon=float(cfg.get("observer_lon", SITE_LON_DEG)),
            elevation_m=float(cfg.get("observer_elevation", 50)),
            obstruction_sectors=horizon_obstruction_sectors(cfg))
        import horizon_store
        profile = horizon_store.load_active()
        for t in targets:
            t["horizon"] = horizon_store.horizon_clearance(
                profile, t["alt_deg"], t["az_deg"]) if profile else {"known": False}
    except Exception as exc:                              # noqa: BLE001
        return jsonify({"success": False, "error": str(exc)}), 500

    chosen = None
    if request.args.get('glon') not in (None, '') and \
            request.args.get('glat') not in (None, ''):
        try:
            glon = float(request.args['glon'])
            glat = float(request.args['glat'])
            alt, az = rf_calibration._sky_position(
                glon, glat, datetime.now(timezone.utc),
                float(cfg.get("observer_lat", SITE_LAT_DEG)),
                float(cfg.get("observer_lon", SITE_LON_DEG)),
                float(cfg.get("observer_elevation", 50)))
            chosen = {"glon": glon, "glat": glat,
                      "alt_deg": round(float(alt[0]), 2),
                      "az_deg": round(float(az[0]), 2)}
            chosen["horizon"] = horizon_store.horizon_clearance(
                profile, chosen["alt_deg"], chosen["az_deg"]) \
                if profile else {"known": False}
            chosen["warning"] = horizon_store.horizon_warning(
                profile, chosen["alt_deg"], chosen["az_deg"]) if profile else None
        except (TypeError, ValueError, IndexError):
            chosen = None

    return jsonify({"success": True, "targets": targets, "chosen": chosen,
                    "horizon_measured": bool(profile),
                    "beam_fwhm_deg": observatory.beam_fwhm_deg(),
                    "main_beam_efficiency": rf_calibration.MAIN_BEAM_EFFICIENCY})


# The Lockman Hole, RA 10h45m Dec +58 (J2000): the least hydrogen on the
# northern sky, 1.3 K at its peak, and circumpolar from Glasgow (lower
# culmination at alt 24). The bandpass measurement deliberately does not
# slew - a template belongs to the elevation and hour it will reduce - so
# getting there is a separate act, this one.
LOCKMAN_HOLE_GLON = 149.77
LOCKMAN_HOLE_GLAT = 52.03


@app.route('/api/rf/goto', methods=['POST'])
def api_rf_goto():
    """Track a galactic direction, for a bandpass measurement to follow.

    Body: {"glon": deg, "glat": deg}; the Lockman Hole if omitted. Refused
    while anything owns the mount, and if the direction is below the minimum
    elevation. Behind the measured horizon it goes anyway and says so - the
    profile may be stale, and the operator can see the trees.
    """
    import rf_calibration
    sun_monitor_yield("the dish was moved from the RF tab")
    busy = hardware_in_use()
    if busy:
        return jsonify({"success": False, "error": "Cannot move the dish: %s" % busy}), 409
    body = request.get_json(silent=True) or {}
    try:
        glon = float(body.get("glon", LOCKMAN_HOLE_GLON))
        glat = float(body.get("glat", LOCKMAN_HOLE_GLAT))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "glon and glat must be numbers"}), 400
    cfg = load_config()
    try:
        alt, az = rf_calibration._sky_position(
            glon, glat, datetime.now(timezone.utc),
            float(cfg.get("observer_lat", SITE_LAT_DEG)),
            float(cfg.get("observer_lon", SITE_LON_DEG)),
            float(cfg.get("observer_elevation", 50)))
        alt, az = float(alt[0]), float(az[0])
    except Exception as exc:                              # noqa: BLE001
        return jsonify({"success": False, "error": str(exc)}), 500
    min_el = float(get_config_value('min_elevation') or 0.0)
    if alt < min_el:
        return jsonify({"success": False,
                        "error": "l=%.1f b=%.1f is at alt %.1f now, below the %g deg minimum elevation"
                                 % (glon, glat, alt, min_el),
                        "alt_deg": round(alt, 2), "az_deg": round(az, 2)}), 409
    warning = None
    try:
        import horizon_store
        profile = horizon_store.load_active()
        if profile:
            warning = horizon_store.horizon_warning(profile, alt, az)
    except Exception:                                     # noqa: BLE001
        warning = None
    if not SRT_CONTROLLER_URL:
        return jsonify({"success": False, "error": "no telescope controller configured"}), 503
    result = srt_api_call("/track/galactic", {"l": glon, "b": glat})
    if not (result and result.get("ok")):
        return jsonify({"success": False,
                        "error": "the controller refused: %s" % ((result or {}).get("error") or result)}), 502
    log.info("RF: tracking l=%.2f b=%.2f (alt %.1f az %.1f) for a bandpass measurement%s",
             glon, glat, alt, az, (" - " + warning) if warning else "")
    return jsonify({"success": True, "glon": glon, "glat": glat,
                    "alt_deg": round(alt, 2), "az_deg": round(az, 2), "warning": warning})


@app.route('/api/rf/bandpass/plot', methods=['GET'])
def api_rf_bandpass_plot():
    """Before and after, so the correction can be checked by eye.

    Drawn from the observation the template was fitted from, which is the
    honest self-check: it shows what was measured, the curve fitted through it
    and what dividing by that curve leaves. It is not proof the template
    generalises - that came from applying one run's fit to a different run - but
    it is the check that catches a template fitted to the wrong thing.
    """
    from flask import send_file

    import bandpass
    import observation_plot

    template = bandpass.load_bandpass()
    if not template:
        return jsonify({'success': False,
                        'error': 'No bandpass template has been measured yet'}), 404
    src = os.path.join(_SCRIPT_DIR, 'data', template.get('source_file', ''))
    if not template.get('source_file') or not os.path.exists(src):
        return jsonify({'success': False,
                        'error': 'The observation this template was fitted from '
                                 'is no longer in the data folder, so the '
                                 'before-and-after cannot be drawn'}), 404
    out = os.path.join(_SCRIPT_DIR, 'data', 'bandpass_check.png')
    try:
        observation_plot.plot_bandpass_check(src, out, template)
    except Exception as exc:                              # noqa: BLE001
        log.error("Bandpass check plot failed: %s", exc)
        return jsonify({'success': False, 'error': str(exc)}), 500
    return send_file(out, mimetype='image/png', max_age=0)


@app.route('/api/rf/gain/plot', methods=['GET'])
def api_rf_gain_plot():
    """The calibrated spectrum over the model it was calibrated against.

    Redrawn from the same reduction the fit used, so the picture and the number
    cannot disagree. Three views because they fail differently: the spectrum
    shows whether the line profile is right, the scatter shows whether the
    relation is linear - the assumption the whole calibration rests on - and the
    residual shows *where* it is wrong, which a correlation coefficient cannot.
    """
    from flask import send_file

    import observation_plot
    import rf_calibration

    cal = rf_calibration.load_calibration()
    if not cal:
        return jsonify({'success': False,
                        'error': 'No gain calibration has been made yet'}), 404
    out = os.path.join(_SCRIPT_DIR, 'data', 'gain_check.png')
    try:
        observation_plot.plot_gain_check(cal, out)
    except Exception as exc:                              # noqa: BLE001
        log.error("Gain check plot failed: %s", exc)
        return jsonify({'success': False, 'error': str(exc)}), 500
    return send_file(out, mimetype='image/png', max_age=0)


@app.route('/api/rf/bandpass/from-recording', methods=['POST'])
def api_rf_bandpass_from_recording():
    """Fit both bandpass templates from a recording already on disk and make
    them the templates in force - the same fit the live job makes, fed from
    a file chosen afterwards.

    Added 2026-09-25, when the template in force turned out to be the "S"
    residual stamped on every spectrum since 09-22: a 37-record live job with
    the TX on. A long, high-latitude, TX-off recording (l=71.7 b=+44, 601
    records) fitted to 0.10% and the page had no way to use it. The recording
    has to carry the instrument in force - a template belongs to a tuning and
    a receiver gain - and the gain must be refitted afterwards, since the two
    are a pair; the response says so.
    """
    import bandpass
    import rf_calibration
    from observation_plot import open_readonly
    chosen = (request.get_json(silent=True) or {}).get('file')
    if not chosen:
        return jsonify({'success': False, 'error': 'no recording named'}), 400
    try:
        info = _observation_info(chosen)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    if info.get('mode') != 'spectrum' and info.get('mode') != 'track':
        return jsonify({'success': False, 'error': 'a bandpass template wants a tracked spectrum, '
                        'not a %s recording' % info.get('mode')}), 400
    if 'sun' in str(info.get('name', '')).lower():
        return jsonify({'success': False, 'error': 'not from a Sun recording: the Sun is a source, '
                        'not a flat sky'}), 400
    path = os.path.join(observations_folder(), os.path.basename(chosen))
    with open_readonly(path) as hf:
        a = dict(hf.attrs)
        header = {'center_freq_hz': a.get('center_freq_hz'), 'sample_rate_hz': a.get('sample_rate_hz'),
                  'gain_db': a.get('gain_db')}
        n_records = int(hf['timestamps'].shape[0]) if 'timestamps' in hf else 0
    inst = instrument_in_force()
    for key, want, have, tol in (('lo_hz', inst['lo_hz'], header['center_freq_hz'], 1e3),
                                 ('sample_rate_hz', inst['sample_rate_hz'], header['sample_rate_hz'], 1.0),
                                 ('gain_db', inst['gain_db'], header['gain_db'], 0.01)):
        if have is None or abs(float(want) - float(have)) > tol:
            return jsonify({'success': False, 'error': 'the recording was made at %s %s, the instrument '
                            'in force is %s: a template belongs to its tuning and gain' % (key, have, want)}), 400
    if rf_state['running']:
        return jsonify({'success': False, 'error': 'an RF calibration job is running'}), 409
    try:
        fitted = bandpass.fit_both_from_observation(path, str(info.get('name', '')))
    except Exception as exc:                              # noqa: BLE001
        return jsonify({'success': False, 'error': 'fit failed: %s' % exc}), 400
    template, out = fitted['h1']
    result = {'kind': 'bandpass', 'degree': template['degree'],
              'band_mhz': 2 * template['u_scale_hz'] / 1e6,
              'residual_pct': 100 * template['fit_residual_rms'],
              'channels': template['n_channels_fitted'], 'file': os.path.basename(path),
              'stored': os.path.basename(out), 'records': n_records, 'from_recording': True}
    if 'wide' in fitted:
        wide_t, wide_out = fitted['wide']
        result['wide'] = {'residual_pct': 100 * wide_t['fit_residual_rms'],
                          'channels': wide_t['n_channels_fitted'],
                          'band_mhz': 2 * wide_t['u_scale_hz'] / 1e6, 'stored': os.path.basename(wide_out)}
    rf_state['result'] = result
    log.warning("RF calibration: bandpass templates refitted from %s (%s, %d records), residual %.3f%%%s "
                "- the gain in force belongs to the old template and must be refitted",
                os.path.basename(path), info.get('name', ''), n_records, result['residual_pct'],
                ('; continuum product %.3f%%' % result['wide']['residual_pct']) if 'wide' in result else '')
    cal = rf_calibration.load_calibration()
    return jsonify({'success': True, 'result': result,
                    'note': 'Templates replaced. The gain in force (%s) was fitted against the old '
                            'template: refit it - Observe tab, Fit model on a plane field, Apply - before '
                            'trusting kelvin.' % (os.path.basename(str((cal or {}).get('source_file', '?'))))})


@app.route('/api/rf/run', methods=['POST'])
def api_rf_run():
    """Start a calibration. Refuses if anything else owns the SDR."""
    global rf_thread
    # One shared matrix rather than this endpoint's own list; see
    # hardware_in_use for the four holes that drift produced.
    sun_monitor_yield("an RF calibration was started")
    busy = hardware_in_use()
    if busy:
        return jsonify({"success": False, "error": "Cannot start an RF calibration: %s" % busy}), 409

    data = request.get_json(silent=True) or {}
    job = data.get("job", "")
    if job not in ("bandpass", "gain"):
        return jsonify({"success": False,
                        "error": "job must be 'bandpass' or 'gain'"}), 400
    if rf_state["running"]:
        return jsonify({"success": False,
                        "error": "a calibration is already running"}), 409
    if current_observation is not None or horizon_state["running"] \
            or sun_scan_state["running"] or cal_day_state["running"]:
        return jsonify({"success": False,
                        "error": "the telescope is busy with an observation"}), 409
    with process_lock:
        if current_process is not None and current_process.poll() is None:
            return jsonify({"success": False,
                            "error": "the receiver is busy"}), 409

    params = {"duration_s": float(data.get("duration_s", 120)),
              "sdr_type": data.get("sdr_type", "b210")}
    rf_state["respect_horizon"] = bool(data.get("respect_local_horizon", True))
    rf_state["horizon_warning"] = None
    if data.get("glon") is not None and data.get("glat") is not None:
        try:
            params["glon"] = float(data["glon"])
            params["glat"] = float(data["glat"])
        except (TypeError, ValueError):
            return jsonify({"success": False,
                            "error": "l and b must be numbers"}), 400
        if not -90.0 <= params["glat"] <= 90.0:
            return jsonify({"success": False,
                            "error": "b must be between -90 and +90"}), 400
    rf_cancel.clear()
    rf_thread = threading.Thread(target=_run_rf_calibration,
                                 args=(job, params), daemon=True)
    rf_thread.start()
    return jsonify({"success": True, "job": job})


@app.route('/api/rf/cancel', methods=['POST'])
def api_rf_cancel():
    rf_cancel.set()
    return jsonify({"success": True})


# Parsed live-summary records, per file, with how far through it we have read.
# The page polls every ten seconds for the whole length of an observation, and
# at a tenth-second integration the summary reaches 36000 lines an hour - so
# re-reading and re-parsing it each time would grow without bound on the very
# machine that is recording. Only the bytes added since last time are read.
_live_cache: dict = {}
_live_cache_lock = threading.Lock()


# How much of the start of a run to leave off the live plot.
#
# Measured on the 2026-08-25 12-minute run at 3 s per record: the first record
# came in 7.9% below the settled level and the second was already within 1.5%,
# where the run's own wander is about +-1%. So the transient is one record's
# worth of flowgraph startup, five times outside the ordinary scatter, and
# everything after it is the receiver being itself.
#
# Expressed as a time rather than a record count because the cause is: it is
# the flowgraph settling, which takes as long as it takes whatever integration
# was asked for. At the 0.1 s a burst watch would use, a count of one would
# leave most of the transient on the plot.
#
# Deliberately small. The slow wander that follows is not warm-up and must not
# be trimmed away - it never settles, it is still drifting at twelve minutes,
# and for a flux monitor it is the systematic that sets how well the Sun can
# be measured at all. Hiding it would be flattering the instrument.
LIVE_WARMUP_S = 5.0


def _live_records(path):
    """Every summary record for this observation, parsed once each.

    Returns a copy. The cached list is appended to under the lock, and handing
    the live one out would let a second poll - another browser tab is enough -
    grow it while the first was still iterating it to bin.
    """
    with _live_cache_lock:
        entry = _live_cache.get(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        if entry is None or size < entry["offset"]:
            # A new run, or the file was replaced under us: start again rather
            # than splicing the tail of one observation onto another.
            entry = {"offset": 0, "records": []}
            _live_cache[path] = entry
            if len(_live_cache) > 8:
                for stale in list(_live_cache)[:-8]:
                    _live_cache.pop(stale, None)
        if size == entry["offset"]:
            return list(entry["records"])
        try:
            with open(path) as fh:
                fh.seek(entry["offset"])
                fresh = fh.read()
        except OSError:
            return list(entry["records"])
        # A record the receiver is midway through writing has no newline yet;
        # leave it for next time rather than parsing half of it.
        cut = fresh.rfind("\n")
        if cut < 0:
            return list(entry["records"])
        entry["offset"] += len(fresh[:cut + 1].encode())
        for line in fresh[:cut].split("\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                item = {"t": float(rec["t"]),
                        "tau": float(rec["tau"]),
                        "median": float(rec["median"])}
                # A fixed-instrument recording also reports the continuum -
                # the wide product over the continuum band, no hydrogen in
                # it - and the overflows during the record (issue #27).
                if rec.get("continuum") is not None:
                    item["continuum"] = float(rec["continuum"])
                if rec.get("overflows") is not None:
                    item["overflows"] = int(rec["overflows"])
                if rec.get("pilot_ok") is not None:
                    item["pilot_burst"] = int(rec.get("pilot_burst", 0))
                    item["pilot_seen"] = int(rec.get("pilot_seen", 0))
                    item["pilot_ok"] = int(rec["pilot_ok"])
                    item["pilot_level"] = float(rec.get("pilot_level", 1.0))
                    item["pilot_slope"] = float(rec.get("pilot_slope", 0.0))
                    item["pilot_snr"] = float(rec.get("pilot_snr", 0.0))
                entry["records"].append(item)
            except (ValueError, KeyError, TypeError):
                continue
        return list(entry["records"])


@app.route('/api/sun/position', methods=['GET'])
def api_sun_position():
    """Where the Sun is now, and whether the dish could look at it.

    So the Observe tab can show the target of a solar track rather than asking
    for coordinates it would only ignore - the controller follows the Sun from
    its own ephemeris, and there is nothing for an operator to type.
    """
    from sun_scan import get_sun_altaz
    import horizon_store

    cfg = load_config()
    try:
        alt, az = get_sun_altaz(float(cfg.get("observer_lat", SITE_LAT_DEG)),
                                float(cfg.get("observer_lon", SITE_LON_DEG)),
                                float(cfg.get("observer_elevation", 50)))
    except Exception as exc:                              # noqa: BLE001
        return jsonify({"success": False, "error": str(exc)}), 500
    profile = horizon_store.load_active()
    warning = (horizon_store.horizon_warning(profile, alt, az)
               if profile and cfg.get("respect_local_horizon", True) else None)
    return jsonify({"success": True, "alt_deg": round(float(alt), 2),
                    "az_deg": round(float(az), 2),
                    "up": bool(alt > 0.0), "horizon_warning": warning})


def recording_category(row, attrs) -> str:
    """Which filter a recording is listed under on the Observe tab: 'pulsar',
    'sun_monitor', 'solar' (a booked Sun track), 'drift', 'manual' or
    'spectrum'. A Sun monitor run is told apart by its `sun_monitor`
    attribute (written since 2026-09-27) or, before that, by the name the
    scheduler always gives it - they are routine and outnumber everything."""
    if row.get('plot') == 'pulsar':
        return 'pulsar'
    monitor = attrs.get('sun_monitor')
    if (bool(monitor) if monitor is not None else str(attrs.get('obs_name', '')) == 'Sun monitor'):
        return 'sun_monitor'
    if row.get('plot') == 'solar':
        return 'solar'
    if row.get('plot') == 'drift':
        return 'drift'
    if row.get('mode') == 'manual':
        return 'manual'
    return 'spectrum'


def plot_mode_for(obs, observation_mode) -> str:
    """Which plot a *recording* of this observation gets: 'solar', 'drift' or
    'spectrum'.

    The same rule as live_plot_kind, so the file is drawn the way the run was
    watched. Until 2026-09-14 a solar track's recording was plotted as its
    spectrum - a flat continuum that says nothing - while its live view had
    been flux against the clock; the operator, reasonably, expected the same
    picture from the file. `observation_mode` is the file's own word for what
    the mount did ('track'/'drift'), which decides drift against spectrum.
    """
    if str(observation_mode) == observation_files.PULSAR_MODE:
        return 'pulsar'
    if live_plot_kind(obs) == 'solar':
        return 'solar'
    return 'drift' if str(observation_mode) == 'drift' else 'spectrum'


def live_plot_kind(obs):
    """Which live plot this observation gets, or None for no plot.

    'solar' converts the band power to flux above the atmosphere; 'drift' plots
    antenna temperature against a time axis fixed to the observation's own
    start and stop, so the source's transit through the beam can be watched
    against where it was predicted to fall.

    A drift scan is identified the same way its filename is - by what the mount
    does, not by which box the entry was typed into - so an `altaz` entry gets
    the plot too. It is parked, the sky moves through the beam, and that is a
    drift scan whatever it was called.

    A tracked spectrum gets no live plot. Its band power is meant to be
    constant, so an autoscaled trace of it is a magnified picture of the noise:
    it looks like structure, it is not, and there is nothing to compare it to.
    """
    if (obs.get('coord_system') == 'object'
            and str(obs.get('object_name', '')).lower() == 'sun'):
        return 'solar'
    if observation_files.observation_mode(obs) == 'drift':
        return 'drift'
    return None


def _epoch(stamp):
    """Local naive ISO timestamp to UTC seconds, or None.

    The scheduler writes started_at/ends_at with datetime.now(), so they are
    naive local time and .timestamp() reads them as such - which is what makes
    them comparable with the receiver's time.time() record stamps.
    """
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(str(stamp)).timestamp()
    except (TypeError, ValueError):
        return None


@app.route('/api/observe/live', methods=['GET'])
def api_observe_live():
    """The running observation's band power, in solar flux units.

    Reads the summary the receiver writes beside its HDF5 - one line per
    record - rather than the recording itself, which cannot be opened while it
    is being written. See _append_live_summary in b210_h1_receiver.py.

    The conversion is the stored calibration and nothing new: counts to kelvin
    through the fitted gain, minus the fitted system temperature, then the
    antenna theorem with the *measured* beam. T_sys is subtracted, so what is
    plotted is the source alone. Against the Sun that term is small - a
    thousand kelvin of Sun against three hundred and fifty of system - so an
    error in T_sys moves the flux by a few percent rather than dominating it.

    Reports honestly when it cannot convert: without a calibration for this
    tuning the counts are returned unlabelled, because counts are honestly
    arbitrary and wrong flux units are not.
    """
    import numpy as np
    import rf_calibration
    import tuning
    from observatory import antenna_temperature_to_flux

    # The run in progress if there is one, otherwise the last one to finish.
    # A solar flux curve is the whole record of its run and worth looking at
    # after the Sun has been left, so the plot stays up until the next
    # observation replaces it - which is exactly when it stops being current.
    obs, finished = current_observation, False
    if not obs or not obs.get('output_file'):
        with last_observation_lock:
            obs = last_observation
        finished = True
    if not obs or not obs.get('output_file'):
        return jsonify({'success': False, 'error': 'Nothing is recording'}), 404
    path = os.path.splitext(obs['output_file'])[0] + '.live.jsonl'
    try:
        limit = max(1, min(5000, int(request.args.get('limit', 2000))))
    except (TypeError, ValueError):
        limit = 2000

    records = _live_records(path)
    dropped = 0
    if records:
        # Leave off records contaminated by the flowgraph settle - but in
        # proportion. The first version dropped everything inside LIVE_WARMUP_S
        # of the first record, written when records were 0.1-10 s and the cost
        # was at most a few seconds of trace. At a 60 s integration the same
        # rule discarded the entire first record to remove ~5 s of settle - an
        # 8% contamination of one point, purged by doubling the wait for the
        # first point from one minute to two. Now a record is dropped only
        # when the settle window covers more than a tenth of it: a 10 s solar
        # record still goes (half contaminated, measured 8% low), a 60 s drift
        # record stays, carrying a ~1% dip that is visibly the first point of
        # the run.
        #
        # Record timestamps are the *centre* of the integration, so each record
        # spans [t - tau/2, t + tau/2] and the run started half an integration
        # before the first stamp.
        run_start = records[0]["t"] - records[0].get("tau", 0.0) / 2.0
        warm_end = run_start + LIVE_WARMUP_S
        kept = []
        for r in records:
            tau = max(r.get("tau", 0.0), 1e-9)
            lo, hi = r["t"] - tau / 2.0, r["t"] + tau / 2.0
            overlap = max(0.0, min(warm_end, hi) - max(run_start, lo))
            if overlap / tau > 0.1:
                dropped += 1
            else:
                kept.append(r)
        # Never drop everything: early in a run the warm-up is all there is,
        # and an empty plot would look like a receiver that is not recording.
        if kept:
            records = kept
        else:
            dropped = 0
    # The window the plot's time axis spans, for a drift scan: the observation's
    # own start and stop rather than the extent of the data so far. An axis that
    # grows with the data cannot show how far through a transit is, and rescales
    # under the reader every few seconds; a fixed one shows the scan filling in
    # towards a marked crossing time.
    kind = live_plot_kind(obs)
    t_start, t_end = _epoch(obs.get('started_at')), _epoch(obs.get('ends_at'))
    if t_end is None:
        t_end = _epoch(obs.get('ended_at'))
    window = {'kind': kind, 't_start': t_start, 't_end': t_end}
    if kind == 'drift' and t_start is not None and t_end is not None and t_end > t_start:
        # The moment the source crosses the parked beam. Computed at the start
        # from the grid point the mount was actually parked on, when the
        # controller's model was readable; otherwise the slot's mid-point,
        # which is what the pointing was laid out for and is right to within
        # the mount's quarter-degree rounding.
        crossing = _epoch(obs.get('drift_crossing_time'))
        window['t_transit'] = crossing if crossing is not None else t_start + (t_end - t_start) / 2.0
        window['crossing_offset_deg'] = obs.get('drift_crossing_offset_deg') or None

    # Whether the calibration applies is a property of the tuning, not of the
    # data, so it is decided before the records branch. It used to be hardcoded
    # False in the empty response, which was invisible while an empty response
    # drew nothing - but a drift scan draws its axes while waiting for the
    # first record, and at a 30 s integration that meant a solid minute of a
    # perfectly calibrated instrument labelled "uncalibrated".
    cal = rf_calibration.load_calibration()
    cal_ok, cal_why = rf_calibration.calibration_applies_to(cal, obs_header(obs))

    if not records:
        return jsonify(dict(window, success=True, points=[],
                            calibrated=bool(cal_ok),
                            why='' if cal_ok else cal_why,
                            name=obs.get('name'), finished=finished,
                            note='the receiver has not written a record yet'))

    # The Sun's elevation across the run, for the airmass correction. Sampled at
    # fifty points and interpolated rather than computed per record: elevation
    # moves smoothly, a two-hour run holds thousands of records, and this is
    # recomputed on every poll.
    is_solar = kind == 'solar'
    sun_alt = None
    if is_solar and records and EPHEM_AVAILABLE:
        try:
            t0, t1 = records[0]["t"], records[-1]["t"]
            knots = [t0 + (t1 - t0) * i / 49.0 for i in range(50)]
            obsv = _get_observer()
            alts = []
            for when in knots:
                obsv.date = datetime.utcfromtimestamp(when)
                body = ephem.Sun()
                body.compute(obsv)
                alts.append(math.degrees(float(body.alt)))
            sun_alt = (knots, alts)
        except Exception:                                 # noqa: BLE001
            sun_alt = None

    # Bin the whole run down rather than showing its tail. A short integration
    # makes records fast - 0.1 s gives 36000 an hour - and a plot of the last N
    # of those would silently be a plot of the last three minutes of a
    # three-hour run, which is the worst kind of wrong: it looks complete.
    # Binning keeps the whole run on screen and averages down the noise that
    # the short integration cost in the first place.
    # The pilot's burst records (issue #30) are the transmitter, not the sky.
    pilot_all = list(records)
    records = [r for r in records if not r.get('pilot_burst')]
    if not records:
        records = pilot_all
    group = max(1, int(math.ceil(len(records) / float(limit))))
    # The live trace is a continuum measurement, so where the recording
    # reports the continuum product (fixed instrument) that is what is
    # drawn; a legacy recording's band median stands in for it.
    value = (lambda r: r.get('continuum', r['median']))
    points = []
    overflowed = 0
    for start in range(0, len(records), group):
        chunk = records[start:start + group]
        counts = sum(value(r) for r in chunk) / len(chunk)
        when = chunk[len(chunk) // 2]['t']
        point = {'t': when, 'tau': sum(r['tau'] for r in chunk),
                 'n': len(chunk), 'counts': counts}
        lost = sum(r.get('overflows', 0) for r in chunk)
        if lost:
            point['overflows'] = lost
            overflowed += 1
        # The pilot as applied over the chunk (issue #30): the mean level
        # and slope of the records that saw it, and how many did.
        seen = [r for r in chunk if r.get('pilot_ok')]
        if any('pilot_ok' in r for r in chunk):
            point['pilot_ok'] = len(seen)
            if seen:
                point['pilot_level'] = sum(r['pilot_level'] for r in seen) / len(seen)
                point['pilot_slope'] = sum(r['pilot_slope'] for r in seen) / len(seen)
        if cal_ok:
            t_a = counts / cal['gain_counts_per_k'] - cal['t_sys_k']
            point['t_a_k'] = t_a
            flux = antenna_temperature_to_flux(t_a)
            if sun_alt is not None:
                # Corrected to above the atmosphere, which is what a published
                # index quotes. Applied here and never to the recording - the
                # file keeps what the receiver measured, as it does for the
                # bandpass, the gain and the velocity frame.
                alt = float(np.interp(when, sun_alt[0], sun_alt[1]))
                trans = rf_calibration.atmospheric_transmission(alt)
                if trans and trans == trans and trans > 0.5:
                    point['alt_deg'] = round(alt, 2)
                    point['airmass'] = round(rf_calibration.airmass(alt), 2)
                    point['sfu_measured'] = flux
                    flux = flux / trans
            point['sfu'] = flux
        points.append(point)
    return jsonify(dict(window,
                        success=True, points=points, calibrated=bool(cal_ok),
                        records=len(records), binned=group,
                        warmup_dropped=dropped, warmup_s=LIVE_WARMUP_S,
                        opacity_applied=bool(sun_alt is not None and cal_ok),
                        zenith_opacity=rf_calibration.ZENITH_OPTICAL_DEPTH,
                        why='' if cal_ok else cal_why,
                        name=obs.get('name'),
                        finished=finished,
                        t_sys_k=(cal or {}).get('t_sys_k') if cal_ok else None,
                        # The professional number to read ours against: the
                        # RSTN 1415 MHz local-noon flux for the run's day, from
                        # NOAA SWPC's hourly file (solar_reference). None when
                        # the observatory has no route out or the day is not
                        # in yet; never a wait on the network.
                        reference=(solar_reference.summary_for(records[0]["t"])
                                   if is_solar else None),
                        started_at=obs.get('started_at'),
                        ended_at=obs.get('ended_at'),
                        ends_at=obs.get('ends_at'),
                        pilot=_pilot_summary(pilot_all)))


def _pilot_summary(records):
    """What the pilot (issue #30) did over these live records, for the caption."""
    with_pilot = [r for r in records if 'pilot_ok' in r]
    if not with_pilot:
        return None
    bursts = [r for r in with_pilot if r.get('pilot_burst') == 1]
    science = [r for r in with_pilot if not r.get('pilot_burst')]
    corrected = [r for r in science if r.get('pilot_ok')]
    latest = science[-1] if science else with_pilot[-1]
    last_burst = bursts[-1] if bursts else None
    return {'records': len(with_pilot), 'bursts': len(bursts),
            'bursts_seen': sum(1 for r in bursts if r.get('pilot_seen')),
            'corrected': len(corrected),
            'latest_ok': bool(latest.get('pilot_ok')),
            'latest_level': latest.get('pilot_level'),
            'latest_slope': latest.get('pilot_slope'),
            'last_burst_snr': last_burst.get('pilot_snr') if last_burst else None}


@app.route('/api/pilot/status', methods=['GET'])
def api_pilot_status():
    """The pilot (issue #30): its configuration in force and what the current
    or last recording saw of it, from the live sidecar."""
    import pilot as pilot_mod
    inst = instrument_in_force()
    cfg = inst.get('pilot') or {}
    last = None
    try:
        obs = current_observation if (current_observation and current_observation.get('output_file')) \
            else _load_last_observation()
        path = (obs or {}).get('output_file')
        if path:
            side = os.path.splitext(path)[0] + '.live.jsonl'
            if os.path.exists(side):
                records = []
                with open(side) as fh:
                    for line in fh:
                        try:
                            records.append(json.loads(line))
                        except ValueError:
                            continue
                summary = _pilot_summary(records)
                if summary:
                    summary['file'] = os.path.basename(path)
                    summary['running'] = bool(current_observation and current_observation.get('output_file') == path)
                last = summary
    except Exception as exc:                              # noqa: BLE001
        last = {'error': str(exc)}
    return jsonify({'success': True, 'config': cfg,
                    'description': pilot_mod.describe(cfg), 'last': last})


def _pointing_terms_json():
    """The controller's pointing terms as JSON, for the recording's metadata.

    Empty string when the controller cannot be read: the recording is worth
    more than its provenance, and the reduction falls back to the terms in
    force when it runs, saying so.
    """
    try:
        terms = srt_pointing_terms()
        return json.dumps(terms) if terms else ''
    except Exception as exc:                              # noqa: BLE001
        log.debug("pointing terms unavailable for the recording metadata: %s", exc)
        return ''


def instrument_in_force():
    """The fixed instrument the receiver records with: tuning.fixed_instrument
    with whatever the config overrides (issue #27)."""
    import tuning
    return tuning.fixed_instrument(load_config())


def instrument_for(obs: dict) -> dict:
    """The instrument this entry records with: the one in force, unless the
    entry carries `gain_db_override` (issue #35 - a receiver-gain linearity
    test). Any other per-entry tuning field is ignored, as it always was."""
    import tuning
    cfg = load_config()
    override = obs.get('gain_db_override') if isinstance(obs, dict) else None
    if override not in (None, ''):
        try:
            gain = float(override)
            log.warning("'%s' records at %.0f dB receiver gain by the entry's request "
                        "(gain_db_override) - the calibration will not apply to it",
                        obs.get('name', ''), gain)
            cfg = dict(cfg, receiver_gain_db=gain)
        except (TypeError, ValueError):
            log.warning("Ignoring gain_db_override=%r on '%s': not a number",
                        override, obs.get('name', ''))
    # The pilot (issue #30) is off by default since 2026-09-22 (see
    # pilot.PILOT_DEFAULTS); with it enabled on the Configuration tab it runs
    # for every observation unless the entry asks for it off.
    if isinstance(obs, dict) and obs.get('pilot_off'):
        log.info("'%s' records with the pilot off by the entry's request", obs.get('name', ''))
        cfg = dict(cfg, receiver_pilot_enabled=False)
    return tuning.fixed_instrument(cfg)


def tuning_instrument_keys():
    import tuning
    return set(tuning.INSTRUMENT_KEYS) | {"pilot_enabled", "pilot_burst_interval_s",
                                          "pilot_max_duty_cycle", "pilot_burst_amplitude",
                                          "pilot_tx_gain_db", "pilot_tone_amplitude"}


def obs_header(obs=None):
    """The tuning fields calibration_applies_to needs, for any observation.

    The observation's own header is inside the HDF5, which can be busy while
    it records, so the values come from the instrument the receiver was told
    to use: the one in force, unless the entry overrides the receiver gain
    (`gain_db_override`, issue #35). Until 2026-09-25 this always took the
    instrument in force, so a 10 dB linearity drift was converted on the live
    plot with the 20 dB gain: the baseline came out negative and the Sun 100x
    too small, while the receiver itself had rightly written counts.
    """
    inst = instrument_for(obs) if isinstance(obs, dict) else instrument_in_force()
    return {'center_freq_hz': inst['lo_hz'],
            'sample_rate_hz': inst['sample_rate_hz'],
            'gain_db': inst['gain_db'],
            'h1_band_hz': inst['h1_band_hz'],
            'continuum_band_hz': inst['continuum_band_hz']}


def _observation_info(filename):
    """What the plot and the fit need to know about one recording, from the
    file itself rather than from the session's memory of it.

    `filename` is a basename inside the observations folder; anything else
    is refused, so a URL cannot reach outside it. The recording's own
    attributes supply the name, the coordinate system and the mode - the
    same facts last_observation carries for the run that just finished, so
    either source can drive the same code.
    """
    from observation_plot import open_readonly
    folder = observations_folder()
    path = os.path.realpath(os.path.join(folder, os.path.basename(filename or '')))
    if not filename or os.path.dirname(path) != folder or not os.path.isfile(path):
        raise ValueError('no such recording: %s' % filename)
    with open_readonly(path) as hf:
        a = dict(hf.attrs)
    info = {'output_file': path,
            'name': str(a.get('obs_name', os.path.basename(path))),
            'coord_system': str(a.get('coord_system', '')),
            'object_name': str(a.get('object_name', '')),
            'comment': str(a.get('comment', '')),
            'duration_minutes': a.get('duration_minutes')}
    mode = a.get('observation_mode')
    if mode is None:
        mode = observation_files.observation_mode(info)
    info['mode'] = plot_mode_for(info, str(mode))
    try:
        info['transit_minutes'] = (float(a['duration_minutes']) / 2.0
                                   if info['mode'] == 'drift' else None)
    except (KeyError, TypeError, ValueError):
        info['transit_minutes'] = None
    return info


H1_LINE_HZ = 1420405751.768


def _velocity_frame_text(attrs, stamps):
    """The velocity-frame sentence the spectrum plot carries, for the details
    table: LSR with the offsets applied at the mid-time, or topocentric."""
    import observation_plot
    import rf_calibration
    try:
        if len(stamps):
            mid = datetime.fromtimestamp(float(np.mean([stamps[0], stamps[-1]])),
                                         tz=timezone.utc)
        else:
            mid = None
        lsr = observation_plot.lsr_offset_km_s(attrs, mid) if mid is not None else None
        cal, _, _ = rf_calibration.calibration_for(attrs)
        clock = rf_calibration.trustworthy_velocity_shift(cal, attrs) if cal else None
        return observation_plot.velocity_frame_note(lsr, clock, mid)
    except Exception as exc:                              # noqa: BLE001
        return "velocity frame unknown (%s)" % exc


def _recording_details(path):
    """The facts about a recording that decide what can be done with it.

    Read from the file: tuning (sky centre, LO, sample rate, the band it
    spans), whether the H I line is in that band and where the fit window
    lies, the spectral geometry, the calibration state, the pointing and the
    comment. The point is to have these beside the plot, so a question like
    "did the recorded band overlap the line at that tuning?" is answered by
    looking rather than by arithmetic.
    """
    import drift_fit
    from observation_plot import open_readonly
    with open_readonly(path) as hf:
        a = dict(hf.attrs)
        if 'power' in hf and 'spectra_kelvin' not in hf and 'spectra_linear' not in hf:
            # A pulsar-mode filterbank: rows of channel power, no spectra.
            freq = np.asarray(hf['frequency_hz'][:], float)
            marks = np.asarray(hf['time_marks'][:]) if 'time_marks' in hf else np.empty((0, 2))
            om = np.asarray(hf['overflow_marks'][:]) if 'overflow_marks' in hf else np.empty((0, 2))
            n_rows, n_ch = hf['power'].shape
            dt = float(a.get('dt_s', 0.0))
            fnum = lambda k: float(a[k]) if a.get(k) is not None else None
            chan_w = (float(np.median(np.diff(np.sort(freq)))) if len(freq) > 1
                      else (float(a.get('channel_width_hz') or a.get('sample_rate_hz') or 0) or None))
            return {'mode': 'pulsar', 'filename': os.path.basename(path),
                    'name': str(a.get('obs_name', '')), 'coord_system': str(a.get('coord_system', '')),
                    'created': str(a.get('created_utc', '')),
                    'pulsar_name': str(a.get('pulsar_name', '')),
                    'pulsar_period_s': fnum('pulsar_period_s'), 'pulsar_dm': fnum('pulsar_dm'),
                    'rows': int(n_rows), 'channels': int(n_ch), 'dt_ms': 1e3 * dt,
                    'duration_s': dt * int(n_rows),
                    'band_mhz': ([float((freq.min() - chan_w / 2) / 1e6), float((freq.max() + chan_w / 2) / 1e6)]
                                 if chan_w else None),
                    'channel_mhz': chan_w / 1e6 if chan_w else None,
                    'lo_mhz': (fnum('center_freq_hz') or 0) / 1e6 or None,
                    'sample_rate_mhz': (fnum('sample_rate_hz') or 0) / 1e6 or None,
                    'overflows_total': int(om[:, 1].sum()) if len(om) else 0,
                    'time_marks': int(len(marks)),
                    'homed_first': bool(a.get('homed_first', 0)),
                    'gain_db': fnum('gain_db'), 'sdr_type': str(a.get('sdr_type', '')), 'units': 'counts'}
        name = 'spectra_kelvin' if 'spectra_kelvin' in hf else 'spectra_linear'
        n_rec, n_ch = hf[name].shape
        freq = hf['frequency_hz'][:]
        taus = hf['integration_times'][:] if 'integration_times' in hf else []
        stamps = hf['timestamps'][:] if 'timestamps' in hf else []
        # The continuum product, where the file has one (fixed instrument).
        wide_freq = hf['frequency_hz_wide'][:] if 'frequency_hz_wide' in hf else None
        wide_units = str(a.get('spectra_wide_units', '')) if wide_freq is not None else ''
        overflows_total = int(np.asarray(hf['overflows'][:]).sum()) if 'overflows' in hf else None
    f = lambda k, d=None: (float(a[k]) if k in a and a[k] is not None else d)
    lo_hz, sr = f('center_freq_hz'), f('sample_rate_hz')
    sky_hz = f('sky_center_freq_hz', lo_hz)
    band = (float(freq.min()), float(freq.max())) if len(freq) else (None, None)
    # The continuum window is measured on the wide product; a recording
    # without one has no continuum window.
    if wide_freq is not None and a.get('continuum_band_hz') is not None:
        win_lo, win_hi, _ = drift_fit._band_window(a, wide_freq)
    else:
        win_lo = win_hi = None
    line_in_band = band[0] is not None and band[0] <= H1_LINE_HZ <= band[1]
    line_in_window = win_lo is not None and win_lo <= H1_LINE_HZ <= win_hi
    mode = a.get('observation_mode')
    if mode is None:
        mode = observation_files.observation_mode({'coord_system': str(a.get('coord_system', ''))})
    d = {
        'filename': os.path.basename(path),
        'name': str(a.get('obs_name', '')), 'comment': str(a.get('comment', '')),
        'mode': str(mode), 'coord_system': str(a.get('coord_system', '')),
        'coord1_deg': f('coord1_deg'), 'coord2_deg': f('coord2_deg'),
        'drift_frame': str(a.get('drift_frame', '')),
        'drift_alt': f('drift_alt'), 'drift_az': f('drift_az'),
        'drift_drive_alt': f('drift_drive_alt'), 'drift_drive_az': f('drift_drive_az'),
        'drift_crossing_time': str(a.get('drift_crossing_time', '')),
        'drift_crossing_offset_deg': f('drift_crossing_offset_deg'),
        'created': str(a.get('created', '')),
        'records': int(n_rec), 'channels': int(n_ch),
        'integration_s': (float(np.median(taus)) if len(taus) else f('nominal_integration_time')),
        'sky_center_mhz': sky_hz / 1e6 if sky_hz else None,
        'lo_mhz': lo_hz / 1e6 if lo_hz else None,
        'sample_rate_mhz': sr / 1e6 if sr else None,
        'band_mhz': [band[0] / 1e6, band[1] / 1e6] if band[0] is not None else None,
        'fit_window_mhz': [win_lo / 1e6, win_hi / 1e6] if win_lo is not None else None,
        'channel_khz': (sr / n_ch / 1e3) if sr and n_ch else None,
        'h1_line_mhz': H1_LINE_HZ / 1e6,
        'h1_in_band': bool(line_in_band), 'h1_in_fit_window': bool(line_in_window),
        'h1_offset_from_lo_mhz': ((H1_LINE_HZ - lo_hz) / 1e6) if lo_hz else None,
        # Which frame the spectrum's velocity axis is drawn in, in words.
        'velocity_frame': _velocity_frame_text(a, stamps),
        # Fixed-instrument recordings: both products, their bands, and
        # whether any samples were lost (issue #27).
        'products': (['h1', 'wide'] if wide_freq is not None else ['h1']),
        'h1_band_mhz': ([float(a['h1_band_hz'][0]) / 1e6, float(a['h1_band_hz'][1]) / 1e6]
                        if a.get('h1_band_hz') is not None else None),
        'continuum_band_mhz': ([float(a['continuum_band_hz'][0]) / 1e6,
                                float(a['continuum_band_hz'][1]) / 1e6]
                               if a.get('continuum_band_hz') is not None else None),
        'wide_channels': (int(len(wide_freq)) if wide_freq is not None else None),
        'wide_units': wide_units or None,
        'overflows_total': overflows_total,
        'gain_db': f('gain_db'), 'sdr_type': str(a.get('sdr_type', '')),
        'units': str(a.get('spectra_units', 'K' if name == 'spectra_kelvin' else 'counts')),
        'applied_gain_counts_per_k': f('applied_gain_counts_per_k'),
        'applied_t_sys_k': f('applied_t_sys_k'),
    }
    return d


@app.route('/api/observe/info', methods=['GET'])
def api_observe_info():
    """Recording details for the chosen file, for the table beside the plot."""
    import numpy as np  # noqa: F401  (used by _recording_details through the module)
    chosen = request.args.get('file')
    try:
        info = _observation_info(chosen)
        return jsonify({'success': True, 'details': _recording_details(info['output_file'])})
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    except (OSError, BlockingIOError) as exc:
        return jsonify({'success': False, 'error': 'the recording is locked (still '
                        'being written?): %s' % exc}), 409


@app.route('/api/observe/download', methods=['GET'])
def api_observe_download():
    """The chosen recording, as a file. Same containment as everything else
    that takes ?file=: a basename inside the observations folder, or 404."""
    from flask import send_file
    try:
        info = _observation_info(request.args.get('file'))
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    return send_file(info['output_file'], as_attachment=True,
                     download_name=os.path.basename(info['output_file']),
                     mimetype='application/x-hdf5', max_age=0)


@app.route('/api/observations', methods=['GET'])
def api_observations():
    """Every recording in the observations folder, newest first.

    Read from the files' own attributes so what is listed is what is there -
    the session's last_observation is one entry among them, marked so the
    page can select it by default. A file the receiver is still writing
    cannot be opened (the HDF5 lock) and is listed as recording.
    """
    from observation_plot import open_readonly
    folder = observations_folder()
    live = os.path.realpath(current_observation['output_file']) \
        if current_observation and current_observation.get('output_file') else None
    rows = []
    for name in os.listdir(folder):
        if not name.lower().endswith(('.h5', '.hdf5')):
            continue
        path = os.path.join(folder, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        row = {'filename': name, 'size_bytes': st.st_size,
               'mtime': datetime.fromtimestamp(st.st_mtime).isoformat(timespec='seconds'),
               'recording': False}
        try:
            with open_readonly(path) as hf:
                a = dict(hf.attrs)
            # Recording, and readable: the file is in SWMR mode, so the page
            # can plot what has arrived so far.
            row['recording'] = os.path.realpath(path) == live
            row.update(name=str(a.get('obs_name', '')),
                       comment=str(a.get('comment', '')),
                       coord_system=str(a.get('coord_system', '')),
                       # A pulsar file stamps its start as created_utc.
                       created=str(a.get('created') or a.get('created_utc') or ''),
                       units=str(a.get('spectra_units', '')))
            mode = a.get('observation_mode')
            row['mode'] = str(mode) if mode is not None else \
                observation_files.observation_mode(row)
            # How Plot Result will draw it - the same rule, so the page can
            # offer only the buttons that apply (the dB scale is honoured by
            # the solar and drift plots alone).
            row['plot'] = plot_mode_for({'coord_system': row['coord_system'],
                                         'object_name': str(a.get('object_name', ''))}, row['mode'])
            row['category'] = recording_category(row, a)
        except (OSError, BlockingIOError, RuntimeError):
            # Being written by a receiver from before SWMR: not readable yet.
            row.update(name='', comment='', coord_system='', created='',
                       units='', mode='', recording=True, locked=True)
        rows.append(row)
    # By the recording's own creation stamp where it has one - it survives a
    # rename or a copy, and two files written in the same second tie on
    # mtime - falling back to the file's modification time.
    rows.sort(key=lambda r: r.get('created') or r['mtime'], reverse=True)
    with last_observation_lock:
        last = (os.path.basename(last_observation['output_file'])
                if last_observation and last_observation.get('output_file') else None)
    return jsonify({'success': True, 'observations': rows, 'last': last})


# One plot at a time. matplotlib's pyplot is not safe across request threads,
# and two plots share last_observation.png - and, for a pulsar recording, the
# .tim file and the profile cache. On 2026-09-27 two clicks of Plot Result ran
# two 16 h pulsar plots at once, and a restart during them hung the old
# process with its port closed. A second click now waits for the first.
observe_plot_lock = threading.Lock()

# The PDF drawn beside each kind of plot the Observe tab shows - kind ->
# (path, name to download it as) - so "Download PDF" gives the figure on the
# screen without drawing it again (a 16 h pulsar fold is 25 s).
observe_pdfs = {}


# A drawn plot is kept, keyed by everything it depends on, and served again
# when nothing has changed (2026-10-16): a 16 h pulsar run costs about half a
# minute of folding each time it is drawn. The key is the recording (path,
# size, mtime - a live one changes every record, so it never matches), the
# plot's options, the code as the scheduler loaded it (fingerprinted once at
# start, which is the code that draws), the calibration files a plot applies
# and, for a pulsar plot, the whole timing folder, since its stacked profile
# and residuals come from every other night.
PLOT_CACHE_DIR = os.path.join(_SCRIPT_DIR, 'data', 'plot_cache')
OBSERVE_PLOT_PNG = os.path.join(_SCRIPT_DIR, 'data', 'last_observation.png')
PLOT_CACHE_MAX = 200
PLOT_CACHE_LIVE_S = 120          # a recording written to this recently is live: not stored
_PLOT_DEPENDS = ('gain_calibration.json', 'bandpass_template.json', 'bandpass_template_wide.json',
                 'beam_calibration.json', 'scallop_reference.json', 'pointing_model.json',
                 'horizon_profile.json', 'ad9361_chain.json',
                 os.path.join('data', 'solar_reference_history.json'))
# A pulsar plot reads only the T_sys and the beam (radiometer_scale, for a
# file older than its own cal_* attributes), the template and the timing
# folder. Keyed on the whole list, the morning's pre-rendered plot was lost
# within the day: the solar reference is rewritten up to hourly and the
# carried scallop parameters by any Sun plot (found 2026-11-04).
_PULSAR_PLOT_DEPENDS = ('gain_calibration.json', 'beam_calibration.json')
_PULSAR_PLOT_DIRS = ('pulsar_timing', 'pulsar_templates')


def _code_fingerprint() -> str:
    import hashlib
    h = hashlib.sha256()
    for folder in (_SCRIPT_DIR, os.path.join(_SCRIPT_DIR, '..', 'astro_simulator')):
        for path in sorted(glob.glob(os.path.join(folder, '*.py'))):
            h.update(os.path.basename(path).encode())
            try:
                with open(path, 'rb') as fh:
                    h.update(fh.read())
            except OSError:
                pass
    return h.hexdigest()[:16]


PLOT_CODE_FINGERPRINT = _code_fingerprint()


def plot_cache_key(path: str, mode: str, name: str, transit_minutes, log_y: bool) -> str:
    import hashlib
    parts = [PLOT_CODE_FINGERPRINT, os.path.realpath(path), str(mode), str(name),
             repr(transit_minutes), str(bool(log_y))]
    depends = _PULSAR_PLOT_DEPENDS if mode == 'pulsar' else _PLOT_DEPENDS
    files = [path] + [os.path.join(_SCRIPT_DIR, f) for f in depends]
    if mode == 'pulsar':
        for d in _PULSAR_PLOT_DIRS:
            files += sorted(glob.glob(os.path.join(_SCRIPT_DIR, d, '**', '*'), recursive=True))
    for f in files:
        try:
            st = os.stat(f)
        except OSError:
            continue
        if os.path.isfile(f):
            parts.append('%s:%d:%d' % (os.path.relpath(f, _SCRIPT_DIR), st.st_size, st.st_mtime_ns))
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()[:24]


def _plot_cache_store(key: str, png: str, pdf: str) -> None:
    os.makedirs(PLOT_CACHE_DIR, exist_ok=True)
    shutil.copyfile(png, os.path.join(PLOT_CACHE_DIR, key + '.png'))
    if os.path.exists(pdf):
        shutil.copyfile(pdf, os.path.join(PLOT_CACHE_DIR, key + '.pdf'))
    entries = sorted(glob.glob(os.path.join(PLOT_CACHE_DIR, '*.png')), key=os.path.getmtime)
    for old in entries[:max(0, len(entries) - PLOT_CACHE_MAX)]:
        for f in (old, os.path.splitext(old)[0] + '.pdf'):
            try:
                os.remove(f)
            except OSError:
                pass


@app.route('/api/observe/plot', methods=['GET'])
def api_observe_plot():
    """Render the last finished observation to a PNG.

    Drawn on demand rather than when the observation ends: the run may finish
    with nobody watching, and a plot nobody asked for is one more thing to keep
    in step with the file.
    """
    import observation_plot
    # ?file=<basename> picks any recording in the folder; without it, the
    # run that most recently finished.
    chosen = request.args.get('file')
    if chosen:
        try:
            info = _observation_info(chosen)
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 404
    else:
        with last_observation_lock:
            if last_observation is None:
                return jsonify({'success': False,
                                'error': 'No observation has finished yet'}), 404
            info = dict(last_observation)
    out = OBSERVE_PLOT_PNG
    pdf = os.path.splitext(out)[0] + '.pdf'
    os.makedirs(os.path.dirname(out), exist_ok=True)
    log_y = request.args.get('log') in ('1', 'true', 'yes')
    from flask import send_file
    pdf_name = (os.path.splitext(os.path.basename(info['output_file']))[0]
                + ('_db' if log_y else '') + '.pdf')
    plot_args = (info['output_file'], info.get('mode', 'spectrum'), info.get('name', ''),
                 info.get('transit_minutes'), log_y)
    try:
        key = plot_cache_key(*plot_args)
    except OSError:
        key = None
    if key:
        cached = os.path.join(PLOT_CACHE_DIR, key + '.png')
        if os.path.exists(cached):
            cpdf = os.path.join(PLOT_CACHE_DIR, key + '.pdf')
            if os.path.exists(cpdf):
                observe_pdfs['plot'] = (cpdf, pdf_name)
            resp = send_file(cached, mimetype='image/png')
            resp.headers['X-Plot-Cache'] = 'hit'
            return resp
    try:
        with observe_plot_lock:
            observation_plot.plot_observation(
                info['output_file'], out, name=info.get('name', ''),
                mode=info.get('mode', 'spectrum'),
                transit_minutes=info.get('transit_minutes'),
                # ?log=1: a total-power panel on a log axis, for sidelobes.
                log_y=log_y, pdf_path=pdf)
            observe_pdfs['plot'] = (pdf, pdf_name)
    except FileNotFoundError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    except (RuntimeError, ValueError) as exc:
        # Still recording, no spectra, or no h5py/matplotlib - all things the
        # operator can act on, so the reason goes back rather than a 500.
        return jsonify({'success': False, 'error': str(exc)}), 409
    except Exception as exc:
        log.error("Observation plot failed: %s", exc, exc_info=True)
        return jsonify({'success': False, 'error': str(exc)}), 500
    try:
        live = time.time() - os.path.getmtime(info['output_file']) < PLOT_CACHE_LIVE_S
        if not live:
            # keyed after drawing: drawing a Sun track can itself update the
            # carried scallop parameters, a dependency
            _plot_cache_store(plot_cache_key(*plot_args), out, pdf)
    except OSError as exc:
        log.warning("Plot cache: %s", exc)
    resp = send_file(out, mimetype='image/png')
    resp.headers['X-Plot-Cache'] = 'miss'
    return resp


@app.route('/api/observe/presto', methods=['POST'])
def api_observe_presto():
    """Fold a pulsar recording with PRESTO's prepfold, as an independent check
    on our own fold (pulsar_fold.presto_fold). Exported to .fil and folded
    in data/presto/, at the lowest CPU priority; the .fil is kept and reused
    until the recording changes. prepfold's significance is a reduced chi^2
    of the whole profile, far lower than our matched S/N for a pulse one bin
    wide - quote each tool's number as its own."""
    import pulsar_fold
    chosen = (request.get_json(silent=True) or {}).get('file')
    try:
        info = _observation_info(chosen)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    if info.get('mode') != 'pulsar':
        return jsonify({'success': False, 'error': 'PRESTO folds pulsar recordings only'}), 400
    if not os.path.exists(os.path.join(pulsar_fold.PRESTO_BIN, 'prepfold')):
        return jsonify({'success': False, 'error': 'PRESTO is not installed (%s)' % pulsar_fold.PRESTO_BIN}), 500
    out_dir = os.path.join(_SCRIPT_DIR, 'data', 'presto')
    try:
        with observe_plot_lock:                           # PRESTO writes the same .fil a plot may be reading
            png, summary = pulsar_fold.presto_fold(info['output_file'], out_dir)
    except Exception as exc:                              # noqa: BLE001
        log.error("PRESTO fold of %s failed: %s", chosen, exc)
        return jsonify({'success': False, 'error': str(exc)}), 500
    log.info("PRESTO fold of %s: P_topo %.9f s, reduced chi2 %s", chosen, summary['p_topo_s'],
             summary.get('reduced_chi2'))
    return jsonify({'success': True, 'summary': {k: v for k, v in summary.items() if k != 'png'},
                    'plot': os.path.basename(png)})


@app.route('/api/observe/pdf', methods=['GET'])
def api_observe_pdf():
    """The plot on the Observe tab as a PDF, to download: ?kind=plot (a
    recording) or fit, the PDF saved beside the PNG last drawn; ?kind=presto
    with ?name=<the .pfd.png shown>, prepfold's own PostScript converted.
    Vector lines and text; the image panels (our sub-integrations, prepfold's
    greyscales) stay rasters inside it."""
    from flask import send_file
    kind = request.args.get('kind', 'plot')
    if kind == 'presto':
        import pulsar_fold
        name = os.path.basename(request.args.get('name', ''))
        png = os.path.join(_SCRIPT_DIR, 'data', 'presto', name)
        ps = png[:-len('.png')] + '.ps' if name.endswith('.pfd.png') else ''
        if not ps or not os.path.isfile(ps):
            return jsonify({'success': False, 'error': 'no PRESTO plot to convert'}), 404
        pdf = ps[:-len('.ps')] + '.pdf'
        if not os.path.exists(pdf) or os.path.getmtime(pdf) < os.path.getmtime(ps):
            env = dict(os.environ, PATH=os.environ.get('PATH', '') + os.pathsep + pulsar_fold.PRESTO_BIN)
            # -dEPSCrop: PGPLOT writes EPS; the page auto-rotates to landscape
            res = subprocess.run(['ps2pdf', '-dEPSCrop', ps, pdf], capture_output=True, text=True,
                                 timeout=60, env=env)
            if res.returncode != 0 or not os.path.exists(pdf):
                return jsonify({'success': False, 'error': 'ps2pdf failed: %s'
                                % (res.stderr or res.stdout)[-300:]}), 500
        return send_file(pdf, as_attachment=True, mimetype='application/pdf', max_age=0,
                         download_name=name.split('_prepfold')[0] + '_prepfold.pdf')
    entry = observe_pdfs.get(kind)
    if not entry or not os.path.isfile(entry[0]):
        return jsonify({'success': False, 'error': 'draw the plot first'}), 404
    return send_file(entry[0], as_attachment=True, mimetype='application/pdf', max_age=0,
                     download_name=entry[1])


@app.route('/api/observe/presto/plot', methods=['GET'])
def api_observe_presto_plot():
    from flask import send_file
    name = os.path.basename(request.args.get('name', ''))
    path = os.path.join(_SCRIPT_DIR, 'data', 'presto', name)
    if not name.endswith('.png') or not os.path.isfile(path):
        return jsonify({'success': False, 'error': 'no such plot'}), 404
    return send_file(path, mimetype='image/png', max_age=0)


@app.route('/api/simulator/realise', methods=['POST'])
def api_simulator_realise():
    """Point the telescope at what the simulator is simulating.

    Deliberately a narrow endpoint rather than a general /api/controller/<path>
    proxy. Serving the simulator from this origin already hands that page the
    scheduler's authority; forwarding arbitrary paths would hand it the whole
    unauthenticated controller API as well, including the drive and
    configuration endpoints. This exposes the two commands Realise means, with
    their arguments validated here.

    Both come from astro_simulator.py's Realise button, which keeps this
    capability on the desktop:
      H I map     - track the galactic coordinate.
      continuum   - a drift scan: tracking off, parked where the source will be
                    half a scan from now, so it crosses beam centre at the
                    middle of the scan.
    """
    body = request.json or {}
    try:
        glon = float(body.get('l'))
        glat = float(body.get('b'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'l and b must be numbers'}), 400
    if not (math.isfinite(glon) and math.isfinite(glat)):
        return jsonify({'success': False, 'error': 'l and b must be finite'}), 400

    mode = body.get('mode', 'hi')
    if mode not in ('hi', 'cont'):
        return jsonify({'success': False, 'error': f'unknown mode {mode!r}'}), 400

    glon = glon % 360.0
    glat = max(-90.0, min(90.0, glat))

    # Hand the receiver settings to the Observe tab whichever branch runs, and
    # before either commands anything: the point of Realise is that the real
    # observation is set up like the simulated one, and that should not depend
    # on the telescope having been reachable at that moment. A target that is
    # below the horizon right now is the clearest case - the pointing is
    # refused, and the settings are exactly what is wanted on the Observe tab
    # to book it for a time when it is up. Every reply from here on says the
    # copy happened, so the page reports it rather than inferring it.
    _record_observe_params(body, glon, glat, mode)

    if mode == 'hi':
        log.info("Realise: tracking galactic l=%.3f deg b=%.3f deg", glon, glat)
        result = srt_api_call('/track/galactic',
                              {'l': round(glon, 3), 'b': round(glat, 3)})
        if result is None:
            return jsonify({'params_copied': True, 'success': False,
                            'error': 'SRT controller not reachable'}), 502
        return jsonify({'params_copied': True, 'success': True, 'action': 'track',
                        'l': glon, 'b': glat, 'controller': result})

    if not EPHEM_AVAILABLE:
        return jsonify({'params_copied': True, 'success': False,
                        'error': 'PyEphem is unavailable, so the drift-scan '
                                 'pointing cannot be computed'}), 501
    try:
        minutes = float(body.get('scan_minutes', 240.0))
    except (TypeError, ValueError):
        minutes = 240.0
    if not math.isfinite(minutes):
        minutes = 240.0
    minutes = max(2.0, min(1435.0, minutes))

    transit = datetime.now() + timedelta(minutes=minutes / 2.0)
    pointing = compute_drift_pointing('galactic', glon, glat, transit)
    if pointing is None:
        return jsonify({'params_copied': True, 'success': False,
                        'error': 'drift pointing could not be computed'}), 500
    alt, az = pointing
    # The controller enforces its own observing horizon and mount limits and
    # says why it refused; this only rejects what is unambiguously pointless,
    # so that "below the horizon in half a scan" reads as that rather than as a
    # controller error.
    if alt <= 0.0:
        return jsonify({'params_copied': True, 'success': False,
                        'error': f'the drift-scan start is below the horizon '
                                 f'(alt {alt:.1f} deg) - not sent'}), 400

    log.info("Realise: drift scan of galactic l=%.3f deg b=%.3f deg - parking "
             "at alt %.2f deg az %.2f deg, transit in %.0f min",
             glon, glat, alt, az, minutes / 2.0)
    srt_api_call('/tracking/enable', {'enable': 0})
    result = srt_api_call('/direct', {'alt': round(alt, 2), 'az': round(az, 2)})
    if result is None:
        return jsonify({'params_copied': True, 'success': False,
                        'error': 'SRT controller not reachable'}), 502
    return jsonify({'params_copied': True, 'success': True, 'action': 'drift',
                    'l': glon, 'b': glat, 'alt': alt, 'az': az,
                    'transit_minutes': minutes / 2.0, 'controller': result})


@app.route('/api/schedule', methods=['GET'])
def get_schedule():
    return jsonify(load_schedule())


# Per-entry tuning fields from before the fixed instrument (issue #27).
_RETIRED_TUNING_KEYS = ('center_freq_mhz', 'bandwidth_mhz', 'channels', 'gain_db')


def _store_schedule(schedule):
    """Trim, check for clashes, and save. Returns (notes, clashes).

    Saves only when there are no clashes. Shared by POST /api/schedule and by
    the simulator's Schedule button, so an entry arriving by either route
    gets the same horizon trim and the same refusal.
    """
    # Trim each window to the part where the target clears the measured
    # horizon, before the clash check - two observations that no longer
    # overlap once trimmed are not a clash, and one that has been trimmed into
    # a clash is one. Done here rather than in the browser so it holds for
    # anything that posts a schedule, and because the horizon profile lives on
    # this side. Idempotent: re-saving an already-trimmed entry changes
    # nothing, which is what makes rewriting the stored times safe.
    notes = []
    for obs in schedule if isinstance(schedule, list) else []:
        # The tuning is the fixed instrument's (issue #27). Entries saved
        # before it, or posted by a stale tab, still carry their own; strip
        # them so nothing downstream can mistake them for a choice.
        for key in _RETIRED_TUNING_KEYS:
            obs.pop(key, None)
        if not isinstance(obs, dict):
            continue
        before = (obs.get('start_time'), obs.get('duration_minutes'))
        try:
            apply_horizon_trim(obs)
        except Exception as exc:                          # noqa: BLE001
            log.warning("Could not check %s against the horizon: %s",
                        obs.get('name'), exc)
            continue
        if obs.get('horizon_blocked'):
            notes.append("%s: %s" % (obs.get('name', 'observation'),
                                     obs.get('horizon_note')))
            log.warning("Local horizon: %s will not run - %s",
                        obs.get('name'), obs.get('horizon_note'))
        elif (obs.get('start_time'), obs.get('duration_minutes')) != before:
            notes.append("%s: %s" % (obs.get('name', 'observation'),
                                     obs.get('horizon_note')))
            log.info("Local horizon: %s %s", obs.get('name'),
                     obs.get('horizon_note'))

    # Stored in chronological order, so every reader - the page, the log at
    # startup, anyone opening the JSON - sees the bookings in the order they
    # will run. Undated or untimed entries go last, in the order given.
    if isinstance(schedule, list):
        schedule.sort(key=_schedule_order)
    clashes = find_clashes(schedule)
    if not clashes:
        save_schedule(schedule)
    return notes, clashes


def _schedule_order(obs):
    """Sort key: start datetime, with entries that have none at the end."""
    try:
        return (0, datetime.strptime('%s %s' % (obs.get('start_date'), obs.get('start_time')),
                                     '%Y-%m-%d %H:%M'))
    except (TypeError, ValueError):
        return (1, datetime.max)


def _validate_schedule_payload(body):
    """An error string if the posted schedule is the wrong shape, else None.

    Without this a malformed entry raises deep inside the scheduler thread,
    far from the POST that caused it (S13): a non-list body throws in
    find_clashes, and a string duration_minutes becomes a string end time that
    raises TypeError on every scheduler tick.
    """
    if not isinstance(body, list):
        return "schedule must be a list of observations"
    for i, obs in enumerate(body):
        if not isinstance(obs, dict):
            return "observation %d is not an object" % i
        dm = obs.get("duration_minutes")
        if dm is not None and (isinstance(dm, bool) or not isinstance(dm, (int, float))):
            return "observation %d: duration_minutes must be a number" % i
        for key in ("name", "start_time", "start_date", "coord_system"):
            v = obs.get(key)
            if v is not None and not isinstance(v, str):
                return "observation %d: %s must be text" % (i, key)
    return None


@app.route('/api/schedule', methods=['POST'])
def post_schedule():
    schedule = request.json
    shape_error = _validate_schedule_payload(schedule)
    if shape_error:
        return jsonify({'success': False, 'error': shape_error}), 400
    notes, clashes = _store_schedule(schedule)
    if clashes:
        return jsonify({'success': False, 'error': f'Schedule has clashing observations: {clashes}'}), 400
    # Hand back what was actually stored. The trim may have moved the times
    # just posted, and a client that keeps showing what it *sent* is showing a
    # schedule that will not run - which is exactly what happened: the alert
    # announced a trim while the list and the edit window went on displaying
    # 06:00 for an entry stored as 09:42.
    return jsonify({'success': True, 'horizon_notes': notes,
                    'schedule': schedule})


SIMULATOR_COMMENT = "Observation set via the Simulator"


# A booking from the simulator starts no sooner than this many seconds ahead,
# rounded up to the whole minute: the scheduler thread polls every 30 s and
# needs more than a minute of slot left when it looks.
SIMULATOR_LEAD_S = 45
SIMULATOR_MIN_SPECTRUM_MIN = 2


def _next_whole_minute(when: datetime) -> datetime:
    """`when` rounded up to the next whole minute (unchanged if already one)."""
    floored = when.replace(second=0, microsecond=0)
    return floored if floored == when else floored + timedelta(minutes=1)


def _simulator_epoch(stamp):
    """The simulator's clock as naive local time - the schedule's frame.

    The page sends its clock as UTC ISO (pinned or live). Missing or
    unparseable means now.
    """
    try:
        when = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.astimezone().replace(tzinfo=None)
    except (TypeError, ValueError):
        return datetime.now()


@app.route('/api/simulator/schedule', methods=['POST'])
def api_simulator_schedule():
    """Turn what the simulator is showing into a schedule entry.

    The page's Schedule button. Where Realise commanded the telescope now,
    this books the observation: the pointing, the receiver settings and the
    mode become an entry exactly as the schedule form would have made it,
    with the comment saying where it came from. Nothing moves.

    Times come from the simulator's own clock, which may be pinned to another
    moment - that is the point of pinning it. Both modes *start at that
    moment*: a tracked spectrum runs for the simulator's integration time; a
    drift scan runs for the scan length, parked where the target will be at
    the mid-point, so the source crosses beam centre half a scan in - which
    is what the simulator's drift panel draws. The first version centred a
    drift scan on the target's next meridian transit instead, on the grounds
    that transit is the classical geometry; with the clock live that booked
    tomorrow morning for a scan asked for now, and the scheduler's drift
    machinery has never needed transit - it parks for any T. A transit-centred
    scan is still one click away: pin the clock to transit minus half a scan.
    The entry then goes through the same trim and clash check as any other
    save.
    """
    body = request.json or {}
    try:
        glon = float(body.get('l'))
        glat = float(body.get('b'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'l and b must be numbers'}), 400
    if not (math.isfinite(glon) and math.isfinite(glat)):
        return jsonify({'success': False, 'error': 'l and b must be finite'}), 400
    mode = body.get('mode', 'hi')
    if mode not in ('hi', 'cont'):
        return jsonify({'success': False, 'error': f'unknown mode {mode!r}'}), 400
    # A moving solar-system target (Sun, Moon) is scheduled as an *object*, not
    # as the l/b it happens to sit at now: the scheduler's own drift machinery
    # then samples the body's track and parks for the crossing, tracking its
    # motion exactly, rather than freezing it to a point it drifts off. The
    # simulator sends `object` when its target coincides with a body.
    object_name = str(body.get('object', '')).strip().lower()
    if object_name and object_name not in DRIFT_OBJECTS:
        return jsonify({'success': False, 'error':
                        "unknown drift object %r (sun, moon, jupiter)" % object_name}), 400
    glon = glon % 360.0
    glat = max(-90.0, min(90.0, glat))
    drift = mode == 'cont'
    epoch = _simulator_epoch(body.get('epoch_utc'))
    tau = _clamped('integration_time_s', body.get('integration_time_s'), 3.0)

    # When it starts. The schedule works in whole minutes, so the clock is
    # rounded *up*, with at least SIMULATOR_LEAD_S in hand: a live clock at
    # 21:25:57 used to book 21:25, a minute already gone, and a one-minute
    # spectrum then arrived in the list expired - scheduler_thread will not
    # take a slot with under a minute left, and the page says so. A pinned
    # clock in the past cannot be observed at all and is refused rather than
    # booked dead.
    now = datetime.now()
    if epoch < now - timedelta(seconds=60):
        return jsonify({'success': False,
                        'error': "the simulator's clock is in the past (%s); set it "
                                 "ahead, or press Now" % epoch.strftime('%Y-%m-%d %H:%M')}), 409
    # A live clock means "now", and now is not a booking: booked, the run
    # waited for the next whole minute, then for the scheduler thread's
    # 30 s poll, then had its duration trimmed to what was left of the slot
    # - two minutes gone and a two-minute spectrum recording for one
    # (22:27-22:29 on 2026-08-26). It starts here instead, the way the
    # Observe tab's Start Now does, with the full duration, and is not
    # written to the schedule (a due slot would restart it when it ended).
    live = abs((epoch - now).total_seconds()) <= 60
    if live:
        epoch = now.replace(second=0, microsecond=0)
    else:
        epoch = _next_whole_minute(max(epoch, now + timedelta(seconds=SIMULATOR_LEAD_S)))

    what = 'drift' if drift else 'spectrum'
    target_name = _clean_target_name(body.get('target_name'))
    if object_name:
        # e.g. "Sun drift" / "Sun spectrum"; the l/b are not used for a body.
        name = object_name.capitalize() + ' ' + what
    elif target_name:
        # The simulator's own name for the target the operator picked, e.g.
        # "Lockman Hole spectrum". Worth carrying: it says what the field is
        # for, which l=150.0 b=+53.0 does not, and it becomes the recording's
        # obs_name. The simulator only sends it while the coordinates still
        # match that target, so it cannot go stale against an edited box.
        name = '%s %s' % (target_name, what)
    else:
        name = ('Drift scan' if drift else 'Spectrum') + ' l=%.1f b=%+.1f' % (glon, glat)
    entry = {
        'name': name,
        'comment': SIMULATOR_COMMENT,
        # A body tracks (coord_system 'object') for a spectrum and drifts
        # (drift_frame 'object') for continuum; a fixed direction stays galactic.
        'coord_system': ('drift' if drift
                         else ('object' if object_name else 'galactic')),
        'object_name': object_name, 'tle_text': '',
        # Decimal degrees in the degrees field; dms_to_decimal sums as given.
        'coord1_deg': round(glon, 4), 'coord1_min': 0, 'coord1_sec': 0,
        'coord2_deg': round(glat, 4), 'coord2_min': 0, 'coord2_sec': 0,
        # No tuning: the fixed instrument's (issue #27), whatever the
        # simulator page was showing.
        'sdr_type': 'b210',
        'end_action': 'none', 'respect_local_horizon': True,
        'filename': '', 'enabled': True,
        'drift_frame': ('object' if object_name else 'galactic'),
        'drift_time': '', 'drift_window_min': 30,
    }
    if drift:
        scan = _clamped('duration_minutes', body.get('scan_minutes'), 240.0)
        window = max(1, int(round(scan / 2.0)))
        start = epoch
        crossing = start + timedelta(minutes=window)
        entry.update(
            drift_time=crossing.strftime('%H:%M'),
            drift_window_min=window,
            start_date=start.strftime('%Y-%m-%d'),
            start_time=start.strftime('%H:%M'),
            duration_minutes=2 * window,
            integration_time_s=tau,          # time per sample
        )
    else:
        # tau is the whole integration for a simulated spectrum (see
        # _record_observe_params); the per-spectrum record length is a
        # granularity the simulation says nothing about. Two minutes at
        # least: a one-minute slot is inside scheduler_thread's own cutoff
        # from the moment it starts.
        minutes = max(SIMULATOR_MIN_SPECTRUM_MIN, int(round(tau / 60.0)))
        entry.update(
            start_date=epoch.strftime('%Y-%m-%d'),
            start_time=epoch.strftime('%H:%M'),
            duration_minutes=minutes,
            integration_time_s=3.0,
        )
    start_dt = datetime.strptime(entry['start_date'] + ' ' + entry['start_time'],
                                 '%Y-%m-%d %H:%M')
    end_dt = start_dt + timedelta(minutes=entry['duration_minutes'])
    entry['end_date'] = end_dt.strftime('%Y-%m-%d')
    entry['end_time'] = end_dt.strftime('%H:%M')

    if live:
        sun_monitor_yield("the simulator started an observation")
        with process_lock:
            busy = (current_process is not None and current_process.poll() is None)
            running = dict(current_observation) if busy and current_observation else None
            starting = observation_starting
        if busy or starting:
            name = (running or {}).get('name') or starting_observation_name or 'an observation'
            return jsonify({'success': False,
                            'error': "'%s' is already recording; stop it first, or pin the "
                                     "simulator's clock to a later time to book instead"
                                     % name}), 409
        # Listed in the schedule as well, so the page shows it running in
        # its place; the thread sees the same booking already running
        # (_same_booking) and, once it ends, a finished slot (finished_slots),
        # so it neither double-starts nor restarts it.
        schedule = load_schedule()
        schedule.append(entry)
        notes, clashes = _store_schedule(schedule)
        if clashes:
            return jsonify({'success': False,
                            'error': 'clashes with the schedule: %s' % clashes}), 409
        log.info("Simulator: starting now: %s (%d min)", entry['name'], entry['duration_minutes'])
        ok = start_observation(entry)
        return jsonify({'success': ok, 'started': True, 'entry': entry, 'horizon_notes': notes,
                        'error': None if ok else 'Failed to start - see the Log tab'}), (200 if ok else 500)

    schedule = load_schedule()
    schedule.append(entry)
    notes, clashes = _store_schedule(schedule)
    if clashes:
        return jsonify({'success': False,
                        'error': 'clashes with the schedule: %s' % clashes}), 409
    log.info("Simulator scheduled: %s at %s %s (%d min)", entry['name'],
             entry['start_date'], entry['start_time'], entry['duration_minutes'])
    return jsonify({'success': True, 'started': False, 'entry': entry, 'horizon_notes': notes})


def _background_activity():
    """A background job holding the hardware that is not the scheduled
    observation - a hand-started horizon or Sun scan, a calibration day, an RF
    calibration, or the manually-booted receiver. Mirrors hardware_in_use's
    claimants (minus the scheduled observation, reported separately) so the
    bottom-of-page flag stops reading "Idle" while the mount is actually
    driving. Returns a small descriptor, or None.
    """
    if horizon_state["running"]:
        return {"kind": "horizon", "label": "Horizon scan",
                "progress": horizon_state.get("progress"), "total": horizon_state.get("total")}
    if interference_state["running"]:
        return {"kind": "interference", "label": "Interference survey",
                "progress": interference_state.get("progress"), "total": interference_state.get("total")}
    if cal_day_state["running"]:
        return {"kind": "calibration", "label": "Calibration day",
                "progress": cal_day_state.get("scans_completed")}
    if sun_scan_state["running"]:
        return {"kind": "sunscan", "label": "Sun scan",
                "progress": sun_scan_state.get("progress"), "total": sun_scan_state.get("total")}
    if rf_state["running"]:
        return {"kind": "rf", "label": "RF calibration"}
    with receiver_boot_lock:
        if _proc_running(receiver_boot_process):
            return {"kind": "receiver", "label": "Receiver (started by hand)"}
    return None


@app.route('/api/status', methods=['GET'])
def get_status():
    with process_lock:
        running = current_process is not None and current_process.poll() is None
        # Pointing and waiting for the slew is part of the observation: the
        # scheduler thread already counts it as running (it will not start a
        # second one over it), so the page must not call it idle.
        starting = (not running) and observation_starting
        starting_entry = dict(starting_observation) if starting and starting_observation else None
    if starting:
        return jsonify({
            'running': True,
            'starting': True,
            'observation': starting_entry or {'name': starting_observation_name},
            'remaining_seconds': None,
            'background': None,
            'sun_monitor': sun_monitor_status(),
            'pulsar_monitor': pulsar_monitor_status(),
        })
    # Also count calibration day as running
    if not running and current_observation and current_observation.get('coord_system') == 'calibration':
        running = cal_day_state["running"] or cal_day_state["finished"]
    if not running and current_observation and current_observation.get('coord_system') == 'horizon':
        running = horizon_state["running"]
    remaining = None
    if running and observation_end_time:
        remaining = max(0, (observation_end_time - datetime.now()).total_seconds())
    return jsonify({
        'running': running,
        'starting': False,
        'observation': current_observation if running else None,
        'remaining_seconds': remaining,
        # A background scan started from its own tab is not the scheduled
        # observation, so the flag would otherwise call the telescope idle
        # while it drives the mount for two hours.
        'background': None if running else _background_activity(),
        'sun_monitor': sun_monitor_status(),
        'pulsar_monitor': pulsar_monitor_status(),
        # Idle here means the scheduler holds nothing; the mount may still be
        # tracking (mount_watch), and the page says so.
        'mount': mount_status(),
    })


@app.route('/api/receiver/status', methods=['GET'])
def api_receiver_status():
    """Report whether a manual or scheduled receiver process is running."""
    return jsonify(receiver_status_snapshot())


@app.route('/api/receiver/start', methods=['POST'])
def api_receiver_start():
    """Start the B200 receiver using radioconda so the scheduler can launch it."""
    global receiver_boot_process, receiver_boot_exit_seen
    python_path = receiver_python_path()
    repo_root = os.path.abspath(os.path.join(_SCRIPT_DIR, ".."))

    if not os.path.exists(RECEIVER_SCRIPT):
        return jsonify({'success': False, 'running': False,
                        'error': f'Receiver script not found: {RECEIVER_SCRIPT}'}), 404
    if not os.path.exists(python_path):
        return jsonify({'success': False, 'running': False,
                        'error': f'Python not found: {python_path}'}), 400
    # Before the monitors are made to give way: a start that cannot run has
    # no business stopping them.
    if not display_available():
        return jsonify({'success': False, 'running': False, 'display': False,
                        'error': 'The scheduler has no display, so the receiver GUI '
                                 'cannot open its window. Start the scheduler from the '
                                 'desktop launcher to use it; observations do not need it.'}), 409

    # The whole check-and-claim under the shared lock, so a Sun scan or
    # calibration day starting at the same instant cannot slip between the
    # flag check and the spawn (S11). Popen returns at once, so the lock is
    # held only briefly.
    sun_monitor_yield("the receiver was started by hand")
    with hardware_start_lock:
        if sun_scan_state["running"] or cal_day_state["running"]:
            return jsonify({
                'success': False,
                'running': False,
                'error': 'The B200 is reserved by Sun Scan calibration',
                'python': python_path,
            }), 409

        status = receiver_status_snapshot()
        if status["running"] and status["source"] == "observation":
            return jsonify(status)

        with receiver_boot_lock:
            if receiver_boot_process is not None and receiver_boot_process.poll() is None:
                return jsonify({'success': True, 'running': True,
                                'source': 'manual',
                                'pid': receiver_boot_process.pid,
                                'returncode': None,
                                'observation': None,
                                'python': python_path})

            env = receiver_process_env(python_path=python_path)
            # Tell it where to record. Without this it falls back to its own
            # default, and before 2026-08-25 that default was a bare "h1_data.h5"
            # resolved against the working directory - which is the repository
            # root, where it had left 22 stray files. Marked `manual` rather than
            # track or drift because nobody commanded the mount.
            env["H1_OUTPUT_FILE"] = observation_files.observation_filename(
                observations_folder(), observation_files.MANUAL_MODE)

            cmd = [python_path, RECEIVER_SCRIPT, "--sdr", "b210"]
            try:
                receiver_boot_process = subprocess.Popen(cmd, cwd=repo_root, env=env)
                receiver_boot_exit_seen = None
            except Exception as exc:
                log.error("Failed to start receiver: %s", exc)
                return jsonify({'success': False, 'running': False, 'error': str(exc),
                                'python': python_path}), 500

            log.info("Receiver started: %s", " ".join(cmd))
            return jsonify({'success': True, 'running': True,
                            'source': 'manual',
                            'pid': receiver_boot_process.pid,
                            'returncode': None,
                            'observation': None,
                            'python': python_path})


@app.route('/api/start', methods=['POST'])
def api_start():
    """A manual start: Start Now on the Observe tab, or Run Now on a row.

    Refused, not queued and not preempting, if an observation is already
    recording - preemption is the scheduler thread's business, for a booking
    whose slot has come due. The refusal says which run is in the way and
    when it ends; the old message conflated this with a start that failed
    and sent the operator to a log that had nothing in it.
    """
    obs = request.json
    sun_monitor_yield("an observation was started by hand")
    with process_lock:
        busy = (current_process is not None and current_process.poll() is None)
        running = dict(current_observation) if busy and current_observation else None
        starting = observation_starting
    if busy or starting:
        name = (running or {}).get('name') or starting_observation_name or 'an observation'
        ends = (running or {}).get('ends_at', '')
        ends = ' until ' + ends[11:16] + ' local' if len(ends) >= 16 else ''
        return jsonify({'success': False,
                        'error': "'%s' is already recording%s. Stop it first, or book "
                                 "this in the schedule - a booking preempts at its slot."
                                 % (name, ends)}), 409
    success = start_observation(obs)
    return jsonify({'success': success,
                    'error': None if success else 'Failed to start - see the Log tab'})


@app.route('/api/stop', methods=['POST'])
def api_stop():
    # Stopping by hand means stop: without the hold, a stopped monitor run
    # would start again on the next tick.
    monitors_hold("an observation was stopped by hand")
    success = stop_observation(halt=True)
    return jsonify({'success': success})


@app.route('/api/stop_all', methods=['POST'])
def api_stop_all():
    """Stop receiver/scheduled run and cancel telescope tracking via the ESP32."""
    obs_stopped = stop_observation()
    tracking_stopped = srt_stop_tracking()
    return jsonify({'success': obs_stopped or tracking_stopped,
                    'observation_stopped': obs_stopped,
                    'tracking_stopped': tracking_stopped})


def firmware_source_hashes(env_name: str) -> tuple:
    """(checkout, controller): the source hash of the firmware checkout for
    env_name, and the one the running controller reports in /diag. Either is
    None when it cannot be had - a controller flashed before 2026-10-02 reports
    none, and one that does not answer cannot be compared."""
    checkout = None
    try:
        if ESP32_FIRMWARE_DIR not in sys.path:
            sys.path.insert(0, ESP32_FIRMWARE_DIR)
        from source_hash import source_hash
        checkout = source_hash(ESP32_FIRMWARE_DIR, env_name)
    except (ImportError, OSError) as exc:
        log.warning("Firmware source hash unavailable: %s", exc)
    diag = srt_api_call("/diag") or {}
    running = diag.get("source_hash")
    return checkout, (running if running and running != "unknown" else None)


def firmware_flash_refusal() -> Optional[str]:
    """Why a controller flash must wait, or None. A flash reboots the
    controller: a recording loses its pointing, a homing or a slew carries on
    in the Due with nothing reading it, and tracking stops. A controller that
    does not answer is not refused - that is when a flash may be the cure."""
    with process_lock:
        if observation_starting:
            return "an observation is starting"
    claimed = hardware_in_use()
    if claimed:
        return claimed
    status = srt_api_call("/status")
    if status:
        if "homing" in str(status.get("status", "")).lower():
            return "the mount is homing"
        if status.get("is_slewing"):
            return "the mount is moving"
    tracking = srt_api_call("/tracking")
    if tracking and tracking.get("enabled"):
        return "the controller is tracking"
    return None


@app.route('/api/firmware/update', methods=['POST'])
def api_firmware_update():
    """Start an ESP32 OTA firmware update from the local project checkout.

    Refused (409) while firmware_flash_refusal() names something the reboot
    would cut off. Flashes nothing when the controller already runs this
    source (its /diag source_hash equals the checkout's); the reply then
    carries 'unchanged': true. A controller that reports no hash, or does not
    answer, is flashed as before. ?force=1 skips both checks - for maintenance
    from this computer's command line; the controller page never sends it."""
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force")) or request.args.get("force") in ("1", "true")
    with firmware_update_lock:
        if firmware_update_state["running"]:
            return jsonify({'success': False, 'error': 'Firmware update already running'}), 409
    if not force:
        busy = firmware_flash_refusal()
        if busy:
            log.info("Firmware update refused: %s", busy)
            return jsonify({'success': False, 'error': 'Not flashed: %s. Try again when it has finished.' % busy}), 409
        env_name = load_config().get("firmware_update_env", FIRMWARE_UPDATE_ENV)
        checkout, running = firmware_source_hashes(env_name)
        if checkout and checkout == running:
            log.info("Firmware update: the controller already runs this source (%s); nothing flashed", checkout)
            return jsonify({'success': True, 'unchanged': True, 'source_hash': checkout,
                            'message': 'The controller already runs this firmware source '
                                       '(%s). Nothing was flashed.' % checkout})
    with firmware_update_lock:
        if firmware_update_state["running"]:
            return jsonify({'success': False, 'error': 'Firmware update already running'}), 409
        firmware_update_state.update({
            "running": True,
            "success": None,
            "started_at": datetime.now().isoformat(),
            "finished_at": None,
            "returncode": None,
            "message": "Starting firmware update...",
            "output": [],
        })

    thread = threading.Thread(target=_run_firmware_update, daemon=True)
    thread.start()
    return jsonify({'success': True, 'status': firmware_update_state})


@app.route('/api/firmware/status', methods=['GET'])
def api_firmware_status():
    with firmware_update_lock:
        return jsonify(dict(firmware_update_state))


@app.route('/api/telescope', methods=['GET'])
def api_telescope():
    """Get telescope (SRT controller) status."""
    if not SRT_CONTROLLER_URL:
        return jsonify({
            'configured': False,
            'url': None,
            'connected': False,
            'status': None,
            'tracking': None
        })

    status = srt_get_status()
    tracking = srt_get_tracking()
    # The operator's sky-frame offset on the controller. It lives in the
    # controller's RAM, outlives homings and is invisible everywhere else:
    # a -0.5 deg azimuth patch set by hand on 2026-09-08 to cancel one
    # homing's landing was still in force four homings later, with nothing
    # on any page saying so. Shown whenever it is not zero.
    offset = srt_api_call("/offset") if status is not None else None
    offset = ({'alt': float(offset.get('offset_alt') or 0.0), 'az': float(offset.get('offset_az') or 0.0)}
              if isinstance(offset, dict) else None)

    return jsonify({
        'configured': True,
        'url': SRT_CONTROLLER_URL,
        'connected': status is not None,
        'status': status,
        'tracking': tracking,
        'offset': offset,
        # The last homing, judged (see assess_homing_report), for the status line.
        'homing': assess_homing_report((status or {}).get('last_homing'), (status or {}).get('status')),
    })


@app.route('/api/config', methods=['GET'])
def api_get_config():
    return jsonify(load_config())


@app.route('/api/config', methods=['POST'])
def api_post_config():
    global SRT_CONTROLLER_URL, SRT_SLEW_TIMEOUT, SRT_POSITION_TOLERANCE, PYTHON_PATH
    updates = request.json or {}
    # Only keys that exist in the defaults are configurable; anything else
    # is rejected loudly rather than silently stored.
    unknown = sorted(set(updates) - set(_DEFAULT_CONFIG))
    if unknown:
        return jsonify({'success': False,
                        'error': f"Unknown config keys: {', '.join(unknown)}"}), 400
    cfg = load_config()
    # The instrument (issue #27): an override has to describe a receiver that
    # can be built - the sub-band inside the decimated rate, channels
    # positive, the bands ordered - or it is refused whole, before anything
    # is written. And a change is logged loudly, because every recording
    # after it is uncalibrated until the bandpass and gain are re-measured.
    instrument_keys = [k for k in updates if k.startswith('receiver_')
                       and k[len('receiver_'):] in tuning_instrument_keys()]
    if instrument_keys:
        import tuning
        try:
            merged = dict(cfg, **updates)
            inst = tuning.fixed_instrument(merged)
            tuning.h1_subband_plan(inst)
            if inst['sample_rate_hz'] <= 0 or inst['gain_db'] < 0:
                raise ValueError("sample rate and gain must be positive")
            if inst['h1_band_hz'][0] >= inst['h1_band_hz'][1]:
                raise ValueError("the H I band's low edge must be below its high edge")
            half = 0.5 * inst['sample_rate_hz']
            if (inst['h1_band_hz'][0] < inst['lo_hz'] - half
                    or inst['h1_band_hz'][1] > inst['lo_hz'] + half):
                raise ValueError("the H I band lies outside the sampled band")
            if inst['h1_channels'] < 64 or inst['wide_channels'] < 64:
                raise ValueError("channel counts must be at least 64")
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            return jsonify({'success': False,
                            'error': 'instrument refused: %s' % exc}), 400
        before = instrument_in_force()
        if inst != before:
            log.warning("INSTRUMENT CHANGED by the Configuration tab: %s -> %s. The "
                        "bandpass templates and gain calibration belong to the old "
                        "tuning; re-measure them before trusting any kelvin.",
                        tuning.describe_instrument(before), tuning.describe_instrument(inst))
    # The pulsar monitor's window: a time of day, and a length that leaves the
    # windows apart (each night is one session).
    if 'pulsar_monitor_start' in updates:
        try:
            hh, mm = (int(x) for x in str(updates['pulsar_monitor_start']).split(':'))
            if not (0 <= hh < 24 and 0 <= mm < 60):
                raise ValueError
        except ValueError:
            return jsonify({'success': False,
                            'error': 'pulsar monitor start must be HH:MM'}), 400
        updates['pulsar_monitor_start'] = '%02d:%02d' % (hh, mm)
    if 'sdr_type' in updates and updates['sdr_type'] not in ('b210', 'rtlsdr'):
        return jsonify({'success': False, 'error': "sdr_type must be 'b210' or 'rtlsdr'"}), 400
    if 'monitor_priority' in updates and updates['monitor_priority'] not in ('pulsar', 'sun'):
        return jsonify({'success': False,
                        'error': "monitor priority must be 'pulsar' or 'sun'"}), 400
    if 'pulsar_monitor_window' in updates and updates['pulsar_monitor_window'] not in ('follow', 'clock'):
        return jsonify({'success': False,
                        'error': "pulsar monitor window must be 'follow' or 'clock'"}), 400
    if 'pulsar_monitor_hours' in updates:
        try:
            hours = float(updates['pulsar_monitor_hours'])
            if not 0.5 <= hours <= 23.5:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({'success': False,
                            'error': 'pulsar monitor hours must be 0.5-23.5'}), 400
        updates['pulsar_monitor_hours'] = hours
    cfg.update(updates)
    save_config(cfg)
    # Apply to running process, as one unit: the scheduler thread must not see
    # a new controller URL paired with the previous slew timeout.
    with controller_settings_lock:
        SRT_CONTROLLER_URL = cfg.get("srt_controller_url") or None
        SRT_SLEW_TIMEOUT = cfg.get("slew_timeout", 300)
        SRT_POSITION_TOLERANCE = cfg.get("position_tolerance", 0.5)
        PYTHON_PATH = cfg.get("python_path") or None
    # The Thunderbolt monitor reopens a missing device every 30 s from its own
    # `device`, so a new path takes effect on its next attempt - no restart.
    # A connected monitor keeps its port until it drops.
    if _thunderbolt is not None and "thunderbolt_device" in updates:
        _thunderbolt.device = str(cfg.get("thunderbolt_device") or _thunderbolt.device)
    # Re-sync observer location if controller URL changed
    sync_observer_from_controller()
    return jsonify({'success': True})


@app.route('/api/fetch_tle', methods=['POST'])
def api_fetch_tle():
    """Fetch TLE from CelesTrak by name or NORAD ID."""
    data = request.json
    query = data.get('query', '').strip()
    if not query:
        return jsonify({'success': False, 'error': 'No search query'}), 400

    # Try NORAD ID (numeric) or name search
    if query.isdigit():
        url = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={query}&FORMAT=TLE"
    else:
        url = f"https://celestrak.org/NORAD/elements/gp.php?NAME={urllib.parse.quote(query)}&FORMAT=TLE"

    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'H1-Scheduler/1.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode().strip()

        if not body or 'No GP data found' in body:
            return jsonify({'success': False, 'error': f'No TLE found for "{query}"'})

        # Parse all returned TLEs into a list
        lines = body.splitlines()
        results = []
        i = 0
        while i < len(lines):
            if i + 2 < len(lines) and lines[i+1].startswith('1 ') and lines[i+2].startswith('2 '):
                results.append({
                    'name': lines[i].strip(),
                    'tle': lines[i] + '\n' + lines[i+1] + '\n' + lines[i+2]
                })
                i += 3
            else:
                i += 1

        if not results:
            return jsonify({'success': False, 'error': 'Unexpected TLE format'})

        return jsonify({'success': True, 'results': results})
    except urllib.error.URLError as e:
        return jsonify({'success': False, 'error': f'Network error: {e}'}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/predict_pass', methods=['POST'])
def api_predict_pass():
    """Predict next satellite pass from TLE."""
    if not EPHEM_AVAILABLE:
        return jsonify({'success': False, 'error': 'PyEphem not installed'}), 500
    data = request.json
    tle_text = data.get('tle_text', '')
    if not tle_text:
        return jsonify({'success': False, 'error': 'No TLE data provided'}), 400
    try:
        result = predict_next_pass(tle_text)
        if result:
            return jsonify({'success': True, 'pass': result})
        else:
            min_el = get_config_value("min_elevation")
            return jsonify({'success': False, 'error': f'No pass above {min_el}° found in next 24h'})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/drift_preview', methods=['GET'])
def api_drift_preview():
    """Preview a drift-scan pointing.

    Query params: frame (radec|galactic), coord1/coord2 (decimal hours for RA,
    degrees otherwise), date (YYYY-MM-DD, optional, default today) and time
    (HH:MM) - the beam-crossing time T in local time.

    Returns the alt/az the dish would be parked at, reachability warnings, and
    the source's next meridian transit (the classical drift-scan choice).
    """
    if not EPHEM_AVAILABLE:
        return jsonify({'success': False, 'error': 'PyEphem not installed'}), 500
    frame = request.args.get('frame', 'radec')
    if frame not in ('radec', 'galactic', 'object'):
        return jsonify({'success': False, 'error': f"Unknown frame '{frame}'"}), 400
    try:
        coord1 = float(request.args.get('coord1') or 0.0)
        coord2 = float(request.args.get('coord2') or 0.0)
        date_str = request.args.get('date') or datetime.now().strftime('%Y-%m-%d')
        when = datetime.strptime(f"{date_str} {request.args.get('time', '')}",
                                 '%Y-%m-%d %H:%M')
    except (TypeError, ValueError):
        return jsonify({'success': False,
                        'error': 'Need coord1, coord2 and time=HH:MM (local)'}), 400

    try:
        alt, az = compute_drift_pointing(frame, coord1, coord2, when,
                                         request.args.get('object', ''))

        warnings = []
        reachable = True
        if alt < DRIFT_MIN_ALT:
            warnings.append('below the horizon')
            reachable = False
        elif alt < get_config_value('min_elevation'):
            warnings.append(f"below the {get_config_value('min_elevation'):g}° minimum elevation")
        if az > DRIFT_MAX_AZ:
            warnings.append(f'in the azimuth dead zone ({DRIFT_MAX_AZ:g}-360°)')
            reachable = False

        # Next meridian transit after T. The few minutes of slack keep the
        # reported transit stable once the user adopts it as T.
        observer = _get_observer()
        observer.date = _local_to_ephem_utc(when - timedelta(minutes=5))
        transit_local = ephem.localtime(observer.next_transit(_drift_body(frame, coord1, coord2)))

        return jsonify({
            'success': True,
            'alt': round(alt, 2),
            'az': round(az, 2),
            'reachable': reachable,
            'warnings': warnings,
            'next_transit_date': transit_local.strftime('%Y-%m-%d'),
            'next_transit_time': transit_local.strftime('%H:%M'),
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/log', methods=['GET'])
def api_get_log():
    # ?lines=N from the Log tab's selector (100/500/1000), else the configured
    # number; capped, since the page asks every 5 s.
    try:
        n = int(request.args.get('lines') or get_config_value("log_lines") or 100)
    except ValueError:
        n = 100
    n = max(1, min(n, LOG_SEARCH_MAX))
    try:
        with open(LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
            all_lines = f.readlines()
        lines = [l.rstrip() for l in all_lines[-n:]]
    except FileNotFoundError:
        lines = ["(no log file yet)"]
    except Exception as e:
        lines = [f"Error reading log: {e}"]
    return jsonify({'lines': lines})


LOG_SEARCH_MAX = 5000
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def log_files() -> list:
    """The log and its rotated predecessors, oldest first: scheduler.log.3,
    .2, .1, then scheduler.log (RotatingFileHandler, 5 MB each). Not
    scheduler.log.stdout, which is the process's own output, not the log."""
    rotated = []
    for path in glob.glob(LOG_FILE + ".*"):
        suffix = path[len(LOG_FILE) + 1:]
        if suffix.isdigit():
            rotated.append((int(suffix), path))
    return [p for _, p in sorted(rotated, reverse=True)] + ([LOG_FILE] if os.path.exists(LOG_FILE) else [])


def search_log(query: str = "", since: str = "", until: str = "", level: str = "",
               after: int = 0, limit: int = 500) -> dict:
    """Lines of every log file matching `query` (case-insensitive text), on or
    after `since` and on or before `until` (YYYY-MM-DD, the log's local
    dates), at `level` or worse, newest first, each followed by up to
    `after` lines of what came next (a panic's backtrace lines do not
    themselves say "panic"). `limit` caps the matches; `total` says how many
    there were."""
    q = (query or "").strip().lower()
    after = max(0, min(int(after or 0), 20))
    limit = max(1, min(int(limit or 500), LOG_SEARCH_MAX))
    min_level = _LOG_LEVELS.index(level.upper()) if level and level.upper() in _LOG_LEVELS else 0
    hits, total = [], 0
    files = log_files()
    for path in files:
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                lines = [ln.rstrip('\n') for ln in fh]
        except OSError:
            continue
        for i, ln in enumerate(lines):
            day = ln[:10]
            dated = len(day) == 10 and day[4] == '-' and day[7] == '-'
            if since and dated and day < since:
                continue
            if until and dated and day > until:
                continue
            if q and q not in ln.lower():
                continue
            if min_level:
                parts = ln.split(None, 3)
                lv = parts[2] if len(parts) > 2 else ""
                if lv not in _LOG_LEVELS or _LOG_LEVELS.index(lv) < min_level:
                    continue
            total += 1
            hits.append([ln] + lines[i + 1:i + 1 + after])
    hits.reverse()
    return {'matches': hits[:limit], 'total': total, 'truncated': total > limit,
            'files': [os.path.basename(p) for p in files]}


@app.route('/api/log/search', methods=['GET'])
def api_log_search():
    """Search the log and its rotated files: ?q=text&since=YYYY-MM-DD
    &until=YYYY-MM-DD&level=WARNING&after=N&limit=N. The Log tab's search."""
    a = request.args
    try:
        return jsonify(search_log(a.get('q', ''), a.get('since', ''), a.get('until', ''),
                                  a.get('level', ''), int(a.get('after', 0) or 0),
                                  int(a.get('limit', 500) or 500)))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400


# =============================================================================
# Sun Scan API
# =============================================================================

@app.route('/api/sunscan/start', methods=['POST'])
def api_sunscan_start():
    global sun_scan_thread
    # Validate and run the horizon check before claiming the hardware, so
    # nothing between the claim and the thread start can fail and leave the
    # running flag stuck (S11).
    try:
        params = _validate_sun_scan_params(request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    # Every point of the raster against the measured horizon, before any of it
    # is driven. Unlike everywhere else the horizon is consulted, this one
    # *refuses*: a scan with foliage in any of its points is not a weak scan
    # but a wrong one - the ramp under the source pulls the single Gaussian's
    # centroid, the fit succeeds, and the result is saved looking as
    # respectable as any other. There is nothing to be gained by taking it.
    #
    # Unticking "respect local horizon" is the way to take one anyway.
    warning = None
    if params.get("respect_local_horizon", True):
        try:
            from sun_scan import (parse_obstruction_sectors,
                                  raster_obstruction_over_scan)
            cfg = load_config()
            sectors = parse_obstruction_sectors(horizon_obstruction_sectors(cfg))
            # Checked where the Sun is now and where it will be when the
            # raster ends: it moves ~0.6 deg in altitude over a 5x5 scan.
            bad = raster_obstruction_over_scan(
                float(cfg.get("observer_lat", SITE_LAT_DEG)),
                float(cfg.get("observer_lon", SITE_LON_DEG)),
                float(cfg.get("observer_elevation", 50)),
                params["n"], params["grid_spacing_deg"], sectors,
                params.get("integration_time_s", 3.0))
            if bad:
                warning = ("the Sun %s at alt %.1f° az %.1f° puts a raster "
                           "point at alt %.1f° az %.1f° into the measured horizon, "
                           "%.1f° short of clearing it by a beamwidth. Foliage at "
                           "1420 MHz is a ~290 K source, so that point would drag "
                           "the fitted centroid rather than just adding noise."
                           % ("at the end of the scan" if bad["at_end"] else "now",
                              bad["sun_alt_deg"], bad["sun_az_deg"],
                              bad["alt_deg"], bad["az_deg"], bad["shortfall_deg"]))
                log.warning("Refusing the Sun scan: %s", warning)
                sun_scan_state["horizon_warning"] = warning
                return jsonify({'success': False, 'error': warning,
                                'horizon_blocked': True}), 409
        except (KeyError, ValueError, TypeError) as exc:
            log.debug("Could not check the raster against the horizon: %s", exc)
    sun_scan_state["horizon_warning"] = warning

    # The check-and-claim under the shared lock, so two simultaneous starts
    # cannot both pass it (S11). See hardware_in_use for the claimant matrix.
    sun_monitor_yield("a Sun scan was started")
    with hardware_start_lock:
        busy = hardware_in_use()
        if busy:
            return jsonify({'success': False, 'error': 'Cannot start a Sun scan: %s' % busy}), 409
        if sun_scan_state["running"] or (sun_scan_thread and sun_scan_thread.is_alive()):
            return jsonify({'success': False, 'error': 'Scan already running'})
        if cal_day_state["running"]:
            return jsonify({'success': False, 'error': 'Calibration day is already running'})
        receiver_status = receiver_status_snapshot()
        if receiver_status["running"]:
            return jsonify({'success': False,
                            'error': 'Receiver is already running; stop it before a Sun scan'})
        sun_scan_cancel.clear()
        # Claim before releasing so a concurrent start sees it via
        # hardware_in_use; _run_sun_scan re-affirms it on entry.
        sun_scan_state["running"] = True
        sun_scan_thread = threading.Thread(target=_run_sun_scan, args=(params,),
                                           daemon=True)
        sun_scan_thread.start()
    return jsonify({'success': True, 'horizon_warning': warning})


@app.route('/api/sunscan/stop', methods=['POST'])
def api_sunscan_stop():
    sun_scan_cancel.set()
    return jsonify({'success': True})


def _latest_sun_scan_image():
    """Path of the most recent Sun-scan plot to show, or None.

    Prefer this process's own last scan (sun_scan_state); fall back to the
    newest sun_scan_*.png on disk, so the tab still shows the last scan after a
    restart or before anything has run this session - it fills the space that
    is otherwise blank.
    """
    live = sun_scan_state.get("image_path")
    if live and os.path.isfile(live):
        return live
    import glob
    try:
        data_folder = get_config_value("data_output_folder")
        candidates = glob.glob(os.path.join(data_folder, "sun_scan_*.png"))
    except Exception:
        return None
    return max(candidates, key=os.path.getmtime) if candidates else None


@app.route('/api/sunscan/status', methods=['GET'])
def api_sunscan_status():
    latest_image = _latest_sun_scan_image()
    return jsonify({
        'running': sun_scan_state["running"],
        'progress': sun_scan_state["progress"],
        'total': sun_scan_state["total"],
        'point_info': sun_scan_state["point_info"],
        'result': sun_scan_state["result"],
        'error': sun_scan_state["error"],
        'has_image': latest_image is not None,
        # Identity of the shown plot, so the page only re-fetches when it
        # actually changes rather than on every poll.
        'image_stamp': int(os.path.getmtime(latest_image)) if latest_image else None,
        'horizon_warning': sun_scan_state.get("horizon_warning"),
        'saved': sun_scan_state.get("saved", False),
        # A standalone single scan the operator can add to the pointing
        # model: a good fit, not already saved, and not one the calibration
        # day is auto-banking as we speak.
        'can_save': bool(sun_scan_state.get("result")
                         and not sun_scan_state.get("error")
                         and sun_scan_state["result"].get("fit", {}).get("success")
                         and not sun_scan_state.get("saved")
                         and not sun_scan_state.get("running")
                         and not cal_day_state["running"]),
    })


@app.route('/api/sunscan/save', methods=['POST'])
def api_sunscan_save():
    """Append the last single Sun scan to the pointing data by hand.

    A single scan is look-and-see and is not saved on its own; this lets the
    operator keep one that looks good, so a later Fit Model includes it. The
    calibration day saves its own rasters, so this refuses anything already
    banked (the `saved` flag), and refuses a failed or missing fit.
    """
    from sun_scan import save_scan_to_pointing_data, load_pointing_data
    result = sun_scan_state.get("result")
    if not result or sun_scan_state.get("error"):
        return jsonify({'success': False, 'error': 'No successful scan to save'}), 400
    if not result.get("fit", {}).get("success"):
        return jsonify({'success': False,
                        'error': 'That scan\'s fit was rejected; nothing to save'}), 400
    if sun_scan_state.get("saved"):
        return jsonify({'success': False,
                        'error': 'That scan is already in the pointing data'}), 409
    if cal_day_state["running"]:
        return jsonify({'success': False,
                        'error': 'A calibration day is saving its own scans'}), 409
    save_scan_to_pointing_data(result)
    sun_scan_state["saved"] = True
    return jsonify({'success': True, 'total': len(load_pointing_data())})


@app.route('/api/sunscan/image', methods=['GET'])
def api_sunscan_image():
    img = _latest_sun_scan_image()
    if img and os.path.isfile(img):
        from flask import send_file
        return send_file(img, mimetype='image/png')
    return ('', 404)


# =============================================================================
# Calibration Day API
# =============================================================================

@app.route('/api/calday/start', methods=['POST'])
def api_calday_start():
    global cal_day_thread
    # Validate before claiming, so nothing between the claim and the thread
    # start can fail and leave the flag stuck.
    try:
        params = _validate_sun_scan_params(
            request.get_json(silent=True) or {}, include_interval=True)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    # One shared matrix rather than this endpoint's own list; see
    # hardware_in_use for the four holes that drift produced. The whole
    # check-and-claim is under hardware_start_lock so two simultaneous starts
    # cannot both pass it (S11).
    sun_monitor_yield("a calibration day was started")
    with hardware_start_lock:
        busy = hardware_in_use()
        if busy:
            return jsonify({'success': False, 'error': 'Cannot start a calibration day: %s' % busy}), 409
        if cal_day_state["running"] or (cal_day_thread and cal_day_thread.is_alive()):
            return jsonify({'success': False, 'error': 'Calibration day already running'})
        if sun_scan_state["running"]:
            return jsonify({'success': False, 'error': 'A Sun scan is already running'})
        receiver_status = receiver_status_snapshot()
        if receiver_status["running"]:
            return jsonify({'success': False,
                            'error': 'Receiver is already running; stop it before calibration'})
        cal_day_cancel.clear()
        # Claim before releasing the lock so a concurrent start sees it via
        # hardware_in_use; _run_calibration_day re-affirms it on entry.
        cal_day_state["running"] = True
        cal_day_thread = threading.Thread(target=_run_calibration_day, args=(params,),
                                          daemon=True)
        cal_day_thread.start()
    return jsonify({'success': True})


@app.route('/api/calday/stop', methods=['POST'])
def api_calday_stop():
    cal_day_cancel.set()
    sun_scan_cancel.set()  # also stop any in-progress scan
    return jsonify({'success': True})


@app.route('/api/calday/status', methods=['GET'])
def api_calday_status():
    return jsonify({
        'running': cal_day_state["running"],
        'finished': cal_day_state["finished"],
        'phase': cal_day_state["phase"],
        'scans_completed': cal_day_state["scans_completed"],
        'consecutive_failures': cal_day_state["consecutive_failures"],
        'last_scan_error': cal_day_state["last_scan_error"],
        'next_scan_time': cal_day_state["next_scan_time"],
        'horizon_clear_eta': cal_day_state["horizon_clear_eta"],
        'interval_minutes': cal_day_state["interval_minutes"],
        'error': cal_day_state["error"],
        'scan_running': sun_scan_state["running"],
        'scan_progress': sun_scan_state["progress"],
        'scan_total': sun_scan_state["total"],
        # Scans on file in pointing_data.json - the number a fit would use.
        # scans_completed counts only this run, and resets when the day is
        # restarted, so a day stopped and relaunched mid-way showed "3 scans"
        # over twelve on file (2026-09-10).
        'records_on_file': _pointing_records_on_file(),
    })


def _pointing_records_on_file() -> int:
    try:
        from sun_scan import load_pointing_data
        return len(load_pointing_data())
    except Exception:
        return 0


@app.route('/api/calday/data', methods=['GET'])
def api_calday_data():
    try:
        from sun_scan import load_pointing_data
        return jsonify({'data': load_pointing_data()})
    except Exception as exc:
        log.error("Could not load calibration data: %s", exc, exc_info=True)
        return jsonify({'data': [], 'error': str(exc)}), 500


@app.route('/api/calday/clear', methods=['POST'])
def api_calday_clear():
    if cal_day_state["running"] or sun_scan_state["running"]:
        return jsonify({'success': False,
                        'error': 'Stop calibration before clearing its data'}), 409
    # Deleting the scan history here is not enough on its own: the controller
    # holds the fitted model in its own flash and would go on applying it. The
    # clear has to reach the telescope or the two halves disagree, which is the
    # state this whole arrangement exists to prevent. Shared with a calibration
    # day's `start_fresh`, which does the same thing before its first raster.
    try:
        controller_cleared, err = clear_pointing_everywhere()
    except Exception as exc:
        log.error("Could not clear calibration data: %s", exc, exc_info=True)
        return jsonify({'success': False, 'error': str(exc)}), 500
    if controller_cleared is False:
        return jsonify({'success': False, 'partial': True,
                        'error': 'Calibration data was cleared, but ' + err}), 502

    return jsonify({'success': True, 'controller_cleared': controller_cleared})


@app.route('/api/calday/fit', methods=['POST'])
def api_calday_fit():
    # Fitting is a read of the records on file, so a running calibration day
    # need not block it between scans - the operator wants to see how the day
    # is going without stopping it (2026-09-10). Only a raster in progress
    # blocks, and applying stays behind its own guard.
    if sun_scan_state["running"]:
        return jsonify({'success': False,
                        'error': 'Wait for the current scan to finish before fitting the model'}), 409
    # Optionally hold terms at an archived model's values and fit the rest -
    # a feed change moves the beam skew (IE, CA) and nothing about the mount
    # (IA, AN, AE, AZSCALE), and a half-day of scans determines two terms far
    # better than six. `hold_from` names the archived fit the held values come
    # from; it is never made active by this.
    body = request.get_json(silent=True) or {}
    hold_terms = [str(t) for t in (body.get('hold_terms') or [])]
    hold_from = body.get('hold_from')
    hold = {}
    if hold_terms:
        if not hold_from:
            return jsonify({'success': False,
                            'error': 'hold_terms needs hold_from: the archived model to take them from'}), 400
        try:
            from sun_scan import load_archived_pointing_model
            source = load_archived_pointing_model(str(hold_from))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return jsonify({'success': False,
                            'error': 'archived model %r could not be read: %s' % (hold_from, exc)}), 400
        terms = source.get('terms') or {}
        missing = [t for t in hold_terms if t not in terms]
        if missing:
            return jsonify({'success': False,
                            'error': 'model %s has no value for %s' % (hold_from, ', '.join(missing))}), 400
        hold = {t: float(terms[t]) for t in hold_terms}
    try:
        from sun_scan import fit_pointing_model, save_pointing_model, generate_calibration_plot
        cfg = load_config()
        model = fit_pointing_model(
            true_lat=cfg.get("observer_lat"),
            true_lon=cfg.get("observer_lon"),
            obstruction_sectors=sun_raster_obstruction_sectors(cfg),
            hold=hold,
        )
        if hold and model.get("success"):
            model["held_from"] = str(hold_from)
        if model.get("success"):
            # Stamped at fit time, not at apply time, so the date the controller
            # reports is when the model was measured rather than when someone
            # last pressed a button.
            model["fitted_utc"] = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
            save_pointing_model(model)
            data_folder = get_config_value("data_output_folder")
            os.makedirs(data_folder, exist_ok=True)
            plot_path = os.path.join(data_folder, "calibration_day.png")
            try:
                generate_calibration_plot(model, plot_path)
                model["plot_path"] = plot_path
            except Exception as exc:
                model["plot_warning"] = f"Model fitted but plot failed: {exc}"
                log.warning("Could not generate calibration plot: %s", exc)
        return jsonify(model)
    except Exception as exc:
        log.error("Pointing model fit failed: %s", exc, exc_info=True)
        return jsonify({'success': False, 'error': f'Pointing model fit failed: {exc}'}), 500


@app.route('/api/calday/plot', methods=['GET'])
def api_calday_plot():
    data_folder = get_config_value("data_output_folder")
    plot_path = os.path.join(data_folder, "calibration_day.png")
    if os.path.isfile(plot_path):
        from flask import send_file
        return send_file(plot_path, mimetype='image/png')
    return ('', 404)


@app.route('/api/calday/models', methods=['GET'])
def api_calday_models():
    """The archived pointing-model fits, newest first, for comparison."""
    from sun_scan import list_pointing_models
    return jsonify({'models': list_pointing_models()})


@app.route('/api/calday/models/restore', methods=['POST'])
def api_calday_models_restore():
    """Roll the active pointing model back to an archived fit.

    Local only - it rewrites pointing_model.json but does not touch the
    controller, exactly like a fresh fit. Apply afterwards to push it.
    """
    from sun_scan import restore_pointing_model
    name = (request.get_json(silent=True) or {}).get("name")
    if not name:
        return jsonify({'success': False, 'error': 'No model name given'}), 400
    try:
        model = restore_pointing_model(name)
    except (FileNotFoundError, ValueError):
        return jsonify({'success': False, 'error': 'No such archived model'}), 404
    except json.JSONDecodeError:
        return jsonify({'success': False, 'error': 'Archived model is unreadable'}), 500
    return jsonify({'success': True, 'model': model})


# =============================================================================
# The beam, as a calibration product (beam_scan.py)
# =============================================================================
#
# A two-hour Sun drift, reduced when it ends: the main lobe integrated
# directly, on both sides, and adopted as the beam in force when it meets the
# bar. Everything that needs the beam - fluxes, the simulators, the horizon
# margin, the raster's default width - reads instrument.measured_beam(), so
# a feed change is followed by one scan rather than by editing a constant.
beam_state = {"running": False, "last": None, "error": None, "plot_stamp": None}
BEAM_PLOT = "beam_scan.png"


def _beam_summary(doc):
    if not doc:
        return None
    return {k: v for k, v in doc.items() if k != "profile"}


PULSAR_TIMING_MIN_MINUTES = 10     # shorter is a failed start, not a run
PULSAR_TIMING_TIMEOUT_S = 1800
PULSAR_SEGMENT_HOURS = 4


def pulsar_timing_command(path: str, hours: float) -> list:
    """The TOA update for one recording: pulsar_toa.py (fold, stored profile,
    the run's TOAs - and a pulsar-monitor window's combined one - into the
    .tim) at the lowest CPU and disk priority, since the next run may already
    be recording. About one segment per 4 h, rounded to the nearest: a 16 h
    window records 15.98 h, and rounding down gave three 5.3 h segments that
    replaced the 4 h ones of the same names (`_s0`, `_s1`)."""
    segments = max(1, int(round(hours / PULSAR_SEGMENT_HOURS)))
    cmd = [sys.executable, os.path.join(_SCRIPT_DIR, 'pulsar_toa.py'), path,
           '--segments', str(segments)]
    if sys.platform != 'win32':
        cmd = ['nice', '-n', '19'] + (['ionice', '-c', '3'] if shutil.which('ionice') else []) + cmd
    return cmd


def update_pulsar_timing(path: str) -> Optional[dict]:
    """Add a finished pulsar recording's TOAs to the .tim. Thread target, run
    from stop_observation for every pulsar run however it ended - a piece
    stopped by a booking is as good as a full window. Skips a recording
    outside the observations folder or too short to be one. Returns
    {'returncode', 'output'} or None if skipped."""
    import pulsar_toa
    if not path or not os.path.exists(path) or not pulsar_toa.in_observations(path):
        return None
    try:
        import h5py
        with h5py.File(path, 'r') as hf:
            rows = int(hf['power'].shape[0])
            dt = float(hf.attrs.get('dt_s', 1e-3))
    except Exception as exc:                              # noqa: BLE001
        log.warning("Pulsar timing: cannot read %s (%s); TOAs not updated",
                    os.path.basename(path), exc)
        return None
    hours = rows * dt / 3600.0
    if hours * 60.0 < PULSAR_TIMING_MIN_MINUTES:
        log.info("Pulsar timing: %s is %.1f min long; no TOA", os.path.basename(path), hours * 60)
        return None
    cmd = pulsar_timing_command(path, hours)
    log.info("Pulsar timing: folding %s (%.1f h) for its TOAs", os.path.basename(path), hours)
    # The plot writes the same .tim and profiles: one at a time.
    with observe_plot_lock:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, cwd=_SCRIPT_DIR,
                                 timeout=PULSAR_TIMING_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.error("Pulsar timing failed for %s: %s", os.path.basename(path), exc)
            return {'returncode': None, 'output': str(exc)}
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    if out.returncode == 0:
        for ln in lines:
            log.info("Pulsar timing: %s", ln)
    else:
        log.error("Pulsar timing failed for %s (exit %s): %s", os.path.basename(path),
                  out.returncode, (out.stderr or '').strip().splitlines()[-3:])
    if out.returncode == 0:
        # After the TOAs, since the plot's stack and residuals come from
        # them: drawn now, the first look at the run is a cache hit.
        prerender_observation_plot(path)
        backfill_pulsar_subprofiles()
    return {'returncode': out.returncode, 'output': out.stdout}


PULSAR_BACKFILL_MARGIN_S = 900       # stop this long before the next pulsar window opens
PULSAR_BACKFILL_MAX_S = 4 * 3600


def pulsar_backfill_deadline(now: Optional[datetime] = None) -> Optional[float]:
    """When a sub-profile backfill must stop (unix): PULSAR_BACKFILL_MARGIN_S
    before the next pulsar window opens, at most PULSAR_BACKFILL_MAX_S away;
    None if a window is open now. The pulsar run that just ended is the
    reason this runs, so its pieces are already stored."""
    now = now or datetime.now()
    limit = time.time() + PULSAR_BACKFILL_MAX_S
    cfg = load_config()
    if not cfg.get('pulsar_monitor', False):
        return limit
    try:
        import horizon_store
        opens, _closes, open_now = pulsar_window_for(
            now, cfg, horizon_store.load_active(), float(cfg.get('min_elevation', 10.0)))
    except Exception as exc:                              # noqa: BLE001
        log.warning("Pulsar sub-profiles: no window for the deadline (%s); stopping by %d h",
                    exc, PULSAR_BACKFILL_MAX_S // 3600)
        return limit
    if open_now:
        return None
    return min(limit, opens.timestamp() - PULSAR_BACKFILL_MARGIN_S)


def backfill_pulsar_subprofiles() -> None:
    """Store the 60 s pieces of any pulsar recording that lacks them
    (pulsar_toa --backfill-subprofiles; 2026-12-07, for the mode-change
    search), after a pulsar run's TOAs and plot, at the lowest CPU and disk
    priority, finishing before the next window opens. Each recording takes
    about 30 s; the archive of 75, once, about 40 min. Logged line by line."""
    until = pulsar_backfill_deadline()
    if until is None or until <= time.time() + 60:
        return
    cmd = [sys.executable, os.path.join(_SCRIPT_DIR, 'pulsar_toa.py'), '--backfill-subprofiles',
           '--until', '%.0f' % until]
    if sys.platform != 'win32':
        cmd = ['nice', '-n', '19'] + (['ionice', '-c', '3'] if shutil.which('ionice') else []) + cmd
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, cwd=_SCRIPT_DIR,
                             timeout=max(60.0, until - time.time() + 600))
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Pulsar sub-profiles: backfill failed: %s", exc)
        return
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    for ln in lines:
        log.info("Pulsar sub-profiles: %s", ln)
    if out.returncode != 0:
        log.warning("Pulsar sub-profiles: backfill exit %s: %s", out.returncode,
                    (out.stderr or '').strip().splitlines()[-3:])


PRERENDER_TIMEOUT_S = 900
_PRERENDER_CODE = ("import json, sys, observation_plot as P; a = json.loads(sys.argv[1]); "
                   "P.plot_observation(a['path'], a['png'], name=a['name'], mode=a['mode'], "
                   "transit_minutes=a['transit'], pdf_path=a['pdf'])")


def prerender_observation_plot(path: str) -> bool:
    """Draw a finished recording's Plot Result into the plot cache, as the
    Observe tab would ask for it (?file=, linear scale), so nobody waits for
    it. A subprocess at the lowest CPU and disk priority, since the next run
    may already be recording; under observe_plot_lock, since a pulsar plot
    writes the same .tim and profiles. The key is taken after drawing, as the
    endpoint does. True if a plot was stored."""
    t0 = time.time()
    try:
        info = _observation_info(os.path.basename(path))
    except (ValueError, OSError) as exc:
        log.warning("Plot pre-render: %s", exc)
        return False
    os.makedirs(PLOT_CACHE_DIR, exist_ok=True)
    png = os.path.join(PLOT_CACHE_DIR, 'prerender.tmp.png')
    pdf = os.path.join(PLOT_CACHE_DIR, 'prerender.tmp.pdf')
    args = {'path': info['output_file'], 'png': png, 'pdf': pdf, 'name': info.get('name', ''),
            'mode': info.get('mode', 'spectrum'), 'transit': info.get('transit_minutes')}
    cmd = [sys.executable, '-c', _PRERENDER_CODE, json.dumps(args)]
    if sys.platform != 'win32':
        cmd = ['nice', '-n', '19'] + (['ionice', '-c', '3'] if shutil.which('ionice') else []) + cmd
    try:
        with observe_plot_lock:
            out = subprocess.run(cmd, capture_output=True, text=True, cwd=_SCRIPT_DIR,
                                 timeout=PRERENDER_TIMEOUT_S)
            if out.returncode != 0 or not os.path.exists(png):
                log.warning("Plot pre-render of %s failed (exit %s): %s", os.path.basename(path),
                            out.returncode, (out.stderr or '').strip().splitlines()[-3:])
                return False
            _plot_cache_store(plot_cache_key(info['output_file'], args['mode'], args['name'],
                                             args['transit'], False), png, pdf)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Plot pre-render of %s failed: %s", os.path.basename(path), exc)
        return False
    finally:
        for f in (png, pdf):
            try:
                os.remove(f)
            except OSError:
                pass
    log.info("Plot of %s drawn into the cache (%.0f s)", os.path.basename(path), time.time() - t0)
    return True


def prerender_latest_pulsar_plot() -> bool:
    """At start-up, draw the newest finished pulsar recording's plot if the
    cache has none for it under the code just loaded.

    The cache key carries the fingerprint of every module, so a restart after
    any code edit orphans the plot drawn when the run ended, and the first
    Plot Result after it waited half a minute (2026-11-04, 11-05 and 11-10:
    every pre-rendered plot that was missed was missed this way). A recording
    still being written is left to the end of its run. True if a plot was drawn.
    """
    try:
        files = sorted(glob.glob(os.path.join(observations_folder(), '*_pulsar.h5')))
    except OSError:
        return False
    for path in reversed(files):
        try:
            if time.time() - os.path.getmtime(path) < PLOT_CACHE_LIVE_S:
                continue                      # recording now: drawn when it ends
            info = _observation_info(os.path.basename(path))
            key = plot_cache_key(info['output_file'], info.get('mode', 'spectrum'),
                                 info.get('name', ''), info.get('transit_minutes'), False)
        except (ValueError, OSError) as exc:
            log.warning("Plot pre-render at start-up: %s", exc)
            return False
        if os.path.exists(os.path.join(PLOT_CACHE_DIR, key + '.png')):
            return False
        log.info("Plot of %s not in the cache under this code; drawing it",
                 os.path.basename(path))
        return prerender_observation_plot(path)
    return False


# =============================================================================
# H I pointing (hi_pointing.py): the pointing model from the H I sky
# =============================================================================

HI_POINTING_MINUTES = 60
# The plan is made for this far ahead of the call: the homing the entry asks
# for and the first slew come out of it.
HI_POINTING_START_LEAD_S = 180
HI_POINTING_SAMPLE_S = 5.0        # the drive position logged this often during a dwell
HI_POINTING_TIMEOUT_S = 3600
hi_pointing_state = {"running": False, "recording": None, "field": None, "done": 0, "of": 0,
                     "analysing": False, "error": None}
hi_pointing_cancel = threading.Event()
_hi_sequencer = {"thread": None}


def hi_pointing_entry(now: datetime, minutes: int = None) -> dict:
    """An H I pointing session starting now: an ordinary tracked recording
    whose fields are chosen when it starts (prepare_hi_pointing). Homes
    first, since a count error is a pointing error, and stows at the end."""
    import hi_pointing
    return {
        'name': 'H I pointing', 'hi_pointing': True,
        'comment': 'H I pointing session (hi_pointing.py): a pointing record per field from the H I sky.',
        'coord_system': 'galactic',
        'coord1_deg': 0, 'coord1_min': 0, 'coord1_sec': 0.0,
        'coord2_deg': 0, 'coord2_min': 0, 'coord2_sec': 0.0,
        'start_date': now.strftime('%Y-%m-%d'), 'start_time': now.strftime('%H:%M'),
        'duration_minutes': int(minutes or HI_POINTING_MINUTES),
        'integration_time_s': hi_pointing.INTEGRATION_S,
        'end_action': 'stow', 'sdr_type': 'b210', 'enabled': True,
        'respect_local_horizon': True, 'home_first': True,
    }


def prepare_hi_pointing(obs: dict, duration_override: int = None) -> Optional[dict]:
    """The session's fields for the sky as it is now, and the entry pointed
    at the first of them; None, logged, when nothing usable is up."""
    import hi_pointing
    import horizon_store
    minutes = duration_override or obs.get('duration_minutes', HI_POINTING_MINUTES)
    start = datetime.now(timezone.utc) + timedelta(seconds=HI_POINTING_START_LEAD_S)
    try:
        plan = hi_pointing.plan_session(start, minutes, horizon_store.load_active())
    except Exception as exc:                              # noqa: BLE001
        log.error("H I pointing: the session could not be planned: %s", exc)
        return None
    if not plan:
        log.warning("H I pointing: no field with enough H I structure is up and clear of the horizon; not started")
        return None
    first = plan[0]
    # The minutes asked for are an upper limit: when the sky runs out of
    # usable fields first, the session ends with its last field rather than
    # sitting on it for the rest of the time (2026-10-27: a 60 min request
    # planned 28 min of fields).
    needed = hi_pointing_minutes_needed(plan)
    log.info("H I pointing: %d fields, %d min%s: %s", len(plan), needed,
             (" (of %d asked for; no more usable fields are up)" % int(minutes)) if needed < int(minutes) else "",
             ", ".join("l=%.0f b=%+.0f (alt %.0f az %.0f)%s" % (f['l'], f['b'], f['alt'], f['az'],
                                                                 " again" if f.get('repeat') else "")
                       for f in plan))
    return dict(obs, coord_system='galactic',
                coord1_deg=first['l'], coord1_min=0, coord1_sec=0.0,
                coord2_deg=first['b'], coord2_min=0, coord2_sec=0.0,
                duration_minutes=min(int(minutes), needed),
                hi_pointing_plan=plan)


def hi_pointing_minutes_needed(plan: list) -> int:
    """Recording minutes a plan takes: from the first field, which the
    recording starts on, to the end of the last, with a minute in hand."""
    if not plan:
        return 0
    span = plan[-1]['start_s'] + plan[-1]['dwell_s'] - plan[0]['start_s']
    return int(math.ceil(span / 60.0)) + 1


def hi_pointing_plan_summary(plan: list) -> dict:
    """What the operator is shown before a session starts."""
    if not plan:
        return {'fields': 0, 'minutes': 0}
    alts = [f['alt'] for f in plan]
    azs = [f['az'] for f in plan]
    return {'fields': len([f for f in plan if not f.get('repeat')]),
            'repeat': any(f.get('repeat') for f in plan),
            'minutes': hi_pointing_minutes_needed(plan),
            'alt_range': [round(min(alts), 1), round(max(alts), 1)],
            'az_range': [round(min(azs), 1), round(max(azs), 1)],
            'plan': [{k: f.get(k) for k in ('l', 'b', 'alt', 'az', 'start_s', 'repeat')} for f in plan]}


def _hi_session_alive(output_file: str) -> bool:
    with process_lock:
        return (current_observation is not None and current_observation.get('output_file') == output_file
                and current_process is not None and current_process.poll() is None)


def _start_hi_sequencer(output_file: str, plan: list) -> None:
    hi_pointing_cancel.clear()
    t = threading.Thread(target=run_hi_sequencer, args=(output_file, plan), daemon=True)
    _hi_sequencer["thread"] = t
    t.start()


def run_hi_sequencer(output_file: str, plan: list) -> None:
    """Take a running session through its fields: point, wait for the
    slew, dwell, logging the drive position every few seconds - the D half of
    each pointing record - and write the steps file the reduction splits the
    recording by. The first field was pointed by start_observation. The
    running observation's coordinates follow the field, so the controller
    watchdog re-points to the current one if the controller drops it."""
    import hi_pointing
    path = hi_pointing.steps_path(output_file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    steps = {"recording": os.path.basename(output_file), "plan": plan, "fields": []}
    hi_pointing_state.update(running=True, recording=os.path.basename(output_file), done=0,
                             of=len(plan), error=None, field=None)

    def save():
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(steps, fh, indent=1)
        os.replace(tmp, path)

    try:
        for k, f in enumerate(plan):
            if not _hi_session_alive(output_file) or hi_pointing_cancel.is_set():
                break
            hi_pointing_state["field"] = "l=%.0f b=%+.0f" % (f['l'], f['b'])
            with process_lock:
                if current_observation and current_observation.get('output_file') == output_file:
                    current_observation.update(coord1_deg=f['l'], coord1_min=0, coord1_sec=0.0,
                                               coord2_deg=f['b'], coord2_min=0, coord2_sec=0.0)
            if k > 0:
                target = {'name': 'H I pointing', 'coord_system': 'galactic',
                          'coord1_deg': f['l'], 'coord1_min': 0, 'coord1_sec': 0.0,
                          'coord2_deg': f['b'], 'coord2_min': 0, 'coord2_sec': 0.0}
                if not srt_point_telescope(target):
                    log.warning("H I pointing: the controller refused l=%.0f b=%+.0f; skipped", f['l'], f['b'])
                    continue
                srt_wait_for_slew(cancel_event=hi_pointing_cancel)
            rec = {"l": f['l'], "b": f['b'], "repeat": bool(f.get('repeat')),
                   "settle_s": float(f.get('settle_s', hi_pointing.SETTLE_S)),
                   "arrived_unix": time.time(), "samples": []}
            end = rec["arrived_unix"] + float(f.get('dwell_s', hi_pointing.FIELD_DWELL_S))
            while time.time() < end and _hi_session_alive(output_file) and not hi_pointing_cancel.is_set():
                st = srt_get_status()
                if st and st.get('alt') is not None:
                    rec["samples"].append({"unix": time.time(), "alt": float(st['alt']), "az": float(st['az']),
                                           "true_alt": st.get('true_alt'), "true_az": st.get('true_az')})
                hi_pointing_cancel.wait(HI_POINTING_SAMPLE_S)
            rec["left_unix"] = time.time()
            steps["fields"].append(rec)
            hi_pointing_state["done"] = len(steps["fields"])
            save()
            log.info("H I pointing: l=%.0f b=%+.0f done (%d of %d)", f['l'], f['b'], k + 1, len(plan))
        save()
    except Exception as exc:                              # noqa: BLE001
        hi_pointing_state["error"] = str(exc)
        log.error("H I pointing sequencer failed: %s", exc, exc_info=True)
        save()
    finally:
        hi_pointing_state.update(running=False, field=None)


def hi_pointing_command(path: str) -> list:
    cmd = [sys.executable, os.path.join(_SCRIPT_DIR, 'hi_pointing.py'), 'analyse', path]
    if sys.platform != 'win32':
        cmd = ['nice', '-n', '19'] + (['ionice', '-c', '3'] if shutil.which('ionice') else []) + cmd
    return cmd


def update_hi_pointing(path: str) -> Optional[dict]:
    """Reduce a finished session (thread target, from stop_observation): a
    subprocess at the lowest priority, the next run may already be
    recording. The records are kept in data/hi_pointing/, never added to the
    pointing store on their own - /api/hipointing/save does that."""
    import hi_pointing
    t = _hi_sequencer.get("thread")
    hi_pointing_cancel.set()
    if t is not None and t.is_alive():
        t.join(timeout=30)
    if not os.path.exists(hi_pointing.steps_path(path)):
        log.warning("H I pointing: no steps file for %s; nothing to reduce", os.path.basename(path))
        return None
    hi_pointing_state.update(analysing=True, error=None)
    try:
        out = subprocess.run(hi_pointing_command(path), capture_output=True, text=True,
                             cwd=_SCRIPT_DIR, timeout=HI_POINTING_TIMEOUT_S)
        for ln in (out.stdout or "").splitlines():
            if ln.strip():
                log.info("%s", ln)
        if out.returncode != 0:
            hi_pointing_state["error"] = ((out.stderr or "").strip().splitlines() or ["failed"])[-1]
            log.error("H I pointing analysis of %s failed (exit %s): %s", os.path.basename(path),
                      out.returncode, (out.stderr or "").strip().splitlines()[-3:])
        return {'returncode': out.returncode, 'output': out.stdout}
    except (OSError, subprocess.TimeoutExpired) as exc:
        hi_pointing_state["error"] = str(exc)
        log.error("H I pointing analysis of %s failed: %s", os.path.basename(path), exc)
        return None
    finally:
        hi_pointing_state["analysing"] = False


def hi_pointing_results() -> list:
    """The reduced sessions on disk, newest first: a summary line each."""
    import hi_pointing
    out = []
    for p in sorted(glob.glob(os.path.join(hi_pointing.OUT_DIR, '*.json')), reverse=True):
        if p.endswith('.steps.json'):
            continue
        try:
            with open(p) as fh:
                s = json.load(fh)
        except (OSError, ValueError):
            continue
        out.append({k: s.get(k) for k in ('recording', 'analysed_utc', 'n_fields', 'n_good', 'rms_in_force',
                                          'mean_in_force', 'loo_rms', 'loo_n', 'repeat_difference', 'saved_utc')})
    return out


# Sidereal times worth a session (hi_pointing.py; the planner run at every
# hour with the measured horizon, 2026-10-27): one session covers ~180 deg of
# azimuth in two arcs, two a few hours apart ~300 deg and both tilt
# components. LST 18 falls in B0329+54's hidden hours (~LST 12.8-18.9 behind
# the northern obstruction), so it costs the pulsar monitor nothing; LST 7 is
# its azimuth complement (302 deg together); LST 20 + 0 is the best pair for
# high fields, both inside the pulsar's window.
HI_POINTING_GOOD_LST = (
    (18.0, "in the pulsar's hidden hours; pairs with LST 7"),
    (7.0, "the azimuth complement of LST 18"),
    (20.0, "the best pair with LST 0 for high fields"),
    (0.0, "the best pair with LST 20"),
)


def next_lst_time(lst_h: float, after: Optional[datetime] = None) -> datetime:
    """The next local time (naive, as the schedule keeps them) at which the
    local sidereal time is `lst_h`. GMST to a second, which is ample."""
    t = (after or datetime.now()).astimezone(timezone.utc)
    jd = t.timestamp() / 86400.0 + 2440587.5
    gmst = (18.697374558 + 24.06570982441908 * (jd - 2451545.0)) % 24.0
    lst = (gmst + SITE_LON_DEG / 15.0) % 24.0
    wait_h = ((lst_h - lst) % 24.0) / 1.00273790935
    return (t + timedelta(hours=wait_h)).astimezone().replace(tzinfo=None, second=0, microsecond=0)


@app.route('/api/hipointing/book', methods=['POST'])
def api_hipointing_book():
    """Book an H I pointing session: a schedule entry, which the monitors
    plan around like any booking (the pulsar monitor ends its run short of
    it and resumes after, as a piece of the same session)."""
    body = request.get_json(silent=True) or {}
    try:
        when = datetime.strptime(str(body.get('start', '')).strip()[:16].replace(' ', 'T'), '%Y-%m-%dT%H:%M')
        minutes = int(body.get('minutes') or HI_POINTING_MINUTES)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'give start as YYYY-MM-DDTHH:MM (local) and minutes'}), 400
    if not 10 <= minutes <= 240:
        return jsonify({'success': False, 'error': 'a session is 10 to 240 minutes'}), 400
    if when < datetime.now() - timedelta(minutes=1):
        return jsonify({'success': False, 'error': 'that time has passed'}), 400
    entry = hi_pointing_entry(when, minutes)
    schedule = load_schedule() + [entry]
    notes, clashes = _store_schedule(schedule)
    if clashes:
        return jsonify({'success': False, 'error': 'it clashes with %s' % clashes}), 409
    log.info("H I pointing: session booked for %s, up to %d min", when.strftime('%Y-%m-%d %H:%M'), minutes)
    return jsonify({'success': True, 'entry': entry})


@app.route('/api/hipointing/status', methods=['GET'])
def api_hipointing_status():
    # A session is recording from its start until its stop, which outlasts
    # the sequencer by up to its last minute; the page shows both.
    with process_lock:
        obs = current_observation if (current_observation and current_observation.get('hi_pointing')
                                      and current_process is not None and current_process.poll() is None) else None
        ends = obs.get('ends_at') if obs else None
        starting = bool(observation_starting and (starting_observation or {}).get('hi_pointing'))
    suggest = [{'lst': l, 'at': next_lst_time(l).strftime('%Y-%m-%dT%H:%M'), 'why': why}
               for l, why in HI_POINTING_GOOD_LST]
    booked = [{'start': '%sT%s' % (e.get('start_date', ''), e.get('start_time', '')),
               'minutes': e.get('duration_minutes')}
              for e in load_schedule() if e.get('hi_pointing') and e.get('enabled', True)
              and _observation_start_datetime(e) and _observation_start_datetime(e) > datetime.now()]
    return jsonify({'success': True, **hi_pointing_state, 'recording': obs is not None, 'ends_at': ends,
                    'starting': starting, 'suggest': suggest, 'booked': booked,
                    'results': hi_pointing_results()[:10], 'default_minutes': HI_POINTING_MINUTES})


@app.route('/api/hipointing/plan', methods=['GET'])
def api_hipointing_plan():
    """The fields a session started now would take, for the operator to see
    before starting one. Planned again at the start, so it can differ by a
    field if the sky has moved on."""
    import hi_pointing
    import horizon_store
    try:
        minutes = int(request.args.get('minutes') or HI_POINTING_MINUTES)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'minutes must be a number'}), 400
    start = datetime.now(timezone.utc) + timedelta(seconds=HI_POINTING_START_LEAD_S)
    try:
        plan = hi_pointing.plan_session(start, minutes, horizon_store.load_active())
    except Exception as exc:                              # noqa: BLE001
        return jsonify({'success': False, 'error': str(exc)}), 500
    return jsonify({'success': True, 'asked_minutes': minutes, **hi_pointing_plan_summary(plan)})


@app.route('/api/hipointing/start', methods=['POST'])
def api_hipointing_start():
    """Start an H I pointing session now."""
    body = request.get_json(silent=True) or {}
    sun_monitor_yield("an H I pointing session was started")
    with process_lock:
        busy = (current_process is not None and current_process.poll() is None)
        running = dict(current_observation) if busy and current_observation else None
        starting = observation_starting
    if busy or starting:
        name = (running or {}).get('name') or starting_observation_name or 'an observation'
        return jsonify({'success': False, 'error': "'%s' is already recording; stop it first" % name}), 409
    held = hardware_in_use()
    if held:
        return jsonify({'success': False, 'error': 'Cannot start H I pointing: %s' % held}), 409
    try:
        minutes = int(body.get('minutes') or HI_POINTING_MINUTES)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'minutes must be a number'}), 400
    if not 10 <= minutes <= 240:
        return jsonify({'success': False, 'error': 'a session is 10 to 240 minutes'}), 400
    entry = hi_pointing_entry(datetime.now(), minutes)
    log.info("H I pointing: starting a %d min session", minutes)
    ok = start_observation(entry)
    return jsonify({'success': ok, 'error': None if ok else 'Not started - no usable field is up, or see the Log tab'}), \
        (200 if ok else 409)


@app.route('/api/hipointing/save', methods=['POST'])
def api_hipointing_save():
    """Add a reduced session's usable fields to the pointing data, as records
    the model fit takes beside the Sun scans. Each is added once."""
    import hi_pointing
    import sun_scan
    name = os.path.basename(str((request.get_json(silent=True) or {}).get('recording') or ''))
    path = hi_pointing.result_path(name)
    if not name or not os.path.exists(path):
        return jsonify({'success': False, 'error': 'no reduced session for %r' % name}), 404
    with open(path) as fh:
        summary = json.load(fh)
    data = sun_scan.load_pointing_data()
    have = {(d.get('source'), d.get('timestamp')) for d in data}
    new = [f['record'] for f in summary.get('fields', [])
           if f.get('ok') and f.get('record') and ('hi', f['record']['timestamp']) not in have]
    for r in new:
        r['recording'] = name
    data.extend(new)
    with open(sun_scan._POINTING_DATA_FILE, 'w') as fh:
        json.dump(data, fh, indent=2)
    summary['saved_utc'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with open(path, 'w') as fh:
        json.dump(summary, fh, indent=1)
    log.info("H I pointing: %d field(s) of %s added to the pointing data (%d entries now)", len(new), name, len(data))
    return jsonify({'success': True, 'added': len(new), 'total': len(data)})


SOLAR_EXPORT_TIMEOUT_S = 600
# Two Sun runs ending close together would write the same day's files.
solar_export_lock = threading.Lock()


def solar_flux_export_command(path: str) -> list:
    """The day's solar flux products for one recording: solar_flux_export.py
    on every UTC day it touches, at the lowest CPU and disk priority, since
    the next run may already be recording."""
    cmd = [sys.executable, os.path.join(_SCRIPT_DIR, 'solar_flux_export.py'), '--recording', path]
    if sys.platform != 'win32':
        cmd = ['nice', '-n', '19'] + (['ionice', '-c', '3'] if shutil.which('ionice') else []) + cmd
    return cmd


def update_solar_flux_export(path: str) -> Optional[dict]:
    """Rewrite the FITS and RSTN3 files for a finished Sun track's day(s).
    Thread target, run from stop_observation for every solar track however it
    ended. Skips a recording outside the observations folder. Returns
    {'returncode', 'output'} or None if skipped."""
    import solar_flux_export
    if not path or not os.path.exists(path) or not solar_flux_export.in_observations(path):
        return None
    cmd = solar_flux_export_command(path)
    with solar_export_lock:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, cwd=_SCRIPT_DIR,
                                 timeout=SOLAR_EXPORT_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.error("Solar flux export failed for %s: %s", os.path.basename(path), exc)
            return {'returncode': None, 'output': str(exc)}
    if out.returncode == 0:
        for ln in out.stdout.splitlines():
            if ln.strip():
                log.info("Solar flux export: %s", ln)
    else:
        log.error("Solar flux export failed for %s (exit %s): %s", os.path.basename(path),
                  out.returncode, (out.stderr or out.stdout or '').strip().splitlines()[-3:])
    return {'returncode': out.returncode, 'output': out.stdout}


def _analyse_beam_scan(path, adopt=True):
    """Reduce a Sun drift; adopt it as the beam if it passes. Thread target."""
    import beam_scan
    beam_state.update(running=True, error=None)
    try:
        result = beam_scan.analyse_drift(path)
        try:
            plot_path = os.path.join(get_config_value("data_output_folder"), BEAM_PLOT)
            beam_scan.plot_beam(result, plot_path)
            beam_state["plot_stamp"] = int(time.time())
        except Exception as exc:                          # noqa: BLE001
            log.warning("Beam scan plot failed: %s", exc)
        summary = _beam_summary(result)
        beam_state["last"] = summary
        if result.get("ok"):
            if adopt:
                beam_scan.save_beam_calibration(result)
                log.info("Beam measured from %s and adopted: main lobe %.1f sq deg, FWHM-equivalent "
                         "%.2f deg, sides %.1f/%.1f, Sun %.1fx the baseline",
                         os.path.basename(path), result["solid_angle_sq_deg"], result["fwhm_deg"],
                         result["sides"]["before"]["solid_angle_sq_deg"],
                         result["sides"]["after"]["solid_angle_sq_deg"], result["peak_over_baseline"])
            else:
                log.info("Beam scan %s analysed (not adopted): %.1f sq deg, %.2f deg",
                         os.path.basename(path), result["solid_angle_sq_deg"], result["fwhm_deg"])
        else:
            log.warning("Beam scan %s NOT adopted: %s", os.path.basename(path), "; ".join(result.get("why", [])))
        return result
    except Exception as exc:                              # noqa: BLE001
        log.error("Beam scan analysis failed for %s: %s", path, exc, exc_info=True)
        beam_state["error"] = str(exc)
        return None
    finally:
        beam_state["running"] = False


def beam_scan_entry(now: datetime, minutes: int = None) -> dict:
    """A Sun drift laid out for the beam: parked where the Sun will be at the
    scan's mid-point, long enough to see both sidelobes and the baseline."""
    import beam_scan
    minutes = int(minutes or beam_scan.DRIFT_MINUTES)
    crossing = now + timedelta(minutes=minutes / 2.0)
    return {
        'name': 'Beam: Sun drift', 'beam_scan': True,
        'comment': 'Beam measurement (beam_scan.py): the main lobe integrated from the Sun crossing.',
        'coord_system': 'drift', 'drift_frame': 'object', 'object_name': 'sun',
        'coord1_deg': 0, 'coord1_min': 0, 'coord1_sec': 0.0,
        'coord2_deg': 0, 'coord2_min': 0, 'coord2_sec': 0.0,
        'drift_time': crossing.strftime('%H:%M'), 'drift_window_min': 30,
        'start_date': now.strftime('%Y-%m-%d'), 'start_time': now.strftime('%H:%M'),
        'duration_minutes': minutes, 'integration_time_s': beam_scan.DRIFT_INTEGRATION_S,
        'end_action': 'stow', 'sdr_type': 'b210', 'enabled': True,
        # A parked scan carries whatever count error it starts with for the
        # whole run, and the beam's centre is judged from the crossing.
        'respect_local_horizon': True, 'home_first': True,
    }


@app.route('/api/beam/status', methods=['GET'])
def api_beam_status():
    import beam_scan
    import observatory
    in_force = beam_scan.load_beam_calibration()
    return jsonify({
        'success': True,
        'running': beam_state["running"],
        'error': beam_state["error"],
        'in_force': _beam_summary(in_force),
        'last': beam_state["last"],
        'archive': beam_scan.list_beam_calibrations(),
        'plot_stamp': beam_state["plot_stamp"],
        'reference_fwhm_deg': observatory.BEAM_FWHM_REF_DEG,
        'effective_area_m2': observatory.effective_area_m2(),
        'drift_minutes': beam_scan.DRIFT_MINUTES,
    })


@app.route('/api/beam/start', methods=['POST'])
def api_beam_start():
    """Start the beam's Sun drift now: two hours, reduced when it ends."""
    body = request.get_json(silent=True) or {}
    sun_monitor_yield("a beam scan was started")
    with process_lock:
        busy = (current_process is not None and current_process.poll() is None)
        running = dict(current_observation) if busy and current_observation else None
        starting = observation_starting
    if busy or starting:
        name = (running or {}).get('name') or starting_observation_name or 'an observation'
        return jsonify({'success': False, 'error': "'%s' is already recording; stop it first" % name}), 409
    held = hardware_in_use()
    if held:
        return jsonify({'success': False, 'error': 'Cannot start a beam scan: %s' % held}), 409
    entry = beam_scan_entry(datetime.now(), body.get('minutes'))
    apply_horizon_trim(entry)
    if entry.get('horizon_blocked'):
        return jsonify({'success': False, 'error': 'The Sun is behind the measured horizon: %s'
                        % entry.get('horizon_note')}), 409
    if entry.get('horizon_note'):
        return jsonify({'success': False, 'error': 'The Sun does not stay clear of the horizon for the '
                        'whole scan (%s); start earlier in the day' % entry['horizon_note']}), 409
    log.info("Beam scan: starting a %d min Sun drift", entry['duration_minutes'])
    ok = start_observation(entry)
    return jsonify({'success': ok, 'entry': entry,
                    'error': None if ok else 'Failed to start - see the Log tab'}), (200 if ok else 500)


@app.route('/api/beam/analyse', methods=['POST'])
def api_beam_analyse():
    """Reduce a Sun drift recording on file; adopt it if it passes (or if forced)."""
    import beam_scan
    body = request.get_json(silent=True) or {}
    name = os.path.basename(str(body.get('file') or ''))
    if not name:
        return jsonify({'success': False, 'error': 'no file given'}), 400
    path = os.path.join(observations_folder(), name)
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': 'no such recording: %s' % name}), 404
    if beam_state["running"]:
        return jsonify({'success': False, 'error': 'a beam analysis is already running'}), 409
    result = _analyse_beam_scan(path, adopt=bool(body.get('adopt', True)))
    if result is None:
        return jsonify({'success': False, 'error': beam_state["error"]}), 500
    if body.get('force') and not result.get('ok'):
        beam_scan.save_beam_calibration(result)
        log.warning("Beam scan %s adopted by force despite: %s", name, "; ".join(result.get("why", [])))
    return jsonify({'success': True, 'result': _beam_summary(result),
                    'in_force': _beam_summary(beam_scan.load_beam_calibration())})


@app.route('/api/beam/plot', methods=['GET'])
def api_beam_plot():
    from flask import send_file
    path = os.path.join(get_config_value("data_output_folder"), BEAM_PLOT)
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': 'no beam plot yet'}), 404
    return send_file(path, mimetype='image/png', max_age=0)


@app.route('/api/calday/apply', methods=['POST'])
def api_calday_apply():
    """Apply the fitted pointing model to the ESP32 controller settings."""
    from sun_scan import load_pointing_model
    model = load_pointing_model()
    if not model or not model.get("success"):
        return jsonify({'success': False, 'error': 'No valid pointing model to apply'})
    # Geometry checks only say the four parameters are separable, not that they
    # were actually measured.  The fit already reports how significant each
    # parameter is and how well it describes the scans, so require both before
    # anything is pushed to the telescope.
    try:
        geometry_valid = (
            int(model.get("n_scans", 0)) >= 4 and
            float(model.get("az_coverage_deg", 0)) >= 30 and
            math.isfinite(float(model.get("condition_number", float("inf")))) and
            float(model.get("condition_number", float("inf"))) <= 1e4
        )
    except (TypeError, ValueError):
        geometry_valid = False
    if not geometry_valid:
        return jsonify({
            'success': False,
            'error': ('Saved model predates the calibration quality checks or has '
                      'insufficient coverage; fit the model again before applying'),
        })

    # A model whose tilt terms were held at an earlier fit's values carries no
    # tilt significance of its own (None): the tilt was established by that
    # fit, and this one measured the beam terms. The gate is for a fit that
    # tried to measure the tilt and could not.
    held = model.get("held_terms") or {}
    tilt_held = "AN" in held and "AE" in held
    try:
        significance = (None if tilt_held and model.get("min_tilt_significance") is None
                        else float(model["min_tilt_significance"]))
        chi_squared = float(model["reduced_chi_squared"])
    except (KeyError, TypeError, ValueError):
        return jsonify({
            'success': False,
            'error': ('Saved model predates the tilt significance and chi-squared '
                      'checks; fit the model again before applying'),
        })
    if significance is not None and (
            not math.isfinite(significance) or significance < CALDAY_MIN_TILT_SIGNIFICANCE):
        return jsonify({
            'success': False,
            'error': (f'Mount tilt is only measured to {significance:.1f} sigma; '
                      f'at least {CALDAY_MIN_TILT_SIGNIFICANCE:.0f} is required. '
                      'Collect scans across a wider spread of Sun positions - '
                      'a morning set as well as an afternoon one.'),
        })
    if not math.isfinite(chi_squared) or chi_squared > CALDAY_MAX_REDUCED_CHI_SQUARED:
        return jsonify({
            'success': False,
            'error': (f'Model does not describe the scans (reduced chi-squared '
                      f'{chi_squared:.1f}, limit {CALDAY_MAX_REDUCED_CHI_SQUARED:.0f}); '
                      'the residuals are far larger than the scan uncertainties, so '
                      'something other than mount tilt is moving the pointing.'),
        })

    # Update ESP32 controller
    if not SRT_CONTROLLER_URL:
        return jsonify({'success': False,
                        'error': 'SRT controller URL is disabled; cannot apply the model'})

    # The model is sent as itself. It used to be smuggled across as a fictitious
    # observer latitude and longitude plus a write to the operator's pointing
    # offset boxes, which left the controller reporting a location the telescope
    # is not at and put half the calibration somewhere a reboot erased. The
    # observer position is the true site position and is no longer touched here.
    from sun_scan import pointing_model_document
    try:
        document = pointing_model_document(model, fitted_utc=model.get("fitted_utc"))
    except (ValueError, TypeError) as exc:
        return jsonify({
            'success': False,
            'error': (f'Model cannot be sent to the controller: {exc}. '
                      'Saved models fitted before the resident pointing model do '
                      'not carry the fitted terms; fit the model again.'),
        })

    result = srt_api_call("/pointing/apply", json_body=document, timeout=10)
    if not (result and result.get("ok")):
        detail = (result or {}).get("error") or result
        return jsonify({'success': False,
                        'error': f'Controller rejected the pointing model: {detail}'}), 502

    log.info("Applied pointing model to ESP32: %s",
             ", ".join(f"{k}={v:+.4f}" for k, v in document["terms"].items()))

    return jsonify({
        'success': True,
        'terms': document["terms"],
        'n_scans': document["n_scans"],
        'fitted_utc': document["fitted_utc"],
        'controller_model': result.get("model"),
    })


@app.route('/api/calday/model', methods=['GET'])
def api_calday_model():
    from sun_scan import load_pointing_model
    model = load_pointing_model()
    return jsonify(model or {'success': False, 'error': 'No model fitted yet'})


# =============================================================================
# Horizon scan
# =============================================================================

@app.route('/api/instrument', methods=['GET'])
def api_instrument():
    """The fixed instrument every scheduled observation records with (issue
    #27), for the pages to show - read-only by design."""
    import tuning
    inst = instrument_in_force()
    plan = tuning.h1_subband_plan(inst)
    return jsonify({
        'success': True,
        'instrument': inst,
        'description': tuning.describe_instrument(inst),
        'lo_mhz': inst['lo_hz'] / 1e6,
        'sample_rate_mhz': inst['sample_rate_hz'] / 1e6,
        'gain_db': inst['gain_db'],
        'h1_band_mhz': [inst['h1_band_hz'][0] / 1e6, inst['h1_band_hz'][1] / 1e6],
        'h1_channel_khz': plan['channel_width_hz'] / 1e3,
        'h1_channels': int(round((inst['h1_band_hz'][1] - inst['h1_band_hz'][0])
                                 / plan['channel_width_hz'])),
        'continuum_band_mhz': [inst['continuum_band_hz'][0] / 1e6,
                               inst['continuum_band_hz'][1] / 1e6],
        'pilot': inst.get('pilot'),
        'pilot_description': __import__('pilot').describe(inst.get('pilot')),
        'wide_channels': inst['wide_channels'],
        'wide_channel_khz': inst['sample_rate_hz'] / inst['wide_channels'] / 1e3,
        'overridden': sorted(k for k in tuning.INSTRUMENT_KEYS
                             if load_config().get('receiver_' + k) not in (None, '')),
    })


@app.route('/api/tuning', methods=['GET'])
def api_tuning():
    """What the receiver will actually be tuned to, for a requested setup.

    The page asks rather than working it out, so there is one implementation of
    the rule and the number shown is the number used.
    """
    from tuning import describe_tuning, plan_tuning
    try:
        centre = float(request.args.get('center_freq_mhz', 1420.405752)) * 1e6
        bandwidth = float(request.args.get('bandwidth_mhz', 2.4)) * 1e6
        channels = int(float(request.args.get('channels', 4096)))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'bad tuning request'}), 400
    plan = plan_tuning(centre, bandwidth, channels)
    plan['description'] = describe_tuning(plan)
    plan['success'] = True
    return jsonify(plan)


@app.route('/api/horizon/start', methods=['POST'])
def api_horizon_start():
    global horizon_thread
    # One shared matrix rather than this endpoint's own list; see
    # hardware_in_use for the four holes that drift produced.
    sun_monitor_yield("a horizon scan was started")
    busy = hardware_in_use()
    if busy:
        return jsonify({'success': False, 'error': 'Cannot start a horizon scan: %s' % busy}), 409

    if horizon_state["running"]:
        return jsonify({'success': False, 'error': 'A horizon scan is already running'}), 409
    if sun_scan_state["running"] or cal_day_state["running"]:
        return jsonify({'success': False,
                        'error': 'A Sun scan or calibration day is using the telescope'}), 409
    with process_lock:
        observing = current_process is not None and current_process.poll() is None
    if observing:
        return jsonify({'success': False,
                        'error': 'An observation is running; it owns the SDR'}), 409
    params = request.json or {}
    horizon_thread = threading.Thread(target=_run_horizon_scan, args=(params,),
                                      daemon=True)
    horizon_thread.start()
    return jsonify({'success': True})


@app.route('/api/horizon/stop', methods=['POST'])
def api_horizon_stop():
    horizon_cancel.set()
    return jsonify({'success': True})


@app.route('/api/interference/start', methods=['POST'])
def api_interference_start():
    """Start an interference survey (interference_scan.py)."""
    global interference_thread
    sun_monitor_yield("an interference survey was started")
    busy = hardware_in_use()
    if busy:
        return jsonify({'success': False, 'error': 'Cannot start an interference survey: %s' % busy}), 409
    params = request.get_json(silent=True) or {}
    try:
        alt = float(params.get("alt", 10.0))
        az_step = float(params.get("az_step", 5.0))
        dwell = float(params.get("dwell_s", 60.0))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'altitude, step and dwell must be numbers'}), 400
    if not (0.0 < alt <= 89.0 and 0.5 <= az_step <= 90.0 and 7.0 <= dwell <= 1800.0):
        return jsonify({'success': False,
                        'error': 'altitude 0-89 deg, azimuth step 0.5-90 deg, dwell 7-1800 s'}), 400
    interference_state.update(running=True, progress=0, total=0, point_info=None, error=None,
                              started_utc=datetime.now(timezone.utc).isoformat())
    interference_thread = threading.Thread(target=_run_interference_scan, args=(params,), daemon=True)
    interference_thread.start()
    return jsonify({'success': True})


@app.route('/api/interference/stop', methods=['POST'])
def api_interference_stop():
    interference_cancel.set()
    return jsonify({'success': True})


@app.route('/api/interference/status', methods=['GET'])
def api_interference_status():
    return jsonify({k: interference_state[k] for k in
                    ("running", "progress", "total", "point_info", "error", "started_utc", "last_name")})


@app.route('/api/interference/scans', methods=['GET'])
def api_interference_scans():
    import interference_scan as isc
    return jsonify({'success': True, 'scans': isc.list_scans(interference_dir())})


@app.route('/api/interference/plot', methods=['GET'])
def api_interference_plot():
    """A survey as a PNG. ?name= (default newest), ?mode=floor|median, ?stat=mean|peak."""
    from flask import send_file
    import interference_scan as isc
    name = request.args.get('name')
    if not name:
        scans = isc.list_scans(interference_dir())
        if not scans:
            return jsonify({'success': False, 'error': 'No interference survey yet'}), 404
        name = scans[0]["name"]
    try:
        path = isc.scan_path(interference_dir(), name)
    except ValueError:
        return jsonify({'success': False, 'error': 'Bad survey name'}), 400
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': 'No such survey'}), 404
    mode = request.args.get('mode', 'floor')
    stat = request.args.get('stat', 'mean')
    if mode not in ('floor', 'median') or stat not in ('mean', 'peak'):
        return jsonify({'success': False, 'error': 'mode floor|median, stat mean|peak'}), 400
    floor = None
    try:
        import horizon_store
        profile = horizon_store.load_active()
        if profile:
            floor = lambda az: horizon_store.horizon_floor(profile, az)   # noqa: E731
    except Exception:                                 # noqa: BLE001
        floor = None
    with observe_plot_lock:                           # pyplot is not thread-safe
        png = isc.plot_scan(isc.load_scan(path), mode=mode, stat=stat, horizon_floor=floor)
    return send_file(io.BytesIO(png), mimetype='image/png')


@app.route('/api/horizon/status', methods=['GET'])
def api_horizon_status():
    return jsonify({
        'running': horizon_state["running"],
        'progress': horizon_state["progress"],
        'total': horizon_state["total"],
        'point_info': horizon_state["point_info"],
        'error': horizon_state["error"],
        'started_utc': horizon_state["started_utc"],
    })


@app.route('/api/horizon/profile', methods=['GET'])
def api_horizon_profile():
    """The stored profile, summarised - the raw cuts are far too big for the UI.

    Defaults to the horizon in force. `?name=` reads any archived scan instead,
    so two can be compared before one of them is chosen.
    """
    import horizon_store
    from horizon_scan import load_horizon_profile, profile_floors
    name = request.args.get('name')
    if name:
        try:
            profile = horizon_store.load_profile(name)
        except ValueError:
            return jsonify({'success': False, 'error': 'Bad profile name'}), 400
    else:
        profile = load_horizon_profile()
    if not profile:
        return jsonify({'success': False, 'error': 'No horizon profile measured yet'})
    entries = profile.get("entries", [])
    return jsonify({
        'success': True,
        'measured_utc': profile.get("finished_utc"),
        'name': horizon_store.profile_name(profile),
        'date': horizon_store.profile_date(profile),
        'active_name': horizon_store.active_name(),
        'is_active': horizon_store.profile_name(profile) == horizon_store.active_name(),
        # Carried so the page can say so: a profile measured with the demo SDR
        # describes a synthetic horizon and must never be mistaken for the
        # observatory's, least of all by whoever later wires it into the
        # exclusion of real observations.
        'sdr_type': profile.get("sdr_type"),
        'n_azimuths': profile.get("n_azimuths"),
        'az_step_deg': profile.get("az_step_deg"),
        'duration_s': profile.get("duration_s"),
        'clearance_fraction': profile.get("clearance_fraction"),
        'beam_fwhm_deg': profile.get("beam_fwhm_deg"),
        'strips': profile.get("strips", []),
        'sky_references': [
            {'utc': r.get('utc'), 'level': r.get('level'), 'sigma': r.get('sigma')}
            for r in profile.get("sky_references", [])
        ],
        'complete': profile.get("complete"),
        'floors': profile_floors(profile),
        'azimuths': [
            {
                'az': e["az_deg"],
                'edge': (e["fit"] or {}).get("edge_reported_deg"),
                'clear': (e["fit"] or {}).get("alt_clear"),
                'estimator': (e["fit"] or {}).get("estimator"),
                'quality': (e["fit"] or {}).get("quality"),
            } for e in entries
        ],
    })


@app.route('/api/horizon/profiles', methods=['GET'])
def api_horizon_profiles():
    """Every horizon we have measured, newest first, with the chosen one flagged.

    They are kept rather than overwritten because the horizon is seasonal: the
    trees leaf out and are cut back, so an older scan is not a worse scan, and
    which one describes the sky today is a judgement the operator makes.
    """
    import horizon_store
    return jsonify({'success': True,
                    'profiles': horizon_store.list_profiles(),
                    'active': horizon_store.active_name(),
                    'chosen': horizon_store.active_record()})


@app.route('/api/horizon/profiles/select', methods=['POST'])
def api_horizon_select():
    """Choose which measured horizon the rest of the system believes."""
    import horizon_store
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if not name:
        return jsonify({'success': False, 'error': 'No profile named'}), 400
    try:
        record = horizon_store.set_active(name, note=str(data.get('note') or ''))
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({'success': False, 'error': str(exc)}), 404
    log.info("Horizon in force set to %s%s", record['active'],
             (" (%s)" % record['note']) if record['note'] else "")
    return jsonify({'success': True, 'active': record['active'],
                    'profiles': horizon_store.list_profiles()})


@app.route('/api/horizon/landscape', methods=['GET'])
def api_horizon_landscape():
    """The measured horizon as a Stellarium landscape, ready to install.

    Polygonal rather than a panorama: Stellarium fills the ground below a list
    of azimuth/altitude pairs, so what it draws is the measurement itself
    rather than an artist's impression of it. `use=clearance` (default) draws
    the radiometrically clean sky, `use=edge` the geometric skyline.
    """
    from horizon_scan import load_horizon_profile, zip_stellarium_landscape
    use = 'edge' if request.args.get('use') == 'edge' else 'clearance'
    profile = load_horizon_profile()
    if not profile:
        return jsonify({'success': False,
                        'error': 'No horizon profile measured yet'}), 404
    data_folder = get_config_value("data_output_folder")
    os.makedirs(data_folder, exist_ok=True)
    zip_path = os.path.join(data_folder, f"acreroad_{use}_landscape.zip")
    try:
        zip_stellarium_landscape(profile, zip_path, use=use)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    from flask import send_file
    return send_file(zip_path, mimetype='application/zip', as_attachment=True,
                     download_name=os.path.basename(zip_path))


@app.route('/api/horizon/skyplot', methods=['GET'])
def api_horizon_skyplot():
    """The available sky as an equal-area polar chart.

    Drawn on demand rather than only at the end of a scan, because it has to
    follow whichever profile is in force - and because it is cheap. Cached per
    profile name, so switching between two scans to compare them redraws each
    once and then serves from disk.
    """
    import horizon_store
    from horizon_scan import generate_sky_plot, load_horizon_profile
    name = request.args.get('name')
    if name:
        try:
            profile = horizon_store.load_profile(name)
        except ValueError:
            return jsonify({'success': False, 'error': 'Bad profile name'}), 400
    else:
        profile = load_horizon_profile()
    if not profile:
        return ('', 404)
    folder = get_config_value("data_output_folder")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "sky_%s.png" % horizon_store.profile_name(profile))
    if not os.path.isfile(path):
        try:
            generate_sky_plot(profile, path)
        except (ImportError, ValueError) as exc:
            log.warning("Could not draw the sky plot: %s", exc)
            return ('', 404)
    from flask import send_file
    return send_file(path, mimetype='image/png')


@app.route('/api/horizon/plot', methods=['GET'])
def api_horizon_plot():
    plot_path = os.path.join(get_config_value("data_output_folder"),
                             "horizon_profile.png")
    if os.path.isfile(plot_path):
        from flask import send_file
        return send_file(plot_path, mimetype='image/png')
    return ('', 404)


# =============================================================================
# Safety camera
# =============================================================================

# The camera is a stream that runs only while somebody is watching, and both
# the snapshot and the live feed are served from it.
#
# One-shot capture - start the camera, take a frame, stop it - was the first
# design, and it cannot be made both quick and right on this camera: every
# stream start costs 1.7-5.6 s before the first frame arrives (the USB device
# autosuspends 2 s after it is closed and is slow to come back), and the
# camera restarts its automatic exposure from a fixed bright state on every
# start, taking one to four seconds (17 frames under overcast, still moving at
# 40 in sunshine) to settle. So a fixed frame count was either slow or washed
# out, and the page's auto-refresh showed exactly the unsettled frames.
# Writing the V4L2 controls first makes no difference to either (measured
# 2026-09-08). Alongside a stream that had been live for ten seconds, a frame
# arrived in 30 ms, settled - which is what every other camera application
# gets for free by streaming continuously.
#
# So the scheduler streams too, on demand: the first request starts a
# gst-launch process emitting motion-JPEG at the camera's own rate (22 fps at
# 640x480, 66 kB a frame, 4.6% of a core) into a pipe; a reader thread keeps
# the last second of frames in memory and hands each new one to every open
# viewer of /api/camera/stream; /api/camera/snapshot serves the newest settled
# frame. The process is stopped CAMERA_IDLE_S after the last snapshot with no
# viewer connected, so nothing holds the camera across an overnight run unless
# someone is looking at it. The stream reads the V4L2 device directly (see
# _camera_stream_command for why not PipeWire), so while it runs it holds the
# camera; nothing else on this host uses it.
_camera_lock = threading.Lock()
CAMERA_CAPTURE_TIMEOUT = 20      # s: longest a request waits for a frame
CAMERA_JPEG_QUALITY = 80
CAMERA_HISTORY_S = 1.0           # frames kept in memory, for the settle check
CAMERA_SETTLE_MIN_S = 1.5        # at least this much stream before the first frame is judged
CAMERA_SETTLE_SPAN_S = 0.4       # ...compared with a frame this much older
CAMERA_SETTLE_MEAN = 2.0         # settled once the mean level moves less than this (of 255)
CAMERA_SETTLE_CLUMP = 0.25       # ...and under this fraction of pixels share one value near the top
CAMERA_SETTLE_MAX_S = 10.0       # ...or after this long from a cold start, whichever first
                                 # (a cold start needs up to 5.6 s + 2 s to converge)
CAMERA_IDLE_S = 120.0            # stream stops this long after the last request, with no viewer
CAMERA_VIEWER_BACKLOG = 2        # frames queued per viewer; a slow one drops frames, never lags
CAMERA_STREAM_MARKER = "srt-camera"   # multipart boundary; also how a stale process is recognised

# The one-shot V4L2 fallback (no desktop session, so no PipeWire) still pays the
# cold start per frame; twenty frames is where the exposure settled plus margin.
CAMERA_FRAMES = 20

# The running stream, or None. Fields: process, started, first_frame,
# last_request, stderr (a file), frames (deque of (monotonic, jpeg)), viewers
# (set of queues), lock (for frames/viewers/last_request, which the reader
# thread and the request handlers both touch). Replaced only under
# _camera_lock, which is also what serialises starting and stopping it.
_camera_stream: Optional[dict] = None


def _camera_env() -> dict:
    """Environment for the capture subprocess.

    Two things have to be right. PipeWire is reached through the user runtime
    directory, which is present when the scheduler is started from the desktop
    launcher but is worth defaulting rather than assuming. And the capture uses
    the *system* GStreamer, because radioconda's build has neither pipewiresrc
    nor v4l2src: conda's library and plugin paths must not be handed to it or it
    loads half of one installation and half of the other.
    """
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    for conda_var in ("GST_PLUGIN_PATH", "GST_PLUGIN_SYSTEM_PATH", "LD_LIBRARY_PATH"):
        env.pop(conda_var, None)
    return env


def _camera_resolution(cfg: dict) -> tuple[int, int]:
    """Requested capture size, falling back to the default on anything odd."""
    text = str(cfg.get("camera_resolution") or _DEFAULT_CONFIG["camera_resolution"])
    try:
        width, height = (int(part) for part in text.lower().split("x", 1))
        if width > 0 and height > 0:
            return width, height
    except (TypeError, ValueError):
        pass
    log.warning("Ignoring camera_resolution %r; using %s",
                text, _DEFAULT_CONFIG["camera_resolution"])
    return (int(part) for part in _DEFAULT_CONFIG["camera_resolution"].split("x"))


def _apply_camera_controls(device: str, controls: dict) -> None:
    """Set the named V4L2 controls on the device before a capture.

    Done by ioctl rather than v4l2-ctl: v4l-utils is not installed and cannot be
    (no sudo), and the processing-unit controls are settable on a brief O_RDWR
    open even while PipeWire holds the device for streaming. Best-effort: a
    control that is missing, out of range, or a device that will not open must
    never stop the snapshot, so nothing here raises. Names match the V4L2
    control names exactly, case-insensitively; values are clamped to range.
    """
    if not controls or not os.path.exists(device):
        return
    import struct
    import fcntl
    def _iowr(nr, size):                       # _IOWR('V', nr, size)
        return (3 << 30) | (size << 16) | (ord('V') << 8) | nr
    QC_FMT = "II32siiiiI2I"                     # struct v4l2_queryctrl
    CT_FMT = "Ii"                              # struct v4l2_control
    QUERYCTRL = _iowr(36, struct.calcsize(QC_FMT))
    S_CTRL = _iowr(28, struct.calcsize(CT_FMT))
    NEXT_CTRL, DISABLED = 0x80000000, 0x0001
    want = {str(k).strip().lower(): int(v) for k, v in controls.items()}
    try:
        fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)
    except OSError as exc:
        log.debug("camera controls: cannot open %s: %s", device, exc)
        return
    try:
        cid = NEXT_CTRL
        while want:
            buf = bytearray(struct.pack(QC_FMT, cid, 0, b"", 0, 0, 0, 0, 0, 0, 0))
            try:
                fcntl.ioctl(fd, QUERYCTRL, buf, True)
            except OSError:
                break                          # no more controls to enumerate
            rid, _typ, name, mn, mx, _step, _dfl, flags, _r0, _r1 = struct.unpack(QC_FMT, buf)
            key = name.split(b"\0")[0].decode("ascii", "replace").strip().lower()
            if key in want and not (flags & DISABLED):
                val = max(mn, min(mx, want.pop(key)))
                try:
                    fcntl.ioctl(fd, S_CTRL, bytearray(struct.pack(CT_FMT, rid, val)), True)
                except OSError as exc:
                    log.debug("camera controls: set %s=%s failed: %s", key, val, exc)
            cid = rid | NEXT_CTRL
        if want:
            log.debug("camera controls: not found on %s: %s", device, ", ".join(want))
    finally:
        os.close(fd)


def _camera_stream_command(width: int, height: int, target: str,
                           device: str = "/dev/video0") -> list:
    """The capture pipeline. Straight from the V4L2 device unless a PipeWire
    target is configured. Through PipeWire it worked only while someone was
    logged in at the console: WirePlumber 0.4 offers devices only to a user
    with an active session on the seat, so when the desktop was logged out and
    the seat went to the GDM greeter (found 2026-09-29) every device vanished
    from PipeWire and pipewiresrc failed with "target not found", while the
    one-shot snapshot, reading the device directly, went on working. The
    scheduler is in the video group, so v4l2src needs no session; the device
    is idle between streams (the one-shot fallback is only used when no
    stream is running)."""
    gst = shutil.which("gst-launch-1.0", path="/usr/bin:/bin")
    if not gst:
        return []
    if target:
        source = ["pipewiresrc", f"target-object={target}"]
    else:
        source = ["v4l2src", f"device={device}"]
    return [gst, "-q"] + source + [
        "!", "videoconvert", "!", "videoscale",
        "!", f"video/x-raw,width={width},height={height}",
        "!", "jpegenc", f"quality={CAMERA_JPEG_QUALITY}",
        "!", "multipartmux", f"boundary={CAMERA_STREAM_MARKER}",
        "!", "fdsink", "fd=1", "sync=false",
    ]


def _reap_stale_camera_streams() -> None:
    """At start-up, stop any stream a previous scheduler left behind.

    The clean shutdown path stops the stream; a scheduler killed outright
    cannot, and the orphan would go on streaming the camera at 5% of a core
    until someone noticed. Recognised by the multipart boundary in its
    command line, so nothing else's gst-launch is touched. (Not
    PR_SET_PDEATHSIG: that fires when the parent *thread* exits, and the
    thread that starts the stream is a request handler that ends seconds
    later - which is exactly what happened the first time.)
    """
    marker = f"boundary={CAMERA_STREAM_MARKER}".encode()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        if argv and argv[0].endswith(b"gst-launch-1.0") and marker in argv:
            log.warning("Stopping a camera stream left by a previous scheduler (pid %s)", entry)
            try:
                os.kill(int(entry), signal.SIGTERM)
            except OSError:
                pass


def _start_camera_stream(width: int, height: int, target: str,
                         device: str = "/dev/video0") -> str:
    """Start the stream. Returns '' or why it could not. Caller holds _camera_lock."""
    global _camera_stream
    command = _camera_stream_command(width, height, target, device)
    if not command:
        return "the system gst-launch-1.0 is not installed"
    stderr = tempfile.TemporaryFile(prefix="srt-camera-")
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr,
                                   env=_camera_env())
    except OSError as exc:
        stderr.close()
        return f"could not start gst-launch-1.0: {exc}"
    now = time.monotonic()
    stream = {"process": process, "started": now, "first_frame": None, "last_request": now,
              "stderr": stderr, "frames": collections.deque(), "viewers": set(),
              "lock": threading.Lock()}
    _camera_stream = stream
    log.info("Camera stream started (%dx%d, motion-JPEG)", width, height)
    threading.Thread(target=_camera_stream_reader, args=(stream,), daemon=True).start()
    threading.Thread(target=_camera_stream_watch, args=(stream,), daemon=True).start()
    return ""


def _stop_camera_stream(reason: str) -> None:
    """Stop the stream and release its viewers. Caller holds _camera_lock."""
    global _camera_stream
    stream, _camera_stream = _camera_stream, None
    if stream is None:
        return
    process = stream["process"]
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    _publish_frame(stream, None)             # every viewer's generator ends
    try:
        stream["stderr"].close()
    except Exception:
        pass
    log.info("Camera stream stopped: %s", reason)


def _camera_stream_error(stream: dict) -> str:
    """Why a stream that has exited did so, from its stderr."""
    try:
        stream["stderr"].seek(0)
        lines = stream["stderr"].read().decode(errors="replace").strip().splitlines()
    except Exception:
        lines = []
    return lines[-1] if lines else f"gst-launch-1.0 exited with code {stream['process'].poll()}"


def _iter_multipart_jpegs(fp):
    """Yield each JPEG from a multipart/x-mixed-replace stream as bytes.

    multipartmux writes '--boundary', a Content-Type line, a Content-Length
    line, a blank line, the data, and a line break; the length is what makes
    this exact, so no marker scanning of the JPEG itself.
    """
    while True:
        length = None
        while True:
            line = fp.readline()
            if not line:
                return
            if line in (b"\r\n", b"\n"):
                if length is not None:
                    break
                continue                              # the break after a body
            if line.lower().startswith(b"content-length:"):
                try:
                    length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    return
        data = fp.read(length)
        if len(data) < length:
            return
        yield data


def _publish_frame(stream: dict, jpeg: bytes | None) -> None:
    """Record a frame and hand it to every viewer; None tells viewers to stop."""
    now = time.monotonic()
    with stream["lock"]:
        if jpeg is not None:
            if stream["first_frame"] is None:
                stream["first_frame"] = now
            frames = stream["frames"]
            frames.append((now, jpeg))
            while frames and now - frames[0][0] > CAMERA_HISTORY_S:
                frames.popleft()
        viewers = list(stream["viewers"])
    for q in viewers:
        try:
            q.put_nowait((now, jpeg))
        except queue.Full:
            pass                                  # a slow viewer skips frames


def _camera_stream_reader(stream: dict) -> None:
    """Read frames off the process for as long as it produces them."""
    try:
        for jpeg in _iter_multipart_jpegs(stream["process"].stdout):
            _publish_frame(stream, jpeg)
    except (OSError, ValueError):
        pass
    # EOF: the process has gone (or is going); the watcher reports it.


def _camera_stream_idle(stream: dict, now: float | None = None) -> bool:
    """Nobody viewing, and no snapshot asked for in CAMERA_IDLE_S."""
    now = time.monotonic() if now is None else now
    with stream["lock"]:
        return not stream["viewers"] and now - stream["last_request"] > CAMERA_IDLE_S


def _camera_stream_watch(stream: dict) -> None:
    """Stop the stream once nobody is watching, or notice it has died."""
    while True:
        time.sleep(1.0)
        with _camera_lock:
            if _camera_stream is not stream:
                return                      # replaced or already stopped
            if stream["process"].poll() is not None:
                log.warning("Camera stream exited on its own: %s", _camera_stream_error(stream))
                _stop_camera_stream("exited")
                return
            if _camera_stream_idle(stream):
                _stop_camera_stream("nobody watching for %ds" % CAMERA_IDLE_S)
                return


def _frame_exposure(jpeg: bytes) -> tuple[float, float] | None:
    """(mean level, clump), or None if the bytes do not decode.

    The clump is the fraction of pixels within one level of the single most
    common value in the upper half of the histogram: a blown-out frame piles
    37-57% of its pixels onto the cap, a settled one 10-17% (an overcast sky
    is genuinely uniform). Not "pixels at the maximum": JPEG ringing puts a
    few pixels above the true cap, so the maximum is never where the pile is.
    """
    try:
        from PIL import Image
        import numpy as np
        with Image.open(io.BytesIO(jpeg)) as im:
            grey = np.asarray(im.convert("L"))
        hist = np.bincount(grey.ravel(), minlength=256)
        upper = hist.copy()
        upper[:128] = 0
        cap = int(upper.argmax())
        clump = float(hist[max(0, cap - 1):cap + 2].sum()) / grey.size
        return float(grey.mean()), clump
    except Exception:
        return None


def _settled_frame(stream: dict, now: float | None = None) -> tuple[bytes, float] | None:
    """The newest frame, once the exposure has settled - else None.

    Judged from the frames themselves: the camera restarts its auto-exposure
    from a fixed bright state on every stream start and converges by an
    erratic staircase - a pause, then a jump - so neither a fixed wait nor a
    stable file size was a safe signal (3 s served a 38%-saturated frame in
    sunshine, and so did "two consecutive JPEG sizes within 2%"). So: at
    least CAMERA_SETTLE_MIN_S since the first frame, the mean level moving
    less than CAMERA_SETTLE_MEAN against a frame CAMERA_SETTLE_SPAN_S older,
    and a clump (see _frame_exposure) under CAMERA_SETTLE_CLUMP. A stream
    older than CAMERA_SETTLE_MAX_S is settled by fiat - a scene changing in
    front of the camera is not a reason to withhold the picture.
    """
    now = time.monotonic() if now is None else now
    with stream["lock"]:
        frames = list(stream["frames"])
        first = stream["first_frame"]
    if not frames:
        return None
    t_new, newest = frames[-1]
    if now - stream["started"] >= CAMERA_SETTLE_MAX_S:
        return newest, t_new
    if first is None or now - first < CAMERA_SETTLE_MIN_S:
        return None
    older = [f for f in frames if t_new - f[0] >= CAMERA_SETTLE_SPAN_S]
    if not older:
        return None
    latest = _frame_exposure(newest)
    before = _frame_exposure(older[-1][1])
    if latest is None or before is None:
        return None
    if abs(latest[0] - before[0]) < CAMERA_SETTLE_MEAN and latest[1] < CAMERA_SETTLE_CLUMP:
        return newest, t_new
    return None


def _ensure_camera_stream(cfg: dict) -> tuple[dict | None, str]:
    """The running stream, started if need be. Caller holds _camera_lock.

    A stream that has died is reported and forgotten, so the next request
    starts afresh.
    """
    global _camera_stream
    if _camera_stream is not None and _camera_stream["process"].poll() is not None:
        error = _camera_stream_error(_camera_stream)
        _stop_camera_stream("exited")
        return None, error
    if _camera_stream is None:
        device = cfg.get("camera_device") or _DEFAULT_CONFIG["camera_device"]
        # Controls are set on the open device and outlive the stream, but a
        # camera that was re-enumerated meanwhile has forgotten them.
        _apply_camera_controls(device, cfg.get("camera_controls") or {})
        width, height = _camera_resolution(cfg)
        error = _start_camera_stream(width, height, str(cfg.get("camera_pipewire_target") or ""), device)
        if error:
            return None, error
    return _camera_stream, ""


def _live_camera_frame(cfg: dict) -> tuple[bytes | None, float | None, str]:
    """A settled frame from the live stream, starting it if need be.

    Caller holds _camera_lock. Returns (jpeg, wall time, '') or (None, None,
    why). The first request after a cold start waits for the exposure to
    settle (up to CAMERA_SETTLE_MAX_S); every later one returns at once.
    """
    stream, error = _ensure_camera_stream(cfg)
    if stream is None:
        return None, None, error
    with stream["lock"]:
        stream["last_request"] = time.monotonic()
    deadline = time.monotonic() + CAMERA_CAPTURE_TIMEOUT
    while True:
        if stream["process"].poll() is not None:
            error = _camera_stream_error(stream)
            _stop_camera_stream("exited")
            return None, None, error
        found = _settled_frame(stream)
        if found:
            jpeg, t = found
            return jpeg, time.time() - (time.monotonic() - t), ""
        if time.monotonic() >= deadline:
            _stop_camera_stream("no frame within %ds" % CAMERA_CAPTURE_TIMEOUT)
            return None, None, f"PipeWire did not deliver a frame within {CAMERA_CAPTURE_TIMEOUT}s"
        time.sleep(0.05)


def _capture_via_v4l2(workdir: str, device: str, width: int,
                      height: int, frames: int) -> tuple[str | None, str]:
    """Capture straight off the V4L2 device with ffmpeg.

    The fallback for when there is no desktop session running and so no
    PipeWire to ask - the device is then free for the taking.
    """
    ffmpeg = os.path.join(os.path.dirname(sys.executable), "ffmpeg")
    if not (os.path.isfile(ffmpeg) and os.access(ffmpeg, os.X_OK)):
        ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None, "ffmpeg was not found"
    if not os.path.exists(device):
        return None, f"{device} does not exist"
    frame = os.path.join(workdir, "frame.jpg")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "v4l2", "-video_size", f"{width}x{height}", "-i", device,
        "-frames:v", str(frames), "-update", "1", "-q:v", "3",
        "-y", frame,
    ]
    try:
        result = subprocess.run(command, capture_output=True, env=_camera_env(),
                                timeout=CAMERA_CAPTURE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, f"{device} did not deliver a frame within {CAMERA_CAPTURE_TIMEOUT}s"
    if result.returncode != 0 or not os.path.isfile(frame):
        stderr = (result.stderr or b"").decode(errors="replace").strip()
        if "Device or resource busy" in stderr:
            return None, f"{device} is held by another application"
        return None, stderr.splitlines()[-1] if stderr else "no frame from ffmpeg"
    return frame, ""


@app.route('/api/camera/snapshot', methods=['GET'])
def api_camera_snapshot():
    """The newest frame from the safety camera, as JPEG.

    Served from the on-demand stream above, or - with no desktop session and
    so no PipeWire - from a one-shot capture off the V4L2 device.
    """
    cfg = load_config()
    if not _camera_lock.acquire(timeout=CAMERA_CAPTURE_TIMEOUT):
        return jsonify({'success': False,
                        'error': 'Another snapshot is still being captured'}), 409
    try:
        jpeg, when, live_error = _live_camera_frame(cfg)
        source, frames = "pipewire", 0
        if jpeg:
            captured_utc = datetime.fromtimestamp(when, timezone.utc)
        else:
            # Not a retry of the same thing: the two paths fail in opposite
            # circumstances, PipeWire when there is no session to ask and
            # V4L2 when there is one holding the device.
            device = cfg.get("camera_device") or _DEFAULT_CONFIG["camera_device"]
            width, height = _camera_resolution(cfg)
            _apply_camera_controls(device, cfg.get("camera_controls") or {})
            with tempfile.TemporaryDirectory(prefix="srt-camera-") as workdir:
                captured_utc = datetime.now(timezone.utc)
                frame, v4l2_error = _capture_via_v4l2(workdir, device, width,
                                                      height, CAMERA_FRAMES)
                if not frame:
                    log.warning("Camera capture failed: pipewire: %s; v4l2: %s",
                                live_error, v4l2_error)
                    return jsonify({
                        'success': False,
                        'error': (f'Could not capture a frame. Through PipeWire: '
                                  f'{live_error}. Directly from {device}: {v4l2_error}.'),
                    }), 503
                with open(frame, "rb") as f:
                    jpeg = f.read()
            source, frames = "v4l2", CAMERA_FRAMES
    finally:
        _camera_lock.release()

    return app.response_class(jpeg, mimetype="image/jpeg", headers={
        # The browser must never show a cached frame on a safety camera.
        "Cache-Control": "no-store, must-revalidate",
        "X-Capture-Time": captured_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "X-Capture-Source": source,
        # 0 means served from the live stream.
        "X-Capture-Frames": str(frames),
    })


@app.route('/api/camera/stream', methods=['GET'])
def api_camera_stream():
    """The safety camera as motion-JPEG, for an <img> tag.

    Every frame the camera produces, at its own rate (22 fps here), unless
    ?fps= asks for fewer - 12 Mbit/s per viewer at full rate is fine on the
    observatory LAN and a lot for an ssh tunnel. Frames a viewer cannot take
    in time are dropped, never queued, so the picture is always current. The
    response runs until the viewer disconnects or the stream stops; a viewer
    holds the stream open for as long as it is connected.
    """
    try:
        fps = float(request.args.get("fps", 0) or 0)
    except ValueError:
        fps = 0.0
    min_gap = 1.0 / fps if fps > 0 else 0.0
    cfg = load_config()
    if not _camera_lock.acquire(timeout=CAMERA_CAPTURE_TIMEOUT):
        return jsonify({'success': False, 'error': 'The camera is busy'}), 409
    try:
        stream, error = _ensure_camera_stream(cfg)
        if stream is None:
            return jsonify({'success': False, 'error': error}), 503
        q: queue.Queue = queue.Queue(maxsize=CAMERA_VIEWER_BACKLOG)
        with stream["lock"]:
            stream["viewers"].add(q)
            stream["last_request"] = time.monotonic()
    finally:
        _camera_lock.release()

    boundary = CAMERA_STREAM_MARKER.encode()

    def frames():
        last_sent = 0.0
        try:
            while True:
                try:
                    t, jpeg = q.get(timeout=CAMERA_CAPTURE_TIMEOUT)
                except queue.Empty:
                    return                      # the stream has stalled
                if jpeg is None:
                    return                      # the stream has stopped
                if t - last_sent < min_gap:
                    continue
                last_sent = t
                yield (b"--" + boundary + b"\r\nContent-Type: image/jpeg\r\n"
                       + b"Content-Length: %d\r\n\r\n" % len(jpeg) + jpeg + b"\r\n")
        finally:
            with stream["lock"]:
                stream["viewers"].discard(q)
                stream["last_request"] = time.monotonic()

    return app.response_class(frames(), mimetype=f"multipart/x-mixed-replace; boundary={CAMERA_STREAM_MARKER}",
                              headers={"Cache-Control": "no-store, must-revalidate"})


def _handle_sigterm(signum, frame):
    """Turn SIGTERM into SystemExit so main()'s cleanup runs.

    Without this, `systemctl stop` (or any kill) orphans the receiver
    subprocess, which keeps the B200 claimed and blocks every observation
    after a scheduler restart until the orphan is killed by hand.
    """
    raise SystemExit(0)


def main():
    global scheduler_running

    import argparse
    parser = argparse.ArgumentParser(description='H1 Receiver Web Scheduler')
    parser.add_argument('--port', type=int, default=5000, help='Port to run on')
    parser.add_argument('--host', default='127.0.0.1', help='Host to bind to')
    args = parser.parse_args()

    maybe_reexec_scheduler_under_receiver_python()

    # Check if gnuradio is available
    try:
        import gnuradio
        gr_status = "OK"
    except ImportError:
        gr_status = "NOT FOUND - run from radioconda environment!"

    print(f"\n{'='*50}")
    print("H1 Receiver Web Scheduler")
    print(f"{'='*50}")
    print(f"GNU Radio: {gr_status}")
    print(f"Python: {sys.executable}")
    if SRT_CONTROLLER_URL:
        print(f"SRT Controller: {SRT_CONTROLLER_URL}")
    else:
        print("SRT Controller: DISABLED (telescope control off)")
    # Sync observer location from controller
    sync_observer_from_controller()

    print(f"\nOpen your browser to: http://{args.host}:{args.port}")
    print("Scheduler is ACTIVE - observations will start automatically")
    print("\nPress Ctrl+C to stop\n")

    # Suppress Flask request logging
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)

    # Run cleanup on SIGTERM (systemd stop, plain kill), not just Ctrl+C.
    # Signal handlers run in the main thread, which is the one blocked in
    # app.run(), so the SystemExit unwinds through the finally below.
    signal.signal(signal.SIGTERM, _handle_sigterm)

    _reap_stale_camera_streams()
    _start_thunderbolt()

    # Start background scheduler thread
    sched_thread = threading.Thread(target=scheduler_thread, daemon=True)
    sched_thread.start()
    threading.Thread(target=prerender_latest_pulsar_plot, daemon=True).start()

    try:
        app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        scheduler_running = False
        if current_process or current_observation:
            stop_observation()
        stop_booted_receiver()
        with _camera_lock:
            _stop_camera_stream("shutdown")
        # An RF calibration in progress: cancel it and take its receiver
        # down too. Left alone it outlives the scheduler holding the B200,
        # and every run after the restart quietly fails to open the radio.
        rf_cancel.set()
        proc = rf_receiver_process
        if proc is not None and proc.poll() is None:
            log.warning("Shutting down with an RF calibration recording; terminating its receiver")
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == '__main__':
    main()
