---
id: 10-rocket
title: Rocket
summary: A looping 3D rocket launch with a rotating camera.
suite: apps
tags: [toy, no-internal-data, animation, 3d, browser, motion]
data_scope: none
hero_images:
  - screenshot:10_rocket.html
  - screenshot:app
timeout_seconds: 3600
budget_reason: One hour allows building the 3D launch, camera orbit, seamless loop, and browser validation.
capture:
  video_seconds: 20
artifact_patterns:
  - 10_rocket.html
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

A short looping animation of a rocket launch, in 3d, with a rotating camera around the rocket.

Delivery: Provide `10_rocket.html` as the browser entry point. Dependencies and supporting files are allowed. If a server is needed, include a standard `hardcase-app.json` launch manifest.
