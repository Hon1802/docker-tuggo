"""tuggo deploy / rollback: bản mới phải khỏe rồi mới bỏ bản cũ."""
import http.client
import json
import socket
import time

from . import backup as B
from . import images as I
from . import labels as L
from .agent import reconcile
from .check import DB_RE, lint, network_exists
from .common import PROXY_CONTAINER, Fail, config, container_labels, container_name, docker, is_running, read_env_file, write_atomic
from .project import RELEASES

KEEP = 3        # số phiên bản cũ giữ lại để quay lui


# ---- lịch sử phiên bản ----

def history(p):
    try:
        return json.loads((RELEASES / f"{p.name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"current": -1, "items": []}


def save_history(p, h):
    write_atomic(RELEASES / f"{p.name}.json", json.dumps(h, ensure_ascii=False, indent=1))


def keep_tag(p, service, rid):
    return f"tuggo/{p.name}-{service}:{rid}"


def record(p, images, note):
    """images: {service: {"ref", "id"}}. Gắn tag riêng để image cũ không bị dọn mất."""
    h = history(p)
    cur = h["items"][h["current"]] if h["current"] >= 0 else None
    if cur and cur["images"] == images:
        return
    rid = time.strftime("%Y%m%d-%H%M%S")
    while any(i["id"] == rid for i in h["items"]):
        rid += "x"
    for svc, im in images.items():
        docker("tag", im["id"], keep_tag(p, svc, rid))
    items = h["items"][:h["current"] + 1] + [{"id": rid, "note": note, "images": images}]
    kept = items[-(KEEP + 1):]
    dropped = [i for i in h["items"] if i not in kept]
    save_history(p, {"current": len(kept) - 1, "items": kept})
    for i in dropped:
        for svc in i["images"]:
            docker("rmi", keep_tag(p, svc, i["id"]), check=False)   # chỉ bỏ tag của tuggo


def running_images(p):
    out = {}
    for c in p.containers(running_only=True):
        svc = container_labels(c)["com.docker.compose.service"]
        if svc in p.services and not is_db(p, svc):
            out[svc] = {"ref": c["Config"]["Image"], "id": c["Image"]}
    return out


# ---- kiểm tra sức khỏe ----

def is_db(p, svc):
    return bool(DB_RE.search(p.services[svc].get("image") or ""))


def is_web(p, svc):
    return bool(str((p.services[svc].get("environment") or {}).get("VIRTUAL_HOST") or "").strip())


def container_ip(c, network):
    nets = (c.get("NetworkSettings") or {}).get("Networks") or {}
    order = ([nets[network]] if network in nets else []) + list(nets.values())
    return next((n["IPAddress"] for n in order if n.get("IPAddress")), None)


def probe(ip, port, path):
    if path is None:
        with socket.create_connection((ip, port), timeout=3):
            return True, ""
    conn = http.client.HTTPConnection(ip, port, timeout=5)
    try:
        conn.request("GET", path, headers={"User-Agent": "tuggo-deploy"})
        status = conn.getresponse().status
        return status < 400, f"{path} trả về {status}"
    finally:
        conn.close()


def wait_healthy(p, svc, cid, timeout, network):
    s = p.services[svc]
    path = (s.get("labels") or {}).get(L.HEALTH)
    port = int((s.get("environment") or {}).get("VIRTUAL_PORT") or (s.get("expose") or [80])[0])
    web, end, why, good = is_web(p, svc), time.monotonic() + timeout, "", 0
    while time.monotonic() < end:
        found = json.loads(docker("inspect", cid, check=False).stdout or "[]")
        if not found:
            return "container biến mất"
        c = found[0]
        st = c["State"]
        if not st["Running"] or st.get("Restarting") or c.get("RestartCount"):
            return f"container bị dừng, mã thoát {st.get('ExitCode')}"
        health = (st.get("Health") or {}).get("Status")
        ok = True
        if health and health != "healthy":
            ok, why = False, f"healthcheck: {health}"
            if health == "unhealthy":
                return why
        elif web and (path or not health):
            try:
                ok, why = probe(container_ip(c, network), port, path)
            except (OSError, http.client.HTTPException) as e:
                ok, why = False, f"cổng {port} chưa trả lời ({e})"
        # Đạt liên tiếp vài lần: ứng dụng có thể mở cổng rồi mới sập.
        good = good + 1 if ok else 0
        if good >= (3 if web else 5):
            return None
        time.sleep(1)
    return f"quá {timeout} giây vẫn chưa sẵn sàng: {why}"


def show_logs(cid):
    p = docker("logs", "--tail", "30", cid, check=False)
    text = (p.stdout + p.stderr).strip()
    if text:
        print("  --- 30 dòng log cuối ---\n" + "\n".join("  | " + x for x in text.splitlines()[-30:]))


# ---- các bước ----

def preflight(p, svc, timeout, network):
    name = f"{p.name}-{svc}-thu"
    docker("rm", "-f", name, check=False)
    print(f"  ... chạy thử {svc} (chưa nhận request)", flush=True)
    try:
        p.compose("run", "-d", "--no-deps", "--name", name, "-e", "VIRTUAL_HOST=", "-e", "LETSENCRYPT_HOST=", svc)
        err = wait_healthy(p, svc, name, timeout, network)
        if err:
            show_logs(name)
            raise Fail(f"{svc}: {err}")
        print(f"  [OK]   {svc} chạy thử đạt")
    finally:
        docker("rm", "-f", name, check=False)


def desired_count(p, svc):
    s = p.services[svc]
    return s.get("scale") or (s.get("deploy") or {}).get("replicas") or 1


def can_overlap(p, svc):
    s = p.services[svc]
    return not s.get("container_name") and not any(x.get("published") for x in s.get("ports") or [])


def outdated(p, svc, hashes, target):
    """Container đang chạy khác cấu hình hoặc khác image so với file compose."""
    return [c for c in p.containers(svc) if c["Image"] != target
            or container_labels(c).get("com.docker.compose.config-hash") != hashes.get(svc)]


def plain(p, svc, timeout, network):
    p.compose("up", "-d", "--no-deps", svc, timeout=600)
    for c in p.containers(svc):
        err = wait_healthy(p, svc, c["Id"], timeout, network)
        if err:
            show_logs(c["Id"])
            raise Fail(f"{svc}: {err}")


def proxy_sh(script, *args):
    return docker("exec", PROXY_CONTAINER, "sh", "-c", script, "sh", *args, check=False)


PROXY_CONF = "/etc/nginx/conf.d/default.conf"


def drain(old_ip, new_ips):
    """Rút bản cũ khỏi nginx trước khi dừng nó, để không request nào rơi vào container đã chết.

    Nếu dừng ngay: nginx còn giữ IP cũ tới khi docker-gen kịp cập nhật, request vào đó chờ 5 giây rồi 504,
    còn POST đang dở thì 502. Lần nạp lại này cũng xóa dấu "hỏng" mà nginx gán cho bản mới lúc nó đang khởi động.
    Dấu "down" tự mất khi docker-gen sinh lại file vào lúc bản cũ bị dừng.
    """
    if not is_running(PROXY_CONTAINER):
        return
    end = time.monotonic() + 15
    while not all(proxy_sh('grep -qF "server $1:" ' + PROXY_CONF, ip).returncode == 0 for ip in new_ips):
        if time.monotonic() > end:
            raise Fail("nginx-proxy chưa nhận bản mới sau 15 giây, giữ nguyên bản cũ. Xem: tuggo doctor")
        time.sleep(0.5)
    workers = proxy_sh("pgrep -f 'nginx: worker'").stdout.split()
    p = proxy_sh('sed -i -E "s/^( *server $1:[0-9]+[^;]*);/\\1 down;/" ' + PROXY_CONF + " && nginx -t && nginx -s reload",
                 old_ip.replace(".", "[.]"))
    if p.returncode:
        time.sleep(11)      # không nạp lại được: chờ hết 10 giây nginx tạm loại bản mới
        return
    # Tiến trình nginx cũ chỉ thoát khi đã trả lời xong request dở. Giới hạn 15 giây vì WebSocket có thể mở mãi.
    end = time.monotonic() + 15
    time.sleep(1)
    while time.monotonic() < end and proxy_sh('for i; do [ -d /proc/$i ] && exit 0; done; exit 1', *workers).returncode == 0:
        time.sleep(0.5)


def roll(p, svc, timeout, network):
    """Thêm một bản mới, chờ khỏe, bỏ một bản cũ; lặp lại cho tới hết."""
    hashes, target = p.hashes(), I.image_id(p.services[svc]["image"])
    old = [c for c in outdated(p, svc, hashes, target)]
    if not is_web(p, svc) or not can_overlap(p, svc) or not any(c["State"]["Running"] for c in old):
        if is_web(p, svc) and old and not can_overlap(p, svc):
            print(f"  [CẢNH BÁO] {svc} có container_name hoặc cổng cố định nên sẽ gián đoạn vài giây")
        plain(p, svc, timeout, network)
        print(f"  [OK]   {svc}")
        return
    for c in [c for c in old if not c["State"]["Running"]]:
        docker("rm", "-f", c["Id"], check=False)
    old = [c for c in old if c["State"]["Running"]]
    total = len(old)
    for i, c in enumerate(old, 1):
        have = p.containers(svc)
        before = {x["Id"] for x in have}
        p.compose("up", "-d", "--no-deps", "--no-recreate", "--scale", f"{svc}={len(have) + 1}", svc, timeout=600)
        new = [x for x in p.containers(svc) if x["Id"] not in before]
        for n in new:
            err = wait_healthy(p, svc, n["Id"], timeout, network)
            if err:
                show_logs(n["Id"])
                docker("rm", "-f", n["Id"], check=False)
                raise Fail(f"{svc}: {err}")
        ip = container_ip(c, network)
        if ip:
            drain(ip, [x for x in (container_ip(n, network) for n in new) if x])
        docker("stop", c["Id"], timeout=180)
        docker("rm", c["Id"], check=False)
        print(f"  [OK]   {svc}: đã thay {i}/{total}", flush=True)
    # Chỉnh về đúng số bản sao trong file (trường hợp vừa tăng hoặc giảm replicas).
    p.compose("up", "-d", "--no-deps", "--scale", f"{svc}={desired_count(p, svc)}", svc, timeout=600)


def ensure_image(ref, host):
    if I.image_id(ref) is None:
        print(f"  ... tải {ref}", flush=True)
        if docker("pull", "-q", ref, check=False, timeout=1800).returncode != 0:
            raise Fail(f"Chưa có image {ref}. Nạp bằng: tuggo image load <file.tar>")
    arch = docker("image", "inspect", "-f", "{{.Architecture}}", ref).stdout.strip()
    if arch and arch != host:
        raise Fail(f"{ref} dành cho {arch}, server này là {host}. Build lại với --platform linux/{host}")


def apply(p, timeout, network, test=True):
    """Đưa các container về đúng file compose. Lỗi thì ném Fail, bên gọi lo quay lui."""
    host = I.host_arch()
    apps = [s for s in p.services if not is_db(p, s)]
    for svc in apps:
        ensure_image(p.services[svc]["image"], host)
    hashes = p.hashes()
    todo = [s for s in apps if outdated(p, s, hashes, I.image_id(p.services[s]["image"]))
            or len(p.containers(s, running_only=True)) != desired_count(p, s)]
    if not todo:
        return False
    dbs = [s for s in p.services if is_db(p, s)]
    if dbs:
        p.compose("up", "-d", "--no-recreate", "--wait", *dbs, timeout=600)
    todo.sort(key=lambda s: not is_web(p, s))      # web trước, worker sau
    if test:
        for svc in todo:
            if is_web(p, svc):
                preflight(p, svc, timeout, network)
    for svc in todo:
        if is_web(p, svc) and not p.containers(svc):
            # Lần đầu: tạo container trước, ghi cấu hình nginx, rồi mới cho chạy.
            p.compose("up", "--no-start", "--no-deps", svc, timeout=600)
            reconcile()
        roll(p, svc, timeout, network)
    return True


def guard(p, skip):
    items = lint(p.model, config()["NETWORK"], read_env_file(p.dir / ".env"), network_exists())
    errors = [f"{s}: {m}" if s else m for lv, s, m in items if lv == "error"]
    for e in errors:
        print(f"  [LỖI]  {e}")
    if errors and not skip:
        raise Fail("File cấu hình còn lỗi, chưa deploy. Sửa rồi chạy lại, hoặc thêm --skip-check nếu bạn chắc chắn.")


def deploy(p, image=None, timeout=120, no_backup=False, skip_check=False):
    network = config()["NETWORK"]
    with p.lock():
        before = running_images(p)
        if before:
            record(p, before, "đang chạy trước khi deploy")
        snap = p.snapshot()
        try:
            for ref in image or []:
                olds = {s["image"] for s in p.services.values() if I.repo_of(s.get("image") or "") == I.repo_of(ref)}
                if not olds:
                    raise Fail(f"Dự án không có service nào dùng image {I.repo_of(ref)}")
                for old in olds - {ref}:
                    p.set_image(old, ref)
                p.refresh()
            guard(p, skip_check)
            if not no_backup and B.targets(p.name):
                print("  ... sao lưu database trước khi thay")
                B.backup(p.name)
            changed = apply(p, timeout, network)
        except Fail as e:
            p.restore(snap)
            recover(p, before, timeout, network)
            raise Fail(f"Deploy thất bại, {p.name} giữ nguyên bản cũ.\n{e}")
        if not changed:
            print("Không có gì thay đổi, các container đã đúng với file cấu hình.")
            return
        record(p, running_images(p), ", ".join(image or []) or "theo file cấu hình")
        print(f"\nĐã deploy {p.name}. Quay lui: tuggo rollback {p.name}")


def point_to(p, images):
    """Sửa file nguồn và tag để mỗi service trỏ đúng image đã ghi lại."""
    for svc, im in images.items():
        if svc not in p.services:
            continue
        now = p.services[svc]["image"]
        if now != im["ref"]:
            p.set_image(now, im["ref"])
            p.refresh()
        cur = I.image_id(im["ref"])
        if cur != im["id"]:         # cùng tên tag nhưng nội dung đã bị thay
            docker("tag", im["id"], im["ref"])


def recover(p, images, timeout, network):
    """Đưa về bản trước nếu việc thay đang dở dang. Không có bản trước thì thôi."""
    if not images:
        return
    try:
        hashes = p.hashes()
        broken = [s for s in images if s in p.services and (
            outdated(p, s, hashes, images[s]["id"]) or len(p.containers(s, True)) < desired_count(p, s))]
        if broken:
            print(f"  ... khôi phục bản cũ: {', '.join(broken)}", flush=True)
            point_to(p, images)
            for s in broken:
                roll(p, s, timeout, network)
    except Fail as e:
        print(f"  [LỖI]  khôi phục chưa trọn vẹn, cần kiểm tra ngay: {e}")


def rollback(p, to=None, timeout=120):
    network = config()["NETWORK"]
    with p.lock():
        h = history(p)
        if to:
            idx = next((i for i, r in enumerate(h["items"]) if r["id"] == to), None)
            if idx is None:
                raise Fail(f"Không có phiên bản {to}, xem: tuggo releases {p.name}")
        else:
            idx = h["current"] - 1
            if idx < 0:
                raise Fail("Không còn phiên bản cũ hơn để quay lui")
        target = h["items"][idx]
        lost = [s for s, im in target["images"].items() if I.image_id(im["id"]) is None]
        if lost:
            raise Fail(f"Image cũ của {', '.join(lost)} không còn trên server")
        before, snap = running_images(p), p.snapshot()
        print(f"Quay lui {p.name} về {target['id']}: " + ", ".join(sorted({i['ref'] for i in target['images'].values()})))
        try:
            point_to(p, target["images"])
            apply(p, timeout, network)
        except Fail as e:
            p.restore(snap)
            point_to(p, before)
            recover(p, before, timeout, network)
            raise Fail(f"Quay lui thất bại, giữ nguyên bản đang chạy.\n{e}")
        h["current"] = idx
        save_history(p, h)
        print("Đã quay lui. Database không thay đổi; nếu bản mới đã sửa cấu trúc bảng, hãy kiểm tra ứng dụng.")


def releases(p):
    h = history(p)
    if not h["items"]:
        print("Chưa có phiên bản nào, lịch sử bắt đầu từ lần tuggo deploy đầu tiên.")
    for i, r in enumerate(h["items"]):
        refs = ", ".join(f"{s}={im['ref']}" for s, im in r["images"].items())
        print(f"{'->' if i == h['current'] else '  '} {r['id']}  {refs}  ({r['note']})")
