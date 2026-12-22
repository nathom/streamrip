import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import secrets
import time
from json import JSONDecodeError
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp

from ..config import Config
from ..exceptions import AuthenticationError, NonStreamableError
from .client import Client
from .downloadable import TidalDownloadable

logger = logging.getLogger("streamrip")

BASE = "https://api.tidal.com/v1"
AUTH_URL = "https://auth.tidal.com/v1/oauth2"

CLIENT_ID = base64.b64decode("ZlgySnhkbW50WldLMGl4VA==").decode("iso-8859-1")
CLIENT_SECRET = base64.b64decode(
    "MU5tNUFmREFqeHJnSkZKYktOV0xlQXlLR1ZHbUlOdVhQUExIVlhBdnhBZz0=",
).decode("iso-8859-1")
AUTH = aiohttp.BasicAuth(login=CLIENT_ID, password=CLIENT_SECRET)
PKCE_AUTHORIZE_URL = "https://login.tidal.com/authorize"
PKCE_REDIRECT_URI = "https://tidal.com/android/login/auth"
PKCE_CLIENT_ID = base64.b64decode("NkJEU1JkcEs5aHFFQlRnVQ==").decode("iso-8859-1")
PKCE_CLIENT_SECRET = base64.b64decode(
    "eGV1UG1ZN25icFo5SUliTEFjUTkzc2hrYTFWTmhlVUFxTjZJY3N6alRHOD0="
).decode("iso-8859-1")
PKCE_SCOPE = "r_usr+w_usr+w_sub"
STREAM_URL_REGEX = re.compile(
    r"#EXT-X-STREAM-INF:BANDWIDTH=\d+,AVERAGE-BANDWIDTH=\d+,CODECS=\"(?!jpeg)[^\"]+\",RESOLUTION=\d+x\d+\n(.+)"
)

QUALITY_MAP = {
    0: "LOW",  # AAC
    1: "HIGH",  # AAC
    2: "LOSSLESS",  # CD Quality
    3: "HI_RES_LOSSLESS",  # HiRes FLAC
}


