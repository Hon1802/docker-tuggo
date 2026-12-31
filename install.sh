#!/usr/bin/env bash
# Chép bộ này vào /opt/tuggo/app rồi chạy "tuggo init".
# Mọi tham số được chuyển cho init, ví dụ: sudo ./install.sh --email ban@congty.vn --dry-run
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "Hãy chạy bằng sudo hoặc root."; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"
ROOT="${TUGGO_ROOT:-/opt/tuggo}"

for a in "$@"; do
  if [ "$a" = --dry-run ]; then
    command -v python3 >/dev/null || { echo "[dry-run] sẽ cài python3, sau đó chạy tuggo init"; exit 0; }
    exec env TUGGO_ROOT="$ROOT" python3 "$SRC/tuggo" init "$@"
  fi
done

if ! command -v python3 >/dev/null; then
  if command -v apt-get >/dev/null; then
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3
  elif command -v dnf >/dev/null; then
    dnf install -y -q python3
  else
    echo "Chưa có python3, hãy tự cài rồi chạy lại."; exit 1
  fi
fi

if [ "$SRC" != "$ROOT/app" ]; then
  mkdir -p "$ROOT"
  rm -rf "$ROOT/app.new"
  mkdir "$ROOT/app.new"
  for item in tuggo lib core systemd templates server.conf.example; do
    cp -r "$SRC/$item" "$ROOT/app.new/"
  done
  # Thư mục app chỉ chứa mã nguồn, dữ liệu và cấu hình nằm ngoài nó.
  rm -rf "$ROOT/app"
  mv "$ROOT/app.new" "$ROOT/app"
fi
chmod 755 "$ROOT/app/tuggo"
ln -sfn "$ROOT/app/tuggo" /usr/local/bin/tuggo
exec env TUGGO_ROOT="$ROOT" tuggo init "$@"
