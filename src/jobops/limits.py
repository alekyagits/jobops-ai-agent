"""How often one computer may knock (JOB-105).

Tries at one account are counted in the database, whoever makes them (``credentials``). This
counts the other way round: one computer that tries many accounts, or many agent keys. It is
kept in memory, because the app is one process and a restart may forget it.

Behind a proxy, the address is the visitor's only if the proxy is trusted (``JOBOPS_PROXY_IPS``).
"""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections import OrderedDict, deque
from datetime import timedelta

from starlette.types import Scope

log = logging.getLogger(__name__)

#: Forms of the sign-in and sign-up pages, and ways to Google, from one computer
SIGN_IN_TRIES, SIGN_IN_WITHIN = 60, timedelta(minutes=15)
#: Calls with a wrong agent key or none
KEY_TRIES, KEY_WITHIN = 30, timedelta(minutes=1)
#: So that an attack from many addresses cannot fill the memory
MOST_CLIENTS = 10_000


def client_of(scope: Scope) -> str:
    """The computer a request comes from. An IPv6 user has a whole /64 network of addresses."""
    host = (scope.get("client") or ("unknown", 0))[0]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return host


class Limiter:
    """At most ``limit`` tries of a client ``within`` some time."""

    def __init__(self, limit: int, within: timedelta, most_clients: int = MOST_CLIENTS) -> None:
        self.limit = limit
        self.within = within.total_seconds()
        self.most_clients = most_clients
        self._tries: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _recent(self, client: str, now: float) -> deque[float]:
        tries = self._tries.get(client) or deque[float]()
        while tries and tries[0] <= now - self.within:
            tries.popleft()
        return tries

    def is_over(self, client: str, now: float) -> bool:
        with self._lock:
            return len(self._recent(client, now)) >= self.limit

    def count(self, client: str, now: float) -> bool:
        """Count a try. False when it is one too many; those are not counted, so that a client
        that keeps trying gets in again once its first tries are old."""
        with self._lock:
            tries = self._recent(client, now)
            if len(tries) >= self.limit:
                return False
            tries.append(now)
            self._tries[client] = tries
            self._tries.move_to_end(client)
            while len(self._tries) > self.most_clients:
                self._tries.popitem(last=False)
            return True
