"""Job execution orchestration service."""

import asyncio
import logging
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

from yubal import AudioCodec, CancelToken, cleanup_part_files

from yubal_api.db.subscription import SubscriptionFields
from yubal_api.domain.enums import JobSource, JobStatus, ProgressStep
from yubal_api.domain.job import ContentInfo, Job
from yubal_api.services.job_priority import next_rate
from yubal_api.services.protocols import JobExecutionStore
from yubal_api.services.subscription_service import SubscriptionService
from yubal_api.services.sync_service import SyncResult, SyncService

logger = logging.getLogger(__name__)

PROGRESS_COMPLETE = 100.0
# Failed tracks named in a job's error summary, the rest are only counted
MAX_LISTED_FAILURES = 20


class JobExecutor:
    """Orchestrates job execution lifecycle.

    This executor manages background job execution with proper cleanup and
    cancellation support. Jobs run in a thread pool to avoid blocking the
    async event loop during I/O-heavy operations (yt-dlp downloads).

    Key Responsibilities:
        - Background task lifecycle (creation, tracking, cleanup)
        - Cancellation via CancelToken registry
        - Stall detection via asyncio.timeout, pushed back on every progress update
        - Job queue continuation (starts next pending job when one completes)
        - Progress callback wiring to update job store

    Architecture Notes:
        - Uses JobExecutionStore protocol for persistence (ISP compliance)
        - CancelToken is the single source of truth for cancellation
        - Tasks are tracked in a set to prevent garbage collection
    """

    def __init__(
        self,
        job_store: JobExecutionStore,
        base_path: Path,
        audio_format: AudioCodec = AudioCodec.OPUS,
        audio_quality: int = 0,
        cookies_path: Path | None = None,
        fetch_lyrics: bool = True,
        ytmusic_lyrics_fallback: bool = True,
        apply_replaygain: bool = False,
        ascii_filenames: bool = False,
        download_ugc: bool = False,
        sleep_interval: float = 0,
        max_sleep_interval: float = 0,
        sleep_requests: float = 0,
        playlist_m3u: bool = True,
        album_m3u: bool = True,
        artist_m3u: bool = True,
        liked_playlist_prefix: str = "",
        subscription_service: SubscriptionService | None = None,
        cache_path: Path | None = None,
        job_timeout: float = 1800,
    ) -> None:
        """Initialize the job executor.

        Args:
            job_store: Store for job persistence (protocol-based for testability).
            base_path: Base directory for downloaded files.
            audio_format: Target audio format (opus, mp3, m4a).
            audio_quality: Audio quality (0 = best, 10 = worst).
            cookies_path: Optional path to cookies.txt for authenticated requests.
            fetch_lyrics: Whether to fetch lyrics from lrclib.net.
            ytmusic_lyrics_fallback: Whether to fall back to YouTube Music lyrics
                when lrclib.net has no match.
            apply_replaygain: Whether to apply ReplayGain tags using rsgain.
            ascii_filenames: Whether to transliterate unicode to ASCII in filenames.
            download_ugc: Whether to download UGC tracks to _Unofficial folder.
            sleep_interval: Minimum seconds to wait before each download.
            max_sleep_interval: Maximum seconds to wait before each download.
            sleep_requests: Seconds to wait between extraction requests.
            playlist_m3u: Whether to write M3U files for playlists.
            album_m3u: Whether to write M3U files for albums.
            artist_m3u: Whether to write one M3U per artist discography.
            liked_playlist_prefix: Prepended to the Liked Music, Quick picks and
                Discover Mix playlist names.
            subscription_service: Optional service to update subscription metadata.
            cache_path: Optional directory for extraction cache.
            job_timeout: Seconds a job may go without progress before it is
                killed. Progress comes per track, so long jobs can run as long
                as they need while a stuck one still dies.
        """
        self._job_store = job_store
        self._base_path = base_path
        self._audio_format = audio_format
        self._audio_quality = audio_quality
        self._cookies_path = cookies_path
        self._fetch_lyrics = fetch_lyrics
        self._ytmusic_lyrics_fallback = ytmusic_lyrics_fallback
        self._apply_replaygain = apply_replaygain
        self._ascii_filenames = ascii_filenames
        self._download_ugc = download_ugc
        self._sleep_interval = sleep_interval
        self._max_sleep_interval = max_sleep_interval
        self._sleep_requests = sleep_requests
        self._playlist_m3u = playlist_m3u
        self._album_m3u = album_m3u
        self._artist_m3u = artist_m3u
        self._liked_playlist_prefix = liked_playlist_prefix
        self._subscription_service = subscription_service
        self._cache_path = cache_path
        self._job_timeout = job_timeout

        # Track background tasks to prevent GC during execution
        self._background_tasks: set[asyncio.Task[Any]] = set()
        # Map job_id -> CancelToken for cancellation support
        self._cancel_tokens: dict[str, CancelToken] = {}
        self._shutting_down = False

    def create_and_start_job(
        self,
        url: str,
        max_items: int | None = None,
        source: JobSource = JobSource.MANUAL,
        subscription_id: UUID | None = None,
        *,
        first_sync: bool = False,
        change_rate: float | None = None,
        waiting_since: datetime | None = None,
    ) -> Job | None:
        """Create a new job and start it if ready.

        This is the primary entry point for job creation. It handles:
        - Creating the job with proper audio format from settings
        - Starting the job if a slot is available

        Args:
            url: The URL to download content from.
            max_items: Maximum number of items to download (None for all).
            source: Source of the job (manual API call or scheduler).
            subscription_id: Optional subscription that triggered this job.
            first_sync: The subscription was never synced before.
            change_rate: The subscription's new tracks per sync, if known.
            waiting_since: When the subscription was last synced.

        Returns:
            The created Job, or None if queue is full.
        """
        result = self._job_store.create(
            url,
            self._audio_format,
            max_items,
            source,
            subscription_id,
            first_sync=first_sync,
            change_rate=change_rate,
            waiting_since=waiting_since,
        )
        if result is None:
            return None

        job, should_start = result
        if should_start:
            self.start_job(job)

        return job

    def start_job(self, job: Job) -> None:
        """Start a job as a background task.

        The task is tracked to prevent garbage collection and will
        automatically trigger the next pending job when complete.

        Args:
            job: The job to start executing.
        """
        task = asyncio.create_task(
            self._run_job(job.id, job.url, job.max_items, job.subscription_id),
            name=f"job-{job.id[:8]}",  # Helpful for debugging
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def cancel_job(self, job_id: str) -> bool:
        """Signal cancellation for a running job.

        This sets the cancel token which will be checked during download.
        The actual job status update happens in _run_job when it detects
        the cancellation.

        Args:
            job_id: ID of the job to cancel.

        Returns:
            True if a cancel token existed (job was running), False otherwise.
        """
        token = self._cancel_tokens.get(job_id)
        if token is None:
            return False

        token.cancel()
        logger.info("Job cancellation requested: %s", job_id[:8])
        return True

    def cancel_all_jobs(self) -> int:
        """Cancel all running jobs and stop starting new ones. Used during shutdown.

        Returns:
            Number of jobs that were signalled for cancellation.
        """
        self._shutting_down = True
        tokens = list(self._cancel_tokens.values())
        for token in tokens:
            token.cancel()
        return len(tokens)

    def unfinished_job_urls(self) -> set[str]:
        """Get the URLs of all jobs that are queued or running."""
        return self._job_store.unfinished_urls()

    def resume_queue(self) -> None:
        """Start the queue left over from before a restart."""
        self._start_next_pending()

    async def _run_job(
        self,
        job_id: str,
        url: str,
        max_items: int | None = None,
        subscription_id: UUID | None = None,
    ) -> None:
        """Background task that runs the sync operation."""
        cancel_token = CancelToken()
        self._cancel_tokens[job_id] = cancel_token

        try:
            # Check cancellation before starting (CancelToken is single source of truth)
            if cancel_token.is_cancelled:
                return

            async with asyncio.timeout(self._job_timeout) as deadline:
                self._job_store.transition(
                    job_id,
                    JobStatus.FETCHING_INFO,
                    started_at=datetime.now(UTC),
                )

                # Create progress callback that updates job store
                loop = asyncio.get_running_loop()

                def extend_deadline() -> None:
                    if not deadline.expired():
                        deadline.reschedule(loop.time() + self._job_timeout)

                def on_progress(
                    step: ProgressStep,
                    _message: str,
                    progress: float | None,
                    details: dict[str, Any] | None,
                ) -> None:
                    if cancel_token.is_cancelled:
                        return

                    loop.call_soon_threadsafe(extend_deadline)

                    status = self._step_to_status(step)
                    content_info = (
                        self._parse_content_info(details) if details else None
                    )

                    # Skip terminal states - handled by result
                    if status in (JobStatus.COMPLETED, JobStatus.FAILED):
                        return

                    loop.call_soon_threadsafe(
                        partial(
                            self._job_store.transition,
                            job_id,
                            status,
                            progress=progress,
                            content_info=content_info,
                        )
                    )

                # Run sync in thread pool
                sync_service = SyncService(
                    self._base_path,
                    self._audio_format,
                    self._cookies_path,
                    self._fetch_lyrics,
                    self._ytmusic_lyrics_fallback,
                    self._apply_replaygain,
                    self._ascii_filenames,
                    self._download_ugc,
                    self._cache_path,
                    self._audio_quality,
                    self._sleep_interval,
                    self._max_sleep_interval,
                    self._sleep_requests,
                    self._playlist_m3u,
                    self._album_m3u,
                    self._artist_m3u,
                    self._liked_playlist_prefix,
                )
                result = await asyncio.to_thread(
                    sync_service.run,
                    url,
                    on_progress,
                    cancel_token,
                    max_items,
                    self._snapshot_for(job_id, subscription_id),
                )

                # Handle result (cancelled status already set by cancel_job API)
                if cancel_token.is_cancelled:
                    pass  # Status already set, cleanup happens in finally block
                elif result.success:
                    self._job_store.transition(
                        job_id,
                        JobStatus.COMPLETED,
                        progress=PROGRESS_COMPLETE,
                        content_info=result.content_info,
                        download_stats=result.download_stats,
                    )
                    if result.failed_tracks:
                        self._log_failed_tracks(url, result)
                    if self._subscription_service and subscription_id:
                        self._update_subscription(job_id, subscription_id, result)
                else:
                    error_msg = result.error or "Unknown error"
                    logger.error("Job %s failed: %s", job_id[:8], error_msg)
                    self._job_store.transition(job_id, JobStatus.FAILED)

        except TimeoutError:
            logger.warning(
                "Job %s timed out after %d seconds without progress",
                job_id[:8],
                self._job_timeout,
            )
            cancel_token.cancel()
            self._job_store.transition(job_id, JobStatus.FAILED)

        except Exception as e:
            logger.exception("Job %s failed with error: %s", job_id[:8], e)
            self._job_store.transition(job_id, JobStatus.FAILED)

        finally:
            # Clean up .part files if job was cancelled
            if cancel_token.is_cancelled:
                cleaned = cleanup_part_files(self._base_path)
                if cleaned:
                    logger.info("Cleaned up %d partial download(s)", cleaned)

            self._cancel_tokens.pop(job_id, None)

            # Release active job slot AFTER cleanup, then start next
            # This ensures no concurrent downloads
            self._job_store.release_active(job_id)
            self._start_next_pending()

    def _snapshot_for(self, job_id: str, subscription_id: UUID | None) -> str | None:
        """The last sync's snapshot, for a scheduled job only.

        A sync started by hand checks everything, which also brings back a
        file deleted from disk while its playlist didn't change.
        """
        job = self._job_store.get(job_id)
        if (
            job is None
            or job.source != JobSource.SCHEDULER
            or subscription_id is None
            or self._subscription_service is None
        ):
            return None
        try:
            return self._subscription_service.get(subscription_id).snapshot
        except Exception:
            logger.exception("Could not read the snapshot of %s", subscription_id)
            return None

    def _update_subscription(
        self, job_id: str, subscription_id: UUID, result: SyncResult
    ) -> None:
        """Store the latest name and art, the new tracks rate and the snapshot."""
        assert self._subscription_service is not None
        fields: SubscriptionFields = {"snapshot": result.snapshot}
        # Latest info from YouTube Music
        if result.content_info and result.content_info.title:
            fields["name"] = result.content_info.title
            fields["thumbnail_url"] = result.content_info.thumbnail_url
        job = self._job_store.get(job_id)
        # A first sync brings everything, it says nothing about new tracks
        if result.download_stats and job and not job.first_sync:
            fields["change_rate"] = next_rate(
                job.change_rate, result.download_stats.success
            )
        self._subscription_service.update(subscription_id, fields)

    @staticmethod
    def _log_failed_tracks(url: str, result: SyncResult) -> None:
        """Log one error for the whole job instead of one per track.

        The download service already logs each failure, but only this summary
        is meant for notifications so a bad album doesn't send dozens.
        """
        failed = result.failed_tracks
        name = result.content_info.title if result.content_info else None
        stats = result.download_stats
        total = f" of {stats.total}" if stats else ""
        lines = [f"- {track}" for track in failed[:MAX_LISTED_FAILURES]]
        if len(failed) > MAX_LISTED_FAILURES:
            lines.append(f"- and {len(failed) - MAX_LISTED_FAILURES} more")
        logger.error(
            "%s: %d%s tracks failed\n%s",
            name or url,
            len(failed),
            total,
            "\n".join(lines),
        )

    @staticmethod
    def _step_to_status(step: ProgressStep) -> JobStatus:
        """Map progress step to job status."""
        return {
            ProgressStep.FETCHING_INFO: JobStatus.FETCHING_INFO,
            ProgressStep.DOWNLOADING: JobStatus.DOWNLOADING,
            ProgressStep.IMPORTING: JobStatus.IMPORTING,
            ProgressStep.COMPLETED: JobStatus.COMPLETED,
            ProgressStep.FAILED: JobStatus.FAILED,
        }.get(step, JobStatus.DOWNLOADING)

    @staticmethod
    def _parse_content_info(details: dict[str, Any]) -> ContentInfo | None:
        """Extract content info from details dict."""
        if data := details.get("content_info"):
            try:
                return ContentInfo(**data)
            except (TypeError, ValueError) as e:
                logger.warning("Failed to parse content info: %s", e)
        return None

    def _start_next_pending(self) -> None:
        """Start the next pending job if any."""
        if self._shutting_down:
            return
        if next_job := self._job_store.pop_next_pending():
            self.start_job(next_job)
