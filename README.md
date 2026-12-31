# tuggo

Biến một VPS mới thành server Docker chạy được nhiều dự án: nginx proxy, SSL tự động, Postgres/Redis riêng cho từng dự án, backup hằng ngày.

Công cụ này dành cho người tự quản lý một server và muốn đưa web, API lên chạy mà không phải tự viết cấu hình nginx, xin SSL hay viết script backup cho từng dự án. Bạn cài một lần bằng `install.sh`, sau đó dùng lệnh `tuggo`:

- **Thêm dự án** bằng một lệnh, có sẵn file cấu hình và mật khẩu.
- **Cập nhật phiên bản** theo kiểu thay từng container; bản mới không khỏe thì bản cũ vẫn chạy.
- **Quay lui** về bản trước bằng một lệnh.
- **Sao lưu và khôi phục** Postgres, xem trước dữ liệu rồi mới thay.
- **Kiểm tra server**: DNS, SSL, cổng hở, Redis không mật khẩu, ổ đĩa.

Mỗi dự án vẫn là Docker Compose bình thường, nên bạn có thể tự viết compose hoặc chạy `docker compose` khi cần.

Thiết kế và lý do: [THIET-KE.md](THIET-KE.md). Đã xong **giai đoạn 1** (server, compose, backup) và **giai đoạn 2** (deploy, quay lui, YAML).

## Cài đặt

Cần: server Ubuntu 22.04, 24.04, Debian 12 hoặc Amazon Linux 2023, quyền root, cổng 80 và 443 còn trống.
Mọi lệnh `tuggo` cần quyền root; đăng nhập bằng user thường (như `ec2-user`) thì thêm `sudo`.

```bash
# Từ máy của bạn
scp -P <cổng ssh> -r tuggo root@<ip>:/root/

# Trên server
cd /root/tuggo
bash install.sh --dry-run                      # xem trước sẽ làm gì
bash install.sh --email ban@congty.vn
```

Script tự dò cổng SSH và mở cổng đó trước khi bật tường lửa. **Giữ nguyên phiên SSH hiện tại và thử mở một phiên mới** trước khi thoát.
Nếu nhà cung cấp có tường lửa riêng (Security Group), hãy mở 80 và 443 ở đó nữa.
Trên Amazon Linux, script không cài tường lửa trong máy: Security Group là lớp bảo vệ duy nhất, chỉ nên mở SSH, 80 và 443.

## Cập nhật tuggo

```bash
tuggo update --check          # có bản mới không
tuggo update                  # tải bản mới nhất từ GitHub, hỏi lại rồi cài
tuggo update --to v0.2.0      # cài đúng một phiên bản, dùng cả khi muốn trở lại bản cũ
```

- Dự án, database, chứng chỉ và `server.conf` giữ nguyên; tường lửa không bị đụng tới.
- Bản mới được chạy thử trước. Cài lỗi hoặc rớt SSH giữa chừng thì tự trở lại bản cũ.
- Website chỉ gián đoạn vài giây khi bản mới đổi cấu hình của nginx-proxy.
- `tuggo doctor` nhắc khi có bản mới. Tuggo **không tự cập nhật**: nó chạy bằng quyền root nên việc cài luôn do bạn quyết định.
- Server cài từ bản 0.1.0 chưa có lệnh này: chép mã nguồn mới lên và chạy lại `install.sh` một lần.

**Phát hành bản mới** (dành cho tác giả): sửa `__version__` trong `lib/tuggo/__init__.py`, commit, rồi:

```bash
git tag v0.3.0 && git push origin master v0.3.0
```

Server chỉ thấy các tag dạng `v1.2.3`; commit chưa gắn tag thì không ảnh hưởng ai. Dùng bản fork thì đổi `UPDATE_REPO` trong `server.conf` (repo phải công khai).

## Thêm dự án

Trỏ DNS của domain về server trước, sau đó:

