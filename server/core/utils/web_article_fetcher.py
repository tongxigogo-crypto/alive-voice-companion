"""小肥鱼安全正文读取器 (Web Article Fetcher)
执行规格依据: 50-小肥鱼/09-活人感单版升级执行规格-v1.1 (工单3)

安全规范:
1. 严禁内网探测 (Anti-SSRF): 禁止访问 127.0.0.1, localhost, 192.168.x.x, 10.x.x.x, 172.16-31.x.x 等私网/回环地址。
2. 逐跳 IP 强绑定: 每跳物理连接直接绑定已验证的公网 IP，消除 DNS 重绑定/二次解析绕过风险，保留原始 Host 标头与 TLS 证书/SNI 校验。
3. 统一全局超时: 5 秒总超时期限严格覆盖 DNS 解析、重定向跳转、TCP 建连与正文流式读取。
4. 明确禁用代理: 显式绕过环境代理，防范经由内网代理隧道产生 SSRF 穿透。
5. 真实性保障: 最多读取 2MiB 响应，返回最多 6000 字符，保留最终 URL、实际阅读字数与截断标记 (is_partial)。
"""

import concurrent.futures
import html
import http.client
import io
import ipaddress
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

_DNS_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="xfy_dns_worker",
)



def is_ip_private_or_restricted(ip_str: str) -> bool:
    """检查 IP 地址是否属于私有、回环、多播或保留地址"""
    try:
        ip = ipaddress.ip_address(ip_str)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return True


