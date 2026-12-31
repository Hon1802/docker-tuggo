#!/usr/bin/env bash
# Chạy BÊN TRONG VPS giả lập, sau install.sh. Nhóm: setup, proxy, bad, data, misc, dbonly, deploy, final, update, reboot
set -uo pipefail
A=/opt/tuggo/apps
W=/root/work; mkdir -p $W
FAILED=0
t() { # t "mô tả" "mong đợi" "thực tế"
  if [ "$2" = "$3" ]; then echo "  đạt   $1"; else echo "  HỎNG  $1: mong đợi [$2], nhận [$3]"; FAILED=1; fi; }
has() { case "$3" in *"$2"*) echo "  đạt   $1";; *) echo "  HỎNG  $1: thiếu [$2] trong [${3:0:600}]"; FAILED=1;; esac; }
hasnt() { case "$3" in *"$2"*) echo "  HỎNG  $1: không được có [$2]"; FAILED=1;; *) echo "  đạt   $1";; esac; }
c() { local h=$1 p=$2; shift 2; curl -s --max-time 15 --cacert $W/root.pem --resolve "$h:443:127.0.0.1" --resolve "$h:80:127.0.0.1" "$@" "https://$h$p"; }
code() { c "$@" -o /dev/null -w '%{http_code}'; }
wait_for() { local n=$1; shift; for _ in $(seq "$n"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
envof() { sed -n "s/^$2=//p" "$A/$1/.env"; }

echo_conf='server { listen 80; underscores_in_headers on; client_max_body_size 0;
 location = /xfo { add_header X-Frame-Options DENY; return 200 "x"; }
 location / { default_type text/plain; return 200 "id=$hostname host=$http_host xff=$http_x_forwarded_for proto=$http_x_forwarded_proto up=$http_x_original_uri inj=$http_x_internal_key mid=$http_merchant_id\n"; } }'

setup() {
  docker tag postgres:16-alpine postgres:16; docker tag nginx:alpine nginx:1.28-alpine
  mkdir -p $W/echo; echo "$echo_conf" > $W/echo/default.conf
  printf 'FROM nginx:alpine\nCOPY default.conf /etc/nginx/conf.d/default.conf\n' > $W/echo/Dockerfile
  docker build -q -t echo-api:1.0 $W/echo >/dev/null || exit 1

  # Máy chủ cấp SSL giả lập, mọi tên miền trỏ về nginx-proxy.
  local ip; ip=$(docker inspect -f '{{(index .NetworkSettings.Networks "external-network").IPAddress}}' nginx-proxy)
  docker create --name pebble-tmp ghcr.io/letsencrypt/pebble:latest >/dev/null
  docker cp -q pebble-tmp:/test/certs/pebble.minica.pem $W/minica.pem; docker rm pebble-tmp >/dev/null
  cat > $W/pebble.json <<J
{"pebble":{"listenAddress":"0.0.0.0:14000","managementListenAddress":"0.0.0.0:15000","certificate":"test/certs/localhost/cert.pem","privateKey":"test/certs/localhost/key.pem","httpPort":80,"tlsPort":443,"ocspResponderURL":"","externalAccountBindingRequired":false}}
J
  docker run -d --name challtestsrv --network external-network ghcr.io/letsencrypt/pebble-challtestsrv:latest -defaultIPv6 "" -defaultIPv4 "$ip" >/dev/null
  local dns; dns=$(docker inspect -f '{{(index .NetworkSettings.Networks "external-network").IPAddress}}' challtestsrv)
  docker run -d --name pebble --network external-network -p 127.0.0.1:15000:15000 -e PEBBLE_VA_NOSLEEP=1 -e PEBBLE_WFE_NONCEREJECT=0 \
    -v $W/pebble.json:/cfg.json ghcr.io/letsencrypt/pebble:latest -config /cfg.json -dnsserver "$dns:8053" >/dev/null
  cat > /opt/tuggo/proxy/compose.override.yml <<Y
services:
  nginx-acme:
    environment: { ACME_CA_BUNDLE: /minica.pem }
    volumes: ["$W/minica.pem:/minica.pem:ro"]
Y
  sed -i 's#^ACME_CA_URI=.*#ACME_CA_URI=https://pebble:14000/dir#' /opt/tuggo/server.conf
  local before after; before=$(docker inspect -f '{{.Id}}' nginx-proxy)
  tuggo init --yes > $W/init2.log 2>&1; t "init chạy lại với server.conf mới" 0 $?
  after=$(docker inspect -f '{{.Id}}' nginx-proxy); t "init lần hai không tạo lại nginx-proxy" "$before" "$after"
  has "init lần hai giữ cấu hình log" "giữ nguyên" "$(cat $W/init2.log)"
  wait_for 20 curl -sfk https://127.0.0.1:15000/roots/0 -o $W/root.pem || { docker logs pebble | tail; exit 1; }

  tuggo new shop --domain api.shop.test --image echo-api:1.0 --port 80 --replicas 3 --redis --worker "sleep 3600" > $W/new.log; t "new shop" 0 $?
  has "file mẫu qua được check" "0 lỗi, 0 cảnh báo" "$(cat $W/new.log)"
  sed -i -e 's/# \(tuggo.headers.require:\)/\1/' -e 's/# \(tuggo.headers.inject:\)/\1/' -e 's/max-upload: "100m"/max-upload: "5m"/' $A/shop-prod/docker-compose.yml
  tuggo new blog --env dev --domain api.blog.test --image echo-api:1.0 --port 80 >/dev/null; t "new blog" 0 $?
  tuggo new site --static --spa --domain site.test > $W/new3.log; t "new web tĩnh" 0 $?
  has "web tĩnh qua được check" "0 lỗi, 0 cảnh báo" "$(cat $W/new3.log)"
  tuggo new shop --domain api.shop.test --image x:1 >/dev/null 2>&1; t "new không ghi đè dự án cũ" 1 $?
  mkdir -p $A/legacy; cat > $A/legacy/docker-compose.yml <<'Y'
services:   # compose kiểu cũ, không có label nào của tuggo
  front:
    image: echo-api:1.0
    restart: always
    environment: { VIRTUAL_HOST: old.test, LETSENCRYPT_HOST: old.test }
    networks: [external-network]
  back:
    image: echo-api:1.0
    restart: always
    environment: { VIRTUAL_HOST: old.test, VIRTUAL_PATH: /api/, LETSENCRYPT_HOST: old.test }
    labels: { tuggo.max-upload: 2m }
    networks: [external-network]
networks: { external-network: { external: true } }
Y
  local p; for p in shop-prod blog-dev site-prod legacy; do (cd $A/$p && docker compose up -d --quiet-pull >$W/up-$p.log 2>&1 || cat $W/up-$p.log) & done; wait
  for h in api.shop.test api.blog.test site.test old.test; do
    wait_for 60 c $h / -f -H "X-Api-Key: $(envof shop-prod GATE_KEY)"; t "$h có HTTPS hợp lệ" 0 $?; done
}

proxy() {
  local K I out; K=$(envof shop-prod GATE_KEY); I=$(envof shop-prod INTERNAL_KEY)
  t "http chuyển sang https" 301 "$(curl -s -o /dev/null -w '%{http_code}' --resolve api.blog.test:80:127.0.0.1 http://api.blog.test/)"
  # Mỗi tiến trình nginx đếm riêng và bắt đầu từ bản sao đầu tiên, nên phải gửi nhiều hơn hẳn số tiến trình.
  out=$(for _ in $(seq 200); do c api.shop.test / -H "X-Api-Key: $K" | cut -d' ' -f1; done | sort | uniq -c)
  t "3 bản sao đều nhận request, mỗi bản ít nhất 20/200" 3 "$(echo "$out" | awk '$1>=20' | wc -l)"
  head -c 3000000 /dev/zero > $W/3m; head -c 6000000 /dev/zero > $W/6m
  t "shop giới hạn 5m: gửi 3 MB" 200 "$(code api.shop.test / -H "X-Api-Key: $K" --data-binary @$W/3m)"
  t "shop giới hạn 5m: gửi 6 MB" 413 "$(code api.shop.test / -H "X-Api-Key: $K" --data-binary @$W/6m)"
  t "blog giới hạn 100m: gửi 6 MB" 200 "$(code api.blog.test / --data-binary @$W/6m)"
  t "cùng domain, /api/ giới hạn 2m" 413 "$(code old.test /api/ --data-binary @$W/3m)"
  t "cùng domain, / dùng mặc định" 200 "$(code old.test / --data-binary @$W/3m)"
  t "require: không có khóa" 403 "$(code api.shop.test /)"
  t "require: sai khóa" 403 "$(code api.shop.test / -H 'X-Api-Key: sai')"
  t "require: sai hoa thường" 403 "$(code api.shop.test / -H "X-Api-Key: ${K^^}")"
  t "require: thừa ký tự cuối" 403 "$(code api.shop.test / -H "X-Api-Key: ${K}x")"
  t "require: đúng khóa" 200 "$(code api.shop.test / -H "X-Api-Key: $K")"
  t "require: OPTIONS được qua cho CORS" 200 "$(code api.shop.test / -X OPTIONS)"
  out=$(c api.shop.test /abc?x=1 -H "X-Api-Key: $K" -H 'X-Internal-Key: gia-mao' -H 'merchant_id: 77')
  has "inject ghi đè giá trị giả mạo" "inj=$I " "$out"
  has "Host còn nguyên" "host=api.shop.test " "$out"
  has "X-Forwarded-Proto còn nguyên" "proto=https " "$out"
  has "X-Original-URI còn nguyên" "up=/abc?x=1 " "$out"
  hasnt "X-Forwarded-For có giá trị" "xff= " "$out"
  has "header merchant_id tới được API" "mid=77" "$out"
  out=$(c api.shop.test / -I -H "X-Api-Key: $K" | tr -d '\r' | tr A-Z a-z)
  has "có HSTS" "strict-transport-security: max-age=" "$out"
  has "có X-Frame-Options" "x-frame-options: sameorigin" "$out"
  has "có nosniff" "x-content-type-options: nosniff" "$out"
  out=$(c old.test /xfo -I | tr -d '\r' | tr A-Z a-z | grep x-frame-options)
  t "app tự gửi thì giữ bản của app, không trùng" "x-frame-options: deny" "$out"
  t "header chuẩn khớp template nginx-proxy đang chạy" "" "$(diff <(docker exec nginx-proxy grep '^proxy_set_header' /etc/nginx/conf.d/default.conf | sort) \
    <(cd /opt/tuggo/app/lib && python3 -c 'from tuggo.render import STANDARD_HEADERS as H
for n, v in H: print(f"proxy_set_header {n} {v};")' | sort))"
  t "SPA trả index.html" 200 "$(code site.test /san-pham/1)"
  t "web tĩnh chặn .env" 404 "$(code site.test /.env)"
  t "web tĩnh chặn .git" 404 "$(code site.test /.git/config)"
}

bad() {
  mkdir -p $A/bad $A/lb
  cat > $A/bad/docker-compose.yml <<'Y'
services:
  size: { image: echo-api:1.0, environment: { VIRTUAL_HOST: size.test }, labels: { tuggo.max-upload: 100mb }, networks: [external-network] }
  gate: { image: echo-api:1.0, environment: { VIRTUAL_HOST: gate.test }, labels: { tuggo.headers.require: "X-Key=env:KHONG_CO" }, networks: [external-network] }
networks: { external-network: { external: true } }
Y
  out=$(cd $A/bad && tuggo check); t "check trả mã lỗi" 1 $?
  has "check chỉ ra 100mb" "100mb" "$out"; has "check chỉ ra biến thiếu" "KHONG_CO" "$out"
  (cd $A/bad && docker compose up -d >/dev/null 2>&1); sleep 5
  t "thiếu khóa thì chặn, không mở" 503 "$(curl -sk -o /dev/null -w '%{http_code}' --resolve gate.test:80:127.0.0.1 http://gate.test/)"
  t "dự án khác không ảnh hưởng" 200 "$(code api.blog.test /)"
  has "status báo lỗi" "100mb" "$(tuggo status)"
  docker exec nginx-proxy nginx -t 2>/dev/null; t "nginx vẫn hợp lệ" 0 $?

  # Label load balance sai đi thẳng vào nginx-proxy, agent không chặn được: phải báo động rõ.
  cat > $A/lb/docker-compose.yml <<'Y'
services:
  x: { image: echo-api:1.0, environment: { VIRTUAL_HOST: lb.test }, labels: { com.github.nginx-proxy.nginx-proxy.loadbalance: least_conn }, networks: [external-network] }
networks: { external-network: { external: true } }
Y
  has "check bắt được thiếu dấu ;" "dấu chấm phẩy" "$(cd $A/lb && tuggo check)"
  (cd $A/lb && docker compose up -d >/dev/null 2>&1); sleep 6
  has "status báo nginx bị chặn" "mọi thay đổi mới bị chặn" "$(tuggo status)"
  t "website cũ vẫn chạy" 200 "$(code api.blog.test /)"
  (cd $A/lb && docker compose down >/dev/null 2>&1); (cd $A/bad && docker compose down >/dev/null 2>&1); sleep 5
  tuggo status >/dev/null; t "gỡ dự án lỗi thì hết báo động" 0 $?
}

data() {
  local D="docker compose --project-directory $A/shop-prod" U; U="$D exec -T db psql -U shop -d shop -Atc"
  $U "create table orders(id serial primary key, note text); insert into orders(note) select 'đơn '||g from generate_series(1,1000) g" >/dev/null
  tuggo backup shop-prod > $W/backup.log; t "backup" 0 $?
  t "file backup chỉ root đọc được" 600 "$(stat -c %a /opt/tuggo/backups/shop-prod/db/*.dump | sort -u)"
  $U "delete from orders where id > 10" >/dev/null
  $D exec -T db sh -c 'while true; do psql -U shop -d shop -c "select 1" >/dev/null 2>&1; done' & local hammer=$!
  $D exec -T db psql -U shop -d shop -c 'select pg_sleep(40)' >/dev/null 2>&1 &
  tuggo restore shop-prod > $W/r1.log; t "restore không swap" 0 $?
  t "restore không swap thì DB cũ nguyên vẹn" 10 "$($U 'select count(*) from orders')"
  has "restore in số dòng so sánh" "public.orders" "$(cat $W/r1.log)"
  tuggo restore shop-prod > $W/r1a.log 2>&1 & local ra=$!; tuggo restore shop-prod > $W/r1b.log 2>&1; t "hai restore cùng lúc: lệnh 1" 0 $?
  wait $ra; t "hai restore cùng lúc: lệnh 2" 0 $?
  t "hai restore cùng lúc: hai DB khác nhau" 2 "$(grep -ho 'shop_restore_[0-9]*' $W/r1a.log $W/r1b.log | sort -u | wc -l)"
  tuggo restore shop-prod --swap --yes > $W/r2.log 2>&1; t "restore --swap khi app đang kết nối" 0 $?
  kill $hammer 2>/dev/null
  t "khôi phục đủ 1000 dòng" 1000 "$($U 'select count(*) from orders')"
  t "restore từ file hỏng bị từ chối" 1 "$(head -c 100 /dev/urandom > $W/x.dump; tuggo restore shop-prod --file $W/x.dump >/dev/null 2>&1; echo $?)"
  t "sau đó DB vẫn nguyên" 1000 "$($U 'select count(*) from orders')"
  systemctl start tuggo-backup.service; t "backup qua systemd" 0 $?
}

misc() {
  local s b; s=$(docker compose --project-directory $A/shop-prod exec -T db hostname -i | tr -d '\r'); b=$(docker compose --project-directory $A/blog-dev exec -T db hostname -i | tr -d '\r')
  t "shop gọi db trúng DB của shop" "$s" "$(docker compose --project-directory $A/shop-prod exec -T api getent hosts db | awk '{print $1}')"
  t "blog gọi db trúng DB của blog" "$b" "$(docker compose --project-directory $A/blog-dev exec -T api getent hosts db | awk '{print $1}')"
  t "đối chứng: shop kết nối được DB của mình" 0 "$(docker compose --project-directory $A/shop-prod exec -T api nc -z -w 2 "$s" 5432 >/dev/null 2>&1; echo $?)"
  t "shop không kết nối được DB của blog" 1 "$(docker compose --project-directory $A/shop-prod exec -T api nc -z -w 2 "$b" 5432 >/dev/null 2>&1; echo $?)"
  t "Redis từ chối khi không có mật khẩu" "NOAUTH" "$(docker compose --project-directory $A/shop-prod exec -T -e REDISCLI_AUTH= redis redis-cli ping 2>/dev/null | cut -d' ' -f1)"
  t ".env chỉ root đọc được" 600 "$(stat -c %a $A/shop-prod/.env)"
  t "file chứa khóa trong proxy không lộ" 700 "$(stat -c %a /opt/tuggo/proxy/tuggo.d)"
  # Đổi khóa: thêm khóa mới, giữ khóa cũ, không khởi động lại container.
  local old new; new=khoa-moi-$(openssl rand -hex 12); old=$(envof blog-dev GATE_KEY)
  sed -i 's/# tuggo.headers.require: .*/tuggo.headers.require: "X-Api-Key=env:GATE_KEY"/' $A/blog-dev/docker-compose.yml
  (cd $A/blog-dev && docker compose up -d >/dev/null 2>&1); sleep 4
  t "blog bật require: thiếu khóa" 403 "$(code api.blog.test /)"
  t "blog bật require: khóa cũ" 200 "$(code api.blog.test / -H "X-Api-Key: $old")"
  sed -i "s/^GATE_KEY=.*/GATE_KEY=$new/" $A/blog-dev/.env; tuggo apply >/dev/null; sleep 1
  t "đổi khóa rồi apply: khóa mới" 200 "$(code api.blog.test / -H "X-Api-Key: $new")"
  t "đổi khóa rồi apply: khóa cũ hết dùng" 403 "$(code api.blog.test / -H "X-Api-Key: $old")"
  sed -i 's/ tuggo.headers.require: .*/ # tuggo.headers.require: "X-Api-Key=env:GATE_KEY"/' $A/blog-dev/docker-compose.yml
  (cd $A/blog-dev && docker compose up -d >/dev/null 2>&1); sleep 4
  t "bỏ label thì hết chặn" 200 "$(code api.blog.test /)"
  docker compose --project-directory $A/blog-dev exec -T db psql -U blog -d blog -c 'create table if not exists giu(id int)' 2>/dev/null >/dev/null
  (cd $A/blog-dev && docker compose down -v >/dev/null 2>&1; docker compose up -d >/dev/null 2>&1)
  has "docker compose down -v không mất DB" "giu" "$(docker compose --project-directory $A/blog-dev exec -T db psql -U blog -d blog -Atc '\dt')"
  local pid pid2; pid=$(systemctl show -P MainPID tuggo-agent); kill -9 "$pid"; sleep 6; pid2=$(systemctl show -P MainPID tuggo-agent)
  t "agent bị giết thì có tiến trình mới" khác "$([ "$pid2" != 0 ] && [ "$pid2" != "$pid" ] && echo khác || echo "pid $pid -> $pid2")"
}

mkver() { # mkver <phiên bản> <lệnh khởi động> <mã trả về của /health>
  mkdir -p $W/v$1
  echo "server { listen 80; location = /health { return $3 'h'; } location / { default_type text/plain; return 200 'ver=$1 id=\$hostname\n'; } }" > $W/v$1/default.conf
  printf 'FROM nginx:alpine\nCOPY default.conf /etc/nginx/conf.d/default.conf\nCMD %s\n' "$2" > $W/v$1/Dockerfile
  docker build -q -t ver:$1 $W/v$1 >/dev/null; }
stable() { # 8 giây liền đều đạt: acme-companion gỡ rồi gắn lại chứng chỉ khi domain vừa tắt đã bật lại
  local n=0 i; for i in $(seq 60); do if c $1 / -f >/dev/null 2>&1; then n=$((n+1)); else n=0; fi; [ $n -ge 8 ] && return 0; sleep 1; done; return 1; }
ver() { c "$1" / | cut -d' ' -f1; }
traffic() { # gửi GET và POST liên tục, ghi "mã giờ thời-gian phương-thức"
  : > $W/t-$1; rm -f $W/stop-$1
  ( while [ ! -f $W/stop-$1 ]; do
      c $1 / -o /dev/null -w "%{http_code} $(date +%T) %{time_total} GET e%{exitcode} tls=%{time_appconnect}\n" >> $W/t-$1
      c $1 / -d x=1 -o /dev/null -w "%{http_code} $(date +%T) %{time_total} POST e%{exitcode} tls=%{time_appconnect}\n" >> $W/t-$1
    done ) & TPID=$!; }
stop_traffic() { # chờ bộ phát dừng hẳn, nếu không nó sẽ chạy lẫn sang test sau
  touch $W/stop-$1; wait $TPID; rm -f $W/stop-$1
  local f=$W/t-$1 n cut; n=$(wc -l < $f)
  # Khi nạp lại, nginx có thể đóng kết nối HTTP/2 vừa bắt tay TLS xong, dù không deploy gì (đo riêng: 2/4756).
  # Request loại này chưa tới ứng dụng. Đếm riêng, tối đa 0,2%; mọi lỗi khác phải bằng 0.
  cut=$(grep -cE '^000 .* e(55|56) tls=0\.0*[1-9]' $f)
  echo "  (đã gửi $n request tới $1, nginx cắt lúc nạp lại: $cut, chậm nhất: $(sort -k3,3 -g $f | tail -1))"
  t "$2" "" "$(grep -v '^200 ' $f | grep -vE '^000 .* e(55|56) tls=0\.0*[1-9]' | head -20)"
  [ $((cut * 500)) -le $n ] || t "$2: số kết nối bị nginx cắt" "<= 0,2%" "$cut/$n"; }

deploy() {
  local R='["nginx","-g","daemon off;"]' out P=$A/dep-prod
  mkver 1 "$R" 200; mkver 2 'sleep 4 && exec nginx -g "daemon off;"' 200; mkver 3 '["sh","-c","echo KHONG-NOI-DUOC-DB; exit 3"]' 200; mkver 4 "$R" 500
  for x in dep-prod one-prod; do [ -d $A/$x ] && tuggo down $x >/dev/null 2>&1; rm -rf $A/$x /opt/tuggo/data/$x /opt/tuggo/releases/$x.json; done
  # --- nạp image ---
  docker save -o $W/v2.tar ver:2; docker rmi ver:2 >/dev/null
  { printf '\xff\xfe'; head -c 2000 $W/v2.tar; } > $W/utf16.tar; has "tar hỏng do PowerShell" "UTF-16" "$(tuggo image load $W/utf16.tar 2>&1)"
  head -c 3000000 $W/v2.tar > $W/cut.tar; has "tar chép dở" "chép chưa xong" "$(tuggo image load $W/cut.tar 2>&1)"
  python3 - $W/arch.tar <<'P'
import sys, tarfile, io, json, platform
other = "amd64" if platform.machine() == "aarch64" else "arm64"
with tarfile.open(sys.argv[1], "w") as t:
    for n, d in (("c", {"architecture": other}), ("manifest.json", [{"Config": "c", "RepoTags": ["x:1"], "Layers": []}])):
        b = json.dumps(d).encode(); i = tarfile.TarInfo(n); i.size = len(b); t.addfile(i, io.BytesIO(b))
P
  has "sai kiến trúc CPU" "--platform linux/" "$(tuggo image load $W/arch.tar 2>&1)"
  has "nạp tar đúng" "ver:2" "$(tuggo image load $W/v2.tar 2>&1)"

  # --- compose, 2 bản sao, kèm worker và DB ---
  tuggo new dep --domain dep.test --image ver:1 --port 80 --replicas 2 --health /health --worker "sleep 3600" >/dev/null; t "new dep" 0 $?
  tuggo up dep-prod >/dev/null 2>&1; t "tuggo up với compose" 0 $?
  wait_for 60 c dep.test / -f; t "dep.test chạy bản 1" ver=1 "$(ver dep.test)"
  stable dep.test; t "dep.test ổn định" 0 $?
  traffic dep.test
  tuggo deploy dep-prod --image ver:2 > $W/d2.log 2>&1; t "deploy bản 2" 0 $?
  stop_traffic dep.test "deploy bản 2 (khởi động chậm 4 giây) không rớt request nào"
  t "đang chạy bản 2" ver=2 "$(ver dep.test)"
  t "vẫn đúng 2 bản sao" 2 "$(docker compose --project-directory $P ps -q api | wc -l)"
  t "worker cũng lên bản 2" ver:2 "$(docker compose --project-directory $P ps worker --format '{{.Image}}')"
  has "có sao lưu DB trước khi thay" ".dump" "$(cat $W/d2.log)"
  has "file compose ghi đúng phiên bản" "image: ver:2" "$(cat $P/docker-compose.yml)"
  t "docker compose up -d sau đó không tạo lại container" "" "$(cd $P && b=$(docker compose ps -q | sort | md5sum); docker compose up -d >/dev/null 2>&1; [ "$b" = "$(docker compose ps -q | sort | md5sum)" ] || echo KHAC)"
  t "deploy khi không có gì đổi" "Không có gì thay đổi" "$(tuggo deploy dep-prod --no-backup | grep -o 'Không có gì thay đổi')"

  traffic dep.test
  out=$(tuggo deploy dep-prod --image ver:3 --no-backup 2>&1); t "bản sập: deploy báo lỗi" 1 $?
  has "bản sập: in log của bản mới" "KHONG-NOI-DUOC-DB" "$out"
  tuggo deploy dep-prod --image ver:4 --no-backup --timeout 8 > $W/d4.log 2>&1; t "bản /health trả 500: deploy báo lỗi" 1 $?
  has "bản 500: nêu lý do" "/health trả về 500" "$(cat $W/d4.log)"
  tuggo deploy dep-prod --image khong-co/ver:9 --no-backup >/dev/null 2>&1; t "image không thuộc dự án" 1 $?
  stop_traffic dep.test "ba lần deploy hỏng không rớt request nào"
  t "vẫn chạy bản 2" ver=2 "$(ver dep.test)"
  has "file compose trở lại bản 2" "image: ver:2" "$(cat $P/docker-compose.yml)"
  t "không sót container chạy thử" "" "$(docker ps -aq --filter name=-thu)"

  traffic dep.test
  tuggo rollback dep-prod > $W/rb.log 2>&1; t "rollback" 0 $?
  stop_traffic dep.test "rollback không rớt request nào"
  t "về bản 1" ver=1 "$(ver dep.test)"
  has "releases đánh dấu bản đang chạy" "-> " "$(tuggo releases dep-prod | grep ver:1)"
  tuggo rollback dep-prod >/dev/null 2>&1; t "hết bản cũ thì báo lỗi" 1 $?

  # --- worker sập sau khi api đã thay: phải lùi cả hai ---
  sed -i 's/command: "sleep 3600"/command: "sh -c \x27exit 5\x27"/' $P/docker-compose.yml
  tuggo deploy dep-prod --image ver:2 --no-backup > $W/dw.log 2>&1; t "worker sập: deploy báo lỗi" 1 $?
  t "worker sập: api lùi về bản 1" ver=1 "$(ver dep.test)"
  t "worker sập: vẫn đúng 2 bản sao" 2 "$(docker compose --project-directory $P ps -q api | wc -l)"

  # --- YAML, 1 bản sao, tag latest bị thay nội dung ---
  docker tag ver:1 one:latest
  tuggo new one --yaml --domain one.test --image one:latest --port 80 --health /health --redis >/dev/null; t "new --yaml" 0 $?
  tuggo up one-prod >/dev/null 2>&1; t "tuggo up với YAML" 0 $?
  wait_for 60 c one.test / -f; t "one.test chạy" ver=1 "$(ver one.test)"
  t "YAML: mật khẩu tự sinh, chỉ root đọc" 600 "$(stat -c %a $A/one-prod/.env)"
  out=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' one-prod-api-1)
  has "YAML: api nhận biến DB" "DB_HOST=db" "$out"; has "YAML: api nhận mật khẩu" "DB_PASSWORD=$(envof one-prod DB_PASSWORD)" "$out"
  local pw; pw=$(envof one-prod DB_PASSWORD)
  docker tag ver:2 one:latest; docker save -o $W/one.tar one:latest; docker tag ver:1 one:latest
  tuggo image load $W/one.tar > $W/ol.log; has "latest được gắn phiên bản theo thời gian" "one:20" "$(cat $W/ol.log)"
  stable one.test; t "one.test ổn định" 0 $?
  traffic one.test
  tuggo deploy one-prod --no-backup > $W/o2.log 2>&1; t "deploy YAML với latest" 0 $?
  t "one.test lên bản 2" ver=2 "$(ver one.test)"
  tuggo rollback one-prod > $W/orb.log 2>&1; t "rollback với latest" 0 $?
  stop_traffic one.test "1 bản sao: deploy rồi rollback không rớt request nào"
  # Lặp lại với bản khởi động chậm: lỗi "no live upstreams" chỉ lộ ra khi có đúng 1 bản sao.
  traffic one.test
  for i in 1 2 3; do tuggo deploy one-prod --image $(grep -o 'one:20[0-9-]*' $W/ol.log | head -1) --no-backup >/dev/null 2>&1 && tuggo rollback one-prod >/dev/null 2>&1 || t "lặp lần $i" 0 1; done
  stop_traffic one.test "1 bản sao: lặp 3 lần deploy và rollback không rớt request nào"
  t "one.test về bản 1" ver=1 "$(ver one.test)"
  t "mật khẩu DB không bị sinh lại" "$pw" "$(envof one-prod DB_PASSWORD)"
  has "db tunnel in lệnh ssh" "ssh -N -L 5433:" "$(tuggo db tunnel one-prod)"
  hasnt "db tunnel không in mật khẩu" "$pw" "$(tuggo db tunnel one-prod)"
  tuggo down one-prod >/dev/null 2>&1; tuggo up one-prod >/dev/null 2>&1; t "down rồi up lại" 0 $?
  t "status không có lỗi của dep, one" "" "$(tuggo status | grep -E '^  - (dep|one)')"
}

dbonly() {
  local out S n; S=$A/luong1; docker image inspect postgres:16 >/dev/null 2>&1 || docker tag postgres:16-alpine postgres:16
  # Luồng 1: tạo thư mục, cd vào, đặt .env, gọi lệnh.
  mkdir -p $S; printf 'POSTGRES_USER=chu\r\nPOSTGRES_PASSWORD='"'"'Mat$khau#1 dai'"'"'\r\nPOSTGRES_DB=kho\r\nKHAC=giu-nguyen\r\n' > $S/.env
  out=$(cd $S && tuggo new --db-only 2>&1 </dev/null); t "db-only trong thư mục có sẵn .env" 0 $?
  has "in user" "User:      chu" "$out"; has "in database" "Database:  kho" "$out"; has "chỉ nơi lấy mật khẩu" "POSTGRES_PASSWORD trong $S/.env" "$out"
  case "$out" in *'Mat$khau'*) t "không in mật khẩu ra màn hình" "" "lộ";; *) echo "  đạt   không in mật khẩu ra màn hình";; esac
  t "không thêm biến thừa vào .env" 4 "$(wc -l < $S/.env)"; t ".env chỉ root đọc" 600 "$(stat -c %a $S/.env)"
  n() { docker run --rm --network luong1_default -e PGPASSWORD="$1" postgres:16 psql -h luong1-db -U chu -d kho -Atc 'select 1' 2>&1 </dev/null | tail -1; }
  t "dự án khác vào được bằng tên luong1-db" 1 "$(n 'Mat$khau#1 dai')"; has "sai mật khẩu bị từ chối" "password authentication failed" "$(n sai)"
  t "không mở cổng ra host" "" "$(docker port luong1-db-1)"
  has "db info" "Database:  kho" "$(cd $S && tuggo db info 2>&1 </dev/null)"
  has "db tunnel đúng user" "user chu, database kho" "$(tuggo db tunnel luong1 2>&1 </dev/null)"
  has "gọi lại thì không ghi đè" "đã có file cấu hình" "$(cd $S && tuggo new --db-only 2>&1 </dev/null)"
  tuggo backup luong1 </dev/null >/dev/null; t "có trong backup" 1 "$(ls /opt/tuggo/backups/luong1/db/ | grep -c '^kho-')"
  # Dữ liệu cũ: mất file compose và .env, hoặc sai mật khẩu, thì phải báo chứ không tạo mật khẩu mới.
  tuggo down luong1 >/dev/null 2>&1 </dev/null; cp -p $S/.env $W/env.luu; rm $S/docker-compose.yml $S/.env
  has "còn dữ liệu mà thiếu .env" "đã có dữ liệu" "$(cd $S && tuggo new --db-only 2>&1 </dev/null)"
  sed 's/#1/#2/' $W/env.luu > $S/.env; has "mật khẩu khác với dữ liệu cũ" "không đăng nhập được" "$(cd $S && tuggo new --db-only 2>&1 </dev/null)"
  tuggo down luong1 >/dev/null 2>&1 </dev/null; rm $S/docker-compose.yml; cp -p $W/env.luu $S/.env
  has "sai phiên bản với dữ liệu cũ" "thuộc Postgres 16" "$(cd $S && tuggo new --db-only --version 17 2>&1 </dev/null)"
  (cd $S && tuggo new --db-only >/dev/null 2>&1 </dev/null); t "đúng .env thì dùng lại dữ liệu cũ" 0 $?
  # Không có .env: tự sinh. Dấu $ không đặt trong nháy đơn: báo, không chạy với mật khẩu sai.
  out=$(tuggo new luong2 --db-only --memory 256m 2>&1 </dev/null); t "db-only có tên, chưa có .env" 0 $?
  t "tự sinh mật khẩu" 48 "$(envof luong2-prod DB_PASSWORD | tr -d '\n' | wc -c)"; has "tên mặc định" "User:      luong2" "$out"
  mkdir -p $A/luong4; echo 'DB_PASSWORD=abc$def' > $A/luong4/.env
  has "mật khẩu có dấu đô la chưa đặt trong nháy" "nháy đơn" "$(cd $A/luong4 && tuggo new --db-only 2>&1 </dev/null)"; t "không để lại file compose dở" 0 "$(ls $A/luong4 | grep -c compose)"
  # Luồng 2: tự đặt file compose rồi chạy.
  mkdir -p $A/luong3; sed 's/luong2-prod/luong3/g' $A/luong2-prod/docker-compose.yml > $A/luong3/docker-compose.yml; cp $A/luong2-prod/.env $A/luong3/.env
  (cd $A/luong3 && tuggo up >/dev/null 2>&1 </dev/null); t "đặt file compose rồi tuggo up" 0 $?
  for n in luong3-db-1; do wait_for 40 sh -c "docker inspect -f '{{.State.Health.Status}}' $n | grep -q ^healthy"; done; has "db info với compose tự đặt" "luong3-db" "$(tuggo db info luong3 2>&1 </dev/null)"
  has "đứng ở thư mục home thì từ chối" "tạo thư mục riêng" "$(cd /root && tuggo new --db-only 2>&1 </dev/null)"
  mkdir -p /srv/luong3; has "trùng tên dự án khác" "đã được dự án" "$(cd /srv/luong3 && tuggo new --db-only 2>&1 </dev/null)"
  has "cờ không hợp với db-only" "không đi cùng --domain" "$(tuggo new x --db-only --domain a.test 2>&1 </dev/null)"
  has "new thường vẫn đòi domain" "Thiếu tên dự án hoặc --domain" "$(tuggo new x 2>&1 </dev/null)"
  for n in luong1 luong2-prod luong3; do tuggo down $n >/dev/null 2>&1 </dev/null; rm -rf $A/$n /opt/tuggo/data/$n /opt/tuggo/backups/$n; done; rm -rf $A/luong4 /srv/luong3; }

