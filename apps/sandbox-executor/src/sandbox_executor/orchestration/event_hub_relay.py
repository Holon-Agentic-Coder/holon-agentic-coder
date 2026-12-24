from __future__ import annotations

import contextlib
import os
import socket
import threading

# why: the relay runs in a networkless container without the package's runtime dependencies or environment, so it
# why: imports the standard library only.
LISTEN_SOCKET = "/run/holon/event-hub.sock"
HOST_SOCKET = "/run/holon-host/event-hub.sock"
LISTEN_MODE = 0o600
CHUNK_BYTES = 65536


def _pump(source: socket.socket, sink: socket.socket) -> None:
    try:
        while chunk := source.recv(CHUNK_BYTES):
            sink.sendall(chunk)
    except OSError:
        for peer in (source, sink):
            with contextlib.suppress(OSError):
                peer.shutdown(socket.SHUT_RDWR)
        return
    with contextlib.suppress(OSError):
        sink.shutdown(socket.SHUT_WR)


def _relay_client(client: socket.socket, upstream_path: str) -> None:
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(upstream_path)
    except OSError:
        upstream.close()
        client.close()
        return
    downstream = threading.Thread(target=_pump, args=(upstream, client), daemon=True)
    downstream.start()
    _pump(client, upstream)
    downstream.join()
    upstream.close()
    client.close()


def serve(listen_path: str, upstream_path: str, ready: threading.Event | None = None) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(listen_path)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(listen_path)
    os.chmod(listen_path, LISTEN_MODE)
    listener.listen()
    if ready is not None:
        ready.set()
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            continue
        try:
            threading.Thread(target=_relay_client, args=(client, upstream_path), daemon=True).start()
        except RuntimeError:
            client.close()


if __name__ == "__main__":
    serve(LISTEN_SOCKET, HOST_SOCKET)
