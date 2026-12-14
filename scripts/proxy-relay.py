#!/usr/bin/env python3
"""Bounded TCP relay from a dedicated Docker bridge to a loopback HTTP proxy.

This process runs in host network namespace but listens ONLY on the dedicated
bridge gateway address, not on loopback/public interfaces. It forwards opaque
TCP streams to a locally managed HTTP(S)/CONNECT proxy; credentials are not
stored here. Intended for Docker Compose when the VPN proxy listens on host
loopback and the collector lives in an isolated internal bridge network.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import os
import signal
from urllib.parse import urlsplit

LOG = logging.getLogger("agents_tiktok_proxy_relay")
MAX_CONNECTIONS = 64
IDLE_TIMEOUT_SECONDS = 300


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy one direction and propagate EOF as a TCP half-close.

    HTTP CONNECT tunnels commonly half-close one direction before the other.
    Closing the opposite direction at the first EOF aborts TLS navigation in
    Chromium even though simple one-shot urllib requests may appear to work.
    """
    try:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(64 * 1024), timeout=IDLE_TIMEOUT_SECONDS)
            except TimeoutError:
                break
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
                await writer.drain()
            else:
                writer.close()
        except (ConnectionError, OSError):
            writer.close()



async def relay(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    *,
    upstream_host: str,
    upstream_port: int,
    allowed_clients: ipaddress.IPv4Network | ipaddress.IPv6Network,
    slots: asyncio.Semaphore,
) -> None:
    peer = client_writer.get_extra_info("peername")
    peer_address = ipaddress.ip_address(peer[0]) if peer else None
    if peer_address is None or peer_address not in allowed_clients or slots.locked():
        client_writer.close()
        try:
            await client_writer.wait_closed()
        except OSError:
            pass
        return
    async with slots:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(upstream_host, upstream_port), timeout=5
            )
            down = asyncio.create_task(pipe(client_reader, upstream_writer))
            up = asyncio.create_task(pipe(upstream_reader, client_writer))
            await asyncio.gather(down, up, return_exceptions=True)
        except (TimeoutError, ConnectionError, OSError) as exc:
            LOG.info("upstream failure for %s: %s", peer, type(exc).__name__)
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                try:
                    await upstream_writer.wait_closed()
                except OSError:
                    pass
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except OSError:
                pass


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", required=True, help="bridge gateway IP:port (never 0.0.0.0)")
    parser.add_argument("--upstream", default="127.0.0.1:10808", help="host loopback proxy host:port")
    parser.add_argument(
        "--allow-subnet",
        required=True,
        help="only accept clients from this private bridge subnet",
    )
    args = parser.parse_args()

    listen = urlsplit("tcp://" + args.listen)
    upstream = urlsplit("tcp://" + args.upstream)
    if listen.hostname is None or listen.port is None or upstream.hostname is None or upstream.port is None:
        parser.error("listen and upstream must be IPv4/IPv6 address:port pairs")
    try:
        listen_ip = ipaddress.ip_address(listen.hostname)
        upstream_ip = ipaddress.ip_address(upstream.hostname)
    except ValueError:
        parser.error("listen and upstream hosts must be IP addresses")
    if not listen_ip.is_private or listen_ip.is_loopback or listen_ip.is_unspecified:
        parser.error("listen address must be a private, non-loopback, non-wildcard bridge gateway IP")
    if not upstream_ip.is_loopback:
        parser.error("upstream must be a loopback proxy; direct external relay is forbidden")
    if listen.port < 1024 or upstream.port < 1:
        parser.error("listen port must be unprivileged and upstream port valid")

    try:
        allowed_clients = ipaddress.ip_network(args.allow_subnet, strict=True)
    except ValueError:
        parser.error("allow-subnet must be a strict IPv4/IPv6 CIDR network")
    if not allowed_clients.is_private or listen_ip not in allowed_clients:
        parser.error("allow-subnet must be private and contain the listen gateway address")

    slots = asyncio.Semaphore(MAX_CONNECTIONS)
    server = await asyncio.start_server(
        lambda r, w: relay(
            r,
            w,
            upstream_host=str(upstream_ip),
            upstream_port=upstream.port,
            allowed_clients=allowed_clients,
            slots=slots,
        ),
        host=str(listen_ip),
        port=listen.port,
        limit=128 * 1024,
        start_serving=True,
    )
    LOG.info(
        "listening on %s:%d -> loopback proxy %s:%d (max %d connections)",
        listen_ip,
        listen.port,
        upstream_ip,
        upstream.port,
        MAX_CONNECTIONS,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    asyncio.run(main())
