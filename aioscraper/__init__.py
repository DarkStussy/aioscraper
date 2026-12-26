__title__ = "aioscraper"

__author__ = "darkstussy"

__copyright__ = f"Copyright (c) 2025 {__author__}"

import warnings

from .core import AIOScraper, RunResult, run_scraper
from .types import File, Pipeline, Request, Response, ScheduleRequest

# not a DeprecationWarning: Python hides that one outside of __main__
warnings.warn(
    "aioscraper is now recadero and gets no more releases under this name. Migration notes: "
    "https://recadero.readthedocs.io/en/latest/changelog.html#migrating-from-aioscraper-0-17",
    FutureWarning,
    stacklevel=2,
)

__all__ = (
    "AIOScraper",
    "File",
    "Pipeline",
    "Request",
    "Response",
    "RunResult",
    "ScheduleRequest",
    "run_scraper",
)
