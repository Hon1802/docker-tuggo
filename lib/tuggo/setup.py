"""tuggo init: dựng server mới. Chạy lại nhiều lần vẫn an toàn."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import render as R
from .common import (ACME_CONTAINER, APPS, BACKUPS, CODE, CONF, DATA, DEFAULTS, PROXY, PROXY_CONTAINER, ROOT,
                     TUGGO_D, VHOST_D, Fail, bad, config, confirm, docker, ok, read_env_file,
                     run, warn, write_atomic)
from .labels import parse_size, parse_time

SUPPORTED = {("ubuntu", "22.04"), ("ubuntu", "24.04"), ("debian", "12"), ("amzn", "2023")}
# Amazon Linux có gói docker nhưng không có Compose: tải bản cố định và đối chiếu mã băm.
COMPOSE_VERSION = "v5.8.1"
COMPOSE_SHA256 = {
    "x86_64": "cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359",
    "aarch64": "e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce",
}
COMPOSE_PATH = Path("/usr/local/lib/docker/cli-plugins/docker-compose")
DAEMON_JSON = Path("/etc/docker/daemon.json")
APT_ENV = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}


class Init:
    def __init__(self, email=None, dry=False, yes=False, firewall=True):
        self.email, self.dry, self.yes, self.firewall = email, dry, yes, firewall

    def do(self, desc, fn):
        if self.dry:
            print(f"  [sẽ làm] {desc}")
            return None
        print(f"  ... {desc}", flush=True)
        return fn()

    def sh(self, desc, *args, **kw):
        return self.do(desc, lambda: run(list(args), timeout=900, **kw))

    def packages(self, *pkgs):
        if shutil.which("apt-get"):
            self.sh("cập nhật danh sách gói", "apt-get", "update", "-qq", env=APT_ENV)
            self.sh(f"cài {', '.join(pkgs)}", "apt-get", "install", "-y", "-qq", *pkgs, env=APT_ENV)
        elif shutil.which("dnf"):
            self.sh(f"cài {', '.join(pkgs)}", "dnf", "install", "-y", "-q", *pkgs)
        else:
            raise Fail(f"Không có apt hay dnf, hãy tự cài: {', '.join(pkgs)}")

    def run(self):
        for title, step in (("Hệ điều hành", self.os), ("Cổng 80 và 443", self.ports), ("Docker", self.docker),
                            ("Thư viện", self.yaml), ("Giới hạn log", self.logs), ("Thư mục và cấu hình", self.files),
                            ("Tường lửa", self.ufw), ("Proxy và SSL", self.proxy), ("Dịch vụ nền", self.units)):
            print(f"\n== {title}")
            step()

    # ---- từng bước ----

    def os(self):
        self.release = read_env_file("/etc/os-release")
        ident = (self.release.get("ID", "?"), self.release.get("VERSION_ID", "?"))
        if ident in SUPPORTED:
            ok(f"{ident[0]} {ident[1]}")
        else:
            warn(f"{ident[0]} {ident[1]} chưa được kiểm thử; hỗ trợ chính thức Ubuntu 22.04, 24.04, Debian 12 và Amazon Linux 2023")
        if not Path("/run/systemd/system").exists():
            raise Fail("Server không dùng systemd, chưa hỗ trợ.")

    def ours(self, name):
        """True: container của bộ này. False: có container trùng tên của nơi khác. None: chưa có."""
        if not shutil.which("docker"):
            return None
        p = docker("inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}', name, check=False)
        return None if p.returncode != 0 else p.stdout.strip() == "tuggo-core"

    def ports(self):
        for name in (PROXY_CONTAINER, ACME_CONTAINER):
            if self.ours(name) is False:
                raise Fail(f"Server đã có container {name} của hệ thống khác. "
                           "Bộ này dành cho server mới; dừng lại để không ảnh hưởng website đang chạy.")
        if self.ours(PROXY_CONTAINER):
            ok("đang do nginx-proxy của bộ này dùng")
            return
        busy = [x for x in listening() if x["port"] in (80, 443)]
        if busy:
            who = ", ".join(sorted({f"{x['port']} ({x['proc'] or 'không rõ'})" for x in busy}))
            raise Fail(f"Cổng đang bị chiếm: {who}. Hãy tắt chương trình đó rồi chạy lại.")
        ok("còn trống")

    def docker(self):
        if shutil.which("docker"):
            if run(["docker", "compose", "version"], check=False).returncode != 0:
                if self.release.get("ID") == "amzn":
                    self.compose_binary()
                else:
                    self.packages("docker-compose-plugin")
            ok("đã có sẵn")
            return
        distro = self.release.get("ID")
        if distro == "amzn":
            self.packages("docker")
            self.compose_binary()
            self.sh("bật Docker", "systemctl", "enable", "--now", "docker")
            return
        codename = self.release.get("VERSION_CODENAME")
        if distro not in ("ubuntu", "debian") or not codename:
            raise Fail("Hãy tự cài Docker cho hệ điều hành này theo docs.docker.com rồi chạy lại.")
        self.packages("ca-certificates", "curl")
        url = f"https://download.docker.com/linux/{distro}"

        def repo():
            Path("/etc/apt/keyrings").mkdir(parents=True, exist_ok=True)
            run(["curl", "-fsSL", f"{url}/gpg", "-o", "/etc/apt/keyrings/docker.asc"])
            os.chmod("/etc/apt/keyrings/docker.asc", 0o644)
            arch = run(["dpkg", "--print-architecture"]).stdout.strip()
            Path("/etc/apt/sources.list.d/docker.list").write_text(
                f"deb [arch={arch} signed-by=/etc/apt/keyrings/docker.asc] {url} {codename} stable\n")
        self.do("thêm kho chính thức của Docker", repo)
        self.packages("docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin", "docker-compose-plugin")
        self.sh("bật Docker", "systemctl", "enable", "--now", "docker")

    def compose_binary(self):
        arch = os.uname().machine
        if arch not in COMPOSE_SHA256:
            raise Fail(f"Chưa hỗ trợ kiến trúc {arch}")

        def fetch():
            COMPOSE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = COMPOSE_PATH.with_name(".docker-compose.tmp")
            try:
                run(["curl", "-fsSL", "--retry", "3", "-o", str(tmp),
                     "https://github.com/docker/compose/releases/download/"
                     f"{COMPOSE_VERSION}/docker-compose-linux-{arch}"], timeout=600)
                if hashlib.sha256(tmp.read_bytes()).hexdigest() != COMPOSE_SHA256[arch]:
                    raise Fail("File Docker Compose tải về không khớp mã băm, đã hủy.")
                tmp.chmod(0o755)
                os.replace(tmp, COMPOSE_PATH)
            finally:
                if tmp.exists():
                    tmp.unlink()
        self.do(f"tải Docker Compose {COMPOSE_VERSION} ({arch}) và kiểm tra mã băm", fetch)

    def yaml(self):
        if run(["/usr/bin/python3", "-c", "import yaml"], check=False).returncode == 0:
            ok("đã có thư viện đọc YAML")
        else:
            self.packages("python3-yaml" if shutil.which("apt-get") else "python3-pyyaml")

    def logs(self):
        try:
            cur = json.loads(DAEMON_JSON.read_text()) if DAEMON_JSON.exists() else {}
        except ValueError:
            raise Fail(f"{DAEMON_JSON} không phải JSON hợp lệ, hãy sửa trước.")
        if "log-driver" in cur or "log-opts" in cur:
            ok("Docker đã có cấu hình log riêng, giữ nguyên")
            return
        running = docker("ps", "-q", check=False).stdout.split() if shutil.which("docker") else []
        if running and not self.dry and not confirm(
                f"Cần khởi động lại Docker, {len(running)} container đang chạy sẽ gián đoạn. Tiếp tục?", self.yes):
            warn("bỏ qua, log container có thể làm đầy ổ đĩa")
            return
        cur.update({"log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "3"}})

        def apply():
            DAEMON_JSON.parent.mkdir(exist_ok=True)
            write_atomic(DAEMON_JSON, json.dumps(cur, indent=2) + "\n", 0o644)
            run(["systemctl", "restart", "docker"])
        self.do("giới hạn log mỗi container 10 MB x 3 file, khởi động lại Docker", apply)

    def files(self):
        def make():
            ROOT.mkdir(parents=True, exist_ok=True)
            for d, mode in ((APPS, 0o755), (DATA, 0o711), (BACKUPS, 0o700), (PROXY, 0o755), (VHOST_D, 0o755),
                            (TUGGO_D, 0o700), (PROXY / "certs", 0o755), (PROXY / "html", 0o755),
                            (PROXY / "acme", 0o700)):
                if not d.exists():
                    d.mkdir()
                    d.chmod(mode)
            if not CONF.exists():
                shutil.copyfile(CODE / "server.conf.example", CONF)
                CONF.chmod(0o600)
            if self.email:
                text = CONF.read_text(encoding="utf-8")
                if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", self.email):
                    raise Fail(f"Email không hợp lệ: {self.email}")
                line = f"ACME_EMAIL={self.email}"
                new = re.sub(r"^ACME_EMAIL=.*$", lambda _: line, text, flags=re.M)
                write_atomic(CONF, new if line in new else f"{text}\n{line}\n")
        self.do(f"tạo {ROOT} và server.conf (giữ nguyên nếu đã có)", make)
        self.cfg = cfg = config()
        try:
            parse_size(cfg["DEFAULT_MAX_UPLOAD"])
            parse_time(cfg["DEFAULT_TIMEOUT"])
            assert re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", cfg["BACKUP_TIME"]), "BACKUP_TIME phải có dạng 02:30"
            assert cfg["BACKUP_KEEP_DAYS"].isdigit() and cfg["DISK_WARN_PERCENT"].isdigit(), "số ngày và phần trăm phải là số"
        except (ValueError, AssertionError) as e:
            raise Fail(f"server.conf: {e}")

    def ufw(self):
        if not self.firewall:
            warn("bỏ qua theo yêu cầu")
            return
        ssh = ssh_ports()
        if not shutil.which("ufw") and not shutil.which("apt-get"):
            others = sorted({f"{x['port']} ({x['proc'] or '?'})" for x in listening()
                             if x["public"] and x["port"] not in ssh | {80, 443}})
            ok("dùng tường lửa của nhà cung cấp (Security Group), không cài thêm trong máy")
            print(f"         Hãy chỉ mở các cổng {', '.join(map(str, sorted(ssh | {80, 443})))} ở đó.")
            if others:
                warn(f"các cổng khác đang nghe trên máy: {', '.join(others)}")
            return
        if not ssh:
            warn("không dò được cổng SSH nên KHÔNG bật tường lửa, tránh khóa bạn ngoài server")
            return
        if not shutil.which("ufw"):
            self.packages("ufw")
        active = shutil.which("ufw") and "Status: active" in run(["ufw", "status"], check=False,
                                                                  env={**os.environ, "LC_ALL": "C"}).stdout
        allow = sorted(ssh | {80, 443})
        for p in allow:
            self.sh(f"cho phép cổng {p}/tcp" + (" (SSH)" if p in ssh else ""), "ufw", "allow", f"{p}/tcp")
        if active:
            ok("ufw đang bật sẵn, chỉ bổ sung cổng")
            return
        others = sorted({f"{x['port']} ({x['proc'] or '?'})" for x in listening()
                         if x["public"] and x["port"] not in allow and x["proc"] != "docker-proxy"})
        if others:
            warn(f"bật tường lửa sẽ chặn các cổng đang mở: {', '.join(others)}")
        if not self.dry and not confirm(f"Bật tường lửa, chỉ mở cổng {', '.join(map(str, allow))}?", self.yes):
            warn("chưa bật tường lửa")
            return
        self.sh("mặc định chặn kết nối vào", "ufw", "default", "deny", "incoming")
        self.sh("bật tường lửa", "ufw", "--force", "enable")

    def core(self, *args):
        cfg = self.cfg
        env = {**os.environ, **{k: cfg[k] for k in ("ACME_EMAIL", "ACME_CA_URI", "NETWORK", "TRUST_DOWNSTREAM_PROXY",
                                                    "NGINX_PROXY_IMAGE", "ACME_IMAGE")}, "TUGGO_ROOT": str(ROOT)}
        files = ["-f", str(CODE / "core" / "compose.yml")]
        extra = PROXY / "compose.override.yml"      # chỗ tùy chỉnh riêng, không mất khi cập nhật bộ này
        if extra.exists():
            files += ["-f", str(extra)]
        return run(["docker", "compose", *files, *args], env=env, timeout=900)

    def proxy(self):
        net = self.cfg["NETWORK"]
        if self.dry or docker("network", "inspect", net, check=False).returncode != 0:
            self.sh(f"tạo mạng {net}", "docker", "network", "create", net)

        def up():
            conf = PROXY / "00-tuggo.conf"
            text = R.global_conf(self.cfg["DEFAULT_MAX_UPLOAD"].lower())
            changed = not conf.exists() or conf.read_text(encoding="utf-8") != text
            if changed:
                # Ghi tại chỗ: file này được mount riêng, thay inode thì container không thấy bản mới.
                conf.write_bytes(text.encode())      # write_text(newline=) cần Python 3.10
                conf.chmod(0o644)
            self.core("up", "-d", "--quiet-pull")
            if changed:
                docker("exec", PROXY_CONTAINER, "nginx", "-s", "reload", check=False)
        self.do("chạy nginx-proxy và acme-companion", up)
        for k in ("NGINX_PROXY_IMAGE", "ACME_IMAGE"):      # server.conf được giữ nguyên nên không tự lên theo bản tuggo mới
            if self.cfg[k] != DEFAULTS[k]:
                warn(f"server.conf đang dùng {self.cfg[k]}, bản tuggo này được kiểm thử với {DEFAULTS[k]}. "
                     f"Muốn đổi: sửa {k} rồi chạy tuggo init (website gián đoạn vài giây)")

    def units(self):
        def install():
            for f in sorted((CODE / "systemd").iterdir()):
                text = f.read_text(encoding="utf-8")
                for k, v in (("CODE", CODE), ("ROOT", ROOT), ("BACKUP_TIME", self.cfg["BACKUP_TIME"])):
                    text = text.replace("{{" + k + "}}", str(v))
                write_atomic(Path("/etc/systemd/system") / f.name, text, 0o644)
            run(["systemctl", "daemon-reload"])
            run(["systemctl", "enable", "tuggo-agent.service", "tuggo-backup.timer"])
            run(["systemctl", "restart", "tuggo-agent.service", "tuggo-backup.timer"])
            time.sleep(3)
            if run(["systemctl", "is-active", "tuggo-agent.service"], check=False).stdout.strip() != "active":
                bad("tuggo-agent không chạy được, xem: journalctl -u tuggo-agent")
        self.do("cài tuggo-agent và lịch backup hằng ngày", install)


def listening():
    out = []
    for line in run(["ss", "-H", "-ltnp"], check=False).stdout.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        addr, _, port = cols[3].rpartition(":")
        m = re.search(r'\(\("([^"]+)"', line)
        if port.isdigit():
            addr = addr.strip("[]").split("%")[0]
            out.append({"port": int(port), "proc": m[1] if m else "",
                        "public": not (addr.startswith("127.") or addr == "::1")})
    return out


def ssh_ports():
    """Gộp nhiều nguồn: thiếu một cổng là có thể tự khóa mình ngoài server."""
    ports = {x["port"] for x in listening() if x["proc"].startswith("sshd")}
    for line in run(["sshd", "-T"], check=False).stdout.splitlines() if shutil.which("sshd") else []:
        if line.startswith("port "):
            ports.add(int(line.split()[1]))
    # Ubuntu 24.04 mở SSH qua ssh.socket nên tiến trình nghe cổng là systemd, không phải sshd.
    p = run(["systemctl", "show", "ssh.socket", "-p", "Listen", "-p", "ActiveState"], check=False).stdout
    if "ActiveState=active" in p:
        ports |= {int(x) for x in re.findall(r"^Listen=.*?:(\d+) \(Stream\)", p, re.M)}
    conn = os.environ.get("SSH_CONNECTION", "").split()
    if len(conn) == 4 and conn[3].isdigit():
        ports.add(int(conn[3]))
    return ports
