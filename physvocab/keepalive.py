"""Lightweight HTTP health-check & keep-alive server for cloud hosting.

Runs in a daemon thread so PaaS hosts (Render, Koyeb, Railway, etc.) pass port/health checks
and external uptime monitors (e.g. UptimeRobot) can keep the service awake via GET/HEAD /health.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger(__name__)

HEALTH_PATHS = {"/", "/health", "/healthz", "/ping"}
BODY = b'{"status":"ok"}\n'


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._handle(send_body=True)

    def do_HEAD(self) -> None:
        self._handle(send_body=False)

    def _handle(self, send_body: bool) -> None:
        path = self.path.split("?", 1)[0]
        if path in HEALTH_PATHS:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            if send_body:
                self.wfile.write(BODY)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        log.debug("keepalive %s - %s", self.address_string(), format % args)


def _resolve_port(explicit: int | None = None) -> int:
    if explicit is not None:
        return explicit
    raw = (os.getenv("PORT") or os.getenv("KEEPALIVE_PORT") or "8080").strip()
    try:
        return int(raw)
    except ValueError:
        log.warning("Invalid PORT/KEEPALIVE_PORT %r; falling back to 8080", raw)
        return 8080


def _self_ping_loop(url: str, interval_s: int, stop_event: threading.Event) -> None:
    while not stop_event.wait(interval_s):
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                log.debug("keepalive self-ping %s -> %s", url, resp.status)
        except Exception as e:
            log.warning("keepalive self-ping %s failed: %s", url, e)


def start(port: int | None = None) -> tuple[ThreadingHTTPServer, threading.Event] | None:
    """Start the background health-check server unless KEEPALIVE_ENABLED=0."""
    enabled = os.getenv("KEEPALIVE_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
    if not enabled:
        log.info("keepalive disabled via KEEPALIVE_ENABLED")
        return None
    bind_port = _resolve_port(port)
    try:
        server = ThreadingHTTPServer(("0.0.0.0", bind_port), _Handler)
    except OSError as e:
        log.warning("keepalive could not bind 0.0.0.0:%s (%s); continuing without HTTP server", bind_port, e)
        return None
    thread = threading.Thread(target=server.serve_forever, name="keepalive-http", daemon=True)
    thread.start()
    log.info("keepalive HTTP server listening on 0.0.0.0:%s (/health)", server.server_address[1])

    stop_event = threading.Event()
    ping_url = os.getenv("KEEPALIVE_URL", "").strip()
    if ping_url:
        try:
            interval = max(30, int(os.getenv("KEEPALIVE_INTERVAL", "300").strip() or "300"))
        except ValueError:
            interval = 300
        pt = threading.Thread(target=_self_ping_loop, args=(ping_url, interval, stop_event),
                              name="keepalive-pinger", daemon=True)
        pt.start()
        log.info("keepalive self-pinger active for %s every %ss", ping_url, interval)
    return server, stop_event
