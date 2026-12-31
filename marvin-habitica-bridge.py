#!/usr/bin/env python3
"""
marvin-habitica-bridge: mirror Amazing Marvin tasks into Habitica to-dos, and
complete them in Habitica when you check them off in Marvin.

One-way (Marvin -> Habitica). No third-party dependencies, Python 3.11+.
Runs on desktops and on headless servers (no display, no desktop session).

    marvin-habitica-bridge gui                # open the app (browser window / SSH tunnel)
    marvin-habitica-bridge setup              # enter API credentials (terminal)
    marvin-habitica-bridge check              # verify both logins
    marvin-habitica-bridge status             # last sync + today's Marvin call count
    marvin-habitica-bridge sync --dry-run     # show what it WOULD do
    marvin-habitica-bridge sync               # do it once
    marvin-habitica-bridge install-service    # run automatically (systemd user timer)
    marvin-habitica-bridge install-launcher   # add "Marvin to Habitica" to the app menu (desktops)

How it stays safe across several computers: every Habitica to-do it creates gets
an alias derived from the Marvin task ID (mv_<id>). Habitica refuses duplicate
aliases, so two hosts syncing the same account can't create duplicates.
"""

import argparse
import fcntl
import getpass
import json
import logging
import math
import os
import pwd
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP = "marvin-habitica-bridge"
VERSION = "1.5"
USER_AGENT = f"{APP}/{VERSION}"

def _xdg(var, default):
    """XDG base dir: an unset, empty or relative value is ignored, per the spec."""
    value = os.environ.get(var, "")
    return Path(value) if value and os.path.isabs(value) else default


CONFIG_HOME = _xdg("XDG_CONFIG_HOME", Path.home() / ".config")
STATE_HOME = _xdg("XDG_STATE_HOME", Path.home() / ".local" / "state")
DATA_HOME = _xdg("XDG_DATA_HOME", Path.home() / ".local" / "share")
CONFIG_PATH = CONFIG_HOME / APP / "config.toml"
STATE_DIR = STATE_HOME / APP
HANDLED_PATH = STATE_DIR / "handled.json"
STATUS_PATH = STATE_DIR / "last_sync.json"
CALLS_PATH = STATE_DIR / "calls.json"
LOCK_PATH = STATE_DIR / "sync.lock"
# When difficulty_update was first enabled. Only Habitica to-dos created after
# this moment are ever re-priced; older ones keep the difficulty they were born with.
DIFFICULTY_SINCE_PATH = STATE_DIR / "difficulty_since.json"
# Only the GUI creates these two; the timer/CLI sync path never touches them.
GUI_STATE_PATH = STATE_DIR / "gui.json"
GUI_LOG_PATH = STATE_DIR / "gui.log"

# Overridable only so the logic can be tested against fake servers.
MARVIN_BASE = os.environ.get("MARVIN_BASE_URL", "https://serv.amazingmarvin.com/api")
HABITICA_BASE = os.environ.get("HABITICA_BASE_URL", "https://habitica.com/api/v3")

ALIAS_PREFIX = "mv_"
MARVIN_READ_GAP = 3.2        # Marvin allows 1 read / 3 s
HANDLED_KEEP_DAYS = 14
GUI_PORT = 47821             # preferred; falls back to a random free port
GUI_IDLE_SECONDS = 15 * 60   # the app closes itself if its page isn't open
BUDGET_WARN_FRACTION = 0.8   # warn when projected Marvin calls pass this share of the budget
NOTIFY_RETRY_SECONDS = 300   # after a failed notification, don't try again for this long

DEFAULTS = {
    # Habitica's API guidelines ask background scripts to wait 30 s between calls.
    "habitica_delay_seconds": 30,
    # Only sync Marvin tasks carrying this label (empty = all of today's tasks).
    "label": "",
    # Map Marvin time estimates to Habitica difficulty (bigger task = bigger reward).
    "difficulty_from_estimate": True,
    # Raise the estimate-based difficulty one step for tasks Marvin marks as
    # dreaded (frog), weighing on you, high focus or high energy.
    "difficulty_from_attributes": True,
    # When a Marvin task is re-estimated, update the difficulty of its open
    # Habitica to-do too (both directions). Only to-dos created after this
    # option was first enabled are touched; older ones keep their difficulty.
    "difficulty_update": True,
    # Tasks already done in Marvin are still rewarded if finished within this window,
    # so a task checked off before the bridge ever saw it isn't lost.
    "catchup_hours": 24,
    # How many past days to search for completions of tasks no longer on today's list.
    "done_lookback_days": 2,
    # Marvin's documented limit is 1440 calls/day for the whole account. Only used to warn.
    "marvin_daily_budget": 1440,
    # "notify" is deliberately absent: its default depends on the host (default_options()).
}

# kind, then (min, max) for ints or max length for strings
OPTION_SPECS = {
    "habitica_delay_seconds": ("int", 0, 3600),
    "label": ("str", 100),
    "difficulty_from_estimate": ("bool",),
    "difficulty_from_attributes": ("bool",),
    "difficulty_update": ("bool",),
    "notify": ("bool",),
    "catchup_hours": ("int", 0, 720),
    "done_lookback_days": ("int", 0, 14),
    "marvin_daily_budget": ("int", 1, 1000000),
}
OPTION_LABELS = {
    "habitica_delay_seconds": "Pause between Habitica calls",
    "label": "Label filter",
    "difficulty_from_estimate": "Difficulty from time estimates",
    "difficulty_from_attributes": "Difficulty from task attributes",
    "difficulty_update": "Update difficulty when a task is re-estimated",
    "notify": "Desktop notifications",
    "catchup_hours": "Catch-up window",
    "done_lookback_days": "Look-back days",
    "marvin_daily_budget": "Marvin daily call budget",
}

log = logging.getLogger(APP)
log.setLevel(logging.INFO)


# --------------------------------------------------------------------------- HTTP

