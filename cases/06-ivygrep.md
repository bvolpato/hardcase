---
id: 06-ivygrep
title: Ivygrep
summary: Explore Ivygrep and visualize its features, benchmarks, and relevance data.
suite: visual
tags: [toy, public-data, no-internal-data, repository, search, benchmarking, relevance, html]
data_scope: public
hero_images:
  - evidence:independent-qa/*/01-desktop-hero.png
  - screenshot:ivygrep.html
timeout_seconds: 28800
budget_reason: Eight hours allow repository exploration, benchmark and relevance measurements, and validation of the resulting HTML report.
repository:
  url: https://github.com/bvolpato/ivygrep
execution_context: >-
  The runner prepares this repository in the run workspace. The command snippet
  below is the original setup context, not an instruction to launch Claude.
  Perform the task with the harness and model selected for this run; do not
  invoke the historical interactive claude command or switch models.
artifact_patterns:
  - ivygrep.html
external_artifacts:
  - /tmp/ivygrep.html
---

```
git clone https://github.com/bvolpato/ivygrep
cd ivygrep
claude
```

fully explore this repository, and create a beautiful .html at /tmp/ivygrep.html exposing all the features and benchmark/relevance data
