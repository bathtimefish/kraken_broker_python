"""TLS and tokens on the gRPC server, where the collector sends.

Both are optional: with nothing set the broker takes plaintext from anyone who
can reach it, as before.

    KRAKENB_GRPC_TLS_CERT_PATH, KRAKENB_GRPC_TLS_KEY_PATH
        PEM certificate (chain) and key. Both turn TLS on.
    KRAKENB_GRPC_TOKEN_SHA256
        SHA-256 of each token that may send, 64 hex digits, comma-separated.

The collector shows its token as ``authorization: Bearer <token>``
(kraken_collector's ``KRKNC_BROKER_TOKEN``). Tokens are not taken in plaintext
from other hosts: that setting is refused at startup (``ValueError``).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import time
from dataclasses import dataclass, field
from typing import Mapping, Optional

import grpc  # type: ignore
from grpc.aio import ServerInterceptor  # type: ignore

logger = logging.getLogger(__name__)

CERT = "KRAKENB_GRPC_TLS_CERT_PATH"
KEY = "KRAKENB_GRPC_TLS_KEY_PATH"
TOKENS = "KRAKENB_GRPC_TOKEN_SHA256"

REFUSAL = "a valid token is required"


def digest(token: bytes) -> bytes:
    """The SHA-256 of a token, as the setting names it (in hex)."""
    return hashlib.sha256(token).digest()


def _is_loopback(grpc_host: str) -> bool:
    """Whether ``host:port`` (``[::1]:50051``, ``127.0.0.1:50051``) is this host itself."""
    host = grpc_host.strip().rsplit(":", 1)[0].strip("[]")
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _set(config: Mapping[str, Optional[str]], name: str) -> Optional[str]:
    value = (config.get(name) or "").strip()
    return value or None


def _read(name: str, path: str) -> bytes:
    try:
        with open(path, "rb") as file:
            return file.read()
    except OSError as error:
        raise ValueError(f"{name}: cannot read {path!r}: {error}") from None


@dataclass(frozen=True)
class Guard:
    """What the gRPC server asks of a sender, and the certificate it shows."""

    # (PEM key, PEM certificate chain), in the order grpc.ssl_server_credentials takes them
    identity: Optional[tuple[bytes, bytes]] = field(default=None, repr=False)
    # SHA-256 of each token that is let in. Empty: no token is asked for
    tokens: tuple[bytes, ...] = ()

    @staticmethod
    def from_config(config: Mapping[str, Optional[str]], grpc_host: str) -> "Guard":
        """Read the settings for a server that listens on ``grpc_host``.

        Raises ValueError, naming the setting, when they cannot be used.
        """
        cert, key = _set(config, CERT), _set(config, KEY)
        if bool(cert) != bool(key):
            raise ValueError(f"{CERT} and {KEY} go together: set both for TLS, or neither")
        identity = (_read(KEY, key), _read(CERT, cert)) if cert and key else None

        tokens = []
        for text in (_set(config, TOKENS) or "").split(","):
            text = text.strip()
            if not text:
                continue
            if len(text) != 64 or any(c not in "0123456789abcdefABCDEF" for c in text):
                raise ValueError(
                    f"{TOKENS}: each entry is the SHA-256 of a token, 64 hexadecimal digits (not the token itself)"
                )
            tokens.append(bytes.fromhex(text))

        # "," or the like: someone meant to ask for a token. Going on without
        # one would open what they think is shut.
        if not tokens and _set(config, TOKENS):
            raise ValueError(
                f"{TOKENS} is set but holds no entry: write the SHA-256 of each token "
                "(64 hexadecimal digits), or take the setting out"
            )
        if tokens and identity is None and not _is_loopback(grpc_host):
            raise ValueError(
                f"{TOKENS} is set, but gRPC listens on `{grpc_host}` without TLS: tokens would cross the "
                f"network in plaintext. Set {CERT} and {KEY}, or listen on 127.0.0.1"
            )
        return Guard(identity=identity, tokens=tuple(tokens))

    def allows(self, authorization: Optional[str | bytes]) -> bool:
        """Whether a request with this ``authorization`` header may pass."""
        if not self.tokens:
            return True
        if authorization is None:
            return False
        header = authorization.encode() if isinstance(authorization, str) else authorization
        if len(header) <= 7 or header[:7].lower() != b"bearer ":
            return False
        shown = digest(header[7:])
        # every entry is compared, so the time does not tell which one matched
        found = False
        for known in self.tokens:
            found |= hmac.compare_digest(known, shown)
        return found

    def credentials(self) -> Optional[grpc.ServerCredentials]:
        """The server's TLS credentials, or None for plaintext."""
        if self.identity is None:
            return None
        return grpc.ssl_server_credentials([self.identity])

    def add_port(self, server: grpc.aio.Server, grpc_host: str) -> int:
        """Listen on ``grpc_host``: over TLS when there is a certificate."""
        credentials = self.credentials()
        if credentials is None:
            return server.add_insecure_port(grpc_host)
        return server.add_secure_port(grpc_host, credentials)

    def describe(self) -> str:
        return "%s, %s" % (
            "TLS" if self.identity else "plaintext",
            "a token is required" if self.tokens else "no token asked for",
        )


async def _refuse(request, context):  # noqa: ANN001 - grpc's handler signature
    # no word on what was wrong with it
    await context.abort(grpc.StatusCode.UNAUTHENTICATED, REFUSAL)


class TokenInterceptor(ServerInterceptor):
    """Lets a call reach the service only when it shows a token the guard knows."""

    def __init__(self, guard: Guard):
        self.guard = guard
        self._refused = 0
        self._last_report: Optional[float] = None

    async def intercept_service(self, continuation, handler_call_details):
        authorization = None
        for key, value in handler_call_details.invocation_metadata or ():
            if key == "authorization":
                authorization = value
                break
        if self.guard.allows(authorization):
            return await continuation(handler_call_details)
        self._note_refusal()
        return grpc.unary_unary_rpc_method_handler(_refuse)

    def _note_refusal(self) -> None:
        """At most one line a minute, and never the token."""
        self._refused += 1
        now = time.monotonic()
        if self._last_report is None or now - self._last_report >= 60:
            self._last_report = now
            logger.warning("refused %d gRPC request(s) without a valid token", self._refused)
            self._refused = 0
