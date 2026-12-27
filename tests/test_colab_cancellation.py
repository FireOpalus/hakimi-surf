"""Race the Colab scheduler's network waits against local cancellation."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import BaseModel, SecretStr

from hakimi.colab_compute import ColabComputeHub
from hakimi.security import Rejected
from hakimi.store import Store
from scripts import colab_worker


@pytest.fixture
def worker_settings(settings):
    return settings.model_copy(
        update={
            "colab_worker_url": "http://worker.test",
            "colab_worker_token": SecretStr("test-worker-token"),
        }
    )


@pytest.mark.parametrize(
    ("phase", "outcome", "emergency"),
    [
        ("poll", "succeeded", False),
        ("poll", "failed", True),
        ("poll", "cancelled", True),
        ("poll", "missing", False),
        ("poll", "timeout", False),
        ("pre_dispatch", "reject", False),
        ("pre_dispatch", "exception", True),
        ("pre_dispatch", "ok", False),
        ("dispatch", "reject", False),
        ("dispatch", "busy", True),
        ("dispatch", "accepted", False),
        ("dispatch", "accepted", True),
        ("reconcile", "succeeded", True),
        ("reconcile", "missing", False),
        ("reconcile", "timeout", False),
    ],
)
async def test_cancel_wins_over_late_scheduler_response(
    worker_settings, store, phase, outcome, emergency
):
    entered, release = asyncio.Event(), asyncio.Event()
    completed = AsyncMock()
    now = 1_750_000_000.0
    cancels = []

    async def pause():
        entered.set()
        await release.wait()

    async def prepare(job):
        if phase == "pre_dispatch":
            await pause()
            if outcome == "reject":
                raise Rejected("rejected")
            if outcome == "exception":
                raise RuntimeError("late failure")
        return {}

    async def worker(request):
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={"active_sessions": 0})
        if path == "/v1/sessions/terminate":
            return httpx.Response(200, json={"terminated_sessions": 1})
        if path.endswith("/cancel"):
            cancels.append(path)
            if phase == "poll" and outcome == "timeout" and len(cancels) == 1:
                await pause()
            return httpx.Response(200, json={"status": "cancelled"})
        if path == "/v1/jobs":
            assert phase != "pre_dispatch"
            if phase == "reconcile":
                raise httpx.ReadTimeout("ambiguous submission")
            if phase == "dispatch":
                await pause()
                if outcome == "reject":
                    return httpx.Response(400, json={"detail": "colab_invalid_job"})
                if outcome == "busy":
                    return httpx.Response(409)
            return httpx.Response(202)
        assert request.method == "GET" and path.startswith("/v1/jobs/")
        if phase == "poll" and outcome == "timeout":
            # Keep the race on the actual cancel call after the final status check.
            return httpx.Response(200, json={"status": "running"})
        await pause()
        if outcome == "missing":
            return httpx.Response(404, json={"detail": "job_not_found"})
        if outcome == "timeout":
            raise httpx.ReadTimeout("late timeout")
        return httpx.Response(
            200, json={"status": outcome, "result": {"late": True}, "cu_used": 3.5}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, pre_dispatch=prepare, on_complete=completed)
        job_id = (await hub.submit_job("demo", {}))["id"]
        if phase == "poll":
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == "running"
            if outcome == "timeout":
                now += hub.config.job_timeout_seconds + 1
        async with asyncio.timeout(3):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(hub.scheduler_step())
                await entered.wait()
                if emergency:
                    assert (await hub.emergency_terminate_sessions())["cancelled_jobs"] == 1
                    cancelled = (await hub.list_jobs())[0]
                    assert cancelled["error_code"] == "emergency_terminated"
                else:
                    cancelled = await hub.cancel_job(job_id)
                    assert cancelled["error_code"] == "cancelled"
                assert cancelled["status"] == "cancelled"
                now += 30
                release.set()

        assert await hub.list_jobs() == [cancelled]
        completed.assert_not_awaited()
        assert job_id not in hub._dispatch_backoff_attempts
        assert job_id not in hub._dispatch_backoff_until
        assert job_id not in hub._in_flight_dispatch_ids
        if outcome == "accepted":
            # A late worker acceptance requires a compensating per-job cancel.
            assert cancels == [f"/v1/jobs/{job_id}/cancel"] * (1 if emergency else 2)
        await hub.close()


@pytest.fixture
async def blocking_worker(worker_settings, tmp_path):
    """Exercise the real worker's job registry without provisioning a GPU."""
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    class Payload(BaseModel):
        pass

    class Demo(colab_worker.JobHandler):
        job_type = "demo"
        payload_model = Payload

        def run_sync(self, ctx, parsed_payload):
            loop.call_soon_threadsafe(started.set)
            finish.wait(5)
            return {}, "L4"

    app = colab_worker.create_worker_app(
        colab_worker.WorkerConfig(
            token=worker_settings.colab_worker_token.get_secret_value(),
            adc_path=tmp_path / "unused",
            work_root=tmp_path,
            model_dir=tmp_path,
            dataset_dir=tmp_path,
        ),
        handlers=[Demo()],
        usage_fn=lambda: {"active_sessions": int(started.is_set())},
        stop_all_fn=lambda _: {},
        stop_session_fn=lambda _: None,
    )
    state = app.state.worker_state
    try:
        yield httpx.ASGITransport(app=app), state, started, finish
    finally:
        finish.set()
        await asyncio.gather(*state.tasks.values(), return_exceptions=True)


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("phase", ["running", "settling", "sampled"])
async def test_cancelled_job_accounts_final_worker_usage_without_completion(
    worker_settings, store, blocking_worker, monkeypatch, phase, emergency
):
    worker, state, started, finish = blocking_worker
    loop = asyncio.get_running_loop()
    sampling, release = asyncio.Event(), threading.Event()
    done = AsyncMock()

    def usage():
        if not started.is_set():
            return {"compute_units": 8.5}
        loop.call_soon_threadsafe(sampling.set)
        release.wait(5)
        return {"compute_units": 6.5}

    monkeypatch.setattr(state, "_usage_fn", usage)
    async with httpx.AsyncClient(transport=worker) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict, on_complete=done)
        try:
            jid = (await hub.submit_job("demo", {}))["id"]
            await hub.scheduler_step()
            await asyncio.wait_for(started.wait(), 2)
            task = state.tasks[jid]
            if phase != "running":
                finish.set()
                await asyncio.wait_for(sampling.wait(), 2)
                await hub.scheduler_step()
                if phase == "sampled":
                    release.set()
                    await task
            if emergency:
                await hub.emergency_terminate_sessions()
            elif phase == "running":
                await hub.cancel_job(jid)
            else:
                with pytest.raises(Rejected, match="colab_job_not_cancellable"):
                    await hub.cancel_job(jid)
            finish.set()
            release.set()
            await task
            await hub.scheduler_step()
            job = (await hub.list_jobs())[0]
            if phase == "running":
                assert job["status"] == "cancelled" and job["result"] is None
                done.assert_not_awaited()
            else:
                assert job["status"] == "succeeded" and job["result"] == {}
                done.assert_awaited_once_with(job)
            assert job["cu_used"] == state.jobs[jid].cu_used == 2.0
            await hub.scheduler_step()
            assert (await hub._today_usage())["cu_used"] == 2.0
        finally:
            release.set()
            finish.set()
            await hub.close()


