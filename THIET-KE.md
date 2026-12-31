# Thiết kế tuggo

Trạng thái: **đã duyệt; giai đoạn 1 và 2 đã có code** (xem [README.md](README.md)). Ngày: 31/12/2026.

## 1. Mục tiêu

Trên một server Linux mới, chạy một lệnh cài đặt. Từ đó, mỗi dự án chỉ cần file config hoặc `docker compose up -d` trong thư mục của nó là có:

- Domain truy cập được từ bên ngoài, SSL tự cấp và tự gia hạn.
- Postgres và Redis riêng, không mở ra internet.
- Load balance, giới hạn upload, timeout và ba loại header, khai báo theo từng domain.

**Ngoài phạm vi:** load balance giữa nhiều server, tự động chuyển server khi hỏng, backup ra ngoài server (chừa sẵn chỗ để thêm).

## 2. Nguyên tắc: compose là gốc

Compose và YAML dùng chung một cơ chế, nên có tính năng như nhau:

```
tuggo.yml ──(tuggo up)──► compose sinh tự động ─┐
                                                      ├─► container có label tuggo.*
docker-compose.yml tự viết ──(docker compose up -d)───┘              │
                                                                     ▼
                              tuggo-agent đọc label, kiểm tra, ghi cấu hình nginx
                                                                     ▼
                        Internet ──► nginx-proxy (SSL từ acme-companion) ──► container
```

Những phần `nginx-proxy` đã có sẵn (domain, cổng, SSL, load balance) thì dùng nguyên cách của nó. `tuggo-agent` chỉ bổ sung phần còn thiếu: giới hạn upload, timeout, header.

**Tương thích ngược:** file compose cũ có `VIRTUAL_HOST` và mạng `external-network` vẫn chạy được, chỉ cần `image` và đường dẫn volume tồn tại trên server mới. Vì vậy bộ này giữ tên mạng `external-network`.

## 3. Dùng bằng compose

```yaml
name: shop-prod

services:
  api:
    image: shop-api:1.4.0
    restart: unless-stopped
    env_file: .env
    environment:
      VIRTUAL_HOST: api.shop.com
      VIRTUAL_PORT: "5000"
      LETSENCRYPT_HOST: api.shop.com
    labels:
      tuggo.max-upload: "100m"
      tuggo.timeout: "60s"
      tuggo.headers.security: "true"
      tuggo.headers.require: "X-Api-Key=env:GATE_KEY"
      tuggo.headers.inject: "X-Internal-Key=env:INTERNAL_KEY"
      com.github.nginx-proxy.nginx-proxy.loadbalance: "least_conn;"
    deploy:
      replicas: 3
      resources:
        limits: { cpus: "0.5", memory: 512M }
    depends_on:
      db: { condition: service_healthy }
    networks: [default, external-network]

  db:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_USER: shop
      POSTGRES_PASSWORD: ${DB_PASSWORD}
      POSTGRES_DB: shop
    labels:
      tuggo.backup: "postgres"
    volumes:
      - /opt/tuggo/data/shop-prod/postgres:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U shop -d shop"]
      interval: 5s
      retries: 10
    networks: [default]

networks:
  external-network:
    external: true
```

Quy tắc khi tự viết compose:

1. Chỉ container có domain mới vào `external-network`. DB, Redis và worker chỉ ở mạng `default` của dự án.
2. Service có `replicas` lớn hơn 1 thì không đặt `container_name` và không map cổng cố định ra host.
3. Container nằm ở cả hai mạng mà cần gọi service khác thì dùng tên riêng, ví dụ `shop-prod-api`, không gọi `api`. Dự án khác cũng có thể có `api` trên mạng chung.
4. Không khai báo `ports` cho DB và Redis.

`tuggo check` đọc file compose và báo các lỗi trên trước khi chạy.

### Bảng label

