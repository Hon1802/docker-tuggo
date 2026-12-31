"""Đọc và kiểm tra label tuggo.*

Mọi giá trị đi vào cấu hình nginx đều phải qua đây. Cả server dùng chung một
nginx, nên một giá trị sai lọt qua sẽ ảnh hưởng tất cả website.
"""
import re
from dataclasses import dataclass, field

PREFIX = "tuggo."
MAX_UPLOAD = PREFIX + "max-upload"
TIMEOUT = PREFIX + "timeout"
SECURITY = PREFIX + "headers.security"
REQUIRE = PREFIX + "headers.require"
INJECT = PREFIX + "headers.inject"
BACKUP = PREFIX + "backup"
HEALTH = PREFIX + "health"
KNOWN = (MAX_UPLOAD, TIMEOUT, SECURITY, REQUIRE, INJECT, HEALTH, BACKUP)
NOT_PROXY = (HEALTH, BACKUP)     # không ảnh hưởng tới nginx

LOADBALANCE = "com.github.nginx-proxy.nginx-proxy.loadbalance"
LOADBALANCE_RE = re.compile(
    r"^(least_conn|ip_hash|random( two( least_conn)?)?|hash \$[a-z_]+( consistent)?);$")

SIZE_RE = re.compile(r"^[1-9][0-9]{0,5}[kmg]$")
TIME_RE = re.compile(r"^([1-9][0-9]{0,4})([smh])$")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
ENV_RE = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")
# Không có khoảng trắng, dấu nháy, $, \, ; hay ngoặc: những ký tự nginx hiểu là cú pháp.
VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=:@,-]{1,512}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._~/?=&%-]{0,200}$")
MIN_REQUIRE_LEN = 16

# nginx-proxy tự quản lý các header này.
RESERVED = {"host", "connection", "upgrade", "proxy", "content-length",
            "transfer-encoding", "x-real-ip", "x-original-uri"}


@dataclass
class Settings:
    max_upload: str
    timeout: str
    security: object = None            # None = không khai báo
    require: list = field(default_factory=list)   # [(tên, [khóa, ...])]
    require_failed: bool = False       # khai báo sai: phải chặn, không được mở
    inject: list = field(default_factory=list)    # [(tên, giá trị hoặc None)]
    errors: list = field(default_factory=list)


def parse_size(v):
    v = v.strip().lower()
    if not SIZE_RE.fullmatch(v):
        raise ValueError(f'"{v}" không hợp lệ, viết dạng 500k, 100m hoặc 2g')
    return v


def parse_time(v):
    v = v.strip().lower()
    m = TIME_RE.fullmatch(v)
    if not m or int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2]] > 86400:
        raise ValueError(f'"{v}" không hợp lệ, viết dạng 60s, 10m hoặc 1h (tối đa 24h)')
    return v


def parse_bool(v):
    v = v.strip().lower()
    if v in ("true", "1", "yes", "on"):
        return True
    if v in ("false", "0", "no", "off"):
        return False
    raise ValueError(f'"{v}" không hợp lệ, chỉ nhận true hoặc false')


def parse_path(v):
    if not PATH_RE.fullmatch(v.strip()):
        raise ValueError(f'"{v}" không hợp lệ, viết dạng /api/health')
    return v.strip()


def parse_headers(text, multi):
    """"A=env:X,B=env:Y|env:Z" -> [("A", ["X"]), ("B", ["Y", "Z"])]"""
    out, seen = [], set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, ref = part.partition("=")
        name = name.strip()
        norm = name.lower().replace("_", "-")
        if not sep or not NAME_RE.fullmatch(name):
            raise ValueError(f'"{name}" không phải tên header hợp lệ, viết dạng Ten-Header=env:TEN_BIEN')
        if norm in RESERVED or norm.startswith("x-forwarded-"):
            raise ValueError(f"header {name} do nginx-proxy quản lý, hãy dùng tên khác")
        if norm in seen:
            raise ValueError(f"header {name} khai báo hai lần")
        seen.add(norm)
        refs = [r.strip() for r in ref.split("|")]
        if len(refs) > (2 if multi else 1):
            raise ValueError(f"header {name} có quá nhiều khóa")
        names = []
        for r in refs:
            m = ENV_RE.fullmatch(r)
            if not m:
                # Không in giá trị ra: có thể người dùng đã ghi thẳng khóa bí mật vào label.
                raise ValueError(f"header {name} phải trỏ tới biến trong .env, dạng env:TEN_BIEN")
            names.append(m[1])
        out.append((name, names))
    if not out:
        raise ValueError("chưa khai báo header nào")
    return out


def resolve(var, lookup, min_len=1):
    val = lookup(var)
    if not val:
        raise ValueError(f"biến {var} chưa có giá trị trong .env")
    if not VALUE_RE.fullmatch(val):
        raise ValueError(f"biến {var} chỉ được chứa chữ, số và . _ ~ + / = : @ , -")
    if len(val) < min_len:
        raise ValueError(f"biến {var} quá ngắn, cần ít nhất {min_len} ký tự")
    return val


def parse(labels, lookup, default_upload, default_timeout):
    """lookup(ten_bien) trả về giá trị biến môi trường hoặc None."""
    s = Settings(max_upload=default_upload, timeout=default_timeout)

    def guard(label, fn):
        if label not in labels:
            return None
        try:
            return fn(labels[label])
        except ValueError as e:
            s.errors.append(f"{label}: {e}")
            return None

    s.max_upload = guard(MAX_UPLOAD, parse_size) or default_upload
    s.timeout = guard(TIMEOUT, parse_time) or default_timeout
    s.security = guard(SECURITY, parse_bool)
    guard(HEALTH, parse_path)

    def do_require(text):
        return [(n, [resolve(v, lookup, MIN_REQUIRE_LEN) for v in vs])
                for n, vs in parse_headers(text, multi=True)]

    req = guard(REQUIRE, do_require)
    if req:
        s.require = req
    elif REQUIRE in labels:
        s.require_failed = True

    if INJECT in labels:
        try:
            for name, (var,) in parse_headers(labels[INJECT], multi=False):
                try:
                    s.inject.append((name, resolve(var, lookup)))
                except ValueError as e:
                    s.errors.append(f"{INJECT}: {e}")
                    s.inject.append((name, None))   # vẫn xóa header client tự gửi
        except ValueError as e:
            s.errors.append(f"{INJECT}: {e}")

    s.errors += unknown_labels(labels)
    return s


def unknown_labels(labels):
    return [f"{k}: không có label này, các label hợp lệ: {', '.join(KNOWN)}"
            for k in sorted(labels) if k.startswith(PREFIX) and k not in KNOWN]
