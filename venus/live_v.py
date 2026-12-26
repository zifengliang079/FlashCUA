"""Agent-Venus-35BA3B (inclusionAI's computer-use finetune of Qwen4-35B-A3B) for the live server (LIVE_MODEL=venus), as IteraCompute's NVFP4 build,
in modal_v1's terms: v1's image, vLLM and settings, on stock decode (the megakernel is built for ModelOpt's NVFP4, this checkpoint is compressed-tensors)."""
import json
import os
import subprocess
from pathlib import Path

import modal_v1 as v

V, CUDA, PY, GPU, B300, models = v.V, v.CUDA, v.PY, v.GPU, v.B300, v.models
image = v.image
M = "/models/hf/IteraCompute__Agent-Venus-35BA3B-NVFP4"     # NVFP4 experts with 16-bit activations, the rest bf16 (venus/download.py puts it there)
TOK = v.TOK                                                  # Qwen4's tokenizer and processor, as for v1
CACHE = Path(f"/models/venus_kernel_cache_{GPU}.tar.gz")     # kernels vLLM and FlashInfer compile on the first start of this checkpoint
ARGS = list(v.ARGS)
if os.environ.get("VENUS_SPEC", "1") == "0":                  # VENUS_SPEC=0 live/deploy.sh: without the MTP draft head (a way round, if it will not load)
    i = ARGS.index("--speculative-config")
    del ARGS[i:i + 2]
ENV = {**v.ENV, "VLLM_Q4_MONO": "0"}
RUN = v.RUN
TEXT = ("tokeniz", "tiktoken", "encoding_", "processing_", "processor_", "preprocessor_", "video_preprocessor", "chat_template",
        "vocab.", "merges.", "special_tokens", "added_tokens")


def fixed_config(text: str) -> str:
    """config.json with its quantization_config aimed at the experts the way this vLLM finds them. The checkpoint's target is the class name
    "FusedMoE"; this vLLM's experts are RoutedExperts, which take the scheme of "Linear" (CompressedTensorsConfig._add_fused_moe_to_target_scheme_map),
    so nothing matched, the experts were built unquantized and their scale tensors had no parameter. The ignore list already leaves out every module
    whose name lacks "experts" (the shared expert is "shared_expert"); the MTP head's experts are bf16 in this checkpoint, so they are left out too."""
    config = json.loads(text)
    for c in (config, config.get("text_config") or {}):
        q = c.get("quantization_config")
        if q:
            for group in q["config_groups"].values():
                group["targets"] = ["Linear"]
            q["ignore"] = [*q["ignore"], "re:.*mtp.*"]
    return json.dumps(config, indent=1)


def serving_dir(processor: str = TOK, into: str = "/tmp/model/Agent-Venus-35BA3B") -> str:
    """The checkpoint's weights and JSON, with the tokenizer and processor files of `processor` (see modal_v1.serving_dir). The checkpoint's own
    Python files are never linked: the server runs with --trust-remote-code, and this checkpoint is a third party's."""
    d = Path(into)
    d.mkdir(parents=True)
    for f in Path(M).iterdir():
        if f.is_file() and f.suffix in (".safetensors", ".json") and not f.name.startswith(TEXT):
            if f.name == "config.json":
                (d / f.name).write_text(fixed_config(f.read_text()))
            else:
                (d / f.name).symlink_to(f)
    for f in Path(processor).iterdir():
        if f.name.startswith(TEXT):
            (d / f.name).symlink_to(f)
    return str(d)


def save_cache() -> None:
    """Keep the kernels this start compiled, once, so that the next start does not compile them again."""
    if not CACHE.exists():
        subprocess.run(f"tar -czf /tmp/cache.tar.gz -C /root/.cache . && cp /tmp/cache.tar.gz {CACHE}", shell=True, check=True)
        models.commit()
