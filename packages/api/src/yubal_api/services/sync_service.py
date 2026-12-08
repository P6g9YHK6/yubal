"""Content synchronization service adapting yubal library for the API.

This module provides a thin adapter over yubal's content downloader,
translating yubal's progress model to the API's job progress system.
Handles playlists, albums, and single tracks.
"""

import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from yubal import (
    AudioCodec,
    CancellationError,
    CancelToken,
    DownloadConfig,
    DownloadStatus,
    PhaseStats,
    PlaylistDownloadConfig,
    PlaylistProgress,
    TrackMetadata,
    YubalError,
    create_playlist_downloader,
    is_artist_url,
    parse_playlist_id,
)
from yubal.client import YTMusicClient
from yubal.lib.m3u import is_album_playlist_id
from yubal.models.enums import ContentKind, SkipReason
from yubal.models.results import DownloadResult, get_audio_bitrate
from yubal.models.track import PlaylistInfo
from yubal.models.ytmusic import ArtistDiscography, Playlist
from yubal.services.artifacts import PlaylistArtifactsService
from yubal.services.extractor import _get_square_thumbnail
from yubal.services.playlist_download_service import PlaylistDownloadService
from yubal.utils.url import parse_video_id

from yubal_api.domain.enums import ProgressStep
from yubal_api.domain.job import ContentInfo

logger = logging.getLogger(__name__)

# Type alias for the progress callback signature
ProgressCallback = Callable[
    [ProgressStep, str, float | None, dict[str, Any] | None], None
]


# -----------------------------------------------------------------------------
# Progress Phase Configuration
# -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PhaseRange:
    """Progress percentage boundaries for a workflow phase."""

    start: float
    end: float

    def interpolate(self, current: int, total: int) -> float:
        """Map item progress to overall percentage within this phase."""
        if total == 0:
            return self.start
        ratio = current / total
        return self.start + ratio * (self.end - self.start)


# Extraction: 0-10%, Download: 10-85%, Compose: 85-90%, Normalize: 90-100%
PHASE_RANGES: dict[str, PhaseRange] = {
    "extracting": PhaseRange(0.0, 10.0),
    "downloading": PhaseRange(10.0, 85.0),
    "composing": PhaseRange(85.0, 90.0),
    "normalizing": PhaseRange(90.0, 100.0),
}

PHASE_TO_STEP: dict[str, ProgressStep] = {
    "extracting": ProgressStep.FETCHING_INFO,
    "downloading": ProgressStep.DOWNLOADING,
    "composing": ProgressStep.IMPORTING,
    "normalizing": ProgressStep.IMPORTING,
}


def _phase_to_step(phase: str) -> ProgressStep:
    """Convert yubal phase name to API progress step. Raises on unknown phase."""
    try:
        return PHASE_TO_STEP[phase]
    except KeyError:
        raise ValueError(f"Unknown workflow phase: {phase!r}") from None


def _compute_progress(phase: str, current: int, total: int) -> float:
    """Calculate overall progress percentage for current phase position."""
    phase_range = PHASE_RANGES.get(phase)
    if phase_range is None:
        return 0.0
    return phase_range.interpolate(current, total)


# -----------------------------------------------------------------------------
# Result Types
# -----------------------------------------------------------------------------


@dataclass(slots=True)
class SyncResult:
    """Outcome of a content sync operation.

    Attributes:
        success: Whether the operation completed successfully.
        content_info: Metadata about the synced content (if extraction succeeded).
        download_stats: Statistics from the download phase.
        destination: Path to the directory containing downloaded files.
        error: Error message if the operation failed.
        failed_tracks: "Artist - Title: reason" for each track that failed.
        snapshot: What the content looked like after this sync, for the next
            one to tell whether anything changed. None when something failed,
            so the next sync checks everything again.
    """

    success: bool
    content_info: ContentInfo | None = None
    download_stats: PhaseStats | None = None
    destination: str | None = None
    error: str | None = None
    failed_tracks: list[str] = field(default_factory=list)
    snapshot: str | None = None


def _failed_tracks(results: list[DownloadResult]) -> list[str]:
    return [
        f"{r.track.artist} - {r.track.title}: {r.error or 'unknown error'}"
        for r in results
        if r.status == DownloadStatus.FAILED
    ]


# -----------------------------------------------------------------------------
# Content Info Mapping
# -----------------------------------------------------------------------------


