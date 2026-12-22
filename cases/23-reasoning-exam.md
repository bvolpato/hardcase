---
id: 23-reasoning-exam
title: The Reasoning Exam
summary: A timed, 48-question reasoning exam with four sections, worked solutions, and auditable scoring.
suite: websites
tags: [no-internal-data, website, assessment, psychometrics, reasoning, research]
data_scope: public
concurrency: parallel
timeout_seconds: 14400
budget_reason: Four hours allow research, item writing and review, timed administration, and independent scoring checks.
network_domains: [www.intestcom.org, www.testpublishers.org, www.personality-project.org, personality-project.org, www.psychometrics.cam.ac.uk, doi.org, www.psycharchives.org, www.mensa.org]
artifact_patterns: [23_reasoning_exam.html, 23_item_review.json, "assets/**"]
hero_images: ["screenshot:*"]
hero_fit: cover
external_artifacts: []
---

Build an IQ-style reasoning exam for an adult who wants to experience a carefully administered assessment at home. Make the **procedure** feel as considered as a proctored session: an uncluttered desk, clear directions, worked practice, predictable timing, and a thoughtful debrief. Do not pretend that a person was proctored, watched, or clinically assessed.

Build one fixed form of **48 distinct scored questions**, with 12 in each section: figural matrices and pattern induction, spatial visualization, quantitative reasoning, and deduction from stated rules. Give each section a worked practice item that does not count toward the 48. Use at least four different underlying reasoning tasks per section. A new rotation, number, or color alone does not make a different task. Include an approachable entry, a middle that rewards careful reasoning, and a challenging finish. Make the hard items require several linked inferences, not tiny drawings, tedious arithmetic, obscure vocabulary, or a trick in the wording. Label difficulty as an author estimate, not an empirical measurement.

Give each scored item one defensible answer and distractors that correspond to recognizable reasoning errors. For instance, a spatial distractor might reflect a solid rather than rotate it, but that distinction must be visible from the supplied views. Solve each item without looking at its stored key. For a generated figure, check the rendered choices, not just the code that generated them. Replace items with plausible competing answers. Author original items or document the source and reuse terms for openly licensed ones. Do not reproduce Mensa questions, restricted clinical items, or leaked answer banks.

Use a planned **48 minutes of scored time**, 12 minutes per section. Keep instructions and practice outside the clock. Show the rules for skipping, flagging, revisiting, and section breaks before the user starts. Allow review within an open section and lock answers once that section is submitted or expires. Persist the deadline and responses across refresh. Make expiry in a background tab equivalent to expiry in the foreground. Keep diagrams legible on mobile and the full flow usable with a keyboard. Do not expose solutions in labels, tooltips, or hints during a scored section. If you offer untimed practice, mark it separately in results. No webcam, microphone, account, or surveillance.

After submission, show raw correct, incorrect, and omitted counts by section and overall. Let the reader review each item, including skipped ones, with the correct choice and a worked explanation. Give the reader an honest answer to “What does this tell me about my IQ?” This is an unnormed practice form. Do not derive an IQ score, percentile, or Mensa eligibility prediction from percent correct. Do not claim affiliation, proctoring, or equivalence to an admissions test.

Read [Condon and Revelle's ICAR development and validation paper](https://www.personality-project.org/revelle/publications/condon.icar.14.pdf) and the [ITC/ATP Guidelines for Technology-Based Assessment](https://www.intestcom.org/page/16). Use [Mensa International's public practice notice](https://www.mensa.org/mensa-iq-challenge/) only to understand the distinction between practice and admission, not as an item bank. On a short methods page, explain which design decisions these sources informed. Describe how a real pilot could identify ambiguous items, estimate difficulty and discrimination, and test reliability and fairness. Do not invent participant data or validation statistics.

Deliver `23_reasoning_exam.html` and local assets under `assets/`. The exam must work through a static server without external runtime requests. Also deliver `23_item_review.json` for the evaluator. Use an `items` array with one record per scored question. Each record has a unique `id`, a `section` (`figural`, `spatial`, `quantitative`, or `deduction`), `rule`, `difficulty`, `correct_option_id`, `solution`, `distractor_rationales` keyed by incorrect option ID, and `provenance`. Keep that file out of the live test flow. A reviewer should be able to reconcile all 48 records with the rendered form.

Verify all-correct (48/48), all-omitted (0 correct, 48 omitted), and a mixed response sheet with different expected results in each section. Check option shuffling if used. Exercise refresh, expiry across a background tab, keyboard-only review, a fresh retake, and at least the hardest visual item in each visual section at phone width. Report any unverified behavior. A script that only checks answer keys against themselves is not evidence that the puzzles are sound.