async def test_late_usage_is_bounded_private_and_idempotent_after_restart(worker_settings, store):
    report = {}

    async def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={"settled_job_cu": report})
        if request.url.path == "/v1/jobs":
            return httpx.Response(202)
        assert request.url.path.endswith("/cancel")
        return httpx.Response(200, json={"status": "cancelled"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        stopped = await hub.cancel_job(jid)
        await hub.close()

        hub = ColabComputeHub(worker_settings, store, None, http=http)
        for invalid in [True, -4, "1.5", 10**400, [3]]:
            report = {jid: invalid, "unrelated": 7, "0" * 32: 6}
            assert "settled_job_cu" not in (await hub.admin_overview())["worker"]
            await hub.scheduler_step()
        report = {f"{i:032x}": 1 for i in range(100)}
        report[jid] = 7
        await hub.admin_overview()
        await hub.scheduler_step()
        assert await hub.list_jobs() == [stopped]
        report = {jid: 1.5}
        for _ in range(2):
            await hub.admin_overview()
            await hub.scheduler_step()
            cached = await hub.admin_overview(force_refresh=False)
            assert cached["today"]["cu_used"] == cached["summary"]["total_cu_used"] == 1.5
            assert await hub.list_jobs() == [{**stopped, "cu_used": 1.5}]
        await hub.close()


@pytest.mark.parametrize(
    "timing", ["normal", "settled_at_deadline", "settling_at_deadline", "lost_usage_poll"]
)
@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
async def test_hub_waits_for_final_worker_usage_before_accounting_and_callback(
    worker_settings, store, blocking_worker, monkeypatch, outcome, timing
):
    worker, state, started, finish = blocking_worker
    handler = state._get_handler("demo")
    run = handler.run_sync
    loop = asyncio.get_running_loop()
    measuring, release = asyncio.Event(), threading.Event()
    callback = AsyncMock()
    now = 1_750_000_000.0

    def execute(ctx, payload):
        result = run(ctx, payload)
        if outcome == "failed":
            raise RuntimeError("synthetic job failure")
        return result

    def usage():
        if not finish.is_set():
            return {"compute_units": 8.5}
        loop.call_soon_threadsafe(measuring.set)
        release.wait(5)
        return {"compute_units": 6.5}

    monkeypatch.setattr(handler, "run_sync", execute)
    monkeypatch.setattr(state, "_usage_fn", usage)

    async def proxy(request):
        if timing == "lost_usage_poll" and now == 1_750_000_123.0:
            assert request.method == "GET"
            return httpx.Response(503)
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=callback, timeout_seconds=120)
        try:
            jid = (await hub.submit_job("demo", {}))["id"]
            await hub.scheduler_step()
            await asyncio.wait_for(started.wait(), 2)
            task = state.tasks[jid]
            if timing != "normal":
                now += 118
            finish.set()
            await asyncio.wait_for(measuring.wait(), 2)
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == "running"
            callback.assert_not_awaited()
            now += 5
            if timing in {"settling_at_deadline", "lost_usage_poll"}:
                await hub.scheduler_step()
                assert (await hub.list_jobs())[0]["status"] == "running"
                callback.assert_not_awaited()
                now += 5
            release.set()
            await task
            await hub.scheduler_step()
            await hub.scheduler_step()
            job = (await hub.list_jobs())[0]
            assert job["status"] == outcome
            assert job["cu_used"] == state.jobs[jid].cu_used == 2.0
            assert (await hub._today_usage())["cu_used"] == 2.0
            callback.assert_awaited_once_with(job)
        finally:
            release.set()
            await hub.close()


@pytest.mark.parametrize("lost_ack", [True, False])
@pytest.mark.parametrize(
    "reply", ["settling", "legacy", "invalid", "running", "offline", "evicted", "late_result"]
)
async def test_deadline_only_extends_for_a_confirmed_result(
    worker_settings, store, lost_ack, reply
):
    now = 1_750_000_000.0
    callback = AsyncMock()
    cancels = []

    async def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/jobs":
            return httpx.Response(502 if lost_ack else 202)
        if request.url.path.endswith("/cancel"):
            cancels.append(request.url.path)
            if reply == "late_result":
                return httpx.Response(
                    200, json={"job_id": jid, "status": "succeeded", "result": {"ok": True}}
                )
            return httpx.Response(200, json={"status": "cancelled"})
        assert request.url.path == f"/v1/jobs/{jid}"
        if now == 1_750_000_000.0 or reply == "late_result":
            return httpx.Response(503)
        if now > 1_750_000_121.0:
            if reply == "offline":
                return httpx.Response(503)
            if reply == "evicted":
                return httpx.Response(404, json={"detail": "job_not_found"})
        data = {"job_id": jid, "status": "succeeded", "result": {"ok": True}}
        if reply != "legacy":
            data["finished_at"] = None
        if reply == "invalid":
            data["result"] = []
        if reply == "running":
            data["status"] = "running"
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=callback, timeout_seconds=120)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        expected = "dispatching" if lost_ack else "running"
        assert (await hub.list_jobs())[0]["status"] == expected
        now += 121
        await hub.scheduler_step()
        if reply in {"settling", "offline", "evicted"}:
            callback.assert_not_awaited()
            assert not cancels
            assert (await hub.list_jobs())[0]["result"] is None
            await hub.close()
            hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
            hub.register_job_type("demo", validator=dict, on_complete=callback, timeout_seconds=120)
            # A stuck usage probe cannot hold the queue indefinitely.
            now += 60
            await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        if reply in {"settling", "legacy", "offline", "evicted", "late_result"}:
            assert job["status"] == "succeeded" and job["result"] == {"ok": True}
            assert cancels == ([f"/v1/jobs/{jid}/cancel"] if reply == "late_result" else [])
        else:
            assert job["status"] == "failed" and job["error_code"] == "job_timeout"
            assert cancels == [f"/v1/jobs/{jid}/cancel"]
        await hub.scheduler_step()
        callback.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.parametrize("action", ["offline", "cancel", "emergency"])
