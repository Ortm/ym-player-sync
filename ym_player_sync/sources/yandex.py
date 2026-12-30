"""Yandex Music playlist source (requests + pycryptodome only).

Metadata (playlist, tracks) goes through api.music.yandex.net like the
public MarshalX/yandex-music-api client. File downloads use the newer
official-client flow from llistochek/yandex-music-downloader:
signed ``GET /get-file-info`` -> encrypted ``encraw`` transport URLs ->
AES-CTR decryption.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import random
import re
import time
from pathlib import Path
from typing import Any

import requests
from Crypto.Cipher import AES
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..models import PlaylistInfo, Track, Variant
from . import AuthError, SourceError, SubstitutedTrackError

API_BASES = (
    "https://api.music.yandex.net",
    "https://api.music.yandex.ru",
    "https://api.music.yandex.com",
)
# Impersonate the desktop app: Yandex serves it real files without an active
# Plus, while the Android identity gets a promo clip.
# shortcut: hardcoded desktop version, update it if Yandex deprecates it.
CLIENT_HEADER = "YandexMusicDesktopAppWindows/5.133.2"
CLIENT_HEADERS = {
    "X-Yandex-Music-Client": CLIENT_HEADER,
    "X-Yandex-Music-Frontend": "new",
    "X-Yandex-Music-Without-Invocation-Info": "1",
}

# HMAC key of the official desktop app (matching CLIENT_HEADER).
SIGN_KEY = "kzqU4XhfCaY6B6JTHODeq5"

# get-file-info may answer with a promo clip (wrong trackId) a few times
# before giving the real track; retry like YandexMusicBetaMod does.
FILE_INFO_ATTEMPTS = 10
FILE_INFO_RETRY_DELAY = 0.15

# quality tier -> get-file-info quality value
QUALITY_VALUES = {"lossless": "lossless", "high": "nq", "low": "lq"}

# requested tier -> tiers to try, best first (lossless needs Plus/Premium;
# a denied tier falls back to the next lower one per track)
QUALITY_FALLBACK = {
    "lossless": ("lossless", "high", "low"),
    "high": ("high", "low"),
    "low": ("low",),
}
FILE_CODECS = "flac,flac-mp4,mp3,aac,he-aac,aac-mp4,he-aac-mp4"

# Media (stream-host) downloads get a longer timeout than API calls, and
# each URL is retried — one stalled host must not kill a whole sync.
DOWNLOAD_TIMEOUT = 60
DOWNLOAD_ATTEMPTS = 3

# Cover art pixel size requested for embedding (the URI template's "%%"
# placeholder); 400x400 is enough for a player screen and a TUI.
COVER_SIZE = "400x400"

# server codec -> output file extension (container decides)
CONTAINER_EXTENSIONS = {
    "flac": "flac",
    "flac-mp4": "m4a",
    "mp3": "mp3",
    "aac": "m4a",
    "he-aac": "m4a",
    "aac-mp4": "m4a",
    "he-aac-mp4": "m4a",
}

# music.yandex.ru/users/<user>/playlists/<kind>
_RE_USER_PLAYLIST = re.compile(r"music\.yandex\.[a-z]+/users/([^/]+)/playlists/(\d+)")
# music.yandex.ru/users/<user>/tracks ("Liked" collection page)
_RE_LIKES_URL = re.compile(r"music\.yandex\.[a-z]+/users/([^/?#]+)/tracks")
# music.yandex.ru/playlists/<uid>.<uuid> (share links, e.g. .../playlists/lk.<uuid>)
_RE_SHARE_PLAYLIST = re.compile(r"music\.yandex\.[a-z]+/playlists/([A-Za-z0-9_.-]+)")
# music.yandex.ru/playlist/<uuid> (public share links)
_RE_UUID_PLAYLIST = re.compile(r"music\.yandex\.[a-z]+/playlist/([0-9a-f-]+)")


def parse_playlist_url(url: str) -> tuple[str, str]:
    """Return ("user", "login/kind"), ("likes", "login") or ("uuid", "<id>")."""
    m = _RE_USER_PLAYLIST.search(url)
    if m:
        return ("user", f"{m.group(1)}/{m.group(2)}")
    m = _RE_LIKES_URL.search(url)
    if m:
        return ("likes", m.group(1))
    m = _RE_SHARE_PLAYLIST.search(url)
    if m:
        return ("uuid", m.group(1))
    m = _RE_UUID_PLAYLIST.search(url)
    if m:
        return ("uuid", m.group(1))
    raise ValueError(
        "unsupported playlist URL (expected "
        "music.yandex.ru/users/<login>/playlists/<kind>, "
        "music.yandex.ru/users/<login>/tracks, "
        "music.yandex.ru/playlists/<uid>.<uuid> or "
        "music.yandex.ru/playlist/<uuid>)"
    )


def sign_file_info_params(params: dict[str, Any], timestamp: int | None = None) -> dict[str, Any]:
    """HMAC-sign get-file-info params (signed copy returned).

    The server requires ``ts`` FIRST in the signed message:
    ``ts + trackId + quality + codecs + transports`` (commas stripped).
    Wrong field order → 403 ``not-allowed``, same as having no rights.
    """
    ts = timestamp if timestamp is not None else int(time.time())
    ordered = {"ts": ts, **{k: v for k, v in params.items() if k != "ts"}}
    message = "".join(str(v) for v in ordered.values()).replace(",", "")
    digest = hmac.new(SIGN_KEY.encode(), message.encode(), hashlib.sha256).digest()
    ordered["sign"] = base64.b64encode(digest).decode()[:-1]
    return ordered


def decrypt_data(data: bytes, key: str) -> bytes:
    """AES-CTR decrypt an encraw transport payload."""
    aes = AES.new(key=bytes.fromhex(key), nonce=bytes(12), mode=AES.MODE_CTR)
    return aes.decrypt(data)


def _int_or_none(value: Any) -> int | None:
    """API numbers arrive as ints, strings or missing — normalize."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class YandexSource:
    """PlaylistSource backed by api.music.yandex.net."""

    def __init__(self, token: str = "", timeout: int = 15) -> None:
        self.session = requests.Session()
        # Transient network blips (DNS, resets, 5xx) are retried with
        # backoff instead of failing the whole sync.
        retry = Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.mount("http://", HTTPAdapter(max_retries=retry))
        self.session.headers.update(CLIENT_HEADERS)
        if token:
            self.session.headers["Authorization"] = f"OAuth {token}"
        self.timeout = timeout
        self.api_base = API_BASES[0]  # updated to whichever mirror answers

    def set_token(self, token: str) -> None:
        self.session.headers.update(CLIENT_HEADERS)
        self.session.headers["Authorization"] = f"OAuth {token}"

    # -- low-level ----------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        # If one API host is unreachable from this network (DNS/SNI
        # blocking, broken IPv6, outage), fail over to the next mirror.
        last_error: SourceError | None = None
        for base in API_BASES:
            try:
                resp = self.session.request(
                    method, f"{base}{path}", timeout=self.timeout, **kwargs
                )
            except requests.ConnectionError as e:
                last_error = SourceError(f"cannot reach {base}: {e.__class__.__name__}")
                continue
            except requests.Timeout as e:
                last_error = SourceError(f"{base} timed out: {e.__class__.__name__}")
                continue
            if resp.status_code == 401:
                raise AuthError(
                    "Yandex rejected the token (401) — check YM_TOKEN / config token"
                )
            if resp.status_code == 404:
                from . import NotFoundError

                raise NotFoundError(f"not found: {path}")
            if resp.status_code >= 400:
                raise SourceError(
                    f"Yandex API error {resp.status_code}: {resp.text[:200]}"
                )
            data = resp.json()
            self.api_base = base  # remember the working mirror
            return data.get("result", data) if isinstance(data, dict) else data
        raise SourceError(
            "no Yandex Music API host reachable (tried "
            f"{', '.join(API_BASES)}) — check your connection, DNS, or VPN "
            f"and try again ({last_error})"
        ) from last_error

    # -- PlaylistSource ------------------------------------------------
    def fetch_playlist(self, url: str) -> PlaylistInfo:
        kind, ref = parse_playlist_url(url)
        if kind == "user":
            login, playlist_kind = ref.split("/")
            data = self._request("GET", f"/users/{login}/playlists/{playlist_kind}")
            return self._playlist_info(data)
        if kind == "likes":
            # "Liked" collection: tracks live under library.tracks.
            data = self._request("GET", f"/users/{ref}/likes/tracks")
            library = data.get("library", data) if isinstance(data, dict) else {}
            return PlaylistInfo(
                title="Мне нравится",
                owner=ref,
                track_keys=self._track_keys(library.get("tracks") or []),
            )
        return self._fetch_shared(ref)

    @staticmethod
    def _track_keys(entries: list) -> list[str]:
        """Keys out of playlist entries in either API shape.

        The likes collection returns flat ``{id, albumId}`` entries, while
        playlists and share links wrap the track: ``{id, timestamp, track:
        {...}}`` with the album id only under the nested track's
        ``albums[0].id``.
        """
        keys = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item = entry.get("track")
            if not isinstance(item, dict):
                item = entry
            track_id = item.get("id")
            album_id = item.get("albumId")
            if album_id is None:
                albums = item.get("albums") or []
                if albums and isinstance(albums[0], dict):
                    album_id = albums[0].get("id")
            if track_id is not None and album_id is not None:
                keys.append(f"{track_id}:{album_id}")
        return keys

    @classmethod
    def _playlist_info(cls, data: dict) -> PlaylistInfo:
        return PlaylistInfo(
            title=data.get("title", "?"),
            owner=(data.get("owner") or {}).get("login", "?"),
            track_keys=cls._track_keys(data.get("tracks") or []),
        )

    def _fetch_shared(self, ref: str) -> PlaylistInfo:
        # Share links look like lk.<uuid>; the API sometimes wants the
        # full id, sometimes the bare uuid — try both.
        candidates = [ref]
        bare = ref.rsplit(".", 1)[-1]
        if bare != ref:
            candidates.append(bare)
        data = None
        error: SourceError | None = None
        for candidate in candidates:
            try:
                data = self._request("GET", f"/playlist/{candidate}")
                break
            except AuthError:
                raise
            except SourceError as e:
                error = e
        if data is None:
            if error is not None and "451" in str(error):
                raise SourceError(
                    "Yandex blocked this shared playlist in your region "
                    "(HTTP 451). Open the playlist while logged into "
                    "Yandex Music in your browser and use the canonical "
                    "URL instead: "
                    "music.yandex.ru/users/<your-login>/playlists/<number>"
                ) from error
            raise error if error else SourceError(f"playlist not found: {ref}")
        info = self._playlist_info(data)
        if info.track_keys:
            return info
        # Share responses sometimes come back without tracks (e.g. the
        # "Liked" playlist) — refetch in the owner's context, which carries
        # the full track list.
        owner = data.get("owner") or {}
        user = owner.get("login") or owner.get("uid") or owner.get("id")
        playlist_kind = data.get("kind")
        if user and playlist_kind:
            try:
                full = self._request("GET", f"/users/{user}/playlists/{playlist_kind}")
                refetched = self._playlist_info(full)
                if refetched.track_keys:
                    return refetched
            except SourceError:
                pass
        return info

    @staticmethod
    def _track(item: dict) -> Track:
        """A Track plus the album metadata its tags are written from.

        Everything a player displays (artist, title, album, year, track
        number, cover) is in this response, and nothing else is: the
        download itself only yields audio bytes.
        """
        artists = [
            a.get("name", "") for a in item.get("artists") or [] if a.get("name")
        ]
        tid = item.get("id")
        albums = item.get("albums") or []
        album = albums[0] if albums else {}
        position = album.get("trackPosition") or {}
        return Track(
            key=f"{tid}:{album.get('id', 0)}",
            title=item.get("title", f"track-{tid}"),
            artists=artists,
            duration_ms=item.get("durationMs") or 0,
            album=album.get("title", ""),
            album_artists=[
                a.get("name", "") for a in album.get("artists") or [] if a.get("name")
            ],
            year=_int_or_none(album.get("year")),
            track_number=_int_or_none(position.get("index")),
            disc_number=_int_or_none(position.get("volume")),
            cover_uri=album.get("coverUri") or item.get("coverUri") or "",
        )

    def fetch_tracks(self, keys: list[str]) -> list[Track]:
        tracks: list[Track] = []
        for i in range(0, len(keys), 100):
            chunk = keys[i : i + 100]
            result = self._request(
                "POST",
                "/tracks",
                data=[("track-ids", k) for k in chunk] + [("with-positions", "True")],
            )
            items = result if isinstance(result, list) else [result]
            for item in items:
                if item.get("available") is False:
                    continue  # region-locked / removed
                tracks.append(self._track(item))
        return tracks

    def pick_variant(self, track: Track, quality: str) -> Variant:
        """Ask get-file-info for the track at the requested tier. The
        server replies with the actual codec/bitrate/URLs, so estimates
        built from the result are exact, not guessed."""
        try:
            quality_value = QUALITY_VALUES[quality]
        except KeyError:
            raise ValueError(f"unknown quality: {quality!r}")
        track_id = track.key.split(":")[0]
        params = sign_file_info_params(
            {
                "trackId": track_id,
                "quality": quality_value,
                "codecs": FILE_CODECS,
                "transports": "encraw",
            }
        )
        for attempt in range(FILE_INFO_ATTEMPTS):
            try:
                result = self._request("GET", "/get-file-info", params=params)
            except SourceError as e:
                if "not-allowed" in str(e) or " 403" in str(e):
                    raise SourceError(
                        f"Yandex denied the file download for {track.name} "
                        f"({quality}, 403 not-allowed): the token's account has "
                        "no file-download rights — usually no active Yandex "
                        "Plus/Premium (web playback still works, API file URLs "
                        "don't). Original error: "
                        f"{str(e)[:150]}"
                    ) from e
                raise
            info = result.get("downloadInfo", result) if isinstance(result, dict) else {}
            served_id = info.get("trackId")
            if served_id is None or str(served_id) == track_id:
                break
            if attempt + 1 < FILE_INFO_ATTEMPTS:
                time.sleep(FILE_INFO_RETRY_DELAY)
        else:
            # Last answer was still a promo clip (a re-released track keeps
            # trackId and only changes realId).
            raise SubstitutedTrackError(
                f"Yandex offered another recording (track {served_id}) instead "
                f"of {track.name} — it does this with a promo clip when the "
                "account has no active Yandex Plus"
            )
        codec = info.get("codec", "mp3")
        try:
            extension = CONTAINER_EXTENSIONS[codec]
        except KeyError:
            raise SourceError(f"unknown codec in file info: {codec!r}")
        urls = info.get("urls") or []
        if not urls:
            raise SourceError("get-file-info returned no download URLs")
        raw_bitrate = info.get("bitrate") or 0
        try:
            raw_bitrate = int(raw_bitrate)
        except (TypeError, ValueError):
            raw_bitrate = 0
        if raw_bitrate > 10_000:
            # Some responses report bits/s (e.g. 320000) instead of
            # kbit/s (320) — normalize so estimates stay in range.
            raw_bitrate //= 1000
        if raw_bitrate <= 0:
            # Unknown bitrate must not estimate as 0 bytes, otherwise a
            # max_total_mb cap treats the track as free and never stops.
            # Fall back to a conservative per-codec default (over-estimate
            # stops early rather than over-downloading).
            raw_bitrate = 900 if codec.startswith("flac") else 320
        return Variant(
            codec=codec,
            bitrate_kbps=raw_bitrate,
            extension=extension,
            urls=list(urls),
            decrypt_key=info.get("key"),
        )

    def download(self, track: Track, variant: Variant, dest: Path) -> int:
        data = self._retrieve_with_fallback(track, variant.urls)
        if variant.decrypt_key:
            data = decrypt_data(data, variant.decrypt_key)
        if dest.suffix.lower() == ".flac" and variant.extension != "flac":
            # Player-incompatible container (e.g. .m4a) -> FLAC.
            from ..audio import transcode_to_flac

            data = transcode_to_flac(data, variant.extension)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        return len(data)

    def fetch_cover(self, track: Track) -> bytes | None:
        """Album cover bytes, or None when there is none / the fetch fails.

        Covers come from the public avatar CDN (the same one the web player
        uses), so this needs no signing. It is best-effort by design: a
        missing cover must never fail a download, and the next run retries
        it because the file still shows up as untagged.
        """
        url = track.cover_url(COVER_SIZE)
        if not url:
            return None
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
        except requests.RequestException:
            return None
        return resp.content or None

    def _retrieve_with_fallback(self, track: Track, urls: list[str]) -> bytes:
        """Fetch from shuffled URLs, retrying stalled hosts with backoff."""
        candidates = list(urls)
        random.shuffle(candidates)
        last_error = "no download URLs" if not candidates else ""
        for url in candidates:
            host = url.split("/")[2] if "/" in url else url
            for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
                try:
                    return self._retrieve(url)
                except requests.RequestException as e:
                    last_error = f"{host}: {e.__class__.__name__}"
                    time.sleep(2 * attempt)
        raise SourceError(f"download failed for {track.name}: {last_error}")

    def _retrieve(self, url: str) -> bytes:
        with self.session.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT) as resp:
            resp.raise_for_status()
            chunks = [c for c in resp.iter_content(1 << 20) if c]
        return b"".join(chunks)

    # -- extra ----------------------------------------------------------
    def account_login(self) -> str:
        data = self._request("GET", "/account/status")
        return data.get("account", {}).get("login", "?")
