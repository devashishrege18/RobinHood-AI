"""
Modal Serverless CPU Deployment for RobinHood AI's fine-tuned Qwen2.5-1.5B GGUF.

Uses debian_slim + prebuilt llama-cpp-python[server] CPU wheel to serve an
OpenAI-compatible /v1/chat/completions endpoint on port 8000.

Deploy:
  modal deploy backend/ml/modal_serve.py
"""

import subprocess
import modal

HF_MODEL_URL = (
    "https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b"
    "/resolve/main/Qwen2.5-1.5B-Instruct.Q4_K_M.gguf"
)

app = modal.App("robinhood-negotiator-llm")

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("curl", "libgomp1")
    .pip_install(
        "llama-cpp-python[server]",
        extra_index_url="https://abetlen.github.io/llama-cpp-python/whl/cpu",
    )
    .run_commands(
        "mkdir -p /models",
        f"curl -fL {HF_MODEL_URL} -o /models/model.gguf",
    )
)


@app.function(
    image=image,
    cpu=4.0,
    memory=4096,
    scaledown_window=120,
    timeout=300,
)
@modal.concurrent(max_inputs=4)
@modal.web_server(port=8000, startup_timeout=180)
def serve():
    subprocess.Popen(
        [
            "python3",
            "-m",
            "llama_cpp.server",
            "--model",
            "/models/model.gguf",
            "--model_alias",
            "robinhood-negotiator",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
            "--n_ctx",
            "2048",
            "--n_threads",
            "4",
            "--chat_format",
            "chatml",
        ]
    )
