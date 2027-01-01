from __future__ import annotations

import socket
import threading
from pathlib import Path

from vazir.agent.loop import AgentLoop
from vazir.agent.router import ModelRouter
from vazir.core.config import VazirConfig
from vazir.tools.lsp import LSPManager
from vazir.web import _VazirThreadingHTTPServer, create_web_server


def test_web_client_disconnect_handling(tmp_path: Path) -> None:
    cfg = VazirConfig()
    router = ModelRouter(cfg.models)
    lsp = LSPManager(tmp_path)
    loop = AgentLoop(tmp_path, cfg, router=router, lsp=lsp)

    server, _app, _url = create_web_server(
        tmp_path, cfg, router, lsp, loop, host="127.0.0.1", port=0
    )
    port = server.server_address[1]

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.connect(("127.0.0.1", port))
            s.sendall(
                b"POST /api/settings/doctor HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 10\r\n\r\n123"
            )

        srv_inst = _VazirThreadingHTTPServer.__new__(_VazirThreadingHTTPServer)
        try:
            raise ConnectionAbortedError(10053, "An established connection was aborted")
        except ConnectionAbortedError:
            srv_inst.handle_error(None, ("127.0.0.1", port))
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2.0)
