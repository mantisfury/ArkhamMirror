"""Byte relay for the Docker loopback listener. No URL or header processing."""

import asyncio
from contextlib import suppress

PORT = 8100
MAX_CONNECTIONS = 128
CONNECT_TIMEOUT = 5
IDLE_TIMEOUT = 300
CHUNK = 64 * 1024


async def copy(reader, writer, activity):
    while data := await reader.read(CHUNK):
        activity.set()
        writer.write(data)
        await writer.drain()
    writer.write_eof()


async def idle_timer(activity):
    while True:
        activity.clear()
        await asyncio.wait_for(activity.wait(), IDLE_TIMEOUT)


async def relay(incoming, outgoing, slots):
    if slots.locked():
        outgoing.close()
        return
    async with slots:
        upstream = None
        tasks = []
        try:
            response, upstream = await asyncio.wait_for(
                asyncio.open_connection("app", PORT), CONNECT_TIMEOUT
            )
            activity = asyncio.Event()
            tasks = [
                asyncio.create_task(copy(incoming, upstream, activity)),
                asyncio.create_task(copy(response, outgoing, activity)),
                asyncio.create_task(idle_timer(activity)),
            ]
            # A closed client must not leave a streaming response running.
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for writer in (outgoing, upstream):
                if writer is not None:
                    writer.close()
                    with suppress(OSError, asyncio.TimeoutError):
                        await asyncio.wait_for(writer.wait_closed(), 3)


async def main():
    slots = asyncio.Semaphore(MAX_CONNECTIONS)
    server = await asyncio.start_server(
        lambda reader, writer: relay(reader, writer, slots),
        host="0.0.0.0", port=PORT,
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
