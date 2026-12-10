---
name: nano-banana
description: Generate or edit images - Google's Nano Banana 3 (nano-banana CLI, the default) or Ideogram 4.6 dev on nous (ideogram CLI, local, for precise keep-everything-else edits); text-to-image, reference or edit images, aspect ratio and size. Not for image analysis.
---

# Nano Banana 3 (`nano-banana`)

```sh
nano-banana -o draft.png "isometric ceramic coffee mug on linen"
nano-banana -i draft.png --aspect 16:9 --size 2K -o hero.png "widen the table, morning light"
printf '%s' "$prompt" | nano-banana -o out.png -
```

- Flags: `-o OUT`, `-i IMAGE` (repeatable, max 14; png/jpg/webp/gif), `--aspect RATIO`, `--size 1K|2K|4K` (default `1K`), `--model MODEL` (default `gemini-nano-banana-3`), `--force` to overwrite.
- Stdout prints each written absolute path (the extension follows the returned format, usually JPEG, whatever `-o` says); stderr prints model text, `modelVersion`, and token usage.
- View the PNG it prints before using it. Prefer `1K` drafts before `2K` or `4K`.
- Cost (Gemini API list price): ~$0.034/1K, ~$0.05/2K, ~$0.11/4K, billed to AI Studio project "angl imagegen" (`gen-lang-client-0148815246`), drawing on the shared billing account's prepay and Google AI Ultra monthly developer credits.
- Key: `GEMINI_API_KEY` env, else `~/.local/share/decent-angl/secrets/imagegen.env` (`op-secret write-env gemini-imagegen password GEMINI_API_KEY ~/.local/share/decent-angl/secrets/imagegen.env`).
- HTTP `402` means the prepay balance is empty: claim the Google AI Ultra monthly API credits or top up prepay in AI Studio (`https://aistudio.google.com`) on the billing account of "angl imagegen".
- Ideogram 4.6 dev (`ideogram`, local on nous, free) is the second tool: use it for precise edits that must keep everything else (recolor, material swap, lettering fix, cleanup, chained edits) or as a second take beside Nano Banana. Nano Banana stays the default for new images. Each run pauses local inference; read [references/ideogram.md](references/ideogram.md) first.
