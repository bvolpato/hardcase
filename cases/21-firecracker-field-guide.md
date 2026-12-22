---
id: 21-firecracker-field-guide
title: The Firecracker Field Guide
summary: A professionally edited, illustrated short book about booting, isolating, and operating a Firecracker microVM.
suite: learning
tags: [no-internal-data, book, pdf, technical-writing, systems, illustration]
data_scope: public
concurrency: parallel
timeout_seconds: 14400
budget_reason: Four hours allow source research, technical editing, original diagrams, typesetting, and inspection of the rendered book.
network_domains: [github.com, api.github.com, raw.githubusercontent.com, firecracker-microvm.github.io, www.usenix.org]
artifact_patterns: [21_firecracker.pdf, 21_firecracker_page1.png]
hero_images: ["artifact:21_firecracker_page1.png"]
hero_fit: contain
external_artifacts: []
---

Write, edit, illustrate, and typeset a short technical book about microVMs and Firecracker. A platform engineer who knows containers but has never started a microVM is your reader. Give the book the editorial care of an O'Reilly engineering book: precise prose, useful figures, examples that survive scrutiny, and an argument that carries across chapters. Create an original title and visual identity. Do not copy a cover, use publisher marks, or imply that O'Reilly published it.

Follow a team deciding how to run short-lived, mutually untrusted jobs. Take one job from the host API request to its first useful guest response. Draw where the host kernel, KVM, VMM, guest kernel, root filesystem, and virtual devices sit. Show what isolation each boundary provides and what remains the operator's responsibility. Return to that same drawing when you explain the jailer and diagnose a guest that boots but cannot serve its first request.

Give the reader a worked first boot pinned to one actual Firecracker release and architecture. Keep paths, JSON, API calls, expected observations, and cleanup consistent across pages. Distinguish a disposable Linux/KVM lab from a production host. Do not change this machine, request privileged access, or claim you booted a VM if you only checked the procedure against source. End with a choice between a container, a cold microVM, and a restored snapshot for the opening workload. Name a change in requirements that would reverse your recommendation.

Read the [Firecracker project and release documentation](https://github.com/firecracker-microvm/firecracker) and the [NSDI systems paper](https://www.usenix.org/conference/nsdi20/presentation/agache). Cite versioned sources beside the claims that need them. Distinguish the paper's measurements, including their measurement boundaries, from your own examples. Do not invent performance numbers, terminal output, or citations.

Deliver `21_firecracker.pdf`, **26 to 34 pages total**, including the cover and references. The first page is the actual cover. Use searchable text, working contents and references, readable code, page numbers, and original annotated diagrams. Do not pad the page count with dividers or blank pages. A reader should be able to identify a trust boundary from a figure, recover from a failed boot using the book, and find the source for a performance claim without hunting through the bibliography.

Render page one of the **finished PDF** to `21_firecracker_page1.png`. Use the full uncropped page with the original aspect ratio and a 1200-pixel longest side. Do not create separate cover art for the thumbnail. With Poppler, use `pdftoppm -f 1 -l 1 -singlefile -scale-to 1200 -png 21_firecracker.pdf 21_firecracker_page1`. Inspect a contact sheet of the whole book and full-size pages with code, diagrams, and references. Fix clipping, unreadable labels, and awkward page breaks. Report the page count and exactly what you verified.
