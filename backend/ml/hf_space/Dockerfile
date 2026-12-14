FROM ghcr.io/ggml-org/llama.cpp:server

ADD https://huggingface.co/DevashishEncodes/robinhood-negotiator-qwen2.5-1.5b/resolve/main/Qwen2.5-1.5B-Instruct.Q4_K_M.gguf /models/model.gguf

EXPOSE 7860

CMD ["-m", "/models/model.gguf", "--host", "0.0.0.0", "--port", "7860", "-c", "2048", "-t", "2"]