```bash
# API có Postgres, Redis, worker và 2 bản sao
tuggo new shop --domain api.shop.com --image shop-api:1.4.0 --port 5000 --replicas 2 --health /api/health --redis --worker "yarn start:worker"
tuggo image load shop-api-1.4.0.tar
tuggo up shop-prod

# Web tĩnh (React, Vue...: thêm --spa)
tuggo new web --domain shop.com --static --spa
# chép bản build vào /opt/tuggo/apps/web-prod/site/ rồi: tuggo up web-prod
```

`tuggo new` sinh sẵn mật khẩu trong `.env`. Trên Windows, xuất image bằng `docker save -o shop-api.tar shop-api:1.4.0`, không dùng dấu `>` của PowerShell vì sẽ làm hỏng file.

**Server chip ARM** (AWS t4g, m7g...): image phải build cho ARM, `docker build --platform linux/arm64 -t shop-api:1.4.0 .`. `tuggo image load` báo ngay nếu sai loại.

## Chỉ cần database

Dự án tạo bằng `tuggo new` đã có Postgres riêng. Khi cần một Postgres đứng một mình, có hai cách:

```bash
# Cách 1: tạo thư mục, đặt .env (không bắt buộc), gọi lệnh. DB chạy luôn.
mkdir /opt/tuggo/apps/khodb && cd /opt/tuggo/apps/khodb
nano .env
tuggo new --db-only                    # thêm --version 17, --memory 1g nếu cần

# Cách 2: tự đặt docker-compose.yml và .env vào thư mục, rồi
tuggo up
```

**Thông tin đăng nhập nằm trong `.env`** của thư mục đó:

```
DB_USERNAME=khodb
DB_PASSWORD='mat-khau-cua-ban'
DB_DATABASE=khodb
```

- Thiếu dòng nào thì lệnh tự thêm dòng đó: user và database lấy theo tên thư mục, mật khẩu sinh ngẫu nhiên. Cũng nhận tên `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`.
- Mật khẩu có `$` hoặc `#` thì đặt trong nháy đơn.
- `tuggo db info` in user, database, địa chỉ kết nối và chỗ lấy mật khẩu; không in mật khẩu ra màn hình.
- Ba giá trị này chỉ có tác dụng ở lần chạy đầu. Sau đó sửa `.env` **không** đổi mật khẩu trong DB; phải đổi bằng `ALTER USER` rồi mới sửa `.env`.
- DB không mở ra internet. Mở từ máy bạn: `tuggo db tunnel`. Dự án khác trên cùng server: nối service vào mạng `khodb_default` (khai báo `external: true`) và dùng host `khodb-db`, cổng 5432.
- Dữ liệu nằm ở `/opt/tuggo/data/khodb`, được backup hằng ngày như các dự án khác.

## Cập nhật phiên bản

```bash
tuggo image load shop-api-1.5.0.tar
tuggo deploy shop-prod --image shop-api:1.5.0
tuggo rollback shop-prod          # về bản trước
tuggo releases shop-prod          # các bản quay lui được (giữ 3 bản cũ)
```

Image nằm trên registry (GHCR, Docker Hub...) thì không cần chép file `.tar`, server tự tải về khi deploy:

```bash
docker login ghcr.io                                         # một lần, nếu image riêng tư (cùng quyền root với tuggo)
tuggo deploy shop-prod --image ghcr.io/ban/shop-api:1.5.0
```

Dòng `image:` trong file của dự án phải là cùng tên `ghcr.io/ban/shop-api`. Mỗi bản dùng một số phiên bản mới: tag đã có trên server thì không được tải lại.

`deploy` sao lưu DB, chạy thử bản mới mà chưa cho nhận request, rồi thay từng container một. Bản mới không khỏe thì bản cũ vẫn chạy và file cấu hình trở lại như trước.