def build_content_info(
    playlist: PlaylistInfo,
    tracks: list[TrackMetadata],
    url: str,
    audio_format: str,
) -> ContentInfo:
    """Convert yubal extraction data to API ContentInfo model.

    Args:
        playlist: Playlist/album metadata from yubal.
        tracks: List of extracted track metadata.
        url: Original source URL.
        audio_format: Target audio format (opus, mp3, m4a).

    Returns:
        ContentInfo model suitable for API responses.
    """
    first_track = tracks[0] if tracks else None

    # Only include year for albums, not user playlists
    year = _extract_year(playlist, first_track)

    # Use channel name for playlists, album artist for albums
    artist = _determine_artist(playlist, first_track)

    return ContentInfo(
        title=playlist.title or "Unknown",
        artist=artist,
        year=year,
        track_count=len(tracks),
        playlist_id=playlist.playlist_id,
        url=url,
        thumbnail_url=playlist.cover_url
        or (first_track.cover_url if first_track else None),
        audio_codec=audio_format.upper(),
        audio_bitrate=None,  # Set after first successful download
        kind=playlist.kind,
    )


def build_early_content_info(
    playlist: PlaylistInfo,
    url: str,
    audio_format: str,
) -> ContentInfo:
    """Build preliminary ContentInfo from playlist metadata only.

    Called immediately when playlist_info becomes available for early UI feedback.
    Fields requiring track data use placeholder values.
    """
    return ContentInfo(
        title=playlist.title or "Unknown",
        artist=playlist.author or "Unknown Artist",
        year=None,
        track_count=None,  # Updated when extraction completes
        playlist_id=playlist.playlist_id,
        url=url,
        thumbnail_url=playlist.cover_url,
        audio_codec=audio_format.upper(),
        audio_bitrate=None,
        kind=playlist.kind,
    )


def _extract_year(
    playlist: PlaylistInfo, first_track: TrackMetadata | None
) -> int | None:
    """Extract release year for albums only."""
    if playlist.kind == ContentKind.PLAYLIST:
        return None
    if first_track is None or not first_track.year:
        return None
    try:
        return int(first_track.year)
    except ValueError:
        return None


def _determine_artist(playlist: PlaylistInfo, first_track: TrackMetadata | None) -> str:
    """Determine the display artist based on content kind."""
    if playlist.kind == ContentKind.PLAYLIST and playlist.author:
        return playlist.author
    if first_track:
        return first_track.primary_album_artist
    return "Various Artists"


# -----------------------------------------------------------------------------
# Message Formatting
# -----------------------------------------------------------------------------


def _format_extraction_message(progress: PlaylistProgress) -> str:
    """Format user-facing message for extraction phase."""
    if progress.extract_progress:
        ep = progress.extract_progress
        title = ep.track.title if ep.track else "skipped"
        return f"Extracted {ep.current}/{ep.total}: {title}"
    return f"Extracting {progress.current}/{progress.total}..."


def _format_download_message(progress: PlaylistProgress) -> str:
    """Format user-facing message for download phase."""
    if not progress.download_progress:
        return f"Downloading {progress.current}/{progress.total}..."

    dp = progress.download_progress
    result = dp.result

    status_text = _download_status_text(result.status, result.skip_reason)
    return f"[{dp.current}/{dp.total}] {result.track.title}: {status_text}"


def _download_status_text(status: DownloadStatus, skip_reason: Any) -> str:
    """Convert download status to human-readable text."""
    if status == DownloadStatus.SUCCESS:
        return "downloaded"
    if status == DownloadStatus.SKIPPED and skip_reason:
        return f"skipped ({skip_reason.label})"
    return status.value


# -----------------------------------------------------------------------------
# Sync Service
# -----------------------------------------------------------------------------


