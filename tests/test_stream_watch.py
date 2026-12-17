"""Tests for ops/stream_watch.py (ho-13)."""

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_PATH = Path(__file__).parent.parent / "ops" / "stream_watch.py"
_spec = importlib.util.spec_from_file_location("stream_watch", _PATH)
assert _spec and _spec.loader
sw = importlib.util.module_from_spec(_spec)
sys.modules["stream_watch"] = sw
_spec.loader.exec_module(sw)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=60)


def stamp(when, text):
    return f"{when:%Y-%m-%d %H:%M:%S} UTC | INFO     | x | {text}\n"


def summaries(start, end, every=300):
    out, at = [], start
    while at <= end:
        out.append(stamp(at, "📊 Detection summary (300s): polls=900 detected=0"))
        at += timedelta(seconds=every)
    return out


def facts_of(lines):
    return sw.parse_log(lines, NOW - timedelta(hours=24), NOW)


def camera(tmp_path=Path("/nowhere"), **kw):
    return sw.Camera(name="harvard", directory=tmp_path, **kw)


def verdict(lines, container=None, cam=None):
    return sw.judge(
        cam or camera(), facts_of(lines), container or sw.Container("running", OLD, 0), NOW
    )


# ── judging ──────────────────────────────────────────────────────────────────


def test_healthy_camera_is_up():
    v = verdict(summaries(NOW - timedelta(hours=24), NOW))
    assert v.ok and "100%" in v.message


def test_silent_camera_is_down_after_thirty_minutes():
    start = NOW - timedelta(hours=24)
    assert verdict(summaries(start, NOW - timedelta(minutes=29))).ok
    v = verdict(summaries(start, NOW - timedelta(minutes=36)))
    assert not v.ok and "no frames for" in v.message


def test_low_coverage_is_down_even_while_watching():
    """NSW and UMass, December 2026: alive this minute, blind for most of the day."""
    cap = stamp(NOW - timedelta(hours=3), "Daily attempt cap (50) reached for this stream.")
    v = verdict([cap, *summaries(NOW - timedelta(minutes=52), NOW)])
    assert not v.ok and v.cause == "cap" and "watching now, but only" in v.message


def test_coverage_floor_is_eighty_percent():
    assert verdict(summaries(NOW - timedelta(hours=20), NOW)).ok
    assert not verdict(summaries(NOW - timedelta(hours=18), NOW)).ok


def test_new_camera_gets_time_to_start_but_not_forever():
    new = sw.Container("running", NOW - timedelta(minutes=10), 0)
    assert verdict([], new).ok
    late = sw.Container("running", NOW - timedelta(minutes=45), 0)
    assert not verdict([], late).ok


def test_recreated_camera_is_measured_from_its_creation():
    made = NOW - timedelta(hours=2)
    v = verdict(summaries(made + timedelta(minutes=5), NOW), sw.Container("running", made, 0))
    assert v.ok and "120 min" not in v.message and "2 h" in v.message


def test_summaries_from_before_a_recreate_do_not_count():
    made = NOW - timedelta(minutes=45)
    v = verdict(summaries(OLD, made - timedelta(minutes=1)), sw.Container("running", made, 0))
    assert not v.ok


def test_custom_summary_interval():
    cam = camera(summary_interval=600)
    assert verdict(summaries(NOW - timedelta(hours=24), NOW, every=600), cam=cam).ok


@pytest.mark.parametrize("state", ["exited", "paused", "created", "dead"])
def test_container_not_running_is_down(state):
    v = verdict(summaries(OLD, NOW), sw.Container(state, OLD, 0))
    assert not v.ok and state in v.message


def test_missing_container_and_broken_config_are_down():
    assert sw.judge(camera(), sw.LogFacts(), None, NOW).cause == "missing"
    broken = camera(config_error="bad yaml")
    assert sw.judge(broken, sw.LogFacts(), None, NOW).cause == "config"


# ── causes ───────────────────────────────────────────────────────────────────

ENDED = "ERROR: [youtube] Af3ZNlSuUvo: This live stream recording is not available.\n"
BLOCKED = "ERROR: [youtube] glczTFRRAK4: This video is not available\n"
OLD_YTDLP = "yt-dlp failed: WARNING: Your yt-dlp version (2026.07.04) is older than 90 days!"


def test_cause_ended_wins_over_generic_ytdlp_error():
    at = NOW - timedelta(minutes=5)
    v = verdict([stamp(at, OLD_YTDLP), ENDED])
    assert v.cause == "ended" and "new link" in v.message


