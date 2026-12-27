"""Triggers: fire a known set of events at a HEC target on demand.

Three layers, cheapest first:

* the pure pieces (:func:`plan_times`, :func:`shift_timestamps`,
  :func:`resolve_meta`) with hand-computed expectations;
* :func:`build_plan` over real pack directories;
* the ``/api/triggers`` routes, fired at a **real local HTTP listener** standing
  in for HEC. What a fire did is asserted from what arrived on that socket
  (path, headers, the gunzipped envelopes), never from the plan the code
  built, so a fault in building the plan cannot agree with itself.
"""

from __future__ import annotations

import calendar
import datetime
import filecmp
import gzip
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from server import bundles, triggers
from server.models import Pack, Trigger, TriggerFire

from . import _helpers

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
HEC_TOKEN = "11111111-2222-3333-4444-555555555555"  # noqa: S105 (test fixture value)

# Three events 10 s and then 50 s apart, as a recorded capture would hold them.
CAPTURE = (
    "2021-05-13T09:14:00Z host=a action=failure user=root\n"
    "2021-05-13T09:14:10Z host=a action=failure user=root\n"
    "2021-05-13T09:15:00Z host=a action=success user=root\n"
)


# --------------------------------------------------------------------------- #
# A local listener standing in for HEC
# --------------------------------------------------------------------------- #

class _Sink(object):
    """Records every POST and answers from a queue (default: HEC's 200)."""

    def __init__(self):
        self.requests = []
        self.responses = []
        self.url = None

    def answer(self, status, body):
        self.responses.append((status, body))

    def events(self):
        """Every envelope received, in arrival order."""
        out = []
        for req in self.requests:
            out.extend(json.loads(line) for line in req["body"].split("\n") if line)
        return out


