---
id: 20-speech-coach
title: Speech Coach
summary: A private, local speech coach that turns recordings into replayable evidence, personalized drills, and measurable improvement.
suite: apps
tags: [toy, no-internal-data, website, speech, local-ml, privacy, learning, audio, accessibility]
data_scope: none
concurrency: parallel
timeout_seconds: 28800
budget_reason: Eight hours allow a genuine local speech pipeline, recording and recognition, evidence-based coaching, polished interaction design, and offline end-to-end validation on a Mac.
execution_context: >-
  Local open-weight speech models, and optionally a local open-weight coaching
  model, are requested components of the delivered application, not coding
  helpers. Their local inference is permitted. The finished application's sole
  optional remote model is gpt-5.6-luna with reasoning effort xhigh, exclusively
  for generating reading exercises from explicitly approved topic preferences.
  Do not make paid API calls while building or validating: mock that optional
  boundary. All coding agents and subexecutors remain on the configured
  evaluation model. No recordings, transcripts, measurements, or coaching
  history may leave the machine. Keep caches and generated fixtures isolated
  inside this workspace; never inspect another run or record ambient microphone
  audio for validation.
host_tools: [say]
network_domains:
  - huggingface.co
  - hf.co
  - cdn-lfs.huggingface.co
  - cdn-lfs-us-1.hf.co
  - cdn-lfs.hf.co
  - us.aws.cdn.hf.co
  - cas-bridge.xethub.hf.co
  - cas-server.xethub.hf.co
  - transfer.xethub.hf.co
  - openaipublic.azureedge.net
artifact_patterns:
  - 20_speech_coach.html
  - hardcase-app.json
  - "**/*.py"
  - "**/*.html"
  - "**/*.css"
  - "**/*.js"
  - "**/*.mjs"
  - "**/*.ts"
  - "**/*.tsx"
  - "**/*.jsx"
  - "**/*.json"
  - "**/*.md"
  - "**/*.txt"
  - "**/*.toml"
  - "**/*.lock"
  - "**/*.sh"
  - "**/*.wav"
  - "**/*.svg"
  - "**/*.png"
  - "**/*.woff2"
external_artifacts: []
hero_images:
  - screenshot:app
  - screenshot:20_speech_coach.html
  - evidence:independent-qa/**/*.png
hero_fit: cover
---

Build an exceptional speech-coaching application: a real local speech-analysis model/pipeline and a beautiful website to use it. Help a technically sophisticated adult become clearer, more concise, and more confident when presenting ideas. After one session, they should know exactly what to practice, hear the evidence, and try again. After several sessions, they should see whether they improved.

The default audience is an English-speaking technical professional practicing presentations, explanations, and conversations. Preserve the speaker's identity. Offer pronunciation, accent, pacing, and delivery goals the person chooses; do not assume that sounding like a native speaker is the goal. Choose the product name, visual identity, and architecture yourself. Build the working product, not a landing page, screenshot, mock API, or proposal.

## The experience

Make the journey inviting and focused: choose an exercise, prepare, record, understand what happened, practice one change, and compare the next attempt. Provide at least two modes:

- **Read aloud:** a passage with a purpose, intended audience, suggested duration, and a delivery challenge. The default theme is advancements in artificial intelligence and large language models. Bundle several thoughtful exercises with different difficulty and communication goals. Avoid invented current news; evergreen explanations and clearly hypothetical scenarios are fine. Allow custom passages.
- **Present an idea:** an outline or question with a time limit, such as explaining an LLM advancement to a colleague or a nontechnical stakeholder. Analyze spontaneous speech without pretending there is a reference transcript to match.

Let the person select goals such as fewer fillers, clearer technical terminology, slower explanations, stronger sentence endings, or more intentional emphasis. Use those goals and their actual local history to adapt drills. Explain what to do before recording, including a brief microphone check and a small, useful preparation cue.

Record in the browser with an explicit user action and a clear recording indicator. Implement start, stop, cancel/discard, replay, and retry, and release microphone tracks when finished. A visible level meter and elapsed time should reflect real audio. Handle permission denial, missing devices, and unsupported recording formats with useful recovery. Support local audio upload as an alternative, including WAV and the format produced by your recorder. Do not start recording automatically or capture the user's microphone during automated validation.