- Đặt label `tuggo.health: "/api/health"` để biết ứng dụng thật sự sẵn sàng. Thiếu nó, script chỉ biết cổng đã mở.
- Trong lúc thay, bản cũ và bản mới chạy song song vài giây, cần đủ RAM cho thêm một container và hai bản phải dùng chung được cấu trúc DB.
- Bản cũ được rút khỏi nginx và chờ tối đa 15 giây cho request đang dở, rồi mới bị dừng. Request dài hơn và kết nối WebSocket sẽ bị ngắt; client WebSocket cần tự kết nối lại.
- Mỗi lần nginx nạp lại cấu hình, một số rất ít kết nối HTTP/2 vừa mở có thể bị đóng (đo được khoảng 1 trong 2.000 khi có tải liên tục). Request đó chưa tới ứng dụng, nên client gọi API cần thử lại khi lỗi kết nối.
- Ứng dụng chỉ nên mở cổng khi đã sẵn sàng: nginx gửi request tới container mới ngay khi cổng mở, không chờ healthcheck.
- Quay lui chỉ đổi image, **không đổi database**.
- Service có `container_name` hoặc `ports` cố định không chạy song song được nên sẽ gián đoạn vài giây.
- `docker compose up -d` vẫn dùng được, nhưng không có chạy thử và quay lui.
- Cần khởi động lại thì tránh `down` rồi `up` ngay: chứng chỉ của domain bị gỡ và gắn lại, HTTPS lỗi vài giây.

## Dùng YAML thay cho compose

Thêm `--yaml` vào `tuggo new` để có `tuggo.yml` ngắn hơn. Script sinh ra `.tuggo/compose.yml` và tự tạo mật khẩu DB, Redis trong `.env`.

```yaml
name: shop
env: prod
postgres: { version: 16, memory: 1g, backup: true }
redis: { memory: 256m }
services:
  api:
    image: shop-api:1.4.0
    domain: api.shop.com
    port: 5000
    replicas: 2
    balance: least_conn
    max_upload: 100m
    timeout: 60s
    health: /api/health
    env: { POSTGRES_HOST: db }      # khi ứng dụng không dùng tên DB_HOST
    headers:
      require: { X-Api-Key: "env:GATE_KEY" }
  web:
    static: ./dist
    domain: shop.com
    spa: true
```

Các mục khác cho service: `path`, `cpu`, `memory`, `command`, `env_file`, `volumes`, `ssl` (`true`, `false`, `test`). Gõ sai tên mục thì script báo lỗi và gợi ý tên đúng. Một thư mục chỉ dùng một trong hai kiểu; dự án YAML luôn chạy bằng `tuggo up`.

## Tự viết compose

Service có domain cần ba thứ: biến môi trường, mạng `external-network`, và label nếu muốn khác mặc định.

```yaml
services:
  api:
    image: shop-api:1.4.0
    restart: unless-stopped
    environment:
      VIRTUAL_HOST: api.shop.com
      VIRTUAL_PORT: "5000"
      LETSENCRYPT_HOST: api.shop.com
    labels:
      tuggo.max-upload: "100m"
      tuggo.timeout: "60s"
    networks: [default, external-network]
networks:
  external-network:
    external: true
```

Chạy bằng `tuggo up` (tự kiểm tra lỗi trước) hoặc `tuggo check` rồi `docker compose up -d`.

| Label | Ví dụ | Mặc định |
|---|---|---|
| `tuggo.max-upload` | `500k`, `100m`, `2g` | `100m` |
| `tuggo.timeout` | `60s`, `10m` | `60s` |
| `tuggo.headers.security` | `false` nếu trang khác cần nhúng iframe | `true` |
| `tuggo.headers.require` | `X-Api-Key=env:GATE_KEY` | không chặn |
| `tuggo.headers.inject` | `X-Internal-Key=env:INTERNAL_KEY` | không gắn |
| `tuggo.health` | `/api/health` | chỉ kiểm tra cổng đã mở |
| `tuggo.backup` | `postgres` (đặt ở service Postgres) | không backup |
| `com.github.nginx-proxy.nginx-proxy.loadbalance` | `least_conn;` hoặc `ip_hash;` (phải có dấu `;`) | lần lượt |

