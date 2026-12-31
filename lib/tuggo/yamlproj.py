"""tuggo.yml -> .tuggo/compose.yml. Kết quả dùng đúng các label như compose viết tay."""
import difflib
import re
from pathlib import Path

from . import labels as L
from .common import CODE, DATA, Fail, config, read_env_file, write_atomic

FILE = "tuggo.yml"
OUT = ".tuggo/compose.yml"
TOP = {"name", "env", "postgres", "redis", "services"}
PG = {"version", "memory", "cpu", "backup", "database"}
RD = {"memory", "cpu"}
SVC = {"image", "domain", "path", "port", "replicas", "balance", "max_upload", "timeout", "health", "cpu",
       "memory", "command", "env_file", "env", "volumes", "headers", "static", "spa", "ssl"}
HEAD = {"security", "require", "inject"}
BALANCE = {"round_robin": None, "least_conn": "least_conn;", "ip_hash": "ip_hash;"}
SLUG = re.compile(r"[a-z][a-z0-9-]{0,40}")


def load_yaml(text):
    try:
        import yaml
    except ImportError:
        raise Fail("Thiếu thư viện đọc YAML, hãy chạy: tuggo init")
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Fail(f"{FILE} sai cú pháp: {e}")


def keys(where, d, allowed):
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise Fail(f"{FILE}: {where} phải là nhóm khai báo dạng khóa: giá trị")
    for k in d:
        if k not in allowed:
            near = difflib.get_close_matches(str(k), allowed, 1)
            raise Fail(f'{FILE}: {where} không có mục "{k}"' + (f', có phải "{near[0]}"?' if near else
                       f". Các mục hợp lệ: {', '.join(sorted(allowed))}"))
    return d


def memory(where, v):
    if not re.fullmatch(r"[1-9][0-9]{0,6}[kmgKMG]", str(v)):
        raise Fail(f'{FILE}: {where}: "{v}" không hợp lệ, viết dạng 512m hoặc 1g')
    return str(v).lower()


def limits(cpu, mem):
    try:
        ok = 0 < float(cpu) <= 512
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise Fail(f'{FILE}: cpu "{cpu}" không hợp lệ, viết dạng 0.5 hoặc 2')
    return {"resources": {"limits": {"cpus": str(cpu), "memory": mem}}}


