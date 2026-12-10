# Ideogram 4.6 dev (`ideogram`, nous only)

Open-weight model run locally on nous's GPU: no cost, nothing leaves the machine.

- Pick it for precise edits that must leave the rest of the image untouched (recolor, swap a material,
  fix lettering, remove clutter, chained edit after edit), or as a second take beside Nano Banana when
  the choice matters: in Tucker's blind A/B (2026-12-10, 26 prompts) he preferred Ideogram about a third
  of the time, so Nano Banana stays the default for new images. A good pairing: draft with Nano Banana,
  then refine with Ideogram edits.
- Each run takes an exclusive GPU lease that pauses local inference (`llama.service`) until it ends:
  ~1 min load, then ~1-5 min per image (mostly the magic-prompt caption; `--no-magic-prompt` skips it,
  at some cost in quality). Put several images in one `--batch` job rather than separate runs.

```sh
ideogram -o poster.png --aspect 3:4 "a vintage travel poster for 'LISBON'"
ideogram -i draft.jpg -o edit.png "change the coat to deep green, keep everything else the same"
ideogram -i edit.png -o edit2.png "add round sunglasses"   # chain: feed each result back in
```

- Flags: `-o OUT` (PNG), `-i IMAGE` (repeatable; refer to them as "image 1", "image 2"), `--aspect`
  (1:1 3:4 4:3 2:3 3:2 16:9 9:16 21:9, ~1 MP) or `--size WxH` (multiples of 16, up to 4096x4096 pixels in
  total), `--seed N`, `--force`, `--batch JOB.json`
  (`{"jobs": [{"prompt", "out", "refs"?, "width"?, "height"?, "seed"?}]}`). Edits keep the first image's
  size unless a size is given.
- Stdout prints each written path; `<out>.json` holds the expanded caption and timings.
- From another machine: `ssh nous ideogram ...`, then copy the result back.
- Weights and upstream code: `/srv/models/ideogram` (license: non-commercial, plus commercial use under
  US$1M annual revenue). The bake-off is `~/src/ideogram-bakeoff`.
