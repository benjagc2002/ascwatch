#!/usr/bin/env python3
"""ascwatch: release approved App Store versions and hear about rejections.

One file, standard library only, official App Store Connect API. Meant to run
every hour. Nothing is released unless you pass --yes.
"""
import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import fnmatch
import json
import os
import plistlib
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.1.0"
API = "https://api.appstoreconnect.apple.com/v1/"
LOOKUP = "https://itunes.apple.com/lookup"
LABEL = "local.ascwatch"

PENDING = "PENDING_DEVELOPER_RELEASE"
ON_SALE = {"READY_FOR_SALE", "READY_FOR_DISTRIBUTION"}
REJECTED = {"REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
GONE = {"REPLACED_WITH_NEW_VERSION", "DEVELOPER_REMOVED_FROM_SALE", "REMOVED_FROM_SALE"}
RETRY_STATUS = {429, 500, 502, 503, 504}
TRIES = 5
CONFIRM_TRIES, CONFIRM_WAIT = 6, 20  # up to two minutes waiting for "on sale"
REREQUEST_HOURS = 6  # ask again if an accepted release request left the version waiting this long
sleep = time.sleep


class Stop(Exception):
    """A problem to show to the user, without a traceback."""


def home():
    return os.environ.get("ASCWATCH_HOME") or os.path.expanduser("~/.config/ascwatch")


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


# --- config -----------------------------------------------------------------

def load_config(path=None):
    path = path or os.environ.get("ASCWATCH_CONFIG") or os.path.join(home(), "config.toml")
    raw = {}
    if os.path.exists(path):
        try:
            with open(path, "rb") as f:
                raw = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise Stop(f"The config file is not valid TOML: {e}")
    api = raw.get("api", {})
    cfg = {
        "key_id": os.environ.get("ASCWATCH_KEY_ID") or api.get("key_id"),
        "issuer_id": os.environ.get("ASCWATCH_ISSUER_ID") or api.get("issuer_id"),
        "key_path": os.path.expanduser(os.environ.get("ASCWATCH_KEY_PATH") or api.get("key_path") or ""),
        "only": list(raw.get("apps", {}).get("only", [])),
        "skip": list(raw.get("apps", {}).get("skip", [])),
        "country": str(raw.get("country", "us")).lower(),
        "grace_hours": float(raw.get("visibility_grace_hours", 24)),
        "macos": bool(raw.get("notify", {}).get("macos", True)),
        "command": raw.get("notify", {}).get("command") or None,
        "hold": [],
    }
    for n, h in enumerate(raw.get("hold", []), 1):
        if not h.get("bundle") or not h.get("version") or not h.get("reason"):
            raise Stop(f"Hold #{n} needs bundle, version and reason.")
        until = h.get("until")
        if isinstance(until, str):
            try:
                until = dt.date.fromisoformat(until)
            except ValueError:
                raise Stop(f"Hold #{n}: until must be a date like 2027-01-15.")
        if isinstance(until, dt.datetime):
            until = until.date()
        cfg["hold"].append({"bundle": h["bundle"], "version": str(h["version"]), "reason": h["reason"], "until": until})
    return cfg


def check_credentials(cfg):
    missing = [n for n in ("key_id", "issuer_id", "key_path") if not cfg[n]]
    if missing:
        raise Stop("Missing " + ", ".join(missing) + " under [api] in the config (or ASCWATCH_KEY_ID, ASCWATCH_ISSUER_ID, ASCWATCH_KEY_PATH). See README.")
    if not os.path.isfile(cfg["key_path"]):
        raise Stop("The API key file in key_path was not found.")


def wanted(cfg, bundle):
    if cfg["only"] and not any(fnmatch.fnmatchcase(bundle, p) for p in cfg["only"]):
        return False
    return not any(fnmatch.fnmatchcase(bundle, p) for p in cfg["skip"])


def active_hold(cfg, bundle, version, today):
    for h in cfg["hold"]:
        if h["bundle"] == bundle and h["version"] == version and (h["until"] is None or today < h["until"]):
            return h
    return None


# --- JWT (ES256 through openssl) --------------------------------------------

def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def der_to_raw(der, size=32):
    """openssl gives an ASN.1 DER signature; JWT wants r and s as 32 bytes each."""
    if len(der) < 8 or der[0] != 0x30:
        raise Stop("openssl returned an unexpected signature.")
    i = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    out = b""
    for _ in range(2):
        if der[i] != 0x02:
            raise Stop("openssl returned an unexpected signature.")
        n = der[i + 1]
        v = der[i + 2:i + 2 + n].lstrip(b"\0")
        i += 2 + n
        if len(v) > size:
            raise Stop("openssl returned an unexpected signature.")
        out += v.rjust(size, b"\0")
    return out


def make_token(key_path, key_id, issuer_id, now=None):
    now = int(now if now is not None else time.time())
    head = b64url(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64url(json.dumps({"iss": issuer_id, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"}, separators=(",", ":")).encode())
    signing = f"{head}.{body}".encode()
    try:
        r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_path], input=signing, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise Stop("Could not run openssl. Install it or put it on PATH.")
    if r.returncode != 0:
        raise Stop("openssl could not sign with the API key. Check that key_path is the .p8 file from App Store Connect.")
    return f"{head}.{body}.{b64url(der_to_raw(r.stdout))}"


class Token:
    """Signs a fresh token when the old one is close to its 20 minute limit."""
    def __init__(self, cfg):
        self.cfg, self.value, self.exp = cfg, None, 0

    def __call__(self):
        if not self.value or time.time() > self.exp - 120:
            self.value = make_token(self.cfg["key_path"], self.cfg["key_id"], self.cfg["issuer_id"])
            self.exp = time.time() + 1200
        return self.value


# --- http -------------------------------------------------------------------

def http(method, url, body=None, headers=None, timeout=60):
    """Returns (status, headers, body). Network trouble raises OSError."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


class ApiError(Exception):
    def __init__(self, method, path, status, body, retry_after=None):
        self.status, self.retry_after = status, retry_after
        try:
            errs = json.loads(body).get("errors", [])
            detail = "; ".join(f"{e.get('code')}: {e.get('detail') or e.get('title')}" for e in errs)
        except Exception:
            detail = body[:200].decode(errors="replace") if isinstance(body, bytes) else str(body)[:200]
        super().__init__(f"{method} {path} answered HTTP {status}" + (f" ({detail})" if detail else ""))


def header(h, name):
    return next((v for k, v in (h or {}).items() if k.lower() == name), None)


def retrying(fn):
    """For reads only: they are safe to repeat."""
    for attempt in range(TRIES):
        last = attempt == TRIES - 1
        try:
            return fn()
        except ApiError as e:
            if e.status not in RETRY_STATUS or last:
                raise
            try:
                wait = float(e.retry_after) if e.retry_after else 2 * (attempt + 1)
            except ValueError:
                wait = 2 * (attempt + 1)
        except OSError:
            if last:
                raise
            wait = 2 * (attempt + 1)
        sleep(min(wait, 60))


class Api:
    def __init__(self, token, base=None):
        self.token = token
        self.base = base or os.environ.get("ASCWATCH_API_URL") or API

    def short(self, url):
        return url[len(self.base):].split("?")[0] if url.startswith(self.base) else url

    def call(self, method, path, body=None):
        url = path if path.startswith(("http://", "https://")) else self.base + path
        if not url.startswith(self.base):
            raise Stop("App Store Connect pointed to an unexpected address; stopping.")
        data = json.dumps(body).encode() if body is not None else None
        status, h, raw = http(method, url, data, {"Authorization": "Bearer " + self.token(), "Content-Type": "application/json"})
        if status >= 400:
            raise ApiError(method, self.short(url), status, raw, header(h, "retry-after"))
        return json.loads(raw) if raw else {}

    def get(self, path):
        return retrying(lambda: self.call("GET", path))

    def post(self, path, body):
        """Never retried: a repeated release request is decided by reading the version first."""
        return self.call("POST", path, body)

    def paged(self, path):
        url = path
        while url:
            d = self.get(url)
            yield from d.get("data", [])
            url = (d.get("links") or {}).get("next")


def lookup(bundle, country):
    """True if the public store search finds the app in that country."""
    base = os.environ.get("ASCWATCH_LOOKUP_URL") or LOOKUP
    url = base + "?" + urllib.parse.urlencode({"bundleId": bundle, "country": country})

    def once():
        status, h, raw = http("GET", url)
        if status >= 400:
            raise ApiError("GET", "iTunes lookup", status, raw, header(h, "retry-after"))
        return json.loads(raw)
    return retrying(once).get("resultCount", 0) > 0


# --- state ------------------------------------------------------------------

def state_path():
    return os.path.join(home(), "state.json")


def load_state():
    try:
        with open(state_path()) as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    except json.JSONDecodeError:
        raise Stop(f"The state file is damaged: {state_path()}. Move it away to start fresh.")
    for k in ("versions", "live", "errors"):
        s.setdefault(k, {})
    return s


def save_state(s):
    os.makedirs(home(), mode=0o700, exist_ok=True)
    tmp = state_path() + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, state_path())


@contextlib.contextmanager
def locked():
    os.makedirs(home(), mode=0o700, exist_ok=True)
    with open(os.path.join(home(), "state.lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --- notifications ----------------------------------------------------------

TITLES = {"released": "Released", "on_sale": "On sale", "release_failed": "Release failed",
          "rejected": "Rejected", "not_visible": "Not visible in the store", "error": "Check failed"}


def notify(cfg, ev):
    """macOS notification and the optional command. Returns False if the command failed."""
    if cfg["macos"] and sys.platform == "darwin":
        script = ["-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run"]
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["osascript", *script, ev["message"], f"{TITLES.get(ev['event'], ev['event'])}: {ev['app']} {ev['version'] or ''}".strip()],
                           capture_output=True, timeout=15)
    cmd = cfg["command"]
    if not cmd:
        return True
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), input=json.dumps(ev).encode(), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


# --- check ------------------------------------------------------------------

def version_state(v):
    a = v["attributes"]
    return a.get("appVersionState") or a.get("appStoreState")


class Run:
    def __init__(self, cfg, api, state, yes, now):
        self.cfg, self.api, self.state, self.yes, self.now = cfg, api, state, yes, now
        self.failed, self.counts = False, {}

    def event(self, kind, app, version, st, message, platform="IOS"):
        a = app["attributes"]
        ev = {"event": kind, "app": a.get("name", a["bundleId"]), "bundle_id": a["bundleId"], "platform": platform,
              "version": version, "state": st, "message": message, "time": self.now.isoformat(timespec="seconds")}
        self.counts[kind] = self.counts.get(kind, 0) + 1
        print(f"{kind:<14} {ev['app']} {version or ''}".rstrip() + f"  {message}", flush=True)
        if self.yes and not notify(self.cfg, ev):
            self.failed = True
            print("warning: the notify command failed for that event", file=sys.stderr)

    def note(self, word, app, version, text):
        print(f"{word:<14} {app['attributes'].get('name')} {version}  {text}", flush=True)

    def check_app(self, app):
        bundle = app["attributes"]["bundleId"]
        versions = list(self.api.paged(f"apps/{app['id']}/appStoreVersions?limit=200"))
        live = None
        for v in versions:
            a, st = v["attributes"], version_state(v)
            ver, platform = a["versionString"], a.get("platform", "IOS")
            key = f"{bundle}|{platform}|{ver}"
            rec = self.state["versions"].get(key, {})
            # Resubmitted after a rejection, or no longer waiting after a failed release: forget,
            # so the next rejection or failure is reported again.
            if (rec.get("event") == "rejected" and st not in REJECTED) or (rec.get("event") == "release_failed" and st != PENDING):
                self.state["versions"].pop(key)
                rec = {}
            if st == PENDING:
                self.pending(app, v, key, rec)
            elif st in ON_SALE:
                if platform == "IOS" and live is None:
                    live = ver
                if rec.get("event") == "released" and not rec.get("confirmed"):
                    rec["confirmed"] = True
                    self.event("on_sale", app, ver, st, "is now on sale.", platform)
            elif st in REJECTED and (rec.get("event") != "rejected" or rec.get("state") != st):
                self.state["versions"][key] = {"event": "rejected", "state": st, "at": self.now.isoformat()}
                self.event("rejected", app, ver, st, self.rejection(app, st), platform)
        self.visibility(app, live)

    def pending(self, app, v, key, rec):
        a = v["attributes"]
        ver, platform = a["versionString"], a.get("platform", "IOS")
        hold = active_hold(self.cfg, app["attributes"]["bundleId"], ver, self.now.astimezone().date())
        if hold:
            until = f" (until {hold['until']})" if hold["until"] else ""
            return self.note("held", app, ver, f"approved, not released: {hold['reason']}{until}")
        if rec.get("event") == "released":
            age = (self.now - dt.datetime.fromisoformat(rec["at"])).total_seconds() / 3600
            if age < REREQUEST_HOURS:
                return self.note("waiting", app, ver, "release already requested; Apple has not moved it yet")
        if not self.yes:
            self.counts["would_release"] = self.counts.get("would_release", 0) + 1
            return self.note("would release", app, ver, "approved and waiting for you")
        ok, detail, st = self.release(v["id"])
        if not ok:
            self.failed = True
            if rec.get("event") != "release_failed":
                self.state["versions"][key] = {"event": "release_failed", "at": self.now.isoformat()}
                self.event("release_failed", app, ver, PENDING, detail + " Will try again next run.", platform)
            else:
                self.note("still failing", app, ver, detail)
            return
        confirmed = st in ON_SALE
        if not confirmed:
            confirmed, st = self.confirm(v["id"])
        self.state["versions"][key] = {"event": "released", "confirmed": confirmed, "at": self.now.isoformat()}
        msg = "released and now on sale." if confirmed else f"released; Apple shows {st}. The next run confirms it is on sale."
        self.event("released", app, ver, st, msg, platform)

    def release(self, version_id):
        body = {"data": {"type": "appStoreVersionReleaseRequests",
                         "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version_id}}}}}
        try:
            self.api.post("appStoreVersionReleaseRequests", body)
            return True, "", None
        except (ApiError, OSError) as e:
            problem = str(e) if isinstance(e, ApiError) else f"The release request got no answer ({type(e).__name__})."
            # The request may have gone through anyway. Read before deciding; never repeat it blind.
            try:
                st = version_state(self.api.get(f"appStoreVersions/{version_id}")["data"])
            except (ApiError, OSError):
                return False, f"{problem} Could not read the version back.", None
            if st != PENDING:
                return True, "", st
            return False, f"{problem} The version is still waiting for release.", st

    def confirm(self, version_id):
        st = None
        for i in range(CONFIRM_TRIES):
            st = version_state(self.api.get(f"appStoreVersions/{version_id}")["data"])
            if st in ON_SALE:
                return True, st
            if i < CONFIRM_TRIES - 1:
                sleep(CONFIRM_WAIT)
        return False, st

    def rejection(self, app, st):
        msg = f"was rejected ({st}). The reason is only in App Store Connect, under App Review."
        try:
            subs = self.api.get(f"reviewSubmissions?filter[app]={app['id']}&filter[state]=UNRESOLVED_ISSUES&limit=5").get("data", [])
            if subs:
                msg += f" Submission {subs[0]['id']}."
        except (ApiError, OSError):
            pass
        return msg

    def visibility(self, app, live):
        bundle = app["attributes"]["bundleId"]
        if live is None:
            self.state["live"].pop(bundle, None)
            return
        rec = self.state["live"].get(bundle)
        if not rec or rec.get("version") != live:
            rec = self.state["live"][bundle] = {"version": live, "since": self.now.isoformat(), "alerted": False}
        if lookup(bundle, self.cfg["country"]):
            rec["visible"], rec["alerted"] = True, False
            return
        rec["visible"] = False
        age = (self.now - dt.datetime.fromisoformat(rec["since"])).total_seconds() / 3600
        if age >= self.cfg["grace_hours"] and not rec["alerted"]:
            rec["alerted"] = True
            self.event("not_visible", app, live, "READY_FOR_SALE",
                       f"is on sale in App Store Connect, but the public store search does not find it in '{self.cfg['country']}'. Check Pricing and Availability.")


def list_apps(api, cfg):
    return [a for a in api.paged("apps?fields[apps]=name,bundleId&limit=200") if wanted(cfg, a["attributes"]["bundleId"])]


def check(cfg, api, yes):
    with locked() as got:
        if not got:
            print("Another ascwatch run is in progress. Skipping this one.")
            return 0
        state = load_state()
        run = Run(cfg, api, state, yes, utcnow())
        try:
            apps = list_apps(api, cfg)
        except (ApiError, OSError) as e:
            print(f"error: could not list apps: {e}", file=sys.stderr)
            return 1
        for app in apps:
            bundle = app["attributes"]["bundleId"]
            try:
                run.check_app(app)
                state["errors"].pop(bundle, None)
            except Exception as e:  # one broken app must not stop the others
                run.failed = True
                msg = str(e) if isinstance(e, (ApiError, Stop)) else f"{type(e).__name__}: {e}"
                print(f"error: {app['attributes'].get('name', bundle)}: {msg}", file=sys.stderr)
                if state["errors"].get(bundle) != msg:
                    state["errors"][bundle] = msg
                    run.event("error", app, None, None, msg)
            if yes:
                save_state(state)
        c = run.counts
        print(f"Checked {len(apps)} apps. Released: {c.get('released', 0)}. New rejections: {c.get('rejected', 0)}. "
              f"New problems: {c.get('release_failed', 0) + c.get('error', 0)}.")
        if not yes:
            print("Dry run: nothing was released, saved or sent." + (" Add --yes to do it." if c.get("would_release") else ""))
        return 1 if run.failed else 0


def status(cfg, api):
    state, today, rows = load_state(), utcnow().astimezone().date(), []
    for app in list_apps(api, cfg):
        a = app["attributes"]
        try:
            versions = list(api.paged(f"apps/{app['id']}/appStoreVersions?limit=200"))
        except (ApiError, OSError) as e:
            rows.append((a.get("name", ""), "", "", "error", str(e)[:60]))
            continue
        for v in versions:
            va, st = v["attributes"], version_state(v)
            if st in GONE:
                continue
            note = ""
            if st == PENDING:
                h = active_hold(cfg, a["bundleId"], va["versionString"], today)
                note = f"held: {h['reason']}" if h else "will be released"
            elif st in REJECTED:
                note = "read the reason in App Store Connect"
            elif st in ON_SALE and va.get("platform", "IOS") == "IOS":
                live = state["live"].get(a["bundleId"], {})
                note = {True: "visible in the store", False: "NOT found by store search"}.get(live.get("visible"), "")
            rows.append((a.get("name", ""), a["bundleId"], va["versionString"], st or "", note))
    if not rows:
        print("No apps found.")
        return 0
    widths = [max(len(str(r[i])) for r in rows + [("APP", "BUNDLE ID", "VERSION", "STATE", "")]) for i in range(4)]
    for r in [("APP", "BUNDLE ID", "VERSION", "STATE", "")] + rows:
        print("  ".join(str(x).ljust(w) for x, w in zip(r, widths)) + "  " + r[4])
    return 0


# --- schedule ---------------------------------------------------------------

def plist_path():
    return os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")


def program():
    return [sys.executable, os.path.abspath(__file__), "check", "--yes"]


def install():
    if sys.platform != "darwin":
        print("Add this line with `crontab -e` to run every hour:")
        print(f"17 * * * * {' '.join(program())} >> $HOME/.cache/ascwatch.log 2>&1")
        return 0
    env = {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"}
    env.update({k: os.environ[k] for k in ("ASCWATCH_HOME", "ASCWATCH_CONFIG") if k in os.environ})
    log = os.path.expanduser("~/Library/Logs/ascwatch.log")
    os.makedirs(os.path.dirname(plist_path()), exist_ok=True)
    with open(plist_path(), "wb") as f:
        plistlib.dump({"Label": LABEL, "ProgramArguments": program(), "StartInterval": 3600, "RunAtLoad": True,
                       "StandardOutPath": log, "StandardErrorPath": log, "EnvironmentVariables": env}, f)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, plist_path()], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", domain, plist_path()], capture_output=True, text=True)
    if r.returncode != 0:
        raise Stop(f"launchctl could not load the job: {r.stderr.strip()}")
    print(f"Installed. It runs every hour and logs to {log}.")
    return 0


def uninstall():
    if sys.platform != "darwin":
        print("Remove the ascwatch line with `crontab -e`.")
        return 0
    if os.path.exists(plist_path()):
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", plist_path()], capture_output=True)
        os.remove(plist_path())
        print("Uninstalled.")
    else:
        print("Not installed.")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="ascwatch", description="Release approved App Store versions and hear about rejections.")
    p.add_argument("--version", action="version", version=__version__)
    s = p.add_subparsers(dest="cmd", required=True)
    c = s.add_parser("check", help="one pass: release approved versions, report rejections")
    c.add_argument("--yes", action="store_true", help="really release and notify (without it, dry run)")
    s.add_parser("status", help="show every app's current versions")
    s.add_parser("install", help="run `check --yes` every hour (launchd; prints a cron line on Linux)")
    s.add_parser("uninstall", help="stop the hourly run")
    a = p.parse_args(argv)
    try:
        if a.cmd == "uninstall":
            return uninstall()
        cfg = load_config()
        check_credentials(cfg)
        if a.cmd == "install":
            return install()
        api = Api(Token(cfg))
        return check(cfg, api, a.yes) if a.cmd == "check" else status(cfg, api)
    except Stop as e:
        print(f"ascwatch: {e}", file=sys.stderr)
        return 2
    except (ApiError, OSError) as e:
        print(f"ascwatch: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
