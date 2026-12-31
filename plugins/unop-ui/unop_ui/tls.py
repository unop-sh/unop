"""Native TLS and mTLS for the HTTP servers of unop. It is off without --tls-cert."""

import argparse
import ssl
from pathlib import Path
from typing import Any


class TlsError(Exception):
    """A TLS file is absent, not safe, or not valid."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tls-cert", type=Path, metavar="FILE", help="certificate chain in PEM form. The server then speaks HTTPS only")
    parser.add_argument("--tls-key", type=Path, metavar="FILE", help="private key of the certificate")
    parser.add_argument("--tls-client-ca", type=Path, metavar="FILE", help="also ask each client for a certificate of this CA (mTLS)")


def context(cert: Path | None, key: Path | None, client_ca: Path | None) -> ssl.SSLContext | None:
    """The TLS settings of a server. None: no TLS."""
    if cert is None and key is None and client_ca is None:
        return None
    if cert is None or key is None:
        raise TlsError("--tls-cert and --tls-key are necessary together, also for --tls-client-ca")
    try:
        if key.stat().st_mode & 0o077:
            raise TlsError(f"other users can read {key}. Use chmod 600")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(cert, key, password=lambda: "")  # a key with a password must not wait for a terminal
        if client_ca:
            tls.load_verify_locations(client_ca)
            tls.verify_mode = ssl.CERT_REQUIRED
    except (OSError, ValueError) as error:
        raise TlsError(f"the TLS files are not valid: {error}") from error
    return tls


def client(ca: str, cert: str, key: str) -> ssl.SSLContext:
    """The TLS settings of a caller. Empty: the CAs of the system, and no certificate of its own."""
    try:
        tls = ssl.create_default_context(cafile=ca or None)
        if cert:
            tls.load_cert_chain(cert, key or None, password=lambda: "")
    except (OSError, ValueError) as error:
        raise TlsError(f"the TLS files are not valid: {error}") from error
    return tls


class TlsServer:
    """Mix in before ThreadingHTTPServer. The handshake is in the thread of the connection: a slow client stops nobody."""

    tls: ssl.SSLContext | None = None
    request_queue_size = 128  # the default 5 is less than the files of one page: a browser then gets a reset connection

    def wrapped(self, request: Any, secure: ssl.SSLSocket) -> None:
        """request has no connection from now on: secure has it."""

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.tls is None:
            return super().finish_request(request, client_address)  # type: ignore[misc, no-any-return]
        request.settimeout(10)
        with self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as secure:
            self.wrapped(request, secure)
            secure.do_handshake()
            super().finish_request(secure, client_address)  # type: ignore[misc]