@dataclass
class SyncService:
    """Adapter for yubal's content downloader with API-compatible progress.

    This service wraps yubal's PlaylistDownloadService to provide:
    - Progress callbacks compatible with the job system
    - Phase-aware progress percentage calculation
    - Content metadata extraction for job updates

    Handles playlists, albums, and single tracks.

    Example:
        service = SyncService(Path("/downloads"), "opus")
        result = service.run(
            url="https://music.youtube.com/playlist?list=...",
            on_progress=lambda step, msg, pct, details: print(f"{step}: {msg}"),
            cancel_token=CancelToken(),
        )
    """

    base_path: Path
    audio_format: str = "opus"
    cookies_path: Path | None = None
    fetch_lyrics: bool = True
    ytmusic_lyrics_fallback: bool = True
    apply_replaygain: bool = False
    ascii_filenames: bool = False
    download_ugc: bool = False
    cache_path: Path | None = None
    audio_quality: int = 0
    sleep_interval: float = 0
    max_sleep_interval: float = 0
    sleep_requests: float = 0
    playlist_m3u: bool = True
    album_m3u: bool = True
    artist_m3u: bool = True
    liked_playlist_prefix: str = ""
    _codec: AudioCodec = field(init=False)

    def __post_init__(self) -> None:
        self._codec = AudioCodec(self.audio_format)

    def run(
        self,
        url: str,
        on_progress: ProgressCallback | None,
        cancel_token: CancelToken,
        max_items: int | None = None,
        snapshot: str | None = None,
    ) -> SyncResult:
        """Execute the full extraction and download workflow.

        Progress phases:
        - 0-10%: Extracting metadata from source
        - 10-90%: Downloading and transcoding tracks
        - 90-100%: Generating playlist files (M3U, cover art)

        Args:
            url: YouTube Music album or playlist URL.
            on_progress: Optional callback for progress updates.
            cancel_token: Token for cooperative cancellation.
            max_items: Maximum number of tracks to download (None for all).
            snapshot: The previous sync's snapshot. What it says is unchanged
                is skipped, None checks everything.

        Returns:
            SyncResult with operation outcome and metadata.
        """
        workflow_cls = _ArtistSyncWorkflow if is_artist_url(url) else _SyncWorkflow
        workflow = workflow_cls(
            url=url,
            on_progress=on_progress,
            cancel_token=cancel_token,
            max_items=max_items,
            snapshot=snapshot,
            base_path=self.base_path,
            codec=self._codec,
            audio_format=self.audio_format,
            cookies_path=self.cookies_path,
            fetch_lyrics=self.fetch_lyrics,
            ytmusic_lyrics_fallback=self.ytmusic_lyrics_fallback,
            apply_replaygain=self.apply_replaygain,
            ascii_filenames=self.ascii_filenames,
            download_ugc=self.download_ugc,
            cache_path=self.cache_path,
            audio_quality=self.audio_quality,
            sleep_interval=self.sleep_interval,
            max_sleep_interval=self.max_sleep_interval,
            sleep_requests=self.sleep_requests,
            playlist_m3u=self.playlist_m3u,
            album_m3u=self.album_m3u,
            artist_m3u=self.artist_m3u,
            liked_playlist_prefix=self.liked_playlist_prefix,
        )
        return workflow.execute()


# -----------------------------------------------------------------------------
# Snapshots
# -----------------------------------------------------------------------------


class _PrefetchClient(YTMusicClient):
    """Client that hands the playlist it last fetched out once more.

    The playlist is read first to tell whether it changed, then again by the
    extractor. Kept here rather than in YTMusicClient, whose long-lived
    instances would keep serving a stale playlist.
    """

    _last: tuple[str, Playlist] | None = None

    def get_playlist(self, playlist_id: str) -> Playlist:
        if self._last is not None and self._last[0] == playlist_id:
            playlist = self._last[1]
            self._last = None
            return playlist
        playlist = super().get_playlist(playlist_id)
        self._last = (playlist_id, playlist)
        return playlist


def _playlist_snapshot(video_ids: list[str], settings: str) -> str:
    """Hash of a playlist's tracks in order and the settings that shape them."""
    return hashlib.sha256("\n".join([settings, *video_ids]).encode()).hexdigest()


def _artist_snapshot(settings: str, releases: list[str]) -> str:
    """The settings, then the releases synced without a failure."""
    return json.dumps([settings, *releases])


def _known_releases(snapshot: str | None, settings: str) -> set[str] | None:
    """Releases the last sync went through, None if unknown or settings changed."""
    if snapshot is None:
        return None
    try:
        saved = json.loads(snapshot)
    except ValueError:
        return None
    if not isinstance(saved, list) or not saved or saved[0] != settings:
        return None
    return set(saved[1:])


# -----------------------------------------------------------------------------
# Workflow Implementation
# -----------------------------------------------------------------------------


