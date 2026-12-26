"""Agent-Venus-35BA3B (IteraCompute's NVFP4 build) into the Modal volume rt-vllm-models, on a CPU machine:  modal run venus/download.py

Only weights and JSON are fetched, never the repo's Python files (the server runs with --trust-remote-code), and every file is checked against the
repo's SHA256SUMS before it goes to the volume. The revision is pinned: change REV on purpose, after looking at what changed."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import modal

REPO, REV = "IteraCompute/Agent-Venus-35BA3B-NVFP4", "203cc1cda17955e7299407efa61d964f47494ac7"
image = modal.Image.debian_slim(python_version="3.12").pip_install("huggingface_hub[hf_xet]")
app = modal.App("rt-venus-dl", image=image)
vol = modal.Volume.from_name("rt-vllm-models")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(8 << 20):
            h.update(block)
    return h.hexdigest()


@app.function(cpu=8, memory=32768, timeout=7200, volumes={"/models": vol}, ephemeral_disk=512 * 1024)       # (Modal's minimum, 512 GiB; the files are 47 GB)
def get():
    import shutil
    import time
    from huggingface_hub import snapshot_download
    t = time.time()
    src = Path(snapshot_download(REPO, revision=REV, local_dir="/tmp/m", max_workers=16,
                                 allow_patterns=["*.safetensors", "*.json", "SHA256SUMS"], ignore_patterns=["*.py"]))
    sums = {}
    for line in (src / "SHA256SUMS").read_text().splitlines():
        digest, _, name = line.strip().partition("  ")
        if name:
            sums[name] = digest
    files = [p for p in src.rglob("*") if p.is_file() and ".cache" not in p.parts and p.name != "SHA256SUMS"]
    unlisted = [str(p.relative_to(src)) for p in files if str(p.relative_to(src)) not in sums]
    if any(n.endswith(".safetensors") for n in unlisted):
        raise RuntimeError(f"weights that SHA256SUMS does not list: {unlisted}")
    def differs(p):
        want = sums.get(str(p.relative_to(src)))
        return want is not None and sha256(p) != want

    with ThreadPoolExecutor(8) as pool:
        bad = [str(p.relative_to(src)) for p, wrong in zip(files, pool.map(differs, files)) if wrong]
    if bad:
        raise RuntimeError(f"checksum mismatch: {bad}")
    dest = f"/models/hf/{REPO.replace('/', '__')}"
    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".cache", "SHA256SUMS"))
    vol.commit()
    return f"{REPO}@{REV}: {len(files)} files checked ({len(unlisted)} not listed, none of them weights) -> {dest} in {time.time() - t:.0f} s"


@app.local_entrypoint()
def main():
    print(get.remote())