- Khóa bí mật luôn viết dạng `env:TEN_BIEN`, giá trị đặt trong `.env`. Khóa của `require` cần ít nhất 16 ký tự.
- Đổi khóa không gián đoạn: `X-Api-Key=env:GATE_KEY|env:GATE_KEY_CU`.
- Sửa `.env` xong chạy `tuggo apply` để nginx nhận khóa mới. Ứng dụng muốn nhận biến mới thì vẫn phải `docker compose up -d`.
- `require` khai báo sai thì domain trả 503, không mở cửa.
- `security` áp dụng cho cả domain; một service đặt `false` là tắt cho domain đó.

## Lệnh

| Lệnh | Việc làm |
|---|---|
| `tuggo status` | Domain, hạn SSL, giới hạn, lỗi cấu hình |
| `tuggo doctor` | Kiểm tra DNS, SSL, cổng hở, Redis không mật khẩu, backup, ổ đĩa |
| `tuggo up`, `down` `[dự án]` | Chạy, dừng dự án; `down` không xóa dữ liệu |
| `tuggo deploy`, `rollback`, `releases` `[dự án]` | Cập nhật, quay lui, xem phiên bản |
| `tuggo update` | Cập nhật chính tuggo, xem [Cập nhật tuggo](#cập-nhật-tuggo) |
| `tuggo image load <file.tar>` | Kiểm tra rồi nạp image |
| `tuggo new --db-only` | Tạo và chạy một Postgres trong thư mục đang đứng |
| `tuggo db info [dự án]` | User, database, địa chỉ và chỗ lấy mật khẩu |
| `tuggo db tunnel [dự án]` | In lệnh SSH để mở DB bằng DBeaver, pgAdmin |
| `tuggo check [dự án]` | Kiểm tra file cấu hình |
| `tuggo apply` | Áp dụng lại label và `.env` ngay |
| `tuggo backup [dự án]` | Sao lưu ngay, ví dụ `tuggo backup shop-prod` |
| `tuggo restore <dự án>` | Khôi phục bản mới nhất vào DB **mới** để xem trước |
| `tuggo restore <dự án> --swap` | Khôi phục rồi thay DB đang dùng; bản cũ được giữ lại với tên khác |

`[dự án]` có thể bỏ trống khi đang đứng trong thư mục dự án.

## Khi có sự cố

- **Không có SSL:** `docker logs nginx-acme`. Thường do DNS chưa trỏ về hoặc cổng 80 bị chặn. Khi thử nhiều lần, thêm biến `LETSENCRYPT_TEST: "true"` để không bị khóa vì xin quá số lần cho phép.
- **502/503:** `docker compose logs`, và kiểm tra `VIRTUAL_PORT` đúng cổng ứng dụng nghe.
- **Sửa label mà không thấy đổi:** `tuggo status`, rồi `journalctl -u tuggo-agent -n 50`.

## Kiểm thử

```bash
python3 tests/test_unit.py          # vài giây, không cần Docker
bash tests/integration.sh all       # vài phút, dựng một VPS giả lập trong Docker
bash tests/integration.sh down      # dọn VPS giả lập
```

## Tác giả và giấy phép

Tác giả: **Hon1802** · [nguyenvanhon.tk4@gmail.com](mailto:nguyenvanhon.tk4@gmail.com)

Phát hành theo giấy phép [MIT](LICENSE): bạn được dùng, sửa và chia sẻ tự do, kể cả cho mục đích thương mại, miễn là giữ lại dòng bản quyền. Phần mềm được cung cấp nguyên trạng, không kèm bảo hành.

## Ủng hộ tác giả

Project miễn phí. Nếu thấy có ích, bạn có thể ủng hộ tác giả qua chuyển khoản:

- Ngân hàng: **Techcombank**
- Số tài khoản: **19072917506010**
- Chủ tài khoản: **NGUYEN VAN HON**

<img src="docs/ung-ho-qr.png" alt="Mã VietQR chuyển khoản Techcombank, NGUYEN VAN HON, 19072917506010" width="280">
