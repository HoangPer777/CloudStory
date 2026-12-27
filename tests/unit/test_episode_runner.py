from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from cloudstory.story.runner import (
    WorkflowError,
    approve_anchor,
    approve_story,
    approve_reference,
    create_story,
    generate_anchor,
    generate_remaining,
    reconcile_anchor_402,
)
from cloudstory.providers.openrouter import ProviderResult, OpenRouterClient, OpenRouterError, _cost
from cloudstory.story.contracts import ContractError, StoryDraft, decode_story_response


def sample_story() -> dict:
    return {
        "schema_version": "may-story/v1",
        "status": "DRAFT_UNAPPROVED",
        "title": "Chiếc lá làm kế hoạch",
        "theme": "Trí tưởng tượng trẻ thơ",
        "summary": "Mây biến chiếc lá thành kế hoạch cho một chuyến đi tưởng tượng.",
        "panels": [
            {
                "sequence": i,
                "timeline": "CHILDHOOD",
                "age": 8,
                "setting": "Sân nhà Việt Nam buổi chiều",
                "action": f"Mây quan sát chiếc lá ở cảnh {i}.",
                "emotion": "Tò mò",
                "camera": "Trung cảnh ngang tầm trẻ",
                "image_prompt": "Mây 8 tuổi trong một cảnh đời thường, không chữ.",
                "dialogue": [{"speaker": "may", "text": "Lá này chắc biết đường."}],
            }
            for i in range(1, 6)
        ],
    }


class FakeClient:
    def __init__(self, text_cost: float | None = 0.001, image_cost: float | None = 0.04) -> None:
        self.text_cost = text_cost
        self.image_cost = image_cost
        self.image_calls = 0
        self.image_prompt = None
        self.text_calls = 0
        self.text_content = None

    def generate_story(self, _system: str, _user: str) -> ProviderResult:
        self.text_calls += 1
        content = self.text_content or json.dumps(sample_story(), ensure_ascii=False)
        return ProviderResult(content, None, self.text_cost, "text-id", "stop", len(content))

    def generate_panel(self, prompt: str, _reference: Path) -> ProviderResult:
        self.image_calls += 1
        self.image_prompt = prompt
        png = b"\x89PNG\r\n\x1a\n" + b"test-image"
        return ProviderResult(png, "image/png", self.image_cost, f"image-{self.image_calls}")


class StoryContractTests(unittest.TestCase):
    def test_rejects_wrong_panel_count(self) -> None:
        value = sample_story()
        value["panels"] = value["panels"][:4]
        with self.assertRaises(ContractError):
            decode_story_response(json.dumps(value))

    def test_rejects_adult_timeline_in_child_preview(self) -> None:
        value = sample_story()
        value["panels"][2]["age"] = 25
        value["panels"][2]["timeline"] = "PRESENT"
        with self.assertRaises(ContractError):
            decode_story_response(json.dumps(value))


