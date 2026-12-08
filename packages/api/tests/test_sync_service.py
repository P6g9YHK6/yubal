"""Tests for SyncService audio quality propagation."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from yubal import (
    AudioCodec,
    CancelToken,
    ContentKind,
    DownloadConfig,
    DownloadStatus,
    PlaylistDownloadConfig,
)
from yubal.models.results import DownloadResult, PlaylistDownloadResult
from yubal.models.track import PlaylistInfo, TrackMetadata
from yubal.models.ytmusic import Album, ArtistDiscography
from yubal_api.services.sync_service import SyncResult, SyncService


class TestSyncServiceAudioQuality:
    """Tests for audio_quality flowing from SyncService to DownloadConfig."""

    def test_quality_passed_to_download_config(self, tmp_path: Path) -> None:
        """audio_quality should be forwarded to DownloadConfig.quality."""
        service = SyncService(
            base_path=tmp_path,
            audio_format="opus",
            audio_quality=7,
        )

        with patch(
            "yubal_api.services.sync_service.create_playlist_downloader"
        ) as mock_create:
            mock_create.return_value = None  # We only care about the config

            try:
                service.run(
                    "https://example.com", None, __import__("yubal").CancelToken()
                )
            except Exception:
                pass  # Expected to fail since downloader is None

            config = mock_create.call_args[0][0]
            assert isinstance(config.download, DownloadConfig)
            assert config.download.quality == 7

    def test_quality_defaults_to_zero(self, tmp_path: Path) -> None:
        """audio_quality should default to 0 (best) when not specified."""
        service = SyncService(base_path=tmp_path, audio_format="opus")
        assert service.audio_quality == 0

    def test_quality_with_different_codecs(self, tmp_path: Path) -> None:
        """audio_quality should propagate regardless of codec."""
        for codec in ["opus", "mp3", "m4a"]:
            service = SyncService(
                base_path=tmp_path,
                audio_format=codec,
                audio_quality=3,
            )

            with patch(
                "yubal_api.services.sync_service.create_playlist_downloader"
            ) as mock_create:
                mock_create.return_value = None

                try:
                    service.run(
                        "https://example.com",
                        None,
                        __import__("yubal").CancelToken(),
                    )
                except Exception:
                    pass

                config = mock_create.call_args[0][0]
                assert config.download.quality == 3
                assert config.download.codec == AudioCodec(codec)


def _make_album(browse_id: str, playlist_id: str, title: str = "Album") -> Album:
    return Album(
        title=title,
        artists=[],
        thumbnails=[],
        tracks=[],
        audioPlaylistId=playlist_id,
    )


def _make_download_result(
    status: DownloadStatus = DownloadStatus.SUCCESS,
) -> DownloadResult:
    track = TrackMetadata(
        title="Test Track",
        artists=["Test Artist"],
        album="Test Album",
        album_artists=["Test Artist"],
    )
    return DownloadResult(track=track, status=status)


def _make_download_result_object(success_count: int) -> PlaylistDownloadResult:
    return PlaylistDownloadResult(
        playlist_info=PlaylistInfo(playlist_id="pl1"),
        download_results=[_make_download_result() for _ in range(success_count)],
    )


class TestArtistSyncWorkflow:
    """Tests for the artist/channel URL fan-out workflow."""

    @pytest.fixture(autouse=True)
    def _no_cover_download(self) -> Iterator[None]:
        with patch("yubal.services.artifacts.write_playlist_cover", return_value=None):
            yield

    def _run(
        self,
        tmp_path: Path,
        url: str,
        max_items: int | None = None,
        artist_m3u: bool = True,
    ) -> SyncResult:
        service = SyncService(
            base_path=tmp_path, audio_format="opus", artist_m3u=artist_m3u
        )
        return service.run(url, None, CancelToken(), max_items=max_items)

    def test_downloads_each_album_in_discography(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis",
            thumbnail_url="https://example.com/artist.jpg",
            album_browse_ids=["MPREb_1", "MPREb_2"],
        )
        mock_client.get_album.side_effect = [
            _make_album("MPREb_1", "OLAK5uy_1"),
            _make_album("MPREb_2", "OLAK5uy_2"),
        ]

        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.return_value = _make_download_result_object(2)

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            result = self._run(tmp_path, "https://music.youtube.com/@Oasis")

        assert result.success is True
        assert result.content_info is not None
        assert result.content_info.title == "Oasis"
        assert result.content_info.kind == ContentKind.ARTIST
        assert result.content_info.track_count == 4  # 2 albums x 2 tracks each
        assert mock_downloader.download_playlist.call_count == 2
        called_urls = [
            c.args[0] for c in mock_downloader.download_playlist.call_args_list
        ]
        assert "https://music.youtube.com/playlist?list=OLAK5uy_1" in called_urls
        assert "https://music.youtube.com/playlist?list=OLAK5uy_2" in called_urls

    def test_max_items_caps_total_tracks_across_albums(self, tmp_path: Path) -> None:
        """max_items means the same thing here as everywhere else: a total
        track cap, spent across the discography rather than per album."""
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis",
            thumbnail_url=None,
            album_browse_ids=["MPREb_1", "MPREb_2", "MPREb_3"],
        )
        mock_client.get_album.side_effect = [
            _make_album("MPREb_1", "OLAK5uy_1"),
            _make_album("MPREb_2", "OLAK5uy_2"),
        ]

        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.side_effect = [
            _make_download_result_object(2),  # first album: 2 tracks
            _make_download_result_object(1),  # second album: budget ran out
        ]

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ) as mock_downloader_cls,
        ):
            result = self._run(
                tmp_path, "https://music.youtube.com/@Oasis", max_items=3
            )

        assert result.success is True
        assert result.content_info is not None
        assert result.content_info.track_count == 3
        # Third album never gets touched once the budget is spent
        assert mock_downloader.download_playlist.call_count == 2
        # Each album's downloader gets the *remaining* budget, not the total
        configs = [call.args[0] for call in mock_downloader_cls.call_args_list]
        assert configs[0].max_items == 3
        assert configs[1].max_items == 1

    def test_no_albums_found_returns_failure(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Empty Artist", thumbnail_url=None, album_browse_ids=[]
        )

        with patch(
            "yubal_api.services.sync_service.YTMusicClient",
            return_value=mock_client,
        ):
            result = self._run(tmp_path, "https://music.youtube.com/@Empty")

        assert result.success is False
        assert result.error == "No albums found for artist"

    def test_skips_album_with_no_playlist_id(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1"]
        )
        album_without_playlist = Album(
            title="No Playlist Album", artists=[], thumbnails=[], tracks=[]
        )
        mock_client.get_album.return_value = album_without_playlist

        mock_downloader = MagicMock()

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            result = self._run(tmp_path, "https://music.youtube.com/@Oasis")

        mock_downloader.download_playlist.assert_not_called()
        assert result.success is True
        assert result.content_info is not None
        assert result.content_info.track_count == 0

    def test_aggregates_download_stats_across_albums(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1", "MPREb_2"]
        )
        mock_client.get_album.side_effect = [
            _make_album("MPREb_1", "OLAK5uy_1"),
            _make_album("MPREb_2", "OLAK5uy_2"),
        ]

        result_1 = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl1"),
            download_results=[
                _make_download_result(DownloadStatus.SUCCESS),
                _make_download_result(DownloadStatus.FAILED),
            ],
        )
        result_2 = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl2"),
            download_results=[_make_download_result(DownloadStatus.SUCCESS)],
        )

        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.side_effect = [result_1, result_2]

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            result = self._run(tmp_path, "https://music.youtube.com/@Oasis")

        assert result.download_stats is not None
        assert result.download_stats.success == 2
        assert result.download_stats.failed == 1

    def test_writes_artist_m3u_across_albums(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabcdefgh12345678"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1", "MPREb_2"]
        )
        mock_client.get_album.side_effect = [
            _make_album("MPREb_1", "OLAK5uy_1"),
            _make_album("MPREb_2", "OLAK5uy_2"),
        ]

        track = _make_download_result().track
        song_1 = tmp_path / "Oasis" / "1994 - Definitely Maybe" / "01 - Rock.opus"
        song_2 = tmp_path / "Oasis" / "1995 - Morning Glory" / "01 - Hello.opus"
        result_1 = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl1"),
            download_results=[
                DownloadResult(
                    track=track, status=DownloadStatus.SUCCESS, output_path=song_1
                ),
                _make_download_result(DownloadStatus.FAILED),
            ],
        )
        result_2 = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl2"),
            download_results=[
                DownloadResult(
                    track=track, status=DownloadStatus.SKIPPED, output_path=song_2
                ),
            ],
        )

        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.side_effect = [result_1, result_2]

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            self._run(tmp_path, "https://music.youtube.com/@Oasis")

        m3u_files = list((tmp_path / "_Playlists").glob("*.m3u"))
        assert len(m3u_files) == 1
        assert m3u_files[0].name == "Oasis (Discography).m3u"
        content = m3u_files[0].read_text(encoding="utf-8")
        assert "#PLAYLIST:Oasis" in content
        assert "../Oasis/1994 - Definitely Maybe/01 - Rock.opus" in content
        assert "../Oasis/1995 - Morning Glory/01 - Hello.opus" in content

    def test_releases_get_no_m3u_or_cover_of_their_own(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabcdefgh12345678"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1"]
        )
        mock_client.get_album.return_value = _make_album("MPREb_1", "OLAK5uy_1")
        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.return_value = None

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ) as mock_service,
        ):
            self._run(tmp_path, "https://music.youtube.com/@Oasis")

        config = mock_service.call_args[0][0]
        assert config.generate_m3u is False
        assert config.save_cover is False

    def test_no_artist_m3u_without_tracks_on_disk(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1"]
        )
        mock_client.get_album.return_value = _make_album("MPREb_1", "OLAK5uy_1")

        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.return_value = _make_download_result_object(2)

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            self._run(tmp_path, "https://music.youtube.com/@Oasis")

        assert not (tmp_path / "_Playlists").exists()

    def test_no_artist_m3u_when_disabled(self, tmp_path: Path) -> None:
        mock_client = MagicMock()
        mock_client.resolve_channel_id.return_value = "UCabc"
        mock_client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=["MPREb_1"]
        )
        mock_client.get_album.return_value = _make_album("MPREb_1", "OLAK5uy_1")

        song = tmp_path / "Oasis" / "1994 - Definitely Maybe" / "01 - Rock.opus"
        mock_downloader = MagicMock()
        mock_downloader.download_playlist.return_value = iter([])
        mock_downloader.get_result.return_value = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl1"),
            download_results=[
                DownloadResult(
                    track=_make_download_result().track,
                    status=DownloadStatus.SUCCESS,
                    output_path=song,
                )
            ],
        )

        with (
            patch(
                "yubal_api.services.sync_service.YTMusicClient",
                return_value=mock_client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=mock_downloader,
            ),
        ):
            self._run(tmp_path, "https://music.youtube.com/@Oasis", artist_m3u=False)

        assert not list(tmp_path.glob("_Playlists/*.m3u"))


class TestSyncServiceM3uToggles:
    """Tests for the M3U toggles flowing into PlaylistDownloadConfig."""

    def _config_for(
        self, tmp_path: Path, playlist_m3u: bool = True, album_m3u: bool = True
    ) -> PlaylistDownloadConfig:
        service = SyncService(
            base_path=tmp_path,
            audio_format="opus",
            playlist_m3u=playlist_m3u,
            album_m3u=album_m3u,
        )
        with patch(
            "yubal_api.services.sync_service.create_playlist_downloader"
        ) as mock_create:
            mock_create.return_value = None
            try:
                service.run("https://example.com", None, CancelToken())
            except Exception:
                pass  # Expected to fail since downloader is None
            return mock_create.call_args[0][0]

    def test_all_on_by_default(self, tmp_path: Path) -> None:
        config = self._config_for(tmp_path)
        assert config.skip_album_m3u is False
        assert config.skip_playlist_m3u is False

    def test_album_added_on_its_own_keeps_m3u_and_cover(self, tmp_path: Path) -> None:
        config = self._config_for(tmp_path)
        assert config.generate_m3u is True
        assert config.save_cover is True

    def test_album_m3u_disabled(self, tmp_path: Path) -> None:
        assert self._config_for(tmp_path, album_m3u=False).skip_album_m3u is True

    def test_playlist_m3u_disabled(self, tmp_path: Path) -> None:
        config = self._config_for(tmp_path, playlist_m3u=False)
        assert config.skip_playlist_m3u is True


class TestPlaylistSnapshot:
    """A scheduled sync skips a playlist whose tracks haven't changed."""

    URL = "https://music.youtube.com/playlist?list=PLabc"

    def _run(
        self, tmp_path: Path, video_ids: list[str], snapshot: str | None, result: Any
    ) -> tuple[SyncResult, MagicMock]:
        client = MagicMock()
        client.get_playlist.return_value = MagicMock(
            title="Road Trip",
            author=None,
            thumbnails=[],
            tracks=[MagicMock(video_id=video_id) for video_id in video_ids],
        )
        downloader = MagicMock()
        downloader.download_playlist.return_value = iter([])
        downloader.get_result.return_value = result
        with (
            patch(
                "yubal_api.services.sync_service._PrefetchClient",
                return_value=client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=downloader,
            ),
        ):
            service = SyncService(base_path=tmp_path, audio_format="opus")
            sync = service.run(self.URL, None, CancelToken(), snapshot=snapshot)
        return sync, downloader

    def test_unchanged_playlist_is_skipped(self, tmp_path: Path) -> None:
        first, _ = self._run(
            tmp_path, ["a", "b"], None, _make_download_result_object(2)
        )
        assert first.snapshot is not None

        again, downloader = self._run(tmp_path, ["a", "b"], first.snapshot, None)

        downloader.download_playlist.assert_not_called()
        assert again.success is True
        assert again.snapshot == first.snapshot
        assert again.download_stats is not None
        assert again.download_stats.success == 0
        assert again.content_info is not None
        assert again.content_info.title == "Road Trip"

    def test_new_track_syncs(self, tmp_path: Path) -> None:
        first, _ = self._run(
            tmp_path, ["a", "b"], None, _make_download_result_object(2)
        )

        again, downloader = self._run(
            tmp_path, ["c", "a", "b"], first.snapshot, _make_download_result_object(3)
        )

        downloader.download_playlist.assert_called_once()
        assert again.snapshot not in (None, first.snapshot)

    def test_settings_are_part_of_the_snapshot(self, tmp_path: Path) -> None:
        first, _ = self._run(
            tmp_path, ["a", "b"], None, _make_download_result_object(2)
        )
        client = MagicMock()
        client.get_playlist.return_value = MagicMock(
            title="Road Trip",
            author=None,
            thumbnails=[],
            tracks=[MagicMock(video_id="a"), MagicMock(video_id="b")],
        )
        downloader = MagicMock()
        downloader.download_playlist.return_value = iter([])
        downloader.get_result.return_value = _make_download_result_object(2)
        with (
            patch(
                "yubal_api.services.sync_service._PrefetchClient",
                return_value=client,
            ),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=downloader,
            ),
        ):
            service = SyncService(base_path=tmp_path, audio_format="mp3")
            service.run(self.URL, None, CancelToken(), snapshot=first.snapshot)

        downloader.download_playlist.assert_called_once()

    def test_failed_track_leaves_no_snapshot(self, tmp_path: Path) -> None:
        result = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="PLabc"),
            download_results=[_make_download_result(DownloadStatus.FAILED)],
        )

        sync, _ = self._run(tmp_path, ["a"], None, result)

        assert sync.success is True
        assert sync.snapshot is None


