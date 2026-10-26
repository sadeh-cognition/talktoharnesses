"""Byte pipes shared by the gateway's bridges and the host-side relays.

Kept free of mitmproxy and Django: the gateway image and the proxy both import it.
"""

from __future__ import annotations

import asyncio
import contextlib

_CHUNK = 65536


async def splice(
    left: tuple[asyncio.StreamReader, asyncio.StreamWriter],
    right: tuple[asyncio.StreamReader, asyncio.StreamWriter],
) -> None:
    """Copy bytes both ways between two connections until both directions end.

    An end of stream on one side is passed on as a half-close, so protocols
    that shut down their sending side first still get their reply. A failed
    read or write tears down both connections.
    """
    writers = (left[1], right[1])

    async def pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        try:
            while chunk := await source.read(_CHUNK):
                target.write(chunk)
                await target.drain()
            if target.can_write_eof():
                target.write_eof()
            else:
                target.close()
        except (OSError, RuntimeError):
            # A reset, or a write after the other side closed: closing both
            # transports ends the opposite pipe's read too.
            for writer in writers:
                writer.close()

    try:
        await asyncio.gather(pipe(left[0], right[1]), pipe(right[0], left[1]))
    finally:
        for writer in writers:
            writer.close()
        for writer in writers:
            with contextlib.suppress(OSError, RuntimeError):
                await writer.wait_closed()