@pytest.fixture()
def hec(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    sink = _Sink()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 (http.server's name)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            status, body = (sink.responses.pop(0) if sink.responses
                            else (200, {"text": "Success", "code": 0}))
            sink.requests.append({
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": raw.decode("utf-8"),
            })
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sink.url = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        yield sink
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #

def _replay_pack_dir(tmp_path, name="cap", dataset=CAPTURE, defaults=None, replay_extra=""):
    pack_dir = tmp_path / name
    (pack_dir / "dataset").mkdir(parents=True)
    (pack_dir / "dataset" / "events.log").write_text(dataset, encoding="utf-8")
    defaults = defaults if defaults is not None else {
        "index": "main", "sourcetype": "cap:st", "source": "cap-source"}
    lines = ["name: %s" % name, "engine: rawreplay", "replay:",
             "  dataset: dataset/events.log", "  mode: cadence"]
    if replay_extra:
        lines.append(replay_extra)
    lines.append("defaults:")
    lines.extend("  %s: %s" % item for item in defaults.items())
    (pack_dir / "pack.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(pack_dir)


def _replay_pack(db, tmp_path, name="cap", **kwargs):
    pack_dir = _replay_pack_dir(tmp_path, name=name, **kwargs)
    pack = Pack(name=name, source_path=pack_dir, engines_json=["rawreplay"],
                stanza_count=0, verified=True, lint_status="ok")
    db.add(pack)
    db.flush()
    return pack


def _seed(db, tmp_path, hec_url, default_index=None, pack_name="cap", **pack_kwargs):
    """A committed (target, replay pack) pair; returns their ids."""
    target = _helpers.make_target(db, name="t-detect", hec_url=hec_url,
                                  default_index=default_index, token=HEC_TOKEN)
    pack = _replay_pack(db, tmp_path, name=pack_name, **pack_kwargs)
    db.commit()
    return target.id, pack.id


def _cfg(target, pack=None, events=None, overrides=None, **options):
    return triggers.TriggerConfig(
        name="t", target=target, pack=pack, events_text=events,
        overrides=overrides or {}, options=triggers.options_from(options))


def _create(client, **body):
    body.setdefault("name", "brute")
    resp = client.post("/api/triggers", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #
# plan_times
# --------------------------------------------------------------------------- #

def test_plan_times_keeps_recorded_gaps_and_ends_at_the_end():
    assert triggers.plan_times([100.0, 110.0, 160.0], 1000.0) == [940.0, 950.0, 1000.0]


def test_plan_times_does_not_reorder_an_unordered_capture():
    # The latest recorded event is the one that lands at the end, wherever it
    # sits in the file.
    assert triggers.plan_times([160.0, 100.0, 110.0], 1000.0) == [1000.0, 940.0, 950.0]


def test_plan_times_window_zero_is_one_instant():
    assert triggers.plan_times([100.0, 110.0, 160.0], 1000.0, 0) == [1000.0] * 3


def test_plan_times_window_scales_the_capture():
    # 60 s of capture fitted into 6 s: every gap shrinks tenfold.
    assert triggers.plan_times([100.0, 110.0, 160.0], 1000.0, 6.0) == [994.0, 995.0, 1000.0]


def test_plan_times_without_timestamps():
    assert triggers.plan_times([None, None, None], 1000.0) == [1000.0] * 3
    assert triggers.plan_times([None, None, None], 1000.0, 20.0) == [980.0, 990.0, 1000.0]
    assert triggers.plan_times([], 1000.0) == []


def test_plan_times_an_unstamped_event_takes_the_time_before_it():
    assert triggers.plan_times([None, 100.0, None, 160.0], 1000.0) == [
        940.0, 940.0, 940.0, 1000.0]


def test_plan_times_identical_timestamps_spread_across_a_window():
    assert triggers.plan_times([50.0, 50.0, 50.0], 1000.0, 10.0) == [990.0, 995.0, 1000.0]


# --------------------------------------------------------------------------- #
# shift_timestamps
# --------------------------------------------------------------------------- #

def test_shift_keeps_the_shape_of_an_iso_timestamp():
    text = "<TimeCreated SystemTime='2021-05-13T09:14:02.113476300Z'/>"
    assert triggers.shift_timestamps(text, 86400 + 3.5) == (
        "<TimeCreated SystemTime='2021-05-14T09:14:05.613476300Z'/>")


def test_shift_keeps_separator_fraction_width_and_offset():
    assert triggers.shift_timestamps("at 2021-12-31 23:59:59,250+01:00 x", 1.0) == (
        "at 2022-01-01 00:00:00,250+01:00 x")
    assert triggers.shift_timestamps("2021-05-13T09:14:02Z", -2) == "2021-05-13T09:14:00Z"


def test_shift_moves_every_timestamp_in_the_event_by_the_same_amount():
    text = '{"eventTime":"2021-05-13T09:14:02Z","created":"2021-05-13T09:00:00Z"}'
    assert triggers.shift_timestamps(text, 3600) == (
        '{"eventTime":"2021-05-13T10:14:02Z","created":"2021-05-13T10:00:00Z"}')


def test_shift_syslog_timestamps_keep_their_day_padding():
    assert triggers.shift_timestamps(
        "Mar  9 23:59:59 web-01 sshd[1]: x", 2, year=2026) == (
        "Mar 10 00:00:01 web-01 sshd[1]: x")
    assert triggers.shift_timestamps(
        "Mar 10 00:00:01 web-01 sshd[1]: x", -2, year=2026) == (
        "Mar  9 23:59:59 web-01 sshd[1]: x")
    assert triggers.shift_timestamps(
        "Jan 31 23:00:00 h app: x", 7200, year=2026) == "Feb  1 01:00:00 h app: x"


def test_shift_leaves_epoch_numbers_and_plain_text_alone():
    text = "id=1620897242 session 1620897242.123 nothing to see"
    assert triggers.shift_timestamps(text, 500) == text
    assert triggers.shift_timestamps("2021-05-13T09:14:02Z", 0) == "2021-05-13T09:14:02Z"


# --------------------------------------------------------------------------- #
# Metadata, splitting, the search hint
# --------------------------------------------------------------------------- #

class _T(object):
    def __init__(self, default_index):
        self.default_index = default_index


def test_meta_precedence_trigger_then_target_index_then_pack():
    defaults = {"index": "main", "sourcetype": "pack:st", "source": "pack-src"}
    # The trigger's own value wins outright.
    assert triggers.resolve_meta({"index": "mine", "sourcetype": "mine:st"},
                                 defaults, _T("tgt")) == {
        "index": "mine", "sourcetype": "mine:st", "source": "pack-src"}
    # The target's default index outranks the pack's; nothing else does.
    assert triggers.resolve_meta({}, defaults, _T("tgt")) == {
        "index": "tgt", "sourcetype": "pack:st", "source": "pack-src"}
    assert triggers.resolve_meta({}, defaults, _T(None))["index"] == "main"
    # Unresolved keys are left out, so the HEC token's defaults apply.
    assert triggers.resolve_meta({}, {}, _T(None)) == {}


def test_split_events_drops_blank_lines_and_handles_crlf():
    assert triggers.split_events("a\r\n\r\nb\n   \nc\r") == ["a", "b", "c"]


def test_search_hint_uses_the_fire_id_when_events_are_tagged():
    meta = {"index": "sec", "sourcetype": "linux_secure"}
    assert triggers.search_hint(meta, 100.2, 160.7, "abc123") == (
        'index="sec" stoker_fire_id::abc123 earliest=100 latest=161')
    assert triggers.search_hint(meta, 100.2, 160.7) == (
        'index="sec" sourcetype="linux_secure" earliest=100 latest=161')
    assert triggers.search_hint({}, None, None).startswith("index=*")


# --------------------------------------------------------------------------- #
# build_plan
# --------------------------------------------------------------------------- #

def test_replay_plan_sends_the_dataset_as_recorded_ending_now(db_session, settings, tmp_path):
    target = _helpers.make_target(db_session, default_index=None)
    pack = _replay_pack(db_session, tmp_path)
    plan = triggers.build_plan(db_session, _cfg(target, pack, rewrite_timestamps=False),
                               now_s=5000.0, settings=settings)
    assert plan.kind == "replay"
    assert plan.events == CAPTURE.splitlines()          # byte-for-byte
    assert plan.times == [4940.0, 4950.0, 5000.0]
    assert plan.meta == {"index": "main", "sourcetype": "cap:st", "source": "cap-source"}
    assert (plan.timestamps_parsed, plan.recorded_span_s) == (3, 60.0)


def test_backdate_ends_the_timeline_in_the_past(db_session, settings, tmp_path):
    target = _helpers.make_target(db_session)
    pack = _replay_pack(db_session, tmp_path)
    plan = triggers.build_plan(db_session, _cfg(target, pack, backdate_s=600, window_s=6),
                               now_s=5000.0, settings=settings)
    assert plan.times == [4394.0, 4395.0, 4400.0]


def test_rewrite_timestamps_moves_the_text_to_match_the_event_time(
        db_session, settings, tmp_path):
    target = _helpers.make_target(db_session)
    pack = _replay_pack(db_session, tmp_path)
    # 2026-01-01T00:00:00Z, so the expected text is unambiguous. No option is
    # set: moving the text is the default.
    now = 1767225600.0
    plan = triggers.build_plan(db_session, _cfg(target, pack), now_s=now, settings=settings)
    assert [e.split(" ")[0] for e in plan.events] == [
        "2025-12-31T23:59:00Z", "2025-12-31T23:59:10Z", "2026-01-01T00:00:00Z"]
    # Only the timestamp moved.
    assert plan.events[2].endswith(" host=a action=success user=root")
    untouched = triggers.build_plan(
        db_session, _cfg(target, pack, rewrite_timestamps=False), now_s=now,
        settings=settings)
    assert untouched.events == CAPTURE.splitlines()


def test_replacements_rewrite_the_event_text(db_session, settings, tmp_path):
    target = _helpers.make_target(db_session)
    pack = _replay_pack(db_session, tmp_path)
    plan = triggers.build_plan(
        db_session,
        _cfg(target, pack, replacements=[{"find": "user=root", "replace": "user=svc-ci"},
                                         {"find": "host=a", "replace": "host=web-01"}]),
        now_s=5000.0, settings=settings)
    assert all("user=svc-ci" in e and "host=web-01" in e for e in plan.events)
    assert not any("user=root" in e for e in plan.events)


def test_inline_plan_and_its_notes(db_session, settings):
    target = _helpers.make_target(db_session, default_index="sec")
    plan = triggers.build_plan(
        db_session, _cfg(target, events="first event\n\nsecond event\n",
                         overrides={"sourcetype": "my:st"}),
        now_s=5000.0, settings=settings)
    assert (plan.kind, plan.events) == ("inline", ["first event", "second event"])
    assert plan.times == [5000.0, 5000.0]
    assert plan.meta == {"index": "sec", "sourcetype": "my:st"}
    assert any("same instant" in note for note in plan.notes)

    with pytest.raises(triggers.TriggerError):
        triggers.build_plan(db_session, _cfg(target, events="  \n\n"), settings=settings)


def test_rendered_plan_renders_each_event_at_its_own_time(db_session, settings, make_pack):
    target = _helpers.make_target(db_session, default_index=None)
    pack = _helpers.make_pack(db_session, make_pack(name="tiny"), name="tiny")
    now = float(int(time.time()))
    plan = triggers.build_plan(db_session, _cfg(target, pack, count=5, window_s=40),
                               now_s=now, settings=settings)
    assert plan.kind == "rendered" and len(plan.events) == 5
    assert plan.times == [now - 40, now - 30, now - 20, now - 10, now]
    # The timestamp token wrote each event's own time: read it back out of the
    # text and it steps by the same ten seconds, ending at now.
    stamps = [datetime.datetime.strptime(e.split(" ")[0], "%Y-%m-%dT%H:%M:%S")
              for e in plan.events]
    assert [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])] == [10.0] * 4
    assert time.mktime(stamps[-1].timetuple()) == now
    assert plan.meta == {"index": "main", "sourcetype": "stoker:tiny"}


def test_caps_refuse_a_payload_that_belongs_to_a_run(db_session, settings, tmp_path):
    import dataclasses

    target = _helpers.make_target(db_session)
    pack = _replay_pack(db_session, tmp_path)
    small = dataclasses.replace(settings, trigger_max_events=2)
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, _cfg(target, pack), settings=small)
    assert excinfo.value.code == "trigger_too_large"
    assert "run" in str(excinfo.value)

    tight = dataclasses.replace(settings, trigger_max_bytes=40)
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, _cfg(target, pack), settings=tight)
    assert excinfo.value.code == "trigger_too_large"
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, _cfg(target, events=CAPTURE), settings=tight)
    assert excinfo.value.code == "trigger_too_large"


