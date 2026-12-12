"""Pinned image model set for the one-panel comparison."""

BASELINE_MODEL = "openai/gpt-image-1-mini"

# Every candidate was discoverable through OpenRouter's Images API and supports
# input_references. The baseline is the already-generated image, not a new call.
CANDIDATE_MODELS = (
    "openai/gpt-image-2",
    "google/gemini-3.1-flash-image",
    "google/gemini-3-pro-image",
    "bytedance-seed/seedream-5-5",
    "black-forest-labs/flux.2-pro",
    "qwen/qwen-image-3-pro",
    "microsoft/mai-image-2.7",
    "recraft/recraft-v4-styles-pro",
    "minimax/minimax-h3-image",
)