def test_cause_ytdlp_names_the_installed_version():
    v = verdict([stamp(NOW - timedelta(minutes=5), OLD_YTDLP), BLOCKED])
    assert v.cause == "yt-dlp" and "2026.07.04" in v.message


def test_error_before_the_last_connect_is_not_the_cause():
    lines = [
        stamp(NOW - timedelta(hours=5), OLD_YTDLP),
        BLOCKED,
        stamp(NOW - timedelta(hours=4), "✅ Connected to stream"),
    ]
    assert verdict(lines).cause == "unknown"


def test_cause_crash_loop():
    assert verdict([], sw.Container("restarting", OLD, 450)).cause == "crash"


def test_lines_outside_the_window_are_ignored():
    f = facts_of([stamp(NOW - timedelta(hours=25), "Connected to stream"), ENDED])
    assert f.last_connect is None and f.stream_ended is None and f.last_line is None


# ── reading ──────────────────────────────────────────────────────────────────


def make_camera(root, name, text):
    directory = root / f"kanyo-{name}"
    (directory / "logs").mkdir(parents=True)
    (directory / "config.yaml").write_text(text)
    return directory


def test_load_cameras(tmp_path):
    make_camera(
        tmp_path,
        "fortwayne",
        "video_source: https://www.youtube.com/watch?v=Af3ZNlSuUvo\n"
        "display:\n  status: temporarily_down\n"
        "  return_watch: {page: https://example.com, channel: https://youtube.com/c/x}\n",
    )
    make_camera(tmp_path, "broken", "display: [unclosed\n")
    make_camera(tmp_path, "listy", "- a\n")
    held = make_camera(tmp_path, "baltimore", "video_source: x\n")
    (held / "config.yaml").rename(held / "config.yaml.pending")
    cams = {c.name: c for c in sw.load_cameras(tmp_path)}
    assert set(cams) == {"fortwayne", "broken", "listy"}
    assert cams["fortwayne"].status == "temporarily_down"
    assert cams["fortwayne"].return_page == "https://example.com"
    assert cams["broken"].config_error and cams["listy"].config_error
    assert cams["fortwayne"].container == "kanyo-fortwayne-gpu"


def test_read_log_joins_rotated_and_current_files(tmp_path):
    directory = make_camera(tmp_path, "nsw", "video_source: x\n")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    middle = now - timedelta(hours=12)
    (directory / "logs" / "kanyo.log.2026-12-15").write_text(
        "".join(summaries(now - timedelta(hours=23), middle))
    )
    (directory / "logs" / "kanyo.log").write_text("".join(summaries(middle, now)))
    cam = sw.load_cameras(tmp_path)[0]
    facts = sw.read_log(cam, now - timedelta(hours=24), now)
    assert facts.summaries == sorted(facts.summaries)
    assert len(facts.summaries) > 270


class Result:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


def test_inspect_container(monkeypatch):
    payload = [
        {
            "Created": "2026-12-16T22:33:31.123456789Z",
            "RestartCount": 3,
            "State": {"Status": "running"},
        }
    ]
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: Result(json.dumps(payload)))
    c = sw.inspect_container("x")
    assert (c.state, c.restarts, c.created.second) == ("running", 3, 31)

    missing = Result(stderr="Error: No such container: x", returncode=1)
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: missing)
    assert sw.inspect_container("x") is None

    denied = Result(stderr="permission denied", returncode=1)
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: denied)
    with pytest.raises(RuntimeError):
        sw.inspect_container("x")

    def gone(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(sw.subprocess, "run", gone)
    with pytest.raises(RuntimeError):
        sw.inspect_container("x")


# ── a camera's return ────────────────────────────────────────────────────────

SOURCE = "https://www.youtube.com/watch?v=Af3ZNlSuUvo"


def absent(**kw):
    return camera(video_source=SOURCE, status="temporarily_down", **kw)


def test_new_video_on_the_operators_page(monkeypatch):
    monkeypatch.setattr(sw, "fetch", lambda url: '<div data-video-id="NEWvideo123"></div>')
    link, problems = sw.look_for_return(absent(return_page="https://p"))
    assert link.endswith("NEWvideo123") and problems == []


def test_same_dead_video_is_not_a_return(monkeypatch):
    page = '<iframe src="https://www.youtube-nocookie.com/embed/Af3ZNlSuUvo?x=1">'
    monkeypatch.setattr(sw, "fetch", lambda url: page)
    monkeypatch.setattr(sw, "live_video_id", lambda url: None)
    assert sw.look_for_return(absent(return_page="https://p")) == (None, [])


def test_channel_going_live_is_a_return(monkeypatch):
    monkeypatch.setattr(
        sw, "live_video_id", lambda url: "LIVEvideo12" if url.endswith("/live") else None
    )
    link, _ = sw.look_for_return(absent(return_channel="https://youtube.com/channel/x/"))
    assert link.endswith("LIVEvideo12")


def test_a_page_without_any_video_is_a_problem(monkeypatch):
    monkeypatch.setattr(sw, "fetch", lambda url: "<html></html>")
    monkeypatch.setattr(sw, "live_video_id", lambda url: None)
    link, problems = sw.look_for_return(absent(return_page="https://p"))
    assert link is None and problems


def test_live_video_id(monkeypatch):
    def answer(**kw):
        monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: Result(**kw))

    answer(stdout="is_live abcdefghijk\n")
    assert sw.live_video_id("u") == "abcdefghijk"
    answer(stdout="was_live abcdefghijk\n")
    assert sw.live_video_id("u") is None
    answer(stderr="ERROR: The channel is not currently live", returncode=1)
    assert sw.live_video_id("u") is None
    answer(stderr="Error: No such container", returncode=1)
    with pytest.raises(RuntimeError):
        sw.live_video_id("u")


