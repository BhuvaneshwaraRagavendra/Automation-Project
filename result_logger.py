# results/result_logger.py
"""
Result logger — uses JSON Lines format (one JSON object per line).
Avoids loading the entire file on every append, which was O(n²) at 20k URLs.
"""
import json
from pathlib import Path
from typing import Dict, Any, List
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


class ResultLogger:
    """Logs submission results to JSON Lines files."""

    def __init__(self, storage_config):
        self.storage = storage_config
        self._ensure_directories()

    def _ensure_directories(self):
        self.storage.log_dir.mkdir(parents=True, exist_ok=True)
        # Screenshot dir intentionally NOT created — screenshots are disabled

    def log_submission(self, result: Dict[str, Any]):
        if 'timestamp' not in result:
            result['timestamp'] = datetime.now().isoformat()

        filepath = self.storage.passed_file if result.get('success') else self.storage.failed_file
        self._append_jsonl(filepath, result)

    def _append_jsonl(self, filepath: Path, result: Dict[str, Any]):
        """Append one JSON object as a single line — O(1) regardless of file size."""
        # Use .jsonl extension alongside the configured path
        jsonl_path = filepath.with_suffix('.jsonl')
        try:
            with open(jsonl_path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(result, ensure_ascii=False, default=str) + '\n')
        except Exception as e:
            logger.error(f"Error appending to {jsonl_path}: {e}")

    def save_batch_results(self, results: List[Dict[str, Any]], filename: str = None):
        if not filename:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"batch_results_{timestamp}.jsonl"

        filepath = self.storage.log_dir / filename
        try:
            with open(filepath, 'w', encoding='utf-8') as f:
                for r in results:
                    f.write(json.dumps(r, ensure_ascii=False, default=str) + '\n')
            logger.info(f"Batch results saved to {filepath}")
            return filepath
        except Exception as e:
            logger.error(f"Error saving batch results: {e}")
            return None
