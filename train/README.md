# Training (laptop GPU)

`python -m train.pipeline` runs these steps:

1. Rejection sampling.
2. LoRA fine-tuning.
3. Held-out evaluation against the current champion.
4. The evaluation gate.
5. GGUF export.

It writes everything to `train/outputs/<version>/`. Training runs in Docker on the
laptop's RTX 4070 (8 GB). The NVIDIA Container Toolkit exposes the GPU to `docker run --gpus all`;
check it with `docker run --rm --gpus all ubuntu nvidia-smi`. The default image uses the CUDA 13.2
build of torch. If `nvidia-smi` shows an older CUDA version, build with a matching
`--build-arg TORCH_VERSION=... TORCH_INDEX=cuXXX`.

## 1. Build the image

```bash
docker build -f train/Dockerfile -t loopserve-train:gpu .                      # CUDA 13.2 torch
docker build -f train/Dockerfile --build-arg TORCH_INDEX=cpu -t loopserve-train:cpu .   # CPU-only, for --smoke
```

## 2. Run

Stop the Kubernetes/ELK stack first, because training needs about 4–6 GB of RAM.

```bash
# real candidate
docker run --rm --gpus all -v loopserve-hf:/cache/huggingface \
  -v ./train/outputs:/workspace/train/outputs -e GIT_SHA=$(git rev-parse --short HEAD) \
  loopserve-train:gpu --config train/config.yaml

# DEMO: a deliberately bad adapter for the rollback demo
docker run ... loopserve-train:gpu --config train/config.yaml --degrade 0.6

# quick end-to-end check (a few examples and steps), works on CPU too
docker run --rm -v ./train/outputs:/workspace/train/outputs loopserve-train:cpu --config train/config.yaml --smoke
```

The exit code tells you whether the gate passed:

- **0:** gate passed.
- **2:** gate failed.

The artifacts are written in both cases. The volume `loopserve-hf` caches the
Hugging Face model between runs.

## 3. Serve and evaluate the adapter

```bash
MLFLOW_TRACKING_URI=http://localhost:5000 python -m train.mlflow_log train/outputs/<version>
mkdir -p adapters/<version> && cp train/outputs/<version>/adapter.gguf adapters/<version>/
ADAPTER_VERSION=<version> docker compose -f docker-compose.yml -f docker-compose.adapter.yml up -d
python -m loopserve.evaluation --split test --target api --out reports/<version>-test.json
```

The last command measures the adapter as it is actually served: the quantized
base model plus the LoRA, in llama.cpp on CPU. That is what the canary rollout will see.
