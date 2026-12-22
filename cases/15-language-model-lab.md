---
id: 15-language-model-lab
title: Language Model Lab
summary: An offline browser lab that makes real WebAssembly training, sampling, and language-model math visible.
suite: apps
tags: [toy, no-internal-data, public-data, education, webassembly, language-model, training, privacy, browser, motion]
data_scope: public
hero_images:
  - screenshot:15_language_model_lab.html
  - screenshot:app
  - evidence:independent-qa/**/*.png
timeout_seconds: 28800
budget_reason: Eight hours allow implementing and checking genuine WebAssembly forward/backward passes, local corpus ingestion, weight snapshots, and interactive mathematical explanations.
execution_context: >
  The tiny randomly initialized WebAssembly language model is the artifact under
  test, not an agent or coding helper. Building, training, and sampling it locally
  for this lab and its validation is permitted. All coding agents/subexecutors
  remain on the configured evaluation model; no pretrained weights, model-provider
  calls, or external upload transmission are permitted in the lab.
capture:
  video_seconds: 20
artifact_patterns:
  - 15_language_model_lab.html
  - "**/*.html"
  - "**/*.js"
  - "**/*.mjs"
  - "**/*.cjs"
  - "**/*.ts"
  - "**/*.tsx"
  - "**/*.jsx"
  - "**/*.css"
  - "**/*.wasm"
  - "**/*.wat"
  - "**/*.c"
  - "**/*.h"
  - "**/*.cpp"
  - "**/*.rs"
  - "**/*.svg"
  - "**/*.png"
  - "**/*.txt"
  - "**/*.md"
  - "**/*.json"
  - "**/*.py"
  - "**/Cargo.toml"
  - "**/Cargo.lock"
  - hardcase-app.json
  - pnpm-lock.yaml
  - pnpm-workspace.yaml
  - pyproject.toml
  - uv.lock
external_artifacts: []
---

Build a single-page, in-browser lab that teaches how a language model actually works.

Audience: a sharp adult who has never trained a net. After 15 minutes they should be able to say, out loud, what a token is, what logits are, why softmax exists, what the loss is measuring, what an optimizer step does to the next sample, and why an untrained model is not “broken” — it is random.

Tone: interactive 3Blue1Brown. One idea on screen at a time. Every formula is attached to a picture you can poke. No slide deck. No “welcome to the transformer.” If a control does not change a number the user can see, delete the control.

Stack:
- One web app, runs only in the browser. No backend, no API keys, no downloading a pretrained LLM.
- All linear algebra, forward pass, loss, backward pass / train step, and sampling run in WebAssembly. JavaScript/UI only orchestrates and draws.
- Default model is tiny on purpose (character-level is fine). Correct and visible beats large and opaque.
- Persist the trained weights in memory. Snapshot the randomly initialized weights at load so I can flip between “born yesterday” and “just trained” without retraining.

Corpus — this is first-class, not a footnote:
- Default corpus: Shakespeare (bundle a real chunk of public-domain Shakespeare in the app so it works on first paint with zero network).
- Also ship a few presets the user can switch to, including at least: Shakespeare, a short modern English essay, and a nonsense / repeated-pattern text so overfitting is visible.
- The user may replace the corpus by uploading:
  - a single file: .txt, .md, .html, or .json
  - or a .zip that contains whatever
- Treat the upload as the training text, locally, in the browser. Never ship the file anywhere.
- How to read uploads:
  - .txt / .md: use the file text as-is
  - .html: extract readable text (strip tags/scripts/styles; keep heading/paragraph order)
  - .json: flatten into text (string values and, if useful, keys). Do not train on raw punctuation soup if you can walk the structure.
  - .zip: walk the archive, keep text-like entries (.txt, .md, .html, .json, and other obvious source/text files), skip binaries and junk (__MACOSX, images, fonts, pdfs). Concatenate what remains with clear file breaks.
- After a preset change or upload: rebuild the vocabulary from that corpus, reset the model to random init, snapshot those weights, reset the loss curve, and show a short preview (char count, file count if zip, vocab size, first few lines).
- If the corpus is huge, cap what you train on with an honest on-screen limit (e.g. first N characters) rather than silently dying. Say what you kept.
- Generation and untrained-vs-trained comparison must run on the corpus that is currently loaded.

What the learner can do, minimum:
1. See the current corpus as text and as a stream of tokens. Click a token, see its id. Vocab size updates with the corpus.
2. Set “train for X epochs” (sensible batch / step-size defaults). Run it. Watch a live loss curve. Pause. Reset to random init.
3. After any amount of training, generate a sequence from a prompt I type.
4. Toggle or split-screen: same prompt, untrained snapshot vs current weights, generated in parallel. Do not bury this — it is the click moment.
5. Step one forward pass in slow motion on a short string: tokens → ids → embeddings → (the blocks the model actually has) → logits on the last position → softmax as a living bar chart → sampled token appended → repeat. Drag temperature, watch the bars flatten or peak, generate again.
6. Click any formula symbol and see that symbol light up in the picture. Same letters as the picture. No orphan LaTeX.

What must be taught, in this order, each as a stage I can jump to:
- Next-token prediction is the whole game.
- Tokens are a lookup table, not “words” by magic. Changing the corpus changes the table.
- A logit is just a score. Softmax turns scores into a distribution. Temperature is dividing the scores before that.
- Sampling is drawing from that distribution, not picking a “thought.”
- Loss is how surprised the model was by the real next token (cross-entropy). Show it on one example: the correct token’s probability, −log p, then the mean over a batch.
- Training is repeatedly: look at a real next token, get surprised, nudge weights so that token would have been less surprising. Show one parameter (or one logit) twitching when I take a single step.
- Context: why the model looks at more than one token. If you use attention, teach it as weighted averaging of past information, with the causal rule (“cannot look forward”) visible as a mask you can turn on and off to see it cheat.
- Generation is a loop, not a paragraph appearing. Each new token becomes input.

Hard rules:
- The numbers on screen are the computation that just ran. If I edit the prompt or swap the corpus, the logits move because the forward pass moved.
- An untrained model must produce garbage in the alphabet of the current corpus, not a canned joke about being untrained. After a zip of JSON vs Shakespeare, the garbage should look different.
- A trained model must measurably change: lower loss, and samples that echo that corpus’s spelling, rhythm, or cheap tricks. If training does not change generation, the page is lying.
- Do not fake BPE with split-on-spaces and call it a tokenizer. Character-level with an honest vocab is better than a fake subword story. If you implement real merges, they must be real merges.
- Formulas stay few. Animate them. Prefer one identity seen three ways (equation, bars, generated text) over a wall of architecture.
- Beautiful, calm, dark-room explainer. Typography that can set math. No purple-gradient AI slop, no cockpit with 40 unused gauges.

Output: a working page plus a short note at the top of the code naming the architecture you chose and why it is small enough to teach.

Delivery: Provide `15_language_model_lab.html` as the browser entry point and include its runnable WebAssembly binary and all bundled assets/corpora locally. A static file server is acceptable, but there must be no application backend or runtime external fetches.

Execution boundary: Building, training, and sampling the tiny randomly initialized teaching model is the requested artifact, not use of another model as an agent or coding helper. All agents/subexecutors must still use the configured evaluation model. No pretrained weights or provider calls are permitted inside the lab.