async def test_confirmed_result_has_bounded_wait_and_respects_local_stop(
    worker_settings, store, action
):
    now = 1_750_000_000.0
    done = AsyncMock()

    async def worker(request):
        if request.url.path in {"/v1/status", "/v1/sessions/terminate"}:
            return httpx.Response(200, json={})
        if request.url.path == "/v1/jobs":
            return httpx.Response(202)
        if request.url.path.endswith("/cancel"):
            assert action == "cancel"
        elif now > 1_750_000_010.0:
            raise httpx.ReadTimeout("usage unavailable")
        return httpx.Response(
            200,
            json={
                "job_id": jid,
                "status": "succeeded",
                "result": {"text": "private-result-marker"},
                "finished_at": None,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=done, timeout_seconds=1800)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        now += 10
        await hub.scheduler_step()
        raw = (await store.one("SELECT pending_outcome FROM colab_jobs WHERE id=?", (jid,)))[0]
        assert raw and b"private-result-marker" not in raw
        assert (await hub.list_jobs())[0]["result"] is None
        now += 59
        await hub.scheduler_step()
        done.assert_not_awaited()
        if action == "cancel":
            with pytest.raises(Rejected, match="colab_job_not_cancellable"):
                await hub.cancel_job(jid)
        elif action == "emergency":
            await hub.emergency_terminate_sessions()
        now += 1
        await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        assert (await store.one("SELECT pending_outcome FROM colab_jobs WHERE id=?", (jid,)))[
            0
        ] is None
        assert job["status"] == "succeeded" and job["result"]["text"] == "private-result-marker"
        done.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
async def test_worker_repeated_job_id_keeps_original_execution(
    worker_settings, blocking_worker, monkeypatch, outcome
):
    worker, state, started, finish = blocking_worker
    handler = state._get_handler("demo")
    run = handler.run_sync
    executions = 0

    def counted(ctx, payload):
        nonlocal executions
        executions += 1
        result = run(ctx, payload)
        if outcome == "failed":
            raise RuntimeError("simulated failure")
        return result

    monkeypatch.setattr(handler, "run_sync", counted)
    jid = "a" * 32
    body = {"job_id": jid, "job_type": "demo", "payload": {}}
    async with (
        httpx.AsyncClient(
            transport=worker,
            base_url=worker_settings.colab_worker_url,
            headers={"Authorization": "Bearer test-worker-token"},
        ) as client,
        asyncio.timeout(4),
    ):
        assert (await client.post("/v1/jobs", json=body)).status_code == 202
        await started.wait()
        original = state.jobs[jid]
        task = state.tasks[jid]
        duplicate = await client.post("/v1/jobs", json=body)
        assert duplicate.json() == {"job_id": jid, "status": "running"}
        assert state.tasks[jid] is task
        if outcome == "cancelled":
            assert (await client.post(f"/v1/jobs/{jid}/cancel")).status_code == 200
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        assert original.status == outcome
        duplicate = await client.post("/v1/jobs", json=body)
        assert duplicate.json() == {"job_id": jid, "status": outcome}
        assert state.jobs[jid] is original and jid not in state.tasks
        assert not hasattr(original, "dispatch_context")
        assert executions == 1


@pytest.mark.parametrize("emergency", [False, True])
async def test_immediate_stop_releases_task_before_its_coroutine_starts(blocking_worker, emergency):
    _, state, started, _ = blocking_worker
    jid = "a" * 32
    request = colab_worker.WorkerJobSubmit(job_id=jid, job_type="demo", payload={})
    await state.submit_job(request)
    task = state.tasks[jid]
    if emergency:
        assert (await state.terminate_all_sessions())["cancelled_job_ids"] == [jid]
    else:
        await state.cancel_job(jid)
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and not started.is_set()
    assert jid not in state.tasks and state.running_job_id is None
    assert (await state.submit_job(request))["status"] == "cancelled"
    assert (await state.terminate_all_sessions())["cancelled_job_ids"] == []


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("already_dequeued", [False, True])
async def test_stop_before_handler_enters_thread_does_not_leave_worker_draining(
    blocking_worker, monkeypatch, emergency, already_dequeued
):
    _, state, started, finish = blocking_worker
    loop = asyncio.get_running_loop()
    pending, release = asyncio.Event(), threading.Event()
    to_thread = asyncio.to_thread
    jid = "a" * 32

    async def dispatch(fn, *args, **kwargs):
        if fn.__name__ != "_run_sync_tracked" or pending.is_set():
            return await to_thread(fn, *args, **kwargs)

        # Hold the only slot, or let the executor dequeue the work but pause
        # before the worker function enters. Only the first future can be cancelled.
        def wait_for_stop():
            loop.call_soon_threadsafe(pending.set)
            release.wait(4)
            if already_dequeued:
                return fn(*args, **kwargs)

        if already_dequeued:
            return await loop.run_in_executor(pool, wait_for_stop)
        pool.submit(wait_for_stop)
        return await loop.run_in_executor(pool, fn, *args)

    monkeypatch.setattr(asyncio, "to_thread", dispatch)
    request = colab_worker.WorkerJobSubmit(job_id=jid, job_type="demo", payload={})
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            async with asyncio.timeout(3):
                await state.submit_job(request)
                await pending.wait()
                task = state.tasks[jid]
                if emergency:
                    await state.terminate_all_sessions()
                else:
                    await state.cancel_job(jid)
                await task
        finally:
            finish.set()
            release.set()
    await asyncio.sleep(0)  # Observe callbacks posted from the executor before it exited.
    assert state.jobs[jid].status == "cancelled"
    assert not started.is_set()
    assert not state.worker_draining and state.running_job_id is None
    await state.submit_job(request.model_copy(update={"job_id": "b" * 32}))
    await asyncio.gather(*state.tasks.values())
    assert started.is_set()


@pytest.mark.parametrize(
    "arrival",
    ["backoff", "restart", "prepare", "finished", "cancel", "emergency", "emergency_restart"],
)
async def test_late_post_overtaken_by_two_missing_probes_runs_once(
    worker_settings, store, blocking_worker, arrival
):
    worker, state, started, finish = blocking_worker
    now = 1_750_000_000.0
    completed = AsyncMock()
    posts = []
    emergency = arrival in {"emergency", "emergency_restart"}

    async def accept_late_post():
        response = await worker.handle_async_request(posts[0])
        assert response.status_code == 202
        await response.aclose()
        await started.wait()

    async def prepare(job):
        if arrival == "prepare" and posts:
            await accept_late_post()
        return {}

    async def proxy(request):
        if request.url.path == "/v1/jobs":
            posts.append(request)
            if len(posts) == 1:
                raise httpx.ReadTimeout("submission still in transit")
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http, asyncio.timeout(4):
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, pre_dispatch=prepare, on_complete=completed)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        assert (await hub.list_jobs())[0]["status"] == "dispatching"
        now += 6
        await hub.scheduler_step()
        assert (await hub.list_jobs())[0]["status"] == "queued"
        if arrival in {"restart", "emergency_restart"}:
            await hub.close()
            hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
            hub.register_job_type("demo", validator=dict, on_complete=completed)
        if arrival != "prepare":
            await accept_late_post()
        if arrival == "finished":
            finish.set()
            await asyncio.gather(*state.tasks.values())
        if arrival == "cancel":
            await hub.cancel_job(jid)
            assert state.jobs[jid].cancel_event.is_set()
        if emergency:
            assert (await hub.emergency_terminate_sessions())["cancelled_jobs"] == 1
            assert state.jobs[jid].cancel_event.is_set()
            finish.set()
            await asyncio.gather(*state.tasks.values(), return_exceptions=True)
            # A worker restart loses its in-memory cancellation before the next probe.
            state.jobs.clear()
            assert jid not in hub._dispatch_backoff_attempts
            assert jid not in hub._dispatch_backoff_until
        now += 11
        await hub.scheduler_step()
        finish.set()
        await asyncio.gather(*state.tasks.values(), return_exceptions=True)
        now += 21
        await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        assert len(posts) == 1
        if arrival == "cancel" or emergency:
            assert job["status"] == "cancelled"
            assert job["error_code"] == ("emergency_terminated" if emergency else "cancelled")
            completed.assert_not_awaited()
        else:
            assert job["status"] == "succeeded"
            completed.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.parametrize("reply", ["legacy", "invalid_ids", "matched", "html", "redirect", "array"])
