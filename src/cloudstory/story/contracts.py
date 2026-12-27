"""Strict-enough standard-library contracts for the preview workflow."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any


class ContractError(ValueError):
    """Raised when an AI response does not satisfy the local story contract."""


@dataclass(frozen=True)
class DialogueLine:
    speaker: str
    text: str


@dataclass(frozen=True)
class StoryPanel:
    sequence: int
    timeline: str
    age: int
    setting: str
    action: str
    emotion: str
    camera: str
    image_prompt: str
    dialogue: tuple[DialogueLine, ...]


@dataclass(frozen=True)
class StoryDraft:
    schema_version: str
    status: str
    title: str
    theme: str
    summary: str
    panels: tuple[StoryPanel, ...]

    @property
    def content_sha256(self) -> str:
        payload = json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> "StoryDraft":
        if not isinstance(value, dict):
            raise ContractError("Story must be a JSON object")
        if value.get('schema_version') == 'may-story/v2':
            from .story_v2 import parse_story
            return parse_story(value)
        required = {"schema_version", "status", "title", "theme", "summary", "panels"}
        if set(value) != required:
            raise ContractError("Story fields do not match the required contract")
        panels_raw = value["panels"]
        if not isinstance(panels_raw, list):
            raise ContractError("panels must be a list")
        panels: list[StoryPanel] = []
        panel_fields = {
            "sequence", "timeline", "age", "setting", "action", "emotion", "camera", "image_prompt", "dialogue"
        }
        for raw in panels_raw:
            if not isinstance(raw, dict) or set(raw) != panel_fields:
                raise ContractError("Panel fields do not match the required contract")
            dialogue_raw = raw["dialogue"]
            if not isinstance(dialogue_raw, list):
                raise ContractError("panel dialogue must be a list")
            dialogue: list[DialogueLine] = []
            for line in dialogue_raw:
                if not isinstance(line, dict) or set(line) != {"speaker", "text"}:
                    raise ContractError("Dialogue line fields do not match the required contract")
                dialogue.append(DialogueLine(_required_text(line["speaker"], "speaker"), _required_text(line["text"], "dialogue")))
            try:
                panel = StoryPanel(
                    sequence=raw["sequence"], timeline=raw["timeline"], age=raw["age"],
                    setting=_required_text(raw["setting"], "setting"),
                    action=_required_text(raw["action"], "action"),
                    emotion=_required_text(raw["emotion"], "emotion"),
                    camera=_required_text(raw["camera"], "camera"),
                    image_prompt=_required_text(raw["image_prompt"], "image_prompt"),
                    dialogue=tuple(dialogue),
                )
            except (TypeError, ValueError) as exc:
                raise ContractError("Invalid panel values") from exc
            panels.append(panel)
        draft = cls(
            schema_version=_required_text(value["schema_version"], "schema_version"),
            status=_required_text(value["status"], "status"),
            title=_required_text(value["title"], "title"),
            theme=_required_text(value["theme"], "theme"),
            summary=_required_text(value["summary"], "summary"),
            panels=tuple(panels),
        )
        validate_story(draft)
        return draft


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{field} must be a non-empty string")
    if len(value) > 8000:
        raise ContractError(f"{field} exceeds preview length limit")
    return unicodedata.normalize("NFC", value)


def validate_story(story: StoryDraft) -> None:
    if story.schema_version != "may-story/v1":
        raise ContractError("Unsupported story schema version")
    if story.status != "DRAFT_UNAPPROVED":
        raise ContractError("Generated story must remain DRAFT_UNAPPROVED")
    if len(story.panels) != 5:
        raise ContractError("A preview story must contain exactly five panels")
    for expected, panel in enumerate(story.panels, start=1):
        if type(panel.sequence) is not int or panel.sequence != expected:
            raise ContractError("Panel sequence must be exactly 1 through 5")
        if panel.timeline != "CHILDHOOD" or type(panel.age) is not int or panel.age != 8:
            raise ContractError("This preview slice supports only Mây at age 8")
        if not panel.dialogue:
            continue
        if any(line.speaker != "may" for line in panel.dialogue):
            raise ContractError("Unapproved/unknown dialogue speaker")


def decode_story_response(text: str, *, creative_mode=None) -> StoryDraft:
    try:
        value = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ContractError("Model response was not valid JSON") from exc
    if creative_mode is not None:
        from .story_v2 import parse_story
        return parse_story(value, creative_mode)
    if isinstance(value, dict) and value.get('schema_version') != 'may-story/v1':
        raise ContractError('Legacy runs require V1')
    return StoryDraft.from_dict(value)
