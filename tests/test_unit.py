import sys
import tempfile
import time
import io
import json
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from tuggo import agent, backup, check, db, images, labels as L, new, project, render as R, update, yamlproj
from tuggo.common import DEFAULTS, Fail, parse_env

KEY = "abcdefgh12345678"
ENV = {"GATE": KEY, "OLD": "old." + KEY, "SHORT": "abc", "EVIL": 'x"; return 200; #aaaaaaaa', "NL": KEY + "\n"}


def parse(**kw):
    m = {"up": L.MAX_UPLOAD, "to": L.TIMEOUT, "sec": L.SECURITY, "req": L.REQUIRE, "inj": L.INJECT}
    return L.parse({m[k]: v for k, v in kw.items()}, ENV.get, "100m", "60s")


def box(name, host="", created="1", labels=None, project="p", **env):
    e = {"VIRTUAL_HOST": host, **env}
    return {"Id": name, "Name": "/" + name, "Created": created, "Config": {
        "Env": [f"{k}={v}" for k, v in e.items() if v],
        "Labels": {"com.docker.compose.project": project, **(labels or {})}}}


class Env(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_env('A=1\n# x\nexport B="a b" # c\nC=x#y # z\nD=\nbad line\nE=\'q\'\r\n'),
                         {"A": "1", "B": "a b", "C": "x#y", "D": "", "E": "q"})


class Labels(unittest.TestCase):
    def test_good(self):
        s = parse(up="2G", to="10m", sec="false", req="X-Api-Key=env:GATE|env:OLD", inj="X-In=env:GATE")
        self.assertEqual((s.max_upload, s.timeout, s.security, s.errors), ("2g", "10m", False, []))
        self.assertEqual(s.require, [("X-Api-Key", [KEY, "old." + KEY])])

    def test_bad_values_fall_back(self):
        for v in ("100mb", "0", "0m", "-1m", "1m;", "1m\n", "", "100"):
            s = parse(up=v)
            self.assertEqual((s.max_upload, len(s.errors)), ("100m", 0 if v == "1m\n" else 1) if v != "1m\n" else ("1m", 0), v)
        for v in ("60", "0s", "25h", "1d", "60s; return 200"):
            self.assertEqual(parse(to=v).timeout, "60s")

    def test_require_fails_closed(self):
        for v in ("X-Api-Key=env:NONE", "X-Api-Key=env:SHORT", "X-Api-Key=env:EVIL", "X-Api-Key=env:NL",
                  "X-Api-Key=matkhau123456789", "", "Host=env:GATE", "X Y=env:GATE", "A=env:GATE,a=env:GATE"):
            s = parse(req=v)
            self.assertTrue(s.require_failed, v)
            self.assertIn("return 503;", R.location_conf("k-0", s))

    def test_literal_secret_not_echoed(self):
        self.assertNotIn("matkhau", " ".join(parse(req="X-A=matkhau123456789").errors))

    def test_unknown_label(self):
        self.assertEqual(len(L.parse({"tuggo.max_upload": "1m"}, ENV.get, "100m", "60s").errors), 1)

    def test_loadbalance(self):
        for v in ("least_conn;", "ip_hash;", "hash $remote_addr consistent;", "random two least_conn;"):
            self.assertTrue(L.LOADBALANCE_RE.fullmatch(v), v)
        for v in ("least_conn", "", "least_conn; }", "foo;"):
            self.assertFalse(L.LOADBALANCE_RE.fullmatch(v), v)


class Render(unittest.TestCase):
    def test_inject_keeps_standard_headers(self):
        out = R.location_conf("k-0", parse(inj="X-In-Key=env:GATE,X-Bad=env:NONE"))
        for n, _ in R.STANDARD_HEADERS:
            self.assertIn(f"proxy_set_header {n} ", out)
        self.assertIn(f'proxy_set_header X-In-Key "{KEY}";', out)
        self.assertIn('proxy_set_header X_In_Key "";', out)
        self.assertIn('proxy_set_header X-Bad "";', out)

    def test_no_inject_inherits(self):
        self.assertNotIn("proxy_set_header", R.location_conf("k-0", parse()))

    def test_require_is_case_sensitive_regex(self):
        out = R.http_conf("k-ab", parse(req="X-Api-Key=env:OLD"))
        self.assertIn(r'"~^old\.abcdefgh12345678$" 1;', out)

    def test_file_names(self):
        self.assertEqual(R.sha1("/app1/"), "8610f6c344b4096614eab6e09d58885349f42faf")  # ví dụ trong tài liệu nginx-proxy
        self.assertNotEqual(R.key_for("a.com", "/"), R.key_for("a.com", "/x"))
        self.assertNotIn("/", R.key_for("a.com", "/../../etc"))


