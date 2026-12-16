import asyncio
import logging
import math

import websockets
from config.logger import setup_logging


class SuppressInvalidHandshakeFilter(logging.Filter):
    """过滤掉无效握手错误日志（如HTTPS访问WS端口）"""

    def filter(self, record):
        msg = record.getMessage()
        suppress_keywords = [
            "opening handshake failed",
            "did not receive a valid HTTP request",
            "connection closed while reading HTTP request",
            "line without CRLF",
        ]
        return not any(keyword in msg for keyword in suppress_keywords)


def _setup_websockets_logger():
    """配置 websockets 相关的所有 logger，过滤无效握手错误"""
    filter_instance = SuppressInvalidHandshakeFilter()
    for logger_name in ["websockets", "websockets.server", "websockets.client"]:
        logger = logging.getLogger(logger_name)
        logger.addFilter(filter_instance)


_setup_websockets_logger()


from core.connection import ConnectionHandler
from config.config_loader import get_config_from_api_async
from core.auth import AuthManager, AuthenticationError
from core.utils.device_access import authenticate_device, auth_mode
from core.utils.modules_initialize import initialize_modules
from core.utils.util import check_vad_update, check_asr_update

TAG = __name__


_DEFAULT_WEBSOCKET_PING_INTERVAL = 15
_DEFAULT_WEBSOCKET_PING_TIMEOUT = 20


def _validated_ping_value(name, value):
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(
            f"{name} must be a finite positive number or null"
        )
    return value


def _websocket_keepalive_options(config):
    server_config = config.get("server", {})
    interval = config.get(
        "websocket_ping_interval",
        server_config.get(
            "websocket_ping_interval", _DEFAULT_WEBSOCKET_PING_INTERVAL
        ),
    )
    timeout = config.get(
        "websocket_ping_timeout",
        server_config.get(
            "websocket_ping_timeout", _DEFAULT_WEBSOCKET_PING_TIMEOUT
        ),
    )
    return (
        _validated_ping_value("websocket_ping_interval", interval),
        _validated_ping_value("websocket_ping_timeout", timeout),
    )

