import base64, contextlib, datetime as dt, http.server, io, json, os, re, subprocess, sys, tempfile, threading, unittest, urllib.parse
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ascwatch as sw

BASE = "https://api.appstoreconnect.apple.com/v1/"
def put(path, data):
    with open(path, "wb" if isinstance(data, bytes) else "w") as f: f.write(data)


def load(path, binary=False):
    with open(path, "rb" if binary else "r") as f: return f.read()


NOW = dt.datetime(2027, 1, 10, 15, 0, tzinfo=dt.timezone.utc)


class FakeASC:
    """A fake App Store Connect and iTunes lookup that answer like the real ones."""
    def __init__(self, apps, page=50, visible=None, post="ok", after_post="READY_FOR_SALE"):
        # apps: {bundle: [(version, state), ...]}
        self.apps, self.versions, self.page, self.post_mode, self.after_post = [], {}, page, post, after_post
        self.visible = set(apps) if visible is None else set(visible)
        self.log, self.broken, self.flaky = [], set(), 0
        for n, (bundle, vs) in enumerate(apps.items()):
            aid = f"a{n}"
            self.apps.append({"type": "apps", "id": aid, "attributes": {"name": bundle.split(".")[-1].title(), "bundleId": bundle}})
            for m, (ver, st) in enumerate(vs):
                self.versions[f"{aid}v{m}"] = {"type": "appStoreVersions", "id": f"{aid}v{m}", "app": aid,
                                                "attributes": {"versionString": ver, "platform": "IOS", "appVersionState": st}}

    def set(self, bundle, version, st):
        for v in self.versions.values():
            if self.app(v["app"])["attributes"]["bundleId"] == bundle and v["attributes"]["versionString"] == version:
                v["attributes"]["appVersionState"] = st

    def state(self, bundle, version):
        return next(v["attributes"]["appVersionState"] for v in self.versions.values()
                    if self.app(v["app"])["attributes"]["bundleId"] == bundle and v["attributes"]["versionString"] == version)

    def app(self, aid):
        return next(a for a in self.apps if a["id"] == aid)

    def posts(self):
        return [u for m, u in self.log if m == "POST"]

    def pages(self, items, url, q):
        start = int(q.get("cursor", ["0"])[0])
        out = {"data": items[start:start + self.page]}
        if start + self.page < len(items):
            u = urllib.parse.urlparse(url)
            qs = {k: v[0] for k, v in q.items()}; qs["cursor"] = str(start + self.page)
            out["links"] = {"next": f"{u.scheme}://{u.netloc}{u.path}?{urllib.parse.urlencode(qs)}"}
        return out

    def __call__(self, method, url, body=None, headers=None, timeout=60):
        self.log.append((method, url))
        j = lambda x, code=200: (code, {}, json.dumps(x).encode())
        u = urllib.parse.urlparse(url); q = urllib.parse.parse_qs(u.query)
        if u.netloc == "itunes.apple.com":
            n = int(q["bundleId"][0] in self.visible)
            return j({"resultCount": n, "results": [{"bundleId": q["bundleId"][0]}] * n})
        assert headers["Authorization"] == "Bearer tok", headers
        path = u.path.removeprefix("/v1/")
        if self.flaky:
            self.flaky -= 1
            return 429, {"Retry-After": "1"}, b'{"errors":[{"code":"RATE_LIMIT_EXCEEDED"}]}'
        if path == "apps":
            return j(self.pages(self.apps, url, q))
        m = re.fullmatch(r"apps/(\w+)/appStoreVersions", path)
        if m:
            if m[1] in self.broken:
                return 500, {}, b'{"errors":[{"code":"UNEXPECTED_ERROR","detail":"try later"}]}'
            return j(self.pages([v for v in self.versions.values() if v["app"] == m[1]], url, q))
        m = re.fullmatch(r"appStoreVersions/(\w+)", path)
        if m:
            return j({"data": self.versions[m[1]]})
        if path == "reviewSubmissions":
            return j({"data": [{"type": "reviewSubmissions", "id": "sub1", "attributes": {"state": "UNRESOLVED_ISSUES"}}]})
        if path == "appStoreVersionReleaseRequests" and method == "POST":
            vid = json.loads(body)["data"]["relationships"]["appStoreVersion"]["data"]["id"]
            assert self.versions[vid]["attributes"]["appVersionState"] == sw.PENDING
            if self.post_mode == "fail":
                return 500, {}, b'{"errors":[{"code":"UNEXPECTED_ERROR","detail":"An unexpected error occurred."}]}'
            if self.post_mode == "503":
                return 503, {}, b""
            self.versions[vid]["attributes"]["appVersionState"] = self.after_post
            if self.post_mode == "timeout":
                raise TimeoutError("timed out")
            return j({"data": {"type": "appStoreVersionReleaseRequests", "id": "r1"}}, 201)
        raise AssertionError(f"unexpected {method} {url}")


