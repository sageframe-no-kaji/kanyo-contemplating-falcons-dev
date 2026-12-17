#!/usr/bin/env python3
"""Check that every Kanyō camera is processing frames, and say why when one is not.

Runs on the production host from cron every five minutes (ho-13). It reads each
camera's config, log files and container state, and pushes one verdict per camera
to an Uptime Kuma push monitor. It never restarts a container, edits a config or
updates yt-dlp.

A detector logs a "Detection summary" line every ``detection_summary_interval``
seconds while it processes frames. That line is the evidence of life. A container
that is merely "Up" is not.

``display.status`` in a camera's config.yaml decides what is expected of it, the
same field the public viewer reads:

    absent             it must be processing frames
    temporarily_down   no down alert; checked once a day for a return
    retired            ignored

Usage:
    stream_watch.py                      check every camera and push the verdicts
    stream_watch.py --dry-run            print the verdicts, push nothing
    stream_watch.py --dry-run --at "2026-12-15 23:59"
                                         judge the logs as of a past UTC time

Config comes from the environment or ~/.config/stream-watch.env (never in git);
see ops/stream-watch.env.example. Needs PyYAML, and docker on PATH.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import yaml

SILENCE_LIMIT = timedelta(minutes=30)
COVERAGE_WINDOW = timedelta(hours=24)
COVERAGE_FLOOR = 0.80
DEFAULT_SUMMARY_INTERVAL = 300
RETURN_CHECK_EVERY = timedelta(hours=24)

VIEWER_CONTAINER = "kanyo-viewer"  # has yt-dlp; used for the daily return check

_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC \|")
_YTDLP_VERSION = re.compile(r"yt-dlp version \(([\d.]+)\)")
_VIDEO_ID = re.compile(
    r"(?:data-video-id=[\"']|youtube(?:-nocookie)?\.com/embed/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)
_URL_VIDEO_ID = re.compile(r"(?:[?&]v=|youtu\.be/)([A-Za-z0-9_-]{11})")


@dataclass
class Camera:
    """One camera, as its config.yaml describes it."""

    name: str
    directory: Path
    video_source: str = ""
    status: str | None = None
    summary_interval: int = DEFAULT_SUMMARY_INTERVAL
    return_page: str | None = None
    return_channel: str | None = None
    config_error: str | None = None

    @property
    def container(self) -> str:
        return f"kanyo-{self.name}-gpu"


@dataclass
class Container:
    """The parts of `docker inspect` the verdict needs."""

    state: str
    created: datetime | None = None
    restarts: int = 0


@dataclass
class LogFacts:
    """What the last 24 hours of a camera's log say."""

    summaries: list[datetime] = field(default_factory=list)
    last_connect: datetime | None = None
    stream_ended: datetime | None = None
    resolve_failed: datetime | None = None
    cap_hits: list[datetime] = field(default_factory=list)
    ytdlp_version: str | None = None
    last_line: datetime | None = None


@dataclass
class Verdict:
    ok: bool
    message: str
    cause: str = "ok"


# ── Reading ──────────────────────────────────────────────────────────────────


def load_cameras(root: Path) -> list[Camera]:
    """Every <root>/kanyo-<name>/config.yaml that names a video source.

    A config that cannot be read still yields a camera, carrying the error: a
    broken file must show up as a problem, not make its camera disappear.
    """
    cameras = []
    for path in sorted(root.glob("kanyo-*/config.yaml")):
        name = path.parent.name.removeprefix("kanyo-")
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not a mapping")
            display = raw.get("display") or {}
            watch = display.get("return_watch") or {}
            cameras.append(
                Camera(
                    name=name,
                    directory=path.parent,
                    video_source=str(raw.get("video_source") or ""),
                    status=display.get("status"),
                    summary_interval=int(
                        raw.get("detection_summary_interval") or DEFAULT_SUMMARY_INTERVAL
                    ),
                    return_page=watch.get("page"),
                    return_channel=watch.get("channel"),
                )
            )
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
            reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            cameras.append(Camera(name=name, directory=path.parent, config_error=reason))
    return cameras


