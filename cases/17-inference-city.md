---
id: 17-inference-city
title: Inference City
summary: A living miniature city that teaches LLM serving through deterministic request traffic, batching, prefill, decode, and a visible KV-cache allocator.
suite: learning
tags: [toy, no-internal-data, education, llm, inference, simulation, scheduling, browser, motion]
data_scope: none
hero_images:
  - screenshot:17_inference_city.html
  - screenshot:app
  - evidence:independent-qa/**/*.png
timeout_seconds: 14400
budget_reason: Four hours allow building a bounded event-driven serving simulator, an interactive city, reproducible policy comparisons, and numerical and browser checks without implementing a real inference engine.
capture:
  video_seconds: 20
artifact_patterns:
  - 17_inference_city.html
  - "**/*.html"
  - "**/*.css"
  - "**/*.js"
  - "**/*.mjs"
  - "**/*.cjs"
  - "**/*.ts"
  - "**/*.tsx"
  - "**/*.jsx"
  - "**/*.svg"
  - "**/*.png"
  - "**/*.webp"
  - "**/*.json"
  - "**/*.md"
  - "**/*.glsl"
  - "**/*.wgsl"
  - "**/package.json"
  - "**/tsconfig*.json"
  - hardcase-app.json
  - pnpm-lock.yaml
  - pnpm-workspace.yaml
external_artifacts: []
---

Build **Inference City**, a beautiful browser-based miniature city that makes LLM inference serving understandable by letting people operate it.

Audience: a technically curious person who knows that an LLM produces tokens, but cannot explain why a long prompt can delay somebody else's response, why batching helps, or why memory fills up while a model is answering.

The first screen should already be alive. Requests arrive at a station, queue at the scheduling gate, visit a prefill workshop, and produce a stream of tokens at a decode district. A visible memory neighborhood holds their KV-cache blocks. Follow one request through the whole journey, then zoom out and see the system struggle with a rush hour. Make people want to poke it.

This is an explicitly labeled **educational simulation**, not a real model, a GPU benchmark, or a production capacity planner. No model downloads, model-provider calls, backend, credentials, or production data. A local static server and bundled libraries are fine. At runtime the app works without external network requests.

## The experience

- A cohesive animated city, preferably isometric or lightly 3D. Give requests persistent identities and colors. Actual queued requests, active work, and allocated memory must correspond to things on screen. Roads, buildings, tokens, and motion should explain the system, not hide it behind decoration.
- Start with a readable default scenario and a short guided sequence: follow one request, create a burst, introduce a long prompt, compare scheduling, then constrain memory. Introduce explanations when the relevant behavior happens.
- Pause, resume, advance one simulation event, change playback speed, reset, and replay a seed. Playback speed changes presentation only, never the simulated results. Honor reduced motion. Keep a usable text/table view of the same state.
- Click a request to inspect arrival, prompt length, target output length, progress, first-token time, completion time, wait reason, and owned cache blocks. Click a memory block to find its owner.
- Show the currently scheduled batch and explain why a waiting request was not admitted: sequence limit, token budget, memory, or scheduling policy. Do not collapse these into a generic "busy" state.

## A real simulator under the picture

Implement a deterministic, event-driven model with an independent simulation clock. Rendering observes it. Dropped frames, background tabs, and changing playback speed must not alter the event trace.

Bound the scope to one simulated GPU with separate prefill/decode *visual* districts sharing the same compute resource and KV-cache pool. The districts are not two GPUs; do not accidentally let both run concurrently without charging shared compute time. No distributed serving, speculative decoding, prefix sharing, swapping, or model-weight loading is required.

Each request has a stable ID, arrival time, positive integer prompt/output lengths, and an optional cancellation time. Generate a finite workload once from a seed, then replay that exact workload for every policy comparison. User edits either start a new scenario or become explicit timestamped events; document which.

Model these mechanisms:

