import argparse
import sys

from . import __version__
from .common import Fail, bad, ok, require_root, warn

PRINT = {"ok": ok, "warn": warn, "error": bad}


def build():
    p = argparse.ArgumentParser(prog="tuggo", description="Dựng và vận hành server Docker: proxy, SSL, dự án, backup.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="LỆNH")

    a = sub.add_parser("init", help="cài đặt server (chạy lại được nhiều lần)")
    a.add_argument("--email", help="email nhận thông báo SSL")
    a.add_argument("--dry-run", action="store_true", help="chỉ in những việc sẽ làm")
    a.add_argument("--yes", "-y", action="store_true", help="không hỏi lại")
    a.add_argument("--no-firewall", action="store_true", help="không đụng tới tường lửa")

    a = sub.add_parser("new", help="tạo dự án từ mẫu")
    a.add_argument("name", nargs="?", help="với --db-only có thể bỏ trống: lấy tên thư mục đang đứng")
    a.add_argument("--domain")
    a.add_argument("--env", help="dev, uat, stg, prod... (mặc định prod)")
    a.add_argument("--image", help="ví dụ shop-api:1.4.0")
    a.add_argument("--port", type=int, default=5000, help="cổng ứng dụng nghe trong container")
    a.add_argument("--replicas", type=int, default=1, help="số bản sao để load balance")
    a.add_argument("--redis", action="store_true", help="kèm Redis riêng")
    a.add_argument("--worker", help='kèm worker, ví dụ "yarn start:worker"')
    a.add_argument("--static", action="store_true", help="web tĩnh")
    a.add_argument("--spa", action="store_true", help="web tĩnh: đường dẫn lạ trả về index.html")
    a.add_argument("--dir", help="thư mục đặt dự án (mặc định /opt/tuggo/apps/<tên>-<env>)")

    a.add_argument("--health", help="đường dẫn kiểm tra sức khỏe, ví dụ /api/health")
    a.add_argument("--yaml", action="store_true", help="tạo tuggo.yml thay cho file compose")
    a.add_argument("--db-only", action="store_true", help="chỉ một Postgres, tạo xong chạy luôn; dùng .env đang có nếu thấy")
    a.add_argument("--version", dest="pg_version", help="với --db-only: Postgres 13 đến 17 (mặc định 16)")
    a.add_argument("--memory", help="với --db-only: giới hạn RAM (mặc định 512m)")

    def project(name, text):
        x = sub.add_parser(name, help=text)
        x.add_argument("project", nargs="?", help="ví dụ shop-prod; bỏ trống nếu đang đứng trong thư mục dự án")
        return x

    project("check", "kiểm tra file cấu hình trước khi chạy")
    project("up", "chạy dự án (compose hoặc tuggo.yml)")
    project("down", "dừng dự án, giữ nguyên dữ liệu")
    a = project("deploy", "cập nhật phiên bản: bản mới khỏe mới thay bản cũ")
    a.add_argument("--image", action="append", metavar="TÊN:PHIÊN_BẢN", help="ví dụ shop-api:1.5.0, dùng được nhiều lần")
    a.add_argument("--timeout", type=int, default=120, help="số giây chờ bản mới sẵn sàng (mặc định 120)")
    a.add_argument("--no-backup", action="store_true", help="không sao lưu database trước")
    a.add_argument("--skip-check", action="store_true", help="vẫn deploy khi tuggo check báo lỗi")
    a = project("rollback", "quay lui về phiên bản trước")
    a.add_argument("--to", metavar="PHIÊN_BẢN", help="mã lấy từ tuggo releases")
    a.add_argument("--timeout", type=int, default=120)
    project("releases", "các phiên bản có thể quay lui")
    a = sub.add_parser("image", help="image load <file.tar>: kiểm tra rồi nạp image")
    a.add_argument("action", choices=["load"])
    a.add_argument("files", nargs="+")
    a = sub.add_parser("db", help="db info <dự án>: thông tin đăng nhập; db tunnel <dự án>: lệnh SSH để mở từ máy bạn")
    a.add_argument("action", choices=["info", "tunnel"])
    a.add_argument("project", nargs="?")
    a.add_argument("--port", type=int, default=5433, help="cổng trên máy bạn (mặc định 5433)")
    sub.add_parser("doctor", help="kiểm tra toàn bộ server")
    sub.add_parser("status", help="domain, SSL, giới hạn và lỗi cấu hình")
    sub.add_parser("apply", help="đọc lại label và .env ngay, dùng sau khi đổi khóa trong .env")
    a = sub.add_parser("backup", help="sao lưu Postgres ngay")
    a.add_argument("project", nargs="?")
    a = sub.add_parser("restore", help="khôi phục vào database mới, thêm --swap để thay bản đang dùng")
    a.add_argument("project")
    a.add_argument("--service")
    a.add_argument("--db")
    a.add_argument("--file", help="mặc định lấy bản mới nhất")
    a.add_argument("--swap", action="store_true")
    a.add_argument("--yes", "-y", action="store_true")
    a = sub.add_parser("update", help="tải và cài bản tuggo mới từ GitHub; hỏng thì tự trở lại bản cũ")
    a.add_argument("--check", action="store_true", help="chỉ xem có bản mới không")
    a.add_argument("--to", metavar="PHIÊN_BẢN", help="cài đúng một phiên bản, ví dụ v0.2.0; dùng cả khi muốn trở lại bản cũ")
    a.add_argument("--yes", "-y", action="store_true", help="không hỏi lại")
    sub.add_parser("agent", help="chạy nền bởi systemd")
    return p


def report(items):
    for level, msg in items:
        PRINT[level](msg)
    n = sum(1 for level, _ in items if level == "error")
    w = sum(1 for level, _ in items if level == "warn")
    print(f"\n{n} lỗi, {w} cảnh báo")
    return 1 if n else 0


def cmd_check(target):
    from .check import check
    from .project import find
    return report([(lv, f"{svc}: {m}" if svc else m) for lv, svc, m in check(find(target))])


def cmd_up(p):
    from .agent import reconcile
    from .check import check
    items = check(p)
    if any(lv == "error" for lv, _, _ in items):
        report([(lv, f"{svc}: {m}" if svc else m) for lv, svc, m in items])
        raise Fail("File cấu hình còn lỗi, chưa chạy.")
    with p.lock():
        # Tạo trước, ghi cấu hình nginx, rồi mới chạy: require có hiệu lực ngay từ request đầu tiên.
        p.compose("up", "--no-start", timeout=1800)
        reconcile()
        p.compose("up", "-d", timeout=600)
    print(f"{p.name} đang chạy. Xem: tuggo status")


def cmd_tunnel(p, port):
    import os
    from .db import login, running
    from .doctor import public_ip
    from .setup import ssh_ports
    c = running(p)
    ip = next(n["IPAddress"] for n in c["NetworkSettings"]["Networks"].values() if n.get("IPAddress"))
    db_user, database, where = login(p, c)
    ssh = sorted(ssh_ports() or {22})[0]
    user = os.environ.get("SUDO_USER") or "root"
    print("Chạy lệnh này trên máy của bạn và giữ cửa sổ đó mở (thêm -i <file khóa> nếu cần):\n")
    print(f"  ssh -N -L {port}:{ip}:5432 {'' if ssh == 22 else f'-p {ssh} '}{user}@{public_ip() or '<ip server>'}\n")
    print(f"Rồi mở DBeaver hoặc pgAdmin: host localhost, cổng {port}, user {db_user}, database {database}.")
    print(f"Mật khẩu: {where}")
    print("Container DB được tạo lại thì địa chỉ đổi, hãy chạy lại lệnh này.")


def cmd_new_db(a):
    from . import db
    wrong = [f"--{k}" for k in ("domain", "image", "worker", "health", "static", "spa", "redis", "yaml") if getattr(a, k)]
    if wrong:
        raise Fail(f"--db-only không đi cùng {', '.join(wrong)}")
    p = db.create(a.name, a.env, a.dir, a.pg_version or "16", a.memory or "512m")
    print(f"Đã tạo {p.dir / 'docker-compose.yml'}, đang chạy DB...", flush=True)
    cmd_up(p)
    db.wait_ready(p)
    db.verify_login(p)
    print()
    db.info(p)


def dispatch(a):
    require_root()
    if a.cmd == "init":
        from .setup import Init
        Init(a.email, a.dry_run, a.yes, not a.no_firewall).run()
        if not a.dry_run:
            from .doctor import doctor
            print("\n== Kiểm tra")
            # Mã 3: đã cài xong, chỉ là doctor thấy lỗi. tuggo update dựa vào đây để biết có phải trở lại bản cũ không.
            return 3 if report(doctor()) else 0
    elif a.cmd == "check":
        return cmd_check(a.project)
    elif a.cmd in ("up", "down", "deploy", "rollback", "releases", "db"):
        from . import deploy as D
        from .project import find
        p = find(a.project)
        if a.cmd == "up":
            cmd_up(p)
        elif a.cmd == "down":
            p.compose("down", timeout=600)      # không bao giờ kèm -v
            print(f"Đã dừng {p.name}, dữ liệu còn nguyên.")
        elif a.cmd == "deploy":
            D.deploy(p, a.image, a.timeout, a.no_backup, a.skip_check)
        elif a.cmd == "rollback":
            D.rollback(p, a.to, a.timeout)
        elif a.cmd == "releases":
            D.releases(p)
        elif a.action == "info":
            from .db import info
            info(p)
        else:
            cmd_tunnel(p, a.port)
    elif a.cmd == "image":
        from .images import load
        refs = [r for f in a.files for r in load(f)]
        for r in refs:
            print(f"\nTiếp theo: tuggo deploy <dự án> --image {r}")
    elif a.cmd == "new" and a.db_only:
        cmd_new_db(a)
    elif a.cmd == "new":
        from .new import new
        if not a.name or not a.domain:
            raise Fail("Thiếu tên dự án hoặc --domain. Chỉ cần database thì thêm --db-only.")
        if a.pg_version or a.memory:
            raise Fail("--version và --memory chỉ dùng với --db-only.")
        dest = new(a.name, a.env or "prod", a.domain, a.static, a.spa, a.image, a.port, a.replicas, a.redis,
                   a.worker, a.dir, a.health, a.yaml)
        print(f"Đã tạo {dest}\n")
        cmd_check(str(dest))
        print(f"\nTiếp theo:\n  1. Trỏ DNS của {a.domain} về server này"
              + ("\n  2. Chép web vào thư mục site/" if a.static else f"\n  2. Nạp image: tuggo image load <file.tar> (cần có {a.image})")
              + f"\n  3. tuggo up {dest if a.dir else dest.name}\n  4. tuggo status")
    elif a.cmd == "doctor":
        from .doctor import doctor
        return report(doctor())
    elif a.cmd == "status":
        from .doctor import status
        return status()
    elif a.cmd == "apply":
        from .agent import reconcile
        hosts, errors, proxy_error = reconcile()
        print(f"Đã áp dụng cho {len(hosts)} domain")
        if errors or proxy_error:
            from .doctor import status
            return status()
    elif a.cmd == "backup":
        from .backup import backup
        backup(a.project)
    elif a.cmd == "restore":
        from .backup import restore
        restore(a.project, a.service, a.file, a.db, a.swap, a.yes)
    elif a.cmd == "update":
        from .update import update
        update(a.to, a.check, a.yes)
    elif a.cmd == "agent":
        from .agent import watch
        watch()
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return dispatch(build().parse_args(argv))
    except Fail as e:
        sys.stdout.flush()      # khi ghi ra file, giữ lỗi nằm sau các bước đã in
        print(f"LỖI: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
