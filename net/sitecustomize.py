# IPv4 before IPv6 in every lookup. Where IPv6 resolves but does not route (phone hotspot, 2026-12-07),
# Python tries each IPv6 address for the whole connect timeout first: 10 s per new LLM or Zep connection.
# sb-pilot.py puts this folder on PYTHONPATH, so the backend and its sim processes load it.
import socket

_gai = socket.getaddrinfo


def _v4_first(*a, **k):
    return sorted(_gai(*a, **k), key=lambda i: i[0] != socket.AF_INET)


socket.getaddrinfo = _v4_first
