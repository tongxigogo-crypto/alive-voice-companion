import asyncio
import contextlib
import errno
import io
import json
import threading
import types
import unittest
from unittest.mock import AsyncMock, patch

from loguru import logger as loguru_logger
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from core.connection import ConnectionHandler
from core.utils.connection_telemetry import emit_connection_close
from core.websocket_server import WebSocketServer


class CaptureLogger:
    def __init__(self):
        self.records = []

    def bind(self, **_kwargs):
        return self

    def _record(self, level, message, *args, **kwargs):
        self.records.append((level, message, args, kwargs))

    def debug(self, message, *args, **kwargs):
        self._record("debug", message, *args, **kwargs)

    def info(self, message, *args, **kwargs):
        self._record("info", message, *args, **kwargs)

    def warning(self, message, *args, **kwargs):
        self._record("warning", message, *args, **kwargs)

    def error(self, message, *args, **kwargs):
        self._record("error", message, *args, **kwargs)


class ServeProbe:
    def __init__(self):
        self.entered = asyncio.Event()
        self.kwargs = None

    def __call__(self, _handler, _host, _port, **kwargs):
        self.kwargs = kwargs
        probe = self

        class Context:
            async def __aenter__(self):
                probe.entered.set()
                return self

            async def __aexit__(self, *_args):
                return False

        return Context()


def server_for_test(**overrides):
    config = {
        "server": {"ip": "127.0.0.1", "port": 0},
        "websocket_ping_interval": 15,
        "websocket_ping_timeout": 20,
    }
    config.update(overrides)
    server = WebSocketServer.__new__(WebSocketServer)
    server.config = config
    return server


class KeepaliveTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_forwards_valid_keepalive_values_to_serve(self):
        server = server_for_test()
        probe = ServeProbe()
        with patch("core.websocket_server.websockets.serve", new=probe):
            task = asyncio.create_task(server.start())
            await asyncio.wait_for(probe.entered.wait(), timeout=1)
            self.assertEqual(probe.kwargs.get("ping_interval"), 15)
            self.assertEqual(probe.kwargs.get("ping_timeout"), 20)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_start_rejects_invalid_keepalive_values(self):
        invalid = [
            {"websocket_ping_interval": True},
            {"websocket_ping_timeout": False},
            {"websocket_ping_interval": float("nan")},
            {"websocket_ping_timeout": float("nan")},
            {"websocket_ping_interval": 0},
            {"websocket_ping_timeout": 0},
            {"websocket_ping_interval": -1},
            {"websocket_ping_timeout": -1},
        ]
        for update in invalid:
            with self.subTest(update=update):
                server = server_for_test(**update)
                probe = ServeProbe()
                completed = asyncio.get_running_loop().create_future()
                completed.set_result(None)
                with patch("core.websocket_server.websockets.serve", new=probe), patch(
                    "core.websocket_server.asyncio.Future", return_value=completed
                ):
                    with self.assertRaises(ValueError):
                        await server.start()

    async def test_none_disables_keepalive_without_boolean_toggle(self):
        server = server_for_test(
            websocket_ping_interval=None,
            websocket_ping_timeout=None,
        )
        probe = ServeProbe()
        completed = asyncio.get_running_loop().create_future()
        completed.set_result(None)
        with patch("core.websocket_server.websockets.serve", new=probe), patch(
            "core.websocket_server.asyncio.Future", return_value=completed
        ):
            await server.start()
        self.assertIsNone(probe.kwargs.get("ping_interval"))
        self.assertIsNone(probe.kwargs.get("ping_timeout"))


class FakeWebSocket:
    def __init__(self, iterator, received_code=1000, sent_code=1000, order=True):
        self.request = types.SimpleNamespace(headers={}, path="/xiaozhi/v1/")
        self.remote_address = ("127.0.0.1", 8000)
        self.protocol = types.SimpleNamespace(
            close_rcvd=Close(received_code, "secret-close-reason"),
            close_sent=Close(sent_code, "secret-close-reason"),
            close_rcvd_then_sent=order,
        )
        self._iterator = iterator

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._iterator()




