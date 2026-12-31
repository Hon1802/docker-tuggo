"""tuggo update: tải bản tuggo mới từ GitHub, cài vào, hỏng thì tự trở lại bản cũ."""
import io
import json
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

from . import __version__
from .common import CODE, ROOT, Fail, config, confirm, run

API = "https://api.github.com"
WEB = "https://github.com"
LIMIT = 50_000_000
OLD = ROOT / "app.old"
DOCTOR_ISSUES = 3       # "tuggo init" cài xong nhưng doctor thấy lỗi (ví dụ DNS của một domain): không phải cài hỏng


def parse(tag):
    """v1.2.3 -> (1, 2, 3). Tag kiểu khác (v1.2.3-rc1, latest) không phải bản phát hành: None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(map(int, m.groups())) if m else None


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "tuggo-update"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(LIMIT + 1)
    except urllib.error.HTTPError as e:
        why = {403: "GitHub giới hạn số lần hỏi, thử lại sau một giờ", 404: "không có repo hoặc phiên bản này"}
        raise Fail(f"Không tải được {url}: {why.get(e.code, f'mã {e.code}')}")
    except OSError as e:
        raise Fail(f"Không tải được {url}: {e}")
    if len(data) > LIMIT:
        raise Fail(f"{url} lớn bất thường, đã hủy")
    return data


def repo():
    r = config()["UPDATE_REPO"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", r):
        raise Fail(f"server.conf: UPDATE_REPO phải có dạng chủ/tên-repo, nhận được {r}")
    return r


def releases(timeout=60):
    """Các tag phát hành, mới nhất đứng đầu."""
    try:
        names = [t["name"] for t in json.loads(fetch(f"{API}/repos/{repo()}/tags?per_page=100", timeout))]
    except (ValueError, TypeError, KeyError):
        raise Fail("GitHub trả về nội dung lạ, thử lại sau")
    return sorted((t for t in names if parse(t)), key=parse, reverse=True)


def newer(timeout=60):
    """Tag mới hơn bản đang cài, không có thì None."""
    tags = releases(timeout)
    return tags[0] if tags and parse(tags[0]) > parse(__version__) else None


def unpack(data, dest):
    """Giải nén bỏ thư mục gốc. Chỉ nhận file và thư mục thường nằm trong dest."""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            for m in t:
                parts = PurePosixPath(m.name).parts
                if m.name.startswith("/") or ".." in parts or not (m.isfile() or m.isdir()):
                    raise Fail(f"Gói tải về có mục không hợp lệ: {m.name}")
                target = dest.joinpath(*parts[1:])
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(t.extractfile(m).read())
    except (tarfile.TarError, EOFError, OSError) as e:
        raise Fail(f"Gói tải về bị hỏng: {e}")


def verify(src, tag):
    """Chạy thử bản mới trước khi đụng tới bản đang dùng."""
    if not (src / "install.sh").is_file() or not (src / "lib/tuggo/update.py").is_file():
        raise Fail(f"{tag} chưa có lệnh update nên không chuyển sang được. Muốn dùng bản này thì chép tay rồi chạy install.sh")
    p = run([sys.executable, "-B", str(src / "tuggo"), "--version"], check=False)
    if p.returncode:
        raise Fail(f"{tag} không chạy được trên server này:\n{p.stderr.strip()}")
    if parse(p.stdout.strip()) != parse(tag):
        raise Fail(f"Tag {tag} nhưng mã nguồn ghi phiên bản {p.stdout.strip()}. Tác giả quên sửa __version__, chưa cập nhật.")


def install(src):
    """Trả về mã thoát của install.sh. Không đụng tường lửa; việc cần hỏi thì init tự hỏi."""
    return subprocess.run(["bash", str(src / "install.sh"), "--no-firewall"]).returncode


def restore():
    """Đặt lại mã nguồn cũ trước, rồi mới chạy init của nó. Không để tín hiệu nào cắt ngang."""
    for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)
    shutil.rmtree(CODE, ignore_errors=True)
    shutil.copytree(OLD, CODE)
    p = run([sys.executable, str(CODE / "tuggo"), "init", "--no-firewall"], check=False, timeout=900,
            stdin=subprocess.DEVNULL)
    return p.returncode in (0, DOCTOR_ISSUES)


def hangup(*_):
    raise KeyboardInterrupt      # mất phiên SSH giữa chừng thì cũng trở lại bản cũ


def update(to=None, check=False, yes=False):
    if to:
        if not parse(to):
            raise Fail(f"--to nhận phiên bản dạng v1.2.3, nhận được {to}")
        tag = next((t for t in releases() if parse(t) == parse(to)), None)
        if not tag:
            raise Fail(f"Không có phiên bản {to} trên {WEB}/{repo()}/tags")
        if parse(tag) == parse(__version__):
            tag = None
    else:
        tag = newer()
    if not tag:
        print(f"tuggo {__version__} " + ("đang được cài sẵn." if to else "đã là bản mới nhất."))
        return
    print(f"Đang dùng {__version__}, có {tag}. Thay đổi: {WEB}/{repo()}/compare/v{__version__}...{tag}")
    if check:
        print("Cập nhật bằng: tuggo update")
        return
    if CODE != ROOT.resolve() / "app":
        raise Fail(f"Đang chạy từ {CODE}, không phải bản đã cài ở {ROOT / 'app'}. Hãy dùng git pull rồi chạy install.sh")
    if not confirm(f"Cài {tag}? Dự án, dữ liệu và server.conf giữ nguyên.", yes):
        raise Fail("Chưa cập nhật. Chạy không có người trả lời thì thêm --yes.")

    with tempfile.TemporaryDirectory(prefix=".update-", dir=str(ROOT)) as tmp:
        src = Path(tmp)
        print(f"  ... tải {tag}", flush=True)
        unpack(fetch(f"{WEB}/{repo()}/archive/refs/tags/{tag}.tar.gz"), src)
        verify(src, tag)
        shutil.rmtree(OLD, ignore_errors=True)
        shutil.copytree(CODE, OLD)
        signal.signal(signal.SIGHUP, hangup)
        signal.signal(signal.SIGTERM, hangup)
        done = False
        try:
            code = install(src)
            done = code in (0, DOCTOR_ISSUES)
        finally:
            if not done:
                good = restore()
        if not done:
            raise Fail(f"Cài {tag} thất bại (mã {code}), đã trở lại {__version__}."
                       + ("" if good else " Bản cũ chạy init cũng lỗi, xem: tuggo doctor"))
    print(f"\nĐã cập nhật {__version__} -> {tag}. Trở lại: tuggo update --to v{__version__}")