class TestArtistSnapshot:
    """A scheduled artist sync only opens releases it hasn't synced yet."""

    URL = "https://music.youtube.com/@Oasis"

    @pytest.fixture(autouse=True)
    def _no_cover_download(self) -> Iterator[None]:
        with patch("yubal.services.artifacts.write_playlist_cover", return_value=None):
            yield

    def _run(
        self,
        tmp_path: Path,
        releases: list[str],
        snapshot: str | None,
        results: list[PlaylistDownloadResult],
        max_items: int | None = None,
    ) -> tuple[SyncResult, MagicMock]:
        client = MagicMock()
        client.resolve_channel_id.return_value = "UCabcdefgh12345678"
        client.get_artist_albums.return_value = ArtistDiscography(
            name="Oasis", thumbnail_url=None, album_browse_ids=releases
        )
        client.get_album.side_effect = lambda browse_id: _make_album(
            browse_id, f"OLAK5uy_{browse_id}"
        )
        downloader = MagicMock()
        downloader.download_playlist.return_value = iter([])
        downloader.get_result.side_effect = results
        with (
            patch("yubal_api.services.sync_service.YTMusicClient", return_value=client),
            patch(
                "yubal_api.services.sync_service.PlaylistDownloadService",
                return_value=downloader,
            ),
        ):
            service = SyncService(base_path=tmp_path, audio_format="opus")
            sync = service.run(
                self.URL, None, CancelToken(), max_items=max_items, snapshot=snapshot
            )
        return sync, client

    def _song(self, tmp_path: Path, name: str) -> PlaylistDownloadResult:
        return PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id=name),
            download_results=[
                DownloadResult(
                    track=_make_download_result().track,
                    status=DownloadStatus.SUCCESS,
                    output_path=tmp_path / "Oasis" / name / "01 - Song.opus",
                )
            ],
        )

    def test_unchanged_artist_opens_no_release(self, tmp_path: Path) -> None:
        done = [_make_download_result_object(1)] * 2
        first, _ = self._run(tmp_path, ["MPREb_1", "MPREb_2"], None, done)

        again, client = self._run(tmp_path, ["MPREb_1", "MPREb_2"], first.snapshot, [])

        client.get_album.assert_not_called()
        assert again.success is True
        assert again.snapshot == first.snapshot

    def test_only_new_release_is_opened(self, tmp_path: Path) -> None:
        first, _ = self._run(
            tmp_path,
            ["MPREb_1"],
            None,
            [self._song(tmp_path, "One")],
        )

        again, client = self._run(
            tmp_path,
            ["MPREb_2", "MPREb_1"],
            first.snapshot,
            [self._song(tmp_path, "Two")],
        )

        assert [c.args[0] for c in client.get_album.call_args_list] == ["MPREb_2"]
        m3u = (tmp_path / "_Playlists" / "Oasis (Discography).m3u").read_text()
        paths = [line for line in m3u.splitlines() if not line.startswith("#")]
        assert paths == [
            "../Oasis/Two/01 - Song.opus",
            "../Oasis/One/01 - Song.opus",
        ]
        unchanged, client = self._run(
            tmp_path, ["MPREb_2", "MPREb_1"], again.snapshot, []
        )
        client.get_album.assert_not_called()
        assert unchanged.snapshot == again.snapshot

    def test_failed_release_is_retried(self, tmp_path: Path) -> None:
        failed = PlaylistDownloadResult(
            playlist_info=PlaylistInfo(playlist_id="pl2"),
            download_results=[_make_download_result(DownloadStatus.FAILED)],
        )
        first, _ = self._run(
            tmp_path,
            ["MPREb_1", "MPREb_2"],
            None,
            [_make_download_result_object(1), failed],
        )

        _, client = self._run(
            tmp_path,
            ["MPREb_1", "MPREb_2"],
            first.snapshot,
            [_make_download_result_object(1)],
        )

        assert [c.args[0] for c in client.get_album.call_args_list] == ["MPREb_2"]

    def test_max_items_syncs_everything_on_change(self, tmp_path: Path) -> None:
        first, _ = self._run(
            tmp_path, ["MPREb_1"], None, [_make_download_result_object(1)], 10
        )

        _, client = self._run(
            tmp_path,
            ["MPREb_2", "MPREb_1"],
            first.snapshot,
            [_make_download_result_object(1)] * 2,
            10,
        )

        assert client.get_album.call_count == 2
