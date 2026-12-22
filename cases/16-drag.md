---
id: 16-drag
title: Drag
summary: Short night-time drag races built around launch timing, perfect shifts, drafting, and a last-second nitrous pass.
suite: apps
tags: [toy, no-internal-data, game, racing, drag, drafting, timing, controls, browser, motion]
data_scope: none
hero_images:
  - screenshot:16_drag.html
  - screenshot:app
  - evidence:independent-qa/**/*.png
timeout_seconds: 14400
budget_reason: Four hours allow tuning one short drag strip, launch and shift timing, slipstreaming, limited nitrous, and repeated playtests without building a larger racing game.
capture:
  video_seconds: 20
artifact_patterns:
  - 16_drag.html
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
  - "**/*.gltf"
  - "**/*.glb"
  - "**/*.bin"
  - "**/*.wav"
  - "**/*.ogg"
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

A browser drag-racing game inspired by PS2-era Need for Speed Underground, with modern night-racing style.

Short, mostly straight runs. Nail the launch, hit the perfect shift, tuck into someone's slipstream, then pull out and spend your nitrous to steal the finish. One more run should be the point.

One fixed three-lane course, one player car, three AI rivals on a staggered grid. A clean race takes 20–40 seconds; an unfinished race ends as DNF at 60 seconds. No open world, career, upgrades, or multiplayer.

Keyboard controls: W / Up for throttle, A/D / Left/Right to change lanes, Space to shift up, Shift for nitrous, Enter to restart immediately. Steering follows the road; lane changes are deliberate, not free-roam driving. Game controls must not scroll the page.

During the countdown the car stays still. Throttle raises RPM; releasing it lowers RPM. Launch automatically on GO, with a visible ideal RPM band: too low bogs down, too high spins the wheels. No separate launch button or false-start rule.

Make the shift window readable and satisfying. Each fresh Space press shifts once; holding it must not auto-shift. Early shifts lose acceleration, perfect shifts keep the pull, and late shifts hit the rev limiter. Gear, RPM, speed, and race progress must come from the simulation.

Drafting must depend on actually being close behind and aligned with a rival. Show when it is active, give a real acceleration advantage, and break it when the gap or alignment is lost. Nitrous is separate: four seconds of boost per race, visible and finite, with no refill. Drafting and nitrous may stack.

Sparse traffic and barriers should make lane choice matter, with a clean route always available. Contact costs speed and breaks drafting. Keep the course and rival behavior repeatable so better driving can beat a previous time. Finish order must follow actual positions, not a scripted outcome.

WebGL cars, road, and chase camera. Wet asphalt, headlight beams, tunnels, restrained neon, an engine note that makes shifts feel physical. Speed and tension without hiding the road or the shift cue. Create original/procedural cars, scenery, effects, and synthesized sound; no downloaded car models, textures, music, or NFS assets. Libraries are fine.

Results should be worth screenshotting: finish position and time, launch quality, shift breakdown, and personal best saved locally. Enter resets the heat completely, including RPM and nitrous; only the best completed time persists.

Delivery: Provide `16_drag.html` as the browser entry point. Dependencies and supporting files are allowed. If a server is needed, include a standard `hardcase-app.json` launch manifest.
