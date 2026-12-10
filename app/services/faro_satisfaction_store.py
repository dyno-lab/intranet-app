"""Persist only the aggregate results of the most recent Excel import."""

import json
import os
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
INITIAL_SNAPSHOT = PROJECT_ROOT / "data" / "faro_satisfaction" / "initial.json"
CURRENT_SNAPSHOT = PROJECT_ROOT / "storage" / "faro_satisfaction" / "current.json"


def load_snapshot() -> dict:
    try:
        contents = CURRENT_SNAPSHOT.read_text(encoding="utf-8")
    except FileNotFoundError:
        contents = INITIAL_SNAPSHOT.read_text(encoding="utf-8")
    return json.loads(contents)


def replace_snapshot(snapshot: dict) -> None:
    destination = CURRENT_SNAPSHOT
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        # Readers see either complete version, including across processes.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(snapshot, temporary, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