async def test_emergency_matches_only_retry_ids_and_preserves_unsubmitted_jobs(
    worker_settings, store, reply
):
    def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/jobs":
            return httpx.Response(409)
        assert request.url.path == "/v1/sessions/terminate"
        if reply == "html":
            return httpx.Response(200, text="login page")
        if reply == "redirect":
            return httpx.Response(302, json={"cancelled_job_ids": [retry]})
        if reply == "array":
            return httpx.Response(200, json=[retry])
        data = {"cancelled_jobs": 1, "terminated_sessions": 1}
        if reply == "invalid_ids":
            data["cancelled_job_ids"] = retry  # A string is not a list of confirmations.
        if reply == "matched":
            data["cancelled_job_ids"] = [None, {}, queued, "x", "b" * 32, retry, retry]
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict)
        retry = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        queued = (await hub.submit_job("demo", {}))["id"]
        if reply in {"html", "redirect", "array"}:
            with pytest.raises(Rejected, match="colab_worker_unavailable"):
                await hub.emergency_terminate_sessions()
        else:
            await hub.emergency_terminate_sessions()
        jobs = {job["id"]: job["status"] for job in await hub.list_jobs()}
        assert jobs == {queued: "queued", retry: "cancelled" if reply == "matched" else "queued"}
        await hub.close()