final() {
  local ip; ip=$(hostname -I | awk '{print $1}'); printf "$ip api.shop.test api.blog.test site.test old.test dep.test one.test\n" >> /etc/hosts
  tuggo backup >/dev/null
  tuggo doctor > $W/doctor.log; local r=$?; cat $W/doctor.log; t "doctor không có lỗi" 0 $r
  docker run -d --name ho -p 6390:6379 redis:7-alpine >/dev/null; sleep 1
  has "doctor bắt được Redis hở" "ho: Redis vào được không cần mật khẩu" "$(tuggo doctor)"
  docker rm -f ho >/dev/null; tuggo status
}

mkrel() { # mkrel <phiên bản> <lệnh sửa mã nguồn>: đóng gói một bản phát hành như GitHub
  local d=$W/rel/docker-tuggo-$1; rm -rf $W/rel; mkdir -p $W/rel $GH/archive/refs/tags; cp -r /root/src $d
  echo "__version__ = \"$1\"" > $d/lib/tuggo/__init__.py; sed -i "$FAKE" $d/lib/tuggo/update.py
  (cd $d && eval "$2"); tar -czf $GH/archive/refs/tags/v$1.tar.gz -C $W/rel docker-tuggo-$1
  TAGS="${TAGS:+$TAGS,}{\"name\":\"v$1\"}"; echo "[$TAGS]" > $W/gh/repos/Hon1802/docker-tuggo/tags; }

