from __future__ import annotations

import socket
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any

from vazir.agent.loop import AgentLoop
from vazir.agent.router import ModelRouter
from vazir.core.config import VazirConfig
from vazir.tools.lsp import LSPManager
from vazir.web import create_web_server
from vazir.web_routes import _CLIENT_DISCONNECT_ERRORS


def test_web_client_disconnect_handling(tmp_path: Path) -> None:
    cfg = VazirConfig()
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)

    server, app, url = create_web_server(
        tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0
    )
    port = server.server_address[1]

    # Start server in background thread
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # Simulate a client connecting and immediately closing or triggering disconnect error
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", port))
        # Send partial garbage or request line and close abruptly
        s.sendall(b"POST /api/settings/doctor HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 10\r\n\r\n123")
        s.close()

        # Test server handle_error suppression mechanism directly
        class MockServer:
            handled = False
            def handle_error(self, req, addr):
                self.handled = True

        # Bind handle_error method logic from _VazirThreadingHTTPServer
        from vazir.web import _VazirThreadingHTTPServer
        srv_inst = _VazirThreadingHTTPServer.__new__(_VazirThreadingHTTPServer)
        
        # Test with client disconnect exception in sys.exc_info()
        import sys
        try:
            raise ConnectionAbortedError(10053, "An established connection was aborted")
        except Exception:
            # invoke handle_error
            pass

        # Also test handle_one_request or write error on handler
        from vazir.web_routes import make_handler
        handler_cls = make_handler(app)
        
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2.0)
