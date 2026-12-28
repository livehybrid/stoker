"""Several standalone agents on one host, as real separate processes.

Two ``python -m stoker_agent`` processes start together, each with the env a
standalone user would give it (no STOKER_OUTPUT_SOCKET; the metrics port left at
its default, or disabled), each pointed at its OWN fake HEC with its own token.
Each replays its own distinct dataset once (rawreplay cadence, the real engine
subprocess), so the expected delivery is exact: every agent's HEC receives
exactly its own events, none lost and none of the other agent's.

The agents bind their sockets and then wait ~2 s for the standalone release
before their engines connect, so two agents started together always have both
listeners up before either engine connects: if they shared one path, both
engines would reach the same agent.

TMPDIR is set to a directory the test owns so the agents' default sockets land
somewhere the test can inspect and clean; nothing else about the env differs
from a user's shell.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import pytest

from hec_sink import HecSink

_WORKER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

N_EVENTS = 300


def _make_pack(root, name):
    """A rawreplay cadence pack whose every line names its agent."""
    pack = os.path.join(root, "pack-" + name)
    os.makedirs(os.path.join(pack, "default"))
    os.makedirs(os.path.join(pack, "dataset"))
    lines = ["2026-07-10T08:00:%02d.%03dZ agent=%s seq=%d"
             % ((i // 1000) % 60, i % 1000, name, i) for i in range(N_EVENTS)]
    with open(os.path.join(pack, "dataset", "events.log"), "w") as fh:
        fh.write("".join(line + "\n" for line in lines))
    with open(os.path.join(pack, "default", "eventgen.conf"), "w") as fh:
        fh.write("[p]\nmode = replay\nsampleFile = dataset/events.log\n")
    with open(os.path.join(pack, "pack.yaml"), "w") as fh:
        fh.write("name: p-%s\nengine: rawreplay\nreplay:\n"
                 "  dataset: dataset/events.log\n  mode: cadence\n"
                 "  time_multiple: 0.01\n"
                 "estimates:\n  bytes_per_event: 60\n" % name)
    return pack, lines


def _agent_env(tmpdir, pack, sink, token, metrics_port):
    env = {k: v for k, v in os.environ.items() if not k.startswith("STOKER_")}
    env.update({
        "PYTHONPATH": _WORKER_DIR,
        "TMPDIR": tmpdir,
        "STOKER_STANDALONE": "1",
        "STOKER_ENGINE": "rawreplay",
        "STOKER_BUNDLE": pack,
        "STOKER_HEC_URL": sink.url,
        "STOKER_HEC_TOKEN": token,
        "STOKER_INDEX": "loadtest",
        "STOKER_RATE_MODE": "count_interval",
        "STOKER_HEARTBEAT_S": "1",
    })
    if metrics_port is not None:
        env["STOKER_METRICS_PORT"] = metrics_port
    return env


def _free_tcp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _run_two(tmp_path, metrics_port):
    tmpdir = str(tmp_path / "t")
    os.makedirs(tmpdir)
    packs = {n: _make_pack(str(tmp_path), n) for n in ("a", "b")}
    sinks = {n: HecSink(token="tok-" + n).start() for n in ("a", "b")}
    procs = {}
    try:
        for n in ("a", "b"):
            procs[n] = subprocess.Popen(
                [sys.executable, "-m", "stoker_agent"],
                env=_agent_env(tmpdir, packs[n][0], sinks[n], "tok-" + n,
                               metrics_port),
                cwd=str(tmp_path), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT)
        outs = {}
        deadline = time.monotonic() + 90
        for n, proc in procs.items():
            out, _ = proc.communicate(timeout=max(1.0, deadline - time.monotonic()))
            outs[n] = out.decode("utf-8", "replace")
        return packs, sinks, procs, outs, tmpdir
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)
        for sink in sinks.values():
            sink.stop()


@pytest.mark.timeout(120)
@pytest.mark.parametrize("metrics", ["default", "shared", "off"])
def test_two_standalone_agents_each_deliver_exactly_their_own(tmp_path, metrics):
    """metrics=default: STOKER_METRICS_PORT unset (both default to 9100);
    shared: both set to the same free port (so one is guaranteed busy);
    off: 0, isolating the output-socket behaviour."""
    port = {"default": None, "shared": str(_free_tcp_port()), "off": "0"}[metrics]
    packs, sinks, procs, outs, tmpdir = _run_two(tmp_path, port)

    for n in ("a", "b"):
        other = "b" if n == "a" else "a"
        got = [e["event"] for e in sinks[n].events]
        detail = "agent %s rc=%s output:\n%s" % (n, procs[n].returncode,
                                                 outs[n][-3000:])
        assert procs[n].returncode == 0, detail
        # cross-talk: nothing of the other agent's reached this HEC
        assert not any(("agent=%s " % other) in ev for ev in got), detail
        # exact, per agent: every event exactly once, no loss. Order across
        # HEC batches is not guaranteed (several sender threads), so compare
        # as a sorted multiset.
        assert len(got) == N_EVENTS, "%d != %d; %s" % (len(got), N_EVENTS, detail)
        assert sorted(got) == sorted(packs[n][1]), detail
        assert all(r["auth_ok"] for r in sinks[n].records), detail

    if metrics == "shared":
        # exactly one agent got the port; the other said so and carried on
        warned = [n for n in ("a", "b") if "metrics port %s is already in use"
                  % port in outs[n]]
        assert len(warned) == 1, outs

    # both agents removed their own sockets on exit
    assert [f for f in os.listdir(tmpdir) if f.endswith(".sock")] == []