class ApprovalWorkflowTests(unittest.TestCase):
    def test_invalid_story_response_records_cost_and_does_not_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            client = FakeClient(text_cost=0.003)
            client.text_content = "not-json"
            with self.assertRaises(ContractError):
                create_story(run_dir, "A theme", client)

            state = json.loads((run_dir / "run-state.json").read_text(encoding="utf-8"))
            usage = json.loads((run_dir / "usage.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "INVALID_RESPONSE")
            self.assertEqual(state["text_attempt"], "INVALID_RESPONSE")
            self.assertEqual(state["text_request_id"], "text-id")
            self.assertEqual(state["text_finish_reason"], "stop")
            self.assertEqual(state["text_response_characters"], len("not-json"))
            self.assertEqual(usage["actual_cost_usd"], 0.003)
            self.assertFalse(usage["cost_unknown"])
            self.assertEqual(client.text_calls, 1)
            self.assertFalse((run_dir / "story.json").exists())

    def test_story_must_be_approved_before_anchor_and_anchor_before_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            reference = root / "ref.png"
            reference.write_bytes(b"\x89PNG\r\n\x1a\nref")
            client = FakeClient()
            story_hash = create_story(run_dir, "", client)
            with self.assertRaises(WorkflowError):
                generate_anchor(run_dir, reference, client)
            approve_story(run_dir, story_hash)
            approve_reference(run_dir, reference, hashlib.sha256(reference.read_bytes()).hexdigest())
            anchor_hash = generate_anchor(run_dir, reference, client)
            self.assertIn("CENTRAL THEME: Trí tưởng tượng trẻ thơ", client.image_prompt)
            self.assertIn(
                "STORY CONTEXT FOR TONE ONLY: Mây biến chiếc lá thành kế hoạch cho một chuyến đi tưởng tượng.",
                client.image_prompt,
            )
            with self.assertRaises(WorkflowError):
                generate_remaining(run_dir, reference, client)
            approve_anchor(run_dir, anchor_hash)
            generate_remaining(run_dir, reference, client)
            state = json.loads((run_dir / "run-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "PREVIEW_COMPLETE")
            self.assertEqual(client.image_calls, 5)

    def test_stale_story_hash_cannot_be_approved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            story_hash = create_story(run_dir, "", FakeClient())
            with self.assertRaises(WorkflowError):
                approve_story(run_dir, "0" * 64)
            approve_story(run_dir, story_hash)

    def test_unknown_text_cost_blocks_approval_and_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            reference = root / "ref.png"
            reference.write_bytes(b"\x89PNG\r\n\x1a\nref")
            client = FakeClient(text_cost=None)
            story_hash = create_story(run_dir, "", client)
            with self.assertRaises(WorkflowError):
                approve_story(run_dir, story_hash)
            with self.assertRaises(WorkflowError):
                generate_anchor(run_dir, reference, client)
            self.assertEqual(client.image_calls, 0)

    def test_existing_run_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            with self.assertRaises(WorkflowError):
                create_story(run_dir, "", FakeClient())


class RecoveryTests(unittest.TestCase):
    def test_creative_cli_uses_bibles_and_keeps_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient()
            fixture = Path(__file__).parents[1] / 'fixtures/story_quality/acceptance_cases.json'
            client.text_content = fixture.read_text(encoding='utf-8')
            run = Path(tmp) / 'creative'
            story_hash = create_story(run, 'Gia đình', client, creative_mode='AUTO')
            self.assertEqual(client.image_calls, 0)
            approve_story(run, story_hash)
            approve_reference(run, self.ref, hashlib.sha256(self.ref.read_bytes()).hexdigest())
            generate_anchor(run, self.ref, client)
            self.assertIn('CHILD views', client.image_prompt)
            with self.assertRaises(WorkflowError):
                generate_remaining(run, self.ref, client)
            self.assertEqual(client.image_calls, 1)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        self.ref = self.root / "ref.png"
        self.ref.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        self.client = FakeClient()
        self.story_hash = create_story(self.run, "", self.client)
        approve_story(self.run, self.story_hash)

    def approve_ref(self):
        approve_reference(self.run, self.ref, hashlib.sha256(self.ref.read_bytes()).hexdigest())

    def anchor(self):
        self.approve_ref()
        anchor_hash = generate_anchor(self.run, self.ref, self.client)
        approve_anchor(self.run, anchor_hash)

    def test_reference_approval_required(self):
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 0)

    def test_reference_change_blocks_send(self):
        self.approve_ref()
        self.ref.write_bytes(b"\x89PNG\r\n\x1a\nchanged")
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 0)

    def test_local_lock_blocks_second_process(self):
        (self.run / ".run-lock").write_text("other process")
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 0)

    def test_unknown_cost_preserves_received_image(self):
        self.approve_ref()
        self.client.image_cost = None
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertTrue((self.run / "panel_01.png").exists())
        self.assertEqual(self.state()["status"], "BLOCKED_COST_UNKNOWN")
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 1)

    def test_over_budget_preserves_image_and_charge(self):
        self.approve_ref()
        self.client.image_cost = 1.1
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertTrue((self.run / "panel_01.png").exists())
        self.assertEqual(self.state()["status"], "BLOCKED_BUDGET")
        self.assertGreater(self.state()["actual_cost_usd"], 1)

    def state(self):
        return json.loads((self.run / "run-state.json").read_text(encoding="utf-8"))

    def test_timeout_is_not_retried(self):
        self.approve_ref()
        with patch.object(self.client, "generate_panel", side_effect=OpenRouterError("outcome unknown")) as call:
            with self.assertRaises(OpenRouterError):
                generate_anchor(self.run, self.ref, self.client)
            with self.assertRaises(WorkflowError):
                generate_anchor(self.run, self.ref, self.client)
            self.assertEqual(call.call_count, 1)
        self.assertEqual(self.state()["status"], "UNKNOWN")

    def test_completed_panel_is_skipped_after_checkpoint_stop(self):
        self.anchor()
        real = self.client.generate_panel
        def stop_before_three(prompt, reference):
            if self.client.image_calls == 2:
                raise KeyboardInterrupt()
            return real(prompt, reference)
        with patch.object(self.client, "generate_panel", side_effect=stop_before_three):
            with self.assertRaises(KeyboardInterrupt):
                generate_remaining(self.run, self.ref, self.client)
        self.assertEqual(self.state()["image_attempts"]["2"], "COMPLETED")
        self.assertEqual(self.state()["image_attempts"]["3"], "IN_FLIGHT")
        with self.assertRaises(WorkflowError):
            generate_remaining(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 2)

    def test_stale_story_blocks_paid_call(self):
        value = json.loads((self.run / "story.json").read_text(encoding="utf-8"))
        value["title"] = "Changed"
        (self.run / "story.json").write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 0)

    def test_live_blocked_before_creating_run(self):
        target = self.root / "live"
        with self.assertRaises(WorkflowError):
            create_story(target, "")
        self.assertFalse(target.exists())

    def test_preview_and_usage_are_written(self):
        self.assertTrue((self.run / "preview.md").exists())
        self.assertTrue((self.run / "usage.json").exists())

    def test_one_panel_limit_checkpoints_and_resumes_without_resend(self):
        self.anchor()
        for sequence in range(2, 6):
            generate_remaining(self.run, self.ref, self.client, max_panels=1)
            self.assertEqual(self.client.image_calls, sequence)
            self.assertEqual(self.state()["image_attempts"][str(sequence)], "COMPLETED")
            expected = "PREVIEW_COMPLETE" if sequence == 5 else "ANCHOR_APPROVED"
            self.assertEqual(self.state()["status"], expected)
        self.assertTrue((self.run / "panel_05.png").exists())

    def test_invalid_panel_limit_does_not_call_provider(self):
        self.anchor()
        for value in [0, -1, 5, True, 1.5]:
            with self.assertRaises(WorkflowError):
                generate_remaining(self.run, self.ref, self.client, max_panels=value)
        self.assertEqual(self.client.image_calls, 1)

    def mark_prior_402_unknown(self):
        state = self.state()
        state["status"] = "UNKNOWN"
        state["image_attempts"]["1"] = "UNKNOWN"
        state["unknown_operation"] = "image_panel_1"
        (self.run / "run-state.json").write_text(json.dumps(state), encoding="utf-8")

    def test_explicit_402_reconciliation_authorizes_exactly_one_anchor_attempt(self):
        self.approve_ref()
        self.mark_prior_402_unknown()
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        reconcile_anchor_402(self.run, self.story_hash, confirm_http_402=True)
        state = self.state()
        self.assertEqual(state["image_attempt_history"][0]["outcome"], "REJECTED_HTTP_402")
        self.assertEqual(state["status"], "STORY_APPROVED")
        generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 1)
        self.assertTrue(self.state()["anchor_402_reconciliation"]["new_attempt_consumed"])

    def test_402_reconciliation_cannot_be_reused_or_applied_to_other_unknown(self):
        self.approve_ref()
        self.mark_prior_402_unknown()
        with self.assertRaises(WorkflowError):
            reconcile_anchor_402(self.run, self.story_hash, confirm_http_402=False)
        reconcile_anchor_402(self.run, self.story_hash, confirm_http_402=True)
        with self.assertRaises(WorkflowError):
            reconcile_anchor_402(self.run, self.story_hash, confirm_http_402=True)
        generate_anchor(self.run, self.ref, self.client)
        with self.assertRaises(WorkflowError):
            generate_anchor(self.run, self.ref, self.client)
        self.assertEqual(self.client.image_calls, 1)

    def test_402_reconciliation_rejects_wrong_story_hash(self):
        self.mark_prior_402_unknown()
        with self.assertRaises(WorkflowError):
            reconcile_anchor_402(self.run, "0" * 64, confirm_http_402=True)


