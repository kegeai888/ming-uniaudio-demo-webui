#!/usr/bin/env bash
set -euo pipefail

export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"

if ! command -v hf >/dev/null 2>&1; then
  python -m pip install -U huggingface_hub
fi

mkdir -p models

hf download inclusionAI/Ming-omni-tts-tokenizer-12Hz --local-dir models/Ming-omni-tts-tokenizer-12Hz
hf download inclusionAI/Ming-omni-tts-0.5B --local-dir models/Ming-omni-tts-0.5B
hf download inclusionAI/Ming-omni-tts-16.8B-A3B --local-dir models/Ming-omni-tts-16.8B-A3B
hf download inclusionAI/Ming-omni-tta-0.5B --local-dir models/Ming-omni-tta-0.5B
