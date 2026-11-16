"""Asynchronous driver for the OpenThread CLI (ot-cli-ftd / ot-cli-mtd).

The CLI is a line-oriented console: a command prints zero or more lines and
ends with ``Done`` or ``Error <n>: <msg>``. Some lines are printed
asynchronously (CoAP requests/responses, joiner result...). Those are routed
to an event queue instead of being mixed with command output.
"""

import asyncio
import logging
import re

log = logging.getLogger("otcli")

ASYNC_PATTERNS = (
    "coap request from",
    "coap response from",
    "coap receive response error",
    "coap response sent",
    "coap send response error",
    "Join success",
    "Join failed",
    "Commissioner:",
    "Joiner ",
    "Subscribing client",
    "Received ACK",
)


class OtError(Exception):
    pass


class OtCli:
    def __init__(self, binary: str, node_id: int, radio_if: str):
        self.binary = binary
        self.node_id = node_id
        self.radio_if = radio_if
        self.proc = None
        self.events: asyncio.Queue[str] = asyncio.Queue()
        self._lock = asyncio.Lock()
        self._pending: asyncio.Future | None = None
        self._pending_cmd = ""
        self._buffer: list[str] = []

    async def start(self):
        args = [self.binary, "-L", self.radio_if, str(self.node_id)]
        log.info("starting %s", " ".join(args))
        self.proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        asyncio.create_task(self._reader())

    async def _reader(self):
        assert self.proc and self.proc.stdout
        while True:
            raw = await self.proc.stdout.readline()
            if not raw:
                log.error("ot-cli exited (code %s)", await self.proc.wait())
                # Let Docker restart the container: the node is dead.
                raise SystemExit(1)
            line = raw.decode(errors="replace").replace("\r", "").strip()
            while line.startswith(">"):
                line = line[1:].strip()
            if not line:
                continue
            if any(line.startswith(p) for p in ASYNC_PATTERNS):
                log.debug("event: %s", line)
                await self.events.put(line)
                continue
            fut = self._pending
            if fut is None or fut.done():
                log.debug("unsolicited: %s", line)
                continue
            if line == self._pending_cmd:  # console echo
                continue
            if line == "Done":
                fut.set_result(self._buffer)
            elif re.match(r"^Error \d+:", line):
                fut.set_exception(OtError(f"{self._pending_cmd!r} -> {line}"))
            else:
                self._buffer.append(line)

    async def cmd(self, command: str, timeout: float = 10.0) -> list[str]:
        """Run one CLI command and return its output lines (without 'Done')."""
        async with self._lock:
            loop = asyncio.get_running_loop()
            self._pending = loop.create_future()
            self._pending_cmd = command
            self._buffer = []
            assert self.proc and self.proc.stdin
            self.proc.stdin.write((command + "\n").encode())
            await self.proc.stdin.drain()
            try:
                return await asyncio.wait_for(self._pending, timeout)
            finally:
                self._pending = None

    async def try_cmd(self, command: str, timeout: float = 10.0) -> list[str] | None:
        try:
            return await self.cmd(command, timeout)
        except (OtError, asyncio.TimeoutError) as exc:
            log.warning("%s", exc or f"{command!r} timed out")
            return None

    async def value(self, command: str) -> str:
        out = await self.cmd(command)
        return out[0] if out else ""