1. **Prefill:** process prompt tokens, either all at once or in chunks. Finishing the final prompt chunk emits the first output token. If the requested output length is one, the request is complete at that point.
2. **Decode:** each scheduled decode step consumes the previously emitted token, extends that request's cache, and emits one more token. A batch can advance several different sequences by one token each, not one sequence by arbitrarily many tokens at once.
3. **Batching:** support a static-batch baseline whose membership stays fixed until that batch drains, and continuous batching that can admit replacements at iteration boundaries. Include an independently visible chunked-prefill setting. Explain the scheduling order and token/sequence budgets; both policies must use the same underlying timing and memory model.
4. **Timing:** choose and expose a simple deterministic cost equation for a compute iteration based on prefill work, decode work, and batch overhead. Display its units, parameters, and limitations. It is a teaching approximation, not measured hardware performance. Do not tune hidden multipliers per policy to force a winner.
5. **KV cache:** allocate fixed-size token blocks from a finite pool with explicit ownership. For a request, cached tokens are processed prompt tokens plus completed decode steps. Partial blocks still occupy a whole block. Show used token slots, allocated block capacity, internal waste, and free blocks separately. Release every owned block when a request finishes or is cancelled.
6. **Admission and pressure:** admission must prevent memory overcommit and deadlock. A conservative maximum-length reservation is acceptable if reserved and actually populated space are shown separately. State your policy and reject an impossible request explicitly. Do not silently shrink prompts, shorten outputs, discard work, or invent more memory.
7. **Cancellation:** cancelling a queued or active request frees its resources under a documented event-boundary rule, leaves a visible terminal record, and does not count it as a successful completion. Define deterministic ordering for simultaneous arrivals, compute completions, and cancellations.

## Experiments people can run

Ship at least four small, well-chosen finite workloads:

- **Morning commute:** mostly short prompts and short responses.
- **The enormous document:** a long prefill arrives while other requests are decoding. Compare whole-prompt and chunked prefill.
- **Rush hour:** a burst with mixed prompt and response lengths exposes queueing and static-batch inefficiency.
- **Memory squeeze:** long-lived requests fill the cache, and a scheduled cancellation releases space. Include one impossible request whose rejection is visible.

Expose a few meaningful controls: workload/seed, arrival intensity or burst size, sequence limit, iteration token budget, prefill chunk size, cache capacity, and policy. Avoid a wall of knobs. Make configuration changes and their effect on replay explicit.

Provide a side-by-side comparison or ghost replay using identical requests, arrivals, cancellations, timing constants, and resource limits. Let users inspect tradeoffs without claiming one policy is always better.

All metrics come from recorded events: time to first token from arrival, inter-token gaps, end-to-end latency, generated output tokens per simulated second, completed requests, rejected/cancelled requests, queue length, and cache occupancy. Define observation windows, populations, units, and percentile rules. Missing measurements stay missing: an unfinished request is not a zero-latency success, and a one-token response has no inter-token interval. A time-weighted simulated compute-busy fraction is fine; do not call it measured GPU utilization.

## Evidence and delivery

Keep the simulation core callable without the renderer. Include a short command that runs deterministic scenarios and verifies request accounting, cache ownership/capacity, output counts, event ordering, and trace-derived metrics. Cover a one-token response, a non-multiple-of-block-size prompt, cancellation, an impossible request, and replay at different presentation speeds. Save a compact machine-readable validation result and an example event trace/config export that can be replayed.

The screen is a view of this computation. No random chart wiggles, prerecorded winning runs, cosmetic memory meters, or placeholder controls. If a comparison produces no improvement, show the result honestly. Separate checks you actually ran from assumptions.

Aim for a charming, legible miniature with the clarity of an interactive science museum exhibit. Strong typography, restrained color, satisfying motion, useful tooltips. Not a generic monitoring dashboard with a city illustration pasted above it.

Provide `17_inference_city.html` as the entry point, all required local assets, the simulation checks, and brief launch instructions. Use pnpm if dependencies are needed. A static server is sufficient; if a managed process is needed, include a standard `hardcase-app.json` launch manifest. Include a 20-second demonstration worth capturing, but do not autoplay audio.

Conceptual references, not a requirement to reproduce vLLM internals: [chunked prefill and scheduling tradeoffs](https://docs.vllm.ai/en/stable/configuration/optimization/), [paged KV-cache blocks](https://docs.vllm.ai/en/v0.8.0/design/kernel/paged_attention.html). Explain the simulator's own rules rather than presenting it as a faithful implementation of a particular engine.
