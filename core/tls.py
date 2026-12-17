"""The self-signed certificate a station makes for itself.

A browser speaks HTTP/2 only over TLS, and over HTTP/1.1 it opens at most six
connections to one host:port, counted across all its tabs. Every screen and
every open detail view holds a stream, so five open Registers views and their
screen use all six, and the next click waits for a connection that never
frees. Over HTTP/2 the browser puts every stream on one connection.

So the image serves HTTPS, and a station that has not been given a
certificate makes one on start (`TLS_SELF_SIGNED=1`). Browsers warn about it
until it is trusted, either by importing it on the stations or by replacing it
with one from a certificate authority they already trust (`TLS_CERT`/`TLS_KEY`).

The private key and the certificate are kept in one PEM file. Two processes
sharing it, such as the HMI and a standalone camera gateway on one volume, then
read the same pair, and whichever starts first makes it.

Made with the `openssl` command, which the image has (`ca-certificates`
depends on it). This avoids pulling in a cryptography library for one call at
start-up.
"""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
from collections.abc import Sequence
from ipaddress import ip_address
from pathlib import Path

#: How long a certificate this module makes is valid for: the most Apple
#: platforms accept for a TLS server certificate, even a locally trusted one.
DAYS = 825
#: A certificate expiring sooner than this is replaced on the next start,
#: rather than left to lapse while the station runs.
RENEW_DAYS = 30


class TlsError(Exception):
    """A certificate could not be made: a start-up failure, not a fallback to
    plain HTTP."""


def station_names(extra: Sequence[str] = ()) -> list[str]:
    """The names a browser may reach this machine by: its hostname, its fully
    qualified name, localhost and the loopback addresses, then whatever the
    deployment adds (`TLS_NAMES`). The hostname comes first, as the subject."""
    names = [socket.gethostname(), socket.getfqdn(), "localhost", "127.0.0.1", "::1", *extra]
    return list(dict.fromkeys(name for name in names if name))


def ensure_self_signed(path: Path, names: Sequence[str], *, days: int = DAYS) -> bool:
    """Make a self-signed certificate for `names` at `path`, with its key.

    One already there is kept, because every browser that has accepted it, and
    every station that imported it, would have to do so again for a new one.
    It is replaced only when it expires within `RENEW_DAYS`, no longer names
    every one of `names`, or is not a certificate at all.

    Returns whether this call put a new one in place.
    """
    path = Path(path)
    stale = path.exists()
    if stale and _still_good(path, names):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = _make(names, days)
    # Written beside it and moved into place, so nothing ever reads half a
    # file. Readable by its owner only: it holds the private key.
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(pem)
        if stale:
            os.replace(temporary, path)
        else:
            try:
                # Only if it is still not there. The HMI and a camera gateway
                # sharing the file start together on a fresh volume. Each
                # makes a certificate, and the second one keeps the first one's,
                # or the two would serve different certificates.
                os.link(temporary, path)
            except FileExistsError:
                return False
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def _still_good(path: Path, names: Sequence[str]) -> bool:
    """Whether the certificate at `path` is one to keep: readable, valid for
    another `RENEW_DAYS`, and naming every one of `names`.

    The names are read from the whole `-text` dump rather than with
    `-ext subjectAltName`, which LibreSSL (macOS's `openssl`) does not have.
    Without it every check failed there, and each start replaced the
    certificate browsers had accepted.
    """
    done = _openssl(
        "x509", "-in", str(path), "-noout",
        "-checkend", str(RENEW_DAYS * 24 * 3600),
        "-text",
    )
    if done.returncode != 0:
        # About to expire, or not a certificate at all.
        return False
    # `X509v3 Subject Alternative Name:`, then on the next line
    # `DNS:hmi-z01, IP Address:0:0:0:0:0:0:0:1`.
    lines = done.stdout.splitlines()
    have = {
        _alt_name(*entry.strip().split(":", 1))
        for heading, line in zip(lines, lines[1:])
        if heading.strip().startswith("X509v3 Subject Alternative Name")
        for entry in line.split(",")
    }
    return all(_alt_name("IP Address" if _is_ip(name) else "DNS", name) in have for name in names)


def _alt_name(kind: str, value: str) -> str:
    """A subjectAltName entry, compared by what it means rather than how it is
    spelled: `0:0:0:0:0:0:0:1` is `::1`, and DNS names ignore case."""
    if kind == "IP Address":
        return f"IP:{ip_address(value)}"
    return f"DNS:{value.lower()}"


def _make(names: Sequence[str], days: int) -> bytes:
    """A new key and a self-signed certificate for it, as one PEM."""
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "req.cnf").write_text(_config(names))
        done = _openssl(
            "req", "-x509", "-batch",
            "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", str(days),
            "-config", str(work / "req.cnf"),
            "-keyout", str(work / "key.pem"),
            "-out", str(work / "cert.pem"),
        )
        if done.returncode != 0:
            raise TlsError(f"openssl could not make a certificate: {done.stderr.strip()}")
        return (work / "key.pem").read_bytes() + (work / "cert.pem").read_bytes()


def _openssl(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the `openssl` command, whose absence stops the start."""
    try:
        return subprocess.run(["openssl", *args], capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise TlsError(
            "no `openssl` command, which makes and checks the self-signed certificate"
        ) from exc


def _config(names: Sequence[str]) -> str:
    """The `openssl req` configuration: one name in the subject, every name
    in subjectAltName (the only place a browser looks), and marked as a server
    certificate rather than a CA."""
    alt = ",".join(f"IP:{name}" if _is_ip(name) else f"DNS:{name}" for name in names)
    return "\n".join(
        [
            "[req]",
            "distinguished_name = dn",
            "x509_extensions = ext",
            "prompt = no",
            "[dn]",
            f"CN = {names[0][:64]}",
            "O = ELI HMI (self-signed)",
            "[ext]",
            f"subjectAltName = {alt}",
            "basicConstraints = critical,CA:FALSE",
            "extendedKeyUsage = serverAuth",
            "subjectKeyIdentifier = hash",
            "authorityKeyIdentifier = keyid:always",
            "",
        ]
    )


def _is_ip(name: str) -> bool:
    try:
        ip_address(name)
    except ValueError:
        return False
    return True
