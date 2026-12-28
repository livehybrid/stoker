"""Output-socket and metrics-port ownership when several agents share a host.

Standalone listeners are exclusive: a path another live process is listening on
is refused with a clear error (never silently taken over), a stale file from a
dead agent is cleaned up and bound, and stop() removes only the socket file this
listener bound. A busy metrics port in standalone mode is a warning, not a
failure. Managed mode keeps its original behaviour exactly; the TestManaged*
classes pin that.

Every assertion about who owns a path reaches the owner through a socket the
TEST created and holds (its own listener's accept(), its own client's connect),
never through SocketServer's bookkeeping, so a server that lies about what it
bound cannot make these tests agree with it.
"""

from __future__ import annotations

import logging
import os
import socket

import pytest

from stoker_agent.agent import EXIT_CONFIG, Agent
from stoker_agent.config import DEFAULT_OUTPUT_SOCKET, load_config
from stoker_agent.metrics import Metrics
from stoker_agent.sockserver import SocketInUseError, SocketServer, make_filler

from test_agent_rawreplay import make_replay_pack
from test_agent_standalone import FakeHec
from test_sockserver import FakeHec as SockFakeHec
from test_sockserver import envelope_line, make_slice, open_bucket, wait_for


def _short_dir(tmp_path):
    # pytest tmp paths can exceed the 108-byte unix socket limit on some hosts;
    # tmp_path itself is usually fine but keep a margin.
    return str(tmp_path)


def foreign_listener(path):
    """A listener owned by the TEST, standing in for another live agent."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen(8)
    sock.settimeout(2.0)
    return sock


def stale_socket_file(path):
    """A socket file whose listener has died: bound, then closed, not unlinked."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen(1)
    sock.close()
    assert os.path.exists(path)


def owner_accepts(listener, path):
    """True when a fresh connect to ``path`` is accepted by ``listener``."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    try:
        client.connect(path)
        conn, _ = listener.accept()
        conn.close()
        return True
    except OSError:
        return False
    finally:
        client.close()


def make_server(path, exclusive=None):
    """exclusive=None constructs with SocketServer's own default (managed)."""
    hec = SockFakeHec()
    kwargs = {} if exclusive is None else {"exclusive": exclusive}
    server = SocketServer(path, hec, open_bucket(), make_filler(make_slice()),
                          **kwargs)
    return server, hec


# -- standalone (exclusive) listener ------------------------------------------


class TestExclusiveListener:
    def test_live_listener_is_refused_with_a_clear_error(self, tmp_path):
        path = os.path.join(_short_dir(tmp_path), "out.sock")
        other = foreign_listener(path)
        try:
            server, _ = make_server(path, exclusive=True)
            with pytest.raises(SocketInUseError) as info:
                server.start()
            msg = str(info.value)
            assert path in msg
            assert "STOKER_OUTPUT_SOCKET" in msg
            assert "own path" in msg
            # The other agent still owns its address: our connect reaches ITS
            # listener, not a newcomer's.
            assert owner_accepts(other, path)
            server.stop(join_timeout_s=1.0)
            # and a refused start must not delete the other agent's file
            assert owner_accepts(other, path)
        finally:
            other.close()

    def test_stale_file_from_dead_agent_is_cleaned_up_and_bound(self, tmp_path):
        path = os.path.join(_short_dir(tmp_path), "out.sock")
        stale_socket_file(path)
        server, hec = make_server(path, exclusive=True)
        server.start()
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(path)
            client.sendall(envelope_line("after-stale"))
            # delivered through OUR server: it really bound the path
            assert wait_for(lambda: len(hec) == 1)
            assert hec.events[0]["event"] == "after-stale"
            client.close()
        finally:
            server.stop(join_timeout_s=1.0)
        assert not os.path.exists(path)  # its own file, so removed on stop

    def test_stop_leaves_a_newcomers_socket_alone(self, tmp_path):
        path = os.path.join(_short_dir(tmp_path), "out.sock")
        server, _ = make_server(path, exclusive=True)
        server.start()
        # A newcomer (e.g. an older agent that unlinks whatever is there) takes
        # the path over while we are still running.
        os.unlink(path)
        newcomer = foreign_listener(path)
        try:
            server.stop(join_timeout_s=1.0)
            assert os.path.exists(path), "stop() removed the newcomer's socket"
            assert owner_accepts(newcomer, path)
        finally:
            newcomer.close()

    def test_non_socket_at_path_is_refused_not_deleted(self, tmp_path):
        path = os.path.join(_short_dir(tmp_path), "out.sock")
        with open(path, "w") as fh:
            fh.write("precious")
        server, _ = make_server(path, exclusive=True)
        with pytest.raises(SocketInUseError) as info:
            server.start()
        assert path in str(info.value)
        with open(path) as fh:
            assert fh.read() == "precious"