@dataclass
class _WorkflowBase:
    """Shared config, downloader construction, and error handling.

    Subclassed by `_SyncWorkflow` (single playlist/album/track URL) and
    `_ArtistSyncWorkflow` (artist URL, fans out over the discography).
    Separated from the service class to keep state management isolated
    and make the execution flow clearer.
    """

    url: str
    on_progress: ProgressCallback | None
    cancel_token: CancelToken
    max_items: int | None
    snapshot: str | None
    base_path: Path
    codec: AudioCodec
    audio_format: str
    cookies_path: Path | None
    fetch_lyrics: bool
    ytmusic_lyrics_fallback: bool
    apply_replaygain: bool
    ascii_filenames: bool
    download_ugc: bool
    cache_path: Path | None
    audio_quality: int
    sleep_interval: float
    max_sleep_interval: float
    sleep_requests: float
    playlist_m3u: bool
    album_m3u: bool
    artist_m3u: bool
    liked_playlist_prefix: str

    # Workflow state shared by both subclasses
    content_info: ContentInfo | None = field(default=None, init=False)

    def execute(self) -> SyncResult:
        """Run the complete sync workflow."""
        try:
            return self._run_download_workflow()
        except CancellationError:
            logger.info("Download cancelled", extra={"status": "failed"})
            return SyncResult(
                success=False,
                content_info=self.content_info,
                error="Cancelled",
            )
        except Exception as e:
            logger.exception("Sync failed: %s", e)
            self._emit(ProgressStep.FAILED, str(e))
            return SyncResult(
                success=False,
                content_info=self.content_info,
                error=str(e),
            )

    def _run_download_workflow(self) -> SyncResult:
        """Execute the download workflow. Implemented by subclasses."""
        raise NotImplementedError

    def _build_download_config(self, max_items: int | None) -> PlaylistDownloadConfig:
        """Build the shared PlaylistDownloadConfig for a download run.

        Factored out so both workflows configure downloads identically;
        only `max_items` varies per call (see subclass usage).
        """
        return PlaylistDownloadConfig(
            download=DownloadConfig(
                base_path=self.base_path,
                codec=self.codec,
                quality=self.audio_quality,
                quiet=True,
                fetch_lyrics=self.fetch_lyrics,
                ytmusic_lyrics_fallback=self.ytmusic_lyrics_fallback,
                ascii_filenames=self.ascii_filenames,
                download_ugc=self.download_ugc,
                sleep_interval=self.sleep_interval,
                max_sleep_interval=self.max_sleep_interval,
                sleep_requests=self.sleep_requests,
            ),
            generate_m3u=True,
            skip_album_m3u=not self.album_m3u,
            skip_playlist_m3u=not self.playlist_m3u,
            liked_playlist_prefix=self.liked_playlist_prefix,
            save_cover=True,
            max_items=max_items,
            apply_replaygain=self.apply_replaygain,
            cache_path=self.cache_path,
        )

    def _create_downloader(
        self,
        max_items: int | None,
        *,
        client: YTMusicClient | None = None,
    ) -> PlaylistDownloadService:
        """Create a configured content downloader instance.

        Args:
            max_items: Maximum tracks to download for this run.
            client: Optional pre-built YTMusicClient to reuse (e.g. so the
                artist workflow shares one client/album-cache across every
                album in the discography instead of creating one per album).
        """
        config = self._build_download_config(max_items)
        if client is not None:
            return PlaylistDownloadService(
                config, client=client, cookies_path=self.cookies_path
            )
        return create_playlist_downloader(config, cookies_path=self.cookies_path)

    def _determine_destination(self, result: Any) -> str | None:
        """Extract output directory from download results."""
        # Prefer M3U path's parent if generated
        if result.m3u_path:
            return str(result.m3u_path.parent)

        # Fall back to first download result's directory
        for dl_result in result.download_results:
            if dl_result.output_path:
                return str(dl_result.output_path.parent)

        return None

    def _settings_key(self) -> str:
        """Settings that change what a sync writes, part of the snapshot."""
        return repr(
            (
                self.audio_format,
                self.audio_quality,
                self.max_items,
                self.fetch_lyrics,
                self.apply_replaygain,
                self.ascii_filenames,
                self.download_ugc,
                self.playlist_m3u,
                self.album_m3u,
                self.artist_m3u,
                self.liked_playlist_prefix,
            )
        )

    def _unchanged(self, content_info: ContentInfo, snapshot: str) -> SyncResult:
        """Result for content that hasn't changed since the last sync."""
        self.content_info = content_info
        logger.info("%s unchanged since last sync, skipped", content_info.title)
        self._emit(ProgressStep.COMPLETED, "Unchanged since last sync", 100.0)
        return SyncResult(
            success=True,
            content_info=content_info,
            download_stats=PhaseStats(),
            snapshot=snapshot,
        )

    def _emit(
        self,
        step: ProgressStep,
        message: str,
        percent: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Send progress update via callback if registered."""
        if self.on_progress:
            self.on_progress(step, message, percent, details)


@dataclass
class _SyncWorkflow(_WorkflowBase):
    """Workflow for a single playlist, album, or track URL."""

    # Workflow state
    playlist_info: PlaylistInfo | None = field(default=None, init=False)
    tracks: list[TrackMetadata] = field(default_factory=list, init=False)
    previous_phase: str | None = field(default=None, init=False)

    def _run_download_workflow(self) -> SyncResult:
        """Execute the download workflow phases."""
        self._emit(ProgressStep.FETCHING_INFO, "Starting...", 0.0)

        playlist_id = self._playlist_id()
        if playlist_id is None:
            downloader = self._create_downloader(self.max_items)
            for progress in downloader.download_playlist(self.url, self.cancel_token):
                self._handle_progress(progress)
            return self._build_result(downloader)

        # One read of the playlist tells whether anything changed
        client = _PrefetchClient(cookies_path=self.cookies_path)
        playlist = client.get_playlist(playlist_id)
        tracks = playlist.tracks[: self.max_items or None]
        snapshot = _playlist_snapshot(
            [track.video_id for track in tracks], self._settings_key()
        )
        if snapshot == self.snapshot:
            return self._unchanged(
                self._playlist_content_info(playlist_id, playlist, len(tracks)),
                snapshot,
            )

        downloader = self._create_downloader(self.max_items, client=client)
        for progress in downloader.download_playlist(self.url, self.cancel_token):
            self._handle_progress(progress)
        result = self._build_result(downloader)
        if result.success and not result.failed_tracks:
            result.snapshot = snapshot
        return result

    def _playlist_id(self) -> str | None:
        """The playlist behind the URL, None for a single track."""
        if parse_video_id(self.url):
            return None
        try:
            return parse_playlist_id(self.url)
        except YubalError:
            return None

    def _playlist_content_info(
        self, playlist_id: str, playlist: Playlist, track_count: int
    ) -> ContentInfo:
        return ContentInfo(
            title=playlist.title or "Unknown",
            artist=playlist.author.name if playlist.author else "Unknown Artist",
            track_count=track_count,
            playlist_id=playlist_id,
            url=self.url,
            thumbnail_url=_get_square_thumbnail(playlist.thumbnails),
            audio_codec=self.audio_format.upper(),
            kind=ContentKind.ALBUM
            if is_album_playlist_id(playlist_id)
            else ContentKind.PLAYLIST,
        )

    def _handle_progress(self, progress: PlaylistProgress) -> None:
        """Route progress update to appropriate phase handler."""
        step = _phase_to_step(progress.phase)
        percent = _compute_progress(progress.phase, progress.current, progress.total)

        # Emit content_info on phase transition from extraction
        self._check_extraction_complete(progress)
        self.previous_phase = progress.phase

        if progress.phase == "extracting":
            self._handle_extraction(progress, step, percent)
        elif progress.phase == "downloading":
            self._handle_download(progress, step, percent)
        elif progress.phase == "composing":
            self._emit(
                step, progress.message or "Generating playlist files...", percent
            )

    def _check_extraction_complete(self, progress: PlaylistProgress) -> None:
        """Update content_info when transitioning out of extraction phase.

        This handles the case where some tracks are skipped (UGC videos)
        and the extraction current count never equals total.
        """
        is_leaving_extraction = (
            self.previous_phase == "extracting" and progress.phase != "extracting"
        )
        # Update content_info with track data if we have tracks but haven't updated yet
        should_update = (
            is_leaving_extraction
            and self.playlist_info is not None
            and self.tracks
            and (self.content_info is None or self.content_info.track_count is None)
        )

        if should_update:
            self._update_content_info_complete()

    def _handle_extraction(
        self,
        progress: PlaylistProgress,
        step: ProgressStep,
        percent: float,
    ) -> None:
        """Process extraction phase progress update."""
        if progress.extract_progress:
            if progress.extract_progress.track is not None:
                self.tracks.append(progress.extract_progress.track)
            self.playlist_info = progress.extract_progress.playlist_info

        # Emit early content_info on first progress with playlist_info
        if self.playlist_info is not None and self.content_info is None:
            self._emit_early_content_info()

        self._emit(step, _format_extraction_message(progress), percent)

        # Update content_info when extraction completes
        extraction_complete = (
            progress.current == progress.total
            and self.playlist_info is not None
            and self.tracks
        )
        if extraction_complete:
            self._update_content_info_complete()

    def _emit_early_content_info(self) -> None:
        """Emit preliminary content_info when playlist_info first becomes available."""
        if self.content_info is not None or self.playlist_info is None:
            return

        self.content_info = build_early_content_info(
            self.playlist_info,
            self.url,
            self.audio_format,
        )

        self._emit(
            ProgressStep.FETCHING_INFO,
            f"Found: {self.content_info.title}",
            1.0,  # Small progress to show activity
            {"content_info": self.content_info.model_dump()},
        )

    def _update_content_info_complete(self) -> None:
        """Update content_info with complete track data."""
        if self.playlist_info is None or not self.tracks:
            return

        first_track = self.tracks[0]

        if self.content_info is None:
            # Fallback: build from scratch if early emission didn't happen
            self.content_info = build_content_info(
                self.playlist_info, self.tracks, self.url, self.audio_format
            )
        else:
            # Update existing content_info with track-derived data
            self.content_info.track_count = len(self.tracks)
            self.content_info.artist = _determine_artist(
                self.playlist_info, first_track
            )
            self.content_info.year = _extract_year(self.playlist_info, first_track)
            if not self.content_info.thumbnail_url and first_track.cover_url:
                self.content_info.thumbnail_url = first_track.cover_url

        track_word = "track" if len(self.tracks) == 1 else "tracks"
        message = f"Found {len(self.tracks)} {track_word}: {self.content_info.title}"

        self._emit(
            ProgressStep.FETCHING_INFO,
            message,
            PHASE_RANGES["extracting"].end,
            {"content_info": self.content_info.model_dump()},
        )

    def _handle_download(
        self,
        progress: PlaylistProgress,
        step: ProgressStep,
        percent: float,
    ) -> None:
        """Process download phase progress update."""
        self._emit(step, _format_download_message(progress), percent)

        # Update bitrate from first successful download
        self._update_bitrate_if_available(progress)

    def _update_bitrate_if_available(self, progress: PlaylistProgress) -> None:
        """Set audio_bitrate from first successful download result."""
        if not progress.download_progress:
            return
        if self.content_info is None or self.content_info.audio_bitrate is not None:
            return

        result = progress.download_progress.result
        if result.status == DownloadStatus.SUCCESS:
            bitrate = get_audio_bitrate(result.output_path)
            if bitrate:
                self.content_info.audio_bitrate = bitrate

    def _build_result(self, downloader: PlaylistDownloadService) -> SyncResult:
        """Construct final result from downloader state."""
        result = downloader.get_result()

        if result is None:
            return SyncResult(
                success=False,
                content_info=self.content_info,
                error="No tracks found",
            )

        destination = self._determine_destination(result)

        self._emit(ProgressStep.COMPLETED, f"Sync complete: {destination}", 100.0)

        return SyncResult(
            success=True,
            content_info=self.content_info,
            download_stats=result.download_stats,
            destination=destination,
            failed_tracks=_failed_tracks(result.download_results),
        )


# -----------------------------------------------------------------------------
# Artist Workflow Implementation
# -----------------------------------------------------------------------------


def build_artist_content_info(
    discography: ArtistDiscography,
    channel_id: str,
    url: str,
    audio_format: str,
) -> ContentInfo:
    """Build a rollup ContentInfo for an artist's discography."""
    return ContentInfo(
        title=discography.name,
        artist=discography.name,
        year=None,  # Spans many years, not meaningful for a rollup
        track_count=None,  # Updated as albums complete
        playlist_id=channel_id,
        url=url,
        thumbnail_url=discography.thumbnail_url,
        audio_codec=audio_format.upper(),
        audio_bitrate=None,
        kind=ContentKind.ARTIST,
    )


def _merge_phase_stats(stats_list: list[PhaseStats]) -> PhaseStats:
    """Sum a list of per-album PhaseStats into one aggregate."""
    skipped_by_reason: dict[SkipReason, int] = {}
    for stats in stats_list:
        for reason, count in stats.skipped_by_reason.items():
            skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + count
    return PhaseStats(
        success=sum(s.success for s in stats_list),
        failed=sum(s.failed for s in stats_list),
        skipped_by_reason=skipped_by_reason,
    )


@dataclass
class _ArtistSyncWorkflow(_WorkflowBase):
    """Workflow for an artist/channel URL.

    Resolves the artist's full discography, then downloads each album
    through the exact same per-album pipeline a manually-added album
    subscription would use (an artist's albums each have an
    `audioPlaylistId`, so they're fed back in as ordinary album playlist
    URLs — no changes needed to the core extraction/download pipeline).

    `max_items` means the same thing it does for every other subscription
    type: a cap on total tracks downloaded, here summed across the whole
    discography rather than a single album/playlist. Once the budget is
    spent, remaining albums are skipped entirely.

    The only playlist file is the one for the whole discography. A file per
    release would flood players, more than half of them being one track singles.

    The snapshot lists the releases that went through without a failure.
    Only releases missing from it are opened, and their tracks go on top of
    the existing playlist file. With max_items the budget spans the whole
    discography, so any new release means a full sync again.
    """

    # Workflow state
    discography: ArtistDiscography | None = field(default=None, init=False)

    def _build_download_config(self, max_items: int | None) -> PlaylistDownloadConfig:
        """Download each release without its own M3U or cover."""
        return replace(
            super()._build_download_config(max_items),
            generate_m3u=False,
            save_cover=False,
        )

    def _run_download_workflow(self) -> SyncResult:
        client = YTMusicClient(cookies_path=self.cookies_path)

        self._emit(ProgressStep.FETCHING_INFO, "Resolving artist...", 0.0)
        channel_id = client.resolve_channel_id(self.url)
        self.discography = client.get_artist_albums(channel_id)

        self.content_info = build_artist_content_info(
            self.discography, channel_id, self.url, self.audio_format
        )
        self._emit(
            ProgressStep.FETCHING_INFO,
            f"Found artist: {self.discography.name} "
            f"({len(self.discography.album_browse_ids)} releases)",
            1.0,
            {"content_info": self.content_info.model_dump()},
        )

        album_browse_ids = self.discography.album_browse_ids

        if not album_browse_ids:
            return SyncResult(
                success=False,
                content_info=self.content_info,
                error="No albums found for artist",
            )

        settings = self._settings_key()
        known = _known_releases(self.snapshot, settings)
        if known is None:
            return self._download_discography(client, album_browse_ids, settings)

        new = [browse_id for browse_id in album_browse_ids if browse_id not in known]
        kept = [browse_id for browse_id in album_browse_ids if browse_id in known]
        if not new:
            return self._unchanged(self.content_info, _artist_snapshot(settings, kept))
        if self.max_items is not None:
            return self._download_discography(client, album_browse_ids, settings)
        return self._download_discography(client, new, settings, kept=kept)

    def _download_discography(
        self,
        client: YTMusicClient,
        album_browse_ids: list[str],
        settings: str,
        *,
        kept: list[str] | None = None,
    ) -> SyncResult:
        """Download the given releases.

        Args:
            kept: Releases already synced and left out of this run. When set,
                the playlist file keeps their tracks after the new ones.
        """
        total_albums = len(album_browse_ids)
        stats_list: list[PhaseStats] = []
        destinations: list[str] = []
        all_results: list[DownloadResult] = []
        total_tracks = 0
        remaining_budget = self.max_items  # None means unlimited
        # Releases that went through without a failure, for the snapshot
        done: set[str] = set()

        for index, album_browse_id in enumerate(album_browse_ids):
            if remaining_budget is not None and remaining_budget <= 0:
                logger.info(
                    "max_items (%s) reached, skipping remaining albums", self.max_items
                )
                # Left out on purpose, not worth a full sync next time
                done.update(album_browse_ids[index:])
                break

            try:
                album = client.get_album(album_browse_id)
            except Exception as e:
                logger.warning("Skipping unfetchable album %s: %s", album_browse_id, e)
                continue

            if not album.audio_playlist_id:
                logger.warning(
                    "Album %s (%s) has no playlist ID, skipping",
                    album_browse_id,
                    album.title,
                )
                done.add(album_browse_id)
                continue

            album_url = (
                f"https://music.youtube.com/playlist?list={album.audio_playlist_id}"
            )
            downloader = self._create_downloader(remaining_budget, client=client)

            for progress in downloader.download_playlist(album_url, self.cancel_token):
                self._handle_album_progress(progress, index, total_albums, album.title)

            result = downloader.get_result()
            if result is None:
                done.add(album_browse_id)
                continue

            if not _failed_tracks(result.download_results):
                done.add(album_browse_id)
            stats_list.append(result.download_stats)
            all_results.extend(result.download_results)
            album_track_count = len(result.download_results)
            total_tracks += album_track_count
            if remaining_budget is not None:
                remaining_budget -= album_track_count
            destination = self._determine_destination(result)
            if destination:
                destinations.append(destination)

        self._finalize_content_info(total_tracks)

        assert self.discography is not None  # set in _run_download_workflow
        self._write_artist_artifacts(all_results, keep_existing=kept is not None)
        self._emit(
            ProgressStep.COMPLETED,
            f"Sync complete: {self.discography.name} ({total_albums} albums)",
            100.0,
        )

        return SyncResult(
            success=True,
            content_info=self.content_info,
            download_stats=_merge_phase_stats(stats_list),
            destination=self._combine_destinations(destinations),
            failed_tracks=_failed_tracks(all_results),
            snapshot=_artist_snapshot(
                settings,
                [
                    browse_id
                    for browse_id in self.discography.album_browse_ids
                    if browse_id in done or browse_id in (kept or ())
                ],
            ),
        )

    def _write_artist_artifacts(
        self, results: list[DownloadResult], *, keep_existing: bool = False
    ) -> None:
        """Write one M3U and cover covering the whole discography.

        Goes through the same artifacts service playlists use, so turning
        the M3U off still saves the cover, exactly like a playlist.
        keep_existing keeps what the M3U already lists after these results.
        """
        if self.discography is None or self.content_info is None:
            return
        playlist_info = PlaylistInfo(
            playlist_id=self.content_info.playlist_id,
            title=self.discography.name,
            cover_url=self.discography.thumbnail_url,
            kind=ContentKind.ARTIST,
        )
        PlaylistArtifactsService(ascii_filenames=self.ascii_filenames).compose(
            self.base_path,
            playlist_info,
            results,
            generate_m3u=self.artist_m3u,
            keep_existing_m3u=keep_existing,
        )

    def _handle_album_progress(
        self,
        progress: PlaylistProgress,
        album_index: int,
        total_albums: int,
        album_title: str,
    ) -> None:
        """Rescale one album's local progress into overall job progress."""
        if progress.phase not in PHASE_TO_STEP:
            return

        step = _phase_to_step(progress.phase)
        local_percent = _compute_progress(
            progress.phase, progress.current, progress.total
        )
        overall_percent = (album_index + local_percent / 100) / total_albums * 100

        if progress.phase == "extracting":
            inner_message = _format_extraction_message(progress)
        elif progress.phase == "downloading":
            inner_message = _format_download_message(progress)
            self._update_bitrate_if_available(progress)
        else:
            inner_message = progress.message or "Generating playlist files..."

        message = f"[{album_index + 1}/{total_albums}] {album_title}: {inner_message}"
        self._emit(step, message, overall_percent)

    def _update_bitrate_if_available(self, progress: PlaylistProgress) -> None:
        """Set audio_bitrate from the first successful download, artist-wide."""
        if not progress.download_progress:
            return
        if self.content_info is None or self.content_info.audio_bitrate is not None:
            return

        result = progress.download_progress.result
        if result.status == DownloadStatus.SUCCESS:
            bitrate = get_audio_bitrate(result.output_path)
            if bitrate:
                self.content_info.audio_bitrate = bitrate

    def _finalize_content_info(self, total_tracks: int) -> None:
        """Update the rollup content_info with the final track count."""
        if self.content_info is not None:
            self.content_info.track_count = total_tracks

    def _combine_destinations(self, destinations: list[str]) -> str | None:
        """Pick a single representative destination across all albums."""
        if not destinations:
            return None
        if len(destinations) == 1:
            return destinations[0]
        try:
            return os.path.commonpath(destinations)
        except ValueError:
            # No common path (e.g. different drives) — fall back to base_path
            return str(self.base_path)
