"""Sao lưu và khôi phục Postgres của các container có label tuggo.backup=postgres."""
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import labels as L
from .common import (BACKUPS, Fail, config, confirm, container_env, container_labels,
                     container_name, docker, inspect_all)

FILE_RE = re.compile(r"^(?P<db>.+)-(?P<ts>\d{8}-\d{6})\.dump$")
KEEP_MIN = 3


def targets(project=None, service=None):
    out = []
    for c in inspect_all(running_only=True):
        labels = container_labels(c)
        if labels.get(L.BACKUP) != "postgres":
            continue
        p = labels.get("com.docker.compose.project") or container_name(c)
        s = labels.get("com.docker.compose.service") or "postgres"
        if (project and p != project) or (service and s != service):
            continue
        env = container_env(c)
        user = env.get("POSTGRES_USER") or "postgres"
        out.append({"name": container_name(c), "project": p, "service": s, "user": user,
                    "db": env.get("POSTGRES_DB") or user})
    return out


def psql(t, sql, db="postgres"):
    return docker("exec", "-i", t["name"], "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", t["user"],
                  "-d", db, "-At", "-c", sql, timeout=600).stdout.strip()


def databases(t):
    rows = psql(t, "select datname from pg_database where datallowconn and not datistemplate").splitlines()
    # Bản tạm do lệnh restore tạo ra đã có trong backup cũ.
    return [d for d in rows if (d != "postgres" or t["db"] == "postgres")
            and not re.search(r"_(restore|old)_\d{14}$", d)]


def folder(t):
    return BACKUPS / t["project"] / t["service"]