def _required_text(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AuthenticationError("Tidal returned an invalid login response.")
    return value


def _token_expiry(data: dict) -> float:
    seconds = data.get("expires_in")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise AuthenticationError("Tidal returned an invalid token expiry.")
    return time.time() + seconds


class TidalClient(Client):
    """TidalClient."""

    source = "tidal"
    max_quality = 3

    def __init__(self, config: Config):
        self.logged_in = False
        self.global_config = config
        self.config = config.session.tidal
        self.rate_limiter = self.get_rate_limiter(
            config.session.downloads.requests_per_minute,
        )
        self._pkce_verifier: str | None = None
        self._pkce_unique_key: str | None = None

    async def login(self):
        self.logged_in = False
        self.session = await self.get_session(
            verify_ssl=self.global_config.session.downloads.verify_ssl
        )
        c = self.config
        if not c.access_token:
            raise AuthenticationError("Access token not found in config.")
        try:
            expiry = float(c.token_expiry)
            if not math.isfinite(expiry):
                raise ValueError
        except (TypeError, ValueError):
            raise AuthenticationError("Tidal session invalid. Sign in again.") from None

        if expiry - time.time() < 86400:  # 1 day
            await self._refresh_access_token()
        else:
            await self._login_by_access_token(c.access_token, c.user_id)

        self.logged_in = True

    async def get_metadata(self, item_id: str, media_type: str) -> dict:
        """Send a request to the api for information.

        :param item_id:
        :type item_id: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :rtype: dict
        """
        assert media_type in (
            "track",
            "album",
            "playlist",
            "video",
            "artist",
        ), media_type

        url = f"{media_type}s/{item_id}"
        item = await self._api_request(url)
        if media_type in ("playlist", "album"):
            # TODO: move into new method and make concurrent
            resp = await self._api_request(f"{url}/items")
            tracks_left = item["numberOfTracks"]
            if tracks_left > 100:
                offset = 0
                while tracks_left > 0:
                    offset += 100
                    tracks_left -= 100
                    items_resp = await self._api_request(
                        f"{url}/items", {"offset": offset}
                    )
                    resp["items"].extend(items_resp["items"])

            item["tracks"] = [item["item"] for item in resp["items"]]
        elif media_type == "artist":
            logger.debug("filtering eps")
            album_resp, ep_resp = await asyncio.gather(
                self._api_request(f"{url}/albums"),
                self._api_request(f"{url}/albums", params={"filter": "EPSANDSINGLES"}),
            )

            item["albums"] = album_resp["items"]
            item["albums"].extend(ep_resp["items"])
        elif media_type == "track":
            try:
                resp = await self._api_request(
                    f"tracks/{item_id!s}/lyrics", base="https://tidal.com/v1"
                )

                # Use unsynced lyrics for MP3, synced for others (FLAC, OPUS, etc)
                if (
                    self.global_config.session.conversion.enabled
                    and self.global_config.session.conversion.codec.upper() == "MP3"
                ):
                    item["lyrics"] = resp.get("lyrics") or ""
                else:
                    item["lyrics"] = resp.get("subtitles") or resp.get("lyrics") or ""
            except TypeError as e:
                logger.warning(f"Failed to get lyrics for {item_id}: {e}")

        logger.debug(item)
        return item

    async def search(self, media_type: str, query: str, limit: int = 100) -> list[dict]:
        """Search for a query.

        :param query:
        :type query: str
        :param media_type: track, album, playlist, or video.
        :type media_type: str
        :param limit: max is 100
        :type limit: int
        :rtype: dict
        """
        params = {
            "query": query,
            "limit": limit,
        }
        assert media_type in ("album", "track", "playlist", "video", "artist")
        resp = await self._api_request(f"search/{media_type}s", params=params)
        if len(resp["items"]) > 1:
            return [resp]
        return []

    async def get_downloadable(self, track_id: str, quality: int):
        params = {
            "audioquality": QUALITY_MAP[quality],
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        resp = await self._api_request(
            f"tracks/{track_id}/playbackinfo",
            params,
            headers={"x-tidal-token": self._active_client_id()},
        )
        logger.debug(resp)
        try:
            manifest = json.loads(base64.b64decode(resp["manifest"]).decode("utf-8"))
        except KeyError:
            raise Exception(resp["userMessage"])
        except JSONDecodeError:
            logger.warning(
                f"Failed to get manifest for {track_id}. Retrying with lower quality."
            )
            return await self.get_downloadable(track_id, quality - 1)

        logger.debug(manifest)
        enc_key = manifest.get("keyId")
        if manifest.get("encryptionType") == "NONE":
            enc_key = None
        return TidalDownloadable(
            self.session,
            url=manifest["urls"][0],
            codec=manifest["codecs"],
            encryption_key=enc_key,
            restrictions=manifest.get("restrictions"),
        )

    async def get_video_file_url(self, video_id: str) -> str:
        """Get the HLS video stream url.

        The stream is downloaded using ffmpeg for now.

        :param video_id:
        :type video_id: str
        :rtype: str
        """
        params = {
            "videoquality": "HIGH",
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
        }
        resp = await self._api_request(
            f"videos/{video_id}/playbackinfopostpaywall", params=params
        )
        manifest = json.loads(base64.b64decode(resp["manifest"]).decode("utf-8"))
        async with self.session.get(manifest["urls"][0]) as resp:
            available_urls = await resp.json()
        available_urls.encoding = "utf-8"

        # Highest resolution is last
        *_, last_match = STREAM_URL_REGEX.finditer(available_urls.text)

        return last_match.group(1)

    # ---------- Login Utilities ---------------

    async def _session_info(self, token: str) -> tuple[object, str]:
        headers = {"authorization": f"Bearer {token}"}
        async with self.session.get(f"{BASE}/sessions", headers=headers) as resp:
            if resp.status in (401, 403):
                raise AuthenticationError("Tidal session invalid or expired.")
            if resp.status == 429 or resp.status >= 500:
                raise ConnectionError("Tidal login service unavailable.")
            if resp.status != 200:
                raise AuthenticationError("Tidal login failed.")
            data = await resp.json()
        if not isinstance(data, dict):
            raise AuthenticationError("Tidal returned an invalid login response.")
        user_id = data.get("userId")
        country_code = data.get("countryCode")
        if not user_id or isinstance(user_id, bool):
            raise AuthenticationError("Tidal returned an invalid user.")
        if not isinstance(country_code, str) or not country_code:
            raise AuthenticationError("Tidal returned an invalid login response.")
        return user_id, country_code

    async def _login_by_access_token(self, token: str, user_id: str):
        """Login using the access token.

        Used after the initial authorization.

        :param token: access token
        :param user_id: To verify that the user is correct
        """
        remote_user_id, country_code = await self._session_info(token)
        if str(remote_user_id) != str(user_id):
            raise AuthenticationError("Tidal session belongs to a different user.")

        c = self.config
        c.user_id = remote_user_id
        c.country_code = country_code
        c.access_token = token
        self._update_authorization_from_config()

    def _get_pkce_login_link(self) -> str:
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        unique_key = secrets.token_hex(8)
        self._pkce_verifier = verifier
        self._pkce_unique_key = unique_key
        params = {
            "response_type": "code",
            "redirect_uri": PKCE_REDIRECT_URI,
            "client_id": PKCE_CLIENT_ID,
            "lang": "EN",
            "appMode": "android",
            "client_unique_key": unique_key,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "restrict_signup": "true",
        }
        return f"{PKCE_AUTHORIZE_URL}?{urlencode(params)}"

    async def _exchange_pkce_code(self, redirect_url: str) -> dict:
        if not self._pkce_verifier or not self._pkce_unique_key:
            raise AuthenticationError("Start Tidal login again.")
        parsed = urlsplit(redirect_url)
        code = parse_qs(parsed.query).get("code")
        if parsed.scheme != "https" or not code or not code[0].strip():
            raise AuthenticationError("Tidal login link was invalid. Try again.")
        if not hasattr(self, "session"):
            self.session = await self.get_session(
                verify_ssl=self.global_config.session.downloads.verify_ssl
            )
        data = {
            "code": code[0],
            "client_id": PKCE_CLIENT_ID,
            "grant_type": "authorization_code",
            "redirect_uri": PKCE_REDIRECT_URI,
            "scope": PKCE_SCOPE,
            "code_verifier": self._pkce_verifier,
            "client_unique_key": self._pkce_unique_key,
        }
        resp = await self._api_post(f"{AUTH_URL}/token", data)
        access = _required_text(resp, "access_token")
        refresh = _required_text(resp, "refresh_token")
        expiry = _token_expiry(resp)
        user_id, country_code = await self._session_info(access)
        return {
            "user_id": user_id,
            "country_code": country_code,
            "access_token": access,
            "refresh_token": refresh,
            "token_expiry": expiry,
        }

    def _active_client_id(self) -> str:
        if self.config.auth_type == "pkce":
            return PKCE_CLIENT_ID
        return CLIENT_ID

    def _update_authorization_from_config(self):
        self.session.headers.update(
            {"authorization": f"Bearer {self.config.access_token}"},
        )

    async def _refresh_access_token(self):
        """Refresh the access token given a refresh token.

        The access token expires in a week, so it must be refreshed.
        Requires a refresh token.
        """
        if self.config.auth_type == "pkce":
            data = {
                "client_id": PKCE_CLIENT_ID,
                "client_secret": PKCE_CLIENT_SECRET,
                "refresh_token": self.config.refresh_token,
                "grant_type": "refresh_token",
            }
            resp = await self._api_post(f"{AUTH_URL}/token", data)
        else:
            data = {
                "client_id": CLIENT_ID,
                "refresh_token": self.config.refresh_token,
                "grant_type": "refresh_token",
                "scope": "r_usr+w_usr+w_sub",
            }
            resp = await self._api_post(f"{AUTH_URL}/token", data, AUTH)

        c = self.config
        access = _required_text(resp, "access_token")
        refresh = (
            _required_text(resp, "refresh_token")
            if resp.get("refresh_token") is not None
            else c.refresh_token
        )
        c.access_token = access
        c.refresh_token = refresh
        c.token_expiry = _token_expiry(resp)
        self._update_authorization_from_config()

        file_config = self.global_config.file
        file_config.tidal.access_token = access
        file_config.tidal.refresh_token = refresh
        file_config.tidal.token_expiry = c.token_expiry
        file_config.set_modified()

    # ---------- API Request Utilities ---------------

    async def _api_post(self, url, data, auth: aiohttp.BasicAuth | None = None) -> dict:
        """Post to the Tidal API."""
        async with self.rate_limiter:
            async with self.session.post(url, data=data, auth=auth) as resp:
                status = resp.status
                try:
                    body = await resp.json()
                except Exception:
                    body = None
        if status in (401, 403) or (
            isinstance(body, dict) and body.get("error") == "access_denied"
        ):
            raise AuthenticationError("Tidal login denied.")
        if status == 429 or status >= 500:
            raise ConnectionError("Tidal login service unavailable.")
        if status != 200 or not isinstance(body, dict):
            raise AuthenticationError("Tidal login failed.")
        return body

    async def _api_request(
        self, path: str, params=None, base: str = BASE, headers=None
    ) -> dict:
        """Handle Tidal API requests.

        :param path:
        :type path: str
        :param params:
        :rtype: dict
        """
        if params is None:
            params = {}

        params["countryCode"] = self.config.country_code
        params["limit"] = 100

        request_options = {"params": params}
        if headers is not None:
            request_options["headers"] = headers
        async with self.rate_limiter:
            async with self.session.get(f"{base}/{path}", **request_options) as resp:
                if resp.status == 404:
                    logger.warning("TIDAL: track not found", resp)
                    raise NonStreamableError("TIDAL: Track not found")
                resp.raise_for_status()
                return await resp.json()
