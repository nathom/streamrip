import time
from io import StringIO
from shutil import copyfile
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from rich.console import Console

from streamrip.client.tidal import TidalClient
from streamrip.config import BLANK_CONFIG_PATH, Config, ConfigData
from streamrip.exceptions import AuthenticationError
from streamrip.rip.prompter import TidalPrompter


@pytest.fixture
def tidal_config(tmp_path):
    path = tmp_path / "config.toml"
    copyfile(BLANK_CONFIG_PATH, path)
    return Config(str(path))


@pytest.fixture
def tidal_service(monkeypatch):
    session = MagicMock(headers={}, close=AsyncMock())
    session.get.return_value.__aenter__.return_value = MagicMock(
        status=200,
        json=AsyncMock(return_value={"userId": 123, "countryCode": "US"}),
    )
    monkeypatch.setattr(TidalClient, "get_session", AsyncMock(return_value=session))
    post = AsyncMock()
    monkeypatch.setattr(TidalClient, "_api_post", post)
    launch = Mock()
    monkeypatch.setattr("streamrip.rip.prompter.launch", launch)
    return post, launch, session


async def test_pkce_login_opens_login_link_and_saves_credentials(
    tidal_config, tidal_service, monkeypatch
):
    post, launch, _ = tidal_service
    post.return_value = {
        "access_token": "test-access",
        "refresh_token": "test-refresh",
        "expires_in": 3600,
    }
    monkeypatch.setattr(
        "streamrip.rip.prompter.Prompt.ask",
        Mock(return_value="https://tidal.com/android/login/auth?code=test-code"),
    )
    with tidal_config:
        client = TidalClient(tidal_config)
        prompter = TidalPrompter(tidal_config, client)
        await prompter.prompt_and_login()

    login_url = launch.call_args.args[0]
    parsed = urlsplit(login_url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://login.tidal.com/authorize"
    )
    params = parse_qs(parsed.query)
    assert params["client_id"] == ["6BDSRdpK9hqEBTgU"]
    assert params["redirect_uri"] == ["https://tidal.com/android/login/auth"]
    assert params["response_type"] == ["code"]
    assert params["appMode"] == ["android"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["code_challenge"] and len(params["code_challenge"][0]) == 43
    assert params["client_unique_key"] and len(params["client_unique_key"][0]) == 16
    assert post.await_count == 1
    assert post.await_args.args[1]["code"] == "test-code"
    saved = Config(tidal_config.path).file.tidal
    assert saved.access_token == "test-access"
    assert saved.refresh_token == "test-refresh"
    assert saved.user_id == 123
    assert saved.country_code == "US"
    assert saved.auth_type == "pkce"


async def test_pkce_login_prints_unwrapped_login_link(
    tidal_config, tidal_service, monkeypatch
):
    post, launch, _ = tidal_service
    post.return_value = {
        "access_token": "test-access",
        "refresh_token": "test-refresh",
        "expires_in": 3600,
    }
    monkeypatch.setattr(
        "streamrip.rip.prompter.Prompt.ask",
        Mock(return_value="https://tidal.com/android/login/auth?code=test-code"),
    )
    output = StringIO()
    monkeypatch.setattr(
        "streamrip.rip.prompter.console", Console(file=output, width=80)
    )
    with tidal_config:
        client = TidalClient(tidal_config)
        prompter = TidalPrompter(tidal_config, client)
        await prompter.prompt_and_login()

    login_url = launch.call_args.args[0]
    assert len(login_url) > 80
    assert login_url in output.getvalue()


async def test_pkce_code_exchange_posts_verifier_and_reads_session(
    tidal_config, monkeypatch
):
    session = MagicMock(headers={}, close=AsyncMock())
    monkeypatch.setattr(TidalClient, "get_session", AsyncMock(return_value=session))
    post = AsyncMock(
        return_value={
            "access_token": "test-access",
            "refresh_token": "test-refresh",
            "expires_in": 3600,
        }
    )
    monkeypatch.setattr(TidalClient, "_api_post", post)
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"userId": 123, "countryCode": "US"})
    session.get.return_value.__aenter__.return_value = response
    client = TidalClient(tidal_config)
    client.session = session

    login_url = client._get_pkce_login_link()
    parsed = urlsplit(login_url)
    result = await client._exchange_pkce_code(
        "https://tidal.com/android/login/auth?code=test-code"
    )

    assert result["user_id"] == 123
    assert result["country_code"] == "US"
    assert result["access_token"] == "test-access"
    assert result["refresh_token"] == "test-refresh"
    assert result["token_expiry"] > time.time()
    url, data = post.await_args.args
    assert url.endswith("/oauth2/token")
    assert data["code"] == "test-code"
    assert data["client_id"] == "6BDSRdpK9hqEBTgU"
    assert data["grant_type"] == "authorization_code"
    assert data["redirect_uri"] == "https://tidal.com/android/login/auth"
    assert data["scope"] == "r_usr+w_usr+w_sub"
    assert data["client_unique_key"] == parse_qs(parsed.query)["client_unique_key"][0]
    verifier = data["code_verifier"]
    import base64
    import hashlib

    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert challenge == parse_qs(parsed.query)["code_challenge"][0]
    session.get.assert_called_once_with(
        "https://api.tidal.com/v1/sessions",
        headers={"authorization": "Bearer test-access"},
    )


