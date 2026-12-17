---
ho: "13"
title: Stream watcher
description: A script on kanyo checks that every camera is processing frames, alerts when one is not, and watches for Fort Wayne's return.
status: in-progress
---

# HO-13: Stream Watcher

**Date:** 2026-12-16
**Status:** BUILT, NOT INSTALLED—approved 2026-12-17; the alert route (Decision 5) needs a ruling
**Preceded by:** v1.1.1 (yt-dlp pinned) and `display.status` in the viewer (kanyo-viewer PR #10)
**Antagonist review:** yes—a watcher that fails quietly recreates the problem it exists to catch.

## Problem

All five cameras failed, fully or for most of each day, in the autumn of 2026, and nobody was told in a way that registered.

- Harvard recorded nothing after 2026-11-24. The installed yt-dlp could no longer resolve its stream.
- NSW and UMass each watched for about 52 minutes a day from at least 2026-12-09 to 12-15, the limit of the logs. Their streams dropped about once a minute until the 50-attempt daily cap, and the detectors slept for the rest of the day.
- Fort Wayne and Big Bear pointed at broadcasts that had ended.

The signals that existed could not show this:

- The detectors send "Stream connection lost" to ntfy with the same wording for a brief drop and a dead camera. On 2026-12-15 four cameras sent 89 of them. Harvard, fully dead, sent 20; NSW sent 25.
- A detector whose first connection fails exits before it reaches the alert code. Fort Wayne sent none. The restart also resets the in-memory daily cap, so it made about 690 resolve attempts a day.
- `gpu_healthcheck.sh` passes when any one process uses the GPU.
- Docker reported NSW and UMass as "Up 7 weeks".

## Solution

`ops/stream_watch.py`, run by the `atmarcus` crontab on kanyo every five minutes. It reads files and container state. It does not restart containers, change configs, or update yt-dlp.

**Decision 1—Signal:** the `Detection summary` line each detector already logs every 300 seconds while it processes frames. No detector change is needed. Coverage is the number of summaries in the last 24 hours against the 288 expected. The script reads the current log and the previous day's rotated log.

**Decision 2—Which cameras are watched:** every `/opt/services/kanyo-*/config.yaml`, by its `display.status`. This is the same field the viewer reads, so the site and the watcher cannot disagree.

| `display.status` | Watcher |
|---|---|
| absent | must be processing frames |
| `temporarily_down` | no down alert; checked daily for a return |
| `retired` | ignored (the viewer's retired page is separate work) |

**Decision 3—When a camera is down:**

- no summary for 30 minutes, or
- coverage under 80 percent over 24 hours. A camera added or recreated less than 24 hours ago is measured from its container's creation. Creation, not start: a crash loop resets the start time every few minutes and would always look new.

**Decision 4—The alert says why:** the first matching cause, taken from the log and `docker inspect`.

| Evidence | Message |
|---|---|
| `live stream recording is not available` | the broadcast has ended; needs a new link |
| other yt-dlp errors | yt-dlp cannot resolve the stream; names the installed version and the latest on PyPI |
| `Daily attempt cap` | dormant at the daily cap |
| restart count rising | crash loop |
| none of these | no frames, cause unknown; gives the last log time |

**Decision 5—Channel:** one Uptime Kuma push monitor per camera. Kuma alerts on a change of state, and alerts when a monitor stops hearing from the script.

**Open: how the verdict reaches Kuma.** The build found that kanyo, which is off-site, cannot connect to Kuma. miseba has the same problem and koan solves it: koan runs the host's check over SSH and pushes the result (`sf-health-relay.sh`). The proposal is the same for the watcher. koan then holds the tokens, and reports every camera down when it cannot reach kanyo. Jikidō is reachable from kanyo but only displays; it sends no notification.

**Decision 6—Fort Wayne's return:** once a day, read the video ID embedded on the operator's falcon page and ask yt-dlp whether the operator's YouTube channel is live. A new ID or a live stream turns that camera's monitor red with the link in the message, which Kuma announces once. Three failed looks in a row also turn it red. A person updates the config. The page and channel to check sit in the camera's config as `display.return_watch`.

**Deferred decision: the old alerts.** After seven days in which the watcher's verdicts match reality, set `ntfy_admin_enabled: false` on each camera.

## Not in scope

- Automatic yt-dlp updates or restarts.
- The detector's daily cap and its reset on restart. It deserves its own ho.
- The static-object filter for false visits.
- The viewer's retired page.

## Changes

- `ops/stream_watch.py` and `tests/test_stream_watch.py`
- `ops/stream-watch.env.example` with placeholder tokens
- `configs/config.template.yaml`: document `display.return_watch`
- `docs/deployment-kanyo.md`: install, crontab line, and how to read an alert

The work is one agent conversation framed by this document. It has no child tasks. Executor: Opus.

## Acceptance criteria

- Replaying the logs of 2026-12-15 reports all five cameras as down, each with the right cause (Fort Wayne with its status removed).
- A camera marked `temporarily_down` or `retired` never reports down.
- A healthy camera recreated ten minutes ago does not alert.
- Stopping one detector on kanyo, with Andrew's agreement, turns only that camera's monitor red within 35 minutes, and starting it turns the monitor green.
- Disabling the crontab line turns every camera's monitor red.
- A changed video ID on the operator's page produces one message, not one a day.
- No token appears in git.

## Verification

```bash
black --check . && isort --check . && mypy src/ && pytest
python3 ops/stream_watch.py --dry-run   # on kanyo: prints each verdict, sends nothing
```

## Replay of 2026-12-15

Run on kanyo against that day's logs:

```
DOWN bigbear    no frames in the last 24 h: the broadcast has ended; it needs a new link
DOWN fortwayne  no frames in the last 24 h: the broadcast has ended; it needs a new link
DOWN harvard    no frames in the last 24 h: yt-dlp cannot resolve the stream (installed 2026.07.04)
DOWN nsw        no frames for 2 h: it used up its 50 daily connection attempts and went dormant
DOWN umass      no frames for 4 h: it used up its 50 daily connection attempts and went dormant
```

## Needed from Andrew

- One Kuma push monitor per camera, with its token and a notification attached.
- The ruling on Decision 5.

## Close

1. Add a Results section: what the replay and the live stop test showed.
2. Set `status: complete`.
3. Refresh the state-summary block in `ho-process/kamae-6-kanyo-state-memory.md`.
4. Append a build-record entry to `devlog/ho-00-overview.md`, which is this project's overview.
5. Refresh the ho-status roster if the project has one by then. It has none today.
