"""
Lets the iPad and Mac app find this PC by itself: while other PCs can connect
(see app/network.py), the Shift Tracker is announced on the network as a
Bonjour (mDNS) service, ``_shifttracker._tcp``. Typing the PC's address in the
app always works too, so when this fails it only says so in the console.

What's announced is public on the network: this PC's name, its private
addresses, the port, and the start of its certificate's fingerprint, so the
app can tell a certificate it knows from a new one. It proves nothing: the
app still has the person compare the whole fingerprint (docs/apple-api).
"""

from __future__ import annotations

import asyncio
from typing import NamedTuple, Optional

from . import network, tls

SERVICE = "_shifttracker._tcp.local."
API_VERSION = "1"
# How often to check whether this PC's addresses changed, and to try again
# after a failure.
CHECK_SECONDS = 60.0
# The most bytes a service's own name can be.
_NAME_BYTES = 63


class Notice(NamedTuple):
    """What's announced."""
    name: str               # the service's own name, as the app lists it
    host: Optional[str]     # "main-pc.local.", or None: only the addresses
    port: int
    ips: tuple[str, ...]
    ca: str                 # the first 16 hex digits of the CA's SHA-256


def notice(port: int) -> Optional[Notice]:
    """What to announce now; None without a certificate or an address on a
    private network."""
    ca, ips = tls.ca_cert(), tuple(tls.wanted_ips())
    if ca is None or not ips:
        return None
    name = f"Shift Tracker on {network.hostname()}".encode()[:_NAME_BYTES].decode(errors="ignore")
    host = network.hostname().lower() + ".local"
    # Only a name the certificate can carry: after this PC is renamed it
    # can't carry the new one, and the app has to go by address.
    return Notice(name=name, host=host + "." if tls._permits(ca, host) else None, port=port,
                  ips=ips, ca=tls.sha256_fingerprint(ca).replace(" ", "")[:16])


async def _announce(what: Notice):
    """Put a notice on the network. Returns what takes it off again."""
    # Imported here so that nothing about it can keep the app from starting.
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

    bonjour = AsyncZeroconf(interfaces=list(what.ips), ip_version=IPVersion.V4Only)
    try:
        # Without a host, zeroconf puts the addresses under the service's name.
        await (await bonjour.async_register_service(AsyncServiceInfo(
            SERVICE, f"{what.name}.{SERVICE}", port=what.port, server=what.host,
            parsed_addresses=list(what.ips), properties={"api": API_VERSION, "ca": what.ca})))
    except BaseException:
        await bonjour.async_close()
        raise
    return bonjour


async def run(port: int) -> None:
    """Announce the Shift Tracker until cancelled, and again whenever this
    PC's addresses change (another Wi-Fi network, or none yet at start-up).
    Nothing that goes wrong stops it or the app; the console says what did."""
    shown, bonjour, said = None, None, None
    try:
        while True:
            try:
                # In a thread: looking up this PC's addresses can take a while.
                wanted = await asyncio.to_thread(notice, port)
                if wanted != shown:
                    if bonjour is not None:
                        old, bonjour, shown = bonjour, None, None
                        await old.async_close()
                    if wanted is not None:
                        bonjour, shown = await _announce(wanted), wanted
                said = None
            except Exception as exc:
                problem = str(exc) or type(exc).__name__
                if problem != said:         # once, not every minute
                    said = problem
                    print(f"The iPad and Mac app can't find this PC by itself ({problem}). "
                          "Typing this PC's address in the app still works.")
            await asyncio.sleep(CHECK_SECONDS)
    finally:
        if bonjour is not None:
            await bonjour.async_close()     # says goodbye first
