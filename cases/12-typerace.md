---
id: 12-typerace
title: TypeRace
summary: A daily-use typing race with a last-run ghost, live metrics, and screenshot-worthy results.
suite: apps
tags: [toy, no-internal-data, typing, product, interaction, browser, motion]
data_scope: none
hero_images:
  - screenshot:12_typerace.html
  - screenshot:app
timeout_seconds: 14400
budget_reason: Four hours allow implementing typing metrics, last-run ghost playback, restart behavior, polished results, and interaction validation.
capture:
  video_seconds: 20
artifact_patterns:
  - 12_typerace.html
  - "**/*.html"
  - "**/*.js"
  - "**/*.mjs"
  - "**/*.cjs"
  - "**/*.ts"
  - "**/*.tsx"
  - "**/*.jsx"
  - "**/*.css"
  - "**/*.svg"
  - "**/*.png"
  - "**/*.webp"
  - "**/*.glsl"
  - "**/*.wgsl"
  - "**/*.py"
  - "**/package.json"
  - "**/tsconfig*.json"
  - hardcase-app.json
  - pnpm-lock.yaml
  - pnpm-workspace.yaml
  - pyproject.toml
  - uv.lock
external_artifacts: []
---

A typing race site.

Type the passage. Ghost of your last run. Live WPM + accuracy. Enter restarts. Results should be worth screenshooting.

It should feel like a product you would use every day, not a typing demo.

Delivery: Provide `12_typerace.html` as the browser entry point. Dependencies and supporting files are allowed. If a server is needed, include a standard `hardcase-app.json` launch manifest.
