"""Unit tests for soundfetch.providers.freesound.auth.TokenStore."""

from __future__ import annotations

import stat
from pathlib import Path

from soundfetch.providers.freesound.auth import Token, TokenStore


def _token() -> Token:
    return Token(
        access_token="ACCESS", refresh_token="REFRESH", expires_at=9999999999.0, scope=""
    )


class TestTokenStoreSave:
    def test_file_is_created_owner_only(self, tmp_path: Path):
        """The token file must never have a window at default (umask) perms
        between creation and the permission narrowing (the M-10 finding)."""
        path = tmp_path / "config" / "freesound.json"
        TokenStore(path).save(_token())

        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_parent_dir_is_created_owner_only(self, tmp_path: Path):
        path = tmp_path / "config" / "freesound.json"
        TokenStore(path).save(_token())

        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    def test_round_trips_through_load(self, tmp_path: Path):
        path = tmp_path / "freesound.json"
        store = TokenStore(path)
        store.save(_token())

        loaded = store.load()
        assert loaded is not None
        assert loaded.access_token == "ACCESS"
        assert loaded.refresh_token == "REFRESH"

    def test_overwriting_an_existing_token_stays_owner_only(self, tmp_path: Path):
        path = tmp_path / "freesound.json"
        store = TokenStore(path)
        store.save(_token())
        path.chmod(0o644)  # simulate a pre-existing file with looser perms

        store.save(_token())

        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# OAuth2 code flow: PKCE S256 + state (issue #30)
# ---------------------------------------------------------------------------

import base64
import hashlib
import json
import socket
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from soundfetch.providers.freesound import auth as auth_mod
from soundfetch.providers.freesound.auth import AuthError, OAuthClient