async def test_pkce_code_exchange_rejects_missing_code(tidal_config, monkeypatch):
    session = MagicMock(headers={}, close=AsyncMock())
    monkeypatch.setattr(TidalClient, "get_session", AsyncMock(return_value=session))
    post = AsyncMock()
    monkeypatch.setattr(TidalClient, "_api_post", post)
    client = TidalClient(tidal_config)
    client.session = session
    client._get_pkce_login_link()

    with pytest.raises(AuthenticationError):
        await client._exchange_pkce_code("https://tidal.com/android/login/auth")
    post.assert_not_awaited()


@pytest.mark.parametrize(
    "auth_type,client_id,secret",
    [
        ("pkce", "6BDSRdpK9hqEBTgU", "xeuPmY7nbpZ9IIbLAcQ93shka1VNheUAqN6IcszjTG8="),
        ("device", "fX2JxdmntZWK0ixT", "1Nn9AfDAjxrgJFJbKNWLeAyKGVGmINuXPPLHVXAvxAg="),
    ],
)
async def test_refresh_uses_auth_type_client_credentials(
    tidal_config, monkeypatch, auth_type, client_id, secret
):
    path = tidal_config.path
    cached = tidal_config.file.tidal
    cached.auth_type = auth_type
    cached.access_token = "old-access"
    cached.refresh_token = "old-refresh"
    cached.token_expiry = 1
    tidal_config.file.set_modified()
    tidal_config.save_file()
    config = Config(path)
    post = AsyncMock(
        return_value={
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 7 * 86400,
        }
    )
    monkeypatch.setattr(TidalClient, "_api_post", post)
    session = MagicMock(headers={}, close=AsyncMock())
    monkeypatch.setattr(TidalClient, "get_session", AsyncMock(return_value=session))
    client = TidalClient(config)
    with config:
        await client.login()

    data = post.await_args.args[1]
    assert data["grant_type"] == "refresh_token"
    assert data["refresh_token"] == "old-refresh"
    assert data["client_id"] == client_id
    call = post.await_args
    auth = call.kwargs.get("auth") or (call.args[2] if len(call.args) > 2 else None)
    if auth_type == "pkce":
        assert data["client_secret"] == secret
        assert auth is None
    else:
        assert "client_secret" not in data
        assert auth is not None and auth.login == client_id
    saved = Config(path).file.tidal
    assert saved.auth_type == auth_type
    assert saved.access_token == "new-access"
    assert saved.refresh_token == "new-refresh"


def test_tidal_auth_type_defaults_to_device_for_old_configs(tmp_path):
    path = tmp_path / "config.toml"
    copyfile("tests/test_config.toml", path)
    config = Config(str(path))
    assert "auth_type" not in config.file.toml["tidal"]
    assert config.session.tidal.auth_type == "device"
    assert ConfigData.defaults().toml["tidal"]["auth_type"] == "pkce"
    with config:
        config.file.tidal.auth_type = "pkce"
        config.file.set_modified()
    assert Config(str(path)).session.tidal.auth_type == "pkce"


async def test_pkce_login_failure_does_not_save_credentials(
    tidal_config, tidal_service, monkeypatch
):
    post, _, _ = tidal_service
    post.side_effect = AuthenticationError("Tidal login failed.")
    monkeypatch.setattr(
        "streamrip.rip.prompter.Prompt.ask",
        Mock(return_value="https://tidal.com/android/login/auth?code=private-code"),
    )
    client = TidalClient(tidal_config)
    prompter = TidalPrompter(tidal_config, client)

    with pytest.raises(AuthenticationError):
        await prompter.prompt_and_login()
    saved = Config(tidal_config.path).file.tidal
    assert saved.access_token == ""
    assert saved.auth_type == "pkce"
