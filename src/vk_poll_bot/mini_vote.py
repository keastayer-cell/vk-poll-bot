"""Local vote channel, restricted to the authenticated Mini App service."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import struct
from pathlib import Path

from .tournament import APP_ID


def vote_key(poll_id: str) -> str:
    return base64.urlsafe_b64encode(bytes.fromhex(poll_id)).decode().rstrip("=")


def vote_url(poll: dict) -> str:
    return f"https://vk.ru/app{APP_ID}#vote={vote_key(poll['poll_id'])}"


def verify_cup_process(sock) -> None:
    # Resolve the service's DynamicUser for every request, including after a restart.
    import pwd

    size = struct.calcsize("3i")
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    if uid <= 0 or uid != pwd.getpwnam("vk-cup-test").pw_uid:
        raise PermissionError


async def start_vote_server(service, directory: Path):
    # Only the bot can create files here. Group access alone cannot submit a vote.
    path = directory / "vote.sock"

    async def handle(reader, writer):
        try:
            verify_cup_process(writer.get_extra_info("socket"))
            request = json.loads(await asyncio.wait_for(reader.readline(), 3))
            result = await service.mini_vote(**request)
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except Exception as error:
            service.logger.warning("Ошибка голосования Mini App: %s", type(error).__name__)
        finally:
            writer.close()

    server = await asyncio.start_unix_server(handle, str(path), limit=1024, start_serving=False)
    try:
        path.chmod(0o660)
        await server.start_serving()
    except Exception:
        server.close()
        raise
    return server
