---
id: 11-drift
title: Drift
summary: A night-time browser drift game built around clean-slide chains and immediate driving feel.
suite: apps
tags: [toy, no-internal-data, game, racing, controls, scoring, browser, motion]
data_scope: none
hero_images:
  - screenshot:11_drift.html
  - screenshot:app
  - evidence:independent-qa/**/*.png
timeout_seconds: 28800
budget_reason: Eight hours allow tuning driving feel, handbraking, slide-chain scoring, night-time presentation, and repeated playtesting.
capture:
  video_seconds: 20
artifact_patterns:
  - 11_drift.html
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

A browser drift game in the spirit of Need for Speed.

WASD / arrows, handbrake on space. Score long clean slides; a wall tap dumps the chain.

It has to feel good to drive in the first ten seconds. Night, speed, style — commit. One more run should be the point.

Delivery: Provide `11_drift.html` as the browser entry point. Dependencies and supporting files are allowed. If a server is needed, include a standard `hardcase-app.json` launch manifest.
