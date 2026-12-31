"""Sinh cấu hình nginx từ Settings đã kiểm tra."""
import hashlib
import re

NOTE = "# Do tuggo-agent sinh ra, đừng sửa tay.\n"

# Đặt proxy_set_header trong location làm mất toàn bộ header kế thừa từ mức http,
# nên phải ghi lại đủ. Danh sách này khớp nginx.tmpl của phiên bản được cố định
# trong server.conf; tests/integration.sh so sánh lại mỗi lần nâng cấp.
STANDARD_HEADERS = (
    ("Host", "$host$host_port"),
    ("Upgrade", "$http_upgrade"),
    ("Connection", "$proxy_connection"),
    ("X-Real-IP", "$remote_addr"),
    ("X-Forwarded-For", "$proxy_x_forwarded_for"),
    ("X-Forwarded-Host", "$proxy_x_forwarded_host"),
    ("X-Forwarded-Proto", "$proxy_x_forwarded_proto"),
    ("X-Forwarded-Ssl", "$proxy_x_forwarded_ssl"),
    ("X-Forwarded-Port", "$proxy_x_forwarded_port"),
    ("X-Original-URI", "$request_uri"),
    ("Proxy", '""'),
)

SECURITY_HEADERS = (
    ("X-Frame-Options", "$tuggo_x_frame_options"),
    ("X-Content-Type-Options", "$tuggo_x_content_type_options"),
    ("Referrer-Policy", "$tuggo_referrer_policy"),
)

GLOBAL_CONF = NOTE + """\
# API cũ dùng header có dấu gạch dưới (merchant_id); nginx mặc định bỏ chúng.
underscores_in_headers on;
client_max_body_size {max_upload};
# Bỏ qua nhanh bản sao đã chết khi load balance.
proxy_connect_timeout 5s;
map_hash_bucket_size 256;

# Chỉ thêm header bảo mật khi ứng dụng chưa tự gửi.
map $upstream_http_x_frame_options $tuggo_x_frame_options {{
    default "";
    "" "SAMEORIGIN";
}}
map $upstream_http_x_content_type_options $tuggo_x_content_type_options {{
    default "";
    "" "nosniff";
}}
map $upstream_http_referrer_policy $tuggo_referrer_policy {{
    default "";
    "" "strict-origin-when-cross-origin";
}}

include /etc/nginx/tuggo.d/*.http;
"""


def sha1(s):
    return hashlib.sha1(s.encode()).hexdigest()


def host_file(host):
    """Tên file nginx-proxy tìm trong vhost.d."""
    return sha1(host) if host.startswith("~") else host


def key_for(host, path=None):
    safe = re.sub(r"[^A-Za-z0-9.-]", "_", host)[:80]
    return f"{safe}-{sha1(host if path is None else host + chr(0) + path)[:10]}"


def global_conf(max_upload):
    return GLOBAL_CONF.format(max_upload=max_upload)


def _escape(value):
    return re.sub(r"([^A-Za-z0-9])", r"\\\1", value)


def http_conf(key, s):
    """map ở mức http: an toàn hơn chuỗi if lồng nhau trong location."""
    if s.require_failed or not s.require:
        return NOTE
    h = key.rsplit("-", 1)[1]
    out = [NOTE]
    for i, (name, values) in enumerate(s.require):
        var = name.lower().replace("-", "_")
        out.append(f"map $http_{var} $tuggo_ok_{h}_{i} {{\n    default 0;\n")
        # So khớp chuỗi thường của map không phân biệt hoa thường; "~" thì có.
        out += [f'    "~^{_escape(v)}$" 1;\n' for v in values]
        out.append("}\n")
    combo = ":".join(f"$tuggo_ok_{h}_{i}" for i in range(len(s.require)))
    good = ":".join("1" for _ in s.require)
    out.append(f'map "$request_method:{combo}" $tuggo_deny_{h} {{\n'
               f"    default 1;\n"
               f'    "~^OPTIONS:" 0;\n'      # trình duyệt không gửi khóa ở bước CORS preflight
               f'    "~^[A-Z]+:{good}$" 0;\n}}\n')
    return "".join(out)


def location_conf(key, s):
    if s.require_failed:
        return NOTE + "# tuggo.headers.require khai báo sai: chặn thay vì mở không kiểm tra.\nreturn 503;\n"
    out = [NOTE,
           f"client_max_body_size {s.max_upload};\n",
           f"proxy_read_timeout {s.timeout};\nproxy_send_timeout {s.timeout};\n"]
    if s.require:
        h = key.rsplit("-", 1)[1]
        out.append(f"if ($tuggo_deny_{h}) {{ return 403; }}\n")
    if s.inject:
        out += [f"proxy_set_header {n} {v};\n" for n, v in STANDARD_HEADERS]
        for name, value in s.inject:
            out.append(f'proxy_set_header {name} "{value or ""}";\n')
            # PHP/WSGI coi A-B và A_B là một: không cho client gửi bản gạch dưới.
            alt = name.replace("-", "_")
            if alt != name:
                out.append(f'proxy_set_header {alt} "";\n')
    return "".join(out)


def server_conf(security):
    if not security:
        return NOTE
    return NOTE + "".join(f"add_header {n} {v} always;\n" for n, v in SECURITY_HEADERS)
