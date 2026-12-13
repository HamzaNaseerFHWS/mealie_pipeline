"""The Adapters bundle: every port the pipeline talks through, selected by one factory.

Tests construct `Adapters(...)` with fakes; the CLI builds the real ones from settings.
"""

import threading
from dataclasses import dataclass
from pathlib import Path

from mealie_pipeline.adapters.browser import Browser, PlaywrightBrowser
from mealie_pipeline.adapters.collectors import ListCollector, YouTubeCollector
from mealie_pipeline.adapters.downloader import HttpImageDownloader, ImageDownloader
from mealie_pipeline.adapters.ingredient_engine import IngredientEngine, NlpIngredientEngine
from mealie_pipeline.adapters.llm import AgyCliBackend, ClaudeCliBackend, GeminiCliBackend, LLMBackend
from mealie_pipeline.adapters.mealie import MealieGateway
from mealie_pipeline.adapters.mealie_http import MealieHttpGateway
from mealie_pipeline.adapters.search import (
    AgyWebSearch,
    ClaudeWebSearch,
    DdgsSearch,
    GeminiWebSearch,
    WebSearch,
)
from mealie_pipeline.adapters.system import RealSystemProbe, SystemProbe
from mealie_pipeline.adapters.video_source import VideoSource, YtDlpVideoSource
from mealie_pipeline.adapters.web import HttpxWebFetcher, WebFetcher
from mealie_pipeline.sessions import cookies_file, profile_dir
from mealie_pipeline.settings import Settings


@dataclass
class Adapters:
    mealie: MealieGateway
    system: SystemProbe
    llm: LLMBackend
    videos: VideoSource
    images: ImageDownloader
    engine: IngredientEngine
    web: WebFetcher
    search: WebSearch
    search_fallback: WebSearch
    collectors: dict[str, ListCollector]  # one per platform, keyed like `Video.platform`
    browser: Browser  # the pipeline Chrome profile; only launched when something opens a page


def build_adapters(settings: Settings, workspace: Path) -> Adapters:
    token = settings.mealie_token.get_secret_value() if settings.mealie_token else ""
    llm_slots = threading.BoundedSemaphore(settings.llm.max_parallel)  # shared by every CLI call
    videos = YtDlpVideoSource(cookiefile=cookies_file(workspace))
    if settings.llm.provider == "claude":
        llm: LLMBackend = ClaudeCliBackend(
            workspace / "prompts",
            models=settings.llm.models,
            timeout_seconds=settings.llm.timeout_seconds,
            slots=llm_slots,
        )
        search_fallback: WebSearch = ClaudeWebSearch(
            workspace / "prompts",
            timeout_seconds=settings.llm.timeout_seconds,
            models=settings.llm.models,
            slots=llm_slots,
        )
    elif settings.llm.provider == "gemini":
        llm = GeminiCliBackend(
            workspace / "prompts",
            models=settings.llm.models,
            timeout_seconds=settings.llm.timeout_seconds,
            slots=llm_slots,
        )
        search_fallback = GeminiWebSearch(
            workspace / "prompts",
            timeout_seconds=settings.llm.timeout_seconds,
            models=settings.llm.models,
            slots=llm_slots,
        )
    else:
        llm = AgyCliBackend(
            workspace / "prompts",
            models=settings.llm.models,
            timeout_seconds=settings.llm.timeout_seconds,
            slots=llm_slots,
        )
        search_fallback = AgyWebSearch(
            workspace / "prompts",
            timeout_seconds=settings.llm.timeout_seconds,
            models=settings.llm.models,
            slots=llm_slots,
        )
    return Adapters(
        mealie=MealieHttpGateway(
            settings.mealie_url or "",
            token,
            timeout=settings.mealie.timeout_seconds,
            max_retries=settings.mealie.max_retries,
            backoff=settings.mealie.backoff_seconds,
            deadline=settings.mealie.deadline_seconds,
        ),
        system=RealSystemProbe(),
        llm=llm,
        videos=videos,
        images=HttpImageDownloader(settings.images.timeout_seconds),
        engine=NlpIngredientEngine(),
        web=HttpxWebFetcher(
            workspace / settings.web.cache_dir,
            user_agent=settings.web.user_agent,
            min_delay_seconds=settings.web.min_delay_seconds,
            timeout=settings.web.timeout_seconds,
            robots_allowlist=tuple(settings.web.robots_allowlist),
        ),
        search=DdgsSearch(
            regions=settings.find.regions, min_delay_seconds=settings.find.search_delay_seconds
        ),
        search_fallback=search_fallback,
        collectors={"youtube": YouTubeCollector(videos, cookiefile=cookies_file(workspace))},
        browser=PlaywrightBrowser(profile_dir(workspace), headless=settings.web.browser_headless),
    )
