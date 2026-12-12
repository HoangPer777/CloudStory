"""Sequential, no-retry image benchmark using one approved story prompt."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
from pathlib import Path

from cloudstory.evaluation.image_candidates import BASELINE_MODEL, CANDIDATE_MODELS
from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError
from cloudstory.story.prompts import build_panel_image_prompt

EXPECTED_PROMPT_SHA256 = "74744cf3e232b7aa5280c1c436d5055273527b459fdc50a0e834b4e130f1d105"
EXPECTED_REFERENCE_SHA256 = "53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853"
MAX_NEW_SPEND_USD = 1.0


def client_from_dotenv(path: Path = Path(".env")) -> OpenRouterClient:
    """Use the selected local file only; never fall back to process credentials."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        raise OpenRouterError("Unable to read benchmark credential file") from None
    key = None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        if separator and name.strip() == "OPENROUTER_API_KEY":
            value = value.strip()
            if value.startswith(("'", '"')):
                quote = value[0]
                end = value.find(quote, 1)
                if end < 0 or (value[end + 1:].strip() and not value[end + 1:].strip().startswith("#")):
                    raise OpenRouterError("Invalid benchmark credential assignment")
                value = value[1:end]
            else:
                value = value.split(" #", 1)[0].strip()
            key = value
    if not key or any(c.isspace() for c in key) or "${" in key:
        raise OpenRouterError("Benchmark credential missing or invalid in selected file")
    return OpenRouterClient(api_key=key, live=True)


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)


def _save_results(path: Path, value: dict) -> None:
    replacement = path.with_suffix(".tmp")
    replacement.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    replacement.replace(path)


def _safe_name(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", model.lower()).strip("_")


def run_benchmark(run_dir: Path, reference: Path, output_dir: Path,
                  client: OpenRouterClient | None = None) -> dict:
    run_dir, reference, output_dir = Path(run_dir), Path(reference), Path(output_dir)
    if output_dir.exists():
        raise OpenRouterError("Benchmark output directory already exists; refusing overwrite")
    reference_bytes = reference.read_bytes()
    reference_hash = hashlib.sha256(reference_bytes).hexdigest()
    if reference_hash != EXPECTED_REFERENCE_SHA256:
        raise OpenRouterError("Reference image hash differs from the approved reference")
    story = json.loads((run_dir / "story.json").read_text(encoding="utf-8"))
    panel = story["panels"][0]
    prompt = build_panel_image_prompt(story["title"], panel,
                                      story_theme=story["theme"],
                                      story_summary=story["summary"])
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    if prompt_hash != EXPECTED_PROMPT_SHA256:
        raise OpenRouterError("Rebuilt image prompt differs from the approved prompt")

    baseline_dir = Path("artifacts/preview/new-flow-20261201-001")
    baseline_image = baseline_dir / "panel_01.png"
    baseline_metadata = json.loads((baseline_dir / "panel_01-metadata.json").read_text(encoding="utf-8"))
    if baseline_metadata.get("model") != BASELINE_MODEL or baseline_metadata.get("prompt_sha256") != prompt_hash:
        raise OpenRouterError("Existing baseline does not match the approved model/prompt")

    output_dir.mkdir(parents=True)
    _write_new(output_dir / f"panel01_{_safe_name(BASELINE_MODEL)}.png", baseline_image.read_bytes())
    records = [{"model": BASELINE_MODEL, "baseline": True,
                "cost_usd": baseline_metadata.get("cost_usd"),
                "image_sha256": baseline_metadata.get("sha256"),
                "prompt_sha256": prompt_hash, "reference_sha256": reference_hash}]
    total = 0.0
    api = client if client is not None else client_from_dotenv()
    for model in CANDIDATE_MODELS:
        try:
            result = api.generate_panel_with_model(model, prompt, reference)
        except OpenRouterError as exc:
            records.append({"model": model, "outcome": "UNKNOWN_OR_FAILED", "error": str(exc)})
            _save_results(output_dir / "results.json", {
                "models": records, "new_spend_usd": total, "budget_usd": MAX_NEW_SPEND_USD,
                "stopped": True})
            raise
        if (not isinstance(result.cost_usd, (int, float)) or isinstance(result.cost_usd, bool)
                or not math.isfinite(result.cost_usd) or result.cost_usd < 0):
            records.append({"model": model, "outcome": "COST_UNKNOWN", "request_id": result.request_id})
            _save_results(output_dir / "results.json", {
                "models": records, "new_spend_usd": None, "budget_usd": MAX_NEW_SPEND_USD,
                "stopped": True})
            raise OpenRouterError("Image cost is unknown; benchmark stopped without further requests")
        total += float(result.cost_usd)
        filename = output_dir / f"panel01_{_safe_name(model)}.png"
        _write_new(filename, result.content if isinstance(result.content, bytes) else b"")
        records.append({"model": model, "outcome": "SUCCESS", "file": filename.name,
                        "cost_usd": result.cost_usd, "request_id": result.request_id,
                        "image_sha256": hashlib.sha256(result.content).hexdigest(),
                        "prompt_sha256": prompt_hash, "reference_sha256": reference_hash})
        _save_results(output_dir / "results.json", {
            "models": records, "new_spend_usd": total, "budget_usd": MAX_NEW_SPEND_USD,
            "stopped": False})
        if total >= MAX_NEW_SPEND_USD:
            break
    return {"models": records, "new_spend_usd": total, "budget_usd": MAX_NEW_SPEND_USD,
            "stopped": len(records) < len(CANDIDATE_MODELS) + 1}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run_benchmark(args.run_dir, args.reference, args.output_dir),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
