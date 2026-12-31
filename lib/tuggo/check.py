"""tuggo check: đọc file compose, báo lỗi trước khi chạy."""
import json
import re
from pathlib import Path

from . import labels as L
from .common import APPS, config, docker, read_env_file

DB_RE = re.compile(r"(^|/)(postgres|postgis|mysql|mariadb|mongo|redis|valkey|pgbouncer)(:|@|$)")
SECRET_NAME_RE = re.compile(r"PASSWORD|SECRET|TOKEN|JWT|PRIVATE|_KEY", re.I)
LOCAL = ("127.0.0.1", "::1")


def network_exists():
    return docker("network", "inspect", config()["NETWORK"], check=False).returncode == 0


def lint(model, network, dotenv=None, has_network=True):
    """Trả về [(mức, service, thông báo)], mức là 'error' hoặc 'warn'."""
    out = []
    dotenv = dotenv or {}
    services = model.get("services") or {}
    nets = model.get("networks") or {}
    shared = {k for k, v in nets.items() if ((v or {}).get("name") or k) == network}
    if shared and not has_network:
        out.append(("error", "", f"mạng {network} chưa có trên server, hãy chạy tuggo init"))
    on_shared = {n for n, s in services.items() if shared & set(s.get("networks") or {})}

    for name, s in services.items():
        def err(m, name=name):
            out.append(("error", name, m))

        def warn(m, name=name):
            out.append(("warn", name, m))

        env = {k: v for k, v in (s.get("environment") or {}).items() if v is not None}
        labels = {k: str(v) for k, v in (s.get("labels") or {}).items()}
        image = s.get("image") or ""
        ports = s.get("ports") or []
        is_db = bool(DB_RE.search(image))
        replicas = s.get("scale") or (s.get("deploy") or {}).get("replicas") or 1
        public = [p for p in ports if p.get("published") and p.get("host_ip") not in LOCAL]
        host = str(env.get("VIRTUAL_HOST", "")).strip()

        if is_db:
            if name in on_shared:
                err(f"database/cache không được nối vào {network}, dự án khác sẽ thấy nó")
            if public:
                err(f"cổng {public[0]['published']} mở ra internet; bỏ ports hoặc dùng 127.0.0.1:")
            if not any(v.get("type") in ("bind", "volume") for v in s.get("volumes") or []):
                err("không có volume, xóa container là mất dữ liệu")
            if re.search(r"(^|/)(postgres|postgis)(:|@|$)", image):
                if L.BACKUP not in labels:
                    warn(f"chưa bật backup, thêm label {L.BACKUP}: postgres")
                if env.get("POSTGRES_HOST_AUTH_METHOD") == "trust":
                    err("POSTGRES_HOST_AUTH_METHOD=trust cho phép vào DB không cần mật khẩu")
            if re.search(r"(^|/)(redis|valkey)(:|@|$)", image):
                cmd = json.dumps([s.get("command"), s.get("entrypoint")])
                if "requirepass" not in cmd and ".conf" not in cmd and "aclfile" not in cmd:
                    warn("Redis không có mật khẩu (biến REDIS_PASSWORD không có tác dụng với image này)")
        elif public:
            warn(f"cổng {public[0]['published']} mở thẳng ra internet, không qua SSL và bỏ qua ufw")

        if replicas > 1:
            if s.get("container_name"):
                err("có nhiều bản sao thì không được đặt container_name")
            if any(p.get("published") and "-" not in str(p["published"]) for p in ports):
                err("có nhiều bản sao thì không được map cổng cố định ra host")

        if host:
            if name not in on_shared:
                err(f"có VIRTUAL_HOST nhưng không nối vào mạng {network} nên domain không truy cập được")
            if not env.get("VIRTUAL_PORT") and len(s.get("expose") or []) != 1:
                warn("nên khai báo VIRTUAL_PORT; thiếu nó nginx-proxy có thể chọn sai cổng")
            le = {h.strip() for h in str(env.get("LETSENCRYPT_HOST", "")).split(",") if h.strip()}
            missing = [h.strip() for h in host.split(",")
                       if h.strip() and h.strip() not in le and h.strip()[0] not in "~*"]
            if missing and env.get("HTTPS_METHOD") != "nohttps":
                warn(f"{', '.join(missing)} chưa có trong LETSENCRYPT_HOST nên sẽ không có SSL")
        elif any(k.startswith(L.PREFIX) and k not in L.NOT_PROXY for k in labels):
            err("label tuggo.* không có tác dụng vì service không có VIRTUAL_HOST")

        merged = {**{k: str(v) for k, v in env.items()}, **{k: v for k, v in dotenv.items() if v}}
        for m in L.parse(labels, merged.get, "100m", "60s").errors:
            err(m)
        if labels.get(L.BACKUP, "postgres") != "postgres":
            err(f'{L.BACKUP}: hiện chỉ hỗ trợ "postgres"')
        lb = labels.get(L.LOADBALANCE)
        if lb is not None and not L.LOADBALANCE_RE.fullmatch(lb.replace("$$", "$")):
            err(f'{L.LOADBALANCE}: "{lb}" không hợp lệ, ví dụ đúng: "least_conn;" (có dấu chấm phẩy). '
                "Giá trị sai làm nginx của cả server không cập nhật được")

        if name in on_shared:
            for other in sorted(on_shared - {name}):
                if any(re.search(rf"(^|//|@){re.escape(other)}(:|/|$)", str(v)) for v in env.values()):
                    warn(f'gọi service bằng tên ngắn "{other}" trên mạng chung, có thể trúng dự án khác; '
                         "hãy đặt alias riêng ở mạng default")
        if not s.get("restart") and not ((s.get("deploy") or {}).get("restart_policy")):
            warn("thiếu restart: unless-stopped, server khởi động lại thì service không tự chạy")
        if image and not image.startswith("sha256:") and "@" not in image:
            tag = image.rsplit("/", 1)[-1].partition(":")[2]
            if tag in ("", "latest"):
                warn(f"image {image} dùng latest nên không quay lui được")
    return out


def shared_secrets(directory, dotenv, apps=APPS):
    """Tên biến bí mật có giá trị trùng với dự án khác. Không trả về giá trị."""
    mine = {v: k for k, v in dotenv.items() if len(v) >= 8 and SECRET_NAME_RE.search(k)}
    out = []
    for f in sorted(Path(apps).glob("*/.env")):
        if f.parent.resolve() == Path(directory).resolve():
            continue
        for k, v in read_env_file(f).items():
            if v in mine and SECRET_NAME_RE.search(k):
                out.append(("warn", "", f"{mine[v]} trùng giá trị với {k} của {f.parent.name}, nên đặt khóa riêng"))
    return out


def check(project):
    dotenv = read_env_file(project.dir / ".env")
    return (lint(project.model, config()["NETWORK"], dotenv, network_exists())
            + shared_secrets(project.dir, dotenv))
