# Giả lập một VPS Ubuntu trống: có systemd và SSH, CHƯA có Docker hay Python.
ARG BASE=ubuntu:24.04
FROM ${BASE}
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    systemd systemd-sysv openssh-server iproute2 iptables curl ca-certificates openssl >/dev/null \
 && rm -f /lib/systemd/system/systemd-resolved.service /lib/systemd/system/multi-user.target.wants/getty.target \
 && systemctl mask systemd-networkd-wait-online.service \
 && mkdir -p /etc/systemd/system/ssh.socket.d \
 && printf '[Socket]\nListenStream=\nListenStream=0.0.0.0:2222\nListenStream=[::]:2222\n' > /etc/systemd/system/ssh.socket.d/port.conf \
 && echo 'Port 2222' > /etc/ssh/sshd_config.d/port.conf \
 && if grep -q 24.04 /etc/os-release; then systemctl enable ssh.socket; else systemctl enable ssh.service; fi
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