def build(doc, network, data_root):
    """Trả về (model compose, {file phụ: nội dung}, [biến mật khẩu cần có])."""
    doc = keys("file", doc, TOP)
    name, env = str(doc.get("name", "")), str(doc.get("env", "prod"))
    if not SLUG.fullmatch(name) or not SLUG.fullmatch(env):
        raise Fail(f"{FILE}: name và env chỉ gồm chữ thường, số, dấu gạch ngang và bắt đầu bằng chữ")
    project = f"{name}-{env}"
    services, extra, secrets, base_env, depends = {}, {}, [], {}, {}

    if "postgres" in doc:
        pg = keys("postgres", doc["postgres"], PG)
        mem = memory("postgres.memory", pg.get("memory", "1g"))
        db = str(pg.get("database", name.replace("-", "_")))
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", db):
            raise Fail(f"{FILE}: postgres.database không hợp lệ: {db}")
        version = str(pg.get("version", 16))
        if not re.fullmatch(r"1[3-7](\.\d+)?(-alpine)?", version):
            raise Fail(f"{FILE}: postgres.version hỗ trợ 13 đến 17, nhận được {version}")
        secrets.append("DB_PASSWORD")
        base_env.update({"DB_HOST": "db", "DB_PORT": "5432", "DB_USERNAME": db,
                         "DB_PASSWORD": "${DB_PASSWORD}", "DB_DATABASE": db})
        services["db"] = {
            "image": f"postgres:{version}", "restart": "unless-stopped", "shm_size": "256m",
            "environment": {"POSTGRES_USER": db, "POSTGRES_PASSWORD": "${DB_PASSWORD}", "POSTGRES_DB": db},
            "volumes": [f"{data_root}/{project}/postgres:/var/lib/postgresql/data"],
            "healthcheck": {"test": ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB"],
                            "interval": "5s", "timeout": "5s", "retries": 20},
            "deploy": limits(pg.get("cpu", 1), mem)}
        if pg.get("backup", True):
            services["db"]["labels"] = {L.BACKUP: "postgres"}
        depends["db"] = {"condition": "service_healthy"}
    if "redis" in doc:
        rd = keys("redis", doc["redis"], RD)
        mem = memory("redis.memory", rd.get("memory", "256m"))
        unit = {"k": 1, "m": 1024, "g": 1024 * 1024}[mem[-1]]
        secrets.append("REDIS_PASSWORD")
        base_env.update({"REDIS_HOST": "redis", "REDIS_PORT": "6379", "REDIS_PASSWORD": "${REDIS_PASSWORD}"})
        services["redis"] = {
            "image": "redis:7-alpine", "restart": "unless-stopped",
            "environment": {"REDISCLI_AUTH": "${REDIS_PASSWORD}"},
            # Container cần nhiều hơn maxmemory để ghi AOF mà không bị hệ thống giết.
            "command": ["sh", "-c", 'exec redis-server --requirepass "$$REDISCLI_AUTH" --appendonly yes '
                                    f"--maxmemory {mem}b --maxmemory-policy noeviction"],
            "volumes": [f"{data_root}/{project}/redis:/data"],
            "healthcheck": {"test": ["CMD-SHELL", "redis-cli ping | grep -q PONG"],
                            "interval": "5s", "timeout": "5s", "retries": 20},
            "deploy": limits(rd.get("cpu", 0.5), f"{int(mem[:-1]) * unit * 3 // 2}k")}
        depends["redis"] = {"condition": "service_healthy"}

    if not isinstance(doc.get("services"), dict) or not doc["services"]:
        raise Fail(f"{FILE}: chưa khai báo services")
    shared = False
    for sname, raw in doc["services"].items():
        where = f"services.{sname}"
        if not SLUG.fullmatch(str(sname)) or sname in ("db", "redis"):
            raise Fail(f"{FILE}: tên service không dùng được: {sname}")
        s = keys(where, raw, SVC)
        out = {"restart": "unless-stopped"}
        labels, envs = {}, {}
        static = s.get("static")
        if bool(static) == bool(s.get("image")):
            raise Fail(f"{FILE}: {where} cần đúng một trong hai mục image hoặc static")
        if static:
            conf = f"{sname}.nginx.conf"
            from .new import render
            extra[conf] = render((CODE / "templates/static/nginx.conf").read_text(encoding="utf-8"), {},
                                 {"spa": bool(s.get("spa"))})
            out["image"] = "nginx:1.28-alpine"
            out["volumes"] = [f"{static}:/usr/share/nginx/html:ro",
                              f"./.tuggo/{conf}:/etc/nginx/conf.d/default.conf:ro"]
            port = 80
        else:
            out["image"] = str(s["image"])
            envs.update(base_env)
            port = s.get("port")
            if s.get("env_file", ".env"):
                out["env_file"] = s.get("env_file", ".env")
            if depends:
                out["depends_on"] = dict(depends)
            if s.get("volumes"):
                out["volumes"] = s["volumes"]
        if s.get("command"):
            out["command"] = s["command"]
        for k, v in keys(f"{where}.env", s.get("env"), s.get("env") or {}).items():
            envs[str(k)] = "" if v is None else (str(v).lower() if isinstance(v, bool) else str(v))
        replicas = s.get("replicas", 1)
        if not isinstance(replicas, int) or not 1 <= replicas <= 50:
            raise Fail(f"{FILE}: {where}.replicas phải là số từ 1 đến 50")
        out["deploy"] = limits(s.get("cpu", 0.5), memory(f"{where}.memory", s.get("memory", "64m" if static else "512m")))
        if replicas > 1:
            out["deploy"]["replicas"] = replicas

        web_only = [k for k in ("path", "balance", "max_upload", "timeout", "headers", "ssl") if k in s]
        if s.get("domain"):
            shared = True
            domains = s["domain"] if isinstance(s["domain"], list) else [s["domain"]]
            from .new import DOMAIN_RE
            for d in domains:
                if not DOMAIN_RE.fullmatch(str(d)):
                    raise Fail(f"{FILE}: {where}.domain không hợp lệ: {d}")
            if not isinstance(port, int) or not 1 <= port <= 65535:
                raise Fail(f"{FILE}: {where} có domain nên cần port, là cổng ứng dụng nghe trong container")
            envs.update({"VIRTUAL_HOST": ",".join(domains), "VIRTUAL_PORT": str(port)})
            if s.get("path"):
                envs["VIRTUAL_PATH"] = str(s["path"])
            ssl = s.get("ssl", True)
            if ssl not in (True, False, "test"):
                raise Fail(f"{FILE}: {where}.ssl chỉ nhận true, false hoặc test")
            if ssl:
                envs["LETSENCRYPT_HOST"] = ",".join(domains)
            else:
                envs["HTTPS_METHOD"] = "nohttps"
            if ssl == "test":
                envs["LETSENCRYPT_TEST"] = "true"
            if s.get("balance", "round_robin") not in BALANCE:
                raise Fail(f"{FILE}: {where}.balance chỉ nhận {', '.join(BALANCE)}")
            if BALANCE[s.get("balance", "round_robin")]:
                labels[L.LOADBALANCE] = BALANCE[s["balance"]]
            for k, label in (("max_upload", L.MAX_UPLOAD), ("timeout", L.TIMEOUT), ("health", L.HEALTH)):
                if k in s:
                    labels[label] = str(s[k])
            h = keys(f"{where}.headers", s.get("headers"), HEAD)
            if "security" in h:
                labels[L.SECURITY] = str(h["security"]).lower()
            for k, label in (("require", L.REQUIRE), ("inject", L.INJECT)):
                if h.get(k):
                    labels[label] = ",".join(f"{n}={v}" for n, v in keys(f"{where}.headers.{k}", h[k], h[k]).items())
            out["networks"] = {"default": {"aliases": [f"{project}-{sname}"]}, network: None}
        elif web_only:
            raise Fail(f"{FILE}: {where} có {', '.join(web_only)} nhưng thiếu domain")
        elif "health" in s:
            raise Fail(f"{FILE}: {where}.health chỉ dùng cho service có domain")
        if envs:
            out["environment"] = envs
        if labels:
            out["labels"] = labels
        services[str(sname)] = out

    model = {"name": project, "services": services}
    if shared:
        model["networks"] = {network: {"external": True, "name": network}}
    return model, extra, secrets


def generate(directory):
    directory = Path(directory)
    doc = load_yaml((directory / FILE).read_text(encoding="utf-8"))
    model, extra, secrets = build(doc, config()["NETWORK"], DATA)
    from .project import new_env_password
    env = directory / ".env"
    for key in secrets:
        store = DATA / model["name"] / ("postgres" if key == "DB_PASSWORD" else "redis")
        if not read_env_file(env).get(key) and store.exists() and any(store.iterdir()):
            raise Fail(f"{store} đã có dữ liệu nhưng {key} không có trong .env. "
                       "Hãy điền lại mật khẩu cũ; mật khẩu mới sẽ không vào được dữ liệu này.")
        new_env_password(env, key)
    if not env.exists():
        write_atomic(env, "# Biến môi trường của dự án. Không đưa file này vào git.\n", 0o600)
    import yaml
    out = directory / OUT
    out.parent.mkdir(exist_ok=True)
    for f, text in extra.items():
        path = out.parent / f
        # Ghi tại chỗ vì file được mount riêng vào container.
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            path.chmod(0o644)
    write_atomic(out, f"# Sinh từ {FILE}, đừng sửa tay.\n"
                 + yaml.safe_dump(model, sort_keys=False, allow_unicode=True), 0o644)
    return model
