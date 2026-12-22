---
id: 04-customers
title: Customers
summary: Generate a customer CSV and build a beautiful data-distribution report.
suite: visual
tags: [toy, public-data, no-internal-data, data, csv, visualization, repository, html]
data_scope: public
hero_images:
  - screenshot:customers.html
  - evidence:independent-qa/*/01-overview*.png
  - evidence:independent-qa/*/customers-overview.png
timeout_seconds: 3600
budget_reason: One hour allows preparing the customer dataset, examining its distributions, and validating the generated HTML report.
repository:
  url: https://github.com/datablist/sample-csv-files
execution_context: >-
  The runner prepares this repository in the run workspace. The command snippet
  below is the original setup context, not an instruction to launch Claude.
  Perform the task with the harness and model selected for this run; do not
  invoke the historical interactive claude command or switch models.
artifact_patterns:
  - customers.html
  - customers-1000.csv
  - "**/customers-1000.csv"
external_artifacts:
  - /tmp/customers.html
---

```
git clone https://github.com/datablist/sample-csv-files
cd sample-csv-files
claude
```

generate customers-1000.csv -- then and create a beautiful .html at /tmp/customers.html exposing all the features showcasing the data distribution