def _standalone_env(tmp_path, sock_path, metrics_port="0"):
    return {
        "STOKER_STANDALONE": "1",
        "STOKER_ENGINE": "rawreplay",
        "STOKER_BUNDLE": make_replay_pack(tmp_path, mode="cadence",
                                          time_multiple=0.05),
        "STOKER_HEC_URL": "http://fake-hec:8088",
        "STOKER_HEC_TOKEN": "tok",
        "STOKER_INDEX": "loadtest",
        "STOKER_RATE_MODE": "count_interval",
        "STOKER_DURATION_S": "",
        "STOKER_OUTPUT_SOCKET": sock_path,
        "STOKER_METRICS_PORT": metrics_port,
        "STOKER_HEARTBEAT_S": "1",
    }


@pytest.mark.timeout(60)
def test_standalone_agent_refuses_a_live_socket_path(tmp_path, caplog):
    """End to end: a standalone agent pointed at another agent's live socket
    exits with the config error code and a message naming the path, and the
    other agent keeps its address."""
    path = os.path.join(_short_dir(tmp_path), "shared.sock")
    other = foreign_listener(path)
    sinks = []

    def hec_factory(url, token, gzip_enabled, verify_tls, ack, ca_bundle=None):
        sink = FakeHec(url, token, gzip_enabled, verify_tls, ack)
        sinks.append(sink)
        return sink

    try:
        agent = Agent(load_config(_standalone_env(tmp_path, path)),
                      hec_factory=hec_factory)
        with caplog.at_level(logging.ERROR, logger="stoker.agent"):
            rc = agent.run()
        assert rc == EXIT_CONFIG
        errors = " ".join(r.getMessage() for r in caplog.records
                          if r.levelno >= logging.ERROR)
        assert path in errors and "own path" in errors
        assert owner_accepts(other, path)
        assert all(len(s) == 0 for s in sinks)
    finally:
        other.close()


def test_standalone_default_socket_is_private_per_agent():
    env = {"STOKER_STANDALONE": "1", "STOKER_BUNDLE": "/p",
           "STOKER_HEC_URL": "http://h:8088", "STOKER_HEC_TOKEN": "t",
           "STOKER_INDEX": "i", "STOKER_RATE_MODE": "count_interval"}
    a = load_config(env).output_socket
    b = load_config(env).output_socket
    assert a != b
    assert a != DEFAULT_OUTPUT_SOCKET and b != DEFAULT_OUTPUT_SOCKET
    assert ("-%d-" % os.getpid()) in os.path.basename(a)
    # an explicit path is used verbatim
    assert load_config(dict(env, STOKER_OUTPUT_SOCKET="/run/x.sock")
                       ).output_socket == "/run/x.sock"


# -- metrics port ---------------------------------------------------------------


@pytest.fixture
def clean_registry():
    """Metrics registers its gauges on the global prometheus registry before it
    binds; unregister them so a failed bind here cannot leak into other tests."""
    yield
    try:
        from prometheus_client import REGISTRY
    except ImportError:  # pragma: no cover
        return
    for collector in list(REGISTRY._collector_to_names):
        names = REGISTRY._collector_to_names.get(collector, ())
        if any(n.startswith("stoker_") for n in names):
            REGISTRY.unregister(collector)


