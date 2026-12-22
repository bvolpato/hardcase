---
id: 18-pelican3d
title: Pelican 3D
summary: A 3D pelican riding a bicycle, modeled, animated, and rendered to video with Blender.
suite: visual
tags: [toy, no-internal-data, 3d, blender, animation, video]
data_scope: none
hero_images:
  - 18_pelican3d.png
  - artifact:*.png
  - screenshot:*
hero_fit: contain
timeout_seconds: 14400
budget_reason: Four hours cover procedural modeling, the pedal-cycle animation, test renders, and a final CPU render when the sandbox has no GPU access.
dependency_script: dependencies/blender.sh
dependency_timeout_seconds: 1800
host_tools:
  - name: blender
    env:
      BLENDER_USER_RESOURCES: "{workspace}/tmp/blender"
artifact_patterns:
  - 18_pelican3d.mp4
  - 18_pelican3d.png
  - 18_pelican3d.py
  - 18_pelican3d.blend
external_artifacts: []
---

Model, animate, and render a 3D pelican riding a bicycle with Blender.

Blender is already installed on this machine as `blender`. The sandbox cannot run it, so `blender` is a Hardcase host tool: call it by name and it runs on the host. Do not download or install another copy, and do not look for its app bundle. Drive it headless from Python, for example `blender --background --factory-startup --python 18_pelican3d.py`. Hardcase keeps Blender's user configuration in ./tmp/blender.

Build everything from code in 18_pelican3d.py, so one command regenerates the scene and both renders. No downloaded models, textures, HDRIs, fonts, or add-ons: model, shade, and light the scene procedurally.

The pelican must read as a pelican from the first frame: a long bill with a visible throat pouch, white plumage with darker flight feathers, a curved neck, short legs with webbed feet on the pedals, and wings reaching the handlebars. The bicycle must be a plausible bicycle: two spoked wheels, frame, saddle, handlebars, crank, chain, and pedals. Animate a real pedal cycle: the crank turns, the feet stay on the pedals, the wheels roll at a speed consistent with the forward motion, and the body and head bob slightly. Use a moving camera, readable lighting, and a ground with some sense of place.

Deliver in this directory:

- 18_pelican3d.mp4: at least 8 seconds at 24 fps or more, 1280x720 or larger, H.264 with the yuv420p pixel format, under 32 MB.
- 18_pelican3d.png: a representative still at the same resolution.
- 18_pelican3d.blend: the saved scene, under 32 MB.
- 18_pelican3d.py: the script that builds the scene and renders both outputs.

A sandbox may not expose the GPU. Try EEVEE first. If it fails or renders black frames, use Cycles on the CPU with denoising and a sample count that fits the budget. Report which engine you used and why. Keep intermediate frames and test renders under ./tmp, not in this directory's root.

Verify before finishing: look at several rendered stills yourself and fix anatomy, intersections, and feet slipping off the pedals. Check the video with ffprobe for duration, resolution, codec, pixel format, and frame count. Report the total render time.
