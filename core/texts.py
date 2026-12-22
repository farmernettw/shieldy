from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class TextCatalog:
    """Loads all user-facing text from an editable JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data = json.loads(path.read_text(encoding="utf-8"))

    def get(self, key: str, **values: object) -> Any:
        text = self._data
        for part in key.split("."):
            text = text[part]
        return text.format(**values) if values and isinstance(text, str) else text