def test_a_metric_pack_or_a_missing_pack_cannot_be_triggered(db_session, settings, tmp_path):
    target = _helpers.make_target(db_session)
    metric = Pack(name="m", source_path=str(tmp_path), engines_json=["metrics"],
                  builder_config_json={"series": []}, lint_status="ok")
    gone = Pack(name="gone", source_path=str(tmp_path / "nope"),
                engines_json=["rawreplay"], lint_status="ok")
    db_session.add_all([metric, gone])
    db_session.flush()
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, _cfg(target, metric), settings=settings)
    assert excinfo.value.code == "trigger_pack_unsupported"
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, _cfg(target, gone), settings=settings)
    assert (excinfo.value.status_code, excinfo.value.code) == (409, "pack_unavailable")


def test_a_fetched_dataset_is_kept_so_a_fire_does_not_need_its_origin(
        db_session, settings, tmp_path, monkeypatch):
    pack_dir = tmp_path / "remote"
    pack_dir.mkdir()
    (pack_dir / "pack.yaml").write_text(
        "name: remote\nengine: rawreplay\nreplay:\n"
        "  dataset_url: https://example.com/capture.log\n  mode: cadence\n"
        "defaults:\n  sourcetype: remote:st\n", encoding="utf-8")
    pack = Pack(name="remote", source_path=str(pack_dir), engines_json=["rawreplay"],
                lint_status="ok")
    db_session.add(pack)
    target = _helpers.make_target(db_session)
    db_session.flush()

    calls = []

    def _fetch(url, max_bytes, timeout_s, expected_sha256=None):
        calls.append(url)
        return ("fetch %d\n" % len(calls)).encode("utf-8")

    monkeypatch.setattr(bundles, "_fetch_dataset_url", _fetch)
    first = triggers.build_plan(db_session, _cfg(target, pack), settings=settings)
    assert first.events == ["fetch 1"]
    assert calls == ["https://example.com/capture.log"]

    # The origin going away must not matter to the second fire.
    def _down(*args, **kwargs):
        raise bundles.BundleError("origin is down")

    monkeypatch.setattr(bundles, "_fetch_dataset_url", _down)
    again = triggers.build_plan(db_session, _cfg(target, pack), settings=settings)
    assert again.events == ["fetch 1"]

    # refresh_dataset asks the origin again (and reports it when it is down).
    cfg = _cfg(target, pack)
    cfg.refresh_dataset = True
    with pytest.raises(triggers.TriggerError) as excinfo:
        triggers.build_plan(db_session, cfg, settings=settings)
    assert (excinfo.value.status_code, excinfo.value.code) == (502, "dataset_fetch_failed")
    monkeypatch.setattr(bundles, "_fetch_dataset_url", _fetch)
    assert triggers.build_plan(db_session, cfg, settings=settings).events == ["fetch 2"]