class Base(unittest.TestCase):
    config = ""

    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.dir = t.name
        key = os.path.join(t.name, "AuthKey_TESTKEY123.p8")
        put(key, "not a real key")
        self.env = {"ASCWATCH_HOME": os.path.join(t.name, "home"), "ASCWATCH_CONFIG": os.path.join(t.name, "config.toml"),
                    "ASCWATCH_KEY_ID": "TESTKEY123", "ASCWATCH_ISSUER_ID": "issuer-0000-test", "ASCWATCH_KEY_PATH": key}
        for p in (mock.patch.dict(os.environ, self.env), mock.patch.object(sw, "make_token", lambda *a: "tok"),
                  mock.patch.object(sw, "sleep", lambda s: None), mock.patch.object(sw, "utcnow", lambda: self.now)):
            p.start(); self.addCleanup(p.stop)
        self.now = NOW
        self.write_config(self.config)
        self.sent = []

    def write_config(self, text):
        put(os.environ["ASCWATCH_CONFIG"], "[notify]\nmacos = false\n" + text)

    def run_(self, fake, *args):
        out, err = io.StringIO(), io.StringIO()
        real_notify = sw.notify
        def notify(cfg, ev):
            self.sent.append(ev); return real_notify(cfg, ev)
        with mock.patch.object(sw, "http", fake), mock.patch.object(sw, "notify", notify), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sw.main(list(args))
        self.out, self.err, self.code = out.getvalue(), err.getvalue(), code
        return code

    def kinds(self):
        return [e["event"] for e in self.sent]

    def saved(self):
        with open(os.path.join(os.environ["ASCWATCH_HOME"], "state.json")) as f:
            return json.load(f)