| Label | Ví dụ | Không khai báo thì |
|---|---|---|
| `tuggo.max-upload` | `100m`, `2g` | Mặc định của server (`100m`) |
| `tuggo.timeout` | `60s`, `10m` | `60s` |
| `tuggo.headers.security` | `true`, `false` | `true` |
| `tuggo.headers.require` | `X-Api-Key=env:GATE_KEY` | Không chặn |
| `tuggo.headers.inject` | `X-Internal-Key=env:INTERNAL_KEY` | Không gắn |
| `tuggo.backup` | `postgres` | Không backup |

`env:TEN_BIEN` lấy giá trị từ `.env` cạnh file compose. Khóa bí mật không ghi thẳng vào label, vì ai chạy được `docker inspect` cũng đọc được.

## 4. Dùng bằng YAML

Cùng dự án trên, viết trong `tuggo.yml`:

```yaml
name: shop
env: prod                     # tùy đặt: dev, uat, stg, prod...

postgres: { version: 16, memory: 1g, backup: true }
redis: { memory: 256m }

services:
  api:
    image: shop-api:1.4.0
    domain: api.shop.com
    port: 5000
    replicas: 3
    balance: least_conn       # round_robin | least_conn | ip_hash
    max_upload: 100m
    timeout: 60s
    health: /api/health
    cpu: 0.5
    memory: 512m
    env_file: .env
    headers:
      security: true
      require: { X-Api-Key: "env:GATE_KEY" }
      inject: { X-Internal-Key: "env:INTERNAL_KEY" }

  worker:
    image: shop-api:1.4.0
    command: yarn start:worker
    env_file: .env

  web:
    static: ./dist
    domain: shop.com
    spa: true                 # đường dẫn lạ trả về index.html
```

- `tuggo up` sinh file compose vào `.tuggo/compose.yml` rồi chạy. File này xem được, và có thể tách ra dùng độc lập nếu sau này không muốn dùng YAML.
- Script tự truyền vào container các biến `DB_HOST`, `DB_PORT`, `DB_USERNAME`, `DB_PASSWORD`, `DB_DATABASE`, `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD`, đúng tên bạn đang dùng. Dự án dùng tên khác (như `POSTGRES_HOST`) thì ánh xạ lại bằng mục `env`.
- Mật khẩu DB và Redis sinh ngẫu nhiên ở lần chạy đầu, lưu trong `.env` với quyền `600`, không bao giờ bị ghi đè.

## 5. Ba loại header

| Loại | Tác dụng | Lưu ý |
|---|---|---|
| `security` | Thêm header bảo mật trình duyệt: chống nhúng iframe, chống đoán kiểu file, giới hạn referrer. HSTS đã có sẵn trong nginx-proxy | Nếu app đã tự gửi header đó (ví dụ dùng helmet) thì giữ bản của app, không thêm bản thứ hai |
| `require` | Client phải gửi đúng khóa, sai thì trả 403 | Bỏ qua request `OPTIONS`, nếu không trình duyệt sẽ lỗi CORS. Cho phép 2 khóa cùng lúc để đổi khóa không gián đoạn |
| `inject` | nginx gắn khóa khi chuyển request vào API, ghi đè giá trị client tự gửi | API kiểm tra khóa này để biết request đi qua proxy |

**Khóa `require` đặt trong web hoặc app mobile không còn là bí mật**, vì người dùng xem được. Loại này hợp cho server gọi server hoặc webhook, không thay cho đăng nhập.

## 6. tuggo-agent

Dịch vụ systemd trên server, viết bằng Python 3, đọc thẳng Docker socket. Request của người dùng **không đi qua agent**, chỉ đi qua nginx. Đo thực tế: 12–17 MB RAM, 0% CPU khi không có container nào thay đổi.

Agent nghe sự kiện Docker và xử lý như sau:

1. Khi container được **tạo** (trước khi chạy), đọc label và `VIRTUAL_HOST`.
2. Kiểm tra giá trị. Chỉ nhận đúng định dạng, ví dụ `100m`; từ chối `100mb`.
3. Ghi cấu hình riêng cho từng domain và đường dẫn, rồi chạy `nginx -t`.
4. Đạt thì nạp lại nginx. Không đạt thì khôi phục bản cũ và ghi lỗi để `tuggo status` hiển thị.