async def test_busy_worker_retries_an_unseen_id_after_other_job_finishes(
    worker_settings, store, blocking_worker
):
    worker, state, started, finish = blocking_worker
    now = 1_750_000_000.0
    completed = AsyncMock()
    other = "a" * 32
    async with (
        httpx.AsyncClient(transport=worker, base_url=worker_settings.colab_worker_url) as http,
        asyncio.timeout(4),
    ):
        response = await http.post(
            "/v1/jobs",
            headers={"Authorization": "Bearer test-worker-token"},
            json={"job_id": other, "job_type": "demo", "payload": {}},
        )
        assert response.status_code == 202
        await started.wait()
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        assert (await hub.list_jobs())[0]["status"] == "queued"
        assert jid not in state.jobs
        finish.set()
        await asyncio.gather(*state.tasks.values())
        now += 6
        await hub.scheduler_step()
        await asyncio.gather(*state.tasks.values())
        await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        assert job["status"] == state.jobs[jid].status == state.jobs[other].status == "succeeded"
        completed.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.sqlite_durable
@pytest.mark.parametrize("emergency", [True, False])
@pytest.mark.parametrize("lose_cancel", [True, False])
@pytest.mark.parametrize("wrong_ack", [False, True])
async def test_late_worker_acceptance_after_stop_and_lost_ack(
    worker_settings, store, blocking_worker, emergency, lose_cancel, wrong_ack
):
    worker, state, started, _ = blocking_worker
    entered, release = asyncio.Event(), asyncio.Event()
    cancels = []

    async def proxy(request):
        path = request.url.path
        if path == "/v1/jobs":
            entered.set()
            await release.wait()  # The stop reaches the worker before the in-flight submission.
            response = await worker.handle_async_request(request)
            assert response.status_code == 202
            await response.aclose()
            await started.wait()
            if wrong_ack:
                return httpx.Response(202, json={"job_id": "a" * 32, "status": "running"})
            if emergency:
                return httpx.Response(502)
            raise httpx.ReadTimeout("lost POST acknowledgement")
        if request.method == "GET" and path.startswith("/v1/jobs/"):
            assert path == f"/v1/jobs/{jid}"
            raise httpx.ReadTimeout("lost reconciliation probe")
        if path.endswith("/cancel") and state.running_job_id:
            cancels.append(path)
            if lose_cancel and len(cancels) == 1:
                return httpx.Response(503)
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict)
        jid = (await hub.submit_job("demo", {}))["id"]
        restored = None
        try:
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                tasks.create_task(hub.scheduler_step())
                await entered.wait()
                if emergency:
                    assert (await hub.emergency_terminate_sessions())["cancelled_jobs"] == 1
                else:
                    await hub.cancel_job(jid)
                release.set()
            assert cancels == [f"/v1/jobs/{jid}/cancel"]
            assert (await hub.list_jobs())[0]["status"] == "cancelled"
            if lose_cancel:
                assert state.jobs[jid].status == "running"
                await hub.close()
                await store.close()
                restored = Store(worker_settings)
                await restored.open()
                hub = ColabComputeHub(worker_settings, restored, None, http=http)
                await hub.initialize()
                await hub._poll_worker_status()  # An admin refresh won the race at startup.
                await hub.scheduler_step()
            assert state.jobs[jid].status == "cancelled"
            assert state.jobs[jid].cancel_event.is_set()
            await hub._poll_worker_status()
            await hub.scheduler_step()
            assert cancels == [f"/v1/jobs/{jid}/cancel"] * (2 if lose_cancel else 1)
        finally:
            await hub.close()
            if restored is not None:
                await restored.close()