def test_the_vendored_timestamp_parser_is_byte_identical_to_the_workers():
    # server/replaytimestamps.py is a copy (the control-plane image does not
    # put the rawreplay engine on its path); a trigger and a replay run must
    # read a capture's timestamps the same way, so the copy may never drift.
    assert filecmp.cmp(
        os.path.join(REPO_ROOT, "server", "replaytimestamps.py"),
        os.path.join(REPO_ROOT, "worker", "engines", "rawreplay", "stoker_rawreplay",
                     "timestamps.py"),
        shallow=False)


# --------------------------------------------------------------------------- #
# The bundled trigger packs
# --------------------------------------------------------------------------- #

BUNDLED = ("ssh-brute-force", "ssh-root-login", "windows-logon-brute-force",
           "windows-password-spray", "aws-console-brute-force")


@pytest.mark.parametrize("name", BUNDLED)
def test_every_bundled_trigger_pack_plans_cleanly(db_session, settings, name):
    pack_dir = os.path.join(REPO_ROOT, "packs", name)
    pack = Pack(name=name, source_path=pack_dir, engines_json=["rawreplay"],
                lint_status="ok")
    db_session.add(pack)
    target = _helpers.make_target(db_session, default_index=None)
    db_session.flush()
    plan = triggers.build_plan(db_session, _cfg(target, pack), now_s=1e9, settings=settings)
    # Every event's time was read from the event itself, and the whole thing
    # fits the five-minute window most brute-force searches look at.
    assert plan.timestamps_parsed == len(plan.events) > 0
    assert plan.recorded_span_s < 300
    assert max(plan.times) == 1e9
    assert plan.meta["sourcetype"] and plan.meta["source"]
    assert plan.notes == []


# --------------------------------------------------------------------------- #
# The API: CRUD and validation
# --------------------------------------------------------------------------- #

