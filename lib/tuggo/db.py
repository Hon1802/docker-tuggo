"""Postgres đứng riêng (tuggo new --db-only) và thông tin đăng nhập DB."""
import re
import time
from pathlib import Path

from .common import APPS, CODE, DATA, ROOT, Fail, container_labels, docker, inspect_all, read_env_file, write_atomic
from .new import SLUG_RE, render
from .project import Project, has_project, new_env_value

# Tên biến chấp nhận trong .env; thiếu cả nhóm thì tạo tên đầu tiên.
USER = ("DB_USERNAME", "DB_USER", "POSTGRES_USER")
PASSWORD = ("DB_PASSWORD", "DB_PASS", "POSTGRES_PASSWORD")
DATABASE = ("DB_DATABASE", "DB_NAME", "POSTGRES_DB")
VERSIONS = ("13", "14", "15", "16", "17")


def pick(env, names):
    return next((n for n in names if env.get(n)), None)


def home_dirs():
    try:
        import pwd
        return {p.pw_dir for p in pwd.getpwall()}
    except ImportError:
        return set()


def check_place(project, dest):
    if str(dest) in home_dirs() | {str(ROOT), str(APPS), str(DATA), "/", "/opt", "/home", "/srv", "/tmp"}:
        raise Fail(f"Đang đứng ở {dest}. Hãy tạo thư mục riêng cho DB rồi cd vào đó, hoặc thêm tên: tuggo new khodb --db-only")
    if has_project(dest):
        raise Fail(f"{dest} đã có file cấu hình, chạy: tuggo up")
    # Trùng tên thì Docker Compose sẽ thay container của dự án kia.
    clash = f"Tên {project} đã được dự án ở {{}} dùng, hãy đổi tên thư mục hoặc tên dự án."
    if (APPS / project).resolve() != dest and has_project(APPS / project):
        raise Fail(clash.format(APPS / project))
    for c in inspect_all():
        labels = container_labels(c)
        where = labels.get("com.docker.compose.project.working_dir", "")
        if labels.get("com.docker.compose.project") == project and where != str(dest):
            raise Fail(clash.format(where or "nơi khác"))


def create(name=None, env=None, directory=None, version="16", memory="512m"):
    """Tạo file compose cho một Postgres, giữ nguyên những gì đã có trong .env. Trả về Project."""
    if name:
        project = f"{name}-{env or 'prod'}"
        dest = Path(directory).resolve() if directory else APPS / project
    else:
        if env or directory:
            raise Fail("--env và --dir chỉ dùng khi có tên dự án.")
        dest = Path.cwd().resolve()
        project = dest.name
    if not SLUG_RE.fullmatch(project):
        raise Fail(f'Tên "{project}" không dùng được: chỉ gồm chữ thường, số, dấu gạch ngang và bắt đầu bằng chữ.')
    if version not in VERSIONS:
        raise Fail(f"--version nhận {', '.join(VERSIONS)}")
    if not re.fullmatch(r"[1-9][0-9]*[mg]", memory):
        raise Fail(f'--memory "{memory}" không hợp lệ, viết dạng 512m hoặc 1g')
    check_place(project, dest)

    env_file = dest / ".env"
    have = read_env_file(env_file)
    if env_file.exists() and not have and env_file.stat().st_size:
        raise Fail(f"Không đọc được {env_file}, hãy lưu file ở dạng UTF-8 với các dòng TÊN=giá trị.")
    names = [pick(have, g) for g in (USER, PASSWORD, DATABASE)]
    store = DATA / project / "postgres"
    if store.exists() and any(store.iterdir()):
        if not all(names):
            raise Fail(f"{store} đã có dữ liệu nhưng .env thiếu thông tin đăng nhập. Hãy điền lại tên, mật khẩu và "
                       "database cũ; mật khẩu mới sẽ không vào được dữ liệu này.")
        old = store / "PG_VERSION"
        if old.is_file() and old.read_text().strip() != version:
            raise Fail(f"Dữ liệu đang có thuộc Postgres {old.read_text().strip()}, hãy thêm --version {old.read_text().strip()}")

    dest.mkdir(parents=True, exist_ok=True)
    default = re.sub(r"-prod$", "", project).replace("-", "_")
    for i, (group, value) in enumerate(((USER, default), (PASSWORD, None), (DATABASE, default))):
        if not names[i]:
            names[i] = group[0]
            new_env_value(env_file, group[0], value)
    env_file.chmod(0o600)
    values = {"PROJECT": project, "VERSION": version, "MEMORY": memory.upper(), "DATA": DATA / project}
    values.update(zip(("USER_VAR", "PASSWORD_VAR", "DATABASE_VAR"), names))
    out = dest / "docker-compose.yml"
    write_atomic(out, render((CODE / "templates/db/docker-compose.yml").read_text(encoding="utf-8"), values, {}), 0o644)
    try:
        p = Project(dest)
        got, want = p.services["db"]["environment"], read_env_file(env_file)
        for key, var in zip(("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"), names):
            if str(got[key]).replace("$$", "$") != want[var]:
                raise Fail(f"Docker hiểu giá trị {var} trong .env khác với những gì bạn viết (thường do có dấu $ hoặc #). "
                           f"Hãy đặt giá trị trong nháy đơn: {var}='...'")
    except Fail:
        out.unlink()
        raise
    return p