class Release(Base):
    def test_releases_an_approved_version_and_confirms_it(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE"), ("2.0.0", "REPLACED_WITH_NEW_VERSION")]})
        self.assertEqual(self.run_(f, "check", "--yes"), 0)
        self.assertEqual(len(f.posts()), 1)
        self.assertEqual(self.kinds(), ["released"])
        self.assertIn("now on sale", self.sent[0]["message"])
        self.assertEqual(self.saved()["versions"]["com.example.notes|IOS|2.1.0"]["confirmed"], True)
        self.assertEqual(os.stat(sw.state_path()).st_mode & 0o777, 0o600)

    def test_second_pass_does_nothing(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]})
        self.run_(f, "check", "--yes"); self.sent.clear(); n = len(f.posts())
        self.assertEqual(self.run_(f, "check", "--yes"), 0)
        self.assertEqual((len(f.posts()), self.sent), (n, []))

    def test_confirms_on_a_later_run_when_apple_is_still_processing(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, after_post="PROCESSING_FOR_DISTRIBUTION")
        self.run_(f, "check", "--yes")
        self.assertIn("next run confirms", self.sent[0]["message"])
        f.set("com.example.notes", "2.1.0", "READY_FOR_SALE")
        self.run_(f, "check", "--yes")
        self.assertEqual(self.kinds(), ["released", "on_sale"])
        self.assertEqual(len(f.posts()), 1)

    def test_accepted_request_that_apple_has_not_acted_on_is_not_repeated_for_six_hours(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, after_post="PENDING_DEVELOPER_RELEASE")
        self.run_(f, "check", "--yes")
        self.assertIn("Apple shows PENDING_DEVELOPER_RELEASE", self.sent[0]["message"])
        self.now = NOW + dt.timedelta(hours=1); self.run_(f, "check", "--yes")
        self.assertEqual(len(f.posts()), 1); self.assertIn("already requested", self.out)
        self.now = NOW + dt.timedelta(hours=7); self.run_(f, "check", "--yes")
        self.assertEqual(len(f.posts()), 2)

    def test_dry_run_makes_no_post_and_saves_nothing(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")], "com.example.maps": [("1.0", "REJECTED")]})
        self.assertEqual(self.run_(f, "check"), 0)
        self.assertEqual(f.posts(), [])
        self.assertFalse(os.path.exists(sw.state_path()))
        self.assertIn("would release", self.out); self.assertIn("Add --yes", self.out)
        self.assertEqual(self.sent, [])  # printed, but nothing is sent in a dry run
        self.assertEqual(f.state("com.example.notes", "2.1.0"), sw.PENDING)

    def test_failed_post_is_reported_once_and_retried_next_hour(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, post="fail")
        self.assertEqual(self.run_(f, "check", "--yes"), 1)
        self.assertEqual(self.kinds(), ["release_failed"])
        self.assertIn("UNEXPECTED_ERROR", self.sent[0]["message"])
        self.assertEqual(len(f.posts()), 1)  # no blind retry inside a run
        self.assertEqual(self.run_(f, "check", "--yes"), 1)
        self.assertEqual((self.kinds(), len(f.posts())), (["release_failed"], 2))
        f.post_mode = "ok"
        self.assertEqual(self.run_(f, "check", "--yes"), 0)
        self.assertEqual(self.kinds(), ["release_failed", "released"])

    def test_post_that_times_out_but_went_through_counts_as_released(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, post="timeout")
        self.assertEqual(self.run_(f, "check", "--yes"), 0)
        self.assertEqual(len(f.posts()), 1)
        self.assertEqual(self.kinds(), ["released"])
        self.assertTrue(f.log[f.log.index(("POST", BASE + "appStoreVersionReleaseRequests")) + 1][1].endswith("appStoreVersions/a0v0"))

    def test_post_with_503_is_read_back_not_repeated(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, post="503")
        self.assertEqual(self.run_(f, "check", "--yes"), 1)
        self.assertEqual(len(f.posts()), 1)
        self.assertIn("still waiting", self.sent[0]["message"])


class Hold(Base):
    config = '[[hold]]\nbundle = "com.example.notes"\nversion = "2.1.0"\nreason = "wait for the price test"\nuntil = 2027-01-15\n'

    def test_hold_keeps_it_unreleased(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")], "com.example.maps": [("3.0", "PENDING_DEVELOPER_RELEASE")]})
        self.assertEqual(self.run_(f, "check", "--yes"), 0)
        self.assertEqual(f.state("com.example.notes", "2.1.0"), sw.PENDING)
        self.assertEqual(f.state("com.example.maps", "3.0"), "READY_FOR_SALE")
        self.assertIn("wait for the price test (until 2027-01-15)", self.out)

    def test_expired_hold_releases(self):
        self.now = dt.datetime(2027, 1, 15, 15, 0, tzinfo=dt.timezone.utc)
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]})
        self.run_(f, "check", "--yes")
        self.assertEqual(f.state("com.example.notes", "2.1.0"), "READY_FOR_SALE")

    def test_hold_without_date_and_bad_holds(self):
        self.write_config('[[hold]]\nbundle = "com.example.notes"\nversion = "2.1.0"\nreason = "later"\n')
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]})
        self.run_(f, "check", "--yes"); self.assertEqual(f.posts(), [])
        self.write_config('[[hold]]\nbundle = "com.example.notes"\nversion = "2.1.0"\n')
        self.assertEqual(self.run_(f, "check", "--yes"), 2); self.assertIn("reason", self.err)