class WebSocketServer:
    def __init__(self, config: dict):
        self.config = config
        self.logger = setup_logging(config)
        self.config_lock = asyncio.Lock()
        modules = initialize_modules(
            self.logger,
            self.config,
            "VAD" in self.config["selected_module"],
            "ASR" in self.config["selected_module"],
            "LLM" in self.config["selected_module"],
            False,
            "Memory" in self.config["selected_module"],
            "Intent" in self.config["selected_module"],
        )
        self._vad = modules["vad"] if "vad" in modules else None
        self._asr = modules["asr"] if "asr" in modules else None
        self._llm = modules["llm"] if "llm" in modules else None
        self._intent = modules["intent"] if "intent" in modules else None
        self._memory = modules["memory"] if "memory" in modules else None

        auth_config = self.config["server"].get("auth", {})
        self.auth_enable = auth_config.get("enabled", False)
        # 设备白名单
        self.allowed_devices = set(auth_config.get("allowed_devices", []))
        secret_key = self.config["server"]["auth_key"]
        expire_seconds = auth_config.get("expire_seconds", None)
        self.auth = AuthManager(secret_key=secret_key, expire_seconds=expire_seconds)

        # 单设备在线互斥锁与状态追踪（方案 1：同一时间只服务一个设备）
        self.active_connection_lock = asyncio.Lock()
        self.active_device_id = None
        self.active_websocket = None
        self.active_handler = None

    async def start(self):
        server_config = self.config["server"]
        host = server_config.get("ip", "0.0.0.0")
        port = int(server_config.get("port", 8000))
        ping_interval, ping_timeout = _websocket_keepalive_options(self.config)

        async with websockets.serve(
            self._handle_connection,
            host,
            port,
            process_request=self._http_response,
            ping_interval=ping_interval,
            ping_timeout=ping_timeout,
        ):
            await asyncio.Future()

    async def _handle_connection(self, websocket: websockets.ServerConnection):
        # Real websockets.Headers is mutable and case-insensitive. Make a
        # canonical copy nevertheless so every downstream consumer sees the same
        # identifiers. Never transport credentials in URL query strings.
        from urllib.parse import parse_qs, urlsplit
        from websockets.datastructures import Headers, MultipleValuesError
        try:
            headers = {str(k).lower(): v for k, v in websocket.request.headers.items()}
            query = parse_qs(urlsplit(websocket.request.path or "").query, max_num_fields=32)
            if "authorization" in query:
                raise AuthenticationError("URL credentials are not supported")
            if auth_mode(self.config) != "paired_device":
                # Legacy browser clients may supply identifiers in the query;
                # the credential still belongs in an Authorization header.
                for name in ("device-id", "client-id"):
                    if not headers.get(name) and name in query:
                        if len(query[name]) != 1:
                            raise AuthenticationError("Ambiguous device identity")
                        headers[name] = query[name][0]
            websocket.request.headers = Headers(headers)
            authenticated_device_id = await self._handle_auth(websocket)
        except (AuthenticationError, MultipleValuesError, KeyError, ValueError, TypeError):
            await websocket.send("认证失败")
            await websocket.close(code=1008, reason="Authentication failed")
            return

        # Authenticated identity is authoritative for slot ownership. The legacy
        # unauthenticated mode has no such identity and cannot use Mac controls.
        device_id = authenticated_device_id or headers.get("device-id", "")

        # 多设备并发互斥策略（方案 1：同一时间只服务一个设备）
        concurrency_mode = self.config.get("server", {}).get("device_concurrency", "single_device")
        if concurrency_mode == "single_device":
            async with self.active_connection_lock:
                is_active = (
                    self.active_websocket is not None
                    and not getattr(self.active_websocket, "closed", False)
                )
                if is_active:
                    if device_id == self.active_device_id:
                        self.logger.bind(tag=TAG).info(
                            f"【多设备并发策略】同设备重连: 设备 {device_id} 发起新连接，踢掉旧连接并迁移会话"
                        )
                        old_ws = self.active_websocket
                        old_handler = self.active_handler
                        try:
                            if old_handler and hasattr(old_handler, "client_abort"):
                                old_handler.client_abort = True
                            await old_ws.close(code=1000, reason="Reconnected from new connection")
                        except Exception as e:
                            self.logger.bind(tag=TAG).warning(f"踢掉旧连接异常: {e}")
                        self.active_device_id = device_id
                        self.active_websocket = websocket
                        self.active_handler = None
                    else:
                        self.logger.bind(tag=TAG).warning(
                            f"【多设备并发策略】拒绝新连接: 当前已有设备【{self.active_device_id}】在线，拒绝新设备【{device_id}】"
                        )
                        try:
                            import json
                            err_msg = json.dumps({
                                "type": "error",
                                "code": 4003,
                                "message": f"Server busy: device {self.active_device_id} is currently online"
                            }, ensure_ascii=False)
                            await websocket.send(err_msg)
                            await websocket.close(code=4003, reason=f"Busy: {self.active_device_id} online")
                        except Exception:
                            await websocket.close()
                        return
                else:
                    self.active_device_id = device_id
                    self.active_websocket = websocket
                    self.active_handler = None

        """处理新连接，每次创建独立的ConnectionHandler"""
        # 创建ConnectionHandler时传入当前server实例
        handler = ConnectionHandler(
            self.config,
            self._vad,
            self._asr,
            self._llm,
            self._memory,
            self._intent,
            self,  # 传入server实例
        )
        # Only this server-side result can authorize local computer tools.
        handler.authenticated_device_id = authenticated_device_id
        if concurrency_mode == "single_device":
            async with self.active_connection_lock:
                if self.active_websocket == websocket:
                    self.active_handler = handler

        try:
            await handler.handle_connection(websocket)
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"处理连接时出错: {e}")
        finally:
            if concurrency_mode == "single_device":
                async with self.active_connection_lock:
                    if self.active_websocket == websocket:
                        self.logger.bind(tag=TAG).info(
                            f"【多设备并发策略】设备 {device_id} 连接断开，释放活跃设备锁"
                        )
                        self.active_device_id = None
                        self.active_websocket = None
                        self.active_handler = None
            # 强制关闭连接（如果还没有关闭的话）
            try:
                # 安全地检查WebSocket状态并关闭
                if hasattr(websocket, "closed") and not websocket.closed:
                    await websocket.close()
                elif hasattr(websocket, "state") and websocket.state.name != "CLOSED":
                    await websocket.close()
                else:
                    # 如果没有closed属性，直接尝试关闭
                    await websocket.close()
            except Exception as close_error:
                self.logger.bind(tag=TAG).error(
                    f"服务器端强制关闭连接时出错: {close_error}"
                )

    async def _http_response(self, websocket, request_headers):
        # 检查是否为 WebSocket 升级请求
        if request_headers.headers.get("connection", "").lower() == "upgrade":
            # 如果是 WebSocket 请求，返回 None 允许握手继续
            return None
        else:
            # 如果是普通 HTTP 请求，返回 "server is running"
            return websocket.respond(200, "Server is running\n")

    async def update_config(self) -> bool:
        """更新服务器配置并重新初始化组件

        Returns:
            bool: 更新是否成功
        """
        try:
            async with self.config_lock:
                # 重新获取配置（使用异步版本）
                new_config = await get_config_from_api_async(self.config)
                if new_config is None:
                    self.logger.bind(tag=TAG).error("获取新配置失败")
                    return False
                self.logger.bind(tag=TAG).info(f"获取新配置成功")
                # 检查 VAD 和 ASR 类型是否需要更新
                update_vad = check_vad_update(self.config, new_config)
                update_asr = check_asr_update(self.config, new_config)
                self.logger.bind(tag=TAG).info(
                    f"检查VAD和ASR类型是否需要更新: {update_vad} {update_asr}"
                )
                # 更新配置
                self.config = new_config
                # 重新初始化组件
                modules = initialize_modules(
                    self.logger,
                    new_config,
                    update_vad,
                    update_asr,
                    "LLM" in new_config["selected_module"],
                    False,
                    "Memory" in new_config["selected_module"],
                    "Intent" in new_config["selected_module"],
                )

                # 更新组件实例
                if "vad" in modules:
                    self._vad = modules["vad"]
                if "asr" in modules:
                    self._asr = modules["asr"]
                if "llm" in modules:
                    self._llm = modules["llm"]
                if "intent" in modules:
                    self._intent = modules["intent"]
                if "memory" in modules:
                    self._memory = modules["memory"]
                self.logger.bind(tag=TAG).info(f"更新配置任务执行完毕")
                return True
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"更新服务器配置失败: {str(e)}")
            return False

    async def _handle_auth(self, websocket: websockets.ServerConnection):
        return authenticate_device(self.config, websocket.request.headers, self.auth)
