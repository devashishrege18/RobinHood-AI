"""
Deploy the free Hugging Face Docker Space serving DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b
via llama.cpp OpenAI-compatible /v1/chat/completions API.
"""

import os
from pathlib import Path
from huggingface_hub import HfApi

SPACE_ID = "DevashishEncodes/robinhood-negotiator-api"
SPACE_DIR = Path(__file__).resolve().parent / "hf_space"


def main() -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise RuntimeError("HF_TOKEN environment variable is not set.")

    api = HfApi(token=token)
    api.create_repo(
        repo_id=SPACE_ID,
        repo_type="space",
        space_sdk="docker",
        exist_ok=True,
    )
    api.upload_folder(
        folder_path=str(SPACE_DIR),
        repo_id=SPACE_ID,
        repo_type="space",
    )
    print(f"Space deployed -> https://huggingface.co/spaces/{SPACE_ID}")
    print("OpenAI-compatible Base URL for Render:")
    print("  https://devashishencodes-robinhood-negotiator-api.hf.space/v1")


if __name__ == "__main__":
    main()
