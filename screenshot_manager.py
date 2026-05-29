# screenshot_manager.py
# STUB: Screenshot feature removed to save disk space.
# All methods are no-ops that return None.
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class ScreenshotManager:
    """No-op stub — screenshot feature has been removed."""

    def __init__(self, screenshot_dir: Path):
        self.screenshot_dir = screenshot_dir
        # Directory is NOT created — feature removed

    def take_full_page_screenshot(self, driver, filename: str) -> Optional[str]:
        return None

    def create_unified_proof(self, before_path, after_path,
                             final_filename) -> Optional[str]:
        return None

    def take_viewport_screenshot(self, driver, filename: str) -> Optional[str]:
        return None

    def generate_filename(self, url: str, stage: str,
                          thread_id: int = 0) -> str:
        return ""