class Desired(unittest.TestCase):
    def run_(self, *c):
        return agent.desired(list(c), dict(DEFAULTS))

    def test_every_stub_has_file(self):
        files, stubs, hosts, errors = self.run_(box("a", "a.com, b.com", VIRTUAL_PATH="/api/"), box("w"))
        self.assertEqual((set(hosts), errors), ({"a.com", "b.com"}, []))
        for line in stubs.values():
            self.assertIn(line.split("tuggo.d/")[1].rstrip(";"), files)
        self.assertIn(f"a.com_{R.sha1('/api/')}_location", stubs)

    def test_newest_wins(self):
        old = box("a", "a.com", "2026-01-01", {L.MAX_UPLOAD: "1m"})
        cur = box("b", "a.com", "2026-01-02", {L.MAX_UPLOAD: "2m"})
        for order in ((old, cur), (cur, old)):
            self.assertEqual(self.run_(*order)[2]["a.com"]["paths"]["/"]["max_upload"], "2m")

    def test_conflict_and_bad_host(self):
        e = self.run_(box("a", "a.com", project="p1"), box("b", "a.com", "2", project="p2"))[3]
        self.assertEqual(len(e), 1)
        files, stubs, hosts, e = self.run_(box("a", "../../etc/passwd"))
        self.assertEqual((files, stubs, hosts, len(e)), ({}, {}, {}, 1))

    def test_security_false_wins(self):
        h = self.run_(box("a", "a.com", labels={L.SECURITY: "false"}), box("b", "a.com", VIRTUAL_PATH="/x"))[2]
        self.assertFalse(h["a.com"]["security"])
        self.assertTrue(self.run_(box("a", "a.com"))[2]["a.com"]["security"])


NET = {"default": {"name": "p_default"}, "external-network": {"name": "external-network", "external": True}}


def lint(**services):
    return [(lv, s) for lv, s, _ in check.lint({"services": services, "networks": NET}, "external-network")]


class Lint(unittest.TestCase):
    web = {"image": "a:1", "restart": "always", "networks": {"external-network": None},
           "environment": {"VIRTUAL_HOST": "a.com", "VIRTUAL_PORT": "80", "LETSENCRYPT_HOST": "a.com"}}
    db = {"image": "postgres:16", "restart": "always", "networks": {"default": None}, "labels": {L.BACKUP: "postgres"},
          "volumes": [{"type": "bind"}]}

    def test_clean(self):
        self.assertEqual(lint(web=self.web, db=self.db), [])

    def test_errors(self):
        cases = [
            {**self.db, "ports": [{"published": "5432", "target": 5432}]},
            {**self.db, "networks": {"external-network": None}},
            {**self.db, "volumes": []},
            {**self.db, "environment": {"POSTGRES_HOST_AUTH_METHOD": "trust"}},
            {**self.web, "networks": {"default": None}},
            {**self.web, "container_name": "x", "deploy": {"replicas": 2}},
            {**self.web, "labels": {L.LOADBALANCE: "least_conn"}},
            {**self.web, "labels": {L.MAX_UPLOAD: "100mb"}},
            {**self.web, "environment": {}, "labels": {L.MAX_UPLOAD: "1m"}},
        ]
        for c in cases:
            self.assertIn(("error", "x"), lint(x=c), c)

    def test_local_port_ok(self):
        self.assertEqual(lint(db={**self.db, "ports": [{"published": "5433", "host_ip": "127.0.0.1"}]}), [])

    def test_short_name_on_shared_network(self):
        web2 = {**self.web, "environment": {**self.web["environment"], "API_URL": "http://api:5000"}}
        self.assertIn(("warn", "web"), lint(web=web2, api=self.web))


class Backup(unittest.TestCase):
    def test_expired_keeps_newest(self):
        now = time.mktime((2026, 12, 31, 0, 0, 0, 0, 0, -1))
        files = [Path(f"shop-202601{d:02}-000000.dump") for d in range(1, 10)] + [Path("shop-20261230-000000.dump"), Path("x.txt")]
        gone = {f.name for f in backup.expired(files, 7, now)}
        self.assertEqual(len(gone), 7)
        self.assertFalse(gone & {"shop-20261230-000000.dump", "shop-20260109-000000.dump", "shop-20260108-000000.dump"})


class New(unittest.TestCase):
    def test_flags(self):
        t = "a\n{{#r}}\nb\n{{/r}}\n{{^r}}\nc\n{{/r}}\n"
        self.assertEqual((new.render(t, {}, {"r": True}), new.render(t, {}, {"r": False})), ("a\nb\n", "a\nc\n"))

    def test_shared_secret_reported_without_value(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "other").mkdir()
            (Path(d) / "other" / ".env").write_text(f"JWT_KEY={KEY}\n")
            out = check.shared_secrets(Path(d) / "me", {"JWT_KEY": KEY, "DB_HOST": "db-something"}, d)
            self.assertEqual(len(out), 1)
            self.assertNotIn(KEY, out[0][2])


