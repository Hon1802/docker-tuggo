"""Đường dẫn, server.conf và các hàm dùng chung."""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("TUGGO_ROOT", "/opt/tuggo"))
CODE = Path(__file__).resolve().parents[2]
APPS = ROOT / "apps"
DATA = ROOT / "data"
BACKUPS = ROOT / "backups"
PROXY = ROOT / "proxy"
VHOST_D = PROXY / "vhost.d"
TUGGO_D = PROXY / "tuggo.d"
CERTS = PROXY / "certs"
STATE = PROXY / "state.json"
LOCK = PROXY / ".lock"
CONF = ROOT / "server.conf"

PROXY_CONTAINER = "nginx-proxy"
ACME_CONTAINER = "nginx-acme"

DEFAULTS = {
    "ACME_EMAIL": "",
    "ACME_CA_URI": "https://acme-v02.api.letsencrypt.org/directory",
    "NETWORK": "external-network",
    "DEFAULT_MAX_UPLOAD": "100m",
    "DEFAULT_TIMEOUT": "60s",
    "TRUST_DOWNSTREAM_PROXY": "false",
    "BACKUP_TIME": "02:30",
    "BACKUP_KEEP_DAYS": "7",
    "DISK_WARN_PERCENT": "85",
    "NGINX_PROXY_IMAGE": "nginxproxy/nginx-proxy:1.11.9-alpine",
    "ACME_IMAGE": "nginxproxy/acme-companion:2.8.4",
    "UPDATE_REPO": "Hon1802/docker-tuggo",
}


class Fail(Exception):
    """Lỗi có thông báo rõ ràng cho người dùng, không cần traceback."""


def parse_env(text):
    """Đọc định dạng .env giống Docker Compose ở các trường hợp thông dụng."""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key):
            continue
        val = val.strip()
        if val[:1] in ("'", '"') and val.find(val[0], 1) > 0:
            val = val[1:val.find(val[0], 1)]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].rstrip()
        out[key] = val
    return out


def read_env_file(path):
    try:
        return parse_env(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError):
        return {}


def config():
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in read_env_file(CONF).items() if v != ""})
    return cfg


def write_atomic(path, content, mode=0o600):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def run(args, check=True, input=None, timeout=120, **kw):
    try:
        p = subprocess.run(args, input=input, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, **kw)
    except FileNotFoundError:
        raise Fail(f"Không tìm thấy lệnh: {args[0]}")
    except subprocess.TimeoutExpired:
        raise Fail(f"Quá {timeout}s chưa xong: {' '.join(args[:4])}")
    if check and p.returncode != 0:
        raise Fail(f"Lệnh lỗi: {' '.join(args[:6])}\n{(p.stderr or p.stdout).strip()}")
    return p


def docker(*args, **kw):
    return run(["docker", *args], **kw)


def inspect_all(running_only=False):
    ids = docker("ps", "-q", "--no-trunc", *([] if running_only else ["-a"])).stdout.split()
    if not ids:
        return []
    # Container có thể bị xóa giữa hai lệnh: inspect báo lỗi nhưng vẫn in phần còn lại.
    p = docker("inspect", "--type", "container", *ids, check=False)
    try:
        return json.loads(p.stdout or "[]")
    except ValueError:
        raise Fail(f"docker inspect lỗi: {p.stderr.strip()}")


def container_env(c):
    out = {}
    for item in (c.get("Config") or {}).get("Env") or []:
        k, _, v = item.partition("=")
        out[k] = v
    return out


def container_labels(c):
    return (c.get("Config") or {}).get("Labels") or {}


def container_name(c):
    return c.get("Name", "").lstrip("/")


def is_running(name):
    p = docker("inspect", "-f", "{{.State.Running}}", name, check=False)
    return p.returncode == 0 and p.stdout.strip() == "true"


def require_root():
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise Fail("Lệnh này cần quyền root, hãy chạy bằng sudo.")


def confirm(question, assume_yes=False):
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes", "c", "co", "có")


def ok(msg):
    print(f"  [OK]   {msg}")


def warn(msg):
    print(f"  [CẢNH BÁO] {msg}")


def bad(msg):
    print(f"  [LỖI]  {msg}")