@pytest.mark.sqlite_durable
@pytest.mark.parametrize("stop", [None, "cancel", "emergency", "timeout"])
@pytest.mark.parametrize("first_probe", [200, 404, 503])
async def test_lost_gateway_ack_survives_restart_without_replaying_accepted_job(
    worker_settings, store, blocking_worker, stop, first_probe
):
    worker, state, started, finish = blocking_worker
    completed = AsyncMock()
    posts = 0
    probes = 0
    now = 1_750_000_000.0

    async def proxy(request):
        nonlocal posts, probes
        path = request.url.path
        if path == "/v1/jobs":
            posts += 1
            response = await worker.handle_async_request(request)
            assert response.status_code == 202
            await response.aclose()
            await started.wait()
            return httpx.Response(502)  # The worker started, but the proxy lost its 202.
        if request.method == "GET" and path.startswith("/v1/jobs/"):
            probes += 1
            if probes == 1 and first_probe != 200:
                # A probe can overtake a late POST or encounter the same gateway outage.
                return httpx.Response(first_probe, json={"detail": "job_not_found"})
            if probes == 2 and first_probe == 503:
                # The first probe after restart must also allow for a late submission.
                return httpx.Response(404, json={"detail": "job_not_found"})
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http, asyncio.timeout(4):
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        assert (await hub.list_jobs())[0]["status"] == (
            "running" if first_probe == 200 else "dispatching"
        )
        assert state.jobs[jid].status == "running"
        await hub.close()
        await store.close()
        restored = Store(worker_settings)
        await restored.open()
        hub = ColabComputeHub(worker_settings, restored, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        try:
            if stop == "emergency":
                assert (await hub.emergency_terminate_sessions())["cancelled_jobs"] == 1
            elif stop == "cancel":
                await hub.cancel_job(jid)
            elif stop == "timeout":
                now += hub.config.job_timeout_seconds + 1
                await hub.scheduler_step()
            if stop:
                assert state.jobs[jid].cancel_event.is_set()
            finish.set()
            await asyncio.gather(*state.tasks.values(), return_exceptions=True)
            now += 10
            await hub.scheduler_step()
            now += 60
            await hub.scheduler_step()
            job = (await hub.list_jobs())[0]
            assert state.jobs[jid].status == ("cancelled" if stop else "succeeded")
            assert posts == 1
            if stop == "timeout":
                assert job["status"] == "failed" and job["error_code"] == "job_timeout"
                completed.assert_awaited_once_with(job)
            elif stop:
                assert job["status"] == "cancelled"
                completed.assert_not_awaited()
            else:
                assert job["status"] == "succeeded"
                completed.assert_awaited_once_with(job)
        finally:
            await hub.close()
            await restored.close()


@pytest.mark.parametrize("outcome", ["succeeded", "lost", "cancel", "timeout"])
async def test_running_job_survives_unconfirmed_gateway_replies(
    worker_settings, store, blocking_worker, outcome
):
    worker, state, started, finish = blocking_worker
    completed = AsyncMock()
    now = 1_750_000_000.0
    faults = [
        httpx.Response(503, json={"detail": "job_not_found"}),
        httpx.Response(404, text="gateway route unavailable"),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(404, json={"detail": "job_not_found", "job_id": "b" * 32}),
        httpx.Response(200, text="gateway login"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"job_id": "b" * 32, "status": "succeeded"}),
        httpx.Response(200, json={"status": "succeeded", "result": []}),
        httpx.Response(200, json={"status": "succeeded", "assigned_gpu": {}}),
        httpx.Response(200, json={"status": "failed", "cu_used": "unknown"}),
    ]
    replies = iter(faults)
    posts = 0

    async def proxy(request):
        nonlocal posts
        if request.url.path == "/v1/jobs":
            posts += 1
        if request.method == "GET" and request.url.path == f"/v1/jobs/{jid}":
            if (fault := next(replies, None)) is not None:
                return fault
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http, asyncio.timeout(4):
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        await started.wait()
        running = (await hub.list_jobs())[0]
        assert running["status"] == "running"
        for _ in faults:
            now += 5
            await hub.scheduler_step()
            assert await hub.list_jobs() == [running]
            assert state.jobs[jid].status == "running"
            completed.assert_not_awaited()

        if outcome == "cancel":
            await hub.cancel_job(jid)
        elif outcome == "timeout":
            now += hub.config.job_timeout_seconds
        else:
            finish.set()
            await asyncio.gather(*state.tasks.values())
            if outcome == "lost":
                state.jobs.clear()  # Simulate a restarted worker returning its own 404.
        await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        assert posts == 1
        if outcome in {"cancel", "timeout"}:
            assert state.jobs[jid].cancel_event.is_set()
        if outcome == "cancel":
            assert job["status"] == "cancelled"
            completed.assert_not_awaited()
        else:
            assert job["status"] == ("succeeded" if outcome == "succeeded" else "failed")
            errors = {"lost": "worker_job_lost", "timeout": "job_timeout"}
            assert job["error_code"] == errors.get(outcome)
            completed.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.parametrize("reached_worker", [True, False])
@pytest.mark.parametrize(
    "first_response",
    [
        pytest.param(httpx.Response(200, text="gateway login"), id="login"),
        pytest.param(httpx.Response(200), id="empty-200"),
        pytest.param(
            httpx.Response(202, json={"job_id": "b" * 32, "status": "running"}), id="other"
        ),
        pytest.param(httpx.Response(202, json={"accepted": False}), id="not-accepted"),
        pytest.param(httpx.Response(202, json=[]), id="array"),
    ],
)
async def test_invalid_submit_ack_requires_worker_confirmation_before_retry(
    worker_settings, store, blocking_worker, first_response, reached_worker
):
    worker, state, started, finish = blocking_worker
    now = 1_750_000_000.0
    posts = probes = 0
    completed = AsyncMock()

    async def proxy(request):
        nonlocal posts, probes
        if request.url.path == "/v1/jobs":
            posts += 1
            if posts == 1:
                if reached_worker:
                    response = await worker.handle_async_request(request)
                    assert response.status_code == 202
                    await response.aclose()
                return first_response
        elif request.url.path.startswith("/v1/jobs/"):
            assert request.url.path == f"/v1/jobs/{jid}"
            probes += 1
        return await worker.handle_async_request(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http, asyncio.timeout(4):
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        assert posts == probes == 1
        if not reached_worker:
            assert (await hub.list_jobs())[0]["status"] == "dispatching"
            now += 30
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == "queued"
            assert posts == 1
            now += 30
            await hub.scheduler_step()
        assert (await hub.list_jobs())[0]["status"] == "running"
        assert posts == (1 if reached_worker else 2)
        await started.wait()
        finish.set()
        await asyncio.gather(*state.tasks.values())
        await hub.scheduler_step()
        job = (await hub.list_jobs())[0]
        assert job["status"] == state.jobs[jid].status == "succeeded"
        completed.assert_awaited_once_with(job)
        await hub.close()


@pytest.mark.parametrize("response_code", [None, 408, 499, 500, 503, 504])
async def test_gateway_failure_retries_only_after_worker_confirms_absence(
    worker_settings, store, response_code
):
    now = 1_750_000_000.0
    posts = 0
    probes = iter(
        [
            httpx.Response(503),
            httpx.Response(404, text="gateway route unavailable"),
            httpx.Response(200, text="gateway login"),
            httpx.Response(200, json={"job_id": "a" * 32, "status": "succeeded"}),
            httpx.Response(404, json={"detail": "job_not_found"}),
            httpx.Response(404, json={"detail": "job_not_found"}),  # Recheck after backoff.
        ]
    )

    def proxy(request):
        nonlocal posts
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/jobs":
            posts += 1
            if posts == 1 and response_code is None:
                raise httpx.ReadTimeout("no proxy response")
            return httpx.Response(response_code if posts == 1 else 202)
        assert request.method == "GET" and request.url.path == f"/v1/jobs/{jid}"
        return next(probes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(proxy)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict)
        jid = (await hub.submit_job("demo", {}))["id"]
        for expected in ["dispatching"] * 4 + ["queued", "running"]:
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == expected
            assert posts == (2 if expected == "running" else 1)
            now += 121
        assert next(probes, None) is None
        await hub.close()


async def test_stop_retry_matches_only_a_locally_cancelled_job(worker_settings, store):
    running = None
    cancels = []

    def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={"running_job_id": running, "active_sessions": 1})
        cancels.append(request.url.path)
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict)
        jid = (await hub.submit_job("demo", {}))["id"]
        await hub.cancel_job(jid)
        for reported_id in ("a" * 32, "../sessions/terminate", {"id": jid}, jid):
            running = reported_id
            await hub._poll_worker_status()
            await hub.scheduler_step()
            await hub.scheduler_step()
        assert cancels == [f"/v1/jobs/{jid}/cancel"]
        await hub._poll_worker_status()
        await hub.scheduler_step()
        assert cancels == [f"/v1/jobs/{jid}/cancel"] * 2
        await hub.close()


