"""
Upload the fine-tuned Q4_K_M GGUF model and Modelfile to Hugging Face Hub.
Reads HF_TOKEN from the environment (never hardcode secrets).
"""

import os
from pathlib import Path
from huggingface_hub import HfApi

REPO_ID = "DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b"
ML_DIR = Path(__file__).resolve().parent


def main() -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise RuntimeError("HF_TOKEN environment variable is not set.")

    api = HfApi(token=token)
    api.create_repo(REPO_ID, exist_ok=True)

    for filename in ["Qwen2.5-1.5B-Instruct.Q4_K_M.gguf", "Modelfile"]:
        path = ML_DIR / filename
        if not path.exists():
            raise FileNotFoundError(f"Missing {path}")
        print(f"Uploading {filename} ({path.stat().st_size / (1024*1024):.1f} MB)...")
        api.upload_file(
            path_or_fileobj=str(path),
            path_in_repo=filename,
            repo_id=REPO_ID,
        )

    print(f"Uploaded -> https://huggingface.co/{REPO_ID}")


if __name__ == "__main__":
    main()
