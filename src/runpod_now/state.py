"""Local session state storage for tracking active pods and history."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from runpod_now.config import default_data_dir
from runpod_now.models import SessionRecord


class StateDocument(BaseModel):
    active_session: SessionRecord | None = None
    history: list[SessionRecord] = Field(default_factory=list)


class StateStore:
    """Persists active session and recent session history to a JSON file."""

    def __init__(self, state_file: Path | None = None) -> None:
        self.state_file = state_file or (default_data_dir() / "state.json")

    def load(self) -> StateDocument:
        if not self.state_file.exists():
            return StateDocument()
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        return StateDocument.model_validate(raw)

    def save(self, doc: StateDocument) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.state_file)

    def get_active(self) -> SessionRecord | None:
        return self.load().active_session

    def set_active(self, session: SessionRecord) -> None:
        doc = self.load()
        doc.active_session = session
        self.save(doc)

    def archive_active(self, finalized: SessionRecord, max_history: int = 50) -> None:
        doc = self.load()
        doc.active_session = None
        doc.history.insert(0, finalized)
        doc.history = doc.history[:max_history]
        self.save(doc)
