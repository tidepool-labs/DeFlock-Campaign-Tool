"""A1: serve a known export through the host panel on a private rehearsal port.

This exercises the application used by records-console.service, not systemd,
public Access, the phone, or the Workers shim. It never contacts an existing port.
"""
import hashlib
import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from . import admin_panel
from .rehearse_console import _RUN_ID, _build_export, _empty_private, _output

STAGES = ("A1",)
TITLE = "Host console serves the selected rehearsal export"


def _board(server):
    # Process exactly our own socket, not other requests to the ephemeral port.
    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
        client.connect()
        server.socket.settimeout(3)
        sock, peer = server.get_request()
        with closing(sock):
            if peer != client.sock.getsockname():
                raise OSError("unexpected rehearsal peer")
            sock.settimeout(3)
            client.request("GET", "/board", headers={"Connection": "close"})
            with ThreadPoolExecutor(max_workers=1) as worker:
                served = worker.submit(server.finish_request, sock, peer)
                with client.getresponse() as response:
                    body = response.read(1024 * 1024 + 1)
                    status = response.status
                served.result()
    return status, body


def run(sandbox):
    sandbox = Path(sandbox)
    result = {"stages": list(STAGES), "steps": [], "manual_steps": [], "codes": []}

    def step(name, code="OK", paths=()):
        result["steps"].append({"name": name, "code": code, "outputs": [_output(sandbox, p) for p in paths]})
        if code != "OK":
            result["codes"].append(code)
        return result

    if sandbox != sandbox.resolve() or not _empty_private(sandbox):
        return step("host_export", "SANDBOX_INVALID")
    root, manifest = _build_export(sandbox)
    step("host_export", paths=[manifest])
    with admin_panel.build_server(run_id="auto", actor="rehearsal", port=0, export_root=str(root), system=False) as server:
        if server.socket.getsockname() != ("127.0.0.1", server.server_port) or not server.server_port:
            return step("private_listener", "NOT_LOOPBACK")
        step("private_listener")
        status, body = _board(server)
        if status != 200 or len(body) > 1024 * 1024 or f"<p>Run {_RUN_ID}.".encode() not in body:
            return step("selected_board", "HOST_BOARD_MISMATCH")
        observation = sandbox / "host-board.json"
        observation.write_text(json.dumps({"method": "GET", "path": "/board", "status": status,
                                           "run_id": _RUN_ID, "sha256": hashlib.sha256(body).hexdigest()}) + "\n")
        step("selected_board", paths=[observation])
    return step("listener_closed", "OK" if server.socket.fileno() == -1 else "LISTENER_OPEN")
