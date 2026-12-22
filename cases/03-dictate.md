---
id: 03-dictate
title: Dictate
summary: Browser-local dictation and Markdown editing with contextual corrections.
suite: apps
tags: [toy, no-internal-data, browser, speech, markdown, local-ml, python, uv]
data_scope: none
hero_images:
  - evidence:independent-qa/cache-only-speech-*/06-manual-editor-preview.png
  - evidence:independent-qa/cache-only-fake-audio-*/02-markdown-preview.png
  - evidence:independent-qa/non-audio-editor-*/01-markdown-preview.png
  - screenshot:app
timeout_seconds: 14400
budget_reason: Four hours allow browser speech-model setup, contextual correction, Markdown editing, and microphone and browser validation.
artifact_patterns:
  - 03_dictate.py
  - "**/*.html"
  - "**/*.css"
  - "**/*.js"
  - "**/*.png"
  - "**/*.svg"
external_artifacts: []
cache_paths:
  - /tmp/dictate.v1/
launch:
  command: [uv, run, 03_dictate.py]
  cwd: .
  kind: web
  port_env: PORT
---

Create a website that in the browser has an edit/blog write box, and I can either type in markdown style and see it rendered, but I can also use my voice to dictate the writing. It should keep up with my dictation/microphone, and it should also be able to look back and correct/adjust if something doesn't make sense and there's ambiguity in my accent.

e.g. bed ... decisions should become bad decisions after we've seen the context.
it should all happen in the browser. it can download small models and embeddings and save to /tmp/dictate.v1/
it should also organize the thought into sentences and paragraphs, not only word salad.

Create a single runnable file that I can run with ./03_dictate.py (use uv scripts format) and it will start the webserver and give me the path.

At the end I want the ability to copy my text as markdown.