def wait_ready(p, timeout=120):
    end, state = time.monotonic() + timeout, "không thấy container"
    while time.monotonic() < end:
        for c in p.containers("db"):
            state = (c["State"].get("Health") or {}).get("Status") or c["State"]["Status"]
            if state == "healthy":
                return
            if c.get("RestartCount") or c["State"]["Status"] == "exited":
                log = docker("logs", "--tail", "15", c["Id"], check=False)
                raise Fail(f"DB không khởi động được:\n{(log.stdout + log.stderr).strip()}")
        time.sleep(1)
    raise Fail(f"DB chưa sẵn sàng sau {timeout} giây ({state}). Xem: docker compose logs db")


def running(p):
    found = [c for c in p.containers(running_only=True) if re.search(r"(^|/)(postgres|postgis)(:|@|$)", c["Config"]["Image"])]
    if not found:
        raise Fail(f"{p.name} không có Postgres nào đang chạy")
    return found[0]


def verify_login(p):
    """Đăng nhập qua địa chỉ mạng: qua 127.0.0.1 trong container thì Postgres không hỏi mật khẩu."""
    r = docker("exec", running(p)["Id"], "sh", "-c",
               'PGPASSWORD="$POSTGRES_PASSWORD" psql -X -h "$(hostname -i | cut -d" " -f1)" -U "$POSTGRES_USER" '
               '-d "$POSTGRES_DB" -Atc "select 1"', check=False)
    if r.returncode:
        raise Fail("DB đang chạy nhưng thông tin trong .env không đăng nhập được. Thường do dữ liệu cũ dùng tên, mật khẩu "
                   f"hoặc database khác; hãy sửa .env cho đúng rồi chạy tuggo up.\n{r.stderr.strip()[-400:]}")


def login(p, c):
    """(user, database, nơi ghi mật khẩu). Không bao giờ trả về mật khẩu."""
    env = dict(x.partition("=")[::2] for x in c["Config"]["Env"])
    user = env.get("POSTGRES_USER") or "postgres"
    secret, dotenv = env.get("POSTGRES_PASSWORD"), read_env_file(p.dir / ".env")
    # Chọn đúng biến đang dùng: .env có thể có nhiều mật khẩu khác nhau.
    same = [k for k in PASSWORD if k in dotenv] + sorted(dotenv)
    var = next((k for k in same if secret and dotenv[k] == secret), None)
    return user, env.get("POSTGRES_DB") or user, f"{var} trong {p.dir / '.env'}" if var else f"xem file compose trong {p.dir}"


def info(p):
    c = running(p)
    user, database, where = login(p, c)
    print(f"  User:      {user}\n  Database:  {database}\n  Mật khẩu:  {where}")
    print("\n  Trong cùng dự án:     host db, cổng 5432")
    nets = c["NetworkSettings"]["Networks"]
    for net, n in nets.items():
        alias = next((a for a in n.get("Aliases") or [] if a == f"{p.name}-db"), None)
        if alias:
            print(f"  Từ dự án khác:        nối vào mạng {net}, host {alias}, cổng 5432")
    print(f"  Từ máy của bạn:       tuggo db tunnel {p.dir if p.dir.parent != APPS else p.dir.name}")
