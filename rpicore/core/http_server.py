"""HTTP server with a limited number of connections, used by the dashboard, the gateway and the camera."""
from __future__ import annotations

import threading
import time
from http.server import ThreadingHTTPServer

LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class BoundedServer(ThreadingHTTPServer):
    allow_reuse_address = True   # must be set before bind (class attribute)
    daemon_threads = True        # don't block shutdown on open streams
    # Every connection holds a thread and up to 1 MB of request body, so a flood of slow clients
    # could run the Pi out of RAM. Funnel, other tunnels and RPIcore itself connect from loopback, the
    # rest are direct connections; each group can get a smaller share, so it can't lock out the other.
    max_connections = 40
    max_tunnelled = 24           # from loopback
    max_direct = 40              # from the network

    def __init__(self, *args, **kwargs):
        self._conns: dict[int, bool] = {}        # id(socket) → came from loopback
        self._conns_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        tunnelled = client_address[0] in LOOPBACK
        with self._conns_lock:
            same = sum(t == tunnelled for t in self._conns.values())
            full = (len(self._conns) >= self.max_connections
                    or same >= (self.max_tunnelled if tunnelled else self.max_direct))
            if not full:
                self._conns[id(request)] = tunnelled
        if full:
            self.close_request(request)
            return
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        # socketserver calls this also when the thread could not start, so it must not count twice
        with self._conns_lock:
            self._conns.pop(id(request), None)
        super().shutdown_request(request)

    def get_request(self):
        # Out of file descriptors: accept() fails while the socket stays readable, so
        # serve_forever would spin at 100 % CPU. Back off instead and let it recover.
        try:
            return super().get_request()
        except OSError as e:
            if e.errno in (24, 23):   # EMFILE, ENFILE
                time.sleep(1.0)
            raise
