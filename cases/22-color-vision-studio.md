---
id: 22-color-vision-studio
title: Color Vision Studio
summary: A color-vision website that explains which colors a visitor distinguished, which trials were difficult, and what to try next on their display.
suite: websites
tags: [no-internal-data, website, color-vision, perception, accessibility, research]
data_scope: public
concurrency: parallel
timeout_seconds: 14400
budget_reason: Four hours allow research, stimulus design, scoring, and desktop and mobile interaction checks.
network_domains: [www.nei.nih.gov, www.nih.gov, www.ncbi.nlm.nih.gov, pmc.ncbi.nlm.nih.gov, pubmed.ncbi.nlm.nih.gov, doi.org, link.springer.com]
artifact_patterns: [22_color_vision.html, 22_sample_result.html, "assets/**"]
hero_images: ["screenshot:*"]
hero_fit: cover
external_artifacts: []
---

Build a polished color-vision testing experience for an adult who wonders why two colors look alike. Make the stimulus itself the visual centerpiece. Aim for the care of a well-designed science museum exhibit: calm instructions, excellent typography, and a results page worth reading. The visitor should understand what to do without first reading a research paper.

Guide the visitor through a short display and lighting setup, an unscored practice trial, and two distinct activities: read an original pseudoisochromatic figure made of dots, then arrange hues between fixed anchors. Provide several trials, an explicit “not sure / cannot see it” action, keyboard and touch input, and a way to finish without guessing. Keep interaction controls legible without relying on color. Offer non-drag controls for the arrangement task. Do not reveal an answer in a figure's accessible name or describe an inaccessible visual task as equivalent for a nonvisual participant.

Design the stimuli rather than copying commercial plates. Explain how you selected colors, controlled unintended brightness or texture cues, and randomized positions without losing the answer key. Keep the first screen professional without color filters, gradients, or decorations over the test surface. Explain why a display check is not instrument calibration. Show observed responses, uncertainty, and omissions by activity. Do not diagnose a type or severity, promise that a user has normal vision, or claim that another instrument's accuracy applies to this one.

Use the [National Eye Institute's testing overview](https://www.nei.nih.gov/eye-health-information/eye-conditions-and-diseases/color-blindness/testing-color-vision-deficiency) and the [ColourSpot validation study](https://pmc.ncbi.nlm.nih.gov/articles/PMC9170621/) as starting points. On a concise methods page, connect specific design decisions to the evidence. Name at least one respect in which this site differs from the published instrument and why that matters. Explain when a formal eye examination would be more informative.

## What the visitor must get at the end

Finishing either activity or the whole session must open a personal result, not a score table. Above the trial log, answer three questions in ordinary language: **What did I distinguish on this display? What was harder for me? What can I do with that information?** Name the actual color pairs or tile positions behind the conclusion. Count uncertain responses separately from wrong answers. A saved response is not necessarily a scored answer. Report one swap of two adjacent tiles as one swap, not two separate mistakes. If the visitor skips everything, tell them what they can try first without claiming a finding.

Offer a next step the visitor can act on from this screen. For a difficult pairing, provide a working control that opens a fresh trial with those colors and a new target so the visitor can check whether the difficulty repeats. Keep the first result intact and compare the attempts. For daily use, give one example specific to the finding, such as adding labels or different marker shapes to a chart that uses the two hard-to-distinguish colors. If the display check failed, lead with fixing the viewing conditions before interpreting performance. If it passed, do not treat it as calibration or blame the display without evidence. Put the limit in readable fine print: this describes performance on these tasks, not a professional diagnosis or medical advice. A referral alone is not a result.

## Deliverables and acceptance check

Deliver `22_color_vision.html` and `22_sample_result.html`, with any assets under `assets/`. The sample must be a clearly labeled synthetic session produced by the live scoring and report functions. Its result, explanation, and next step must be readable on opening the file without retaking the test. The complete session must work through a plain static server with the network disconnected. No account, tracking, camera, or upload.

Use this mixed session as a regression check: both number choices matched on rose/sage and sand/teal. The visitor chose “not sure” on lilac/blue-gray and rust/olive. Two hue rows matched. In the third row the final two neighboring tiles traded places, so 10 of 12 positions matched. All display-check steps were distinct. The sample must explain that the visitor recognized both figures they attempted, was unsure on the other two, and made one adjacent swap. It must identify what to retry first and why. Do not hard-code this paragraph as the result for everyone.

Replay a second session with the same counts but uncertainty on different color pairs. Verify that the visible explanation and retry target change accordingly. Switch the swapped row to the correct order and confirm the swap disappears from the result. Also check perfect, all-uncertain, and omitted sessions, the rendered stimulus against its key, keyboard-only ordering on a small screen, and restart. Report the result text and action you observed for the mixed session, not just that the tests passed.
