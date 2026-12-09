"""The public MCP server on Modal: `czech-data-agent publish` runs `modal deploy` on this file.

The image installs the server from GitHub at CODE_REF, bakes in the embedding model, and downloads
the prebuilt index from the Hugging Face dataset at DATA_REF, so a cold start only loads files.
Containers scale to zero when idle; one container serves every caller (the rate limiter keeps its
counts in memory).
"""

import os
import subprocess

import modal

REPO = "https://github.com/Hathoriel/czech-data-agent"
DATASET = os.environ.get("DATASET", "Hathoriel/czech-data-agent-index")
CODE_REF = os.environ.get("CODE_REF", "main")
DATA_REF = os.environ.get("DATA_REF", "main")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _requirements() -> list[str]:
    """Pinned dependencies from uv.lock, without CUDA (torch comes from the CPU index)."""
    out = subprocess.check_output(
        ["uv", "export", "--no-dev", "--no-hashes", "--no-emit-project", "--frozen", "-q"],
        cwd=ROOT,
        text=True,
    )
    lines = [line.strip() for line in out.splitlines()]  # keep markers: pip skips pywin32
    return [
        line
        for line in lines
        if line and not line.startswith(("#", "-", "nvidia-", "triton", "cuda-"))
    ]


def _download_model() -> None:
    from sentence_transformers import SentenceTransformer

    SentenceTransformer("Qwen/Qwen3-Embedding-0.6B")


def _download_data() -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(DATASET, repo_type="dataset", revision=DATA_REF, local_dir="/data")


# The module is imported again inside the container, where there is no uv.lock to read.
requirements = _requirements() if modal.is_local() else ["torch"]
torch = next(r for r in requirements if r.startswith("torch")).split(";")[0].strip()
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git")
    .env(
        {
            "HF_HOME": "/hf",
            "HF_HUB_DISABLE_XET": "1",
            "CZECH_DATA_AGENT_DATA": "/data",
            "CZECH_DATA_AGENT_CACHE_GB": "8",
            "CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S": "240",
            "CZECH_DATA_AGENT_MAX_DATA_JOBS": "3",
            "CZECH_DATA_AGENT_DUCKDB_MEMORY": "1GB",
            "TOKENIZERS_PARALLELISM": "false",
            "CZECH_DATA_AGENT_USAGE_DIR": "/usage",
            # deploy/cloudflare forwards this address to the Modal URL
            "CZECH_DATA_AGENT_PUBLIC_URL": "https://czech-open-data.hathoriel.workers.dev/mcp",
        }
    )
    .pip_install(torch, index_url="https://download.pytorch.org/whl/cpu")
    .pip_install(*[r for r in requirements if not r.startswith("torch")])
    .run_function(_download_model)
    .pip_install(f"git+{REPO}@{CODE_REF}", extra_options="--no-deps")
    .run_function(_download_data)
)

app = modal.App("czech-open-data", image=image)
# The usage log outlives the container (`czech-data-agent stats --hosted` reads it). One container
# at most, so one writer per file.
usage = modal.Volume.from_name("czech-open-data-usage", create_if_missing=True)


@app.function(
    cpu=1,  # search is ~0.5 s on one core; downloads wait on the network, not the CPU
    memory=4096,
    timeout=600,
    scaledown_window=120,  # billed while idle too: sleep two minutes after the last call
    max_containers=1,
    volumes={"/usage": usage},
    # PROXY_SECRET, shared with the Cloudflare Worker: CZECH_DATA_AGENT_PROXY_SECRET
    secrets=[modal.Secret.from_name("czech-open-data-proxy")],
)
@modal.concurrent(max_inputs=32)
@modal.asgi_app(label="czech-open-data")
def serve():
    from czech_data_agent.hosting import http_app, start_cache_cleanup
    from czech_data_agent.server import service

    service().search("warm-up")  # load the embedding model before the first caller waits on it
    start_cache_cleanup()
    return http_app()
