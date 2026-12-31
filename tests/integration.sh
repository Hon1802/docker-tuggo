#!/usr/bin/env bash
# Kiểm thử thật trên một "VPS" giả lập bằng container. Cần Docker trên máy chạy test.
#   tests/integration.sh up       dựng VPS trống
#   tests/integration.sh install  chạy install.sh như người dùng
#   tests/integration.sh images   nạp image dùng để test
#   tests/integration.sh test <nhóm>   setup, misc, dbonly, deploy, final, update (xem tests/inner.sh)
#   tests/integration.sh parallel      proxy, data, bad cùng lúc
#   tests/integration.sh scan     quét cổng từ bên ngoài
#   tests/integration.sh reboot   khởi động lại VPS rồi kiểm tra
#   tests/integration.sh all      toàn bộ các bước trên từ một VPS trống (vài phút)
#   tests/integration.sh down     xóa VPS và volume của nó
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."
BASE="${BASE:-ubuntu:24.04}"      # ví dụ BASE=debian:12 hoặc BASE=amazonlinux:2023 tests/integration.sh up
VPS="tuggo-test-vps${SUFFIX:-}"
IMAGES="nginxproxy/nginx-proxy:1.11.9-alpine nginxproxy/acme-companion:2.8.4 nginx:alpine postgres:16-alpine redis:7-alpine
  ghcr.io/letsencrypt/pebble:latest ghcr.io/letsencrypt/pebble-challtestsrv:latest"

copy() { tar -c --exclude=__pycache__ . | docker exec -i $VPS sh -c 'rm -rf /root/src && mkdir /root/src && tar -x -C /root/src'; }

case "${1:-}" in
  up)
    docker build -q --build-arg BASE=$BASE -f tests/vps/Dockerfile$([[ $BASE == amazonlinux* ]] && echo .amzn || true) -t $VPS tests/vps
    docker run -d --name $VPS --hostname vps --privileged --cgroupns=private \
      --tmpfs /run --tmpfs /tmp \
      -v $VPS-docker:/var/lib/docker -v $VPS-containerd:/var/lib/containerd $VPS
    copy
    docker exec $VPS sh -c 'for i in $(seq 30); do systemctl is-system-running 2>/dev/null | grep -qE "running|degraded" && break; sleep 1; done; systemctl is-system-running || true'
    ;;
  install) docker exec $VPS bash /root/src/install.sh --yes --email test@example.com ;;
  images) docker save $IMAGES | docker exec -i $VPS docker load ;;
  copy) copy ;;
  test) copy; docker exec $VPS bash /root/src/tests/inner.sh "${@:2}" ;;
  # Ba nhóm không đụng nhau chạy song song; misc đổi cấu hình blog nên phải chạy sau.
  parallel)
    copy; pids=()
    for g in proxy data bad; do docker exec $VPS bash /root/src/tests/inner.sh $g & pids+=($!); done
    r=0; for p in "${pids[@]}"; do wait "$p" || r=1; done; exit $r ;;
  # Quét từ một container khác, tức là nhìn VPS như từ internet.
  scan)
    ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $VPS)
    docker exec -d $VPS python3 -m http.server 9999; sleep 1
    open=$(docker run --rm nginx:alpine sh -c "for p in 80 443 2222 2375 5000 5432 6379 8080 9999 14000 15000; do nc -z -w 1 $ip \$p && echo \$p; done; true" | tr '\n' ' ')
    docker exec $VPS pkill -f 'http.server 9999'
    # 9999 là cổng mở thử. Ubuntu/Debian có tường lửa trong máy nên phải bị chặn; Amazon Linux dựa vào Security Group.
    want="80 443 2222 "; docker exec $VPS test -e /etc/system-release && want="80 443 2222 9999 "
    echo "Cổng mở từ ngoài: $open (mong đợi: $want)"; [ "$open" = "$want" ] ;;
  reboot) docker restart -t 20 $VPS >/dev/null; docker exec $VPS bash /root/src/tests/inner.sh reboot ;;
  all) for step in up install images "test setup" parallel "test misc dbonly deploy final update" scan reboot scan; do
      echo "##### $step"; "$0" $step || { echo "##### HỎNG ở bước: $step"; exit 1; }; done; echo "##### TẤT CẢ ĐẠT" ;;
  down) docker rm -f $VPS; docker volume rm $VPS-docker $VPS-containerd ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