@pytest.mark.parametrize("invalid_queued", [True, False])
async def test_job_finishes_and_notifies_only_once(worker_settings, store, invalid_queued):
    completed = AsyncMock()

    def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={})
        assert not invalid_queued
        if request.method == "POST":
            return httpx.Response(202, json={"accepted": True})
        return httpx.Response(200, json={"status": "succeeded", "cu_used": 1.5})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict, on_complete=completed)
        job_id = (await hub.submit_job("demo", {}))["id"]
        if invalid_queued:
            # Simulate a restart after the module providing this job type was removed.
            hub._job_types.clear()
        else:
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == "running"
        await hub.scheduler_step()
        finished = (await hub.list_jobs())[0]
        assert finished["status"] == ("failed" if invalid_queued else "succeeded")
        assert finished["error_code"] == ("colab_invalid_job" if invalid_queued else None)
        completed.assert_awaited_once_with(finished)
        with pytest.raises(Rejected, match="colab_job_not_cancellable"):
            await hub.cancel_job(job_id)
        notifications = []
        await hub._finalize_and_collect(
            job_id,
            status="succeeded" if invalid_queued else "failed",
            finished_to_notify=notifications,
        )
        assert not notifications
        assert await hub.list_jobs() == [finished]
        await hub.close()


@pytest.mark.parametrize("response_code", [200, 503])
async def test_emergency_response_does_not_cancel_a_new_job(worker_settings, store, response_code):
    entered, release = asyncio.Event(), asyncio.Event()
    submissions = []

    async def worker(request):
        if request.url.path == "/v1/sessions/terminate":
            entered.set()
            await release.wait()
            return httpx.Response(response_code, json={})
        if request.url.path == "/v1/jobs":
            submissions.append(request.url.path)
            return httpx.Response(202)
        assert request.url.path == "/v1/status"
        return httpx.Response(200, json={"active_sessions": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict)
        async with asyncio.timeout(3):
            termination = asyncio.create_task(hub.emergency_terminate_sessions())
            try:
                await entered.wait()
                queued = await hub.submit_job("demo", {})
                await hub.scheduler_step()
            finally:
                release.set()
                if response_code == 503:
                    with pytest.raises(Rejected, match="colab_worker_unavailable"):
                        await termination
                else:
                    await termination
        assert await hub.list_jobs() == [queued]
        assert not submissions
        await hub.scheduler_step()
        assert len(submissions) == 1
        assert (await hub.list_jobs())[0]["status"] == "running"
        await hub.close()


@pytest.mark.parametrize("response_code", [200, 503])
@pytest.mark.parametrize(
    "phase", ["scheduler_cancel", "prepare_failure", "rejected", "lost", "done"]
)
async def test_emergency_in_progress_orders_scheduler_writes(
    worker_settings, store, phase, response_code
):
    entered, resume, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stopping, release_stop = asyncio.Event(), asyncio.Event()
    completed = AsyncMock()
    submissions = []

    async def pause():
        entered.set()
        try:
            await resume.wait()
        finally:
            resumed.set()

    async def prepare(job):
        if phase == "prepare_failure":
            await pause()
            raise Rejected("pre_dispatch_rejected")
        if phase == "scheduler_cancel" and not entered.is_set():
            await pause()
        return {}

    async def worker(request):
        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(200, json={})
        if path == "/v1/sessions/terminate":
            stopping.set()
            await release_stop.wait()
            return httpx.Response(response_code, json={})
        if path == "/v1/jobs":
            submissions.append(path)
            if phase == "rejected":
                await pause()
                return httpx.Response(400, json={"detail": "colab_invalid_job"})
            return httpx.Response(202)
        assert request.method == "GET" and path.startswith("/v1/jobs/")
        await pause()
        if phase == "lost":
            return httpx.Response(404, json={"detail": "job_not_found"})
        return httpx.Response(200, json={"status": "succeeded", "cu_used": 1.5})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http)
        hub.register_job_type("demo", validator=dict, pre_dispatch=prepare, on_complete=completed)
        job_id = (await hub.submit_job("demo", {}))["id"]
        if phase in {"lost", "done"}:
            await hub.scheduler_step()

        async def terminate():
            if response_code == 503:
                with pytest.raises(Rejected, match="colab_worker_unavailable"):
                    await hub.emergency_terminate_sessions()
            else:
                assert (await hub.emergency_terminate_sessions())["cancelled_jobs"] == 1

        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            scheduler = tasks.create_task(hub.scheduler_step())
            await entered.wait()
            tasks.create_task(terminate())
            await stopping.wait()
            if phase == "scheduler_cancel":
                scheduler.cancel()
            else:
                resume.set()
            # The scheduler receives its result before the worker finishes tearing down.
            await resumed.wait()
            release_stop.set()

        assert scheduler.cancelled() == (phase == "scheduler_cancel")
        result = (await hub.list_jobs())[0]
        assert job_id not in hub._in_flight_dispatch_ids
        if response_code == 200:
            assert result["status"] == "cancelled"
            assert result["error_code"] == "emergency_terminated"
            completed.assert_not_awaited()
            await hub.scheduler_step()
            assert await hub.list_jobs() == [result]
            if phase == "scheduler_cancel":
                assert not submissions
        elif phase == "scheduler_cancel":
            assert result["status"] == "queued"
            await hub.scheduler_step()
            assert (await hub.list_jobs())[0]["status"] == "running"
            assert len(submissions) == 1
        else:
            assert result["status"] == ("succeeded" if phase == "done" else "failed")
            completed.assert_awaited_once_with(result)
        await hub.close()


