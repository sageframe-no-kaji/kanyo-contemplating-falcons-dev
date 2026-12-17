---
ho: "14"
title: Skip highlight footage
description: The detector recognises explore.org's HIGHLIGHT label and ignores the recorded footage behind it, so those cameras can run around the clock.
status: planned
---

# HO-14: Skip Highlight Footage

**Date:** 2026-12-17
**Status:** AUTHORED—awaiting approval to build
**Preceded by:** ho-13 (the watcher has to tell "showing highlights" from "down")
**Antagonist review:** undecided. Advice: yes—it sits in front of every frame, and a wrong match would blind a camera.

## Problem

explore.org cameras replace the live view with recorded clips at times, marked with a HIGHLIGHT label in the top left corner. On 2026-12-16 the Baltimore stream showed eggs and chicks in December. Kanyō would log those birds as visits happening now, which is false. Baltimore is configured and held back for this reason. Charlo runs on the same network and can switch at any time.

A day and night timer does not solve it. Highlights also play by day during technical trouble, and a container that stops every night turns kanyo's host health check red.

## Evidence

Measured on kanyo on 2026-12-17 with a 150x30 crop of the label, matched inside the top left 260x60 of a 1280x720 frame (grayscale, `cv2.matchTemplate`, normalised):

| Stream | Frames | Score |
|---|---|---|
| Baltimore, highlights | 7 | 0.990–1.000 |
| Baltimore, recompressed at JPEG quality 35 | 7 | 0.980–0.987 (after a top-hat filter) |
| Charlo, live | 3 | 0.304–0.335 |
| Evergy, live | 3 | below 0 |

One check takes 0.29 ms. The sample is small and comes from one evening.

## Solution

**Decision 1—Where:** `StreamCapture.frames()`, before a frame reaches anything else. A highlight frame must not enter the frame buffer, or it would appear in the lead-in of a later clip.

**Decision 2—What a skipped frame becomes:** the existing `None` no-frame sentinel. The monitor already treats that as an outage: it holds state, closes a visit at the last real frame, and confirms presence again when frames return. No new state is added.

**Decision 3—Matching:** the label crop ships as an image in the package. Threshold 0.8. The search region and template scale with frame size, so a 480p stream still matches.

**Decision 4—Entering and leaving:** one match starts skipping. Leaving needs five seconds without a match, so a flicker does not let recorded frames through.

**Decision 5—Opt in:** `skip_highlights: true` in a camera's config, default false. Baltimore and Charlo set it. Other cameras run no extra code.

**Decision 6—Saying so:** the detector logs `Highlight footage: paused` on entry and every 300 seconds while it lasts, and `Highlight footage: live again` on exit. The watcher counts that time as watched and reports "showing highlights". After 14 days without a live frame the watcher turns that camera red.

## Open questions, answered during the build

- Does the label appear on the first highlight frame, or fade in? Record one transition each way. The ten-second arrival confirmation covers a short gap; a longer one needs a delay.
- Does the Conservancy camera ever show a live view in winter? Not when sampled: eight of eight frames on the evening of 2026-12-16 and eight of eight between 09:38 and 09:45 Eastern on 2026-12-17 were highlights. Baltimore stays held until nesting starts, around March, even with this change. Charlo is the camera that gains from it now.

## Not in scope

- Other networks' labels.
- The viewer. Visitors see the label on the video itself.
- The static-object filter.

## Changes

- `src/kanyo/detection/highlight.py` and the label image
- `src/kanyo/detection/capture.py`, `src/kanyo/utils/config.py`, `configs/config.template.yaml`
- `admin/web/app/services/stream_manager.py` (its defaults mirror the template)
- `ops/stream_watch.py`
- tests for each

One agent conversation, no child tasks. Executor: Opus.

## Acceptance criteria

- Saved Baltimore highlight frames are skipped, and saved live frames from every other camera pass.
- No highlight frame reaches the frame buffer or a clip.
- A visit in progress when highlights begin closes at the last live frame.
- With `skip_highlights: false` the frame path is unchanged.
- The watcher reports a camera in highlights as up, with the reason.
- Once its live view returns, Baltimore runs for 24 hours on kanyo without logging a visit from recorded footage.

## Verification

```bash
black --check . && isort --check . && mypy src/ && pytest
```

Then release v1.2.0, run Charlo on it, and compare a day of its visits with the footage.

## Close

1. Add a Results section.
2. Set `status: complete`.
3. Refresh the state-summary block in `ho-process/kamae-6-kanyo-state-memory.md`.
4. Append a build-record entry to `devlog/ho-00-overview.md`.
5. Refresh the ho-status roster if the project has one by then.