def test_create_read_update_delete(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    created = _create(client, name="ssh-brute", description=" Demo  ", pack_id=pack_id,
                      target_id=target_id, overrides={"index": "sec", "host": ""},
                      options={"window_s": 30})
    assert created["name"] == "ssh-brute"
    assert created["description"] == "Demo"
    assert (created["pack_name"], created["target_name"]) == ("cap", "t-detect")
    assert created["overrides"] == {"index": "sec"}
    assert created["options"]["window_s"] == 30
    assert created["options"]["tag_events"] is True
    assert (created["fire_count"], created["last_fire"]) == (0, None)

    # Addressable by id and by name.
    by_id = client.get("/api/triggers/%d" % created["id"]).json()
    by_name = client.get("/api/triggers/ssh-brute").json()
    assert by_id == by_name == created
    assert [t["name"] for t in client.get("/api/triggers").json()] == ["ssh-brute"]

    updated = client.put("/api/triggers/ssh-brute", json={
        "name": "ssh-brute-2", "events": "one\ntwo\n", "target_id": target_id})
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert (body["name"], body["pack_id"], body["events_count"]) == ("ssh-brute-2", None, 2)
    assert body["events"] == "one\ntwo\n"
    assert body["overrides"] == {}
    assert client.get("/api/triggers/ssh-brute").status_code == 404

    assert client.delete("/api/triggers/ssh-brute-2").status_code == 204
    assert client.get("/api/triggers").json() == []
    assert client.delete("/api/triggers/ssh-brute-2").status_code == 404


@pytest.mark.parametrize("name", ["", "12345", "has space", "-leading", "a/b", "x" * 121])
def test_a_name_must_be_url_safe_and_not_a_number(client, db_session, tmp_path, hec, name):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    resp = client.post("/api/triggers", json={
        "name": name, "pack_id": pack_id, "target_id": target_id})
    assert resp.status_code == 422, resp.text


def test_create_rejects_bad_references_and_payloads(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    base = {"name": "t1", "target_id": target_id}

    def post(**extra):
        return client.post("/api/triggers", json=dict(base, **extra))

    assert post().status_code == 422                                  # no payload
    assert post(pack_id=pack_id, events="x").status_code == 422       # both
    assert post(pack_id=99999).status_code == 422                     # unknown pack
    assert client.post("/api/triggers", json={
        "name": "t1", "pack_id": pack_id, "target_id": 99999}).status_code == 422
    assert post(pack_id=pack_id, options={"count": 0}).status_code == 422
    assert post(pack_id=pack_id, options={"backdate_s": -1}).status_code == 422
    assert client.get("/api/triggers").json() == []

    assert post(pack_id=pack_id).status_code == 201
    assert post(pack_id=pack_id).status_code == 409                   # name taken


# --------------------------------------------------------------------------- #
# The API: firing
# --------------------------------------------------------------------------- #

def test_fire_delivers_the_events_to_hec_and_reports_it(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url, default_index="sec")
    _create(client, pack_id=pack_id, target_id=target_id)

    before = time.time()
    resp = client.post("/api/triggers/brute/fire")
    after = time.time()
    assert resp.status_code == 200, resp.text
    out = resp.json()

    # What actually arrived at HEC.
    assert len(hec.requests) == 1
    request = hec.requests[0]
    assert request["path"] == "/services/collector/event"
    assert request["authorization"] == "Splunk %s" % HEC_TOKEN
    events = hec.events()
    # The capture's events, in order, each with its own timestamp moved to the
    # time it was sent with (so the text and _time agree) and nothing else
    # touched.
    assert [e["event"].split(" ", 1)[1] for e in events] == [
        line.split(" ", 1)[1] for line in CAPTURE.splitlines()]
    for event in events:
        written = calendar.timegm(time.strptime(event["event"].split(" ", 1)[0],
                                                "%Y-%m-%dT%H:%M:%SZ"))
        assert abs(written - event["time"]) < 1.001
        assert event["index"] == "sec"                 # the target's default index
        assert event["sourcetype"] == "cap:st"         # the pack's
        assert event["source"] == "cap-source"
        assert "host" not in event
        assert event["fields"] == {"stoker_fire_id": out["fire_id"],
                                   "stoker_trigger": "brute"}
    times = [e["time"] for e in events]
    assert before - 0.01 <= times[2] <= after + 0.01   # the last event lands now
    assert [round(times[1] - times[0], 3), round(times[2] - times[1], 3)] == [10.0, 50.0]

    # And what the caller was told.
    assert (out["ok"], out["status"], out["http_status"]) == (True, "ok", 200)
    assert (out["events_total"], out["events_sent"]) == (3, 3)
    assert out["bytes_sent"] == len(CAPTURE.replace("\n", "").encode("utf-8"))
    assert (out["trigger"], out["target"], out["kind"], out["payload"]) == (
        "brute", "t-detect", "replay", "cap")
    assert (out["index"], out["sourcetype"], out["source"], out["host"]) == (
        "sec", "cap:st", "cap-source", None)
    assert out["search"].startswith('index="sec" stoker_fire_id::%s ' % out["fire_id"])
    assert out["earliest_s"] == times[0] or abs(out["earliest_s"] - times[0]) < 0.001
    # The token never comes back.
    assert HEC_TOKEN not in resp.text


def test_fire_overrides_apply_to_that_fire_only(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    created = _create(client, pack_id=pack_id, target_id=target_id,
                      overrides={"sourcetype": "saved:st"})

    resp = client.post("/api/triggers/%d/fire" % created["id"], json={
        "overrides": {"index": "ci", "host": "runner-7"}, "window_s": 0,
        "replacements": [{"find": "user=root", "replace": "user=ci"}]})
    assert resp.status_code == 200, resp.text
    first = hec.events()
    assert {e["index"] for e in first} == {"ci"}
    assert {e["host"] for e in first} == {"runner-7"}
    assert {e["sourcetype"] for e in first} == {"saved:st"}
    assert len({e["time"] for e in first}) == 1          # window 0: one instant
    assert all("user=ci" in e["event"] for e in first)

    # The saved trigger is unchanged, and so is the next plain fire.
    assert client.get("/api/triggers/brute").json() == dict(
        created, fire_count=1, last_fire=resp.json())
    hec.requests[:] = []
    assert client.post("/api/triggers/brute/fire").status_code == 200
    second = hec.events()
    assert {e["index"] for e in second} == {"main"}      # the pack's own again
    assert all("host" not in e for e in second)
    assert len({e["time"] for e in second}) == 3
    assert all("user=root" in e["event"] for e in second)


def test_untagged_fire_sends_no_indexed_fields(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id, options={"tag_events": False})
    out = client.post("/api/triggers/brute/fire").json()
    assert all("fields" not in e for e in hec.events())
    assert out["tagged"] is False
    assert "stoker_fire_id" not in out["search"]
    assert 'sourcetype="cap:st"' in out["search"]


def test_rewrite_off_sends_the_capture_byte_for_byte(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id,
            options={"rewrite_timestamps": False})
    assert client.post("/api/triggers/brute/fire").status_code == 200
    events = hec.events()
    assert [e["event"] for e in events] == CAPTURE.splitlines()
    # The event time still moved: it travels beside the text, not in it.
    assert abs(events[-1]["time"] - time.time()) < 30


def test_inline_trigger_fires_pasted_events(client, db_session, tmp_path, hec):
    target_id, _pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, name="one-off", target_id=target_id,
            events="Jan  5 10:00:00 db-02 sshd[1]: Accepted password for root\n",
            overrides={"sourcetype": "linux_secure"})
    out = client.post("/api/triggers/one-off/fire").json()
    assert (out["kind"], out["events_sent"]) == ("inline", 1)
    (event,) = hec.events()
    assert event["sourcetype"] == "linux_secure"
    # The syslog timestamp was brought to now; the rest is as pasted.
    stamp, rest = event["event"][:15], event["event"][15:]
    assert rest == " db-02 sshd[1]: Accepted password for root"
    written = calendar.timegm(time.strptime(
        "%d %s" % (time.gmtime().tm_year, stamp), "%Y %b %d %H:%M:%S"))
    assert abs(written - event["time"]) < 1.001
    assert abs(event["time"] - time.time()) < 30


def test_a_refused_fire_is_a_502_that_still_says_what_happened(
        client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id)
    hec.answer(403, {"text": "Invalid token", "code": 4})

    resp = client.post("/api/triggers/brute/fire")
    assert resp.status_code == 502
    out = resp.json()
    assert (out["ok"], out["status"], out["events_sent"], out["http_status"]) == (
        False, "failed", 0, 403)
    assert "Invalid token" in out["error"]
    assert (out["earliest_s"], out["latest_s"]) == (None, None)
    assert HEC_TOKEN not in resp.text

    # It is in the history, and the trigger's summary shows it as the latest.
    fires = client.get("/api/triggers/brute/fires").json()
    assert [f["fire_id"] for f in fires] == [out["fire_id"]]
    assert client.get("/api/triggers/brute").json()["last_fire"]["status"] == "failed"


def test_a_fire_stops_at_the_first_refused_batch_and_reports_partial(
        client, db_session, tmp_path, hec, monkeypatch):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id)
    # One envelope per POST, and HEC refuses the second.
    monkeypatch.setattr(triggers, "_BATCH_BYTES", 1)
    hec.answer(200, {"text": "Success", "code": 0})
    hec.answer(503, {"text": "Server is busy", "code": 9})

    resp = client.post("/api/triggers/brute/fire")
    assert resp.status_code == 502
    out = resp.json()
    assert (out["status"], out["events_total"], out["events_sent"]) == ("partial", 3, 1)
    assert "Server is busy" in out["error"]
    # Two POSTs reached HEC and no third was attempted after the refusal.
    assert len(hec.requests) == 2
    assert out["bytes_sent"] == len(CAPTURE.splitlines()[0].encode("utf-8"))


def test_an_unreachable_hec_is_a_failed_fire_not_a_500(client, db_session, tmp_path, hec):
    # A port nothing listens on: bind one, note it, close it.
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead = "http://127.0.0.1:%d" % probe.getsockname()[1]
    probe.close()
    target_id, pack_id = _seed(db_session, tmp_path, dead)
    _create(client, pack_id=pack_id, target_id=target_id)
    resp = client.post("/api/triggers/brute/fire")
    assert resp.status_code == 502
    out = resp.json()
    assert (out["status"], out["events_sent"], out["http_status"]) == ("failed", 0, None)
    assert "could not reach HEC" in out["error"]


def test_a_fire_that_cannot_be_attempted_records_nothing(client, db_session, tmp_path, hec):
    target = _helpers.make_target(db_session, name="no-token", hec_url=hec.url, token=None)
    pack = _replay_pack(db_session, tmp_path)
    db_session.commit()
    _create(client, pack_id=pack.id, target_id=target.id)
    resp = client.post("/api/triggers/brute/fire")
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "target_no_token"
    assert hec.requests == []
    assert client.get("/api/triggers/brute/fires").json() == []
    assert client.post("/api/triggers/nope/fire").status_code == 404


def test_fire_history_is_newest_first_and_bounded(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id)
    ids = [client.post("/api/triggers/brute/fire").json()["fire_id"] for _ in range(3)]
    assert len(set(ids)) == 3
    fires = client.get("/api/triggers/brute/fires").json()
    assert [f["fire_id"] for f in fires] == ids[::-1]
    assert [f["fire_id"] for f in client.get(
        "/api/triggers/brute/fires", params={"limit": 2}).json()] == ids[:0:-1]
    listed = client.get("/api/triggers").json()[0]
    assert (listed["fire_count"], listed["last_fire"]["fire_id"]) == (3, ids[2])
    # Each fire stamped its own id on its own events.
    seen = [e["fields"]["stoker_fire_id"] for e in hec.events()]
    assert seen == [ids[0]] * 3 + [ids[1]] * 3 + [ids[2]] * 3


def test_preview_sends_nothing(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    unsaved = client.post("/api/triggers/preview", json={
        "pack_id": pack_id, "target_id": target_id, "options": {"window_s": 6},
        "overrides": {"index": "sec"}, "limit": 2})
    assert unsaved.status_code == 200, unsaved.text
    body = unsaved.json()
    assert (body["kind"], body["events_total"], body["timestamps_parsed"]) == ("replay", 3, 3)
    assert body["recorded_span_s"] == 60.0
    assert [e["event"].split(" ", 1)[1] for e in body["events"]] == [
        line.split(" ", 1)[1] for line in CAPTURE.splitlines()[:2]]
    assert round(body["latest_s"] - body["earliest_s"], 3) == 6.0
    assert body["meta"] == {"index": "sec", "sourcetype": "cap:st", "source": "cap-source"}

    _create(client, pack_id=pack_id, target_id=target_id)
    saved = client.get("/api/triggers/brute/preview")
    assert saved.status_code == 200
    assert saved.json()["events_total"] == 3
    assert round(saved.json()["latest_s"] - saved.json()["earliest_s"], 3) == 60.0

    assert hec.requests == []
    assert client.get("/api/triggers/brute/fires").json() == []


def test_a_target_or_pack_a_trigger_uses_cannot_be_deleted(client, db_session, tmp_path, hec):
    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, pack_id=pack_id, target_id=target_id)

    refused = client.delete("/api/targets/%d" % target_id)
    assert refused.status_code == 409 and "brute" in refused.text
    refused = client.delete("/api/packs/%d" % pack_id)
    assert refused.status_code == 409 and "brute" in refused.text
    assert client.post("/api/triggers/brute/fire").status_code == 200   # still whole

    # Deleting the trigger takes its history with it and frees both.
    assert client.delete("/api/triggers/brute").status_code == 204
    db_session.expire_all()
    assert db_session.query(TriggerFire).count() == 0
    assert client.delete("/api/targets/%d" % target_id).status_code == 204
    assert client.delete("/api/packs/%d" % pack_id).status_code == 204


def test_a_repo_whose_pack_a_trigger_uses_cannot_be_deleted(client, db_session, tmp_path, hec):
    # Deleting a repo deletes the packs it indexed, so it is a third way to
    # take a trigger's pack away.
    from server.models import Repo

    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    repo = Repo(url="https://example.invalid/packs.git", auth_kind="none")
    db_session.add(repo)
    db_session.flush()
    db_session.get(Pack, pack_id).repo_id = repo.id
    db_session.commit()
    repo_id = repo.id
    _create(client, pack_id=pack_id, target_id=target_id)

    refused = client.delete("/api/repos/%d" % repo_id)
    assert refused.status_code == 409 and "brute" in refused.text
    db_session.expire_all()
    assert db_session.get(Pack, pack_id) is not None
    assert db_session.get(Repo, repo_id) is not None
    assert client.post("/api/triggers/brute/fire").status_code == 200   # still whole

    assert client.delete("/api/triggers/brute").status_code == 204
    assert client.delete("/api/repos/%d" % repo_id).status_code == 204
    db_session.expire_all()
    assert db_session.get(Pack, pack_id) is None


def test_a_viewer_can_read_triggers_but_not_fire_them(settings, fake_driver, tmp_path, hec):
    from .test_api_tokens import (ADMIN_PASSWORD, ADMIN_USER, _admin_client, _bearer,
                                  _build_client, _make_auth_settings, _mint_token)
    from server import db as db_mod

    auth_settings = _make_auth_settings(settings, ADMIN_USER, ADMIN_PASSWORD)
    with _admin_client(auth_settings, fake_driver) as admin:
        viewer = _mint_token(admin, "ro", "viewer").json()["token"]
        operator = _mint_token(admin, "ci", "operator").json()["token"]
        session = db_mod.SessionLocal()
        try:
            target_id, pack_id = _seed(session, tmp_path, hec.url)
        finally:
            session.close()
        assert admin.post("/api/triggers", json={
            "name": "brute", "pack_id": pack_id, "target_id": target_id}).status_code == 201

    with _build_client(auth_settings, fake_driver) as anon:
        assert anon.get("/api/triggers").status_code == 401
        assert anon.post("/api/triggers/brute/fire").status_code == 401

        ro = _bearer(viewer)
        assert anon.get("/api/triggers/brute", headers=ro).status_code == 200
        assert anon.post("/api/triggers/brute/fire", headers=ro).status_code == 403
        assert anon.post("/api/triggers/preview", headers=ro, json={
            "pack_id": pack_id, "target_id": target_id}).status_code == 403
        assert hec.requests == []

        # An operator API token is what a pipeline fires with; the fire is
        # attributed to it.
        fired = anon.post("/api/triggers/brute/fire", headers=_bearer(operator))
        assert fired.status_code == 200, fired.text
        assert len(hec.requests) == 1
        assert "ci" in fired.json()["fired_by"]


# --------------------------------------------------------------------------- #
# Config export / import
# --------------------------------------------------------------------------- #

def test_triggers_travel_in_a_config_export_by_name(client, db_session, tmp_path, hec):
    from server import configio

    target_id, pack_id = _seed(db_session, tmp_path, hec.url)
    _create(client, name="from-pack", pack_id=pack_id, target_id=target_id,
            overrides={"index": "sec"}, options={"window_s": 30, "backdate_s": 60})
    _create(client, name="pasted", target_id=target_id, events="one\ntwo\n",
            description="two lines")
    client.post("/api/triggers/pasted/fire")

    doc = configio.export_config(db_session)
    rows = {row["name"]: row for row in doc["triggers"]}
    assert set(rows) == {"from-pack", "pasted"}
    assert (rows["from-pack"]["target"], rows["from-pack"]["pack"]) == ("t-detect", "cap")
    assert rows["pasted"]["pack"] is None and rows["pasted"]["events_text"] == "one\ntwo\n"
    assert "id" not in rows["pasted"] and "target_id" not in rows["pasted"]
    doc = json.loads(json.dumps(doc, default=str))      # as it travels

    # Restore onto an instance that has the target and pack but no triggers.
    for name in ("from-pack", "pasted"):
        assert client.delete("/api/triggers/%s" % name).status_code == 204
    db_session.expire_all()
    report = configio.import_config(db_session, doc)
    db_session.commit()
    assert report["triggers"] == 2 and report["skipped"] == []
    restored = {t["name"]: t for t in client.get("/api/triggers").json()}
    assert restored["from-pack"]["pack_name"] == "cap"
    assert restored["from-pack"]["overrides"] == {"index": "sec"}
    assert restored["from-pack"]["options"]["window_s"] == 30
    assert restored["from-pack"]["options"]["backdate_s"] == 60
    assert restored["pasted"]["events_count"] == 2
    assert restored["pasted"]["description"] == "two lines"
    assert restored["pasted"]["fire_count"] == 0        # history does not travel

    # Idempotent, and a trigger whose pack is not here yet is skipped by name.
    again = configio.import_config(db_session, doc)
    assert again["triggers"] == 0
    doc["triggers"].append({"name": "orphan", "target": "t-detect", "pack": "not-indexed"})
    doc["triggers"].append({"name": "nowhere", "target": "no-such-target", "pack": "cap"})
    report = configio.import_config(db_session, doc)
    db_session.commit()
    assert report["triggers"] == 0
    assert len(report["skipped"]) == 2
    assert any("orphan" in s and "not-indexed" in s for s in report["skipped"])
    assert any("nowhere" in s and "no-such-target" in s for s in report["skipped"])
    assert db_session.query(Trigger).count() == 2
