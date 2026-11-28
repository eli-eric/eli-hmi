"""HTTPS: the self-signed certificate a station makes for itself, and serving
the app over it.

A browser only speaks HTTP/2 over TLS, and HTTP/1.1 allows a browser six
connections to one station — fewer than a screen with five detail views open
needs. So the image serves HTTPS, with a certificate it makes on its first
start when nobody has given it one (`core.tls`).
"""

from __future__ import annotations

import contextlib
import json
import ssl
import threading
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect

from cameras.protocol import SOCKET_PATH
from cameras.server import create_gateway_app
from core.auth import COOKIE_NAME, SessionCodec
from core.server import serve_config
from core.settings import Settings, SettingsError
from core.tls import ensure_self_signed
from tests.test_app import free_port, running
from tests.test_camera_gateway import serving


def accepted_for(path: Path, name: str) -> bool:
    """Whether a client that trusts the certificate at `path` accepts it from
    a server calling itself `name` — a full handshake, in memory."""
    server_side = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_side.load_cert_chain(path)
    client_side = ssl.create_default_context(cafile=str(path))
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_side.wrap_bio(to_client, to_server, server_hostname=name)
    server = server_side.wrap_bio(to_server, to_client, server_side=True)
    done = {client: False, server: False}
    for _ in range(20):
        for side in done:
            if done[side]:
                continue
            try:
                side.do_handshake()
                done[side] = True
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLCertVerificationError:
                return False
        if all(done.values()):
            return True
    return False