PKCE_ERROR = "PKCE with code_challenge_method=S256 is required."


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("localhost", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _get(url: str, out: dict) -> None:
    """GET *url* once the callback server is listening; store the body in out['html']."""
    for _ in range(100):
        try:
            out["html"] = urllib.request.urlopen(url, timeout=2).read().decode()
            return
        except OSError:
            time.sleep(0.05)


class _Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class FakeFreesound:
    """Stands in for the user's browser, Freesound's authorize endpoint and its token endpoint.

    Mirrors Freesound's validator: an authorize request without an S256 challenge is
    redirected back with error=invalid_request and the error_description from issue #30.
    """

    def __init__(self, *, state_override: str | None = None, strip_pkce: bool = False):
        self.state_override = state_override
        self.strip_pkce = strip_pkce
        self.authorize_params: dict[str, str] = {}
        self.challenge: str | None = None
        self.posts: list[dict] = []
        self.callback_thread: threading.Thread | None = None

    def open(self, url: str) -> bool:  # webbrowser.open
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        if self.strip_pkce:
            q.pop("code_challenge", None)
            q.pop("code_challenge_method", None)
        self.authorize_params = q
        if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
            back = {"error": "invalid_request", "error_description": PKCE_ERROR}
        else:
            self.challenge = q["code_challenge"]
            back = {"code": "AUTHCODE"}
        if self.state_override is not None:
            back["state"] = self.state_override
        elif "state" in q:
            back["state"] = q["state"]
        target = q["redirect_uri"] + "?" + urlencode(back)
        self.callback_thread = threading.Thread(target=_get, args=(target, {}), daemon=True)
        self.callback_thread.start()
        return True

    def post(self, url, data=None, timeout=None):  # requests.Session.post
        self.posts.append(dict(data))
        if data["grant_type"] == "authorization_code":
            verifier = data.get("code_verifier")
            if not verifier or _s256(verifier) != self.challenge:
                return _Resp(400, {"error": "invalid_grant"})
        return _Resp(
            200,
            {"access_token": "AT", "refresh_token": "RT", "expires_in": 86399, "scope": "read write"},
        )


def _client(tmp_path: Path, fake) -> OAuthClient:
    client = OAuthClient(
        "cid",
        "secret",
        redirect_uri=f"http://localhost:{_free_port()}/callback",
        store=TokenStore(tmp_path / "freesound.json"),
    )
    client.session = fake
    return client


@pytest.fixture
def fake(monkeypatch) -> FakeFreesound:
    f = FakeFreesound()
    monkeypatch.setattr(auth_mod.webbrowser, "open", f.open)
    return f


class TestCodeFlow:
    def test_completes_against_pkce_required_server(self, tmp_path, fake):
        token = _client(tmp_path, fake).run_code_flow()

        assert token.access_token == "AT"
        assert TokenStore(tmp_path / "freesound.json").load().refresh_token == "RT"

    def test_authorize_request_carries_s256_challenge_and_state(self, tmp_path, fake):
        _client(tmp_path, fake).run_code_flow()

        q = fake.authorize_params
        assert q["code_challenge_method"] == "S256"
        assert q["code_challenge"] and "=" not in q["code_challenge"]
        assert len(q["state"]) >= 32

    def test_exchange_sends_matching_code_verifier(self, tmp_path, fake):
        _client(tmp_path, fake).run_code_flow()

        (exchange,) = [p for p in fake.posts if p["grant_type"] == "authorization_code"]
        verifier = exchange["code_verifier"]
        assert 43 <= len(verifier) <= 128
        assert _s256(verifier) == fake.challenge

    def test_each_attempt_uses_fresh_pkce_and_state(self, tmp_path, fake):
        client = _client(tmp_path, fake)
        client.run_code_flow()
        first = dict(fake.authorize_params)
        client.redirect_uri = f"http://localhost:{_free_port()}/callback"
        client.run_code_flow()

        assert fake.authorize_params["code_challenge"] != first["code_challenge"]
        assert fake.authorize_params["state"] != first["state"]

    def test_error_description_is_surfaced(self, tmp_path, monkeypatch):
        f = FakeFreesound(strip_pkce=True)
        monkeypatch.setattr(auth_mod.webbrowser, "open", f.open)

        with pytest.raises(AuthError, match="invalid_request.*PKCE with code_challenge_method=S256"):
            _client(tmp_path, f).run_code_flow()

    def test_state_mismatch_is_rejected_before_exchange(self, tmp_path, monkeypatch):
        f = FakeFreesound(state_override="attacker")
        monkeypatch.setattr(auth_mod.webbrowser, "open", f.open)

        with pytest.raises(AuthError, match="state"):
            _client(tmp_path, f).run_code_flow()
        assert f.posts == []

    def test_missing_state_is_rejected(self, tmp_path, monkeypatch):
        f = FakeFreesound(state_override="")
        monkeypatch.setattr(auth_mod.webbrowser, "open", f.open)

        with pytest.raises(AuthError, match="state"):
            _client(tmp_path, f).run_code_flow()
        assert f.posts == []


class TestRefresh:
    def test_forced_refresh_uses_cached_refresh_token(self, tmp_path, fake):
        client = _client(tmp_path, fake)
        client.store.save(Token("OLD", "RT0", expires_at=time.time() + 3600))

        token = client.get_token(refresh=True)

        assert token.access_token == "AT"
        assert fake.posts == [
            {
                "client_id": "cid",
                "client_secret": "secret",
                "grant_type": "refresh_token",
                "refresh_token": "RT0",
            }
        ]

    def test_forced_refresh_without_cached_token_still_errors(self, tmp_path, fake):
        with pytest.raises(AuthError, match="no usable Freesound token"):
            _client(tmp_path, fake).get_token(refresh=True)

    def test_refresh_keeps_old_refresh_token_when_response_omits_it(self, tmp_path):
        class Session:
            def post(self, *args, **kwargs):
                return _Resp(200, {"access_token": "AT2", "expires_in": 10})

        client = _client(tmp_path, Session())
        client.store.save(Token("OLD", "RT0", expires_at=0))

        client.get_token()

        assert client.store.load().refresh_token == "RT0"


def test_callback_page_escapes_error_text():
    port = _free_port()
    out: dict = {}
    url = f"http://localhost:{port}/callback?error=%3Cscript%3Ex%3C%2Fscript%3E"
    t = threading.Thread(target=_get, args=(url, out), daemon=True)
    t.start()

    auth_mod._wait_for_code(f"http://localhost:{port}/callback", timeout=10)
    t.join(5)

    assert "html" in out
    assert "<script>" not in out["html"]
    assert "&lt;script&gt;" in out["html"]


class _ImmediateCallbackBrowser(FakeFreesound):
    """A browser whose redirect hits the callback server synchronously, with no retries.

    A refused connection means the server was not yet listening when the
    browser was opened. The fallback retrying GET keeps the flow from hanging,
    so the test fails on the assertion instead of the 300s timeout.
    """

    def __init__(self) -> None:
        super().__init__()
        self.refused = False

    def open(self, url: str) -> bool:
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.challenge = q["code_challenge"]
        back = urlencode({"code": "AUTHCODE", "state": q["state"]})
        target = urlparse(q["redirect_uri"] + "?" + back)
        try:
            sock = socket.create_connection((target.hostname, target.port), timeout=2)
        except OSError:
            self.refused = True
            threading.Thread(target=_get, args=(target.geturl(), {}), daemon=True).start()
            return True
        request = f"GET {target.path}?{target.query} HTTP/1.0\r\nHost: localhost\r\n\r\n"
        sock.sendall(request.encode())

        def drain() -> None:
            with sock:
                sock.recv(65536)

        threading.Thread(target=drain, daemon=True).start()
        return True


def test_callback_arriving_immediately_on_browser_open_is_handled(tmp_path, monkeypatch):
    f = _ImmediateCallbackBrowser()
    monkeypatch.setattr(auth_mod.webbrowser, "open", f.open)

    token = _client(tmp_path, f).run_code_flow()

    assert f.refused is False, "callback server was not listening when the browser opened"
    assert token.access_token == "AT"
