"""tuggo image load: kiểm tra file .tar trước khi nạp."""
import json
import re
import tarfile
import time
from pathlib import Path

from .common import Fail, docker

ARCH = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm"}


def host_arch():
    a = docker("info", "--format", "{{.Architecture}}").stdout.strip()
    return ARCH.get(a, a)


def read_tar(path):
    """Trả về [(tag hoặc None, kiến trúc)] mà không nạp vào Docker."""
    path = Path(path)
    if not path.is_file():
        raise Fail(f"Không thấy file {path}")
    with open(path, "rb") as f:
        head = f.read(4)
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise Fail(f"{path.name} bị hỏng: PowerShell đã ghi file dạng văn bản UTF-16. "
                   "Hãy xuất lại bằng: docker save -o file.tar ten-image:phien-ban (không dùng dấu >)")
    try:
        with tarfile.open(path, "r:*") as t:
            blobs, manifest = {}, None
            for m in t:
                # File cấu hình của image nhỏ; các lớp dữ liệu lớn thì bỏ qua.
                if m.isfile() and (m.name == "manifest.json" or m.size < 1_000_000):
                    blobs[m.name] = t.extractfile(m).read()
            manifest = blobs.get("manifest.json")
            if not manifest:
                raise Fail(f"{path.name} không phải file do docker save tạo ra")
            out = []
            for item in json.loads(manifest):
                arch = json.loads(blobs.get(item["Config"], b"{}")).get("architecture")
                out += [(tag, arch) for tag in item.get("RepoTags") or [None]]
            return out
    except (tarfile.TarError, EOFError, OSError, ValueError, KeyError) as e:
        raise Fail(f"{path.name} bị hỏng hoặc chép chưa xong: {e}")


def image_id(ref):
    p = docker("image", "inspect", "-f", "{{.Id}}", ref, check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def load(path):
    images, host = read_tar(path), host_arch()
    for tag, arch in images:
        if arch and arch != host:
            raise Fail(f"{tag or 'image'} dành cho {arch}, server này là {host} nên không chạy được. "
                       f"Hãy build lại: docker build --platform linux/{host} -t {tag or 'ten:phien-ban'} .")
    before = {tag: image_id(tag) for tag, _ in images if tag}
    docker("load", "-i", str(path), timeout=1800)
    stamp, refs = time.strftime("%Y%m%d-%H%M%S"), []
    for tag, _ in images:
        if not tag:
            continue
        repo, _, ver = tag.rpartition(":")
        now = image_id(tag)
        if ver == "latest":
            # latest không quay lui được, nên gắn thêm phiên bản theo thời gian.
            docker("tag", tag, f"{repo}:{stamp}")
            tag = f"{repo}:{stamp}"
        elif before.get(tag) and before[tag] != now:
            print(f"  [CẢNH BÁO] {tag} đã có trên server và vừa bị thay bằng nội dung khác; nên tăng số phiên bản")
        refs.append(tag)
        print(f"  [OK]   {tag}")
    return refs


def repo_of(ref):
    ref = ref.split("@")[0]
    return re.sub(r":[^:/]+$", "", ref)