class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http_json(method, url, headers, body=None, retries=3, on_attempt=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = dict(headers)
    hdrs["User-Agent"] = USER_AGENT
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    for attempt in range(retries + 1):
        if on_attempt:
            on_attempt()  # every HTTP request counts, including retries
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            if e.code == 429 and attempt < retries:
                try:
                    wait = int(e.headers.get("Retry-After", "60"))
                except ValueError:
                    wait = 60
                log.warning("Rate limited, waiting %ss", wait)
                time.sleep(wait + 1)
                continue
            raise ApiError(e.code, text) from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
                continue
            raise ApiError(0, str(getattr(e, "reason", e))) from None


class Marvin:
    def __init__(self, token):
        self.headers = {"X-API-Token": token}
        self._last = None
        self.calls = 0  # HTTP requests made through this client

    def _count(self):
        self.calls += 1

    def _get(self, path):
        # A limited Marvin token can't read /todayItems; name the cause instead of
        # letting the 401 look like a Habitica problem further down.
        if not self.headers.get("X-API-Token"):
            raise ApiError(0, "Marvin API token is empty in config.toml")
        if self._last is not None:
            wait = MARVIN_READ_GAP - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
        try:
            return http_json("GET", MARVIN_BASE + path, self.headers, on_attempt=self._count)
        finally:
            self._last = time.monotonic()

    def today_items(self, day):
        return self._get(f"/todayItems?date={day}") or []

    def done_items(self, day):
        # Not in Marvin's published docs, but the app's own API clients rely on it.
        return self._get(f"/doneItems?date={day}") or []

    def labels(self):
        return self._get("/labels") or []


class Habitica:
    def __init__(self, user_id, token, delay, dry_run=False):
        self.headers = {
            "x-api-user": user_id,
            "x-api-key": token,
            "x-client": f"{user_id}-MarvinBridge",
        }
        self.delay = delay
        self.dry_run = dry_run
        self._last = None

    def _call(self, method, path, body=None):
        if self._last is not None:
            wait = self.delay - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
        try:
            res = http_json(method, HABITICA_BASE + path, self.headers, body)
        finally:
            self._last = time.monotonic()
        return res.get("data") if isinstance(res, dict) else res

    def user_profile(self):
        return self._call("GET", "/user?userFields=profile") or {}

    def open_todos(self):
        return self._call("GET", "/tasks/user?type=todos") or []

    def create_todo(self, alias, text, priority):
        if self.dry_run:
            return {}
        return self._call("POST", "/tasks/user", {
            "type": "todo",
            "text": text,
            "alias": alias,
            "priority": priority,
            "notes": "Synced from Amazing Marvin",
        })

    def update_priority(self, alias, priority):
        if self.dry_run:
            return {}
        return self._call("PUT", f"/tasks/{alias}", {"priority": priority})

    def complete(self, alias):
        if self.dry_run:
            return {}
        return self._call("POST", f"/tasks/{alias}/score/up")


# ------------------------------------------------------------------------ helpers

def alias_for(marvin_id):
    return ALIAS_PREFIX + re.sub(r"[^A-Za-z0-9_-]", "_", str(marvin_id))


def is_task(item):
    """todayItems can contain projects/categories too; only tasks get mirrored."""
    if not item.get("_id") or not item.get("title"):
        return False
    if item.get("type") in ("project", "category") or item.get("db") == "Categories":
        return False
    return True


DIFFICULTY_TIERS = (0.1, 1, 1.5, 2)  # trivial, easy, medium, hard

# Marvin's Size (T-shirt) strategy stores taskSize as 1-5: 1=XS, 2=S, 3=M,
# 4=L, 5=XL. 0, false or missing = no size. XS and XL can be disabled in the
# account, so any of 1-5 can appear. The encoding is fixed; the minute ranges
# shown in the app are configurable per account and are not read here.
# L and XL both land on hard: a size is a bucket, not a duration, and there is
# nothing above hard.
SIZE_TIER = {1: 0, 2: 1, 3: 2, 4: 3, 5: 3}


def size_base(item):
    """Base tier from Marvin's T-shirt size, or None when the task has none."""
    try:
        size = int(item.get("taskSize") or 0)
    except (TypeError, ValueError):
        return None
    return SIZE_TIER.get(size)


def attribute_hits(item):
    """Marvin attributes that make a task heavier than its length suggests.

    Field names verified against a working Marvin client that writes them:
      isFrogged     False/1/2/3/4  (any frog counts; the level does not matter)
      mentalWeight  False/2/4      (2 = weighing on me, 4 = crushing)
      focusLevel    False/1/2      (2 = high focus)
      energyAmount  False/1/2      (2 = high energy)
    """
    hits = []
    if item.get("isFrogged"):
        hits.append("frog")
    if item.get("mentalWeight"):
        hits.append("weight")
    if item.get("focusLevel") == 2:
        hits.append("high focus")
    if item.get("energyAmount") == 2:
        hits.append("high energy")
    return hits


def priority_for(item, cfg):
    """Habitica difficulty: 0.1 trivial, 1 easy, 1.5 medium, 2 hard.

    The time estimate sets a base tier; when there is none, Marvin's T-shirt
    size does (XS trivial, S easy, M medium, L and XL hard). Each attribute
    in attribute_hits() then raises it one step, never past hard.
    """
    if not cfg["difficulty_from_estimate"]:
        return 1
    minutes = (item.get("timeEstimate") or 0) / 60000  # Marvin stores milliseconds
    if minutes <= 0:
        base = size_base(item)
        if base is None:
            base = 1
    elif minutes < 5:
        base = 0
    elif minutes <= 30:
        base = 1
    elif minutes <= 90:
        base = 2
    else:
        base = 3
    if cfg.get("difficulty_from_attributes"):
        base += len(attribute_hits(item))
    return DIFFICULTY_TIERS[min(base, len(DIFFICULTY_TIERS) - 1)]


def recently_done(item, hours):
    ts = item.get("doneAt")
    if not isinstance(ts, (int, float)):
        return False
    if ts < 1e11:  # seconds, not milliseconds
        ts *= 1000
    return (time.time() * 1000 - ts) <= hours * 3600 * 1000


def ago_text(ts):
    s = max(0, int(time.time() - ts))
    if s < 60:
        return "just now"
    m = round(s / 60)
    if m < 60:
        return f"{m} min ago"
    h = round(m / 60)
    if h < 48:
        return f"{h} h ago"
    return f"{round(h / 24)} days ago"


def current_user():
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER") or str(os.getuid())


# ------------------------------------------- notifications (desktop-only, best effort)

_notify_retry_at = 0.0


def _session_bus_available():
    """Is there a user D-Bus socket a notifier could talk to?"""
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if addr.startswith("unix:path="):
        return os.path.exists(addr[len("unix:path="):].split(",")[0])
    if addr.startswith("unix:abstract="):
        return True
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.exists(os.path.join(runtime, "bus"))


def desktop_session_detected():
    """True only when a desktop notification could plausibly be shown: notify-send is
    installed, a user bus exists, and a graphical session is indicated."""
    if not shutil.which("notify-send") or not _session_bus_available():
        return False
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                or os.environ.get("XDG_SESSION_TYPE") in ("x11", "wayland", "mir"))


def default_options():
    """Defaults for this host. Notifications default to off unless a desktop session
    is detected, so a headless server never tries."""
    opts = dict(DEFAULTS)
    opts["notify"] = desktop_session_detected()
    return opts


def notify(title, body, cfg):
    """Best-effort desktop notification. Never raises, never prints, and can never change
    a sync's outcome. A missing or unreachable notifier is a debug-level event, and after
    one failure it is not retried for NOTIFY_RETRY_SECONDS."""
    global _notify_retry_at
    if not cfg.get("notify") or time.time() < _notify_retry_at:
        return
    try:
        exe = shutil.which("notify-send")
        if not exe or not _session_bus_available():
            log.debug("Notification skipped: no notify-send or no user session bus")
            _notify_retry_at = time.time() + NOTIFY_RETRY_SECONDS
            return
        # "--" so a task title starting with "-" can't be read as an option.
        r = subprocess.run([exe, "-a", "Marvin to Habitica", "--", title, body],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True, timeout=5, check=False)
        if r.returncode != 0:
            log.debug("Notification skipped: notify-send exited %s: %s",
                      r.returncode, (r.stderr or "").strip()[:200])
            _notify_retry_at = time.time() + NOTIFY_RETRY_SECONDS
    except Exception as e:  # includes timeouts; a notifier must never break a sync
        log.debug("Notification skipped: %r", e)
        _notify_retry_at = time.time() + NOTIFY_RETRY_SECONDS


# -------------------------------------- private files and directories (0700 / 0600)

def ensure_private_dir(path):
    """Create `path` and any missing parents with mode 0700 at creation time."""
    missing = []
    p = Path(path)
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    for d in reversed(missing):
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass


def private_app_dir(path):
    """ensure_private_dir, plus tighten a directory this app owns if an older version
    (or a permissive umask) left it group/world accessible."""
    ensure_private_dir(path)
    try:
        if os.stat(path).st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_private_text(path, text):
    """Atomic write. The file is created 0600 by mkstemp, so it never exists with wider
    permissions, and a stale temp file can't carry old permissions into place."""
    path = Path(path)
    private_app_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path, data):
    write_private_text(path, json.dumps(data))


def load_handled():
    try:
        data = json.loads(HANDLED_PATH.read_text())
    except (OSError, ValueError):
        return {}
    cutoff = time.time() - HANDLED_KEEP_DAYS * 86400
    return {k: v for k, v in data.items() if isinstance(v, (int, float)) and v >= cutoff}


def save_handled(handled):
    write_json_atomic(HANDLED_PATH, handled)


def load_difficulty_since():
    """Epoch seconds when difficulty_update was first enabled, or None if never."""
    try:
        d = json.loads(DIFFICULTY_SINCE_PATH.read_text())
    except (OSError, ValueError):
        return None
    v = d.get("since") if isinstance(d, dict) else None
    return float(v) if isinstance(v, (int, float)) else None