def dump(t, db, now):
    dest = folder(t)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", db):
        raise Fail(f"tên database có ký tự lạ, bỏ qua: {db!r}")
    prev = sorted(dest.glob(f"{db}-*.dump"))
    if prev and shutil.disk_usage(dest).free < prev[-1].stat().st_size * 1.5:
        raise Fail("ổ đĩa không đủ chỗ cho bản backup mới")
    final = dest / f"{db}-{now}.dump"
    part = final.with_suffix(".partial")
    try:
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            p = subprocess.run(["docker", "exec", t["name"], "pg_dump", "-Fc", "-U", t["user"], "-d", db],
                               stdout=f, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise Fail(f"pg_dump lỗi: {p.stderr.decode(errors='replace').strip()}")
        with open(part, "rb") as f:
            p = subprocess.run(["docker", "exec", "-i", t["name"], "pg_restore", "--list"],
                               stdin=f, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise Fail(f"file backup không đọc lại được: {p.stderr.decode(errors='replace').strip()}")
        os.replace(part, final)
    finally:
        part.unlink(missing_ok=True)
    return final


def expired(files, keep_days, now):
    """File quá hạn, nhưng luôn chừa lại KEEP_MIN bản mới nhất của mỗi database."""
    groups = {}
    for f in files:
        m = FILE_RE.match(f.name)
        if m:
            groups.setdefault(m["db"], []).append((m["ts"], f))
    out = []
    for items in groups.values():
        for ts, f in sorted(items, reverse=True)[KEEP_MIN:]:
            if now - time.mktime(time.strptime(ts, "%Y%m%d-%H%M%S")) > keep_days * 86400:
                out.append(f)
    return out


def backup(project=None):
    cfg = config()
    ts = targets(project)
    if not ts:
        print("Không có container Postgres nào đang chạy với label tuggo.backup=postgres.")
        if project:
            raise Fail(f"Không tìm thấy dự án {project}")
        return
    now, failed = time.strftime("%Y%m%d-%H%M%S"), 0
    for t in ts:
        good = True
        try:
            dbs = databases(t)
        except Fail as e:
            print(f"  [LỖI]  {t['project']}/{t['service']}: {e}")
            failed += 1
            continue
        for db in dbs:
            try:
                f = dump(t, db, now)
                print(f"  [OK]   {t['project']}/{t['service']}/{db}: {f.name} ({f.stat().st_size / 1024:.0f} KB)")
            except Fail as e:
                good, failed = False, failed + 1
                print(f"  [LỖI]  {t['project']}/{t['service']}/{db}: {e}")
        if good:    # chỉ dọn bản cũ khi vừa có bản mới tốt
            for f in expired(folder(t).glob("*.dump"), int(cfg["BACKUP_KEEP_DAYS"]), time.time()):
                f.unlink()
                print(f"         đã xóa bản quá hạn {f.name}")
    u = shutil.disk_usage(BACKUPS)
    pct = round(u.used * 100 / u.total)
    if pct >= int(cfg["DISK_WARN_PERCENT"]):
        print(f"  [CẢNH BÁO] ổ đĩa đã dùng {pct}%")
    if failed:
        raise Fail(f"{failed} database backup lỗi")


COUNTS = """select table_schema||'.'||table_name||'='||
 (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text
 from information_schema.tables where table_type='BASE TABLE'
 and table_schema not in ('pg_catalog','information_schema') order by 1"""


def counts(t, db):
    return dict(r.rsplit("=", 1) for r in psql(t, COUNTS, db).splitlines())


def q(ident):
    return '"' + ident.replace('"', '""') + '"'


def restore(project, service=None, file=None, db=None, swap=False, yes=False):
    ts = targets(project, service)
    if not ts:
        raise Fail(f"Không thấy Postgres đang chạy của dự án {project}")
    if len(ts) > 1:
        raise Fail("Dự án có nhiều Postgres, thêm --service: " + ", ".join(t["service"] for t in ts))
    t = ts[0]
    db = db or t["db"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", db):
        raise Fail(f"tên database không hợp lệ: {db!r}")
    if file:
        src = Path(file)
    else:
        found = [f for f in folder(t).glob("*.dump") if (m := FILE_RE.match(f.name)) and m["db"] == db]
        if not found:
            raise Fail(f"Chưa có bản backup nào của {db} trong {folder(t)}")
        src = max(found, key=lambda f: FILE_RE.match(f.name)["ts"])
    if not src.is_file():
        raise Fail(f"Không thấy file {src}")
    owner = psql(t, f"select pg_get_userbyid(datdba) from pg_database where datname='{db}'") or t["user"]
    for attempt in range(5):
        stamp = time.strftime("%Y%m%d%H%M%S")
        new = f"{db}_restore_{stamp}"
        try:
            psql(t, f"create database {q(new)} owner {q(owner)} template template0")
            break
        except Fail as e:       # hai lần restore trong cùng một giây sẽ trùng tên
            if not re.search("already exists|duplicate key", str(e)) or attempt == 4:
                raise
            time.sleep(1)
    print(f"Khôi phục {src.name} vào database mới {new} (chưa đụng tới {db})")
    with open(src, "rb") as f:
        p = subprocess.run(["docker", "exec", "-i", t["name"], "pg_restore", "--exit-on-error",
                            "-U", t["user"], "-d", new], stdin=f, capture_output=True)
    if p.returncode != 0:
        psql(t, f"drop database {q(new)}")
        raise Fail(f"pg_restore lỗi, {db} vẫn nguyên vẹn: {p.stderr.decode(errors='replace').strip()}")
    try:
        now = counts(t, db)
    except Fail:
        now = {}
    got = counts(t, new)
    print(f"  {'Bảng':40} {'backup':>12} {'hiện tại':>12}")
    for table in sorted(set(now) | set(got)):
        print(f"  {table:40} {got.get(table, '-'):>12} {now.get(table, '-'):>12}")
    if not swap:
        print(f"\nDữ liệu nằm trong {new}. Muốn thay {db}, chạy lại lệnh với --swap.")
        return new
    if not confirm(f"\nThay {db} bằng bản vừa khôi phục? Bản hiện tại được giữ lại với tên khác.", yes):
        print(f"Chưa thay. Dữ liệu khôi phục vẫn nằm trong {new}.")
        return new
    old = f"{db}_old_{stamp}"
    admin = "template1" if db == "postgres" else "postgres"
    # Chặn kết nối mới trước khi ngắt kết nối cũ, nếu không ứng dụng nối lại ngay và đổi tên bị lỗi.
    psql(t, f"alter database {q(db)} with allow_connections false", admin)
    try:
        psql(t, f"select pg_terminate_backend(pid) from pg_stat_activity where datname='{db}'", admin)
        psql(t, f"alter database {q(db)} rename to {q(old)}", admin)
    except Fail:
        psql(t, f"alter database {q(db)} with allow_connections true", admin)
        raise
    try:
        psql(t, f"alter database {q(new)} rename to {q(db)}", admin)
    except Fail:
        psql(t, f"alter database {q(old)} rename to {q(db)}", admin)
        psql(t, f"alter database {q(db)} with allow_connections true", admin)
        raise
    psql(t, f"alter database {q(old)} with allow_connections true", admin)
    print(f"Đã thay {db}. Bản trước đó nằm trong {old}, xóa tay khi chắc chắn không cần.")
    return db
