"""The bundled trigger packs: generated, and shaped like what a detection needs.

Each pack is the events a specific kind of search fires on, so the tests read
the datasets the way such a search would (count the failures from one source
inside a window, look for the success that follows) rather than re-deriving
them from the generator.
"""
from __future__ import annotations

import collections
import datetime
import importlib.util
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKS = REPO_ROOT / "packs"

NAMES = ("ssh-brute-force", "ssh-root-login", "windows-logon-brute-force",
         "windows-password-spray", "aws-console-brute-force")


def _generator():
    spec = importlib.util.spec_from_file_location(
        "gen_trigger_packs", str(REPO_ROOT / "tools" / "gen_trigger_packs.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _events(name):
    lines = (PACKS / name / "dataset" / "events.log").read_text(encoding="utf-8").splitlines()
    assert lines and all(line.strip() for line in lines), name
    return lines


def test_committed_packs_are_what_the_generator_writes():
    gen = _generator()
    assert tuple(p["name"] for p in gen.PACKS) == NAMES
    for pack in gen.PACKS:
        for rel, text in gen.render(pack).items():
            path = PACKS / pack["name"] / rel
            assert path.is_file(), "missing %s (run tools/gen_trigger_packs.py)" % path
            with open(str(path), "r", encoding="utf-8", newline="") as handle:
                assert handle.read() == text, (
                    "%s is out of date (run tools/gen_trigger_packs.py)" % path)
    assert gen.main(["--check"]) == 0


def test_pack_yaml_declares_a_replay_pack_tagged_for_triggers():
    for name in NAMES:
        text = (PACKS / name / "pack.yaml").read_text(encoding="utf-8")
        assert "\nname: %s\n" % name in text
        assert "\nengine: rawreplay\n" in text
        assert "\n  dataset: dataset/events.log\n" in text
        assert re.search(r"^tags: trigger, ", text, re.M), name
        assert re.search(r'^  sourcetype: "\S+"$', text, re.M), name
        # The worker's pack.yaml parser is line-based: nothing may wrap.
        assert all(len(line) < 400 for line in text.splitlines())


def test_only_documentation_addresses_and_accounts_appear():
    # RFC 5737 documentation ranges and RFC 1918 private space only, and the
    # AWS documentation account id: nothing that could be somebody's.
    allowed = re.compile(r"^(203\.0\.113\.|198\.51\.100\.|10\.)")
    for name in NAMES:
        text = "\n".join(_events(name))
        for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            # A Chrome version in a user agent is not an address.
            if ip.endswith(".0.0.0"):
                continue
            assert allowed.match(ip), "%s: unexpected address %s" % (name, ip)
    for record in (json.loads(line) for line in _events("aws-console-brute-force")):
        assert record["recipientAccountId"] == "111122223333"
        assert record["userIdentity"]["accountId"] == "111122223333"


_SSH = re.compile(
    r"^(?P<mon>[A-Z][a-z]{2}) (?P<day>[ \d]\d) (?P<time>\d\d:\d\d:\d\d) (?P<host>\S+) "
    r"sshd\[\d+\]: (?P<msg>.*)$")


def _ssh(name):
    out = []
    for line in _events(name):
        m = _SSH.match(line)
        assert m, "not a syslog sshd line: %r" % line
        when = datetime.datetime.strptime(
            "2026 %s %s %s" % (m.group("mon"), m.group("day").strip(), m.group("time")),
            "%Y %b %d %H:%M:%S")
        out.append((when, m.group("host"), m.group("msg")))
    return out


def test_ssh_brute_force_is_a_burst_of_failures_then_a_success_from_one_source():
    rows = _ssh("ssh-brute-force")
    assert len({host for _when, host, _msg in rows}) == 1
    failed = [(when, msg) for when, _host, msg in rows if msg.startswith("Failed password for ")]
    accepted = [(when, msg) for when, _host, msg in rows if msg.startswith("Accepted password for ")]
    assert len(failed) == 40 and len(accepted) == 1
    sources = {re.search(r" from (\S+) port ", msg).group(1) for _when, msg in failed + accepted}
    assert sources == {"203.0.113.45"}
    # Dense enough for a per-minute threshold, and the success comes last.
    assert (failed[-1][0] - failed[0][0]).total_seconds() <= 60
    assert accepted[0][0] >= failed[-1][0]
    assert [when for when, _h, _m in rows] == sorted(when for when, _h, _m in rows)
    # More than one account is guessed, some of which do not exist.
    assert len({re.search(r"for (?:invalid user )?(\S+) from", m).group(1)
                for _w, m in failed}) >= 10
    assert any("invalid user" in msg for _when, msg in failed)


def test_ssh_root_login_is_one_accepted_root_session():
    rows = _ssh("ssh-root-login")
    assert [msg.split(" from ")[0] for _w, _h, msg in rows][:1] == ["Accepted password for root"]
    assert len(rows) == 2 and "session opened for user root" in rows[1][2]


def _winevents(name):
    out = []
    for line in _events(name):
        assert line.startswith("<Event xmlns=") and line.endswith("</Event>")
        data = dict(re.findall(r"<Data Name='([^']+)'>([^<]*)</Data>", line))
        data["EventID"] = re.search(r"<EventID>(\d+)</EventID>", line).group(1)
        data["Channel"] = re.search(r"<Channel>([^<]+)</Channel>", line).group(1)
        stamp = re.search(r"SystemTime='([^']+)'", line).group(1)
        assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}Z$", stamp), stamp
        data["_when"] = datetime.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
        out.append(data)
    return out


def test_windows_logon_brute_force_hammers_one_account_then_gets_in():
    events = _winevents("windows-logon-brute-force")
    assert {e["Channel"] for e in events} == {"Security"}
    assert [e["EventID"] for e in events] == ["4625"] * 30 + ["4624"]
    assert len({e["TargetUserName"] for e in events}) == 1
    assert len({e["IpAddress"] for e in events}) == 1
    assert {e["LogonType"] for e in events} == {"3"}
    failures = events[:30]
    assert {e["Status"] for e in failures} == {"0xc000006d"}
    assert {e["SubStatus"] for e in failures} == {"0xc000006a"}       # bad password
    assert (failures[-1]["_when"] - failures[0]["_when"]).total_seconds() <= 90
    assert events[-1]["_when"] >= failures[-1]["_when"]


def test_windows_password_spray_is_one_source_against_many_accounts():
    events = _winevents("windows-password-spray")
    failures = [e for e in events if e["EventID"] == "4625"]
    successes = [e for e in events if e["EventID"] == "4624"]
    assert len(failures) == 30 and len(successes) == 1
    assert len({e["IpAddress"] for e in events}) == 1
    # The shape that separates a spray from a brute force: every failure is a
    # different account.
    assert len({e["TargetUserName"] for e in failures}) == 30
    assert successes[0]["TargetUserName"] in {e["TargetUserName"] for e in failures}
    assert (failures[-1]["_when"] - failures[0]["_when"]).total_seconds() < 300
    assert {"0xc000006a", "0xc0000064"} == {e["SubStatus"] for e in failures}


def test_aws_console_brute_force_is_failed_console_logins_then_one_without_mfa():
    records = [json.loads(line) for line in _events("aws-console-brute-force")]
    assert {r["eventName"] for r in records} == {"ConsoleLogin"}
    assert {r["eventSource"] for r in records} == {"signin.amazonaws.com"}
    assert {r["sourceIPAddress"] for r in records} == {"203.0.113.45"}
    assert {r["userIdentity"]["userName"] for r in records} == {"svc-deploy"}
    outcome = [r["responseElements"]["ConsoleLogin"] for r in records]
    assert outcome == ["Failure"] * 25 + ["Success"]
    assert all(r["errorMessage"] == "Failed authentication" for r in records[:25])
    assert "errorMessage" not in records[-1]
    assert records[-1]["additionalEventData"]["MFAUsed"] == "No"
    times = [datetime.datetime.strptime(r["eventTime"], "%Y-%m-%dT%H:%M:%SZ") for r in records]
    assert times == sorted(times)
    # 20 failures inside five minutes is the usual threshold.
    assert (times[24] - times[0]).total_seconds() < 300
    assert len({r["eventID"] for r in records}) == len(records)
    assert collections.Counter(len(r["eventID"]) for r in records) == {36: 26}