**Vì sao cần bước kiểm tra:** cả server dùng chung một nginx. Một giá trị sai lọt vào sẽ chặn mọi lần cập nhật sau đó của tất cả dự án, và nếu proxy khởi động lại thì mọi website cùng sập.

Các tình huống đặc biệt:

- `require` khai báo sai hoặc thiếu khóa: domain trả 503 thay vì mở cửa không kiểm tra.
- Label load balance đi thẳng vào nginx-proxy nên agent không chặn được giá trị sai. `check` bắt lỗi này trước khi chạy; nếu vẫn lọt, `status` và `doctor` báo động.
- Agent dừng: website vẫn chạy bình thường, chỉ thay đổi mới chưa được áp dụng. systemd tự bật lại, và agent quét lại toàn bộ container khi khởi động.
- Lần đầu chạy bằng `docker compose up -d`, có thể có khoảng rất ngắn trước khi label có hiệu lực. `tuggo up` ghi cấu hình trước nên không có khoảng này.

Chi tiết kỹ thuật bắt buộc khi code:

- Đặt `proxy_set_header` trong `location` sẽ làm mất toàn bộ header chuẩn kế thừa (`Host`, `X-Forwarded-For`...). Phần `inject` phải ghi lại đủ bộ header chuẩn.
- `add_header` cũng vậy. Header bảo mật đặt ở mức `server` để không làm mất HSTS.
- acme-companion có thể tự chèn nội dung vào file trong `vhost.d`. Agent ghi vào thư mục riêng, file trong `vhost.d` chỉ có một dòng `include`.
- Bật `underscores_in_headers on` toàn cục, vì các API cũ dùng header `merchant_id`.

## 7. Cài đặt server: `tuggo init`

1. Kiểm tra hệ điều hành. Hỗ trợ chính thức Ubuntu 22.04, 24.04, Debian 12 và Amazon Linux 2023; bản khác thì cảnh báo.
2. Kiểm tra cổng 80/443. Đang bị chiếm thì dừng và báo chương trình nào đang dùng.
3. Cài Docker và Compose từ kho chính thức nếu chưa có.
4. Giới hạn log container 10 MB × 3 file. Nếu Docker đã có cấu hình riêng thì chỉ bổ sung, không ghi đè.
5. Tường lửa (Amazon Linux: dùng Security Group, không cài trong máy): **dò cổng SSH thực tế trước**, cho phép cổng đó cùng 80 và 443, rồi mới bật. Làm sai thứ tự sẽ tự khóa mình ngoài server.
6. Tạo mạng `external-network`, bật nginx-proxy và acme-companion, cài agent, bật lịch backup.
7. Chạy `tuggo doctor`.

Chạy lại nhiều lần vẫn an toàn. `--dry-run` chỉ in ra những việc sẽ làm.

Server đã có container `nginx-proxy` của hệ thống khác thì `init` dừng ngay, không thay đổi gì. Các bước phải khởi động lại Docker khi có container đang chạy, hoặc bật tường lửa, đều hỏi trước (trừ khi dùng `--yes`).

## 8. Lệnh

| Lệnh | Việc làm | Giai đoạn |
|---|---|---|
| `init` | Cài đặt server | 1 |
| `new <tên>` | Tạo dự án mẫu, chọn compose hoặc YAML | 1 |
| `check` | Kiểm tra file config trước khi chạy | 1 |
| `doctor` | Kiểm tra DNS, cổng, SSL, DB/Redis bị lộ, agent | 1 |
| `status` | Domain, hạn SSL, container, lỗi cấu hình | 1 |
| `backup`, `restore` | Sao lưu và khôi phục Postgres | 1 |
| `up`, `down` | Chạy và dừng dự án YAML | 2 |
| `image load <file.tar>` | Nạp image | 2 |
| `deploy`, `rollback` | Cập nhật và quay lui phiên bản | 2 |
| `new --db-only`, `db info` | Postgres đứng riêng trong thư mục đang đứng; xem thông tin đăng nhập | 2 |
| `db tunnel <dự án>` | In lệnh SSH tunnel để mở DB từ máy cá nhân | 2 |
| `update` | Tải bản tuggo mới từ GitHub theo tag, hỏng thì tự trở lại bản cũ | 2 |
| `prune` | Dọn image và cấu hình cũ, luôn hỏi trước | 3 |