def check_safe_url_target(url: str, timeout: Optional[float] = None) -> Tuple[bool, str, Optional[str]]:
    """深度解析并校验目标 URL 是否安全（防 SSRF），且严格受超时预算约束。
    返回 (is_safe, error_msg, resolved_ip)
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception as e:
        return False, f"URL 解析失败: {e}", None

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return False, f"不支持的协议: {parsed.scheme}，仅允许 HTTP/HTTPS", None

    hostname = parsed.hostname
    if not hostname:
        return False, "无效的主机名", None

    if hostname.lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return False, "禁止访问本地回环地址", None

    port = parsed.port or (443 if scheme == "https" else 80)

    # 若 hostname 本身即为 IP 字面量
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if is_ip_private_or_restricted(str(ip_obj)):
            return False, f"目标 IP {hostname} 属于私网或受限网段，禁止访问", str(ip_obj)
        return True, "", str(ip_obj)
    except ValueError:
        pass

    try:
        if timeout is not None and timeout <= 0:
            return False, f"DNS 解析超时 (剩余时间耗尽: {timeout}秒)", None

        dns_timeout = float(timeout) if timeout is not None else 5.0
        fut = _DNS_EXECUTOR.submit(socket.getaddrinfo, hostname, port, type=socket.SOCK_STREAM)
        addr_info = fut.result(timeout=max(0.001, dns_timeout))
    except concurrent.futures.TimeoutError:
        return False, f"DNS 解析超时 (超过{timeout if timeout is not None else 5.0}秒)", None
    except Exception as e:
        return False, f"DNS 解析失败: {e}", None

    if not addr_info:
        return False, "DNS 解析未返回有效地址", None

    for family, socktype, proto, canonname, sockaddr in addr_info:
        ip_addr = sockaddr[0]
        if is_ip_private_or_restricted(ip_addr):
            return False, f"目标 IP {ip_addr} 属于私网或受限网段，禁止访问", ip_addr

    return True, "", addr_info[0][4][0]


def format_host_header(host: str, port: int, is_ssl: bool = False) -> str:
    """格式化标准 HTTP/HTTPS Host 标头。
    1. IPv6 地址必须保留完整并加方括号 [ipv6]
    2. HTTP 仅省略 80 端口，HTTPS 仅省略 443 端口
    """
    orig = host.strip()
    if orig.startswith("["):
        end_idx = orig.find("]")
        if end_idx != -1:
            host_part = orig[:end_idx + 1]
        else:
            host_part = f"{orig}]"
    else:
        try:
            ip = ipaddress.ip_address(orig)
            if ip.version == 6:
                host_part = f"[{orig}]"
            else:
                host_part = orig
        except ValueError:
            if ":" in orig:
                if orig.count(":") == 1:
                    host_part = orig.split(":")[0]
                else:
                    host_part = f"[{orig}]"
            else:
                host_part = orig

    default_port = 443 if is_ssl else 80
    port_str = f":{port}" if port != default_port else ""
    return f"{host_part}{port_str}"


def install_deadline_guard(
    target: Any,
    deadline: float,
    timeout_sec_msg: str = "超过5秒",
) -> Tuple[List[Any], Callable[[float], None]]:
    """收集并识别底层缓冲与网络对象，统一安装全链路期限守卫（覆盖状态行、响应头、chunk元数据及正文）"""
    candidates = []
    curr = target
    visited = set()
    while curr is not None and id(curr) not in visited and len(candidates) < 6:
        visited.add(id(curr))
        candidates.append(curr)
        if type(curr).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            break
        curr = getattr(curr, "fp", None)

    sock_objs = []
    raw_objs = []
    for obj in candidates:
        if type(obj).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            continue
        for attr in ("sock", "_sock"):
            s = getattr(obj, attr, None)
            if s and s not in sock_objs:
                sock_objs.append(s)
        raw = getattr(obj, "raw", None)
        if raw is not None and raw not in raw_objs:
            raw_objs.append(raw)
            for attr in ("sock", "_sock"):
                s = getattr(raw, attr, None)
                if s and s not in sock_objs:
                    sock_objs.append(s)

    def _sync_sock_timeout(rem_sec: float):
        """同步所有底层 socket 对象的单次 I/O 超时至当前剩余期限"""
        for s in sock_objs:
            if hasattr(s, "settimeout"):
                try:
                    s.settimeout(max(0.001, rem_sec))
                except Exception:
                    pass

    def make_deadline_guard(ori):
        """统一的底层 I/O 与协议解析期限拦截守卫"""
        if getattr(ori, "_is_deadline_guarded", False):
            setattr(ori, "_deadline", deadline)
            setattr(ori, "_timeout_sec_msg", timeout_sec_msg)
            setattr(ori, "_sync_sock", _sync_sock_timeout)
            return ori

        def _wrapped(*args, **kwargs):
            cur_deadline = getattr(_wrapped, "_deadline", deadline)
            cur_msg = getattr(_wrapped, "_timeout_sec_msg", timeout_sec_msg)
            rem = cur_deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout(f"读取网页超时 ({cur_msg})")
            sync_fn = getattr(_wrapped, "_sync_sock", _sync_sock_timeout)
            sync_fn(rem)
            try:
                res = ori(*args, **kwargs)
            except (socket.timeout, TimeoutError):
                raise socket.timeout(f"读取网页超时 ({cur_msg})")
            if cur_deadline - time.monotonic() <= 0:
                raise socket.timeout(f"读取网页超时 ({cur_msg})")
            return res

        _wrapped._is_deadline_guarded = True
        _wrapped._deadline = deadline
        _wrapped._timeout_sec_msg = timeout_sec_msg
        _wrapped._sync_sock = _sync_sock_timeout
        return _wrapped

    for r in raw_objs:
        if hasattr(r, "readinto"):
            try:
                r.readinto = make_deadline_guard(r.readinto)
            except Exception:
                pass
        if hasattr(r, "read"):
            try:
                r.read = make_deadline_guard(r.read)
            except Exception:
                pass

    for obj in candidates:
        if type(obj).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            continue
        # 覆盖 BufferedReader.readline 内部阻塞读取（覆盖状态行、响应头、chunk-size、chunk-extensions 与 trailers）
        if hasattr(obj, "readline") and not hasattr(obj, "chunked"):
            try:
                obj.readline = make_deadline_guard(obj.readline)
            except Exception:
                pass
        # 覆盖 HTTPResponse._safe_read 内部阻塞读取（覆盖 CRLF 丢弃）
        if hasattr(obj, "_safe_read"):
            try:
                obj._safe_read = make_deadline_guard(obj._safe_read)
            except Exception:
                pass
        # 覆盖 HTTPResponse._read_next_chunk_size 内部阻塞读取（覆盖 chunk 长度与扩展行解析）
        if hasattr(obj, "_read_next_chunk_size"):
            try:
                obj._read_next_chunk_size = make_deadline_guard(obj._read_next_chunk_size)
            except Exception:
                pass
        # 覆盖 HTTPResponse._read_and_discard_trailer 内部阻塞读取（覆盖 trailer 丢弃循环）
        if hasattr(obj, "_read_and_discard_trailer"):
            try:
                obj._read_and_discard_trailer = make_deadline_guard(obj._read_and_discard_trailer)
            except Exception:
                pass
        # 覆盖 HTTPResponse._get_chunk_left 内部阻塞读取
        if hasattr(obj, "_get_chunk_left"):
            try:
                obj._get_chunk_left = make_deadline_guard(obj._get_chunk_left)
            except Exception:
                pass

    # 安装时即刻同步底层套接字超时至当前剩余期限
    _sync_sock_timeout(max(0.001, deadline - time.monotonic()))

    return sock_objs, _sync_sock_timeout


class SafeHTTPResponse(http.client.HTTPResponse):
    """在 HTTPResponse.begin() 前安装底层 I/O 期限守卫，确保状态行、响应头、chunk解析及正文共享统一 deadline"""

    _deadline: Optional[float] = None
    _timeout_sec_msg: str = "超过5秒"

    def __init__(self, sock, *args, **kwargs):
        self.sock = sock
        super().__init__(sock, *args, **kwargs)

    def begin(self):
        deadline = getattr(self, "_deadline", None)
        if deadline is not None:
            timeout_sec_msg = getattr(self, "_timeout_sec_msg", "超过5秒")
            if deadline - time.monotonic() <= 0:
                raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")
            install_deadline_guard(self, deadline, timeout_sec_msg)
        return super().begin()


class SafeHTTPConnection(http.client.HTTPConnection):
    """绑定验证公网 IP 并保持单一正确 Host 标头的 HTTP 连接"""

    def __init__(
        self,
        pinned_ip: str,
        host: str,
        port: int,
        timeout: float = 5.0,
        deadline: Optional[float] = None,
        timeout_sec_msg: Optional[str] = None,
    ):
        super().__init__(host=pinned_ip, port=port, timeout=timeout)
        self._original_host = host
        self._deadline = deadline if deadline is not None else (time.monotonic() + timeout)
        self._timeout_sec_msg = timeout_sec_msg or (f"超过{timeout}秒" if timeout != 5 else "超过5秒")
        self._host_header_sent = False

        conn_deadline = self._deadline
        conn_timeout_msg = self._timeout_sec_msg

        class BoundSafeHTTPResponse(SafeHTTPResponse):
            _deadline = conn_deadline
            _timeout_sec_msg = conn_timeout_msg

        self.response_class = BoundSafeHTTPResponse

    def connect(self):
        rem = self.timeout
        if self._deadline:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
        # 连接前二次断言目标 IP
        if is_ip_private_or_restricted(self.host):
            raise urllib.error.URLError(f"SSRF Blocked: target IP {self.host} is restricted")
        self.sock = socket.create_connection((self.host, self.port), timeout=max(0.001, rem))
        if self._deadline:
            rem_after = self._deadline - time.monotonic()
            if rem_after <= 0:
                self.sock.close()
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
            if hasattr(self.sock, "settimeout"):
                self.sock.settimeout(max(0.001, rem_after))

    def getresponse(self):
        if self._deadline:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
            if hasattr(self.sock, "settimeout"):
                try:
                    self.sock.settimeout(max(0.001, rem))
                except Exception:
                    pass
        return super().getresponse()

    def _format_host_header(self) -> str:
        return format_host_header(self._original_host, self.port, is_ssl=False)

    def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
        self._host_header_sent = False
        super().putrequest(method, url, skip_host=True, skip_accept_encoding=skip_accept_encoding)
        self.putheader("Host", self._format_host_header())

    def putheader(self, header, *values):
        hdr_str = header.decode("ascii") if isinstance(header, bytes) else str(header)
        if hdr_str.lower() == "host":
            if getattr(self, "_host_header_sent", False):
                return
            self._host_header_sent = True
            super().putheader("Host", self._format_host_header())
            return
        super().putheader(header, *values)

    def endheaders(self, message_body=None, *, encode_chunked=False):
        if not getattr(self, "_host_header_sent", False):
            self.putheader("Host", self._format_host_header())
        super().endheaders(message_body=message_body, encode_chunked=encode_chunked)


class SafeHTTPSConnection(http.client.HTTPSConnection):
    """绑定验证公网 IP、透传单一 Host 并严格校验 TLS SNI 与证书的 HTTPS 连接"""

    def __init__(
        self,
        pinned_ip: str,
        host: str,
        port: int,
        timeout: float = 5.0,
        context=None,
        deadline: Optional[float] = None,
        timeout_sec_msg: Optional[str] = None,
    ):
        if context is None:
            context = ssl.create_default_context()
        super().__init__(host=pinned_ip, port=port, timeout=timeout, context=context)
        self._original_host = host
        self._deadline = deadline if deadline is not None else (time.monotonic() + timeout)
        self._timeout_sec_msg = timeout_sec_msg or (f"超过{timeout}秒" if timeout != 5 else "超过5秒")
        self._host_header_sent = False

        conn_deadline = self._deadline
        conn_timeout_msg = self._timeout_sec_msg

        class BoundSafeHTTPResponse(SafeHTTPResponse):
            _deadline = conn_deadline
            _timeout_sec_msg = conn_timeout_msg

        self.response_class = BoundSafeHTTPResponse

    def connect(self):
        rem = self.timeout
        if self._deadline:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
        if is_ip_private_or_restricted(self.host):
            raise urllib.error.URLError(f"SSRF Blocked: target IP {self.host} is restricted")
        sock = socket.create_connection((self.host, self.port), timeout=max(0.001, rem))
        if self._deadline:
            rem_tls = self._deadline - time.monotonic()
            if rem_tls <= 0:
                sock.close()
                raise socket.timeout("读取网页超时 (TLS握手超时)")
            if hasattr(sock, "settimeout"):
                sock.settimeout(max(0.001, rem_tls))
        try:
            server_hostname = self._original_host.strip("[]")
            self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)
        except Exception:
            sock.close()
            raise
        if self._deadline:
            rem_after_tls = self._deadline - time.monotonic()
            if rem_after_tls <= 0:
                self.sock.close()
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
            if hasattr(self.sock, "settimeout"):
                self.sock.settimeout(max(0.001, rem_after_tls))

    def getresponse(self):
        if self._deadline:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise socket.timeout(f"读取网页超时 ({self._timeout_sec_msg})")
            if hasattr(self.sock, "settimeout"):
                try:
                    self.sock.settimeout(max(0.001, rem))
                except Exception:
                    pass
        return super().getresponse()

    def _format_host_header(self) -> str:
        return format_host_header(self._original_host, self.port, is_ssl=True)

    def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
        self._host_header_sent = False
        super().putrequest(method, url, skip_host=True, skip_accept_encoding=skip_accept_encoding)
        self.putheader("Host", self._format_host_header())

    def putheader(self, header, *values):
        hdr_str = header.decode("ascii") if isinstance(header, bytes) else str(header)
        if hdr_str.lower() == "host":
            if getattr(self, "_host_header_sent", False):
                return
            self._host_header_sent = True
            super().putheader("Host", self._format_host_header())
            return
        super().putheader(header, *values)

    def endheaders(self, message_body=None, *, encode_chunked=False):
        if not getattr(self, "_host_header_sent", False):
            self.putheader("Host", self._format_host_header())
        super().endheaders(message_body=message_body, encode_chunked=encode_chunked)


class SafeHTTPHandler(urllib.request.HTTPHandler):
    """使用 SafeHTTPConnection 的安全 HTTP Handler"""

    def http_open(self, req):
        parsed = urllib.parse.urlsplit(req.get_full_url())
        hostname = parsed.hostname or "localhost"
        port = parsed.port or 80
        deadline = getattr(req, "_deadline", None)
        timeout_sec_msg = getattr(
            req, "_timeout_sec_msg", f"超过{req.timeout}秒" if req.timeout != 5 else "超过5秒"
        )
        rem = req.timeout
        if deadline:
            rem = max(0.001, deadline - time.monotonic())
            if rem <= 0.001:
                raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")

        pinned_ip = getattr(req, "_pinned_ip", None)
        if not pinned_ip:
            is_safe, err, pinned_ip = check_safe_url_target(req.get_full_url(), timeout=rem)
            if not is_safe:
                raise urllib.error.HTTPError(req.get_full_url(), 403, f"SSRF Blocked: {err}", {}, None)

        def _conn_maker(host, timeout=None, **extra):
            return SafeHTTPConnection(
                pinned_ip,
                hostname,
                port,
                timeout=rem,
                deadline=deadline,
                timeout_sec_msg=timeout_sec_msg,
            )

        return self.do_open(_conn_maker, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    """使用 SafeHTTPSConnection 的安全 HTTPS Handler"""

    def __init__(self, context=None, check_hostname=None):
        super().__init__(context=context, check_hostname=check_hostname)

    def https_open(self, req):
        parsed = urllib.parse.urlsplit(req.get_full_url())
        hostname = parsed.hostname or "localhost"
        port = parsed.port or 443
        deadline = getattr(req, "_deadline", None)
        timeout_sec_msg = getattr(
            req, "_timeout_sec_msg", f"超过{req.timeout}秒" if req.timeout != 5 else "超过5秒"
        )
        rem = req.timeout
        if deadline:
            rem = max(0.001, deadline - time.monotonic())
            if rem <= 0.001:
                raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")

        pinned_ip = getattr(req, "_pinned_ip", None)
        if not pinned_ip:
            is_safe, err, pinned_ip = check_safe_url_target(req.get_full_url(), timeout=rem)
            if not is_safe:
                raise urllib.error.HTTPError(req.get_full_url(), 403, f"SSRF Blocked: {err}", {}, None)

        def _conn_maker(host, timeout=None, **extra):
            return SafeHTTPSConnection(
                pinned_ip,
                hostname,
                port,
                timeout=rem,
                context=self._context,
                deadline=deadline,
                timeout_sec_msg=timeout_sec_msg,
            )

        return self.do_open(_conn_maker, req)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """防 SSRF 的安全重定向处理器，逐跳检查新目标并延续超时期限"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        deadline = getattr(req, "_deadline", None)
        timeout_sec_msg = getattr(req, "_timeout_sec_msg", "超过5秒")
        if deadline and (deadline - time.monotonic() <= 0):
            raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")

        rem = max(0.001, deadline - time.monotonic()) if deadline else 5.0
        is_safe, err, resolved_ip = check_safe_url_target(newurl, timeout=rem)
        if not is_safe:
            raise urllib.error.HTTPError(newurl, 403, f"SSRF Blocked: {err}", headers, fp)

        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req:
            new_req.timeout = getattr(req, "timeout", None)
            new_req._deadline = deadline
            new_req._pinned_ip = resolved_ip
            new_req._timeout_sec_msg = timeout_sec_msg
        return new_req