class Rejection(Base):
    def test_notifies_once_and_again_after_a_resubmission(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "REJECTED")]})
        self.run_(f, "check", "--yes"); self.run_(f, "check", "--yes")
        self.assertEqual(self.kinds(), ["rejected"])
        self.assertIn("App Review", self.sent[0]["message"]); self.assertIn("sub1", self.sent[0]["message"])
        f.set("com.example.notes", "2.1.0", "WAITING_FOR_REVIEW"); self.run_(f, "check", "--yes")
        f.set("com.example.notes", "2.1.0", "REJECTED"); self.run_(f, "check", "--yes"); self.run_(f, "check", "--yes")
        self.assertEqual(self.kinds(), ["rejected", "rejected"])
        self.assertEqual(self.code, 0)

    def test_a_different_rejection_state_is_new(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "METADATA_REJECTED")]})
        self.run_(f, "check", "--yes"); f.set("com.example.notes", "2.1.0", "REJECTED"); self.run_(f, "check", "--yes")
        self.assertEqual(self.kinds(), ["rejected", "rejected"])


class Visibility(Base):
    def test_on_sale_but_not_in_the_store_after_the_grace_period(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "READY_FOR_SALE")]}, visible=[])
        self.run_(f, "check", "--yes"); self.assertEqual(self.sent, [])  # inside the first 24 hours
        self.now = NOW + dt.timedelta(hours=25)
        self.run_(f, "check", "--yes"); self.run_(f, "check", "--yes")
        self.assertEqual(self.kinds(), ["not_visible"])
        self.assertIn("'us'", self.sent[0]["message"])
        f.visible.add("com.example.notes"); self.run_(f, "check", "--yes")
        self.assertTrue(self.saved()["live"]["com.example.notes"]["visible"])

    def test_visible_app_is_quiet(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "READY_FOR_SALE")]})
        self.now = NOW + dt.timedelta(days=3); self.run_(f, "check", "--yes")
        self.assertEqual(self.sent, [])