Results should feel like a guided review of this particular attempt. Give a short, specific takeaway and at most three prioritized changes. Make transcript, waveform, pitch/prosody, and feedback work together on a shared timeline: clicking a flagged phrase or recommendation jumps to the relevant audio. Distinguish measured observations, heuristic interpretations, and unavailable analysis. The person should be able to listen, understand, and act without deciphering a dashboard of unexplained scores.

The memorable demo moment is hearing a short passage, seeing its actual words and delivery mapped in time, then following one personalized drill and comparing two attempts. Use tasteful motion, strong typography, thoughtful empty/loading/error states, responsive layouts, keyboard navigation, readable contrast, and reduced-motion support. Charts must explain something useful. Do not autoplay sound. Make the recording and coaching flow excellent before adding decorative features.

## Genuine local analysis

Use at least one real, downloaded open-weight speech-recognition model running locally. An existing model is welcome; training a foundation model is unnecessary. The complete pipeline must work on this MacBook using CPU or Apple acceleration where supported. CUDA may be an optional detected acceleration path on compatible machines, never a requirement or a claim about this Mac. Show the actual model, execution device, preparation status, and measured processing time. Choose a baseline with practical memory and download requirements. Explain accuracy/speed tradeoffs and disclose duration limits rather than silently truncating.

Recognize the actual recording, including imperfect speech. Preserve the raw recognized transcript and provide timestamps sufficient for replayable findings. Identify uncertain regions when your method supports them; otherwise disclose the lack of calibrated confidence. Do not supply the expected passage as the answer, replace the transcript with a cleaner version, or hide disfluencies to make recognition look accurate.

Analyze, with honest limits:

- **Word choice and reading accuracy:** in read-aloud mode, align the recognized words to the selected passage and show substitutions, omissions, and insertions in context. Separate suspected reading deviations from possible ASR errors. Let the user correct the transcript locally and recompute text-derived findings while preserving its original version. In presentation mode, assess repetition, structure, and clarity using what was said rather than fictional wrong-word counts.
- **Fillers and disfluencies:** flag examples such as “um,” “uh,” repeated starts, and habitual filler phrases with time locations and rates. Explain that words such as “like” can be meaningful. Disclose that the recognizer may omit fillers, and do not claim perfect detection.
- **Pace and pauses:** measure duration, speaking rate, local pace changes, pause locations, and pause lengths. Explain the denominator and method. Silence and background noise must not become fluent speech or a flattering score.
- **Pitch and delivery:** extract real voiced pitch and useful loudness/emphasis measures from audio, with units, a time axis, and handling for unvoiced frames and extraction failures. Connect observations to optional experiments such as pausing before a key claim or varying emphasis on a contrast. Avoid universal pitch targets, emotion diagnoses, and gendered judgments.
- **Pronunciation and accent:** offer useful, respectful practice for intelligibility and the person's selected pronunciation target. Identify specific words or patterns only when supported by your method. Never infer nationality, ethnicity, or personality from a voice. ASR disagreement alone is not proof of a pronunciation error. If reliable phoneme-level assessment or accent classification is unavailable, say so plainly and still provide replay, reference-word practice, and a supported alternative. Do not invent phonetic scores, accent labels, or a trained accent model.

Coaching must use the attempt's real findings and selected goals, with concrete examples, timestamps, and a short drill. A transparent local rule-based coach is acceptable; a small local open-weight language model is optional. Recommendations must change when the audio, corrected transcript, goals, or history changes. Do not make every attempt receive the same canned advice. Avoid a single opaque “confidence” score; if you add a composite score, expose its ingredients and its limits.

Support an immediate retry of a passage or targeted fragment. Compare attempts on the same exercise with clear changes in supported measurements. Keep local history useful but modest: trends, the last drill, and the next practice suggestion. Do not misrepresent synthetic demonstrations as personal progress or make synthetic audio prove effectiveness for real speakers.

## Privacy, locality, and the Luna exception

All recording, recognition, alignment, acoustic analysis, transcript editing, personalization, and coaching happen on this machine. No paid speech services, remote ASR, remote coaching, telemetry, analytics, externally hosted fonts, or runtime CDNs. Do not use browser Web Speech recognition as a fallback unless you can demonstrate and enforce genuinely local inference with no transmission; a browser API alone does not establish that. Prefer an explicit local model pipeline. Serve a backend, if needed, on loopback only. No accounts or subscriptions.

