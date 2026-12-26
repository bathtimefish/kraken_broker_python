"""Tests of the optional TLS and tokens on the gRPC server (lib/grpc_guard.py).

Run from src/:  python -m unittest test_grpc_guard -v
Needs the `openssl` command for the TLS test (it is skipped without it).
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import grpc  # type: ignore

from lib import kraken_pb2
from lib import kraken_pb2_grpc
from lib.grpc_guard import CERT, KEY, REFUSAL, TOKENS, Guard, TokenInterceptor


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Settings(unittest.TestCase):
    def test_nothing_set_asks_for_nothing(self):
        guard = Guard.from_config({}, "[::]:50051")
        self.assertIsNone(guard.identity)
        self.assertEqual(guard.tokens, ())
        self.assertTrue(guard.allows(None))
        self.assertEqual(guard.describe(), "plaintext, no token asked for")

    def test_a_guard_lets_in_the_tokens_it_knows_and_no_others(self):
        both = f"{sha('old')}, {sha('new').upper()}"
        guard = Guard.from_config({TOKENS: both}, "127.0.0.1:50051")
        self.assertTrue(guard.allows("Bearer old"))
        self.assertTrue(guard.allows(b"bearer new"))
        for wrong in ["Bearer other", "Bearer ", "old", "Basic old", None]:
            self.assertFalse(guard.allows(wrong), wrong)

    def test_settings_that_cannot_be_used_are_refused(self):
        with self.assertRaisesRegex(ValueError, "plaintext"):
            Guard.from_config({TOKENS: sha("t")}, "[::]:50051")
        with self.assertRaisesRegex(ValueError, "plaintext"):
            Guard.from_config({TOKENS: sha("t")}, "192.168.1.20:50051")
        for here in ["127.0.0.1:50051", "[::1]:50051", "localhost:50051"]:
            Guard.from_config({TOKENS: sha("t")}, here)
        # set, but with no entry in it: not the same as not set
        with self.assertRaisesRegex(ValueError, "holds no entry"):
            Guard.from_config({TOKENS: " , "}, "127.0.0.1:50051")
        with self.assertRaisesRegex(ValueError, "64 hexadecimal digits"):
            Guard.from_config({TOKENS: "the-token-itself"}, "127.0.0.1:50051")
        with self.assertRaisesRegex(ValueError, "go together"):
            Guard.from_config({CERT: "/tmp/cert.pem"}, "[::]:50051")
        with self.assertRaisesRegex(ValueError, "cannot read"):
            Guard.from_config({CERT: "/nonexistent/c.pem", KEY: "/nonexistent/k.pem"}, "[::]:50051")

    def test_the_key_is_not_in_the_text_of_a_guard(self):
        guard = Guard(identity=(b"s3cret-key", b"cert"))
        self.assertNotIn("s3cret", repr(guard))


class Echo(kraken_pb2_grpc.KrakenServiceServicer):
    def __init__(self):
        self.received = 0

    async def ProcessKrakenRequest(self, request, context):
        self.received += 1
        return kraken_pb2.KrakenResponse(
            collector_name=request.collector_name,
            content_type=request.content_type,
            metadata=request.metadata,
            payload=request.payload,
        )


REQUEST = kraken_pb2.KrakenRequest(
    collector_name="webhook", content_type="text/plain", metadata="{}", payload=b"x"
)


async def start(guard: Guard):
    echo = Echo()
    server = grpc.aio.server(interceptors=[TokenInterceptor(guard)])
    kraken_pb2_grpc.add_KrakenServiceServicer_to_server(echo, server)
    port = guard.add_port(server, "127.0.0.1:0")
    await server.start()
    return server, echo, port


def bearer(token):
    return (("authorization", f"Bearer {token}"),) if token else None


class Server(unittest.IsolatedAsyncioTestCase):
    async def test_a_token_is_asked_for_also_without_tls(self):
        guard = Guard.from_config({TOKENS: f"{sha('old')},{sha('new')}"}, "127.0.0.1:0")
        server, echo, port = await start(guard)
        try:
            async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
                stub = kraken_pb2_grpc.KrakenServiceStub(channel)
                for token in ["old", "new"]:
                    answer = await stub.ProcessKrakenRequest(REQUEST, metadata=bearer(token))
                    self.assertEqual(answer.payload, b"x")
                for wrong in ["other", None]:
                    with self.assertRaises(grpc.aio.AioRpcError) as refused:
                        await stub.ProcessKrakenRequest(REQUEST, metadata=bearer(wrong))
                    self.assertEqual(refused.exception.code(), grpc.StatusCode.UNAUTHENTICATED)
                    self.assertEqual(refused.exception.details(), REFUSAL)
            self.assertEqual(echo.received, 2, "what was refused reached no broker")
        finally:
            await server.stop(None)

    @unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
    async def test_over_tls_only_a_sender_with_a_known_token_is_served(self):
        with tempfile.TemporaryDirectory() as directory:
            cert, key = Path(directory, "cert.pem"), Path(directory, "key.pem")
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-days", "2", "-keyout", str(key), "-out", str(cert),
                    "-subj", "/CN=kraken-broker", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-addext", "basicConstraints=critical,CA:FALSE",
                ],
                check=True,
                capture_output=True,
            )
            guard = Guard.from_config(
                {CERT: str(cert), KEY: str(key), TOKENS: sha("t0ken")}, "[::]:50051"
            )
            self.assertEqual(guard.describe(), "TLS, a token is required")
            server, echo, port = await start(guard)
            try:
                trusted = grpc.ssl_channel_credentials(root_certificates=cert.read_bytes())
                async with grpc.aio.secure_channel(f"127.0.0.1:{port}", trusted) as channel:
                    stub = kraken_pb2_grpc.KrakenServiceStub(channel)
                    answer = await stub.ProcessKrakenRequest(REQUEST, metadata=bearer("t0ken"))
                    self.assertEqual(answer.payload, b"x")
                    with self.assertRaises(grpc.aio.AioRpcError) as refused:
                        await stub.ProcessKrakenRequest(REQUEST)
                    self.assertEqual(refused.exception.code(), grpc.StatusCode.UNAUTHENTICATED)

                # a plaintext sender gets no answer from a TLS broker
                async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
                    stub = kraken_pb2_grpc.KrakenServiceStub(channel)
                    with self.assertRaises(grpc.aio.AioRpcError) as failed:
                        await stub.ProcessKrakenRequest(REQUEST, metadata=bearer("t0ken"), timeout=5)
                    self.assertNotEqual(failed.exception.code(), grpc.StatusCode.OK)
                self.assertEqual(echo.received, 1)
            finally:
                await server.stop(None)


if __name__ == "__main__":
    unittest.main()
