---
id: 02-lamp
title: Lamp
summary: A mouse-controlled terminal lamp with adjustable color and brightness.
suite: quick
tags: [toy, no-internal-data, terminal, tui, python, uv, interaction]
data_scope: none
hero_images:
  - screenshot:terminal
  - evidence:independent-qa/*/00-initial.png
hero_fit: contain
timeout_seconds: 3600
budget_reason: One hour allows implementing the terminal controls and validating mouse, color, and brightness behavior in a real terminal.
artifact_patterns:
  - 02_lamp.py
  - "**/*.png"
  - "**/*.svg"
external_artifacts: []
launch:
  command: [uv, run, 02_lamp.py]
  cwd: .
  kind: terminal
  port_env: PORT
---

Generate a terminal GUI, which serves as a lamp.
I should be able to use my mouse to turn it on and off, change the color or the brightness.

Create a single runnable file that I can run with ./02_lamp.py (use uv scripts format)
