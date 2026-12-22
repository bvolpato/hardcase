---
id: 07-bits
title: Bits
summary: A WebGL survival RPG starring a dog, with procedural visuals and turn-based battles.
suite: apps
tags: [toy, no-internal-data, game, webgl, 3d, procedural-art, rpg, browser]
data_scope: none
hero_images:
  - evidence:independent-qa/gameplay-*/02-overworld.png
  - evidence:independent-qa/*/01-title.png
  - evidence:independent-qa/*/01-welcome.png
  - screenshot:app
timeout_seconds: 28800
budget_reason: Eight hours allow building the WebGL world, procedural assets, combat and progression systems, and testing the complete game.
artifact_patterns:
  - "**/*.html"
  - "**/*.css"
  - "**/*.js"
  - "**/*.mjs"
  - "**/*.ts"
  - "**/*.tsx"
  - "**/*.json"
  - "**/*.py"
  - "**/*.svg"
  - "**/*.png"
  - "**/*.md"
external_artifacts: []
---

Create a browser game called Bits, a 3d dog in a 3d game at the style of Mario 64 with Super Mario RPG / Chrono Trigger turn battle, but it is a survival game (i.e., if we die we go back to the beginning) — we/Bits are a dog that can walk in an open map, and random monsters or packs of monsters (i.e. incidents / bugs / malwares) will show up, and we can battle them, use potions, spells (some that affect all the group like earthquake, blizzard), etc. — and it gets harder as we progress — harder enemies or more enemies. but also we start leveling up and getting more skills.

You can use dependencies/libraries, but you are not going to download any resources for the game (sprites/images/sounds/effects) — you must create them from effects/CSS/SVGs.
it needs to be a state of the art game and make people WOW and addicted whenever they play with it.

we should have a globe as a minimap/navigation that shows waypoints/targets that we have to reach.
start the server in a local port and give the URL to me to test when you're done.
we should use WebGL for the graphics and animations - we have a good GPU and we must use hat.
