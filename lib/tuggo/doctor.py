"""tuggo doctor và tuggo status."""
import ipaddress
import re
import shutil
import socket
import subprocess
import time
import urllib.request

from . import __version__
from . import backup as B
from .agent import load_state, nginx_test
from .check import DB_RE, LOCAL
from .common import (ACME_CONTAINER, BACKUPS, CERTS, PROXY_CONTAINER, ROOT, Fail, config, container_env,
                     container_labels, container_name, docker, inspect_all, is_running, run)
from .update import newer


def cert_days(host):
    f = CERTS / f"{host}.crt"
    if not f.exists():
        return None
    try:
        p = subprocess.run(["openssl", "x509", "-noout", "-enddate", "-in", str(f)], capture_output=True, text=True)
        end = p.stdout.strip().partition("=")[2]
        import ssl
        return int((ssl.cert_time_to_seconds(end) - time.time()) // 86400)
    except (OSError, ValueError):
        return None


def public_ip():
    for url in ("https://checkip.amazonaws.com", "https://api.ipify.org"):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return str(ipaddress.ip_address(r.read(64).decode().strip()))
        except (OSError, ValueError):
            continue
    return None


def my_ips():
    return set(run(["hostname", "-I"], check=False).stdout.split()) | ({public_ip()} - {None})


def resolve(host):
    try:
        return {a[4][0] for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except OSError:
        return set()


def exposed_ports(c):
    out = []
    for port, binds in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items():
        out += [f"{b['HostPort']}->{port}" for b in binds or [] if b.get("HostIp") not in LOCAL]
    return out


def plain_host(h):
    return not h.startswith("~") and "*" not in h


def doctor():
    """Trả về [(mức, thông báo)] với mức ok/warn/error."""
    out = []

    def add(level, msg):
        out.append((level, msg))

    cfg = config()
    if docker("info", check=False).returncode != 0:
        return [("error", "Docker không chạy")]
    add("ok", "Docker đang chạy")
    if docker("network", "inspect", cfg["NETWORK"], check=False).returncode != 0:
        add("error", f"Chưa có mạng {cfg['NETWORK']}")
    for name in (PROXY_CONTAINER, ACME_CONTAINER):
        up = is_running(name)
        add("ok" if up else "error", f"{name} {'đang chạy' if up else 'không chạy'}")
    for unit in ("tuggo-agent.service", "tuggo-backup.timer"):
        up = run(["systemctl", "is-active", unit], check=False).stdout.strip() == "active"
        add("ok" if up else "error", f"{unit} {'đang chạy' if up else 'không chạy'}")
    if run(["systemctl", "is-failed", "tuggo-backup.service"], check=False).stdout.strip() == "failed":
        add("error", "Lần backup tự động gần nhất bị lỗi, xem: journalctl -u tuggo-backup")

    state = load_state()
    if is_running(PROXY_CONTAINER):
        err = nginx_test()
        add("error" if err else "ok", f"nginx từ chối cấu hình, mọi thay đổi mới bị chặn: {err}" if err
            else "Cấu hình nginx hợp lệ")
    for e in state.get("errors", []):
        add("error", f"{e['container']}: {e['message']}" if e["container"] else e["message"])

    hosts = [h for h in state.get("hosts", {}) if plain_host(h)]
    if hosts:
        mine = my_ips()
        for h in hosts:
            ips = resolve(h)
            if not ips:
                add("error", f"{h}: DNS chưa trỏ đi đâu, chưa thể cấp SSL")
            elif not ips & mine:
                add("warn", f"{h}: DNS trỏ tới {', '.join(sorted(ips))}, không phải server này "
                            "(bình thường nếu dùng Cloudflare)")
            days = cert_days(h)
            if days is None:
                add("warn", f"{h}: chưa có SSL, xem: docker logs {ACME_CONTAINER}")
            elif days < 14:
                add("error", f"{h}: SSL chỉ còn {days} ngày, tự gia hạn có thể đang lỗi")
            else:
                add("ok", f"{h}: SSL còn {days} ngày")

    containers = inspect_all(running_only=True)
    for c in containers:
        name, image = container_name(c), (c.get("Config") or {}).get("Image", "")
        ports = exposed_ports(c)
        is_db = bool(DB_RE.search(image))
        if is_db and ports:
            add("error", f"{name}: database/cache mở ra internet ở cổng {', '.join(ports)}")
        elif ports and name != PROXY_CONTAINER:
            add("warn", f"{name}: cổng {', '.join(ports)} mở thẳng ra internet, không qua proxy và ufw")
        if is_db and cfg["NETWORK"] in ((c.get("NetworkSettings") or {}).get("Networks") or {}):
            add("warn", f"{name}: database/cache nằm trên mạng chung {cfg['NETWORK']}")
        if re.search(r"(^|/)(redis|valkey)(:|@|$)", image):
            # Xóa REDISCLI_AUTH để chắc chắn đang thử không có mật khẩu.
            p = docker("exec", "-e", "REDISCLI_AUTH=", name, "redis-cli", "ping", check=False)
            if "PONG" in p.stdout:
                add("error" if ports else "warn", f"{name}: Redis vào được không cần mật khẩu")
        if container_env(c).get("POSTGRES_HOST_AUTH_METHOD") == "trust":
            add("error", f"{name}: Postgres không kiểm tra mật khẩu")

    for t in B.targets():
        files = list(B.folder(t).glob("*.dump"))
        age = (time.time() - max(f.stat().st_mtime for f in files)) / 3600 if files else None
        label = f"{t['project']}/{t['service']}"
        if age is None:
            add("warn", f"{label}: chưa có bản backup nào, chạy: tuggo backup")
        elif age > 26:
            add("error", f"{label}: backup gần nhất đã {age / 24:.1f} ngày")
        else:
            add("ok", f"{label}: backup gần nhất cách đây {age:.0f} giờ")

    u = shutil.disk_usage(ROOT)
    pct = round(u.used * 100 / u.total)
    add("warn" if pct >= int(cfg["DISK_WARN_PERCENT"]) else "ok", f"Ổ đĩa đã dùng {pct}%")
    try:
        tag = newer(timeout=5)
        add("warn" if tag else "ok", f"Có bản tuggo mới {tag}, cập nhật bằng: tuggo update" if tag
            else f"tuggo {__version__} là bản mới nhất")
    except Fail:
        pass        # không hỏi được GitHub thì không phải lỗi của server
    return out


def status():
    state = load_state()
    running = {}
    for c in inspect_all(running_only=True):
        env = container_env(c)
        for h in env.get("VIRTUAL_HOST", "").split(","):
            if h.strip():
                key = (h.strip(), env.get("VIRTUAL_PATH", "").strip() or "/")
                running[key] = running.get(key, 0) + 1
    rows = [("DOMAIN", "DỰ ÁN", "ĐANG CHẠY", "SSL", "UPLOAD", "TIMEOUT", "HEADER")]
    for h, info in sorted(state.get("hosts", {}).items()):
        days = cert_days(h)
        for path, p in sorted(info["paths"].items()):
            flags = (["security"] if info["security"] else []) + (["BỊ CHẶN"] if p["blocked"] else []) + \
                    [f"require {n}" for n in p["require"]] + [f"inject {n}" for n in p["inject"]]
            rows.append((h + (path if path != "/" else ""), p["project"], str(running.get((h, path), 0)),
                         f"{days} ngày" if days is not None else "chưa có", p["max_upload"], p["timeout"],
                         ", ".join(flags) or "-"))
    if len(rows) == 1:
        print("Chưa có domain nào.")
    else:
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        for r in rows:
            print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    problems = [f"{e['container']}: {e['message']}" if e["container"] else e["message"] for e in state.get("errors", [])]
    if state.get("proxy_error"):
        problems.insert(0, f"nginx từ chối cấu hình, mọi thay đổi mới bị chặn: {state['proxy_error']}")
    if problems:
        print("\nLỗi cấu hình:")
        for p in problems:
            print(f"  - {p}")
    return 1 if problems else 0