update() { # GitHub giả chạy trên máy này; mỗi bản phát hành là mã nguồn hiện tại đổi số phiên bản
  local cur ids conf out pid TAGS="" GH=$W/gh/Hon1802/docker-tuggo L=http://127.0.0.1:8099
  local FAKE="s#https://api.github.com#$L#; s#https://github.com#$L#"
  cur=$(tuggo --version); rm -rf $W/gh; mkdir -p $W/gh/repos/Hon1802/docker-tuggo
  (cd $W/gh && exec python3 -m http.server 8099 --bind 127.0.0.1 >/dev/null 2>&1) & pid=$!
  sed -i "$FAKE" /opt/tuggo/app/lib/tuggo/update.py
  ids=$(docker ps -q | sort); conf=$(md5sum /opt/tuggo/server.conf)
  mkrel $cur true; wait_for 10 curl -sf $L/
  has "đang là bản mới nhất" "đã là bản mới nhất" "$(tuggo update)"
  mkrel 90.0.0 "echo x > templates/moi"
  has "--check báo bản mới" "có v90.0.0" "$(tuggo update --check)"; t "--check không cài gì" $cur "$(tuggo --version)"
  has "doctor nhắc có bản mới" "Có bản tuggo mới v90.0.0" "$(tuggo doctor)"
  has "không có người trả lời thì không tự cài" "thêm --yes" "$(tuggo update 2>&1 </dev/null)"; t "chưa cài" $cur "$(tuggo --version)"
  tuggo update --yes > $W/update.log 2>&1 </dev/null; t "update" 0 $?
  t "đã lên bản mới" 90.0.0 "$(tuggo --version)"; t "có file mới của bản mới" x "$(cat /opt/tuggo/app/templates/moi)"
  t "agent chạy bằng bản mới" active "$(systemctl is-active tuggo-agent)"
  t "không container nào bị tạo lại" "$ids" "$(docker ps -q | sort)"; t "server.conf giữ nguyên" "$conf" "$(md5sum /opt/tuggo/server.conf)"
  t "website vẫn chạy" 200 "$(code api.blog.test /)"

  mkrel 91.0.0 "echo 'x = (' > lib/tuggo/cli.py"
  has "bản không chạy được bị chặn từ đầu" "không chạy được trên server này" "$(tuggo update --yes 2>&1)"; t "vẫn bản cũ" 90.0.0 "$(tuggo --version)"
  mkrel 92.0.0 "sed -i 's/^    def units(self):/&\n        raise Fail(\"hong\")/' lib/tuggo/setup.py"
  out=$(tuggo update --yes 2>&1); t "init của bản mới lỗi" 1 $?; has "báo đã trở lại" "đã trở lại 90.0.0" "$out"
  t "trở lại bản cũ" 90.0.0 "$(tuggo --version)"; t "agent vẫn chạy" active "$(systemctl is-active tuggo-agent)"
  mkrel 93.0.0 "sed -i '\$i touch $W/dang-cai; sleep 30' install.sh"; rm -f $W/dang-cai
  tuggo update --yes >/dev/null 2>&1 & local up=$!; wait_for 30 test -e $W/dang-cai
  t "đang cài dở" 93.0.0 "$(tuggo --version)"; kill -HUP $up; wait $up
  t "rớt SSH giữa chừng: trở lại bản cũ" 90.0.0 "$(tuggo --version)"; t "agent vẫn chạy sau khi rớt SSH" active "$(systemctl is-active tuggo-agent)"
  t "website vẫn chạy sau các lần hỏng" 200 "$(code api.blog.test /)"

  tuggo update --to v$cur --yes >/dev/null 2>&1; t "--to trở lại bản đầu" $cur "$(tuggo --version)"
  t "không để lại thư mục tạm" "" "$(ls -d /opt/tuggo/.update-* /opt/tuggo/app.new 2>/dev/null)"
  kill $pid; sed -i "s#$L\"#https://github.com\"#; s#^API = .*#API = \"https://api.github.com\"#" /opt/tuggo/app/lib/tuggo/update.py
  t "mã nguồn đã cài trùng bản gốc" "" "$(diff /root/src/lib/tuggo/update.py /opt/tuggo/app/lib/tuggo/update.py)"
}

reboot() {
  wait_for 40 docker exec nginx-proxy nginx -t; local h
  for h in api.shop.test api.blog.test site.test; do wait_for 40 c $h / -f -H "X-Api-Key: $(envof shop-prod GATE_KEY)"; t "sau khởi động lại: $h" 0 $?; done
  t "sau khởi động lại: agent" active "$(systemctl is-active tuggo-agent)"
  ! command -v ufw >/dev/null || t "sau khởi động lại: tường lửa" "Status: active" "$(ufw status | head -1)"
  t "sau khởi động lại: require còn hiệu lực" 403 "$(code api.shop.test /)"
}

for g in "$@"; do echo "== $g"; "$g"; done
exit $FAILED
