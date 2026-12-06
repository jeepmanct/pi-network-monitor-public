#!/usr/bin/env python3
"""Serves the web UI. Like `python -m http.server`, but tells browsers to check for a newer copy of every file before using a
saved one. Without that, a phone can go on showing an old menu long after an update. An unchanged file is not sent again.

    web_server.py PORT DIRECTORY
"""
import contextlib
import socket
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")      # "ask first", not "never save": the app still works offline
        super().end_headers()


class DualStackServer(ThreadingHTTPServer):
    """One socket for IPv6 and IPv4, as `python -m http.server` does."""
    address_family = socket.AF_INET6 if socket.has_ipv6 else socket.AF_INET

    def server_bind(self):
        with contextlib.suppress(Exception):               # not needed on an IPv4 socket
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main(argv):
    port, directory = int(argv[0]), argv[1]
    host = "::" if DualStackServer.address_family == socket.AF_INET6 else "0.0.0.0"
    with DualStackServer((host, port), partial(Handler, directory=directory)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1:])