def parse_log(lines: Iterable[str], since: datetime, until: datetime) -> LogFacts:
    """Collect the facts between two UTC times.

    yt-dlp's own output is logged as untimestamped continuation lines, so each
    line belongs to the last timestamp seen above it.
    """
    facts = LogFacts()
    now: datetime | None = None
    for line in lines:
        match = _STAMP.match(line)
        if match:
            now = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
        if now is None or not since <= now <= until:
            continue
        facts.last_line = now
        if "Detection summary (" in line:
            facts.summaries.append(now)
        elif "Connected to stream" in line:
            facts.last_connect = now
        elif "Daily attempt cap" in line:
            facts.cap_hits.append(now)
        elif "live stream recording is not available" in line:
            facts.stream_ended = now
        elif line.startswith("ERROR:") or "Failed to resolve stream URL" in line:
            facts.resolve_failed = now
        version = _YTDLP_VERSION.search(line)
        if version:
            facts.ytdlp_version = version.group(1)
    return facts


def read_log(camera: Camera, since: datetime, until: datetime) -> LogFacts:
    """Parse the current log and any rotated one that can reach into the window."""
    files = [
        p
        for p in (camera.directory / "logs").glob("kanyo.log*")
        if datetime.fromtimestamp(p.stat().st_mtime, timezone.utc) >= since
    ]
    # Rotated names sort by date; the live file, "kanyo.log", is the newest.
    files.sort(key=lambda p: (p.name == "kanyo.log", p.name))

    def lines() -> Iterable[str]:
        for path in files:
            with path.open(encoding="utf-8", errors="replace") as handle:
                yield from handle

    return parse_log(lines(), since, until)


def inspect_container(name: str) -> Container | None:
    """The container's state, or None when it does not exist.

    Raises RuntimeError when docker itself cannot answer, so that a broken
    docker is never read as a missing container.
    """
    try:
        result = subprocess.run(
            ["docker", "inspect", "--type", "container", name],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"docker did not answer: {type(exc).__name__}") from exc
    if result.returncode != 0:
        if "no such" in result.stderr.lower():
            return None
        raise RuntimeError(f"docker inspect failed: {result.stderr.strip()[:120]}")
    data = json.loads(result.stdout)[0]
    # Docker writes nanoseconds, which fromisoformat rejects; seconds are enough.
    created = datetime.fromisoformat(data["Created"][:19]).replace(tzinfo=timezone.utc)
    return Container(
        state=data["State"]["Status"], created=created, restarts=int(data["RestartCount"])
    )


# ── Judging ──────────────────────────────────────────────────────────────────


def explain(facts: LogFacts, container: Container | None) -> tuple[str, str]:
    """The first cause the evidence supports, as (cause, sentence)."""

    def after_last_connect(when: datetime | None) -> bool:
        return when is not None and (facts.last_connect is None or when > facts.last_connect)

    if after_last_connect(facts.stream_ended):
        return "ended", "the broadcast has ended; it needs a new link"
    if after_last_connect(facts.resolve_failed):
        version = facts.ytdlp_version or "unknown"
        return "yt-dlp", f"yt-dlp cannot resolve the stream (installed {version})"
    if facts.cap_hits:
        return "cap", "it used up its 50 daily connection attempts and went dormant"
    if container is not None and container.restarts > 0:
        return "crash", f"the detector keeps restarting ({container.restarts} restarts)"
    if facts.last_line is None:
        return "unknown", "no frames and nothing in the log"
    return "unknown", f"cause unknown; last log line {facts.last_line:%Y-%m-%d %H:%M} UTC"


def judge(camera: Camera, facts: LogFacts, container: Container | None, now: datetime) -> Verdict:
    """Decide whether a camera that should be running is processing frames.

    Coverage is measured from the container's creation when that is recent.
    Creation, not start: a crash loop resets the start time every few minutes
    and would otherwise always look newly deployed.
    """
    if camera.config_error:
        return Verdict(False, f"config.yaml cannot be read: {camera.config_error}", "config")
    if container is None:
        return Verdict(False, "the detector container does not exist", "missing")
    if container.state not in ("running", "restarting"):
        return Verdict(False, f"the detector container is {container.state}", "stopped")

    window = COVERAGE_WINDOW
    if container.created is not None:
        window = min(window, max(now - container.created, timedelta(0)))
    started = now - window
    summaries = [s for s in facts.summaries if s >= started]

    if not summaries and window < SILENCE_LIMIT:
        return Verdict(True, "starting up", "starting")

    cause, reason = explain(facts, container)
    expected = window.total_seconds() / camera.summary_interval
    coverage = min(1.0, len(summaries) / expected) if expected >= 1 else 1.0
    percent = f"{coverage:.0%}"

    if not summaries:
        return Verdict(False, f"no frames in the last {_span(window)}: {reason}", cause)
    silent = now - summaries[-1]
    if silent > SILENCE_LIMIT:
        return Verdict(False, f"no frames for {_span(silent)}: {reason}", cause)
    if window >= SILENCE_LIMIT and coverage < COVERAGE_FLOOR:
        return Verdict(
            False, f"watching now, but only {percent} of the last {_span(window)}: {reason}", cause
        )
    return Verdict(True, f"watching; {percent} of the last {_span(window)}")