def ensure_difficulty_since():
    """Return the cutoff, writing it the first time difficulty_update is on.
    This is what keeps to-dos that already existed before the option from
    being re-priced: they were created before the cutoff."""
    since = load_difficulty_since()
    if since is None:
        since = time.time()
        write_json_atomic(DIFFICULTY_SINCE_PATH, {"since": since})
    return since


def created_epoch(task):
    """Habitica createdAt as epoch seconds, or None when unreadable."""
    raw = task.get("createdAt")
    if isinstance(raw, (int, float)):
        return float(raw) / 1000 if raw > 1e11 else float(raw)
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")) \
                .astimezone(timezone.utc).timestamp()
        except ValueError:
            return None
    return None


def save_status(result):
    keys = ("finished", "ok", "created", "completed", "updated", "error", "dry_run", "skipped", "marvin_calls")
    write_json_atomic(STATUS_PATH, {k: result.get(k) for k in keys})


def load_status():
    try:
        d = json.loads(STATUS_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


# ------------------------------------------------------------- Marvin call ledger

def load_calls():
    try:
        d = json.loads(CALLS_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def project_calls(state, now, interval_minutes):
    """Estimate today's total Marvin calls from this host. With a known timer interval it
    extrapolates (average calls per sync x syncs left before midnight); otherwise it can
    only report what has been used."""
    used = float(state.get("calls", 0))
    syncs = state.get("syncs", 0)
    if not interval_minutes or syncs < 1:
        return used
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
    remaining_min = max(0.0, (midnight - now).total_seconds() / 60)
    return used + (used / syncs) * (remaining_min / interval_minutes)


def quota_record(calls, budget, interval_minutes, now=None):
    """Add one real sync's Marvin call count to today's tally (state/calls.json).
    Returns (state, warning_or_None); warns at most once per day. Only ever warns: it
    never limits or skips anything. Counts only this host; the allowance is account-wide."""
    now = now or datetime.now()
    today = now.date().isoformat()
    st = load_calls()
    if st.get("date") != today:
        st = {"date": today, "calls": 0, "syncs": 0, "warned": False}
    st["calls"] = int(st.get("calls", 0)) + int(calls)
    st["syncs"] = int(st.get("syncs", 0)) + 1
    st["updated"] = now.timestamp()
    proj = project_calls(st, now, interval_minutes)
    warning = None
    if proj > BUDGET_WARN_FRACTION * budget and not st.get("warned"):
        st["warned"] = True
        warning = (f"Marvin call budget: this host has made {st['calls']} calls today "
                   f"(projected about {proj:.0f} by midnight), over "
                   f"{int(BUDGET_WARN_FRACTION * 100)}% of the {budget}/day budget. "
                   "Other devices on the same Marvin account share that allowance. "
                   "Syncing continues; lengthen the timer interval if this is unexpected.")
    write_json_atomic(CALLS_PATH, st)
    return st, warning


# ------------------------------------------------------------------------- config

class ConfigError(Exception):
    pass


def coerce_option(key, value):
    spec = OPTION_SPECS[key]
    name = OPTION_LABELS[key]
    if spec[0] == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"{name} must be on or off.")
    if spec[0] == "int":
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a whole number.")
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a whole number.") from None
        if not spec[1] <= n <= spec[2]:
            raise ValueError(f"{name} must be between {spec[1]} and {spec[2]}.")
        return n
    s = str(value or "").strip()
    if len(s) > spec[1]:
        raise ValueError(f"{name} is too long.")
    return s


def options_from_raw(raw):
    opts = default_options()
    for key, value in (raw.get("sync") or {}).items():
        if key in OPTION_SPECS:
            try:
                opts[key] = coerce_option(key, value)
            except ValueError:
                pass  # ignore bad hand-edited values, keep the default
    return opts


def options_or_defaults():
    try:
        return options_from_raw(read_raw())
    except (OSError, tomllib.TOMLDecodeError):
        return default_options()


def read_raw():
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)


def write_config(marvin_token, user_id, habitica_token, options):
    body = (
        "# Written by marvin-habitica-bridge. Safe to edit by hand.\n\n"
        "[marvin]\n"
        f"api_token = {toml_value(marvin_token)}\n\n"
        "[habitica]\n"
        f"user_id = {toml_value(user_id)}\n"
        f"api_token = {toml_value(habitica_token)}\n\n"
        "[sync]\n"
        + "".join(f"{k} = {toml_value(options[k])}\n" for k in OPTION_SPECS)
    )
    write_private_text(CONFIG_PATH, body)  # created 0600 atomically, in a 0700 directory


def build_config(raw):
    try:
        cfg = {
            "marvin_token": raw["marvin"]["api_token"],
            "habitica_user": raw["habitica"]["user_id"],
            "habitica_token": raw["habitica"]["api_token"],
        }
    except KeyError:
        raise ConfigError("Not set up yet: add your Marvin and Habitica credentials.") from None
    if not all(cfg.values()):
        raise ConfigError("Marvin token, Habitica user ID and Habitica token are all required.")
    cfg.update(options_from_raw(raw))
    return cfg


def load_config():
    try:
        return build_config(read_raw())
    except ConfigError as e:
        sys.exit(f"{e}\nRun: {APP} setup   (or: {APP} gui)")
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"Config file {CONFIG_PATH} is invalid: {e}")


def check_token_text(label, value):
    if re.search(r"\s", value):
        raise ValueError(f"{label} can't contain spaces or line breaks.")
    return value


# --------------------------------------------------------------------------- sync

