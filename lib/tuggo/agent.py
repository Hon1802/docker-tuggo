"""Theo dõi Docker, biến label tuggo.* thành cấu hình nginx."""
import json
import os
import re
import select
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from . import labels as L
from . import render as R
from .common import (LOCK, PROXY_CONTAINER, STATE, TUGGO_D, VHOST_D, Fail, config,
                     container_env, container_labels, container_name, docker, inspect_all,
                     is_running, read_env_file, write_atomic)

INCLUDE = "include /etc/nginx/tuggo.d/{};"
HOST_RE = re.compile(r"[A-Za-z0-9*][A-Za-z0-9.*_-]{0,252}")
BLAME_RE = re.compile(r"/etc/nginx/tuggo\.d/([^:\s]+):\d+")


def log(msg):
    print(msg, flush=True)


@contextmanager
def locked():
    import fcntl
    with open(LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def make_lookup(c):
    """env:TEN_BIEN: ưu tiên .env cạnh file compose, sau đó tới biến trong container."""
    wd = container_labels(c).get("com.docker.compose.project.working_dir")
    dotenv = read_env_file(Path(wd) / ".env") if wd else {}
    env = container_env(c)
    return lambda name: dotenv.get(name) or env.get(name)


def project_of(c):
    return container_labels(c).get("com.docker.compose.project") or container_name(c)


def desired(containers, cfg):
    """Trả về (files, stubs, hosts, errors). Không đụng tới ổ đĩa hay Docker."""
    owners, errors = {}, []
    # Container mới nhất quyết định: cấu hình của nó phải có trước khi nó chạy.
    for c in sorted(containers, key=lambda c: c.get("Created", "")):
        env = container_env(c)
        labels = container_labels(c)
        name = container_name(c)
        if labels.get("com.docker.compose.oneoff") == "True" and not env.get("VIRTUAL_HOST"):
            continue        # container chạy thử của tuggo deploy
        hosts = [h.strip() for h in env.get("VIRTUAL_HOST", "").split(",") if h.strip()]
        ours = [k for k in labels if k.startswith(L.PREFIX) and k not in L.NOT_PROXY]
        if not hosts:
            if ours:
                why = ("chưa hỗ trợ VIRTUAL_HOST_MULTIPORTS" if env.get("VIRTUAL_HOST_MULTIPORTS")
                       else "container không có VIRTUAL_HOST")
                errors.append({"container": name, "message": f"label tuggo.* không có tác dụng: {why}"})
            continue
        path = env.get("VIRTUAL_PATH", "").strip() or "/"
        for host in hosts:
            if not host.startswith("~") and not HOST_RE.fullmatch(host):
                errors.append({"container": name, "message": f"VIRTUAL_HOST không hợp lệ: {host!r}"})
                continue
            old = owners.get((host, path))
            if old and project_of(old) != project_of(c):
                errors.append({"container": name, "message":
                               f"{host}{path} đang được khai báo ở cả hai dự án "
                               f"{project_of(old)} và {project_of(c)}"})
            owners[(host, path)] = c

    files, stubs, hosts_out, parsed = {}, {}, {}, {}
    for (host, path), c in owners.items():
        cid = c["Id"]
        if cid not in parsed:
            s = parsed[cid] = L.parse(container_labels(c), make_lookup(c),
                                      cfg["DEFAULT_MAX_UPLOAD"], cfg["DEFAULT_TIMEOUT"])
            errors += [{"container": container_name(c), "message": m} for m in s.errors]
        s = parsed[cid]
        key = R.key_for(host, path)
        files[f"{key}.http"] = R.http_conf(key, s)
        files[f"{key}.location"] = R.location_conf(key, s)
        stubs[f"{R.host_file(host)}_{R.sha1(path)}_location"] = INCLUDE.format(f"{key}.location")
        h = hosts_out.setdefault(host, {"security": None, "paths": {}})
        if s.security is not None:      # khai báo false ở bất kỳ đường dẫn nào thì tắt cả domain
            h["security"] = s.security if h["security"] is None else (h["security"] and s.security)
        h["paths"][path] = {
            "project": project_of(c), "max_upload": s.max_upload, "timeout": s.timeout,
            "require": [n for n, _ in s.require], "blocked": s.require_failed,
            "inject": [n for n, _ in s.inject]}
    for host, h in hosts_out.items():
        h["security"] = h["security"] is not False
        key = R.key_for(host)
        files[f"{key}.server"] = R.server_conf(h["security"])
        stubs[R.host_file(host)] = INCLUDE.format(f"{key}.server")
    return files, stubs, hosts_out, errors


def _read(path):
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def ensure_stub(path, line):
    """Giữ nguyên nội dung người dùng hoặc acme-companion đã viết trong vhost.d."""
    current = _read(path) or ""
    if line in current.splitlines():
        return False
    write_atomic(path, current + ("\n" if current and not current.endswith("\n") else "") + line + "\n", 0o644)
    return True


def nginx_test():
    p = docker("exec", PROXY_CONTAINER, "nginx", "-t", check=False)
    if p.returncode == 0:
        return None
    lines = [x for x in (p.stderr + p.stdout).splitlines() if "[emerg]" in x]
    return (lines[-1] if lines else p.stderr.strip()) or "nginx -t lỗi không rõ nguyên nhân"


def refresh():
    """docker-gen sinh lại default.conf (để nhận file mới trong vhost.d)."""
    docker("exec", PROXY_CONTAINER, "sh", "-c", "kill -HUP $(pidof docker-gen)", check=False)
    time.sleep(1)


def safe_content(name):
    return R.NOTE + ("return 503;\n" if name.endswith(".location") else "")


def verify(quarantine, previous=None):
    """Kiểm tra cấu hình; file nào của agent gây lỗi thì lùi lại, trả về lỗi còn sót."""
    previous = previous or {}
    for _ in range(10):
        err = nginx_test()
        if not err:
            docker("exec", PROXY_CONTAINER, "nginx", "-s", "reload", check=False)
            return None
        m = BLAME_RE.search(err)
        if not m or not (TUGGO_D / m[1]).is_file():
            return err
        name = m[1]
        content = _read(TUGGO_D / name) or ""
        old = previous.pop(name, None)
        if content == safe_content(name):
            return err
        quarantine[name] = {"hash": R.sha1(content), "message": err}
        write_atomic(TUGGO_D / name, old if old is not None else safe_content(name))
        log(f"nginx từ chối {name}, đã lùi lại: {err}")
    return nginx_test()


def reconcile(containers=None):
    with locked():
        cfg = config()
        for key, fn in (("DEFAULT_MAX_UPLOAD", L.parse_size), ("DEFAULT_TIMEOUT", L.parse_time)):
            try:
                cfg[key] = fn(cfg[key])
            except ValueError as e:
                raise Fail(f"server.conf: {key}: {e}")
        files, stubs, hosts, errors = desired(
            inspect_all() if containers is None else containers, cfg)
        state = load_state()
        quarantine = state.get("quarantine", {})
        previous, changed = {}, []
        # Ghi file được include trước, dòng include sau: nginx không bao giờ thấy file thiếu.
        for name, content in files.items():
            bad = quarantine.get(name)
            if bad and bad["hash"] == R.sha1(content):
                continue
            quarantine.pop(name, None)
            old = _read(TUGGO_D / name)
            if old != content:
                previous[name] = old
                write_atomic(TUGGO_D / name, content)
                changed.append(name)
        for name, line in stubs.items():
            if ensure_stub(VHOST_D / name, line):
                changed.append(name)
        proxy_error = state.get("proxy_error")
        running = is_running(PROXY_CONTAINER)
        if changed and running:
            refresh()
            proxy_error = verify(quarantine, previous)
        elif not running:
            proxy_error = None
        quarantine = {k: v for k, v in quarantine.items() if k in files}
        errors += [{"container": "", "message": f"cấu hình {k} bị nginx từ chối: {v['message']}"}
                   for k, v in quarantine.items()]
        new_errors = [e for e in errors if e not in state.get("errors", [])]
        for e in new_errors:
            log(f"LỖI {e['container']}: {e['message']}")
        if changed:
            log(f"Đã cập nhật {len(changed)} file cho {len(hosts)} domain")
        save_state(hosts, errors, proxy_error, quarantine)
        return hosts, errors, proxy_error


def save_state(hosts, errors, proxy_error, quarantine):
    write_atomic(STATE, json.dumps({"updated": int(time.time()), "hosts": hosts, "errors": errors,
                                    "proxy_error": proxy_error, "quarantine": quarantine},
                                   ensure_ascii=False, indent=1))


def recheck():
    """Chạy sau khi container đã ổn định: bắt lỗi do dự án khác hoặc sửa tay gây ra."""
    if not is_running(PROXY_CONTAINER):
        return
    with locked():
        state = load_state()
        err = nginx_test()
        if err != state.get("proxy_error"):
            log(f"NGINX LỖI: {err}" if err else "nginx đã hết lỗi")
            save_state(state.get("hosts", {}), state.get("errors", []), err, state.get("quarantine", {}))


def _safe(fn):
    try:
        fn()
    except Fail as e:
        log(f"LỖI: {e}")


def event_stream():
    """Nối thẳng vào Docker socket. Chạy "docker events" sẽ giữ thêm ~30 MB RAM suốt ngày."""
    host = os.environ.get("DOCKER_HOST", "")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(30)
        sock.connect(host[7:] if host.startswith("unix://") else "/var/run/docker.sock")
        filters = quote(json.dumps({"type": ["container"], "event": ["create", "start", "destroy"]}))
        sock.sendall(f"GET /events?filters={filters} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            data = sock.recv(4096)
            if not data:
                raise OSError("Docker đóng kết nối")
            head += data
        if b" 200 " not in head.split(b"\r\n", 1)[0]:
            raise OSError(head.split(b"\r\n", 1)[0].decode(errors="replace"))
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise


def watch():
    log("tuggo-agent bắt đầu")
    while True:
        try:
            # Mở luồng sự kiện trước rồi mới quét, để không bỏ sót container tạo ở giữa.
            with event_stream() as sock:
                _safe(reconcile)
                deadline = time.monotonic() + 2
                while True:
                    wait = None if deadline is None else max(0, deadline - time.monotonic())
                    if select.select([sock], [], [], wait)[0]:
                        # Không cần đọc nội dung: có sự kiện là quét lại toàn bộ.
                        if not sock.recv(65536):
                            break
                        _safe(reconcile)
                        deadline = time.monotonic() + 2
                    elif deadline is not None:
                        _safe(recheck)
                        deadline = None
        except OSError as e:
            log(f"Lỗi kết nối Docker: {e}")
        log("Mất kết nối với Docker, thử lại sau 3 giây")
        time.sleep(3)