def _span(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes} min" if minutes < 120 else f"{round(minutes / 60)} h"


# ── The daily look for a camera's return ─────────────────────────────────────


def fetch(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=25) as response:
        body: bytes = response.read(5_000_000)
    return body.decode("utf-8", errors="replace")


def live_video_id(url: str) -> str | None:
    """The video ID when yt-dlp says the URL is live now, else None.

    Raises RuntimeError when the question could not be asked. "Not live" is an
    answer from YouTube; a missing container or a timeout is not.
    """
    command = ["docker", "exec", VIEWER_CONTAINER, "yt-dlp", "--js-runtimes", "node"]
    command += ["--no-playlist", "--skip-download", "--print", "%(live_status)s %(id)s", url]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"yt-dlp did not answer: {type(exc).__name__}") from exc
    for line in result.stdout.splitlines():
        state, _, video_id = line.partition(" ")
        if state == "is_live" and video_id:
            return video_id
    if result.returncode != 0 and not re.search(
        r"not currently live|not available|no longer|private|will begin|removed", result.stderr
    ):
        raise RuntimeError(f"yt-dlp failed: {result.stderr.strip().splitlines()[-1:]}")
    return None


def look_for_return(camera: Camera) -> tuple[str | None, list[str]]:
    """Return (a link to look at or None, problems met while looking)."""
    known = _URL_VIDEO_ID.search(camera.video_source)
    known_id = known.group(1) if known else None
    problems: list[str] = []

    if camera.return_page:
        try:
            ids = _VIDEO_ID.findall(fetch(camera.return_page))
            if not ids:
                problems.append("no video found on the operator's page")
            for video_id in ids:
                if video_id != known_id:
                    return f"https://www.youtube.com/watch?v={video_id}", problems
        except (OSError, ValueError) as exc:
            problems.append(f"operator's page: {type(exc).__name__}")

    for url in (
        f"{camera.return_channel.rstrip('/')}/live" if camera.return_channel else None,
        camera.video_source or None,
    ):
        if url is None:
            continue
        try:
            video_id = live_video_id(url)
        except RuntimeError as exc:
            problems.append(str(exc))
            continue
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}", problems
    return None, problems


def judge_absent(camera: Camera, state: dict[str, Any], now: datetime) -> Verdict:
    """Verdict for a temporarily_down camera. Red means it is back, or the look failed."""
    entry = state.setdefault("returns", {}).setdefault(camera.name, {})
    if entry.get("source") != camera.video_source:
        entry.clear()
        entry["source"] = camera.video_source
    checked = entry.get("checked")
    due = checked is None or now - datetime.fromisoformat(checked) >= RETURN_CHECK_EVERY
    if due and not entry.get("link"):
        link, problems = look_for_return(camera)
        entry.update(checked=now.isoformat(), link=link, problems=problems)
        entry["failures"] = entry.get("failures", 0) + 1 if problems and not link else 0

    if entry.get("link"):
        return Verdict(False, f"the stream may be back: {entry['link']}", "returned")
    # One bad day is the internet; three is a look that no longer works.
    if entry.get("failures", 0) >= 3:
        problems_text = "; ".join(entry["problems"])
        return Verdict(False, f"cannot check for its return: {problems_text}", "return-check")
    return Verdict(True, f"temporarily down; last looked for it {entry['checked'][:10]}")


# ── Reporting ────────────────────────────────────────────────────────────────


