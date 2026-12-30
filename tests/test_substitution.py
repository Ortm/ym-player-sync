"""No active Plus: the API swaps a promo clip in for every track."""

from types import SimpleNamespace

import pytest

from ym_player_sync import cli
from ym_player_sync.models import DesiredTrack, PlaylistInfo, Track, Variant
from ym_player_sync.sources import SourceError, SubstitutedTrackError
from ym_player_sync.sources.yandex import YandexSource
from ym_player_sync.sync import sync_cache

TRACK = Track(key="123:456", title="Song", artists=["Artist"], duration_ms=180_000)


def _source(**info):
    src = YandexSource(token="x")
    payload = {"codec": "mp3", "bitrate": 192, "urls": ["http://a"], **info}
    src._request = lambda *a, **kw: {"downloadInfo": payload}  # type: ignore
    return src


def test_pick_variant_rejects_another_track(monkeypatch):
    sleeps = []
    monkeypatch.setattr("ym_player_sync.sources.yandex.time.sleep", sleeps.append)
    with pytest.raises(SubstitutedTrackError, match="Plus"):
        _source(trackId="999", realId="999").pick_variant(TRACK, "lossless")
    assert len(sleeps) == 9


def test_pick_variant_retries_past_promo_clip(monkeypatch):
    sleeps = []
    monkeypatch.setattr("ym_player_sync.sources.yandex.time.sleep", sleeps.append)
    src = YandexSource(token="x")
    responses = iter(
        [
            {"downloadInfo": {"trackId": "999", "codec": "mp3", "urls": ["http://ad"]}},
            {"downloadInfo": {"trackId": "123", "codec": "mp3", "urls": ["http://real"]}},
        ]
    )
    src._request = lambda *a, **kw: next(responses)  # type: ignore
    variant = src.pick_variant(TRACK, "high")
    assert variant.urls == ["http://real"]
    assert len(sleeps) == 1


@pytest.mark.parametrize("track_id", ["123", 123])
def test_pick_variant_accepts_a_rerelease(track_id):
    # a re-released track keeps trackId; only realId points elsewhere
    variant = _source(trackId=track_id, realId="777").pick_variant(TRACK, "lossless")
    assert variant.urls == ["http://a"]


@pytest.mark.parametrize(
    "error", [SubstitutedTrackError("promo clip"), SourceError("denied, not-allowed")]
)
def test_download_without_plus_leaves_the_cache_alone(tmp_path, monkeypatch, error):
    cache = tmp_path / "music"
    cache.mkdir()
    song = cache / "001-Song - Artist.flac"
    song.write_bytes(b"real music")

    def refuse(track, quality):
        raise error

    source = SimpleNamespace(
        fetch_playlist=lambda url: PlaylistInfo("Liked", "me", [TRACK.key]),
        fetch_tracks=lambda keys: [TRACK],
        pick_variant=refuse,
        account_login=lambda: "me",
    )
    monkeypatch.setattr(cli, "_source_for", lambda config: source)
    config = SimpleNamespace(
        playlist_url="", quality="lossless", max_tracks=None, max_total_mb=None,
        output_dir=cache, player_dir=tmp_path / "player", workers=1, tags=False,
        filename_template="{position:0{width}d}-{title} - {artists}.{ext}",
    )
    assert cli.cmd_download(config, dry_run=False) == 1
    assert song.read_bytes() == b"real music"


def test_changed_encoding_is_downloaded_again(tmp_path):
    # same name and extension, but the cached bytes are another encoding
    def queue(bitrate):
        variant = Variant(codec="mp3", bitrate_kbps=bitrate, extension="mp3")
        return [DesiredTrack(TRACK, variant, "001-Song - Artist.mp3", 1)]

    def writer(content):
        return lambda d, dest: dest.write_bytes(content)

    player = tmp_path / "player"
    sync_cache(tmp_path / "music", queue(192), writer(b"clip"))
    player.mkdir()
    (player / "001-Song - Artist.mp3").write_bytes(b"clip")
    counts = sync_cache(
        tmp_path / "music", queue(320), writer(b"song"), adopt_from=[player]
    )
    assert counts.downloaded == 1
    assert (tmp_path / "music" / "001-Song - Artist.mp3").read_bytes() == b"song"
