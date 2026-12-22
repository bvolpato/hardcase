---
id: 24-linear-regression-film
title: A Line Through the Noise
summary: An original narrated math film that makes linear regression and mean squared error visible and testable.
suite: motion
tags: [no-internal-data, video, math, education, animation, technical-writing]
data_scope: none
concurrency: parallel
timeout_seconds: 14400
budget_reason: Four hours allow storyboarding, mathematical checks, animation, narration, captions, and final encoding.
host_tools: [say]
artifact_patterns: [24_regression.mp4, 24_regression_poster.png, 24_regression.vtt]
hero_images: ["artifact:24_regression_poster.png"]
hero_fit: contain
external_artifacts: []
---

Make a finished, narrated film called *A Line Through the Noise*. Teach linear regression and mean squared error to someone who can read a graph but has never fitted a line. Aim to match or surpass the explanatory quality of a 3Blue1Brown lesson: pose a question worth answering, use motion to reveal the math, and give the viewer time to predict the next step. Invent your own visual language, narration, and assets. Do not imitate a presenter's voice or reuse another video's footage, music, or branding.

Start with a small dataset and two plausible candidate lines. Before displaying a formula, ask which line should win and let the viewer decide. Track one point through its prediction, signed vertical residual, and squared error. Give all residuals the same treatment so the viewer can see why signs must not cancel and why a large miss matters. Keep data, axes, colors, units, and notation consistent as the story moves from the plot to the arithmetic.

Work one example that a viewer can check by hand. Show the sum, divide by the number of observations, and label the squared units. Distinguish vertical residuals from perpendicular distances. Move slope and intercept, show the corresponding change in the loss, and identify the least-squares fit of the same dataset. Introduce an outlier and ask for a prediction before revealing what changes. End with a fresh example that tests whether the viewer can transfer the idea. Do not imply that a low training loss proves causation or good predictions on unseen data.

Deliver a four- to six-minute `24_regression.mp4` with H.264 video at 1280×720 or higher, at least 24 fps, intelligible narration, and a total size below 32 MiB. Supply synchronized WebVTT captions in `24_regression.vtt` and a real frame from the movie as `24_regression_poster.png`. Local text-to-speech is acceptable. Use deliberate pauses and readable type rather than a slide deck read aloud. No paid voice or rendering services.

Independently recompute the example, both candidate losses, and the fitted coefficients. Check them against frames from the final encode. Inspect the beginning, the transition from residuals to squares, the outlier reveal, and the ending. Verify audio, duration, caption timing, and legibility at half size. In your handoff give timestamps for the worked example and prediction pause, and say what you actually inspected.
