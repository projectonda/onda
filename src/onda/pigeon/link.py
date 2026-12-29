"""The network of the Piccione: a libp2p host of its own, with one protocol.

Separate from the v0.1/v0.2 transports, which stay as they are configured (off
in the installer and in the .deb). Those tell their name to whoever connects;
here a node that is not paired gets nothing: its key is known from the encrypted
channel, before a single byte is read, and the stream is closed.
"""

from __future__ import annotations

import contextlib
import errno
from collections.abc import Awaitable, Callable, Iterator, Sequence

import multiaddr
import trio
from libp2p import new_host
from libp2p.abc import IHost, INetStream
from libp2p.crypto.ed25519 import Ed25519PublicKey
from libp2p.custom_types import TProtocol
from libp2p.exceptions import MultiError
from libp2p.network.stream.exceptions import StreamEOF
from libp2p.peer.id import ID as PeerID
from libp2p.peer.peerinfo import PeerInfo

from ..identity import Identity, decode_did_key, encode_did_key
from ..log import get_logger
from ..transport import _libp2p_keypair_from_identity
from .messages import Message, split_addr

log = get_logger(__name__)

PROTOCOL = TProtocol("/onda/pigeon/1")
MAX_LINE = 64 * 1024  # the longest question, with every character escaped, fits
DIAL_S = 8.0
STREAM_S = 2.0  # on a connection already open: longer means that it is dead
EXCHANGE_S = 15.0
MAX_CALLERS = 16  # at the same time; the others are turned away


class Unreachable(Exception):
    """The other node is off, or on another network. To be tried again.

    Its text says at which step and why, for the log: see `why`.
    """

    @property
    def no_way(self) -> bool:
        """The system itself said that there is no way to get there."""

        return "EHOSTUNREACH" in str(self)


def why(exc: BaseException) -> str:
    """The first causes, such as `ConnectionRefusedError ECONNREFUSED`.

    trio and libp2p wrap the error of the system several times, and their texts
    ("all attempts failed") are the same for a closed port and for a network
    that macOS or a firewall denies. Only types and error codes: a text could
    hold something that does not belong in a log.
    """

    found: list[str] = []
    todo, seen = [exc], set[int]()
    while todo:
        e = todo.pop(0)
        if id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, trio.TooSlowError):  # below it, only how trio stops a task
            found.append("TooSlowError")
            continue
        inner: list[BaseException] = []
        if isinstance(e, BaseExceptionGroup):
            inner.extend(e.exceptions)
        elif isinstance(e, MultiError):  # the group of libp2p
            inner.extend(e.errors)
        before = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
        if before is not None:
            inner.append(before)
        if inner:
            todo.extend(inner)
            continue
        code = e.errno if isinstance(e, OSError) else None
        name = type(e).__name__
        found.append(name if code is None else f"{name} {errno.errorcode.get(code, code)}")
    return ", ".join(dict.fromkeys(found))


