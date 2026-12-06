"""Create and locate the local X browser session used by the collector."""

from pathlib import Path


DEFAULT_STATE_PATH = Path(__file__).resolve().with_name("storage-state.json")
