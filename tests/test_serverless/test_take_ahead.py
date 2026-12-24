"""Tests for opt-in job take-ahead in JobScaler."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from runpod.serverless.modules import rp_scale


class Progress:
    def __init__(self):
        self.jobs = set()

    def add(self, job):
        self.jobs.add(job["id"])

    def remove(self, job):
        self.jobs.discard(job["id"])

    def get_job_count(self):
        return len(self.jobs)


class Platform:
    """Return scripted batches and block after the script is exhausted."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.asked = []
        self.changed = asyncio.Event()

    async def take(self, _session, count):
        self.asked.append(count)
        self.changed.set()
        if not self.batches:
            await asyncio.sleep(60)
            return []
        return [{"id": job_id, "input": {}} for job_id in self.batches.pop(0)[:count]]

    async def wait_for_takes(self, count):
        while len(self.asked) < count:
            self.changed.clear()
            if len(self.asked) >= count:
                return
            await asyncio.wait_for(self.changed.wait(), timeout=3)


class Worker:
    def __init__(self, platform, concurrency, take_ahead):
        self.started = []
        self.finished = []
        self.release = {}
        self.started_changed = asyncio.Event()
        self.stopping = False
        self.scaler = rp_scale.JobScaler(
            {"handler": lambda _: None, "take_ahead": take_ahead}
        )
        self.scaler.jobs_fetcher = platform.take
        self.scaler.jobs_handler = self.handle
        self.scaler.current_concurrency = concurrency
        self.tasks = (
            asyncio.create_task(self.scaler.get_jobs(AsyncMock())),
            asyncio.create_task(self.scaler.run_jobs(None)),
        )

    async def handle(self, _session, _config, job):
        job_id = job["id"]
        self.started.append(job_id)
        self.started_changed.set()
        if not self.stopping:
            await self.release.setdefault(job_id, asyncio.Event()).wait()
        self.finished.append(job_id)

    async def wait_for_started(self, count):
        while len(self.started) < count:
            self.started_changed.clear()
            if len(self.started) >= count:
                return
            await asyncio.wait_for(self.started_changed.wait(), timeout=3)

    def finish(self, *job_ids):
        for job_id in job_ids:
            self.release.setdefault(job_id, asyncio.Event()).set()

    async def stop(self):
        self.stopping = True
        self.scaler.kill_worker()
        self.finish(*self.release)
        self.tasks[0].cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@pytest.fixture(autouse=True)
def clean_take_ahead(monkeypatch):
    monkeypatch.setattr(rp_scale, "JobsProgress", Progress)
    monkeypatch.delenv(rp_scale.TAKE_AHEAD_ENV, raising=False)


def test_take_ahead_is_disabled_by_default():
    assert rp_scale._take_ahead_from({}) == 0
    assert rp_scale.JobScaler({"handler": lambda _: None}).take_ahead == 0


def test_take_ahead_config_and_environment(monkeypatch):
    monkeypatch.setenv(rp_scale.TAKE_AHEAD_ENV, "16")
    assert rp_scale._take_ahead_from({}) == 16
    assert rp_scale._take_ahead_from({"take_ahead": 4}) == 4
    assert rp_scale._take_ahead_from({"take_ahead": 0}) == 0


@pytest.mark.parametrize("value", [True, 1.5, "1.5", "many", -1, "-1"])
def test_invalid_take_ahead_is_ignored(value):
    assert rp_scale._take_ahead_from({"take_ahead": value}) == 0


def test_take_ahead_is_disabled_with_refresh_worker():
    assert rp_scale._take_ahead_from(
        {"take_ahead": 8, "refresh_worker": True}
    ) == 0


@pytest.mark.asyncio
async def test_queue_capacity_includes_take_ahead():
    scaler = rp_scale.JobScaler({"handler": lambda _: None, "take_ahead": 3})
    scaler.concurrency_modifier = lambda _: 4
    await scaler.set_scale()
    assert scaler.jobs_queue.maxsize == 7


@pytest.mark.asyncio
async def test_deep_queue_takes_ahead_while_jobs_are_running():
    platform = Platform([["a", "b"], ["c", "d"]])
    worker = Worker(platform, concurrency=2, take_ahead=2)
    try:
        await platform.wait_for_takes(2)
        await worker.wait_for_started(2)

        assert platform.asked[:2] == [2, 2]
        assert worker.started == ["a", "b"]
        assert worker.scaler.jobs_queue.qsize() == 2

        worker.finish("a")
        await worker.wait_for_started(3)
        assert "c" in worker.started
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_short_take_does_not_request_extra_jobs():
    platform = Platform([["a"], []])
    worker = Worker(platform, concurrency=2, take_ahead=2)
    try:
        await platform.wait_for_takes(1)
        await worker.wait_for_started(1)
        worker.finish("a")
        await platform.wait_for_takes(2)
        assert platform.asked[:2] == [2, 1]
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_stop_signal_applies_to_a_held_job():
    platform = Platform([["a", "b"], ["c", "d"]])
    worker = Worker(platform, concurrency=2, take_ahead=2)
    try:
        await platform.wait_for_takes(2)
        await worker.wait_for_started(2)
        assert await worker.scaler.stop_job("c") is True

        worker.finish("a")
        await worker.wait_for_started(3)
        assert "c" not in worker.started
        assert "d" in worker.started
    finally:
        await worker.stop()