class TestSelfSigned:
    def test_a_station_without_one_gets_a_certificate_for_its_names(self, tmp_path):
        path = tmp_path / "tls" / "hmi.pem"
        assert ensure_self_signed(path, ["hmi-z01", "hmi-z01.lcs.local", "127.0.0.1"])
        for name in ("hmi-z01", "hmi-z01.lcs.local", "127.0.0.1"):
            assert accepted_for(path, name), name
        assert not accepted_for(path, "another-station")

    def test_a_restart_keeps_the_certificate_browsers_have_accepted(self, tmp_path):
        path = tmp_path / "hmi.pem"
        ensure_self_signed(path, ["hmi-z01", "127.0.0.1"])
        first = path.read_bytes()
        assert not ensure_self_signed(path, ["hmi-z01", "127.0.0.1"])
        assert path.read_bytes() == first

    def test_a_name_added_later_gets_a_certificate_that_covers_it(self, tmp_path):
        path = tmp_path / "hmi.pem"
        ensure_self_signed(path, ["hmi-z01"])
        assert ensure_self_signed(path, ["hmi-z01", "10.78.0.21", "::1"])
        for name in ("hmi-z01", "10.78.0.21", "::1"):
            assert accepted_for(path, name), name

    def test_one_about_to_expire_is_replaced(self, tmp_path):
        path = tmp_path / "hmi.pem"
        ensure_self_signed(path, ["hmi-z01"], days=10)
        assert ensure_self_signed(path, ["hmi-z01"])
        assert not ensure_self_signed(path, ["hmi-z01"])

    def test_something_that_is_not_a_certificate_is_replaced(self, tmp_path):
        path = tmp_path / "hmi.pem"
        path.write_text("not a certificate")
        assert ensure_self_signed(path, ["hmi-z01"])
        assert accepted_for(path, "hmi-z01")

    def test_two_processes_starting_together_use_one_certificate(self, tmp_path):
        """The HMI and a camera gateway on one volume: a browser that accepted
        the HMI's certificate must not meet a different one on the gateway."""
        path = tmp_path / "hmi.pem"
        start = threading.Barrier(2)
        made = []

        def process() -> None:
            start.wait()
            made.append(ensure_self_signed(path, ["hmi-z01"]))

        threads = [threading.Thread(target=process) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(made) == [False, True]

    def test_only_its_owner_can_read_the_key(self, tmp_path):
        path = tmp_path / "hmi.pem"
        ensure_self_signed(path, ["hmi-z01"])
        assert path.stat().st_mode & 0o777 == 0o600


class TestSettings:
    def test_plain_http_unless_told_otherwise(self, monkeypatch):
        for name in ("TLS_CERT", "TLS_KEY", "TLS_SELF_SIGNED", "TLS_PORT", "SESSION_COOKIE_SECURE"):
            monkeypatch.delenv(name, raising=False)
        settings = Settings.from_env()
        assert not settings.tls
        assert not settings.cookie_secure

    def test_a_certificate_turns_on_https_and_the_secure_cookie(self, monkeypatch):
        monkeypatch.delenv("SESSION_COOKIE_SECURE", raising=False)
        monkeypatch.setenv("TLS_CERT", "/etc/hmi/tls/hmi.crt")
        monkeypatch.setenv("TLS_KEY", "/etc/hmi/tls/hmi.key")
        monkeypatch.setenv("TLS_PORT", "9443")
        settings = Settings.from_env()
        assert settings.tls
        assert (settings.tls_cert, settings.tls_key, settings.tls_port) == (
            "/etc/hmi/tls/hmi.crt", "/etc/hmi/tls/hmi.key", 9443,
        )
        assert settings.cookie_secure

    def test_the_names_a_self_signed_certificate_adds(self, monkeypatch):
        monkeypatch.setenv("TLS_CERT", "/app/tls/hmi.pem")
        monkeypatch.setenv("TLS_SELF_SIGNED", "1")
        monkeypatch.setenv("TLS_NAMES", "hmi-l4, 10.78.0.21 ,")
        settings = Settings.from_env()
        assert settings.tls_self_signed
        assert settings.tls_names == ("hmi-l4", "10.78.0.21")

    def test_a_self_signed_certificate_needs_somewhere_to_live(self, monkeypatch):
        monkeypatch.delenv("TLS_CERT", raising=False)
        monkeypatch.setenv("TLS_SELF_SIGNED", "1")
        with pytest.raises(SettingsError, match="TLS_CERT"):
            Settings.from_env()

    def test_a_self_signed_key_is_kept_with_its_certificate(self, monkeypatch):
        monkeypatch.setenv("TLS_CERT", "/app/tls/hmi.pem")
        monkeypatch.setenv("TLS_KEY", "/app/tls/hmi.key")
        monkeypatch.setenv("TLS_SELF_SIGNED", "1")
        with pytest.raises(SettingsError, match="TLS_KEY"):
            Settings.from_env()

    def test_a_certificate_that_is_not_there_stops_the_start(self, tmp_path):
        """Rather than falling back to plain HTTP, and to six connections."""
        with pytest.raises(SettingsError, match="TLS_CERT"):
            serve_config(Settings(tls_cert=str(tmp_path / "missing.pem")))


@pytest.fixture(scope="module")
def station(tmp_path_factory):
    """The app as the image serves it: a self-signed certificate made on
    start, HTTPS on `tls_port`, and the plain port beside it."""
    cert = tmp_path_factory.mktemp("tls") / "hmi.pem"
    tls_port = free_port()
    with running(tls_cert=str(cert), tls_self_signed=True, tls_port=tls_port) as plain:
        yield {"plain": plain, "https": f"https://127.0.0.1:{tls_port}", "cert": cert}


def trusting(cert: Path) -> ssl.SSLContext:
    """A browser on a station that imported the certificate."""
    return ssl.create_default_context(cafile=str(cert))


class TestServing:
    async def test_https_is_served_over_http2(self, station):
        """The point of it all: every stream of every tab on one connection."""
        async with httpx.AsyncClient(http2=True, verify=trusting(station["cert"])) as client:
            response = await client.get(f"{station['https']}/health/live")
        assert response.status_code == 200
        assert response.http_version == "HTTP/2"

    async def test_more_streams_than_http1_allows_a_browser_share_one_connection(self, station):
        """A screen and six detail views, the case that hung Chrome over
        HTTP/1.1 (six connections per host), and the station still answers a
        click while they are all open."""
        async with httpx.AsyncClient(
            http2=True, verify=trusting(station["cert"]), base_url=station["https"], timeout=15
        ) as client:
            signed_in = await client.post("/login", data={"username": "test", "password": "test"})
            assert signed_in.status_code == 303
            params = {"datastar": '{"tab":"h2-tab","hidden":[]}'}
            headers = {"Datastar-Request": "true"}
            urls = ["/l4-opcpa/stream"] + ["/l4-opcpa/NL2/registers/stream"] * 6
            async with contextlib.AsyncExitStack() as streams:
                for url in urls:
                    stream = await streams.enter_async_context(
                        client.stream("GET", url, params=params, headers=headers)
                    )
                    assert stream.http_version == "HTTP/2"
                    first = b""
                    async for chunk in stream.aiter_bytes():
                        first += chunk
                        if b"datastar-patch-elements" in first:
                            break
                click = await client.get("/l4-opcpa/NL2/modbox")
                assert click.status_code == 200

        async with httpx.AsyncClient() as client:
            response = await client.get(f"{station['plain']}/opcpa/NL2/registers?x=1&y=2")
        # Temporary: a browser keeps a permanent redirect after the station
        # has gone back to plain HTTP.
        assert response.status_code == 307
        assert response.headers["location"] == f"{station['https']}/opcpa/NL2/registers?x=1&y=2"

    async def test_a_sign_in_posted_to_the_plain_port_is_not_answered_there(self, station):
        """307 keeps the method and the body. And nothing is set over plain
        HTTP: the session cookie is `Secure`."""
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{station['plain']}/login", data={"username": "test", "password": "test"}
            )
        assert response.status_code == 307
        assert response.headers["location"] == f"{station['https']}/login"
        assert "set-cookie" not in response.headers

    async def test_the_plain_port_still_answers_health_checks(self, station):
        """An orchestrator's probe speaks plain HTTP to the port it was given,
        and should not have to trust the certificate to learn the app is up."""
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{station['plain']}/health/live")
        assert response.status_code == 200

    async def test_a_standalone_camera_gateway_serves_its_socket_over_tls(self, station):
        """A page served over HTTPS may only open `wss://`. The gateway uses the
        HMI's certificate, so a browser that accepted it there accepts it
        here."""
        port = free_port()
        settings = Settings(
            zone_code="TESTZ", epics_backend="sim", log_level="WARNING",
            session_secret="test-only-secret", camera_port=port,
            tls_cert=str(station["cert"]), tls_self_signed=True,
        )
        token, _ = SessionCodec("test-only-secret", hours=1).issue("test", "test")
        with serving(create_gateway_app(settings), settings, port):
            async with connect(
                f"wss://127.0.0.1:{port}{SOCKET_PATH}",
                ssl=trusting(station["cert"]),
                additional_headers={"Cookie": f"{COOKIE_NAME}={token}"},
            ) as socket:
                hello = json.loads(await socket.recv())["hello"]
        assert hello["cameras"]

    async def test_a_session_cookie_is_only_sent_over_https(self, station):
        async with httpx.AsyncClient(verify=trusting(station["cert"])) as client:
            response = await client.post(
                f"{station['https']}/login", data={"username": "test", "password": "test"}
            )
        assert response.status_code == 303
        assert "secure" in response.headers["set-cookie"].lower()
