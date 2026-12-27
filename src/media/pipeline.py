"""The order a post is tried in, and when to move on to the next way.

    yt-dlp anonymous  →  Apify (Instagram)  →  yt-dlp with cookies
                         FxTwitter (X)

Anonymous is free and fast, and on a home connection it is usually enough.
Apify gets past a datacenter IP that Instagram throttles on sight, without
spending the cookie account. FxTwitter is the same for X: a free mirror, asked
only when X refuses us. Cookies come last because every authenticated
request spends the account's trust, and some posts need them anyway.

Only the anonymous step is retried. The later steps run once each: retrying
Apify costs another minute and more credit for the same answer, and a failure
of either just moves on.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from src.core.config import Config
from src.core.errors import AlbumIncomplete, ClipRejected, ClipUnavailable, MediaError
from src.core.models import ClipInfo, DownloadedItem, Source
from src.core.retry import THROTTLED, with_retries
from src.media import apify, extract, fetch, fxtwitter
from src.media.cut import Cut, fit, source_config
from src.media.cut_file import cut_download
from src.media.links import platform_of

log = logging.getLogger(__name__)

Alert = Callable[[str], Awaitable[object]]

# Anonymous failures a different route could get past. Apify fetches through
# its own proxies, so a throttle on our IP is exactly what it is for.
APIFY_HELPS_WITH = frozenset({"needs_login", "private", "age_restricted",
                              "site_throttled"})


def _apify_could_help(failure: MediaError, url: str, config: Config) -> bool:
    return apify.applies_to(url, config) and failure.reason in APIFY_HELPS_WITH


def _fxtwitter_could_help(failure: MediaError, url: str) -> bool:
    return failure.reason == THROTTLED and fxtwitter.applies_to(url)


def _worth_showing(current: MediaError, candidate: MediaError) -> MediaError:
    """A later step's definite answer ("too long", "private") beats the first
    failure; its own breakdown ("apify failed") does not."""
    return candidate if isinstance(candidate, ClipRejected) else current


def _what_arrived(failure: ClipUnavailable) -> list[DownloadedItem]:
    if isinstance(failure, AlbumIncomplete):
        return failure.downloaded
    raise failure


class Attempt:
    """One post's way through the steps. `trail` records every step tried, in
    order — including ones that failed, since a failed Apify run still costs
    credit and a failed cookie request still spends the account.

    `cut` is the part of the video to send. Reading the post settles it: None if
    the times turn out to mean the whole of it."""

    def __init__(self, url: str, config: Config, alert: Alert, cut: Cut | None = None):
        self.url = url
        self.config = config
        self.cut = cut
        self.source_config = source_config(config) if cut else config
        self.alert = alert
        self.trail: list[str] = []

    async def resolve(self) -> ClipInfo:
        """Metadata for the post, from the first step that can read it."""
        return self._settle_cut(await self._read_post())

    def _settle_cut(self, info: ClipInfo) -> ClipInfo:
        info, self.cut = fit(info, self.cut, self.config)
        if self.cut is None:
            self.source_config = self.config
        return info

    async def _read_post(self) -> ClipInfo:
        failure = await self._anonymous_or_skip()
        if isinstance(failure, ClipInfo):
            return failure

        steps = []
        if _apify_could_help(failure, self.url, self.source_config):
            steps.append(self._apify)
        if _fxtwitter_could_help(failure, self.url):
            steps.append(self._fxtwitter)
        if extract.cookies_could_help(failure.reason, self.url, self.source_config):
            steps.append(self._cookies)

        shown = failure
        for step in steps:
            try:
                return await step()
            except MediaError as error:
                log.info("%s: next step failed too (%s)", platform_of(self.url), error)
                shown = _worth_showing(shown, error)
                if isinstance(error, ClipRejected):
                    break
        raise shown

    async def _anonymous_or_skip(self) -> ClipInfo | MediaError:
        """The anonymous step's result, or its failure for the next steps to go on.

        Skipped for platforms listed in SKIP_ANONYMOUS_PLATFORMS when Apify can
        take over — on a datacenter IP Instagram answers every anonymous request
        with a 429, so asking costs a second or two for nothing. Skipping reads as
        that throttle, so the later steps behave exactly as if it had happened.
        """
        platform = platform_of(self.url)
        if (platform in self.config.skip_anonymous_platforms
                and apify.applies_to(self.url, self.source_config)):
            return ClipUnavailable(f"anonymous skipped for {platform}", "site_throttled")
        self.trail.append(Source.ANONYMOUS)
        try:
            return await with_retries(
                lambda: extract.probe(self.url, self.source_config),
                self.config.download_attempts, "probe")
        except MediaError as error:
            return error

    async def download(self, info: ClipInfo,
                       workdir: Path) -> tuple[ClipInfo, list[DownloadedItem]]:
        """The files, and the info they came from — which changes if the Apify
        media would not download and cookies had to be used instead.

        An album is sent incomplete only when no source gave the whole of it."""
        try:
            return info, await self._download_into(info, workdir)
        except ClipUnavailable as error:
            failure = error
        if info.source != Source.APIFY or not self.config.cookies_file:
            return info, _what_arrived(failure)

        log.info("apify's media did not download (%s); trying with cookies", failure)
        try:
            cookie_info = self._settle_cut(await self._cookies())
            return cookie_info, await self._download_into(cookie_info, workdir)
        except MediaError as error:
            if isinstance(failure, AlbumIncomplete):
                return info, failure.downloaded
            if isinstance(error, AlbumIncomplete):
                return cookie_info, error.downloaded
            raise

    async def _apify(self) -> ClipInfo:
        self.trail.append(Source.APIFY)
        try:
            return await asyncio.to_thread(apify.probe, self.url, self.source_config)
        except apify.CreditsExhausted as error:
            if error.first_time:
                await self.alert(
                    "💳 Apify credits are used up for this month. Instagram falls "
                    "back to cookies until the 1st.")
            raise

    async def _fxtwitter(self) -> ClipInfo:
        self.trail.append(Source.FXTWITTER)
        return await asyncio.to_thread(fxtwitter.probe, self.url, self.source_config)

    async def _cookies(self) -> ClipInfo:
        self.trail.append(Source.COOKIES)
        log.info("trying %s with cookies", self.url)
        return await asyncio.to_thread(
            extract.probe, self.url, self.source_config, with_cookies=True)

    async def _download_into(self, info: ClipInfo,
                             workdir: Path) -> list[DownloadedItem]:
        """A directory per source, so a failed attempt's partial files are never
        mistaken for the next attempt's."""
        destination = workdir / info.source
        destination.mkdir(parents=True, exist_ok=True)
        downloaded = await with_retries(
            lambda: fetch.download_items(self.url, info, destination, self.source_config),
            self.config.download_attempts, "download")
        if self.cut is None:
            return downloaded
        return [await asyncio.to_thread(cut_download, downloaded[0], self.cut, self.config)]
