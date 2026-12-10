"""Ideogram 4.6 dev batch worker. Runs inside the ROCm engine sandbox (see bin/ideogram).

The bf16 transformer (18.6 GB) and Qwen3-VL text encoder (16.3 GB) do not both fit in the
R9700's 32 GB, so both load into host RAM and each is moved onto the GPU only while it runs.

Job file: {"weights": DIR, "magic_prompt": bool, "jobs": [{"prompt", "out", "seed",
"width"?, "height"?, "refs"?: [paths]}]}. Each job writes `out` (PNG) and `out`.json (caption,
timings). Jobs whose `out` exists are skipped.
"""
import argparse
import json
import sys
import time
import traceback
from pathlib import Path

import torch
from PIL import Image

from ideogram4.lora_magic_prompt import Qwen3VlLoraMagicPrompt, resolve_lora_dir
from ideogram4.magic_prompt import aspect_ratio_from_size
from ideogram4.pipeline_ideogram4_6 import Ideogram4_6Pipeline, Ideogram4_6PipelineConfig
from ideogram4.sampler_configs import PRESETS_4_6

GPU = torch.device("cuda")
CPU = torch.device("cpu")


class Swap:
  """Keeps exactly one of the two big modules on the GPU."""

  def __init__(self, pipe):
    self.mods = {"te": pipe.text_encoder, "tr": pipe.conditional_transformer}
    self.on = None

  def want(self, name):
    if self.on == name:
      return
    for other, mod in self.mods.items():
      if other != name:
        mod.to(CPU)
    torch.cuda.empty_cache()
    self.mods[name].to(GPU)
    self.on = name


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("job")
  spec = json.loads(Path(ap.parse_args().job).read_text())
  todo = [j for j in spec["jobs"] if not Path(j["out"]).exists()]
  if not todo:
    print("ideogram: nothing to do", file=sys.stderr)
    return

  t0 = time.time()
  config = Ideogram4_6PipelineConfig()
  config.weights_repo = spec["weights"]
  pipe = Ideogram4_6Pipeline.from_pretrained(config=config, device="cpu", dtype=torch.bfloat16)
  pipe.device = GPU
  pipe.autoencoder.to(GPU)
  pipe.latent_shift = pipe.latent_shift.to(GPU)
  pipe.latent_scale = pipe.latent_scale.to(GPU)
  swap = Swap(pipe)

  encode = pipe._encode_text
  def encode_on_gpu(*a, **k):
    swap.want("te")
    return encode(*a, **k)
  pipe._encode_text = encode_on_gpu
  pipe.conditional_transformer.register_forward_pre_hook(lambda *_: swap.want("tr"))

  magic = None
  if spec.get("magic_prompt", True):
    swap.want("te")  # the magic prompt fixes its device at construction
    magic = Qwen3VlLoraMagicPrompt.from_pipeline(pipe, resolve_lora_dir(spec["weights"]))
  print(f"ideogram: loaded in {time.time() - t0:.0f}s", file=sys.stderr, flush=True)

  preset = PRESETS_4_6["V4_6_TURBO_12"]
  failed = 0
  for job in todo:
    out = Path(job["out"])
    try:
      refs = [Image.open(p).convert("RGB") for p in job.get("refs", [])]
      w, h = job.get("width"), job.get("height")
      t1 = time.time()
      caption = job["prompt"]
      if magic is not None:
        swap.want("te")
        magic.seed = job["seed"]
        aspect = "1:1" if w is None else aspect_ratio_from_size(w, h)
        caption = magic.expand(job["prompt"], aspect_ratio=aspect, reference_images=refs)
      t2 = time.time()
      image = pipe(caption, reference_images=[refs], height=h, width=w, num_steps=preset.num_steps,
                   mu=preset.mu, std=preset.std, alpha=preset.alpha, seed=job["seed"],
                   raise_on_caption_issues=False)[0]
      t3 = time.time()
      out.parent.mkdir(parents=True, exist_ok=True)
      image.save(out)
      Path(str(out) + ".json").write_text(json.dumps({
        "prompt": job["prompt"], "caption": caption, "seed": job["seed"], "size": image.size,
        "magic_s": round(t2 - t1, 1), "generate_s": round(t3 - t2, 1)}, indent=2, ensure_ascii=False))
      print(f"ideogram: {out} ({t2 - t1:.0f}s caption, {t3 - t2:.0f}s image)", file=sys.stderr, flush=True)
    except Exception as e:  # one bad job must not lose the loaded pipeline
      failed += 1
      traceback.print_exc()
      print(f"ideogram: FAILED {out}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
  sys.exit(1 if failed else 0)


if __name__ == "__main__":
  main()