class CloseFailWebSocket(FakeWebSocket):
    def __init__(self, iterator):
        super().__init__(iterator)
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1
        raise RuntimeError("synthetic-secret-ws-close")
def normal_iterator():
    async def next_item():
        raise StopAsyncIteration

    return next_item


def failing_iterator(exc):
    async def next_item():
        raise exc

    return next_item


async def run_handler(websocket):
    handler = ConnectionHandler.__new__(ConnectionHandler)
    handler.logger = CaptureLogger()
    handler.session_id = "fixture-session"
    handler.config = {"xiaozhi": {"audio_params": {"sample_rate": 24000}}}
    handler._check_timeout = AsyncMock()
    handler._check_aec_cache_expiry = AsyncMock()
    handler._check_proactive_speech = AsyncMock()
    handler._background_initialize = AsyncMock()
    handler._save_and_close = AsyncMock()
    with patch(
        "core.utils.autonomous_explorer.start_autonomous_exploration_task",
        return_value=None,
    ):
        await handler.handle_connection(websocket)
    return handler


def close_events(logger):
    return [
        record
        for record in logger.records
        if record[0] == "info" and record[1].startswith("websocket_connection_closed ")
    ]


class CloseTelemetryWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_iterator_emits_one_safe_close_event(self):
        handler = await run_handler(FakeWebSocket(normal_iterator()))
        events = close_events(handler.logger)
        self.assertEqual(len(events), 1)
        fields = events[0][3]
        self.assertEqual(fields["session_id"], "fixture-session")
        self.assertEqual(fields["received_close_code"], 1000)
        self.assertEqual(fields["sent_close_code"], 1000)
        self.assertEqual(fields["close_order"], "received_then_sent")
        self.assertIsNone(fields["exception_type"])
        self.assertNotIn("secret-close-reason", str(handler.logger.records))

    async def test_abnormal_connection_closed_emits_one_safe_close_event(self):
        error = ConnectionClosedError(
            Close(1011, "secret-close-reason"),
            Close(1011, "secret-close-reason"),
            True,
        )
        error.__cause__ = OSError(errno.ECONNRESET, "secret-oserror")
        handler = await run_handler(
            FakeWebSocket(
                failing_iterator(error),
                received_code=1011,
                sent_code=1011,
            )
        )
        events = close_events(handler.logger)
        self.assertEqual(len(events), 1)
        fields = events[0][3]
        self.assertEqual(fields["session_id"], "fixture-session")
        self.assertEqual(fields["received_close_code"], 1011)
        self.assertEqual(fields["sent_close_code"], 1011)
        self.assertEqual(fields["exception_type"], "ConnectionClosedError")
        self.assertEqual(fields["os_error_errno"], errno.ECONNRESET)
        self.assertNotIn("secret-close-reason", str(handler.logger.records))
        self.assertNotIn("secret-oserror", str(handler.logger.records))






    def test_actual_loguru_message_is_safe_json(self):
        import time

        output = io.StringIO()
        sink_id = loguru_logger.add(output, format="{message}", level="INFO")
        error = ConnectionClosedError(
            Close(1011, "secret-close-reason"),
            Close(1011, "secret-close-reason"),
            True,
        )
        try:
            emit_connection_close(
                loguru_logger,
                session_id="logger-fixture-session",
                started_monotonic=time.monotonic() - 1,
                websocket=FakeWebSocket(
                    normal_iterator(), received_code=1011, sent_code=1011
                ),
                exception=error,
            )
        finally:
            loguru_logger.remove(sink_id)
        rendered = output.getvalue().strip()
        self.assertTrue(rendered.startswith("websocket_connection_closed "))
        payload = json.loads(rendered.split(" ", 1)[1])
        self.assertEqual(payload["received_close_code"], 1011)
        self.assertEqual(payload["exception_type"], "ConnectionClosedError")
        self.assertNotIn("secret-close-reason", rendered)
class CleanupFailureTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_double_cleanup_failure_still_emits_one_safe_event(self):
        handler = ConnectionHandler.__new__(ConnectionHandler)
        handler.logger = CaptureLogger()
        handler.session_id = "cleanup-fixture-session"
        handler.config = {"xiaozhi": {"audio_params": {"sample_rate": 24000}}}
        handler._check_timeout = AsyncMock()
        handler._check_aec_cache_expiry = AsyncMock()
        handler._check_proactive_speech = AsyncMock()
        handler._background_initialize = AsyncMock()
        handler._save_and_close = AsyncMock(
            side_effect=RuntimeError("synthetic-secret-save")
        )
        handler.close = AsyncMock(
            side_effect=OSError(errno.ECONNRESET, "synthetic-secret-close")
        )
        websocket = FakeWebSocket(normal_iterator())
        with patch(
            "core.utils.autonomous_explorer.start_autonomous_exploration_task",
            return_value=None,
        ):
            await handler.handle_connection(websocket)
        events = close_events(handler.logger)
        self.assertEqual(len(events), 1)
        self.assertNotIn("synthetic-secret-save", str(handler.logger.records))
        self.assertNotIn("synthetic-secret-close", str(handler.logger.records))


class ActualCleanupDependencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_save_and_close_hides_close_dependency_exception(self):
        output = io.StringIO()
        sink_id = loguru_logger.add(output, format="{message}", level="ERROR")
        handler = ConnectionHandler.__new__(ConnectionHandler)
        handler.session_id = "actual-save-fixture"
        handler.chat_history_conf = 0
        handler.memory = None
        handler.logger = loguru_logger
        handler.close = AsyncMock(
            side_effect=RuntimeError("synthetic-secret-save-close")
        )
        try:
            await handler._save_and_close(object())
        finally:
            loguru_logger.remove(sink_id)
        self.assertEqual(handler.close.await_count, 1)
        self.assertNotIn("synthetic-secret-save-close", output.getvalue())

    async def test_actual_close_failures_keep_one_safe_terminal_telemetry(self):
        output = io.StringIO()
        sink_id = loguru_logger.add(output, format="{message}", level="INFO")
        handler = ConnectionHandler.__new__(ConnectionHandler)
        handler.logger = loguru_logger
        handler.session_id = "actual-close-fixture"
        handler.config = {"xiaozhi": {"audio_params": {"sample_rate": 24000}}}
        handler._check_timeout = AsyncMock()
        handler._check_aec_cache_expiry = AsyncMock()
        handler._check_proactive_speech = AsyncMock()
        handler._background_initialize = AsyncMock()
        handler.memory = None
        handler.chat_history_conf = 0
        handler.stop_event = threading.Event()
        handler.executor = None
        handler.tts = None
        handler.asr = None
        cleanup = AsyncMock(side_effect=RuntimeError("synthetic-secret-cleanup"))
        handler.func_handler = types.SimpleNamespace(cleanup=cleanup)
        websocket = CloseFailWebSocket(normal_iterator())
        try:
            with patch(
                "core.utils.autonomous_explorer.start_autonomous_exploration_task",
                return_value=None,
            ):
                await handler.handle_connection(websocket)
        finally:
            loguru_logger.remove(sink_id)
        rendered = output.getvalue()
        events = [
            line for line in rendered.splitlines()
            if "websocket_connection_closed " in line
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(cleanup.await_count, 1)
        self.assertEqual(websocket.close_calls, 1)
        self.assertNotIn("synthetic-secret-cleanup", rendered)
        self.assertNotIn("synthetic-secret-ws-close", rendered)
async def real_exchange(action):
    import websockets
    from websockets.asyncio.client import connect

    handlers = []
    handler_done = asyncio.Event()

    async def application_handler(websocket):
        handler = ConnectionHandler.__new__(ConnectionHandler)
        handler.logger = CaptureLogger()
        handler.session_id = "real-fixture-session"
        handler.config = {"xiaozhi": {"audio_params": {"sample_rate": 24000}}}
        handler._check_timeout = AsyncMock()
        handler._check_aec_cache_expiry = AsyncMock()
        handler._check_proactive_speech = AsyncMock()
        handler._background_initialize = AsyncMock()
        handler._save_and_close = AsyncMock()
        handlers.append(handler)
        try:
            await handler.handle_connection(websocket)
        finally:
            handler_done.set()

    server = WebSocketServer.__new__(WebSocketServer)
    server.config = {
        "server": {"ip": "127.0.0.1", "port": 0},
        "websocket_ping_interval": 0.05,
        "websocket_ping_timeout": 0.2,
    }
    server._handle_connection = application_handler
    server._http_response = lambda *_args: None
    original_serve = websockets.serve

    class RealServeProbe:
        def __init__(self):
            self.entered = asyncio.Event()
            self.server = None
            self.kwargs = None

        def __call__(self, handler, host, port, **kwargs):
            self.kwargs = kwargs
            underlying = original_serve(handler, host, port, **kwargs)
            probe = self

            class Context:
                async def __aenter__(self):
                    probe.server = await underlying.__aenter__()
                    probe.entered.set()
                    return probe.server

                async def __aexit__(self, *args):
                    return await underlying.__aexit__(*args)

            return Context()

    probe = RealServeProbe()
    start_task = None
    client = None
    with patch("core.websocket_server.websockets.serve", new=probe), patch(
        "core.utils.autonomous_explorer.start_autonomous_exploration_task",
        return_value=None,
    ):
        start_task = asyncio.create_task(server.start())
        await asyncio.wait_for(probe.entered.wait(), timeout=1)
        port = probe.server.server.sockets[0].getsockname()[1]
        client = await connect(
            f"ws://127.0.0.1:{port}/xiaozhi/v1/",
            ping_interval=None,
            ping_timeout=None,
        )
        try:
            if action == "normal":
                await client.close(code=1000, reason="synthetic-secret")
            elif action == "error":
                await client.close(code=1011, reason="synthetic-secret")
            elif action == "abort":
                client.transport.abort()
            elif action == "ping":
                pong_waiter = await client.ping(b"fixture-ping")
                await asyncio.wait_for(pong_waiter, timeout=1)
                await asyncio.sleep(0.15)
                await client.close(code=1000, reason="synthetic-secret")
            else:
                raise AssertionError(f"unknown action: {action}")
        finally:
            if action == "abort":
                with contextlib.suppress(Exception):
                    await client.wait_closed()
            elif client.state.name != "CLOSED":
                await client.close()
        await asyncio.wait_for(handler_done.wait(), timeout=1)
        start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await start_task
    return handlers[0], probe


class RealWebSocketRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_normal_and_1011_close_events_are_exactly_once(self):
        for action, code in (("normal", 1000), ("error", 1011)):
            with self.subTest(action=action):
                handler, _probe = await real_exchange(action)
                events = close_events(handler.logger)
                self.assertEqual(len(events), 1)
                fields = events[0][3]
                self.assertEqual(fields["session_id"], "real-fixture-session")
                self.assertEqual(fields["received_close_code"], code)
                self.assertNotIn("synthetic-secret", str(handler.logger.records))
                payload = json.loads(events[0][1].split(" ", 1)[1].replace("{{", "{").replace("}}", "}"))
                self.assertEqual(payload["received_close_code"], code)
                self.assertEqual(payload["session_id"], "real-fixture-session")

    async def test_real_tcp_abort_emits_safe_event_once(self):
        handler, _probe = await real_exchange("abort")
        events = close_events(handler.logger)
        self.assertEqual(len(events), 1)
        fields = events[0][3]
        self.assertIn(fields["exception_type"], ("ConnectionClosedError", "ConnectionClosed"))
        self.assertTrue(
            fields["os_error_errno"] is None
            or isinstance(fields["os_error_errno"], int)
        )
        self.assertNotIn("synthetic-secret", str(handler.logger.records))

    async def test_real_ping_pong_uses_forwarded_keepalive_and_stays_safe(self):
        handler, probe = await real_exchange("ping")
        self.assertEqual(probe.kwargs["ping_interval"], 0.05)
        self.assertEqual(probe.kwargs["ping_timeout"], 0.2)
        events = close_events(handler.logger)
        self.assertEqual(len(events), 1)
        self.assertNotIn("fixture-ping", str(handler.logger.records))
        self.assertNotIn("synthetic-secret", str(handler.logger.records))
if __name__ == "__main__":
    unittest.main()