def clean_html_to_text(html_content: str) -> Tuple[str, str]:
    """清洗 HTML 提取标题与正文纯文本"""
    # 提取标题
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html_content, re.IGNORECASE | re.DOTALL)
    title = html.unescape(title_match.group(1)).strip() if title_match else ""

    # 去除高噪音标签
    text = re.sub(
        r"<(script|style|svg|noscript|header|footer|nav)[^>]*>.*?</\1>",
        " ",
        html_content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)

    # 去除所有剩余标签并解码实体
    text = re.sub(r"<[^>]+>", "\n", text)
    text = html.unescape(text)

    # 规范化空白行与连续空格
    lines = [line.strip() for line in text.splitlines()]
    clean_lines = [l for l in lines if l]
    body_text = "\n".join(clean_lines)

    return title, body_text


def fetch_web_article(
    url: str,
    timeout: float = 5.0,
    max_bytes: int = 2 * 1024 * 1024,
    max_chars: int = 6000,
) -> Dict[str, Any]:
    """安全读取网页正文
    返回结构:
    {
        "status": "success" | "error",
        "url": 最终URL,
        "title": 标题,
        "content": 正文(最多6000字符),
        "read_chars": 字符数,
        "is_partial": 是否被截断,
        "error": 错误信息(若失败)
    }
    """
    url = str(url or "").strip()
    deadline = time.monotonic() + timeout

    rem_dns = max(0.001, deadline - time.monotonic())
    is_safe, err_msg, resolved_ip = check_safe_url_target(url, timeout=rem_dns)
    if not is_safe:
        return {
            "status": "error",
            "url": url,
            "error": f"安全检查未通过: {err_msg}",
            "read_chars": 0,
            "is_partial": False,
        }

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),  # 显式屏蔽环境代理，防止通过代理跳板产生 SSRF 绕过
        SafeRedirectHandler,
        SafeHTTPHandler,
        SafeHTTPSHandler,
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 XiaofeiyuBot/2.5.7",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    timeout_sec_msg = f"超过{timeout}秒" if timeout != 5 else "超过5秒"
    req._deadline = deadline
    req._pinned_ip = resolved_ip
    req._timeout_sec_msg = timeout_sec_msg

    try:
        rem_initial = max(0.001, deadline - time.monotonic())
        with opener.open(req, timeout=rem_initial) as resp:
            final_url = resp.geturl()
            # 二次核验最终 URL
            rem_second = max(0.001, deadline - time.monotonic())
            final_safe, final_err, _ = check_safe_url_target(final_url, timeout=rem_second)
            if not final_safe:
                return {
                    "status": "error",
                    "url": final_url,
                    "error": f"最终重定向目标安全检查未通过: {final_err}",
                    "read_chars": 0,
                    "is_partial": False,
                }

            content_type = resp.headers.get_content_type()
            charset = resp.headers.get_content_charset() or "utf-8"

            # 仅允许读取 HTML/文本类型
            if not ("text" in content_type or "html" in content_type):
                return {
                    "status": "error",
                    "url": final_url,
                    "error": f"非文本类型页面 ({content_type})，跳过阅读",
                    "read_chars": 0,
                    "is_partial": False,
                }

            rem_read = deadline - time.monotonic()
            if rem_read <= 0:
                raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")

            chunks = []
            total_read = 0
            chunk_size = 8192
            target_read_limit = max_bytes + 1

            # 收集并识别所有底层缓冲与网络对象，全链路覆盖块长度、扩展及 trailer 等内部阻塞读取期限
            sock_objs, _sync_sock_timeout = install_deadline_guard(resp, deadline, timeout_sec_msg)

            while total_read < target_read_limit:
                rem_chunk = deadline - time.monotonic()
                if rem_chunk <= 0:
                    raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")
                for s in sock_objs:
                    if hasattr(s, "settimeout"):
                        try:
                            s.settimeout(max(0.001, rem_chunk))
                        except Exception:
                            pass

                to_read = min(chunk_size, target_read_limit - total_read)
                # 落实到可中止的底层读取边界 (read1)：每次读取最多执行一次底层系统调用，防止 BufferedReader.read 内部累积多次接收突破总超时预算
                chunk = None
                if hasattr(resp, "read1") and callable(resp.read1):
                    try:
                        res_chunk = resp.read1(to_read)
                        if isinstance(res_chunk, (bytes, bytearray)):
                            chunk = res_chunk
                    except (AttributeError, io.UnsupportedOperation, TypeError):
                        chunk = None

                if (
                    chunk is None
                    and not getattr(resp, "chunked", False)
                    and hasattr(resp, "fp")
                    and hasattr(resp.fp, "read1")
                    and callable(resp.fp.read1)
                ):
                    try:
                        res_chunk = resp.fp.read1(to_read)
                        if isinstance(res_chunk, (bytes, bytearray)):
                            chunk = res_chunk
                    except (AttributeError, io.UnsupportedOperation, TypeError):
                        chunk = None

                if chunk is None:
                    res_chunk = resp.read(to_read)
                    chunk = res_chunk if isinstance(res_chunk, (bytes, bytearray)) else b""
                if not chunk:
                    break
                chunks.append(chunk)
                total_read += len(chunk)

                if deadline - time.monotonic() <= 0:
                    raise socket.timeout(f"读取网页超时 ({timeout_sec_msg})")

            raw_bytes = b"".join(chunks)

            is_bytes_truncated = len(raw_bytes) > max_bytes
            if is_bytes_truncated:
                raw_bytes = raw_bytes[:max_bytes]

            try:
                html_text = raw_bytes.decode(charset, errors="replace")
            except Exception:
                html_text = raw_bytes.decode("utf-8", errors="replace")

            title, clean_text = clean_html_to_text(html_text)
            is_chars_truncated = len(clean_text) > max_chars
            final_content = clean_text[:max_chars]

            return {
                "status": "success",
                "url": final_url,
                "title": title or "无标题",
                "content": final_content,
                "read_chars": len(final_content),
                "is_partial": is_bytes_truncated or is_chars_truncated,
            }

    except urllib.error.HTTPError as e:
        return {
            "status": "error",
            "url": url,
            "error": f"HTTP错误 {e.code}: {e.reason}",
            "read_chars": 0,
            "is_partial": False,
        }
    except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, OSError) as e:
        err_str = str(e)
        reason = getattr(e, "reason", None)
        reason_str = str(reason) if reason else ""
        if (
            "timed out" in err_str.lower()
            or "timeout" in err_str.lower()
            or "超时" in err_str
            or "timed out" in reason_str.lower()
            or "timeout" in reason_str.lower()
            or "超时" in reason_str
            or isinstance(e, (socket.timeout, TimeoutError))
            or isinstance(reason, (socket.timeout, TimeoutError))
        ):
            timeout_sec_msg = f"超过{timeout}秒" if timeout != 5 else "超过5秒"
            return {
                "status": "error",
                "url": url,
                "error": f"读取网页超时 ({timeout_sec_msg})",
                "read_chars": 0,
                "is_partial": False,
            }
        return {
            "status": "error",
            "url": url,
            "error": f"网络连接失败: {err_str}",
            "read_chars": 0,
            "is_partial": False,
        }
    except Exception as e:
        return {
            "status": "error",
            "url": url,
            "error": f"读取失败: {str(e)}",
            "read_chars": 0,
            "is_partial": False,
        }
