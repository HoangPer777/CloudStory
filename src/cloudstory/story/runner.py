"""Approval-gated local episode runner for a single preview experiment."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from functools import wraps
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cloudstory.providers.openrouter import IMAGE_MODEL, TEXT_MODEL, OpenRouterClient, OpenRouterError
from cloudstory.story.contracts import ContractError, StoryDraft, decode_story_response
from cloudstory.story.prompts import (
    STORY_PROMPT_VERSION,
    STORY_SYSTEM_PROMPT,
    episode_panel_prompt,
    build_story_user_prompt,
    prompt_sha256,
)

RUN_BUDGET_USD = 1.0
RUN_DIRECTORY = Path("artifacts/preview/openrouter-mini-trial-001")
EXPECTED_PANEL_COUNT = 5


class WorkflowError(RuntimeError):
    pass


def _exclusive_run(function):
    """Single local process per run. A crash leaves a lock requiring inspection."""
    @wraps(function)
    def wrapped(run_dir, *args, **kwargs):
        run_dir = Path(run_dir)
        lock = run_dir / ".run-lock"
        try:
            with lock.open("x", encoding="utf-8") as stream:
                stream.write("Local preview operation in progress; do not auto-clear after crash.\n")
        except OSError:
            raise WorkflowError("Run unavailable or locked; inspect state before continuing") from None
        try:
            return function(run_dir, *args, **kwargs)
        finally:
            lock.unlink()
    return wrapped


def _cost_valid(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _write_usage(run_dir, state):
    _save_json_replace(run_dir / "usage.json", {
        "actual_cost_usd": state["actual_cost_usd"],
        "cost_unknown": state["cost_unknown"],
        "budget_usd": RUN_BUDGET_USD,
        "note": "Reported usage only; not a provider-side pre-request hard cap.",
    })


def _write_preview(run_dir, story, state):
    lines = [f"# {story.title}", "", "PREVIEW — chưa duyệt xuất bản; không phải canon mới.",
             "", f"Story SHA-256: `{story.content_sha256}`", "", story.summary]
    for panel in story.panels:
        lines += ["", f"## Panel {panel.sequence} · Mây {panel.age}", panel.setting, panel.action,
                  f"Biểu cảm: {panel.emotion}"]
        if story.schema_version == 'may-story/v2':
            lines.append(panel.emotional_purpose)
            if panel.narration:
                lines.append(f"Lời dẫn: {panel.narration}")
        else:
            lines.append(f"Góc máy: {panel.camera}")
        lines += [f"- {line.speaker}: {line.text}" for line in panel.dialogue]
        if getattr(panel, 'in_scene_text', None):
            lines.append(f"Chữ trên vật: {panel.in_scene_text}")
        name = f"panel_{panel.sequence:02d}.png"
        if (run_dir / name).exists():
            lines += [f"![Panel {panel.sequence}]({name})"]
    lines += ["", f"Trạng thái: {state['status']}", "Ảnh không chữ; thoại ở tài liệu này."]
    replacement = run_dir / ".preview.md.tmp"
    replacement.write_text("\n\n".join(lines), encoding="utf-8")
    os.replace(replacement, run_dir / "preview.md")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise WorkflowError(f"Refusing to overwrite existing artifact: {path.as_posix()}")
    # Atomic create: temp file lives in the same directory and is removed on failure.
    fd, temp_name = tempfile.mkstemp(prefix=".cloudstory-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp_name, path)
    except FileExistsError as exc:
        raise WorkflowError(f"Refusing to overwrite existing artifact: {path.as_posix()}") from exc
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _write_json_new(path: Path, value: Any) -> None:
    raw = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    _write_new(path, raw)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowError(f"Cannot read workflow record: {path.as_posix()}") from exc
    if not isinstance(value, dict):
        raise WorkflowError("Workflow record must be a JSON object")
    return value


def _state_path(run_dir: Path) -> Path:
    return run_dir / "run-state.json"


def _save_state(run_dir: Path, state: dict[str, Any]) -> None:
    path = _state_path(run_dir)
    replacement = path.with_name(".run-state.tmp")
    replacement.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(replacement, path)


def create_story(run_dir: Path, theme: str, client: OpenRouterClient | None = None, *,
                 creative_mode=None, canon_root=Path('docs')) -> str:
    if client is None:
        raise WorkflowError("Live blocked: verified per-request cost bound is not implemented; no request sent")
    if run_dir.exists():
        raise WorkflowError("Run directory already exists; a new approved run path is required")
    system, prompt, version = STORY_SYSTEM_PROMPT, build_story_user_prompt(theme), STORY_PROMPT_VERSION
    if creative_mode:
        from .context_builder import creative_scope, load_sources
        from .story_writer import writer_request
        snapshot = creative_scope(creative_mode)
        system, prompt = writer_request({'snapshot': snapshot, 'sources': load_sources(canon_root)}, theme)
        version = snapshot['writer']
    run_dir.mkdir(parents=True)
    state: dict[str, Any] = {
        "schema_version": "may-preview-run/v1",
        "status": "STORY_REQUESTED",
        "run_budget_usd": RUN_BUDGET_USD,
        "actual_cost_usd": 0.0,
        "cost_unknown": False,
        "text_attempt": "IN_FLIGHT",
        "image_attempts": {},
        "created_at": _now(),
    }
    _save_state(run_dir, state)
    try:
        result = client.generate_story(system, prompt)
        state["text_cost_usd"] = result.cost_usd
        state["text_request_id"] = result.request_id
        state["text_model"] = TEXT_MODEL
        state["text_finish_reason"] = result.finish_reason
        state["text_response_characters"] = result.response_characters
        if _cost_valid(result.cost_usd):
            state["actual_cost_usd"] = result.cost_usd
        else:
            state["cost_unknown"] = True
        state["text_attempt"] = "RESPONSE_RECEIVED"
        state["status"] = "VALIDATING_RESPONSE"
        _save_state(run_dir, state)
        _write_usage(run_dir, state)
        try:
            story = decode_story_response(result.content, creative_mode=creative_mode)
        except ContractError:
            state["text_attempt"] = "INVALID_RESPONSE"
            state["status"] = "INVALID_RESPONSE"
            state["text_response_error"] = "INVALID_JSON_OR_STORY_CONTRACT"
            _save_state(run_dir, state)
            _write_usage(run_dir, state)
            raise
        story_data = story.to_dict()
        story_hash = story.content_sha256
        _write_json_new(run_dir / "story.json", story_data)
        prompt_hash = prompt_sha256(system + "\n" + prompt)
        _write_json_new(run_dir / "manifest.json", {
            "story_sha256": story_hash,
            "prompt_version": version,
            "prompt_sha256": prompt_hash,
            "text_model": TEXT_MODEL,
            "image_model": IMAGE_MODEL,
            "reference_path": None,
            "panel_count": EXPECTED_PANEL_COUNT,
        })
        state["status"] = "AWAITING_STORY_APPROVAL"
        state["text_attempt"] = "COMPLETED"
        state["story_sha256"] = story_hash
        state["text_cost_usd"] = result.cost_usd
        state["text_request_id"] = result.request_id
        if not _cost_valid(result.cost_usd):
            state["cost_unknown"] = True
            state["status"] = "BLOCKED_COST_UNKNOWN"
        else:
            state["actual_cost_usd"] = result.cost_usd
            if result.cost_usd >= RUN_BUDGET_USD:
                state["status"] = "BLOCKED_BUDGET"
        _save_state(run_dir, state)
        _write_usage(run_dir, state)
        _write_preview(run_dir, story, state)
        return story_hash
    except Exception:
        if state["text_attempt"] == "IN_FLIGHT":
            # The request may have reached the provider, but no response metadata
            # was received. Treat charge as unknown and never implicitly resend.
            state["text_attempt"] = "UNKNOWN"
            state["status"] = "UNKNOWN"
            state["cost_unknown"] = True
        elif state["text_attempt"] == "RESPONSE_RECEIVED":
            state["text_attempt"] = "PROCESSING_FAILED"
            state["status"] = "RESPONSE_PROCESSING_FAILED"
        _save_state(run_dir, state)
        _write_usage(run_dir, state)
        raise


@_exclusive_run
def approve_story(run_dir: Path, expected_sha256: str) -> None:
    state = _read_json(_state_path(run_dir))
    if state.get("status") != "AWAITING_STORY_APPROVAL":
        raise WorkflowError("Story is not awaiting approval")
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    if story.content_sha256 != expected_sha256 or expected_sha256 != state.get("story_sha256"):
        raise WorkflowError("Story hash mismatch; approval rejected")
    if state.get("cost_unknown") or float(state.get("actual_cost_usd", 0)) >= RUN_BUDGET_USD:
        raise WorkflowError("Cannot approve story while cost is unknown or budget is exhausted")
    _write_json_new(run_dir / "story-approval.json", {
        "decision": "APPROVED_FOR_IMAGE_PREVIEW",
        "story_sha256": expected_sha256,
        "approved_at": _now(),
        "approval_source": "local_cli_owner_attestation",
    })
    state["status"] = "STORY_APPROVED"
    _save_state(run_dir, state)


@_exclusive_run
def approve_reference(run_dir: Path, reference_path: Path, expected_sha256: str) -> None:
    state = _read_json(_state_path(run_dir))
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    _require_story_approval(run_dir, state, story)
    if state.get("status") != "STORY_APPROVED":
        raise WorkflowError("Reference approval requires approved story")
    raw = reference_path.read_bytes()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or _sha256(raw) != expected_sha256:
        raise WorkflowError("Reference PNG/hash mismatch")
    _write_json_new(run_dir / "reference-approval.json", {
        "reference_sha256": expected_sha256, "story_sha256": story.content_sha256,
        "decision": "APPROVED_FOR_IMAGE_PREVIEW", "approved_at": _now(),
        "approval_source": "local_cli_owner_attestation",
    })


def _require_reference(run_dir, reference_path, story):
    approval = _read_json(run_dir / "reference-approval.json")
    raw = reference_path.read_bytes()
    if (approval.get("decision") != "APPROVED_FOR_IMAGE_PREVIEW"
            or approval.get("story_sha256") != story.content_sha256
            or approval.get("reference_sha256") != _sha256(raw)):
        raise WorkflowError("Reference approval missing or stale")
    return raw


@_exclusive_run
def reconcile_anchor_402(
    run_dir: Path, expected_story_sha256: str, *, confirm_http_402: bool = False
) -> None:
    """Record owner attestation that the prior panel-1 attempt was rejected with HTTP 402.

    This authorizes exactly one explicit new attempt. It never sends a request and
    must not be used for transport timeouts or any other UNKNOWN outcome.
    """
    state = _read_json(_state_path(run_dir))
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    _require_story_approval(run_dir, state, story)
    if not confirm_http_402:
        raise WorkflowError("Explicit confirmation of the observed HTTP 402 is required")
    if (state.get("status") != "UNKNOWN"
            or state.get("unknown_operation") != "image_panel_1"
            or state.get("image_attempts", {}).get("1") != "UNKNOWN"):
        raise WorkflowError("Only the quarantined panel-1 UNKNOWN attempt can be reconciled")
    if expected_story_sha256 != story.content_sha256:
        raise WorkflowError("Story hash mismatch; reconciliation rejected")
    if state.get("anchor_402_reconciliation"):
        raise WorkflowError("The one authorized HTTP 402 recovery was already used")
    state["image_attempts"]["1"] = "REJECTED_HTTP_402"
    state["anchor_402_reconciliation"] = {
        "http_status": 402,
        "story_sha256": story.content_sha256,
        "attested_at": _now(),
        "basis": "owner_confirmation_of_prior_sanitized_cli_result",
        "new_attempt_authorized": True,
        "new_attempt_consumed": False,
    }
    state.setdefault("image_attempt_history", []).append({
        "panel": 1,
        "attempt": 1,
        "outcome": "REJECTED_HTTP_402",
        "reconciled_at": _now(),
    })
    state["status"] = "STORY_APPROVED"
    state.pop("unknown_operation", None)
    _save_state(run_dir, state)


@_exclusive_run
def generate_anchor(run_dir: Path, reference_path: Path, client: OpenRouterClient | None = None) -> str:
    state = _read_json(_state_path(run_dir))
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    _require_story_approval(run_dir, state, story)
    if state.get("status") != "STORY_APPROVED":
        raise WorkflowError("Anchor can only be generated after story approval")
    previous = state.get("image_attempts", {}).get("1")
    recovery = state.get("anchor_402_reconciliation")
    if previous is not None:
        if (previous != "REJECTED_HTTP_402" or not isinstance(recovery, dict)
                or recovery.get("http_status") != 402
                or recovery.get("story_sha256") != story.content_sha256
                or recovery.get("new_attempt_authorized") is not True
                or recovery.get("new_attempt_consumed") is not False):
            raise WorkflowError("Existing panel-1 attempt is not eligible for recovery")
        recovery["new_attempt_consumed"] = True
        state.setdefault("image_attempt_history", []).append({
            "panel": 1, "attempt": 2, "outcome": "IN_FLIGHT", "started_at": _now(),
        })
    _ensure_budget_allows_request(state)
    if client is None:
        raise WorkflowError("Live blocked: no verified per-request cost bound; no request sent")
    reference_path = reference_path.resolve(strict=True)
    reference_bytes = _require_reference(run_dir, reference_path, story)
    if not reference_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise WorkflowError("Reference must be a PNG")
    manifest = _read_json(run_dir / "manifest.json")
    manifest["reference_path"] = reference_path.as_posix()
    manifest["reference_sha256"] = _sha256(reference_bytes)
    state["status"] = "ANCHOR_IN_FLIGHT"
    state["image_attempts"]["1"] = "IN_FLIGHT"
    _save_state(run_dir, state)
    try:
        prompt = episode_panel_prompt(story.to_dict(), 1)
        result = (client or OpenRouterClient()).generate_panel(prompt, reference_path)
        _record_image_result(run_dir, state, manifest, 1, result, prompt)
        history = state.get("image_attempt_history", [])
        if history and history[-1].get("panel") == 1 and history[-1].get("outcome") == "IN_FLIGHT":
            history[-1]["outcome"] = "COMPLETED"
            history[-1]["finished_at"] = _now()
            history[-1]["request_id"] = result.request_id
            _save_state(run_dir, state)
        state["status"] = "AWAITING_ANCHOR_APPROVAL"
        _save_state(run_dir, state)
        _write_preview(run_dir, story, state)
        return _sha256(result.content if isinstance(result.content, bytes) else b"")
    except OpenRouterError as exc:
        if state.get("image_attempts", {}).get("1") == "IN_FLIGHT":
            state["image_attempts"]["1"] = "UNKNOWN"
            state["status"] = "UNKNOWN"
            state["unknown_operation"] = "image_panel_1"
            history = state.get("image_attempt_history", [])
            if history and history[-1].get("panel") == 1:
                history[-1]["outcome"] = "UNKNOWN"
                history[-1]["http_status"] = exc.status_code
                history[-1]["finished_at"] = _now()
            _save_state(run_dir, state)
        raise
    except Exception:
        if state.get("image_attempts", {}).get("1") == "IN_FLIGHT":
            state["image_attempts"]["1"] = "UNKNOWN"
            state["status"] = "UNKNOWN"
            state["unknown_operation"] = "image_panel_1"
            history = state.get("image_attempt_history", [])
            if history and history[-1].get("panel") == 1:
                history[-1]["outcome"] = "UNKNOWN"
                history[-1]["finished_at"] = _now()
            _save_state(run_dir, state)
        raise


@_exclusive_run
def approve_anchor(run_dir: Path, expected_sha256: str) -> None:
    state = _read_json(_state_path(run_dir))
    if state.get("status") != "AWAITING_ANCHOR_APPROVAL":
        raise WorkflowError("Anchor is not awaiting approval")
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    _require_story_approval(run_dir, state, story)
    path = run_dir / "panel_01.png"
    actual = _sha256(path.read_bytes())
    if actual != expected_sha256:
        raise WorkflowError("Anchor hash mismatch; approval rejected")
    _write_json_new(run_dir / "anchor-approval.json", {
        "decision": "APPROVED_FOR_REMAINING_PANELS",
        "panel_01_sha256": actual,
        "story_sha256": story.content_sha256,
        "approved_at": _now(),
        "approval_source": "local_cli_owner_attestation",
    })
    state["status"] = "ANCHOR_APPROVED"
    _save_state(run_dir, state)


@_exclusive_run
def generate_remaining(run_dir: Path, reference_path: Path, client: OpenRouterClient | None = None, *, max_panels: int = 4) -> None:
    if type(max_panels) is not int or not 1 <= max_panels <= 4:
        raise WorkflowError("max_panels must be an integer from 1 to 4")
    state = _read_json(_state_path(run_dir))
    story = StoryDraft.from_dict(_read_json(run_dir / "story.json"))
    _require_story_approval(run_dir, state, story)
    if state.get("status") != "ANCHOR_APPROVED":
        raise WorkflowError("Remaining panels require anchor approval")
    anchor_approval = _read_json(run_dir / "anchor-approval.json")
    if anchor_approval.get("story_sha256") != story.content_sha256:
        raise WorkflowError("Anchor approval is stale")
    if _sha256((run_dir / "panel_01.png").read_bytes()) != anchor_approval.get("panel_01_sha256"):
        raise WorkflowError("Approved anchor changed; refusing to continue")
    manifest = _read_json(run_dir / "manifest.json")
    _require_reference(run_dir, reference_path, story)
    if _sha256(reference_path.read_bytes()) != manifest.get("reference_sha256"):
        raise WorkflowError("Reference changed after anchor generation")
    if client is None:
        raise WorkflowError("Live blocked: no verified per-request cost bound; no request sent")
    provider = client
    generated = 0
    for sequence in range(2, EXPECTED_PANEL_COUNT + 1):
        state = _read_json(_state_path(run_dir))
        if state.get("status") != "ANCHOR_APPROVED":
            raise WorkflowError("Run is not in the anchor-approved state")
        previous = state["image_attempts"].get(str(sequence))
        if previous == "COMPLETED":
            entry = manifest.get("panels", {}).get(str(sequence), {})
            artifact = run_dir / f"panel_{sequence:02d}.png"
            if not artifact.exists() or _sha256(artifact.read_bytes()) != entry.get("sha256"):
                raise WorkflowError("Completed artifact missing or changed; refusing resend")
            continue
        if previous is not None:
            raise WorkflowError("Existing in-flight/unknown attempt; refusing resend")
        if generated >= max_panels:
            _write_preview(run_dir, story, state)
            return
        if (run_dir / f"panel_{sequence:02d}.png").exists():
            raise WorkflowError("Existing artifact without checkpoint; manual reconciliation required")
        _ensure_budget_allows_request(state)
        prompt = episode_panel_prompt(story.to_dict(), sequence)
        state["image_attempts"][str(sequence)] = "IN_FLIGHT"
        _save_state(run_dir, state)
        try:
            result = provider.generate_panel(prompt, reference_path)
            _record_image_result(run_dir, state, manifest, sequence, result, prompt)
            state["status"] = "ANCHOR_APPROVED"
            _save_state(run_dir, state)
            generated += 1
        except Exception:
            state = _read_json(_state_path(run_dir))
            if state.get("image_attempts", {}).get(str(sequence)) == "IN_FLIGHT":
                state["image_attempts"][str(sequence)] = "UNKNOWN"
                state["status"] = "UNKNOWN"
                state["unknown_operation"] = f"image_panel_{sequence}"
                _save_state(run_dir, state)
            raise
    state = _read_json(_state_path(run_dir))
    state["status"] = "PREVIEW_COMPLETE"
    _save_state(run_dir, state)
    _write_preview(run_dir, story, state)


def _record_image_result(run_dir: Path, state: dict[str, Any], manifest: dict[str, Any], sequence: int, result: Any, prompt: str) -> None:
    image = result.content
    if not isinstance(image, bytes) or result.media_type != "image/png" or not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise WorkflowError("Image result is not binary")
    output = run_dir / f"panel_{sequence:02d}.png"
    _write_new(output, image)
    manifest.setdefault("panels", {})[str(sequence)] = {
        "path": output.name,
        "sha256": _sha256(image),
        "prompt_sha256": prompt_sha256(prompt),
        "model": IMAGE_MODEL,
        "request_id": result.request_id,
        "cost_usd": result.cost_usd if _cost_valid(result.cost_usd) else None,
    }
    if _cost_valid(result.cost_usd):
        state["actual_cost_usd"] += result.cost_usd
    else:
        state["cost_unknown"] = True
    state["image_attempts"][str(sequence)] = "COMPLETED"
    _write_json_new(run_dir / f"panel_{sequence:02d}-metadata.json", manifest["panels"][str(sequence)])
    _save_json_replace(run_dir / "manifest.json", manifest)
    _save_state(run_dir, state)
    _write_usage(run_dir, state)
    if state["cost_unknown"] or state["actual_cost_usd"] >= RUN_BUDGET_USD:
        state["status"] = "BLOCKED_COST_UNKNOWN" if state["cost_unknown"] else "BLOCKED_BUDGET"
        _save_state(run_dir, state)
        _write_preview(run_dir, StoryDraft.from_dict(_read_json(run_dir / "story.json")), state)
        raise WorkflowError("Image preserved, but cost gate blocks further calls")


def _save_json_replace(path: Path, value: Any) -> None:
    replacement = path.with_name(f".{path.name}.tmp")
    replacement.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(replacement, path)


def _require_story_approval(run_dir: Path, state: dict[str, Any], story: StoryDraft) -> None:
    if state.get("cost_unknown"):
        raise WorkflowError("Run has unknown cost; paid calls remain blocked")
    approval = _read_json(run_dir / "story-approval.json")
    if (approval.get("decision") != "APPROVED_FOR_IMAGE_PREVIEW"
            or approval.get("story_sha256") != story.content_sha256
            or state.get("story_sha256") != story.content_sha256):
        raise WorkflowError("Story approval is stale")


def _ensure_budget_allows_request(state: dict[str, Any]) -> None:
    if state.get("cost_unknown") or state.get("actual_cost_usd", 0) >= RUN_BUDGET_USD:
        raise WorkflowError("Budget is exhausted or unknown; refusing another paid request")
    # OpenRouter Image API pricing is token-based for this model, with no provider-side
    # per-request maximum-cost field. The owner-set key cap is the outer guard; the local
    # ledger can only stop subsequent calls after reported usage, not cap one in-flight call.


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Approval-gated local Mây story preview")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-story")
    create.add_argument("--theme", default="")
    create.add_argument("--creative-mode", choices=('AUTO', 'CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE'))
    create.add_argument("--canon-root", type=Path, default=Path('docs'))
    create.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    create.add_argument("--live", action="store_true", help="Owner-authorized live call relying on the externally configured key limit")
    approve = sub.add_parser("approve-story")
    approve.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    approve.add_argument("--sha256", required=True)
    anchor = sub.add_parser("generate-anchor")
    anchor.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    anchor.add_argument("--reference", type=Path, required=True)
    anchor.add_argument("--live", action="store_true")
    reconcile = sub.add_parser("reconcile-anchor-402")
    reconcile.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    reconcile.add_argument("--story-sha256", required=True)
    reconcile.add_argument("--confirm-http-402", action="store_true", required=True)
    reference = sub.add_parser("approve-reference")
    reference.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    reference.add_argument("--reference", type=Path, required=True)
    reference.add_argument("--sha256", required=True)
    approve_img = sub.add_parser("approve-anchor")
    approve_img.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    approve_img.add_argument("--sha256", required=True)
    remaining = sub.add_parser("generate-remaining")
    remaining.add_argument("--run-dir", type=Path, default=RUN_DIRECTORY)
    remaining.add_argument("--reference", type=Path, required=True)
    remaining.add_argument("--live", action="store_true")
    remaining.add_argument("--max-panels", type=int, choices=range(1, 5), default=4,
                           help="Maximum new image requests in this invocation (1–4)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "create-story":
            client = OpenRouterClient(live=True) if args.live else None
            story_hash = create_story(args.run_dir, args.theme, client,
                                      creative_mode=args.creative_mode, canon_root=args.canon_root)
            print(f"Story draft saved. SHA-256: {story_hash}")
            print("Review story.json, then run approve-story with this exact hash before any image request.")
        elif args.command == "approve-story":
            approve_story(args.run_dir, args.sha256)
            print("Story approval recorded for this exact draft hash.")
        elif args.command == "approve-reference":
            approve_reference(args.run_dir, args.reference, args.sha256)
            print("Reference approval recorded for the exact story and reference hashes.")
        elif args.command == "generate-anchor":
            client = OpenRouterClient(live=True) if args.live else None
            image_hash = generate_anchor(args.run_dir, args.reference, client)
            print(f"Anchor image saved. SHA-256: {image_hash}")
            print("Review panel_01.png, then approve its exact hash before remaining panels.")
        elif args.command == "reconcile-anchor-402":
            reconcile_anchor_402(
                args.run_dir, args.story_sha256, confirm_http_402=args.confirm_http_402
            )
            print("Prior HTTP 402 recorded; exactly one new anchor attempt is authorized.")
        elif args.command == "approve-anchor":
            approve_anchor(args.run_dir, args.sha256)
            print("Anchor approval recorded for this exact image hash.")
        elif args.command == "generate-remaining":
            client = OpenRouterClient(live=True) if args.live else None
            generate_remaining(args.run_dir, args.reference, client, max_panels=args.max_panels)
            print("Requested panel batch finished. Check run-state.json for completion; not publication approval.")
        return 0
    except (WorkflowError, OpenRouterError, ContractError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