def tar(path, arch="amd64", tags=("a:1",), mode="w"):
    with tarfile.open(path, mode) as t:
        for name, data in (("cfg", json.dumps({"architecture": arch})),
                           ("manifest.json", json.dumps([{"Config": "cfg", "RepoTags": list(tags)}]))):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data.encode()))


class DbOnly(unittest.TestCase):
    def render(self, **kw):
        import yaml
        v = {"PROJECT": "kho-prod", "VERSION": "16", "MEMORY": "512M", "DATA": "/opt/tuggo/data/kho-prod",
             "USER_VAR": "POSTGRES_USER", "PASSWORD_VAR": "DB_PASS", "DATABASE_VAR": "DB_NAME", **kw}
        text = (Path(__file__).resolve().parents[1] / "templates/db/docker-compose.yml").read_text(encoding="utf-8")
        return yaml.safe_load(new.render(text, v, {}))

    def test_template(self):
        m = self.render()
        s = m["services"]["db"]
        self.assertEqual(s["environment"], {"POSTGRES_USER": "${POSTGRES_USER}", "POSTGRES_PASSWORD": "${DB_PASS}",
                                            "POSTGRES_DB": "${DB_NAME}"})
        self.assertNotIn("ports", s)
        self.assertEqual(s["networks"]["default"]["aliases"], ["kho-prod-db"])
        s["volumes"] = [{"type": "bind"}]
        self.assertEqual(check.lint(m, "external-network"), [])

    def test_pick_first_filled(self):
        self.assertEqual(db.pick({"DB_USERNAME": "", "POSTGRES_USER": "a"}, db.USER), "POSTGRES_USER")
        self.assertIsNone(db.pick({"DB_USERNAME": ""}, db.USER))

    def test_login_names_the_variable_without_value(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env").write_text(f"JWT={KEY}x\nDB_PASSWORD=khac-{KEY}\nPOSTGRES_PASSWORD={KEY}\n", encoding="utf-8")
            p = type("P", (), {"dir": Path(d)})
            out = db.login(p, {"Config": {"Env": ["POSTGRES_USER=kho", f"POSTGRES_PASSWORD={KEY}"]}})
        self.assertEqual(out[:2], ("kho", "kho"))
        self.assertTrue(out[2].startswith("POSTGRES_PASSWORD trong "))
        self.assertNotIn(KEY, "".join(out))


class Images(unittest.TestCase):
    def test_read(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.tar"
            tar(f, "arm64")
            self.assertEqual(images.read_tar(f), [("a:1", "arm64")])
            good = f.read_bytes()
            tar(f, mode="w:gz")
            self.assertEqual(images.read_tar(f), [("a:1", "amd64")])
            f.write_bytes("\ufeff".encode("utf-16-le") + good.decode("latin1").encode("utf-16-le"))
            with self.assertRaisesRegex(Fail, "PowerShell"):
                images.read_tar(f)
            for junk in (b"", b"hello", good[:700]):
                f.write_bytes(junk)
                with self.assertRaises(Fail):
                    images.read_tar(f)

    def test_repo(self):
        for ref, repo in (("a:1", "a"), ("r.io:5000/a/b:1", "r.io:5000/a/b"), ("r.io:5000/a", "r.io:5000/a"), ("a@sha256:1", "a")):
            self.assertEqual(images.repo_of(ref), repo)


class SetImage(unittest.TestCase):
    def swap(self, text, old="shop:1.4", new="shop:1.5"):
        with tempfile.TemporaryDirectory() as d:
            p = project.Project.__new__(project.Project)
            p.sources = [Path(d) / "c.yml"]
            p.sources[0].write_text(text, encoding="utf-8")
            p.set_image(old, new)
            return p.sources[0].read_text(encoding="utf-8")

    def test_styles(self):
        self.assertEqual(self.swap("a:\n  image: shop:1.4   # giữ\n  x: shop:1.4\n"), "a:\n  image: shop:1.5   # giữ\n  x: shop:1.4\n")
        self.assertEqual(self.swap("{ image: 'shop:1.4', b: 1 }"), "{ image: 'shop:1.5', b: 1 }")
        self.assertEqual(self.swap("image: shop:1.4\nimage: shop:1.40\nimage: myshop:1.4\n"), "image: shop:1.5\nimage: shop:1.40\nimage: myshop:1.4\n")

    def test_variable_refused(self):
        with self.assertRaises(Fail):
            self.swap("image: shop:${TAG}\n")


class Yaml(unittest.TestCase):
    base = {"name": "shop", "env": "prod", "postgres": None, "redis": {"memory": "256m"}, "services": {
        "api": {"image": "a:1", "domain": "a.com", "port": 5000, "replicas": 3, "balance": "least_conn", "max_upload": "5m",
                "health": "/h", "headers": {"security": False, "require": {"X-Api-Key": "env:GATE"}}},
        "worker": {"image": "a:1", "command": "yarn w", "env": {"PG": "${DB_PASSWORD}", "ON": True}},
        "web": {"static": "./dist", "domain": ["b.com", "www.b.com"], "spa": True}}}

    def build(self, **svc):
        doc = json.loads(json.dumps(self.base))
        doc["services"]["api"].update(svc)
        return yamlproj.build(doc, "external-network", "/data")

    def test_output_passes_own_checks(self):
        model, extra, secrets = self.build()
        self.assertEqual((model["name"], secrets), ("shop-prod", ["DB_PASSWORD", "REDIS_PASSWORD"]))
        api = model["services"]["api"]
        self.assertEqual(api["labels"], {L.LOADBALANCE: "least_conn;", L.MAX_UPLOAD: "5m", L.HEALTH: "/h",
                                         L.SECURITY: "false", L.REQUIRE: "X-Api-Key=env:GATE"})
        self.assertEqual(api["environment"]["DB_HOST"], "db")
        self.assertNotIn("networks", model["services"]["db"])
        self.assertNotIn("networks", model["services"]["worker"])
        self.assertEqual(model["services"]["worker"]["environment"]["ON"], "true")
        self.assertIn("/index.html;", extra["web.nginx.conf"])
        # Chuyển sang dạng "docker compose config" trả về rồi cho qua check.
        for s in model["services"].values():
            s["networks"] = s.get("networks", {"default": None})
            s["volumes"] = [{"type": "bind"}] if s.get("volumes") else []
        model["networks"]["default"] = {"name": "shop-prod_default"}
        self.assertEqual(check.lint(model, "external-network", {"GATE": KEY}), [])

    def test_mistakes(self):
        for bad in ({"replica": 2}, {"port": None}, {"domain": "a b"}, {"balance": "fast"}, {"replicas": "3"},
                    {"memory": "lots"}, {"cpu": "x"}, {"static": "./x"}, {"headers": {"requires": {}}}, {"ssl": "maybe"}, {"domain": None}):
            with self.assertRaises(Fail, msg=bad):
                self.build(**bad)

    def test_hint(self):
        with self.assertRaisesRegex(Fail, 'có phải "replicas"'):
            self.build(replica=2)


class Update(unittest.TestCase):
    def tags(self, *names):
        return mock.patch.object(update, "fetch", lambda *a: json.dumps([{"name": n} for n in names]).encode())

    def test_newest(self):
        with self.tags("v0.9.0", "v0.10.0", "nightly", "v9.0.0-rc1"), mock.patch.object(update, "__version__", "0.9.0"):
            self.assertEqual(update.releases(), ["v0.10.0", "v0.9.0"])      # so theo số, không theo chữ
            self.assertEqual(update.newer(), "v0.10.0")
        with self.tags("v0.9.0"), mock.patch.object(update, "__version__", "1.0.0"):
            self.assertIsNone(update.newer())
        with self.tags():
            self.assertIsNone(update.newer())

    def test_bad_answer(self):
        with mock.patch.object(update, "fetch", lambda *a: b'{"message": "x"}'), self.assertRaises(Fail):
            update.releases()

    def pack(self, name, **kw):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            m = tarfile.TarInfo(name)
            for k, v in kw.items():
                setattr(m, k, v)
            m.size = 0 if kw else 2
            t.addfile(m, io.BytesIO(b"hi"))
        return buf.getvalue()

    def test_unpack(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "x"
            dest.mkdir()
            update.unpack(self.pack("docker-tuggo-0.2.0/lib/a.py"), dest)
            self.assertEqual((dest / "lib/a.py").read_bytes(), b"hi")
            for bad in (self.pack("r/../../evil"), self.pack("/etc/evil"),
                        self.pack("r/link", type=tarfile.SYMTYPE, linkname="/etc/passwd"), b"not a tar"):
                with self.assertRaises(Fail):
                    update.unpack(bad, dest)
            self.assertEqual([p.name for p in Path(d).iterdir()], ["x"])

    def test_verify(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "lib/tuggo").mkdir(parents=True)
            (d / "install.sh").write_text("")
            (d / "tuggo").write_text("print('0.3.0')")
            with self.assertRaisesRegex(Fail, "chưa có lệnh update"):
                update.verify(d, "v0.3.0")
            (d / "lib/tuggo/update.py").write_text("")
            update.verify(d, "v0.3.0")
            with self.assertRaisesRegex(Fail, "__version__"):
                update.verify(d, "v0.4.0")
            (d / "tuggo").write_text("def")
            with self.assertRaisesRegex(Fail, "không chạy được"):
                update.verify(d, "v0.3.0")


if __name__ == "__main__":
    unittest.main()
