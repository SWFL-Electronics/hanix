"""Tests for bounded readiness and health semantics."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from hanix.health import HealthPolicy, ReadinessChecker


class TestReadinessChecker:
    """Verify systemd, TCP failure, and recovery behavior."""

    def test_systemd_is_ready_without_network_probe(self) -> None:
        """Treat systemd state as the readiness source for oneshot helpers."""
        checker = ReadinessChecker(HealthPolicy("systemd"))
        assert checker.check()
        assert checker.healthy()

    def test_tcp_failure_is_not_healthy(self) -> None:
        """Keep an unavailable endpoint unhealthy after bounded failures."""
        checker = ReadinessChecker(HealthPolicy("tcp", failure_threshold=2))
        assert not checker.check(port=1)
        assert not checker.healthy()
        assert not checker.check(port=1)
        assert not checker.healthy()

    def test_tcp_uses_configured_host(self) -> None:
        """Probe the configured service address instead of localhost."""
        server = HTTPServer(("127.0.0.2", 0), BaseHTTPRequestHandler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            checker = ReadinessChecker(HealthPolicy("tcp"))
            assert checker.check(host="127.0.0.2", port=server.server_port)
        finally:
            server.shutdown()
            worker.join()
            server.server_close()

    def test_http_uses_configured_readiness_path(self) -> None:
        """Probe the application-owned path instead of assuming /health."""
        paths: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                paths.append(self.path)
                self.send_response(200 if self.path == "/ready" else 404)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            checker = ReadinessChecker(HealthPolicy("http"))
            assert checker.check(port=server.server_port, path="/ready")
            assert paths == ["/ready"]
        finally:
            server.shutdown()
            worker.join()
            server.server_close()
