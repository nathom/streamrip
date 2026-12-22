import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from xml.etree import ElementTree

import aiohttp

from ..config import Config
from ..exceptions import AuthenticationError, NonStreamableError
from .client import Client
from .downloadable import TidalDashDownloadable, TidalDownloadable, format_dash_number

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
_ALLOWED_CODECS = ("flac", "mqa", "aac", "mp4a.40.2")
_SUPPORTED_MANIFEST_TYPES = (
    "application/json",
    "application/vnd.tidal.bts",
    "application/vnd.tidal.emu",
    "application/dash+xml",
)
_DASH_MAX_SEGMENTS = 10_000
_DASH_FORBIDDEN = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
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


def _validate_media_url(value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError
    if "@" in parsed.netloc:
        raise ValueError


def _dash_local_name(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _dash_elements(
    element: ElementTree.Element, name: str
) -> list[ElementTree.Element]:
    return [node for node in element.iter() if _dash_local_name(node.tag) == name]


def _dash_direct_children(
    element: ElementTree.Element, name: str
) -> list[ElementTree.Element]:
    return [node for node in list(element) if _dash_local_name(node.tag) == name]


def _dash_path(
    root: ElementTree.Element, target: ElementTree.Element
) -> list[ElementTree.Element]:
    if root is target:
        return [root]
    for child in list(root):
        path = _dash_path(child, target)
        if path:
            return [root, *path]
    return []


def _parse_dash_manifest(raw: str) -> dict:
    if len(raw) > 1_000_000 or _DASH_FORBIDDEN.search(raw):
        raise NonStreamableError("Tidal returned an invalid playback manifest.")
    try:
        root = ElementTree.fromstring(raw)
    except (ElementTree.ParseError, ValueError, RecursionError):
        raise NonStreamableError(
            "Tidal returned an invalid playback manifest."
        ) from None
    if _dash_local_name(root.tag) != "MPD":
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    if _dash_elements(root, "ContentProtection"):
        raise NonStreamableError("Tidal returned unsupported manifest protection.")
    representations = _dash_elements(root, "Representation")
    if len(representations) != 1:
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    representation = representations[0]
    templates = _dash_elements(representation, "SegmentTemplate")
    if not templates:
        templates = _dash_elements(root, "SegmentTemplate")
    if len(templates) != 1:
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    template = templates[0]
    timelines = _dash_elements(template, "SegmentTimeline")
    if len(timelines) != 1:
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    initialization = template.get("initialization")
    media = template.get("media")
    if (
        not isinstance(initialization, str)
        or not initialization.strip()
        or not isinstance(media, str)
        or not media.strip()
    ):
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    try:
        start_number = int(template.get("startNumber", "1"))
    except (TypeError, ValueError):
        raise NonStreamableError(
            "Tidal returned an invalid playback manifest."
        ) from None
    if start_number < 0:
        raise NonStreamableError("Tidal returned an invalid playback manifest.")
    try:
        sample_media = format_dash_number(media.strip(), start_number)
    except (TypeError, ValueError):
        raise NonStreamableError(
            "Tidal returned an invalid playback manifest."
        ) from None
    if sample_media == media.strip() or "$" in sample_media:
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    segments = _dash_direct_children(timelines[0], "S")
    if not segments:
        raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    segments_count = 0
    for segment in segments:
        try:
            repeat = int(segment.get("r", "0"))
        except (TypeError, ValueError):
            raise NonStreamableError(
                "Tidal returned an invalid playback manifest."
            ) from None
        if repeat < 0:
            raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
        segments_count += repeat + 1
        if segments_count > _DASH_MAX_SEGMENTS:
            raise NonStreamableError("Tidal returned an unsupported DASH manifest.")
    path = _dash_path(root, representation) or [root, representation]
    codec = representation.get("codecs")
    if not isinstance(codec, str) or not codec.strip():
        for node in path:
            if _dash_local_name(node.tag) == "AdaptationSet":
                codec = node.get("codecs")
                break
    if not isinstance(codec, str) or not codec.strip():
        raise NonStreamableError("Tidal returned an invalid playback manifest.")
    codec = codec.strip().lower()
    if codec not in _ALLOWED_CODECS:
        raise NonStreamableError("Tidal returned an unsupported audio codec.")
    base = ""
    for node in path:
        bases = _dash_direct_children(node, "BaseURL")
        if bases and bases[0].text and bases[0].text.strip():
            base = urljoin(base, bases[0].text.strip())
    try:
        initialization_url = urljoin(base, initialization.strip())
        media_template = urljoin(base, media.strip()) if base else media.strip()
        sample_url = format_dash_number(media_template, start_number)
        _validate_media_url(initialization_url)
        _validate_media_url(sample_url)
    except (TypeError, ValueError):
        raise NonStreamableError(
            "Tidal returned an invalid playback manifest."
        ) from None
    return {
        "kind": "dash",
        "initialization": initialization_url,
        "media_template": media_template,
        "start_number": start_number,
        "segments_count": segments_count,
        "codec": codec,
    }


def _audio_manifest(resp: dict) -> dict:
    if "manifest" not in resp:
        raise NonStreamableError("Tidal playback manifest missing.")
    try:
        raw = base64.b64decode(resp["manifest"], validate=True).decode("utf-8-sig")
        mime = resp.get("manifestMimeType")
        if mime is not None and mime not in _SUPPORTED_MANIFEST_TYPES:
            raise NonStreamableError("Tidal returned an unsupported manifest type.")
        if mime == "application/dash+xml":
            if not raw.lstrip().startswith("<"):
                raise NonStreamableError("Tidal returned an invalid playback manifest.")
            return _parse_dash_manifest(raw)
        if raw.lstrip().startswith("<"):
            raise NonStreamableError("Tidal returned an unsupported XML manifest.")
        manifest = json.loads(raw)
        if not isinstance(manifest, dict):
            raise ValueError
        if manifest.get("restrictions"):
            raise NonStreamableError("Tidal playback denied by manifest restrictions.")
        urls = manifest.get("urls")
        if not isinstance(urls, list) or not urls or not isinstance(urls[0], str):
            raise ValueError
        _validate_media_url(urls[0])
        codec = manifest.get("codecs")
        if not isinstance(codec, str) or not codec:
            raise ValueError
        if codec.lower() not in _ALLOWED_CODECS:
            raise NonStreamableError("Tidal returned an unsupported audio codec.")
        return {**manifest, "kind": "direct"}
    except (TypeError, ValueError, binascii.Error, RecursionError):
        pass
    raise NonStreamableError("Tidal returned an invalid playback manifest.")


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
        if not isinstance(resp, dict):
            raise NonStreamableError("Tidal returned invalid playback data.")
        if resp.get("restrictions") or resp.get("status") == 403:
            raise NonStreamableError("Tidal playback denied.")
        manifest = _audio_manifest(resp)
        if manifest["kind"] == "dash":
            return TidalDashDownloadable(
                self.session,
                initialization=manifest["initialization"],
                media_template=manifest["media_template"],
                start_number=manifest["start_number"],
                segments_count=manifest["segments_count"],
                codec=manifest["codec"],
                restrictions=manifest.get("restrictions"),
            )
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
