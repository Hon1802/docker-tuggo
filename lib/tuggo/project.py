"""Một dự án: thư mục có file compose hoặc tuggo.yml."""
import json
import re
from contextlib import contextmanager
from pathlib import Path

from . import yamlproj
from .common import APPS, ROOT, Fail, container_labels, docker, inspect_all, write_atomic

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
OVERRIDES = ("compose.override.yaml", "compose.override.yml",
             "docker-compose.override.yaml", "docker-compose.override.yml")
RELEASES = ROOT / "releases"


class Project:
    def __init__(self, directory):
        self.dir = Path(directory).resolve()
        self.is_yaml = (self.dir / yamlproj.FILE).exists()
        if self.is_yaml:
            self.sources = [self.dir / yamlproj.FILE]
            self.args = ["-f", str(self.dir / yamlproj.OUT)]
        else:
            base = [f for f in COMPOSE_FILES if (self.dir / f).exists()][:1]
            if not base:
                raise Fail(f"Không thấy file compose hay {yamlproj.FILE} trong {self.dir}")
            self.sources = [self.dir / f for f in base + [o for o in OVERRIDES if (self.dir / o).exists()][:1]]
            self.args = [a for f in self.sources for a in ("-f", str(f))]
        self.refresh()

    def refresh(self):
        """Đọc lại từ file nguồn, gọi sau mỗi lần sửa image."""
        if self.is_yaml:
            yamlproj.generate(self.dir)
        p = self.compose("config", "--format", "json", check=False)
        if p.returncode != 0:
            raise Fail(f"File compose chưa hợp lệ:\n{p.stderr.strip()}")
        self.model = json.loads(p.stdout)
        self.name = self.model["name"]
        self.services = self.model.get("services") or {}

    def compose(self, *args, **kw):
        return docker("compose", *self.args, "--project-directory", str(self.dir), *args, cwd=str(self.dir), **kw)

    def containers(self, service=None, running_only=False):
        out = []
        for c in inspect_all(running_only):
            labels = container_labels(c)
            if (labels.get("com.docker.compose.project") == self.name
                    and labels.get("com.docker.compose.oneoff") != "True"
                    and service in (None, labels.get("com.docker.compose.service"))):
                out.append(c)
        return sorted(out, key=lambda c: c.get("Created", ""))

    def hashes(self):
        rows = self.compose("config", "--hash", "*").stdout.splitlines()
        return dict(r.split() for r in rows if len(r.split()) == 2)

    def set_image(self, old, new):
        """Đổi image ngay trong file nguồn, để docker compose up -d sau này vẫn ra đúng phiên bản."""
        pattern = re.compile(r"""(\bimage:\s*["']?)""" + re.escape(old) + r"""(?=["'\s,}]|$)""", re.M)
        n = 0
        for f in self.sources:
            text = f.read_text(encoding="utf-8")
            text, k = pattern.subn(lambda m: m[1] + new, text)
            if k:
                write_atomic(f, text, f.stat().st_mode & 0o777)
                n += k
        if not n:
            raise Fail(f'Không thấy dòng "image: {old}" trong {", ".join(f.name for f in self.sources)}. '
                       "Nếu image dùng biến, hãy sửa biến đó rồi chạy deploy không kèm --image.")

    def snapshot(self):
        return {f: f.read_text(encoding="utf-8") for f in self.sources}

    def restore(self, snap):
        for f, text in snap.items():
            if f.read_text(encoding="utf-8") != text:
                write_atomic(f, text, f.stat().st_mode & 0o777)
        self.refresh()

    @contextmanager
    def lock(self):
        import fcntl
        RELEASES.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(RELEASES / f".{self.name}.lock", "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Fail(f"{self.name} đang được deploy ở phiên khác")
            yield


def has_project(d):
    return any((d / f).exists() for f in COMPOSE_FILES + (yamlproj.FILE,))


def find(arg=None):
    """arg: tên dự án (shop-prod), đường dẫn, hoặc để trống khi đang đứng trong thư mục dự án."""
    if arg is None:
        return Project(Path.cwd())
    if "/" not in arg and has_project(APPS / arg):
        return Project(APPS / arg)
    if has_project(Path(arg)):
        return Project(arg)
    for c in inspect_all():
        labels = container_labels(c)
        if labels.get("com.docker.compose.project") == arg and arg != "tuggo-core":
            wd = labels.get("com.docker.compose.project.working_dir", "")
            if wd and has_project(Path(wd)):
                return Project(wd)
    raise Fail(f"Không tìm thấy dự án {arg}")


def new_env_password(path, key):
    return new_env_value(path, key)


def new_env_value(path, key, value=None):
    """Chỉ thêm khi chưa có: ghi đè là mất đường vào DB đang chạy. Không có value thì sinh mật khẩu."""
    import os
    import secrets
    from .common import read_env_file
    if read_env_file(path).get(key):
        return False
    text = path.read_text(encoding="utf-8") if path.exists() else "# Sinh tự động. Không đưa file này vào git.\n"
    text = re.sub(rf"^{key}=[ \t]*$\n?", "", text, flags=re.M)
    write_atomic(path, text + ("" if text.endswith("\n") else "\n") + f"{key}={value or secrets.token_hex(24)}\n", 0o600)
    if hasattr(os, "chown"):
        st = path.parent.stat()
        os.chown(path, st.st_uid, st.st_gid)
    return True


