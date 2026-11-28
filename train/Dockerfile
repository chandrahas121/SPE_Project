# syntax=docker/dockerfile:1
# Training image. Build from the repo root:
#   docker build -f train/Dockerfile -t loopserve-train:gpu .                     # CUDA 13.2 build of torch
#   docker build -f train/Dockerfile --build-arg TORCH_INDEX=cpu -t loopserve-train:cpu .
# Run on the laptop GPU (needs the NVIDIA Container Toolkit):
#   docker run --rm --gpus all -v loopserve-hf:/cache/huggingface \
#     -v ./train/outputs:/workspace/train/outputs loopserve-train:gpu --config train/config.yaml
FROM python:3.12-slim

ARG TORCH_VERSION=2.15.0
ARG TORCH_INDEX=cu132
ARG LLAMA_CPP_REF=b12627

# The CUDA wheels are several GB. A long timeout, retries and a BuildKit pip cache (not stored in
# the image) mean a dropped connection doesn't force downloading everything again.
ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10 \
    LLAMA_CPP_DIR=/opt/llama.cpp HF_HOME=/cache/huggingface

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# llama.cpp source pinned to the same build as the serving image, only for convert_lora_to_gguf.py
RUN git clone --depth 1 --branch ${LLAMA_CPP_REF} https://github.com/ggml-org/llama.cpp ${LLAMA_CPP_DIR}

RUN --mount=type=cache,target=/root/.cache/pip \
    pip install torch==${TORCH_VERSION} --index-url https://download.pytorch.org/whl/${TORCH_INDEX}
COPY train/requirements.txt /tmp/train-requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install -r /tmp/train-requirements.txt

WORKDIR /workspace
COPY pyproject.toml ./
COPY loopserve/ loopserve/
COPY data/ data/
COPY train/ train/
ENTRYPOINT ["python", "-m", "train.pipeline"]