def _busy_port():
    """A TCP port held by the test (bound on all interfaces, listening)."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("0.0.0.0", 0))
    holder.listen(1)
    return holder, holder.getsockname()[1]


def test_standalone_metrics_busy_port_warns_and_continues(clean_registry, caplog):
    pytest.importorskip("prometheus_client")
    holder, port = _busy_port()
    try:
        metrics = Metrics(port, tolerate_busy_port=True)
        with caplog.at_level(logging.WARNING, logger="stoker.metrics"):
            metrics.start()  # must not raise
        warnings = [r.getMessage() for r in caplog.records
                    if r.levelno == logging.WARNING]
        assert any(str(port) in w and "STOKER_METRICS_PORT" in w
                   for w in warnings), warnings
        metrics.update({"events_total": 1})  # a no-op, not a crash
    finally:
        holder.close()


# -- managed mode: pinned unchanged ---------------------------------------------


class _ManagedControl(object):
    """A control plane that hands out one rawreplay cadence slice and releases
    it at once (the real managed conversation, minus HTTP)."""

    def __init__(self, bundle):
        self._bundle = bundle
        self.finals = []

    def claim(self, holder, hint_slot=None):
        return {
            "run_id": 7, "slot": 0, "total_workers": 1, "lease_id": "le",
            "engine": "rawreplay",
            "bundle": {"url": self._bundle}, "share": {"count": None},
            "hec": {"url": "http://fake-hec:8088", "index": "loadtest"},
            "telemetry": {"interval_s": 0.2}, "released": False,
        }

    def ready(self, slot, lease_id):
        pass

    def heartbeat(self, payload):
        return {"command": "release"}

    def final(self, slot, summary, log_tail, deadline=None, lease_id=None):
        self.finals.append(summary)
        return True

    def seconds_since_ack(self):
        return 0.0

    def should_pause(self):
        return False

    def deadman_expired(self):
        return False


def _managed_env(sock_path=None, metrics_port="0"):
    env = {"STOKER_RUN_ID": "7", "STOKER_CONTROL_URL": "http://ctl.invalid",
           "STOKER_RUN_JWT": "jwt", "STOKER_TOTAL_WORKERS": "1",
           "STOKER_HEC_TOKEN": "tok", "STOKER_METRICS_PORT": metrics_port,
           "STOKER_HEARTBEAT_S": "1"}
    if sock_path is not None:
        env["STOKER_OUTPUT_SOCKET"] = sock_path
    return env


class TestManagedUnchanged:
    def test_managed_default_socket_is_still_the_fixed_path(self):
        assert load_config(_managed_env()).output_socket == "/tmp/stoker-output.sock"

    def test_managed_listener_still_replaces_whatever_is_at_the_path(self, tmp_path):
        """Managed SocketServer (the default, exclusive=False): a live listener
        at the path is displaced, and stop() unlinks whatever is at the path."""
        path = os.path.join(_short_dir(tmp_path), "out.sock")
        other = foreign_listener(path)
        try:
            server, hec = make_server(path)  # the default
            server.start()  # no error, as before
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(path)
            client.sendall(envelope_line("to-managed"))
            assert wait_for(lambda: len(hec) == 1)
            client.close()
            # a newcomer's file is still removed by a managed stop()
            os.unlink(path)
            newcomer = foreign_listener(path)
            try:
                server.stop(join_timeout_s=1.0)
                assert not os.path.exists(path)
            finally:
                newcomer.close()
        finally:
            other.close()

    @pytest.mark.timeout(60)
    def test_managed_agent_takes_over_a_live_path_and_delivers(self, tmp_path):
        """A managed agent whose STOKER_OUTPUT_SOCKET has a live listener still
        binds and runs (no new refusal), delivering the whole dataset."""
        from test_agent_rawreplay import DATASET_LINES
        path = os.path.join(_short_dir(tmp_path), "managed.sock")
        other = foreign_listener(path)
        sinks = []

        def hec_factory(url, token, gzip_enabled, verify_tls, ack, ca_bundle=None):
            sink = FakeHec(url, token, gzip_enabled, verify_tls, ack)
            sinks.append(sink)
            return sink

        control = _ManagedControl(make_replay_pack(tmp_path, mode="cadence",
                                                   time_multiple=0.05))
        try:
            agent = Agent(load_config(_managed_env(path)),
                          hec_factory=hec_factory, control=control)
            assert agent.run() == 0
            assert [e["event"] for e in sinks[0].events] == DATASET_LINES
            assert not os.path.exists(path)
        finally:
            other.close()

    @pytest.mark.timeout(60)
    def test_managed_agent_busy_metrics_port_still_raises(self, tmp_path,
                                                          clean_registry):
        pytest.importorskip("prometheus_client")
        holder, port = _busy_port()
        path = os.path.join(_short_dir(tmp_path), "m.sock")
        control = _ManagedControl(make_replay_pack(tmp_path, mode="cadence",
                                                   time_multiple=0.05))
        try:
            agent = Agent(load_config(_managed_env(path, metrics_port=str(port))),
                          hec_factory=lambda *a, **k: FakeHec(*a, **k),
                          control=control)
            with pytest.raises(OSError):
                agent.run()
        finally:
            holder.close()