class ClientSafetyTests(unittest.TestCase):
    def test_live_opt_in_sends_once_with_pinned_provider(self):
        client = OpenRouterClient(api_key="fake-not-a-real-key", live=True)
        response = {"choices": [{"message": {"content": "{}"}}], "usage": {"cost": 0.001}}
        with patch.object(client, "_send_once", return_value=response) as send:
            client.generate_story("test", "test")
            send.assert_called_once()
            policy = send.call_args.args[1]["provider"]
            self.assertEqual(policy["only"], ["openai"])
            self.assertFalse(policy["allow_fallbacks"])

    def test_no_network_before_budget_gate(self):
        with patch("urllib.request.urlopen") as call:
            client = OpenRouterClient(api_key="fake-not-a-real-key")
            with self.assertRaises(OpenRouterError) as error:
                client.generate_story("test", "test")
            self.assertNotIn("fake-not-a-real-key", str(error.exception))
            call.assert_not_called()

    def test_cost_rejects_nonfinite(self):
        for value in ["NaN", "Infinity", -1, "invalid"]:
            self.assertIsNone(_cost({"usage": {"cost": value}}))

    def test_http_error_exposes_status_only_not_provider_body(self):
        client = OpenRouterClient(api_key="fake-not-a-real-key", live=True)
        error = urllib.error.HTTPError(
            "https://openrouter.ai", 402, "Payment Required", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(OpenRouterError) as caught:
                client._send_once("https://openrouter.ai/api/v1/images", {})
        self.assertEqual(caught.exception.status_code, 402)
        self.assertIn("HTTP 402", str(caught.exception))
        self.assertNotIn("fake-not-a-real-key", str(caught.exception))
        self.assertNotIn("Payment Required", str(caught.exception))

    def test_provider_error_details_are_suppressed(self):
        client = OpenRouterClient(api_key="fake-not-a-real-key", live=True)
        with patch("urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = json.dumps({
                "error": {"code": "private-provider-detail", "message": "private message"}
            }).encode()
            with self.assertRaises(OpenRouterError) as caught:
                client._send_once("https://openrouter.ai/api/v1/images", {})
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn("fake-not-a-real-key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