## 9. Image `.tar` và deploy

**Nạp image** (`tuggo image load`):

- Kiểm tra file hợp lệ. File bị hỏng do PowerShell ghi bằng UTF-16 sẽ được báo rõ.
- Kiểm tra kiến trúc image khớp với server (amd64 hay arm64).
- Image gắn `latest` được gắn thêm phiên bản theo thời gian, ví dụ `shop-api:20261231-1130`, để quay lui được.
- Nhận cả `.tar.gz`. Trên Windows xuất bằng `docker save -o file.tar`, không dùng dấu `>`.

**Deploy** (`tuggo deploy`):

1. Chạy thử một container bản mới, không gắn domain nên không nhận request thật.
2. Chờ healthcheck đạt. Không đạt thì xóa container thử, bản cũ vẫn chạy.
3. Với từng bản sao: thêm một container mới, chờ khỏe, đánh dấu container cũ là `down` trong nginx, chờ request dở xong (tối đa 15 giây), rồi mới dừng nó.
4. Giữ 3 phiên bản gần nhất.

Điều cần biết:

- nginx-proxy **không tự loại container unhealthy** khỏi load balance, nên bước chạy thử là bắt buộc.
- Phải rút khỏi nginx trước khi dừng. Dừng ngay thì nginx còn giữ IP cũ trong chốc lát và request vào đó bị 502 hoặc 504; test có tải đã bắt được lỗi này.
- Nhờ vậy 1 bản sao cũng thay được mà không rớt request. Service có `container_name` hoặc cổng cố định thì vẫn gián đoạn vài giây.
- Nếu app tự chạy migration khi khởi động, migration sẽ chạy ngay ở bước chạy thử. Quay lui image **không** quay lui database.
- `docker compose up -d` trực tiếp vẫn được, nhưng không có bước chạy thử.

## 10. Dữ liệu và backup

- Dữ liệu DB nằm ở `/opt/tuggo/data/<dự án>-<env>/`, không dùng volume của Docker. Nhờ vậy `docker compose down -v` không xóa mất DB.
- Redis có mật khẩu, lưu đúng thư mục `/data`, có giới hạn RAM và không tự xóa key, để không mất job trong hàng đợi.
- Backup hằng ngày cho mọi container có label `tuggo.backup`, giữ 7 ngày, kiểm tra file đọc được sau khi tạo, cảnh báo khi ổ đĩa sắp đầy.
- `restore` khôi phục vào DB mới trước; chỉ thay DB đang dùng khi bạn xác nhận.

**Rủi ro còn lại:** backup nằm cùng server thì hỏng ổ hoặc mất máy là mất cả hai.

## 11. Cấu trúc thư mục

```
tuggo/              bộ mã nguồn, chép lên server
├─ install.sh                  cài Python nếu thiếu, gọi tuggo init
├─ tuggo                    lệnh chính
├─ lib/                        agent, sinh compose, kiểm tra, backup
├─ core/                       compose của nginx-proxy + acme-companion
├─ systemd/                    dịch vụ agent và lịch backup
├─ templates/                  mẫu dự án compose, YAML, web tĩnh
├─ tests/
├─ server.conf.example
└─ README.md

/opt/tuggo/                 trên server
├─ server.conf                 email SSL, múi giờ, giá trị mặc định
├─ apps/<dự án>-<env>/
├─ data/<dự án>-<env>/
├─ backups/<dự án>-<env>/
└─ proxy/                      cấu hình nginx do agent sinh
```

Thư mục dự án có thể đặt ở nơi khác; `apps/` chỉ là chỗ mặc định.

