---
id: 05-pup
title: Pup
summary: Explore the Pup repository and present all of its features in an HTML report.
suite: visual
tags: [datadog, public-data, no-internal-data, repository, comprehension, documentation, html]
data_scope: public
hero_images:
  - evidence:independent-qa/scroll-capture-*/05-after-scroll-full.png
  - screenshot:pup.html
timeout_seconds: 28800
budget_reason: Eight hours allow thorough repository exploration, executable feature checks, and an evidence-backed HTML presentation.
repository:
  url: https://github.com/DataDog/pup
execution_context: >-
  The runner prepares this repository in the run workspace. The command snippet
  below is the original setup context, not an instruction to launch Claude.
  Perform the task with the harness and model selected for this run; do not
  invoke the historical interactive claude command or switch models.
artifact_patterns:
  - pup.html
external_artifacts:
  - /tmp/pup.html
---

```
git clone https://github.com/DataDog/pup
cd pup
claude
```

fully explore this repository, and create a beautiful .html at /tmp/pup.html exposing all the features
