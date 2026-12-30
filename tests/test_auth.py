import json
import os
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import keyring
import pytest
from keyring.backends import fail

from prokube import auth, endpoints
from tests.conftest import make_jwt

URL = "https://platform.example.com"
ISSUER = f"{URL}/auth/realms/prokube"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
TOKEN_ENDPOINT = f"{ISSUER}/protocol/openid-connect/token"
REVOCATION_ENDPOINT = f"{ISSUER}/protocol/openid-connect/revoke"


@pytest.fixture
def keycloak(httpx_mock):
    httpx_mock.add_response(
        url=DISCOVERY,
        json={
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
            "token_endpoint": TOKEN_ENDPOINT,
            "revocation_endpoint": REVOCATION_ENDPOINT,
        },
        is_reusable=True,
    )
    return httpx_mock


@pytest.fixture
def free_redirect(monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    redirect = f"http://localhost:{port}/callback"
    monkeypatch.setattr(endpoints, "REDIRECT_URIS", (redirect,))
    return redirect


def fake_browser(monkeypatch, answer):
    """Replace the browser with a thread that follows the Keycloak redirect.

    answer(auth_params) returns the query parameters sent to the callback.
    """
    seen: dict[str, str] = {}

    def open_url(url: str) -> None:
        params = {
            key: values[0] for key, values in parse_qs(urlparse(url).query).items()
        }
        seen.update(params)
        redirect = params["redirect_uri"]
        base = redirect.rsplit("/", 1)[0]

        def follow() -> None:
            try:
                urllib.request.urlopen(f"{base}/favicon.ico", timeout=5)
            except urllib.error.HTTPError:
                pass  # 404; the login must keep waiting for the callback
            urllib.request.urlopen(f"{redirect}?{urlencode(answer(params))}", timeout=5)

        threading.Thread(target=follow, daemon=True).start()

    monkeypatch.setattr(auth.webbrowser, "open", open_url)
    return seen


def save_login(tokens: dict, store: auth.Store = "keyring") -> None:
    auth._save_tokens(URL, {"issuer": ISSUER} | tokens, store)


def stored(url: str = URL) -> dict:
    return json.loads(keyring.get_password(auth.KEYRING_SERVICE, url) or "null")


def test_pkce_challenge_matches_rfc_7636_example():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert (
        auth._pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_login_runs_pkce_flow_and_stores_tokens(monkeypatch, keycloak, free_redirect):
    id_token = make_jwt(time.time() + 3600)
    keycloak.add_response(
        url=TOKEN_ENDPOINT,
        method="POST",
        json={"id_token": id_token, "refresh_token": "refresh-1"},
    )
    seen = fake_browser(
        monkeypatch, lambda p: {"code": "the-code", "state": p["state"]}
    )
    # The old login may share the browser's session with the new one, so
    # revoking it here could end the new login too.
    save_login({"refresh_token": "older"}, "file")

    session = auth.login(URL + "/")

    assert seen["client_id"] == "prokube-cli"
    assert seen["redirect_uri"] == free_redirect
    assert seen["code_challenge_method"] == "S256"
    assert "offline_access" in seen["scope"].split()
    form = parse_qs(keycloak.get_request(method="POST").content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["the-code"]
    assert form["redirect_uri"] == [free_redirect]
    assert auth._pkce_challenge(form["code_verifier"][0]) == seen["code_challenge"]
    assert stored()["refresh_token"] == "refresh-1"
    assert stored()["issuer"] == ISSUER
    assert not auth._token_file(URL).exists()
    assert session.token() == id_token


def test_login_timeout_names_the_sdk_for_older_platforms(keycloak, free_redirect):
    with pytest.raises(
        auth.LoginError, match=r"before prokube 1\.11 need prokube-sdk 1\.0\.0"
    ):
        auth.login(URL, open_browser=False, timeout=0)


def test_login_rejects_a_foreign_state(monkeypatch, keycloak, free_redirect):
    fake_browser(monkeypatch, lambda p: {"code": "the-code", "state": "forged"})

    with pytest.raises(auth.LoginError, match="state"):
        auth.login(URL)
    assert stored() is None


def test_login_reports_keycloak_errors(monkeypatch, keycloak, free_redirect):
    fake_browser(
        monkeypatch,
        lambda p: {
            "error": "access_denied",
            "error_description": "no",
            "state": p["state"],
        },
    )

    with pytest.raises(auth.LoginError, match="no"):
        auth.login(URL)


def test_session_requires_a_login():
    with pytest.raises(auth.LoginRequired, match="login"):
        auth.LoginSession(URL)


@pytest.mark.parametrize("expires_in", [3600, 0])
def test_a_login_from_the_dex_era_asks_to_log_in_again(expires_in):
    auth._save_tokens(
        URL,
        {
            "id_token": make_jwt(time.time() + expires_in),
            "refresh_token": "dex-refresh",
            "expires_at": time.time() + expires_in,
        },
    )

    # pytest-httpx would fail the test on any HTTP request.
    with pytest.raises(auth.LoginRequired, match="Log in again"):
        auth.LoginSession(URL)


def test_login_reports_why_the_code_exchange_failed(
    monkeypatch, keycloak, free_redirect
):
    keycloak.add_response(
        url=TOKEN_ENDPOINT,
        method="POST",
        status_code=400,
        json={
            "error": "not_allowed",
            "error_description": "Offline tokens not allowed for the user or client",
        },
    )
    fake_browser(monkeypatch, lambda p: {"code": "the-code", "state": p["state"]})

    with pytest.raises(auth.LoginError, match="Offline tokens not allowed"):
        auth.login(URL)
    assert stored() is None


def test_token_is_reused_while_valid():
    tokens = {"id_token": make_jwt(time.time() + 3600), "refresh_token": "r"}
    save_login(tokens | {"expires_at": time.time() + 3600})

    # pytest-httpx would fail the test on any HTTP request.
    assert auth.LoginSession(URL).token() == tokens["id_token"]


def test_token_refreshes_and_stores_the_rotated_refresh_token(keycloak):
    save_login(
        {"id_token": "old", "refresh_token": "refresh-1", "expires_at": time.time()},
    )
    new_token = make_jwt(time.time() + 3600)
    keycloak.add_response(
        url=TOKEN_ENDPOINT,
        method="POST",
        json={"id_token": new_token, "refresh_token": "refresh-2"},
    )

    assert auth.LoginSession(URL).token() == new_token

    form = parse_qs(keycloak.get_request(method="POST").content.decode())
    assert form == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["refresh-1"],
        "client_id": ["prokube-cli"],
    }
    assert stored()["refresh_token"] == "refresh-2"


def test_refresh_writes_back_to_the_file_it_read(keycloak):
    save_login(
        {"id_token": "old", "refresh_token": "refresh-1", "expires_at": time.time()},
        "file",
    )
    keycloak.add_response(
        url=TOKEN_ENDPOINT,
        method="POST",
        json={"id_token": make_jwt(time.time() + 3600), "refresh_token": "refresh-2"},
    )

    auth.LoginSession(URL).token()

    assert stored() is None
    assert json.loads(auth._token_file(URL).read_text())["refresh_token"] == "refresh-2"


def test_saving_tokens_never_rewrites_a_file_another_process_is_reading():
    save_login({"refresh_token": "old"}, "file")

    with auth._token_file(URL).open() as reader:
        save_login({"refresh_token": "new"}, "file")
        assert json.load(reader)["refresh_token"] == "old"
    assert auth._load_tokens(URL) == (
        {"issuer": ISSUER, "refresh_token": "new"},
        "file",
    )
    assert stat.S_IMODE(os.stat(auth._token_file(URL)).st_mode) == 0o600
    assert list(auth._token_file(URL).parent.iterdir()) == [auth._token_file(URL)]


def test_a_running_session_does_not_restore_a_login_after_logout(keycloak):
    keycloak.add_response(url=REVOCATION_ENDPOINT, method="POST")
    save_login({"id_token": "old", "refresh_token": "r", "expires_at": time.time()})
    session = auth.LoginSession(URL)
    auth.logout(URL)

    with pytest.raises(auth.LoginRequired, match="Not logged in"):
        session.token()
    assert auth._load_tokens(URL) is None


def test_rejected_refresh_requires_a_new_login(keycloak):
    save_login({"id_token": "old", "refresh_token": "spent", "expires_at": time.time()})
    keycloak.add_response(url=TOKEN_ENDPOINT, method="POST", status_code=400)

    with pytest.raises(auth.LoginRequired, match="expired"):
        auth.LoginSession(URL).token()


def test_tokens_go_to_a_private_file_without_keyring(tmp_path):
    keyring.set_keyring(fail.Keyring())
    tokens = {"id_token": "t", "refresh_token": "r", "expires_at": time.time() + 3600}

    save_login(tokens)

    path = tmp_path / "config" / "tokens" / "platform.example.com.json"
    assert json.loads(path.read_text()) == {"issuer": ISSUER} | tokens
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert auth.LoginSession(URL).token() == "t"


def revocations(httpx_mock) -> list[dict[str, list[str]]]:
    return [
        parse_qs(request.content.decode())
        for request in httpx_mock.get_requests(url=REVOCATION_ENDPOINT)
    ]


def test_logout_revokes_and_forgets_keyring_and_file(memory_keyring, keycloak):
    keycloak.add_response(url=REVOCATION_ENDPOINT, method="POST", is_reusable=True)
    save_login({"refresh_token": "in-keyring"})
    keyring.set_keyring(fail.Keyring())
    save_login({"refresh_token": "in-file"})
    keyring.set_keyring(memory_keyring)

    auth.logout(URL)

    assert auth._load_tokens(URL) is None
    assert sorted(revocations(keycloak), key=str) == [
        {
            "token": [token],
            "token_type_hint": ["refresh_token"],
            "client_id": ["prokube-cli"],
        }
        for token in ("in-file", "in-keyring")
    ]
    auth.logout(URL)  # nothing left to forget, and nothing more to revoke
    assert len(revocations(keycloak)) == 2


@pytest.mark.parametrize(
    "failure",
    [
        {"exception": httpx.ConnectTimeout("timed out")},
        {"status_code": 503},
        {"status_code": 401, "json": {"error": "invalid_client"}},
    ],
)
def test_logout_forgets_the_login_and_says_when_it_could_not_revoke(keycloak, failure):
    if "exception" in failure:
        keycloak.add_exception(failure["exception"], url=REVOCATION_ENDPOINT)
    else:
        keycloak.add_response(url=REVOCATION_ENDPOINT, method="POST", **failure)
    save_login({"refresh_token": "r"})

    with pytest.raises(auth.LogoutError, match="may still be valid"):
        auth.logout(URL)
    assert auth._load_tokens(URL) is None


def test_logout_forgets_the_login_when_the_platform_is_unreachable(httpx_mock):
    httpx_mock.add_exception(httpx.ConnectError("no route"), url=DISCOVERY)
    save_login({"refresh_token": "r"}, "file")

    with pytest.raises(auth.LogoutError, match="may still be valid"):
        auth.logout(URL)
    assert not auth._token_file(URL).exists()


@pytest.mark.parametrize(
    "stored_text",
    ['{"id_token": "dex", "refresh_token": "dex-refresh"}', "not json"],
)
def test_logout_only_deletes_a_login_without_a_keycloak_session(stored_text):
    keyring.set_password(auth.KEYRING_SERVICE, URL, stored_text)

    # pytest-httpx would fail the test on any HTTP request.
    auth.logout(URL)
    assert keyring.get_password(auth.KEYRING_SERVICE, URL) is None


def test_platform_url_must_be_https():
    with pytest.raises(ValueError, match="https"):
        auth.login("http://platform.example.com")


def test_endpoints_derive_from_the_platform_url():
    assert endpoints.issuer(URL + "/") == ISSUER
    assert endpoints.grpc_target(URL) == "platform.example.com:443"
    assert endpoints.grpc_target("https://platform.example.com:8443") == (
        "platform.example.com:8443"
    )


def test_token_file_is_read_again_only_before_expiry(tmp_path):
    path = tmp_path / "token"
    lasting, expiring, renewed = (
        make_jwt(time.time() + 3600),
        make_jwt(time.time() + 30),
        make_jwt(time.time() + 3600),
    )
    path.write_text(lasting + "\n")
    token_file = auth.TokenFile(path)
    assert token_file.token() == lasting
    path.write_text(expiring)
    assert token_file.token() == lasting  # still valid, no read

    token_file = auth.TokenFile(path)
    assert token_file.token() == expiring
    path.write_text(renewed)  # the kubelet rotated it
    assert token_file.token() == renewed


def test_workload_token_file_path_is_configurable(tmp_path, monkeypatch):
    path = tmp_path / "svid.jwt"
    assert auth.workload_token_file() is None
    path.write_text(make_jwt(time.time() + 3600))
    monkeypatch.setenv("PROKUBE_SANDBOX_TOKEN_FILE", str(path))
    assert auth.workload_token_file() == path


def test_default_token_provider_prefers_the_login(tmp_path, monkeypatch):
    workload = make_jwt(time.time() + 3600)
    path = tmp_path / "token"
    path.write_text(workload)

    with pytest.raises(auth.LoginRequired):
        auth.default_token_provider(URL)
    with pytest.raises(auth.LoginRequired):
        auth.default_token_provider(None)

    monkeypatch.setenv("PROKUBE_SANDBOX_TOKEN_FILE", str(path))
    assert auth.default_token_provider(URL)() == workload
    assert auth.default_token_provider(None)() == workload

    user = make_jwt(time.time() + 3600)
    save_login({"id_token": user, "expires_at": time.time() + 3600})
    assert auth.default_token_provider(URL)() == user


def test_credential_prefers_a_token_provider_then_an_api_key(monkeypatch):
    monkeypatch.setenv("PROKUBE_API_KEY", "env-key")

    assert auth.credential(URL, lambda: "t")() == ("authorization", "Bearer t")
    assert auth.credential(URL, api_key="key")() == ("authorization", "Bearer key")
    assert auth.credential(URL)() == ("authorization", "Bearer env-key")


def test_credential_without_an_api_key_needs_a_login():
    with pytest.raises(auth.LoginRequired):
        auth.credential(URL)
