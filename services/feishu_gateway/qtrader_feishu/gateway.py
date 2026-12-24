from __future__ import annotations

import json
import logging
import queue
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from .core import (
    CommandService,
    FreqtradeApiError,
    FreqtradeClient,
    GatewayConfig,
    MessageDeduplicator,
    extract_notification,
    parse_command,
    valid_bind_command,
)


LOGGER = logging.getLogger("qtrader.feishu")


class FeishuGateway:
    def __init__(self, config: GatewayConfig):
        self.config = config
        self.deduplicator = MessageDeduplicator()
        self.commands = CommandService(
            FreqtradeClient(
                config.freqtrade_url,
                config.freqtrade_username,
                config.freqtrade_password,
            )
        )
        log_level = getattr(lark.LogLevel, config.log_level)
        self.api_client = (
            lark.Client.builder()
            .app_id(config.app_id)
            .app_secret(config.app_secret)
            .log_level(log_level)
            .build()
        )
        self._send_lock = threading.Lock()
        self._command_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=256)
        self._http_server = self._new_http_server()

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.on_message)
            .build()
        )
        self.ws_client = lark.ws.Client(
            config.app_id,
            config.app_secret,
            event_handler=event_handler,
            log_level=log_level,
        )

    def run(self) -> None:
        for index in range(2):
            threading.Thread(
                target=self._command_worker,
                name=f"feishu-command-{index + 1}",
                daemon=True,
            ).start()
        http_thread = threading.Thread(
            target=self._http_server.serve_forever,
            name="feishu-webhook-http",
            daemon=True,
        )
        http_thread.start()
        LOGGER.info("internal webhook server listening on port %s", self.config.listen_port)
        self.ws_client.start()

    def on_message(self, data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        event = data.event
        if event is None or event.message is None or event.sender is None:
            return
        message = event.message
        sender = event.sender
        if sender.sender_type == "bot" or message.message_type != "text":
            return
        if self.deduplicator.seen(message.message_id or ""):
            return

        sender_id = sender.sender_id
        open_id = sender_id.open_id if sender_id is not None else ""
        chat_id = message.chat_id or ""
        if message.chat_type == "group" and not message.mentions:
            return
        mention_keys = [mention.key for mention in (message.mentions or []) if mention.key]

        if self.config.binding_mode:
            if valid_bind_command(
                message.content or "", self.config.bind_token, mention_keys
            ):
                self.reply(
                    message.message_id or "",
                    "\n".join(
                        [
                            "[q-trader] 绑定信息",
                            f"FEISHU_ALLOWED_CHAT_IDS={chat_id}",
                            f"FEISHU_ALLOWED_OPEN_IDS={open_id or ''}",
                            "请写入 .env，并立即清空 FEISHU_BIND_TOKEN。",
                        ]
                    ),
                )
            return

        if not self.config.is_authorized(chat_id, open_id or ""):
            LOGGER.warning("ignored a message from a non-allowlisted Feishu source")
            return

        command = parse_command(message.content or "", mention_keys)
        if command is None:
            command = "help"
        try:
            self._command_queue.put_nowait((message.message_id or "", command))
        except queue.Full:
            LOGGER.error("Feishu command queue is full")

    def _command_worker(self) -> None:
        while True:
            message_id, command = self._command_queue.get()
            try:
                self._process_command(message_id, command)
            except Exception:
                LOGGER.exception("unexpected Feishu command failure")
            finally:
                self._command_queue.task_done()

    def _process_command(self, message_id: str, command: str) -> None:
        try:
            response = self.commands.execute(command)
        except FreqtradeApiError:
            LOGGER.exception("Freqtrade read-only query failed")
            response = "[q-trader] 暂时无法读取交易机器人状态，请稍后重试。"
        self.reply(message_id, response)

    def reply(self, message_id: str, text: str) -> None:
        if not message_id:
            return
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .content(json.dumps({"text": text[:3500]}, ensure_ascii=False))
                .msg_type("text")
                .reply_in_thread(False)
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )
        try:
            with self._send_lock:
                response = self.api_client.im.v1.message.reply(request)
        except Exception:
            LOGGER.exception("Feishu reply request failed")
            return
        if not response.success():
            LOGGER.error(
                "Feishu reply failed: code=%s log_id=%s",
                response.code,
                response.get_log_id(),
            )

    def notify(self, text: str) -> bool:
        if not self.config.notify_chat_id:
            LOGGER.error("FEISHU_NOTIFY_CHAT_ID is not configured")
            return False
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(self.config.notify_chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text[:3500]}, ensure_ascii=False))
                .uuid(str(uuid.uuid4()))
                .build()
            )
            .build()
        )
        try:
            with self._send_lock:
                response = self.api_client.im.v1.message.create(request)
        except Exception:
            LOGGER.exception("Feishu notification request failed")
            return False
        if response.success():
            return True
        LOGGER.error(
            "Feishu notification failed: code=%s log_id=%s",
            response.code,
            response.get_log_id(),
        )
        return False

    def _new_http_server(self) -> ThreadingHTTPServer:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path != "/healthz":
                    self.send_error(404)
                    return
                self._json_response(200, {"status": "ok"})

            def do_POST(self) -> None:
                if self.path != "/freqtrade":
                    self.send_error(404)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self.send_error(400)
                    return
                if length <= 0 or length > 65536:
                    self.send_error(400)
                    return
                try:
                    payload = json.loads(self.rfile.read(length))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_error(400)
                    return
                text = extract_notification(payload)
                if not text:
                    self.send_error(422)
                    return
                if gateway.notify(text):
                    self._json_response(200, {"status": "sent"})
                else:
                    self._json_response(502, {"status": "failed"})

            def log_message(self, message_format: str, *args) -> None:
                LOGGER.debug("internal webhook: " + message_format, *args)

            def _json_response(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return ThreadingHTTPServer(("0.0.0.0", self.config.listen_port), Handler)
