"""tuggo new: tạo dự án từ mẫu."""
import os
import re
import secrets
from pathlib import Path

from .common import APPS, CODE, DATA, Fail, config
from .labels import parse_path

SLUG_RE = re.compile(r"[a-z][a-z0-9-]{0,40}")
DOMAIN_RE = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


def render(text, values, flags):
    for name, on in flags.items():
        text = re.sub(rf"^\{{\{{#{name}\}}\}}\n(.*?)^\{{\{{/{name}\}}\}}\n", r"\1" if on else "", text, flags=re.S | re.M)
        text = re.sub(rf"^\{{\{{\^{name}\}}\}}\n(.*?)^\{{\{{/{name}\}}\}}\n", "" if on else r"\1", text, flags=re.S | re.M)
    text = re.sub(r"\{\{SECRET\}\}", lambda _: secrets.token_hex(24), text)
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", str(v))
    left = re.search(r"\{\{.*?\}\}", text)
    if left:
        raise Fail(f"Mẫu còn chỗ chưa điền: {left[0]}")
    return text


def new(name, env, domain, static=False, spa=False, image=None, port=5000, replicas=1,
        redis=False, worker=None, directory=None, health=None, yaml=False):
    if not SLUG_RE.fullmatch(name) or not SLUG_RE.fullmatch(env):
        raise Fail("Tên dự án và môi trường chỉ gồm chữ thường, số và dấu gạch ngang, bắt đầu bằng chữ.")
    domain = domain.lower()
    if not DOMAIN_RE.fullmatch(domain):
        raise Fail(f"Domain không hợp lệ: {domain}")
    if not static and not image:
        raise Fail("Thiếu --image (hoặc dùng --static cho web tĩnh).")
    if image and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*", image):
        raise Fail(f"Tên image không hợp lệ: {image}")
    if not 1 <= port <= 65535 or not 1 <= replicas <= 50:
        raise Fail("Cổng hoặc số bản sao không hợp lệ.")
    if worker and re.search(r"[\n\r]", worker):
        raise Fail("Lệnh worker phải nằm trên một dòng.")
    if health:
        try:
            parse_path(health)
        except ValueError as e:
            raise Fail(f"--health: {e}")
    project = f"{name}-{env}"
    dest = Path(directory).resolve() if directory else APPS / project
    kind = "yaml" if yaml else "static" if static else "api"
    files = {"docker-compose.yml": ("docker-compose.yml", 0o644)}
    files.update({"nginx.conf": ("nginx.conf", 0o644)} if static else {".env": ("env", 0o600)})
    if yaml:
        files = {"tuggo.yml": ("tuggo.yml", 0o644)}
        if any((dest / f).exists() for f in ("docker-compose.yml", "compose.yml", "compose.yaml")):
            raise Fail(f"{dest} đã có file compose; một thư mục chỉ dùng một trong hai kiểu.")
    # Không bao giờ ghi đè: .env đang có chứa mật khẩu của DB đang chạy.
    for f in files:
        if (dest / f).exists():
            raise Fail(f"{dest / f} đã có, không ghi đè.")
    if not static and (DATA / project).exists():
        raise Fail(f"{DATA / project} đã có dữ liệu của lần trước; mật khẩu mới sẽ không khớp. "
                   "Hãy đổi tên hoặc dọn thư mục đó trước.")
    values = {"NAME": name, "ENV": env, "HEALTH": health or "", "PROJECT": project, "DOMAIN": domain, "IMAGE": image or "", "PORT": port, "REPLICAS": replicas,
              "WORKER": '"' + (worker or "").replace("\\", "\\\\").replace('"', '\\"') + '"',
              "DATA": DATA / project, "NETWORK": config()["NETWORK"], "DBNAME": name.replace("-", "_"),
              "NODE_ENV": "production" if env in ("prod", "production") else "development"}
    flags = {"redis": redis, "worker": bool(worker), "spa": spa, "health": bool(health), "static": static}
    dest.mkdir(parents=True, exist_ok=True)
    for out, (src, mode) in files.items():
        text = render((CODE / "templates" / kind / src).read_text(encoding="utf-8"), values, flags)
        fd = os.open(dest / out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    if static:
        site = dest / "site"
        if not site.exists():
            site.mkdir()
            (site / "index.html").write_text(f"<!doctype html><meta charset=utf-8><h1>{domain}</h1>\n", encoding="utf-8")
    return dest
