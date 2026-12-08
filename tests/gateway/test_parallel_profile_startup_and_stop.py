"""Parallel shutdown of a multiplexed gateway.

A host serving dozens of profiles used to stop them one after another (home-channel notices, then adapter
teardown, one by one). These pin the concurrent version: teardown takes about as long as the slowest adapter,
the cap is honoured, a hung adapter is bounded and one raising does not sink the rest, and home-channel notices
go out concurrently one per chat. (The boot half of this fork row, ``gateway.profile_startup_concurrency``, was
retired at the v1.0.0 merge: upstream parallelised secondary-profile connects itself, ``_SecondaryConnectBatch``.)
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform
from gateway.run import GatewayRunner


class _Gauge:
    def __init__(self):
        self.now = 0
        self.peak = 0
        self.order = []

    async def hold(self, name, seconds=0.03):
        self.order.append(name)
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(seconds)
        finally:
            self.now -= 1



# ── shutdown ───────────────────────────────────────────────────────────────────────────────────────────────


class _SlowAdapter:
    def __init__(self, delay, hang=False, boom=False):
        self.delay, self.hang, self.boom = delay, hang, boom
        self.disconnected = False
        self.cancelled = False

    async def cancel_background_tasks(self):
        self.cancelled = True

    async def disconnect(self):
        if self.boom:
            raise RuntimeError("disconnect exploded")
        await asyncio.sleep(3600 if self.hang else self.delay)
        self.disconnected = True


def _teardown_runner(monkeypatch, timeout=5.0):
    runner = object.__new__(GatewayRunner)
    monkeypatch.setenv("HERMES_GATEWAY_ADAPTER_DISCONNECT_TIMEOUT", str(timeout))
    return runner


@pytest.mark.asyncio
async def test_teardown_all_runs_concurrently_and_tears_down_everything(monkeypatch):
    runner = _teardown_runner(monkeypatch)
    adapters = [_SlowAdapter(0.1) for _ in range(30)]
    jobs = [(a, Platform.TELEGRAM, f"p{i}") for i, a in enumerate(adapters)]
    started = time.monotonic()
    await runner._bounded_adapter_teardown_all(jobs)
    elapsed = time.monotonic() - started
    assert all(a.cancelled and a.disconnected for a in adapters)
    assert elapsed < 1.0  # serial would be 3.0s: 30 / 16 permits ~ two waves of 0.1s


@pytest.mark.asyncio
async def test_teardown_all_bounds_a_hung_adapter_and_survives_a_raise(monkeypatch):
    runner = _teardown_runner(monkeypatch, timeout=0.2)
    hung, boom = _SlowAdapter(0, hang=True), _SlowAdapter(0, boom=True)
    fine = [_SlowAdapter(0.05) for _ in range(5)]
    jobs = [(hung, Platform.TELEGRAM, "hung"), (boom, Platform.TELEGRAM, "boom")] + [
        (a, Platform.TELEGRAM, f"ok{i}") for i, a in enumerate(fine)
    ]
    started = time.monotonic()
    await asyncio.wait_for(runner._bounded_adapter_teardown_all(jobs), timeout=5)
    elapsed = time.monotonic() - started
    assert all(a.disconnected for a in fine)
    assert 0.15 < elapsed < 0.6  # the hung adapter's own bound (0.2s), not bound x adapters


@pytest.mark.asyncio
async def test_teardown_all_honours_concurrency_cap(monkeypatch):
    runner = _teardown_runner(monkeypatch)
    gauge = _Gauge()

    class _Counted(_SlowAdapter):
        async def disconnect(self):
            await gauge.hold("x", 0.02)

    jobs = [(_Counted(0), Platform.TELEGRAM, None) for _ in range(12)]
    await runner._bounded_adapter_teardown_all(jobs, concurrency=4)
    assert gauge.peak == 4
    await runner._bounded_adapter_teardown_all([])  # empty is a no-op


@pytest.mark.asyncio
async def test_stop_path_tears_down_primary_and_every_profile_together(monkeypatch):
    runner = _teardown_runner(monkeypatch)
    primary = _SlowAdapter(0.1)
    secondary = {f"p{i}": {Platform.TELEGRAM: _SlowAdapter(0.1)} for i in range(20)}
    runner.adapters = {Platform.TELEGRAM: primary}
    runner._profile_adapters = {name: dict(amap) for name, amap in secondary.items()}
    runner._restart_requested = False
    runner._agent_cache_lock = None
    runner._agent_cache = None
    runner._finalize_shutdown_agents = lambda agents: asyncio.sleep(0)
    ctx = SimpleNamespace(active_agents={}, elapsed=lambda: 0.0)
    started = time.monotonic()
    await runner._stop_finalize_agents_and_adapters(ctx)
    assert time.monotonic() - started < 1.0
    assert primary.disconnected
    assert all(a.disconnected for amap in secondary.values() for a in amap.values())
    assert runner._profile_adapters == {}


class _NoticeAdapter:
    def __init__(self, gauge, fail=False):
        self.gauge, self.fail = gauge, fail
        self.sent = []

    async def send(self, chat_id, content, **kw):
        await self.gauge.hold(chat_id, 0.03)
        self.sent.append(chat_id)
        if self.fail:
            raise RuntimeError("Chat not found")
        return SimpleNamespace(success=True)


@pytest.mark.asyncio
async def test_home_channel_notices_go_out_concurrently_one_per_chat(monkeypatch):
    runner = object.__new__(GatewayRunner)
    gauge = _Gauge()
    runner._restart_requested = False
    runner._restart_command_source = None
    runner._snapshot_running_agents = lambda: []
    runner._notice_allowed = lambda *a, **k: True
    runner._thread_metadata_for_target = lambda *a, **k: None
    runner._served_profile_homes = {}
    adapters = {}
    configs = []
    for i in range(12):
        name = f"p{i}"
        adapters[name] = {Platform.TELEGRAM: _NoticeAdapter(gauge, fail=(i == 3))}
        # p0 and p1 share one group chat: it is owed ONE notice
        chat = "-100shared" if i in (0, 1) else f"-100{i}"
        home = SimpleNamespace(chat_id=chat, thread_id=None)
        configs.append((name, Platform.TELEGRAM, SimpleNamespace(home_channel=home)))
    runner._profile_adapters = adapters
    runner.adapters = {}
    runner._served_home_channel_configs = lambda: iter(configs)

    await runner._notify_active_sessions_of_shutdown()

    assert gauge.peak > 4  # overlapped (a serial pass peaks at 1); wall time is import-noisy, so not asserted
    shared = [chat for name in ("p0", "p1") for chat in adapters[name][Platform.TELEGRAM].sent]
    assert shared == ["-100shared"]  # exactly one of the two profiles sent it
    assert adapters["p3"][Platform.TELEGRAM].sent == ["-1003"]  # a failing chat never stops the others
    assert all(adapters[f"p{i}"][Platform.TELEGRAM].sent for i in range(2, 12))