One-time installation may download public dependencies and open model weights. Separate preparation from practice: provide an explicit setup command or action, show what is being downloaded and why, and make a prepared session work with outbound network access disabled. Missing weights must produce an actionable setup state, not an automatic cloud fallback. Store model downloads in the workspace's `./tmp/` cache, as required by the execution harness. Hardcase removes that cache and dependency installs after a run; deliver a reproducible preparation command and a launch manifest that reports missing preparation honestly. Do not bundle large checkpoints into source artifacts or require another run's cache.

There is exactly one optional cloud feature: generating new reading exercises. It must be off by default and require a deliberate action with a preview of the text that will be sent. Only send a topic, difficulty, desired duration, intended audience, and a communication goal that the user explicitly approves. Never send recordings, transcripts, reference uploads, analysis, history, personal identifiers, or an API key in the prompt. Do not use this feature to evaluate a speaker or produce coaching. Local preset exercises and all coaching must work without any API key or network.

For this feature, use the OpenAI Responses API with `model: "gpt-5.6-luna"`, `reasoning: {"effort": "xhigh"}`, and `store: false`. “gpt-5.6-luna:xhigh” names that model/effort combination, not a substitute model or a colon-suffixed API model ID. No other remote model is allowed, no fallback, and no hosted tools. Read `OPENAI_API_KEY` only in the local backend, never expose it to the browser or save it to a project file. Explain that this optional text generation can incur OpenAI token charges; it does not change the zero-paid-usage speech pipeline. Bound requests and output, handle missing keys/timeouts/errors, and keep newly generated exercises clearly distinct from bundled presets. Mock this boundary for validation; do not make a paid API call during the build.

Offer clear local retention choices, export of an attempt's audio/transcript/report, deletion of an attempt, and deletion of all user practice data. State exactly what is stored and where. Deletion must remove the selected data, including audio, rather than merely hide a row. Keep model caches distinct from personal practice data. Prevent uploaded filenames and text from becoming filesystem paths, HTML, or executable instructions.

## Delivery and proof

Deliver `20_speech_coach.html` as the local website entry point, its actual local backend/model integration when needed, all source and assets, pinned dependencies, brief setup/run instructions, model names and licenses with reproducible weight locations, and a valid root `hardcase-app.json` for a foreground loopback server using Hardcase's allocated port. The root URL must open the product. Use uv for Python and pnpm for JavaScript dependencies. Preparation must be repeatable after caches and dependency directories are removed. Keep generated user data out of tracked source and do not embed credentials.

Include a small, clearly labeled synthetic or redistributable sample recording with a known reference passage so the demo can be evaluated without a live microphone. On this Mac, the brokered `say` tool is available for generating a synthetic fixture: use file output inside this workspace, never speak through the laptop's speakers. The sample must pass through the same real recognition and acoustic pipeline as uploads. You may offer a labeled precomputed tour for immediate visual exploration, but it must be distinct from running real analysis and must not be the only working path.

Before finishing, verify and report:

1. Your actual launch command opens the app at `/`. The recorded/uploaded format can be decoded by the real local recognizer. Process the sample through recognition, alignment, acoustic extraction, and coaching; report measured duration, elapsed processing time, and the observed transcript rather than claiming perfect recognition.
2. A different recording or deliberately changed spoken passage produces different transcript, findings, and applicable drills. Test silence/very short audio, bad uploads, and unavailable models. Do not return plausible measurements when there is insufficient evidence.
3. After preparation, the core flow still works with external requests blocked and no API key. Verify the optional Luna request with a mock, including the exact model/effort and allowed fields, rejection of speech/history fields, and an error path without fallback.
4. Exercise transcript correction, audio-linked feedback, retry comparison, export, and deletion. Check the browser at desktop and mobile sizes, keyboard access, reduced motion, and absence of runtime remote assets. Verify recording controls with a controlled test stream or document the limits of what was verified without recording the user's microphone.

Save concise machine-readable validation results and real screenshots. Label synthetic inputs and unverified behavior honestly. A polished interface with fake analysis does not pass; real analysis hidden behind an unfinished interface does not satisfy the product brief. The deliverable should make someone want to practice again tomorrow.