def sync(cfg, dry_run=False, marvin=None):
    marvin = marvin or Marvin(cfg["marvin_token"])
    hab = Habitica(cfg["habitica_user"], cfg["habitica_token"],
                   cfg["habitica_delay_seconds"], dry_run)
    handled = load_handled()
    today = datetime.now().date()
    tag = "[dry-run] " if dry_run else ""
    log.info("%sSyncing...", tag)

    label_id = None
    if cfg["label"]:
        wanted = cfg["label"].strip().lower()
        for lab in marvin.labels():
            if str(lab.get("title", "")).strip().lower() == wanted:
                label_id = lab["_id"]
        if not label_id:
            msg = f"Label {cfg['label']!r} not found in Marvin"
            log.error(msg)
            return {"ok": False, "error": msg, "created": 0, "completed": 0, "updated": 0}

    def keep(item):
        return is_task(item) and (not label_id or label_id in (item.get("labelIds") or []))

    # What Marvin knows about today: scheduled tasks plus anything completed today.
    items = {}
    for it in marvin.today_items(today.isoformat()):
        if keep(it):
            items[it["_id"]] = it
    for it in marvin.done_items(today.isoformat()):
        if keep(it):
            it["done"] = True
            items[it["_id"]] = it
    by_alias = {alias_for(i): it for i, it in items.items()}

    open_todos = {}
    for t in hab.open_todos():
        alias = t.get("alias") or ""
        if alias.startswith(ALIAS_PREFIX):
            open_todos[alias] = t
    log.info("%sMarvin: %d tasks today. Habitica: %d open mirrored to-dos.",
             tag, len(items), len(open_todos))

    created = completed = updated = 0
    difficulty_since = None
    if cfg.get("difficulty_update") and cfg.get("difficulty_from_estimate"):
        difficulty_since = ensure_difficulty_since() if not dry_run else load_difficulty_since()
        if difficulty_since is None and dry_run:
            # dry run must not create state; pretend the option just turned on
            log.info("%sDifficulty update: no cutoff recorded yet — the first real sync "
                     "sets it and existing to-dos will be left alone.", tag)
            difficulty_since = time.time()

    def reward(alias, title):
        nonlocal completed
        res = hab.complete(alias) or {}
        completed += 1
        handled[alias] = time.time()
        extra = ""
        if res.get("lvl") is not None:
            extra = f"level {res['lvl']}, {res.get('gp', 0):.0f} gold, {res.get('exp', 0):.0f} xp"
            notify(f"Completed: {title}", extra, cfg)
        log.info("%scompleted in Habitica: %s %s", tag, title, f"({extra})" if extra else "")

    try:
        # 1) Mirror tasks Habitica doesn't have yet.
        for alias, it in by_alias.items():
            if alias in open_todos or alias in handled:
                continue
            done = bool(it.get("done"))
            if done and not recently_done(it, cfg["catchup_hours"]):
                continue
            title = it["title"]
            log.info("%screating in Habitica: %s", tag, title)
            try:
                hab.create_todo(alias, title, priority_for(it, cfg))
                created += 1
            except ApiError as e:
                if e.status == 400 and "alias" in e.body.lower():
                    handled[alias] = time.time()  # already exists (other host, or done)
                    continue
                raise
            if done:
                reward(alias, title)
            else:
                handled.pop(alias, None)

        # 1.5) Re-price open mirrored to-dos whose Marvin task was re-estimated.
        # Both directions. Only to-dos created after difficulty_update was turned
        # on are touched; older ones keep the difficulty they were created with.
        if difficulty_since is not None:
            for alias, t in open_todos.items():
                it = by_alias.get(alias)
                if it is None or it.get("done"):
                    continue
                born = created_epoch(t)
                if born is None or born < difficulty_since:
                    continue
                want = priority_for(it, cfg)
                have = t.get("priority")
                try:
                    same = have is not None and abs(float(have) - float(want)) < 1e-9
                except (TypeError, ValueError):
                    same = False
                if same:
                    continue
                log.info("%supdating difficulty in Habitica: %s %s -> %s",
                         tag, it.get("title", alias), have, want)
                hab.update_priority(alias, want)
                updated += 1

        # 2) Complete open mirrored to-dos whose Marvin task is now done.
        to_complete = [a for a in open_todos if a in by_alias and by_alias[a].get("done")]

        # 3) Mirrored to-dos no longer on today's list: look for them in recent days.
        unresolved = [a for a in open_todos if a not in by_alias]
        for back in range(1, int(cfg["done_lookback_days"]) + 1):
            if not unresolved:
                break
            day = (today - timedelta(days=back)).isoformat()
            found = {alias_for(i["_id"]) for i in marvin.done_items(day) if i.get("_id")}
            to_complete += [a for a in unresolved if a in found]
            unresolved = [a for a in unresolved if a not in found]

        for alias in to_complete:
            reward(alias, open_todos[alias].get("text", alias))
    finally:
        if not dry_run:
            save_handled(handled)

    log.info("%sDone: %d created, %d completed, %d difficulty updates", tag, created, completed, updated)
    return {"ok": True, "created": created, "completed": completed, "updated": updated}


class LineCapture(logging.Handler):
    """Collects log lines into a list (the GUI reads it while a sync is running)."""

    def __init__(self, sink):
        super().__init__()
        self.sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.sink.append(self.format(record))