def latest_ytdlp(state: dict[str, Any], now: datetime) -> str | None:
    """The newest yt-dlp on PyPI, asked at most once a day."""
    entry = state.setdefault("ytdlp", {})
    checked = entry.get("checked")
    if checked is None or now - datetime.fromisoformat(checked) >= timedelta(hours=24):
        try:
            data = json.loads(fetch("https://pypi.org/pypi/yt-dlp/json"))
            entry.update(checked=now.isoformat(), version=data["info"]["version"])
        except (OSError, ValueError, KeyError):
            return None
    version = entry.get("version")
    return str(version) if version else None


def push(base: str, token: str, verdict: Verdict) -> str | None:
    """Send one verdict to Kuma. Returns an error, or None when Kuma accepted it."""
    query = urllib.parse.urlencode(
        {"status": "up" if verdict.ok else "down", "msg": verdict.message[:240]}
    )
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/{token}?{query}", timeout=10) as reply:
            answer = json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        return f"Kuma answered {exc.code}"  # never print the URL: it carries the token
    except (OSError, ValueError) as exc:
        return f"Kuma unreachable: {type(exc).__name__}"
    return None if isinstance(answer, dict) and answer.get("ok") else "Kuma refused the push"


def load_env(path: Path) -> dict[str, str]:
    """KEY=value lines from the env file, with the real environment on top."""
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.strip().partition("=")
            if separator and not key.startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    values.update({k: v for k, v in os.environ.items() if k.startswith("STREAM_WATCH_")})
    return values


def token_key(camera: Camera) -> str:
    return "STREAM_WATCH_TOKEN_" + camera.name.upper().replace("-", "_")


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1), encoding="utf-8")
    temporary.replace(path)


def check(camera: Camera, state: dict[str, Any], now: datetime, replay: bool) -> Verdict:
    """One camera's verdict. A replay judges old logs, so it ignores docker's present."""
    if camera.status == "temporarily_down" and not camera.config_error and not replay:
        return judge_absent(camera, state, now)
    if replay:
        container: Container | None = Container("running")
    else:
        try:
            container = inspect_container(camera.container)
        except RuntimeError as exc:
            return Verdict(False, str(exc), "docker")
    facts = LogFacts()
    if not camera.config_error:
        facts = read_log(camera, now - COVERAGE_WINDOW, now)
    verdict = judge(camera, facts, container, now)
    if verdict.cause == "yt-dlp" and not replay:
        newest = latest_ytdlp(state, now)
        if newest:
            verdict.message += f"; newest is {newest}"
    return verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that every Kanyō camera is watching.")
    parser.add_argument("--dry-run", action="store_true", help="print verdicts, push nothing")
    parser.add_argument("--at", metavar="UTC", help="judge old logs as of 'YYYY-MM-DD HH:MM'")
    parser.add_argument("--root", type=Path, default=Path("/opt/services"))
    parser.add_argument(
        "--env", type=Path, default=Path.home() / ".config" / "stream-watch.env", dest="env_file"
    )
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".local" / "state" / "stream-watch"
    )
    args = parser.parse_args(argv)
    if args.at and not args.dry_run:
        parser.error("--at only works with --dry-run")

    now = datetime.now(timezone.utc)
    if args.at:
        now = datetime.strptime(args.at, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)

    env = load_env(args.env_file)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with (args.state_dir / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("stream-watch: the previous run is still going", file=sys.stderr)
            return 1
        return run(args, env, now)


def run(args: argparse.Namespace, env: dict[str, str], now: datetime) -> int:
    state_path = args.state_dir / "state.json"
    state = load_state(state_path)
    cameras = [c for c in load_cameras(args.root) if c.status != "retired"]
    failed = not cameras
    if not cameras:
        print(f"stream-watch: no cameras under {args.root}", file=sys.stderr)

    base = env.get("STREAM_WATCH_KUMA_URL", "")
    for camera in cameras:
        try:
            verdict = check(camera, state, now, replay=bool(args.at))
        except Exception as exc:  # one camera's surprise must not silence the others
            verdict = Verdict(False, f"the watcher failed: {type(exc).__name__}: {exc}", "watcher")
        if args.dry_run:
            print(f"{'UP  ' if verdict.ok else 'DOWN'} {camera.name:<10} {verdict.message}")
            continue
        token = env.get(token_key(camera), "")
        error = push(base, token, verdict) if base and token else f"{token_key(camera)} is not set"
        if error:
            print(f"stream-watch: {camera.name}: {error}", file=sys.stderr)
            failed = True

    if not args.dry_run:
        save_state(state_path, state)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
