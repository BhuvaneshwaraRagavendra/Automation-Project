from pathlib import Path
from typing import Dict
from .page_contact_handler import PageContactHandler
from .config import AppConfig
import logging

logger = logging.getLogger(__name__)


class ContactPageAnalyzer:
    """Analyzes contact pages using Selenium WebDriver and FormDetector."""

    def __init__(self, driver, contact_url, data, verbose: bool = False,
                 output_dir: str = "results", captcha_api_key: str = ""):
        """
        Initialize the analyzer.
        
        Args:
            driver: Selenium WebDriver instance
            contact_url: The contact page URL
            verbose: verbose logging
            output_dir: Directory to save JSON files
        """
        self.driver = driver
        self.data = data
        self.contact_url = contact_url
        self.verbose = verbose
        self.captcha_api_key = captcha_api_key
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(exist_ok=True)

    def analyze_with_driver(self):
        """
        Analyze contact page and attempt form submission.
        Returns (True, reason) on success, (False, reason) on failure.
        The reason string is propagated to the dashboard for accurate error reporting.
        """
        try:
            config = AppConfig.default()
            config.submission.captcha_api_key = self.captcha_api_key
            handler = PageContactHandler(self.driver, self.data, config=config)
            success, message = handler.process_page()
            if success:
                return True
            if message == "form bot detected":
                logger.warning("Form found but captcha could not be solved")
            # Store the failure reason so main.py can read it
            self.last_failure_reason = message
            return False
        except Exception as e:
            logger.error(f"analyze_with_driver error: {e}")
            self.last_failure_reason = str(e)
            return False
    