class Plumbing(Base):
    def test_pagination_reaches_every_app_and_version(self):
        apps = {f"com.example.app{i}": [("1.0", "PENDING_DEVELOPER_RELEASE")] for i in range(5)}
        apps["com.example.many"] = [(f"1.{i}", "REPLACED_WITH_NEW_VERSION") for i in range(4)] + [("2.0", "PENDING_DEVELOPER_RELEASE")]
        f = FakeASC(apps, page=2)
        self.run_(f, "check", "--yes")
        self.assertEqual(len(f.posts()), 6)
        self.assertIn("Checked 6 apps.", self.out)

    def test_one_broken_app_does_not_stop_the_others(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")], "com.example.maps": [("1.0", "PENDING_DEVELOPER_RELEASE")]})
        f.broken.add("a0")
        self.assertEqual(self.run_(f, "check", "--yes"), 1)
        self.assertEqual(f.state("com.example.maps", "1.0"), "READY_FOR_SALE")
        self.assertEqual(self.kinds(), ["error", "released"])
        self.run_(f, "check", "--yes"); self.assertEqual(self.kinds(), ["error", "released"])  # same error, told once

    def test_reads_are_retried_on_429(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "READY_FOR_SALE")]}); f.flaky = 2
        self.assertEqual(self.run_(f, "check", "--yes"), 0)

    def test_only_and_skip(self):
        self.write_config('[apps]\nonly = ["com.example.*"]\nskip = ["com.example.maps"]\n')
        f = FakeASC({"com.example.notes": [("1.0", "PENDING_DEVELOPER_RELEASE")], "com.example.maps": [("1.0", "PENDING_DEVELOPER_RELEASE")],
                     "org.other.app": [("1.0", "PENDING_DEVELOPER_RELEASE")]})
        self.run_(f, "check", "--yes")
        self.assertEqual(len(f.posts()), 1); self.assertIn("Checked 1 apps.", self.out)

    def test_status_table(self):
        self.write_config('[[hold]]\nbundle = "com.example.maps"\nversion = "1.1"\nreason = "launch on Monday"\n')
        f = FakeASC({"com.example.notes": [("2.1.0", "REJECTED"), ("2.0.0", "READY_FOR_SALE")], "com.example.maps": [("1.1", "PENDING_DEVELOPER_RELEASE")]})
        self.assertEqual(self.run_(f, "status"), 0)
        self.assertIn("held: launch on Monday", self.out); self.assertIn("REJECTED", self.out)
        self.assertEqual(f.posts(), [])

    def test_command_gets_the_event_as_json(self):
        dump = os.path.join(self.dir, "event.json")
        put(os.environ["ASCWATCH_CONFIG"], f'[notify]\nmacos = false\ncommand = ["{sys.executable}", "-c", "import sys; open(sys.argv[1], \'w\').write(sys.stdin.read())", "{dump}"]\n')
        self.run_(FakeASC({"com.example.notes": [("2.1.0", "REJECTED")]}), "check", "--yes")
        ev = json.loads(load(dump))
        self.assertEqual((ev["event"], ev["bundle_id"], ev["version"], ev["state"]), ("rejected", "com.example.notes", "2.1.0", "REJECTED"))

    def test_failing_command_makes_the_run_fail(self):
        put(os.environ["ASCWATCH_CONFIG"], '[notify]\nmacos = false\ncommand = "exit 3"\n')
        self.assertEqual(self.run_(FakeASC({"com.example.notes": [("2.1.0", "REJECTED")]}), "check", "--yes"), 1)

    def test_secrets_never_printed(self):
        f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]}, post="fail"); f.broken.add("a0")
        self.run_(f, "check", "--yes"); self.run_(f, "status")
        os.environ["ASCWATCH_KEY_PATH"] = "/nope/AuthKey_TESTKEY123.p8"; self.run_(f, "check")
        for secret in ("TESTKEY123", "issuer-0000-test", "tok", self.dir):
            self.assertNotIn(secret, self.out + self.err + json.dumps(self.sent))

    def test_example_config_loads(self):
        ex = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "config.toml")
        with mock.patch.dict(os.environ, {k: "" for k in ("ASCWATCH_KEY_ID", "ASCWATCH_ISSUER_ID", "ASCWATCH_KEY_PATH")}):
            c = sw.load_config(ex)
        self.assertEqual((c["key_id"], c["country"], c["grace_hours"], c["skip"]), ("ABC123DEFG", "us", 24, ["com.example.internal-*"]))
        self.assertEqual(c["hold"][0]["until"], dt.date(2027, 1, 20))
        self.assertTrue(c["key_path"].endswith("AuthKey_ABC123DEFG.p8")); self.assertFalse(c["key_path"].startswith("~"))

    def test_missing_credentials(self):
        del os.environ["ASCWATCH_ISSUER_ID"]
        self.assertEqual(self.run_(FakeASC({}), "check"), 2); self.assertIn("issuer_id", self.err)

    def test_a_second_run_waits_for_the_first(self):
        with sw.locked() as got:
            self.assertTrue(got)
            f = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]})
            self.assertEqual(self.run_(f, "check", "--yes"), 0)
            self.assertIn("in progress", self.out); self.assertEqual(f.log, [])

    def test_install_writes_a_launch_agent(self):
        with mock.patch.dict(os.environ, HOME=self.dir), mock.patch.object(sw.sys, "platform", "darwin"), \
                mock.patch.object(sw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.assertEqual(self.run_(FakeASC({}), "install"), 0)
            import plistlib
            p = plistlib.loads(load(sw.plist_path(), True))
            self.assertEqual(p["ProgramArguments"][-2:], ["check", "--yes"]); self.assertEqual(p["StartInterval"], 3600)
            self.assertNotIn("ASCWATCH_KEY_ID", p["EnvironmentVariables"])
            self.assertEqual(run.call_args_list[-1].args[0][:2], ["launchctl", "bootstrap"])
            self.run_(FakeASC({}), "uninstall"); self.assertFalse(os.path.exists(sw.plist_path()))

    def test_install_prints_a_cron_line_on_linux(self):
        with mock.patch.object(sw.sys, "platform", "linux"):
            self.run_(FakeASC({}), "install")
        self.assertIn("check --yes", self.out); self.assertIn("crontab", self.out)


class LocalServer(Base):
    """The real urllib path, against a fake server on localhost."""
    def test_check_against_a_local_server(self):
        fake = FakeASC({"com.example.notes": [("2.1.0", "PENDING_DEVELOPER_RELEASE")]})

        class H(http.server.BaseHTTPRequestHandler):
            def handle_one(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                url = ("https://itunes.apple.com" if self.path.startswith("/lookup") else "https://api.appstoreconnect.apple.com") + self.path
                code, h, body = fake(method, url, self.rfile.read(n) if n else None, {"Authorization": self.headers["Authorization"]})
                self.send_response(code); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_GET(self): self.handle_one("GET")
            def do_POST(self): self.handle_one("POST")
            def log_message(self, *a): pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start(); self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        fake.page = 1
        with mock.patch.dict(os.environ, ASCWATCH_API_URL=f"http://127.0.0.1:{port}/v1/", ASCWATCH_LOOKUP_URL=f"http://127.0.0.1:{port}/lookup"):
            # next links point at the real host; rewrite them to the local one
            real = fake.pages
            fake.pages = lambda items, url, q: {k: ({"next": v["next"].replace("https://api.appstoreconnect.apple.com", f"http://127.0.0.1:{port}")} if k == "links" else v)
                                                for k, v in real(items, url, q).items()}
            out = io.StringIO()
            with mock.patch.object(sw, "notify", lambda c, e: True), contextlib.redirect_stdout(out):
                self.assertEqual(sw.main(["check", "--yes"]), 0)
        self.assertEqual(len(fake.posts()), 1)
        self.assertIn("released", out.getvalue())

    def test_next_link_to_another_host_is_refused(self):
        api = sw.Api(lambda: "tok")
        with mock.patch.object(sw, "http", lambda *a, **k: (200, {}, json.dumps({"data": [], "links": {"next": "https://evil.example/v1/apps"}}).encode())):
            with self.assertRaises(sw.Stop): list(api.paged("apps"))


class Jwt(unittest.TestCase):
    def test_token_verifies_with_openssl(self):
        with tempfile.TemporaryDirectory() as d:
            key, pub = os.path.join(d, "k.p8"), os.path.join(d, "k.pub")
            ec = subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout"], capture_output=True, check=True).stdout
            put(key, subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt"], input=ec, capture_output=True, check=True).stdout)
            subprocess.run(["openssl", "ec", "-in", key, "-pubout", "-out", pub], capture_output=True, check=True)
            for _ in range(20):  # r or s with a leading zero byte shows up about 1 time in 128
                token = sw.make_token(key, "KID", "ISS", now=1_800_000_000)
                head, body, sig = token.split(".")
                pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
                self.assertEqual(json.loads(pad(head)), {"alg": "ES256", "kid": "KID", "typ": "JWT"})
                self.assertEqual(json.loads(pad(body)), {"iss": "ISS", "iat": 1_800_000_000, "exp": 1_800_001_200, "aud": "appstoreconnect-v1"})
                raw = pad(sig); self.assertEqual(len(raw), 64)
                def der_int(b):
                    b = b.lstrip(b"\0") or b"\0"
                    if b[0] & 0x80: b = b"\0" + b
                    return b"\x02" + bytes([len(b)]) + b
                seq = der_int(raw[:32]) + der_int(raw[32:])
                sigf = os.path.join(d, "sig.der"); put(sigf, b"\x30" + bytes([len(seq)]) + seq)
                r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", sigf], input=f"{head}.{body}".encode(), capture_output=True)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                tampered = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", sigf], input=f"{head}.{body}x".encode(), capture_output=True)
                self.assertNotEqual(tampered.returncode, 0)

    def test_der_with_short_integers(self):
        der = bytes([0x30, 0x08, 0x02, 0x02, 0x00, 0x81, 0x02, 0x02, 0x01, 0x02])
        self.assertEqual(sw.der_to_raw(der), b"\0" * 31 + b"\x81" + b"\0" * 30 + b"\x01\x02")

    def test_bad_key_is_a_clear_error(self):
        with tempfile.NamedTemporaryFile("w", suffix=".p8") as f:
            f.write("junk"); f.flush()
            with self.assertRaisesRegex(sw.Stop, "could not sign"): sw.make_token(f.name, "K", "I")


if __name__ == "__main__":
    unittest.main()