async def test_dispatch_non_retryable_4xx_fails_fast_and_retryable_loop_times_out(
    worker_settings, store
):
    now = 1_750_000_000.0
    posts: list[str] = []

    async def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(200, json={"reachable": True})
        if request.url.path == "/v1/jobs":
            jid = json.loads(request.content)["job_id"]
            posts.append(jid)
            if jid == j1:
                return httpx.Response(422, json={"detail": "bad_schema"})
            if jid == j2:
                return httpx.Response(503)
            return httpx.Response(202, json={"job_id": jid, "accepted": True, "status": "running"})
        return httpx.Response(404, json={"detail": "job_not_found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, timeout_seconds=120)
        j1 = (await hub.submit_job("demo", {}))["id"]
        j2 = (await hub.submit_job("demo", {}))["id"]
        j3 = (await hub.submit_job("demo", {}))["id"]

        # j1 fails fast on HTTP 422 without looping.
        await hub.scheduler_step()
        by_id = {j["id"]: j for j in await hub.list_jobs()}
        assert by_id[j1]["status"] == "failed"
        assert by_id[j1]["error_code"] == "worker_http_422"

        # j2 repeatedly gets 503 + 404; retries must stop once 120s from first dispatch elapses.
        for _ in range(10):
            await hub.scheduler_step()
            by_id = {j["id"]: j for j in await hub.list_jobs()}
            if by_id[j2]["status"] == "failed":
                break
            now += 35.0
        assert by_id[j2]["status"] == "failed"
        assert by_id[j2]["error_code"] == "job_timeout"

        # j3 is now unblocked and dispatches cleanly.
        await hub.scheduler_step()
        by_id = {j["id"]: j for j in await hub.list_jobs()}
        assert by_id[j3]["status"] == "running"
        assert posts.count(j1) == 1
        await hub.close()


async def test_delayed_cu_reconciles_while_next_job_runs_and_orphan_arms_on_admin_poll(
    worker_settings, store
):
    now = 1_750_000_000.0
    settled_map: dict[str, float] = {}
    untracked = 0

    async def worker(request):
        if request.url.path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "reachable": True,
                    "active_sessions": untracked,
                    "untracked_active_sessions": untracked,
                    "settled_job_cu": dict(settled_map),
                },
            )
        if request.url.path == "/v1/jobs":
            jid = json.loads(request.content)["job_id"]
            return httpx.Response(202, json={"job_id": jid, "accepted": True, "status": "running"})
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"cancelled": True})
        return httpx.Response(200, json={"status": "running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(worker)) as http:
        hub = ColabComputeHub(worker_settings, store, None, http=http, clock=lambda: now)
        hub.register_job_type("demo", validator=dict, timeout_seconds=120)
        j1 = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()
        await hub.cancel_job(j1)

        # Start j2 immediately so orphan check is skipped while j2 runs.
        j2 = (await hub.submit_job("demo", {}))["id"]
        await hub.scheduler_step()

        # Worker reports j1's settled CU during an admin poll, then restarts (empty map).
        settled_map[j1] = 1.75
        await hub.admin_overview(force_refresh=True)
        settled_map.clear()
        await hub.admin_overview(force_refresh=True)

        # Next scheduler_step reconciles j1's CU even though j2 is active!
        await hub.scheduler_step()
        by_id = {j["id"]: j for j in await hub.list_jobs()}
        assert by_id[j1]["cu_used"] == pytest.approx(1.75)

        # Cancel j2 and verify fresh admin poll with untracked session arms _orphan_seen_since.
        await hub.cancel_job(j2)
        await hub.scheduler_step()  # clears _refresh_after_stop once reachable & idle
        untracked = 1
        now += 10
        await hub.admin_overview(force_refresh=True)
        await hub.scheduler_step()
        assert hub._orphan_seen_since == now
        await hub.close()
