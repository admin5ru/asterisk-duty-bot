"""Minimal Asterisk Manager Interface client.

One short connection per batch of actions (login, actions, logoff): the bot
talks to AMI a few times a day, so no long-lived connection or reconnect logic.
Only the AstDB actions are used: DBGet, DBPut, DBDel.
"""
from __future__ import annotations

import asyncio
import itertools


class AMIError(RuntimeError):
    pass


class AMI:
    def __init__(self, host: str, port: int, username: str, secret: str, timeout: float = 10.0):
        self.host, self.port = host, port
        self.username, self.secret = username, secret
        self.timeout = timeout

    def session(self) -> "Session":
        return Session(self)


class Session:
    def __init__(self, ami: AMI):
        self.ami = ami
        self._ids = itertools.count(1)

    async def __aenter__(self) -> "Session":
        a = self.ami
        self.reader, self.writer = await asyncio.wait_for(asyncio.open_connection(a.host, a.port), a.timeout)
        await asyncio.wait_for(self.reader.readline(), a.timeout)  # banner: "Asterisk Call Manager/x.y.z"
        await self._action("Login", Username=a.username, Secret=a.secret, Events="off")
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self._action("Logoff")
        except Exception:
            pass
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass

    # --- protocol ---------------------------------------------------------

    async def _send(self, action: str, **fields: str) -> str:
        aid = str(next(self._ids))
        lines = [f"Action: {action}", f"ActionID: {aid}"] + [f"{k}: {v}" for k, v in fields.items()]
        if any("\r" in line or "\n" in line for line in lines):
            raise AMIError("line break in an AMI field")
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await self.writer.drain()
        return aid

    async def _block(self) -> dict[str, str]:
        block: dict[str, str] = {}
        while True:
            raw = await asyncio.wait_for(self.reader.readline(), self.ami.timeout)
            if not raw:
                raise AMIError("AMI closed the connection")
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if block:
                    return block
                continue
            key, _, value = line.partition(":")
            block[key.strip().lower()] = value.strip()

    async def _response(self, aid: str) -> dict[str, str]:
        while True:
            block = await self._block()
            if block.get("actionid") == aid and "response" in block:
                return block

    async def _action(self, action: str, **fields: str) -> dict[str, str]:
        block = await self._response(await self._send(action, **fields))
        if block["response"].lower() not in ("success", "goodbye"):
            raise AMIError(f"{action}: {block.get('message', block['response'])}")
        return block

    # --- AstDB ------------------------------------------------------------

    async def get(self, family: str, key: str) -> str | None:
        aid = await self._send("DBGet", Family=family, Key=key)
        block = await self._response(aid)
        if block["response"].lower() != "success":
            if "not found" in block.get("message", "").lower():
                return None
            raise AMIError(f"DBGet {family}/{key}: {block.get('message')}")
        while True:
            event = await self._block()
            if event.get("actionid") == aid and event.get("event", "").lower() == "dbgetresponse":
                return event.get("val", "")

    async def put(self, family: str, key: str, value: str) -> None:
        await self._action("DBPut", Family=family, Key=key, Val=value)

    async def queue_pause(self, queue: str, interface: str, paused: bool, reason: str) -> bool:
        """Pause/unpause a member in one queue. False if it is not a member there."""
        block = await self._response(await self._send(
            "QueuePause", Queue=queue, Interface=interface, Paused="true" if paused else "false", Reason=reason))
        if block["response"].lower() == "success":
            return True
        if "not found" in block.get("message", "").lower():
            return False
        raise AMIError(f"QueuePause {queue} {interface}: {block.get('message')}")

    async def delete(self, family: str, key: str) -> None:
        """Delete a key; a key that does not exist is not an error.

        Asterisk 22 answers DBDel of a missing key with
        "Database entry could not be deleted".
        """
        block = await self._response(await self._send("DBDel", Family=family, Key=key))
        message = block.get("message", "").lower()
        if block["response"].lower() != "success" and "not found" not in message \
                and "could not be deleted" not in message:
            raise AMIError(f"DBDel {family}/{key}: {block.get('message')}")