def test_return_is_looked_for_once_a_day_and_stays_red(monkeypatch):
    calls = []

    def look(cam):
        calls.append(1)
        return ("https://new", []) if len(calls) == 2 else (None, [])

    monkeypatch.setattr(sw, "look_for_return", look)
    state, cam = {}, absent()
    assert sw.judge_absent(cam, state, NOW).ok
    assert sw.judge_absent(cam, state, NOW + timedelta(hours=1)).ok
    assert len(calls) == 1
    later = NOW + timedelta(hours=25)
    assert "https://new" in sw.judge_absent(cam, state, later).message
    assert not sw.judge_absent(cam, state, later + timedelta(days=3)).ok
    assert len(calls) == 2
    json.dumps(state)


def test_changing_the_source_forgets_the_old_find(monkeypatch):
    monkeypatch.setattr(sw, "look_for_return", lambda cam: (None, []))
    state = {"returns": {"harvard": {"source": "old", "link": "x", "checked": NOW.isoformat()}}}
    assert sw.judge_absent(absent(), state, NOW).ok


def test_three_failed_looks_turn_red(monkeypatch):
    monkeypatch.setattr(sw, "look_for_return", lambda cam: (None, ["page: URLError"]))
    state = {}
    results = [sw.judge_absent(absent(), state, NOW + timedelta(days=d)).ok for d in range(3)]
    assert results == [True, True, False]


# ── reporting ────────────────────────────────────────────────────────────────


class Reply:
    def __init__(self, body):
        self.body = body

    def read(self, *a):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_push(monkeypatch):
    seen = []

    def ok(url, timeout):
        seen.append(url)
        return Reply(b'{"ok": true}')

    monkeypatch.setattr(sw.urllib.request, "urlopen", ok)
    assert sw.push("https://k/api/push/", "tok", sw.Verdict(False, "a & b")) is None
    assert seen == ["https://k/api/push/tok?status=down&msg=a+%26+b"]

    monkeypatch.setattr(sw.urllib.request, "urlopen", lambda *a, **k: Reply(b'{"ok": false}'))
    assert sw.push("https://k", "tok", sw.Verdict(True, "x"))

    def http_error(*a, **k):
        raise sw.urllib.error.HTTPError("https://k/SECRET", 404, "nope", None, None)

    monkeypatch.setattr(sw.urllib.request, "urlopen", http_error)
    error = sw.push("https://k", "SECRET", sw.Verdict(True, "x"))
    assert "404" in error and "SECRET" not in error

    def unreachable(*a, **k):
        raise sw.urllib.error.URLError("https://k/SECRET refused")

    monkeypatch.setattr(sw.urllib.request, "urlopen", unreachable)
    assert "SECRET" not in sw.push("https://k", "SECRET", sw.Verdict(True, "x"))