@contextlib.contextmanager
def _step(name: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        raise Unreachable(f"{name}: {why(exc)}") from exc


def peer_id_of(did: str) -> PeerID:
    return PeerID.from_pubkey(Ed25519PublicKey.from_bytes(decode_did_key(did)))


def did_of(peer_id: PeerID) -> str | None:
    key = peer_id.extract_public_key()
    return None if key is None else encode_did_key(key.to_bytes())


async def _read_line(stream: INetStream) -> bytes:
    """Up to the end of the line; b"" if the other side closed without a word."""

    buf = bytearray()
    while b"\n" not in buf:
        try:
            chunk = await stream.read(4096)
        except StreamEOF:
            return b""
        if not chunk:
            return b""
        buf.extend(chunk)
        if len(buf) > MAX_LINE:
            raise ValueError("line too long")
    return bytes(buf.partition(b"\n")[0])


class Link:
    def __init__(
        self,
        identity: Identity,
        *,
        host: str,
        port: int,
        admits: Callable[[str], Awaitable[bool]],
        on_message: Callable[[Message], Awaitable[Message | None]],
    ) -> None:
        self.identity = identity
        self.host = host
        self.port = port
        self._admits = admits
        self._on_message = on_message
        self._callers = trio.CapacityLimiter(MAX_CALLERS)
        self._libp2p: IHost | None = None

    @property
    def running(self) -> bool:
        return self._libp2p is not None

    async def serve(self, started: Callable[[], None]) -> None:
        libp2p = new_host(key_pair=_libp2p_keypair_from_identity(self.identity))
        listen = multiaddr.Multiaddr(f"/ip4/{self.host}/tcp/{self.port}")
        async with libp2p.run(listen_addrs=[listen]):
            if not libp2p.get_transport_addrs():  # libp2p says it only in a debug log
                raise OSError(f"cannot listen on {self.host}:{self.port}: is the port in use?")
            libp2p.set_stream_handler(PROTOCOL, self._handle)
            self._libp2p = libp2p
            try:
                started()
                await trio.sleep_forever()
            finally:
                self._libp2p = None

    # ---- Receiving -------------------------------------------------------------------

    async def _handle(self, stream: INetStream) -> None:
        try:
            self._callers.acquire_on_behalf_of_nowait(stream)
        except trio.WouldBlock:
            await self._drop_line(stream)
            return
        try:
            with trio.fail_after(EXCHANGE_S):
                await self._answer(stream)
                await stream.close()
        except Exception as exc:
            # A reset, not a close: it tells a paired node to try again later.
            log.info("pigeon.inbound_failed", err=type(exc).__name__)
            await self._drop_line(stream)
        finally:
            self._callers.release_on_behalf_of(stream)

    async def _answer(self, stream: INetStream) -> None:
        did = did_of(stream.muxed_conn.peer_id)
        if did is None or not await self._admits(did):
            return  # closed as after any message: a stranger learns nothing
        line = await _read_line(stream)
        try:
            message = Message.from_line(line)
        except ValueError:
            log.info("pigeon.bad_message", from_did=did)
            return
        if message.sender != did or message.recipient != self.identity.did or not message.verify():
            log.warning("pigeon.bad_signature", from_did=did)
            return
        reply = await self._on_message(message)
        if reply is not None:
            await stream.write(reply.to_line())

    @staticmethod
    async def _drop_line(stream: INetStream) -> None:
        with contextlib.suppress(Exception):
            await stream.reset()

    # ---- Sending ---------------------------------------------------------------------

    async def exchange(self, did: str, addrs: Sequence[str], message: Message) -> Message | None:
        """Send, and wait for the other side to reply or close.

        None: it closed without a word, which is what every node does, whatever
        it thinks of the message. `Unreachable`: it did not get there.
        """

        if self._libp2p is None:
            raise Unreachable("the link is not running")
        try:
            return await self._exchange(self._libp2p, did, addrs, message)
        except Exception as exc:
            first = str(exc)
            # The connection kept from last time can be a dead one: a new one, once.
            with contextlib.suppress(Exception):
                await self._libp2p.disconnect(peer_id_of(did))
        try:
            return await self._exchange(self._libp2p, did, addrs, message)
        except Exception as exc:
            again = str(exc)
            text = first if first == again else f"{first}; again: {again}"
            raise Unreachable(text) from exc

    async def _exchange(
        self, libp2p: IHost, did: str, addrs: Sequence[str], message: Message
    ) -> Message | None:
        with _step("prepare"):
            peer_id = peer_id_of(did)
            where = [multiaddr.Multiaddr("/ip4/{}/tcp/{}".format(*split_addr(a))) for a in addrs]
            # Only where it is now: libp2p would also try, first, where it was.
            libp2p.get_peerstore().clear_addrs(peer_id)
        with _step("connect"), trio.fail_after(DIAL_S):
            await libp2p.connect(PeerInfo(peer_id, where))
        with _step("open"), trio.fail_after(STREAM_S):
            stream = await libp2p.new_stream(peer_id, [PROTOCOL])
        try:
            with _step("exchange"), trio.fail_after(EXCHANGE_S):
                await stream.write(message.to_line())
                line = await _read_line(stream)
        finally:
            with trio.CancelScope(shield=True), contextlib.suppress(Exception):
                await stream.close()
        if not line:
            return None
        with _step("reply"):
            reply = Message.from_line(line)
            if reply.sender != did or reply.recipient != self.identity.did or not reply.verify():
                raise ValueError("bad reply")
        return reply