## 12. Bài học từ config cũ

| Vấn đề cũ | Cách xử lý |
|---|---|
| PgBouncer `auth_type = trust`, DB mở ra ngoài | Không dùng PgBouncer mặc định, DB không mở cổng, `doctor` kiểm tra |
| `REDIS_PASSWORD` không có tác dụng | Truyền mật khẩu qua lệnh khởi động, `doctor` thử đăng nhập không mật khẩu |
| JWT, mật khẩu dùng chung nhiều dự án | Mật khẩu DB/Redis sinh riêng; `check` cảnh báo nếu khóa trùng với dự án khác |
| Deploy staging gỡ nhầm dev | Tên luôn là `<dự án>-<env>` |
| Worker trỏ khác DB với API | Cùng nhận một bộ biến DB/Redis |
| File compose sai nội dung do chép tay | Sinh từ mẫu, có `check` |
| Thiếu volume `/etc/acme.sh` | Khai báo đủ, không mất trạng thái SSL khi tạo lại container |
| Bot dò `.env` nhận về trang chủ với mã 200 | Web tĩnh trả 404 cho file bắt đầu bằng dấu chấm |

## 13. Lộ trình và tiêu chí nghiệm thu

**Giai đoạn 1: nền tảng và compose.** Đạt khi trên một VPS trống:

- [ ] `init` chạy xong, chạy lần hai không thay đổi gì.
- [ ] Dự án mẫu chạy bằng `docker compose up -d` có HTTPS hợp lệ khi truy cập từ ngoài.
- [ ] Hai dự án cùng có service tên `api` và `db` không gọi nhầm nhau.
- [ ] 3 bản sao đều nhận request.
- [ ] Upload dưới giới hạn thì được, vượt thì trả 413.
- [ ] Ba loại header chạy đúng, `Host`, `X-Forwarded-For` và HSTS không bị mất.
- [ ] Label sai không ảnh hưởng dự án khác.
- [ ] Quét từ ngoài chỉ thấy cổng SSH, 80 và 443.
- [ ] Backup khôi phục được, số dòng khớp.
- [ ] Khởi động lại server thì mọi thứ tự chạy lại.

**Giai đoạn 2: YAML và deploy.** Đạt khi YAML cho kết quả giống compose; bản lỗi không lên được; quay lui được bằng một lệnh.

**Giai đoạn 3: vận hành.** `prune`, cảnh báo, chỗ cắm để đẩy backup ra ngoài.

Phần lớn kiểm thử chạy được trên Docker Desktop ở máy cá nhân, dùng máy chủ SSL giả lập. Cài đặt, tường lửa và SSL thật cần một VPS trống và một domain thử. Khi thử dùng `LETSENCRYPT_TEST=true` để không chạm giới hạn cấp chứng chỉ.

## 14. Rủi ro chấp nhận

- **nginx-proxy đọc được Docker socket.** Nếu container này bị chiếm, kẻ tấn công có thể kiểm soát server. Hai server hiện tại cũng dùng kiểu này. Có thể giảm rủi ro bằng cách tách nginx và docker-gen thành hai container, để sau.
- **Phụ thuộc phiên bản nginx-proxy.** Cố định phiên bản (hiện tại nginx-proxy 1.11.9, acme-companion 2.8.4). Nâng cấp phải chạy lại bộ kiểm thử.
- **Một server là một điểm chết duy nhất.**

## 15. Quyết định đã duyệt

| # | Quyết định | Đã chọn |
|---|---|---|
| 1 | Giới hạn upload mặc định | `100m`. Config cũ đặt `512M` cho mọi domain |
| 2 | Header bảo mật bật sẵn | Có. Website cần cho nơi khác nhúng iframe phải đặt `false` |
| 3 | Agent và lệnh viết bằng Python 3 | Có, dễ kiểm tra và viết test hơn bash |
| 4 | Backup nằm ở giai đoạn 1 | Có, để không có dữ liệu thật mà chưa có backup |