def run_sync_locked(cfg, dry_run=False, sink=None):
    """One sync, guarded by a cross-process lock so the timer, the app and the
    terminal never run at the same time. Real runs record their outcome and their
    Marvin call count; dry runs write nothing to state."""
    private_app_dir(STATE_DIR)
    lock = os.fdopen(os.open(LOCK_PATH, os.O_WRONLY | os.O_CREAT, 0o600), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        msg = "Another sync is already running; skipping."
        log.info(msg)
        if sink is not None:
            sink.append(msg)
        return {"ok": True, "skipped": True, "created": 0, "completed": 0, "updated": 0}
    lines = sink if sink is not None else []
    handler = LineCapture(lines)
    log.addHandler(handler)
    marvin = Marvin(cfg["marvin_token"])
    try:
        try:
            result = sync(cfg, dry_run, marvin=marvin)
        except ApiError as e:
            log.error("Sync failed: %s", e)
            result = {"ok": False, "error": str(e), "created": 0, "completed": 0, "updated": 0}
        except Exception as e:  # keep the app/timer alive whatever happens
            log.error("Sync crashed: %r", e)
            result = {"ok": False, "error": repr(e), "created": 0, "completed": 0, "updated": 0}
        result["marvin_calls"] = marvin.calls
        if not dry_run:
            try:
                _, warning = quota_record(marvin.calls, int(cfg.get("marvin_daily_budget", 1440)),
                                          timer_interval_minutes())
                if warning:
                    log.warning(warning)
            except Exception as e:  # bookkeeping must never fail a sync
                log.debug("Could not record the Marvin call count: %r", e)
    finally:
        log.removeHandler(handler)
        lock.close()
    result["dry_run"] = dry_run
    result["finished"] = time.time()
    if not dry_run:
        save_status(result)
    return result


def run_checks(cfg):
    out = {}
    try:
        items = Marvin(cfg["marvin_token"]).today_items(datetime.now().date().isoformat())
        n = len([i for i in items if is_task(i)])
        out["marvin"] = (True, f"{n} tasks on today's list")
    except ApiError as e:
        out["marvin"] = (False, str(e))
    try:
        profile = Habitica(cfg["habitica_user"], cfg["habitica_token"], 0).user_profile()
        name = (profile.get("profile") or {}).get("name", "?")
        out["habitica"] = (True, f"logged in as {name}")
    except ApiError as e:
        out["habitica"] = (False, str(e))
    return out


# ------------------------------------------------------- systemd timer + launcher

def systemd_dir():
    return CONFIG_HOME / "systemd" / "user"


def script_path():
    return Path(__file__).resolve()


def _exec_quote(s):
    """Quote one argument for a systemd ExecStart= line."""
    return '"' + (s.replace("\\", "\\\\").replace('"', '\\"')
                  .replace("%", "%%").replace("$", "$$")) + '"'


def service_unit_text():
    # No dependency on graphical-session.target, and DISPLAY-type variables are removed so
    # a headless user manager can't hand the sync an X/Wayland display that doesn't exist.
    return (
        "[Unit]\n"
        "Description=Sync Amazing Marvin tasks to Habitica\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={_exec_quote(sys.executable)} {_exec_quote(str(script_path()))} sync\n"
        "TimeoutStartSec=30min\n"
        "UnsetEnvironment=DISPLAY WAYLAND_DISPLAY XAUTHORITY\n"
    )


def timer_unit_text(interval):
    return (
        "[Unit]\n"
        "Description=Run the Marvin-Habitica sync periodically\n\n"
        "# Keeps running after you log out only if linger is enabled for your user:\n"
        "#   sudo loginctl enable-linger <user>\n"
        "[Timer]\n"
        "OnActiveSec=1min\n"
        f"OnUnitInactiveSec={interval}min\n"
        "AccuracySec=30s\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def install_timer(interval):
    if not 1 <= interval <= 1440:
        raise ValueError("Interval must be between 1 and 1440 minutes.")
    d = systemd_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{APP}.service").write_text(service_unit_text())
    (d / f"{APP}.timer").write_text(timer_unit_text(interval))
    for args in (["daemon-reload"], ["enable", f"{APP}.timer"], ["restart", f"{APP}.timer"]):
        subprocess.run(["systemctl", "--user", *args], check=True,
                       capture_output=True, text=True, timeout=30)


def remove_timer():
    subprocess.run(["systemctl", "--user", "disable", "--now", f"{APP}.timer"],
                   check=False, capture_output=True, timeout=30)
    for suffix in ("service", "timer"):
        (systemd_dir() / f"{APP}.{suffix}").unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"],
                   check=False, capture_output=True, timeout=30)


def timer_interval_minutes():
    """Interval of the installed timer, or None if it isn't installed."""
    try:
        m = re.search(r"OnUnitInactiveSec=(\d+)min",
                      (systemd_dir() / f"{APP}.timer").read_text())
        return int(m.group(1)) if m else None
    except OSError:
        return None


def timer_status():
    def sc(*args):
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip(), r.stderr
    try:
        active, err = sc("is-active", f"{APP}.timer")
        enabled, _ = sc("is-enabled", f"{APP}.timer")
    except (OSError, subprocess.SubprocessError):
        return {"available": False, "active": False, "interval": None}
    if "Failed to connect" in err or "No medium found" in err:
        return {"available": False, "active": False, "interval": None}
    return {"available": True, "active": active == "active" and enabled == "enabled",
            "interval": timer_interval_minutes()}


def systemctl_error_text(e):
    detail = (getattr(e, "stderr", "") or "").strip() or str(e)
    if "Failed to connect" in detail or "No medium found" in detail:
        detail += ("\nsystemctl --user can't reach your user service manager. Log in over SSH "
                   "directly (not via su or sudo -u), or run: "
                   "export XDG_RUNTIME_DIR=/run/user/$(id -u)")
    return detail


def linger_enabled():
    """True / False, or None if it can't be determined (e.g. logind unreachable)."""
    user = current_user()
    if Path("/var/lib/systemd/linger", user).exists():
        return True
    try:
        r = subprocess.run(["loginctl", "show-user", user, "--property=Linger"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if "Linger=yes" in r.stdout:
        return True
    if "Linger=no" in r.stdout:
        return False
    # An error. A user with no session and no linger is reported as "not logged in or lingering".
    return False if "not logged in or lingering" in (r.stderr or "") else None


def linger_notice():
    """Text to show when the timer wouldn't survive logout; None when linger is on."""
    state = linger_enabled()
    if state is True:
        return None
    prefix = "Linger is off" if state is False else "Could not tell whether linger is on"
    return (f"{prefix}, so the timer stops when you log out. "
            f"To keep it running, run: sudo loginctl enable-linger {current_user()}")


def interval_warnings(interval, opts):
    """Warn (never block) when a timer interval would push Marvin read calls past
    BUDGET_WARN_FRACTION of the configured daily budget."""
    if not 1 <= interval <= 1440:
        return []
    budget = opts["marvin_daily_budget"]
    limit = BUDGET_WARN_FRACTION * budget
    base = 2 + (1 if opts["label"] else 0)   # todayItems + today's doneItems (+ labels)
    worst = base + int(opts["done_lookback_days"])  # + look-back reads when to-dos left today's list
    syncs = 1440 / interval
    pct = int(BUDGET_WARN_FRACTION * 100)
    tail = " Other devices on the same Marvin account share that allowance."
    if syncs * base > limit:
        need = math.ceil(1440 * base / limit)
        return [f"Every {interval} min is about {syncs * base:.0f} Marvin calls a day at the minimum "
                f"of {base} per sync, over {pct}% of your {budget}/day budget. "
                f"An interval of {need} min or more stays under it.{tail}"]
    if syncs * worst > limit:
        need = math.ceil(1440 * worst / limit)
        return [f"Every {interval} min is fine normally (about {syncs * base:.0f} calls a day), but "
                f"when mirrored to-dos have left today's list a sync can use up to {worst} calls, "
                f"about {syncs * worst:.0f} a day, over {pct}% of your {budget}/day budget. "
                f"An interval of {need} min or more stays under it even then.{tail}"]
    return []


def install_launcher():
    d = DATA_HOME / "applications"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{APP}.desktop"
    path.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Marvin to Habitica\n"
        "Comment=Sync Amazing Marvin tasks to Habitica\n"
        f'Exec="{sys.executable}" "{script_path()}" gui\n'
        "Icon=emblem-synchronizing\n"
        "Terminal=false\n"
        "Categories=Utility;\n"
    )
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------------------- GUI

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Marvin to Habitica</title>
<style>
:root{--bg:#f4f3f8;--card:#fff;--text:#1f1b2e;--muted:#6b6880;--line:#e3e1ec;--accent:#6133b4;
--accent-hover:#52299b;--ok:#1f8a4c;--bad:#c0392b;--code:#f0eef7;--input:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#17151f;--card:#201d2b;--text:#ece9f6;--muted:#9a96b0;
--line:#33304a;--accent:#8b63e0;--accent-hover:#9d7aea;--ok:#4cc27f;--bad:#ef6a5b;--code:#14121b;--input:#17151f}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif}
main{max-width:760px;margin:0 auto;padding:28px 18px 60px}
header{display:flex;align-items:center;justify-content:space-between;margin-bottom:18px}
h1{font-size:22px;margin:0}
.sub{color:var(--muted);margin:2px 0 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:16px}
h2{font-size:16px;margin:0 0 12px}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:18px 0 8px}
button{font:inherit;border-radius:9px;border:1px solid var(--line);background:var(--card);color:var(--text);padding:8px 14px;cursor:pointer}
button:hover:not(:disabled){border-color:var(--accent)}
button:disabled{opacity:.5;cursor:default}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
button.primary:hover:not(:disabled){background:var(--accent-hover)}
button.ghost{border-color:transparent;color:var(--muted)}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
label.field{display:block;margin:10px 0}
label.field span{display:block;font-weight:600;margin-bottom:3px}
.hint{color:var(--muted);font-size:13px;font-weight:400}
input[type=text],input[type=password],input[type=number]{width:100%;font:inherit;padding:8px 10px;border-radius:9px;
border:1px solid var(--line);background:var(--input);color:var(--text)}
input[type=number]{max-width:140px}
.check{display:flex;gap:8px;align-items:flex-start;margin:8px 0}
.check input{margin-top:5px}
pre{background:var(--code);border-radius:10px;padding:12px;margin:12px 0 0;min-height:70px;max-height:260px;overflow:auto;
font:13px/1.45 ui-monospace,"Cascadia Mono","DejaVu Sans Mono",monospace;white-space:pre-wrap;word-break:break-word}
.msg{margin:8px 0 0;white-space:pre-line;color:var(--muted)}
.msg.ok{color:var(--ok)}.msg.bad{color:var(--bad)}
.notice{background:var(--code);border-radius:10px;padding:10px 12px;margin:0 0 12px}
footer{color:var(--muted);font-size:12.5px;text-align:center;margin-top:24px}
[hidden]{display:none!important}
</style>
</head>
<body>
<main>
<header>
  <div>
    <h1>Marvin &rarr; Habitica</h1>
    <p class="sub">Check a task off in Marvin, get the reward in Habitica.</p>
  </div>
  <button class="ghost" id="quit" title="Close the app">Quit</button>
</header>

<section class="card">
  <h2>Sync</h2>
  <div id="notice" class="notice" hidden>Add your credentials under Settings below to get started.</div>
  <div class="row">
    <button class="primary" id="syncBtn">Sync now</button>
    <label class="check" style="margin:0"><input type="checkbox" id="dry"><span>Preview only (changes nothing)</span></label>
  </div>
  <p class="msg" id="lastSync"></p>
  <p class="msg" id="syncMsg"></p>
  <pre id="log"></pre>
</section>

<section class="card">
  <h2>Automatic syncing</h2>
  <p class="msg" id="timerStatus" style="margin-top:0"></p>
  <div class="row" style="margin-top:10px">
    <label>Every <input type="number" id="interval" min="1" max="1440" value="10"> minutes</label>
    <button id="timerOn">Turn on</button>
    <button id="timerOff" hidden>Turn off</button>
  </div>
  <p class="hint" style="margin:8px 0 0">Runs in the background while you are logged in, even with this window closed.
  Each sync uses a few of Marvin's 1,440 daily calls, and both laptops share that allowance.</p>
  <p class="msg" id="timerMsg"></p>
</section>

<section class="card">
  <h2>Settings</h2>
  <h3 style="margin-top:0">Accounts</h3>
  <label class="field"><span>Marvin API token <small class="hint">(Marvin &rarr; Settings &rarr; API)</small></span>
    <input type="password" id="marvin_token" autocomplete="off"></label>
  <label class="field"><span>Habitica user ID <small class="hint">(Habitica &rarr; Settings &rarr; Site Data &rarr; API)</small></span>
    <input type="text" id="habitica_user" autocomplete="off"></label>
  <label class="field"><span>Habitica API token</span>
    <input type="password" id="habitica_token" autocomplete="off"></label>

  <h3>Behavior</h3>
  <label class="field"><span>Pause between Habitica calls (seconds)</span>
    <input type="number" id="opt_habitica_delay_seconds" min="0" max="3600">
    <span class="hint">Habitica's guidelines ask background scripts to wait 30 seconds. Lower is faster, but it is their request, so it is your call.</span></label>
  <label class="field"><span>Only sync Marvin tasks with this label</span>
    <input type="text" id="opt_label" placeholder="Leave empty to sync all of today's tasks"></label>
  <label class="field"><span>Catch-up window (hours)</span>
    <input type="number" id="opt_catchup_hours" min="0" max="720">
    <span class="hint">Tasks you finished in Marvin before the bridge saw them still get rewarded if finished within this window.</span></label>
  <label class="field"><span>Look-back (days)</span>
    <input type="number" id="opt_done_lookback_days" min="0" max="14">
    <span class="hint">How far back to look for completions of tasks that have left today's list.</span></label>
  <label class="field"><span>Marvin daily call budget</span>
    <input type="number" id="opt_marvin_daily_budget" min="1" max="1000000">
    <span class="hint">Marvin's documented limit is 1,440 calls a day for the whole account. A warning is logged when this computer is on pace to pass 80% of this number. It never stops a sync.</span></label>
  <label class="check"><input type="checkbox" id="opt_difficulty_from_estimate"><span>Set Habitica difficulty from Marvin time estimates
    <span class="hint">(under 5 min trivial, up to 30 easy, up to 90 medium, longer hard; tasks with no estimate use their T-shirt size &mdash; XS trivial, S easy, M medium, L and XL hard)</span></span></label>
  <label class="check"><input type="checkbox" id="opt_difficulty_from_attributes"><span>Raise difficulty one step for heavy task attributes
    <span class="hint">(frog, weighing on me, high focus, high energy &mdash; one step each, never past hard)</span></span></label>
  <label class="check"><input type="checkbox" id="opt_difficulty_update"><span>Update Habitica difficulty when a Marvin task is re-estimated
    <span class="hint">(both directions; only to-dos created after this was turned on &mdash; older ones keep their difficulty)</span></span></label>
  <label class="check"><input type="checkbox" id="opt_notify"><span>Desktop notification when a task is completed
    <span class="hint">(needs a desktop session; skipped silently on headless hosts)</span></span></label>

  <div class="row" style="margin-top:14px">
    <button class="primary" id="save">Save</button>
    <button id="test">Test connection</button>
  </div>
  <p class="msg" id="saveMsg"></p>
  <p class="msg" id="checkMsg"></p>
</section>

<footer>Runs only on this computer. This page closes itself after 15 minutes without being open.</footer>
</main>

<script>
const T = "__TOKEN__";
const $ = id => document.getElementById(id);
const OPTS = ["habitica_delay_seconds","label","catchup_hours","done_lookback_days","difficulty_from_estimate","difficulty_from_attributes","difficulty_update","notify","marvin_daily_budget"];
let configured = false, running = false;

async function api(path, method, body) {
  const r = await fetch(path, {method: method || "GET",
    headers: {"X-Token": T, "Content-Type": "application/json"},
    body: body ? JSON.stringify(body) : undefined});
  let j = {};
  try { j = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(j.error || ("Request failed (" + r.status + ")"));
  return j;
}
function say(el, text, kind) { if (!el) return; el.textContent = text; el.className = "msg " + (kind || ""); }
function ago(ts) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return "just now";
  const m = Math.round(s / 60); if (m < 60) return m + " min ago";
  const h = Math.round(m / 60); if (h < 48) return h + " h ago";
  return Math.round(h / 24) + " days ago";
}
function renderControls() {
  $("syncBtn").disabled = running || !configured;
  $("syncBtn").textContent = running ? "Syncing..." : "Sync now";
  $("notice").hidden = configured;
}
function renderTimer(t) {
  const el = $("timerStatus");
  const usable = t.available;
  $("timerOn").disabled = !usable || !configured;
  if (!usable) { say(el, "Automatic syncing needs systemd, which was not found here.", "bad"); $("timerOff").hidden = true; return; }
  if (t.active) {
    say(el, "On: syncing every " + (t.interval || "?") + " minutes while you are logged in.", "ok");
    $("timerOff").hidden = false; $("timerOn").textContent = "Update interval";
    if (t.interval) $("interval").value = t.interval;
  } else {
    say(el, "Off."); $("timerOff").hidden = true; $("timerOn").textContent = "Turn on";
  }
}
async function loadState() {
  const s = await api("/api/state");
  configured = s.config.marvin_saved && s.config.habitica_saved && !!s.config.habitica_user;
  $("habitica_user").value = s.config.habitica_user || "";
  $("marvin_token").placeholder = s.config.marvin_saved ? "Saved (leave blank to keep)" : "Paste your Marvin API token";
  $("habitica_token").placeholder = s.config.habitica_saved ? "Saved (leave blank to keep)" : "Paste your Habitica API token";
  for (const k of OPTS) {
    const el = $("opt_" + k);
    if (el.type === "checkbox") el.checked = !!s.options[k]; else el.value = s.options[k];
  }
  renderTimer(s.timer); renderControls();
}
async function poll() {
  try {
    const p = await api("/api/progress");
    const wasRunning = running; running = p.running;
    const log = $("log");
    const text = p.lines.length ? p.lines.join("\n") : (p.running ? "Starting..." : "Nothing run in this window yet.");
    if (log.textContent !== text) { log.textContent = text; log.scrollTop = log.scrollHeight; }
    const l = p.last || {};
    if (l.finished) {
      say($("lastSync"), "Last sync: " + ago(l.finished) + ". " +
        (l.ok ? l.created + " created, " + l.completed + " completed" +
          (l.updated ? ", " + l.updated + " difficulty updated." : ".") : "It failed: " + (l.error || "unknown error")),
        l.ok ? "" : "bad");
    } else { say($("lastSync"), "No sync has run yet."); }
    if (p.running) say($("syncMsg"), (p.dry_run ? "Preview running. " : "Sync running. ") + "It pauses between Habitica calls, so this can take a minute.");
    else if (wasRunning && p.result) {
      const r = p.result;
      say($("syncMsg"), r.ok ? (r.dry_run ? "Preview finished. Nothing was changed." : "Sync finished.") : "Sync failed: " + (r.error || "unknown error"), r.ok ? "ok" : "bad");
    }
    renderControls();
  } catch (e) {
    say($("syncMsg"), "Lost connection to the app. It may have closed; reopen it from your app menu.", "bad");
  }
}
async function testConn() {
  say($("checkMsg"), "Testing...");
  try {
    const r = await api("/api/check", "POST", {});
    const line = (n, x) => n + ": " + (x.ok ? "OK, " : "failed, ") + x.message;
    say($("checkMsg"), line("Marvin", r.marvin) + "\n" + line("Habitica", r.habitica), r.marvin.ok && r.habitica.ok ? "ok" : "bad");
  } catch (e) { say($("checkMsg"), e.message, "bad"); }
}

$("syncBtn").onclick = async () => {
  try { await api("/api/sync", "POST", {dry_run: $("dry").checked}); say($("syncMsg"), "Starting..."); running = true; renderControls(); poll(); }
  catch (e) { say($("syncMsg"), e.message, "bad"); }
};
$("save").onclick = async () => {
  const body = {habitica_user: $("habitica_user").value, options: {}};
  if ($("marvin_token").value.trim()) body.marvin_token = $("marvin_token").value;
  if ($("habitica_token").value.trim()) body.habitica_token = $("habitica_token").value;
  for (const k of OPTS) { const el = $("opt_" + k); body.options[k] = el.type === "checkbox" ? el.checked : el.value; }
  try {
    await api("/api/settings", "POST", body);
    $("marvin_token").value = ""; $("habitica_token").value = "";
    say($("saveMsg"), "Saved.", "ok");
    await loadState();
    if (configured) await testConn();
  } catch (e) { say($("saveMsg"), e.message, "bad"); }
};
$("test").onclick = testConn;
$("timerOn").onclick = async () => {
  try { const t = await api("/api/timer", "POST", {action: "enable", interval: $("interval").value}); renderTimer(t);
    const w = t.warnings || [];
    say($("timerMsg"), w.length ? "Saved.\n" + w.join("\n") : "Saved. First sync in about a minute.", w.length ? "bad" : "ok"); }
  catch (e) { say($("timerMsg"), e.message, "bad"); }
};
$("timerOff").onclick = async () => {
  try { const t = await api("/api/timer", "POST", {action: "disable"}); renderTimer(t); say($("timerMsg"), "Turned off.", "ok"); }
  catch (e) { say($("timerMsg"), e.message, "bad"); }
};
$("quit").onclick = async () => {
  clearInterval(pollTimer);
  try { await api("/api/quit", "POST", {}); } catch (e) {}
  document.body.textContent = "Closed. You can close this tab.";
  document.body.style.padding = "40px";
};

loadState().then(poll).catch(e => say($("syncMsg"), e.message, "bad"));
const pollTimer = setInterval(poll, 1500);
</script>
</body>
</html>
"""

CSP = ("default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
       "script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class GuiApp:
    def __init__(self):
        self.token = secrets.token_urlsafe(16)
        self.lock = threading.Lock()
        self.running = False
        self.dry = False
        self.lines = []
        self.result = None
        self.last_seen = time.time()
        self.httpd = None
        self.port = None

    def touch(self):
        self.last_seen = time.time()

    def state(self):
        raw = read_raw()
        return {
            "version": VERSION,
            "config": {
                "marvin_saved": bool((raw.get("marvin") or {}).get("api_token")),
                "habitica_user": (raw.get("habitica") or {}).get("user_id", ""),
                "habitica_saved": bool((raw.get("habitica") or {}).get("api_token")),
            },
            "options": options_from_raw(raw),
            "timer": timer_status(),
        }

    def progress(self):
        with self.lock:
            return {"running": self.running, "dry_run": self.dry,
                    "lines": list(self.lines), "result": self.result, "last": load_status()}

    def save_settings(self, body):
        raw = read_raw()
        marvin = raw.get("marvin") or {}
        hab = raw.get("habitica") or {}
        m_tok = check_token_text("Marvin token", str(body.get("marvin_token") or "").strip()) \
            or marvin.get("api_token", "")
        h_user = check_token_text("Habitica user ID", str(body["habitica_user"]).strip()) \
            if "habitica_user" in body else hab.get("user_id", "")
        h_tok = check_token_text("Habitica token", str(body.get("habitica_token") or "").strip()) \
            or hab.get("api_token", "")
        options = options_from_raw(raw)
        for key, value in (body.get("options") or {}).items():
            if key in OPTION_SPECS:
                options[key] = coerce_option(key, value)
        write_config(m_tok, h_user, h_tok, options)

    def check(self):
        try:
            cfg = build_config(read_raw())
        except ConfigError as e:
            raise ValueError(str(e)) from None
        res = run_checks(cfg)
        return {k: {"ok": ok, "message": msg} for k, (ok, msg) in res.items()}

    def start_sync(self, dry_run):
        try:
            cfg = build_config(read_raw())
        except ConfigError as e:
            raise ValueError(str(e)) from None
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.dry = dry_run
            self.lines = []
            self.result = None
            sink = self.lines

        def work():
            try:
                result = run_sync_locked(cfg, dry_run, sink)
            except Exception as e:
                result = {"ok": False, "error": repr(e)}
            with self.lock:
                self.result = {k: result.get(k) for k in
                               ("ok", "created", "completed", "updated", "error", "dry_run", "skipped")}
                self.running = False

        threading.Thread(target=work, daemon=True).start()
        return True

    def set_timer(self, body):
        warnings = []
        try:
            if body.get("action") == "enable":
                try:
                    interval = int(body.get("interval"))
                except (TypeError, ValueError):
                    raise ValueError("Interval must be a whole number of minutes.") from None
                warnings = interval_warnings(interval, options_or_defaults())
                install_timer(interval)
                notice = linger_notice()
                if notice:
                    warnings.append(notice)
            elif body.get("action") == "disable":
                remove_timer()
            else:
                raise ValueError("Unknown action.")
        except FileNotFoundError:
            raise ValueError("systemd was not found on this system.") from None
        except subprocess.CalledProcessError as e:
            raise ValueError(f"systemctl failed: {systemctl_error_text(e)}") from None
        return {**timer_status(), "warnings": warnings}

    def shutdown_soon(self):
        if self.httpd:
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MarvinBridge"

        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.wfile.write(raw)

        def _host_ok(self):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return host in ("127.0.0.1", "localhost")

        def _token_ok(self, supplied):
            return secrets.compare_digest(supplied.encode(), app.token.encode())

        def do_GET(self):
            u = urlparse(self.path)
            if not self._host_ok():
                return self._send(403, {"error": "forbidden"})
            if u.path == "/ping":
                return self._send(200, {"app": APP})
            if u.path == "/":
                if not self._token_ok(parse_qs(u.query).get("t", [""])[0]):
                    return self._send(403, b"Open this from the Marvin to Habitica launcher.",
                                      "text/plain")
                app.touch()
                return self._send(200, INDEX_HTML.replace("__TOKEN__", app.token).encode(),
                                  "text/html")
            if u.path.startswith("/api/"):
                if not self._token_ok(self.headers.get("X-Token", "")):
                    return self._send(403, {"error": "forbidden"})
                app.touch()
                try:
                    if u.path == "/api/state":
                        return self._send(200, app.state())
                    if u.path == "/api/progress":
                        return self._send(200, app.progress())
                except Exception as e:
                    return self._send(500, {"error": str(e)})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            if not self._host_ok() or not self._token_ok(self.headers.get("X-Token", "")):
                return self._send(403, {"error": "forbidden"})
            app.touch()
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 65536)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("Bad request.")
                if u.path == "/api/settings":
                    app.save_settings(body)
                    return self._send(200, {"ok": True})
                if u.path == "/api/check":
                    return self._send(200, app.check())
                if u.path == "/api/sync":
                    if not app.start_sync(bool(body.get("dry_run"))):
                        return self._send(409, {"error": "A sync is already running."})
                    return self._send(200, {"ok": True})
                if u.path == "/api/timer":
                    return self._send(200, app.set_timer(body))
                if u.path == "/api/quit":
                    self._send(200, {"ok": True})
                    app.shutdown_soon()
                    return
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": str(e)})
            return self._send(404, {"error": "not found"})

    return Handler


def make_server(app):
    handler = make_handler(app)
    httpd = None
    for port in (GUI_PORT, 0):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
            break
        except OSError:
            continue
    if httpd is None:
        raise OSError("Could not open a local port for the app.")
    httpd.daemon_threads = True
    app.httpd = httpd
    app.port = httpd.server_address[1]
    return httpd


def _watchdog(app):
    while True:
        time.sleep(30)
        if app.httpd is None:
            continue
        if not app.running and time.time() - app.last_seen > GUI_IDLE_SECONDS:
            app.httpd.shutdown()
            return


def _existing_gui():
    """Return the URL of an already-running app, if there is one."""
    try:
        info = json.loads(GUI_STATE_PATH.read_text())
        with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/ping", timeout=1) as r:
            if json.loads(r.read().decode()).get("app") == APP:
                return f"http://127.0.0.1:{info['port']}/?t={info['token']}"
    except (OSError, ValueError, KeyError):
        pass
    return None


# ------------------------------------------------------------------- commands

def _graphical_session():
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _print_tunnel_hint(url):
    port = urlparse(url).port
    print("No browser was opened. To use the app from another computer, forward the port")
    print("and open the link there:")
    print(f"  ssh -N -L {port}:127.0.0.1:{port} {current_user()}@{socket.gethostname()}")
    print(f"  {url}")
    print("(Replace the host with however you normally reach this machine.)")


def cmd_gui(args):
    private_app_dir(STATE_DIR)
    existing = _existing_gui()
    if existing:
        print(f"Already running: {existing}")
        if not args.no_browser and _graphical_session() and webbrowser.open(existing):
            return 0
        _print_tunnel_hint(existing)
        return 0
    # Launched from an app menu there is no terminal, so keep a log file (GUI only).
    GUI_LOG_PATH.unlink(missing_ok=True)
    log_stream = os.fdopen(os.open(GUI_LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", buffering=1)
    fh = logging.StreamHandler(log_stream)
    fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(fh)
    app = GuiApp()
    httpd = make_server(app)
    write_json_atomic(GUI_STATE_PATH, {"port": app.port, "token": app.token, "pid": os.getpid()})
    threading.Thread(target=_watchdog, args=(app,), daemon=True).start()
    url = f"http://127.0.0.1:{app.port}/?t={app.token}"
    print(f"Marvin to Habitica is open at {url}")
    log.info("GUI started on port %s", app.port)
    opened = False
    # Never call webbrowser.open without a display: on a server it can start a
    # text-mode browser in your terminal.
    if not args.no_browser and _graphical_session():
        opened = webbrowser.open(url)
    if not opened:
        _print_tunnel_hint(url)
    print("Press Ctrl+C to quit.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        GUI_STATE_PATH.unlink(missing_ok=True)
        log.removeHandler(fh)
        log_stream.close()
    return 0


def cmd_setup(_args):
    print("Amazing Marvin: Settings -> API (https://app.amazingmarvin.com/pre?api) -> API Token")
    print("Habitica: Settings -> Site Data -> API (User ID and API Token)\n")
    marvin_token = getpass.getpass("Marvin API token: ").strip()
    user_id = input("Habitica User ID: ").strip()
    habitica_token = getpass.getpass("Habitica API token: ").strip()
    if not (marvin_token and user_id and habitica_token):
        sys.exit("All three values are required.")
    try:
        for label, value in (("Marvin token", marvin_token), ("Habitica user ID", user_id),
                             ("Habitica token", habitica_token)):
            check_token_text(label, value)
        options = options_from_raw(read_raw())
    except ValueError as e:
        sys.exit(str(e))
    except tomllib.TOMLDecodeError:
        options = default_options()
    write_config(marvin_token, user_id, habitica_token, options)
    print(f"\nSaved to {CONFIG_PATH} (readable only by you).")
    print(f"Next: {APP} check   (or open the app: {APP} gui)")


def cmd_check(_args):
    cfg = load_config()
    res = run_checks(cfg)
    ok = True
    for name, label in (("marvin", "Marvin:  "), ("habitica", "Habitica:")):
        good, msg = res[name]
        print(f"{label} {'OK' if good else 'FAILED'} ({msg})")
        ok = ok and good
    return 0 if ok else 1


def cmd_sync(args):
    cfg = load_config()
    result = run_sync_locked(cfg, args.dry_run)
    return 0 if result["ok"] else 1


def cmd_install_service(args):
    warnings = interval_warnings(args.interval, options_or_defaults())
    try:
        install_timer(args.interval)
    except ValueError as e:
        sys.exit(str(e))
    except FileNotFoundError:
        sys.exit("Could not install the timer: systemctl was not found on this system.")
    except subprocess.CalledProcessError as e:
        sys.exit(f"Could not install the timer: {systemctl_error_text(e)}")
    except OSError as e:
        sys.exit(f"Could not install the timer: {e}")
    print(f"Installed. Syncing every {args.interval} min.")
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    notice = linger_notice()
    if notice:
        print(f"WARNING: {notice}", file=sys.stderr)
    else:
        print("Linger is on, so the timer keeps running after you log out.")
    print(f"Logs:   journalctl --user -u {APP}.service -f")
    print(f"Status: {APP} status   (or: systemctl --user list-timers {APP}.timer)")


def cmd_status(_args):
    """Plain-text status for SSH sessions. Read-only: creates no files or directories."""
    opts = options_or_defaults()
    last = load_status()
    try:
        build_config(read_raw())
        creds = "credentials set"
    except ConfigError:
        creds = "credentials NOT set"
    except tomllib.TOMLDecodeError:
        creds = "file is invalid"
    out = [f"Marvin to Habitica bridge {VERSION}",
           f"Config:        {CONFIG_PATH} ({creds})"]

    failed = False
    if last.get("finished"):
        when = datetime.fromtimestamp(last["finished"]).astimezone()
        out.append(f"Last sync:     {when:%Y-%m-%d %H:%M:%S %Z} ({ago_text(last['finished'])})")
        if last.get("ok"):
            calls = last.get("marvin_calls")
            extra = f", {calls} Marvin calls" if calls is not None else ""
            upd = last.get("updated") or 0
            out.append(f"Outcome:       OK, {last.get('created', 0)} created, "
                       f"{last.get('completed', 0)} completed"
                       + (f", {upd} difficulty updated" if upd else "") + extra)
        else:
            failed = True
            out.append(f"Outcome:       FAILED: {last.get('error') or 'unknown error'}")
    else:
        out.append("Last sync:     none recorded yet (dry runs are not recorded)")

    now = datetime.now()
    st = load_calls()
    today = st if st.get("date") == now.date().isoformat() else {}
    used = int(today.get("calls", 0))
    budget = opts["marvin_daily_budget"]
    out.append(f"Marvin calls:  {used} of {budget} today ({used * 100 / budget:.0f}%), "
               "counted on this host only")
    interval = timer_interval_minutes()
    if today and interval:
        out.append(f"Projected:     about {project_calls(today, now, interval):.0f} by midnight "
                   f"at {interval}-minute syncs")
    if today.get("warned"):
        out.append("Budget:        a warning was already logged today")

    t = timer_status()
    if not t["available"]:
        out.append("Timer:         can't query the systemd user manager from this shell")
    elif t["active"]:
        out.append(f"Timer:         active, every {t['interval'] or '?'} min")
    else:
        out.append(f"Timer:         not active (install with: {APP} install-service)")
    linger = linger_enabled()
    out.append("Linger:        " + {True: "on", False: "OFF (timer stops at logout)",
                                    None: "unknown"}[linger])

    tz = now.astimezone().tzname()
    out.append(f"Timezone:      {tz}")
    if tz in ("UTC", "GMT"):
        out.append("               'Today' follows this host's clock. If you are not in UTC, "
                   "set it: sudo timedatectl set-timezone <Zone>")
    print("\n".join(out))
    return 1 if failed else 0


def cmd_uninstall_service(_args):
    remove_timer()
    print("Removed.")


def cmd_install_launcher(_args):
    path = install_launcher()
    print(f"Added to your app menu ({path}).")
    print("Search for 'Marvin to Habitica' in the launcher.")


def main():
    parser = argparse.ArgumentParser(prog=APP, description=__doc__.split("\n\n")[0])
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("gui", help="open the app in your browser")
    p.add_argument("--no-browser", action="store_true", help="just print the link")
    p.set_defaults(fn=cmd_gui)
    sub.add_parser("setup", help="enter API credentials in the terminal").set_defaults(fn=cmd_setup)
    sub.add_parser("check", help="verify both logins").set_defaults(fn=cmd_check)
    sub.add_parser("status", help="last sync and today's Marvin call count").set_defaults(fn=cmd_status)
    p = sub.add_parser("sync", help="run one sync")
    p.add_argument("--dry-run", action="store_true", help="show actions without doing them")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("install-service", help="run automatically via systemd user timer")
    p.add_argument("--interval", type=int, default=10, help="minutes between syncs (default 10)")
    p.set_defaults(fn=cmd_install_service)
    sub.add_parser("uninstall-service", help="remove the timer").set_defaults(fn=cmd_uninstall_service)
    sub.add_parser("install-launcher", help="add the app to your app menu").set_defaults(fn=cmd_install_launcher)

    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    sys.exit(args.fn(args) or 0)


if __name__ == "__main__":
    main()