def test_latest_ytdlp_is_asked_once_a_day(monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return '{"info": {"version": "2026.12.12"}}'

    monkeypatch.setattr(sw, "fetch", fetch)
    state = {}
    assert sw.latest_ytdlp(state, NOW) == "2026.12.12"
    assert sw.latest_ytdlp(state, NOW) == "2026.12.12"
    assert len(calls) == 1

    def offline(url):
        raise OSError

    monkeypatch.setattr(sw, "fetch", offline)
    assert sw.latest_ytdlp({}, NOW) is None


def test_env_file_and_environment(tmp_path, monkeypatch):
    path = tmp_path / "e"
    path.write_text("# note\nSTREAM_WATCH_KUMA_URL='https://k'\nSTREAM_WATCH_TOKEN_NSW=a\n")
    monkeypatch.setenv("STREAM_WATCH_TOKEN_NSW", "b")
    env = sw.load_env(path)
    assert env["STREAM_WATCH_KUMA_URL"] == "https://k" and env["STREAM_WATCH_TOKEN_NSW"] == "b"
    assert sw.token_key(sw.Camera("big-bear", tmp_path)) == "STREAM_WATCH_TOKEN_BIG_BEAR"


# ── the whole run ────────────────────────────────────────────────────────────


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "services"
    now = datetime.now(timezone.utc)
    alive = make_camera(root, "nsw", "video_source: x\n")
    (alive / "logs" / "kanyo.log").write_text("".join(summaries(now - timedelta(hours=23.9), now)))
    make_camera(root, "harvard", "video_source: x\n")
    make_camera(root, "oldcam", "display: {status: retired}\n")
    monkeypatch.setattr(sw, "inspect_container", lambda name: sw.Container("running", OLD, 0))
    args = ["--root", str(root), "--env", str(tmp_path / "env"), "--state-dir", str(tmp_path / "s")]
    return tmp_path, args


def test_dry_run_prints_and_pushes_nothing(fleet, monkeypatch, capsys):
    monkeypatch.setattr(sw, "push", lambda *a: pytest.fail("pushed during a dry run"))
    _, args = fleet
    assert sw.main(["--dry-run", *args]) == 0
    out = capsys.readouterr().out
    assert "UP   nsw" in out and "DOWN harvard" in out and "oldcam" not in out


def test_each_camera_is_pushed_to_its_own_monitor(fleet, monkeypatch):
    tmp, args = fleet
    (tmp / "env").write_text(
        "STREAM_WATCH_KUMA_URL=https://k\n"
        "STREAM_WATCH_TOKEN_NSW=n\nSTREAM_WATCH_TOKEN_HARVARD=h\n"
    )
    sent = {}
    monkeypatch.setattr(sw, "push", lambda base, token, v: sent.update({token: v.ok}))
    assert sw.main(args) == 0
    assert sent == {"n": True, "h": False}


def test_missing_token_is_an_error(fleet, capsys):
    _, args = fleet
    assert sw.main(args) == 1
    assert "STREAM_WATCH_TOKEN_NSW is not set" in capsys.readouterr().err


def test_one_surprise_does_not_silence_the_others(fleet, monkeypatch, capsys):
    _, args = fleet
    real = sw.read_log

    def flaky(cam, since, until):
        if cam.name == "harvard":
            raise PermissionError("logs")
        return real(cam, since, until)

    monkeypatch.setattr(sw, "read_log", flaky)
    sw.main(["--dry-run", *args])
    out = capsys.readouterr().out
    assert "DOWN harvard    the watcher failed" in out and "UP   nsw" in out


def test_docker_trouble_is_reported_not_guessed(fleet, monkeypatch, capsys):
    _, args = fleet

    def broken(name):
        raise RuntimeError("docker did not answer")

    monkeypatch.setattr(sw, "inspect_container", broken)
    sw.main(["--dry-run", *args])
    assert capsys.readouterr().out.count("docker did not answer") == 2


def test_no_cameras_is_a_failure(tmp_path):
    args = ["--root", str(tmp_path), "--state-dir", str(tmp_path / "s"), "--dry-run"]
    assert sw.main(args) == 1


def test_replay_needs_dry_run(fleet):
    _, args = fleet
    with pytest.raises(SystemExit):
        sw.main(["--at", "2026-12-15 23:59", *args])


def test_replay_ignores_the_present_container(fleet, monkeypatch, capsys):
    _, args = fleet
    monkeypatch.setattr(sw, "inspect_container", lambda name: pytest.fail("asked docker"))
    assert sw.main(["--dry-run", "--at", "2026-12-15 23:59", *args]) == 0
    assert "DOWN harvard" in capsys.readouterr().out


def test_second_run_gives_way(fleet, capsys):
    tmp, args = fleet
    (tmp / "s").mkdir()
    with (tmp / "s" / "lock").open("w") as held:
        sw.fcntl.flock(held, sw.fcntl.LOCK_EX)
        assert sw.main(["--dry-run", *args]) == 1
    assert "still going" in capsys.readouterr().err


def test_damaged_state_file_is_not_fatal(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{oops")
    assert sw.load_state(path) == {}
    path.write_text("[]")
    assert sw.load_state(path) == {}
    sw.save_state(path, {"a": 1})
    assert sw.load_state(path) == {"a": 1}
