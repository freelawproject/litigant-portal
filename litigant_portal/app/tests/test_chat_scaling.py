import asyncio
import socket
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from litigant_portal.workers import runtime, scaling
from litigant_portal.workers.scaling import WorkerPool


def configured_pool(*args: str) -> WorkerPool:
    with patch.object(WorkerPool, "run", autospec=True) as run:
        call_command("chat_worker", *args, skip_checks=True)
    assert run.await_args is not None
    return run.await_args.args[0]


def test_worker_limits(monkeypatch):
    for name in ("MAX_THREADS", "MAX_PROCESSES", "IDLE_SECONDS"):
        monkeypatch.delenv(f"CHAT_WORKER_{name}", raising=False)
    pool = configured_pool()
    assert (pool.concurrency, pool.max_processes, pool.idle_seconds) == (
        24,
        2,
        30,
    )

    monkeypatch.setenv("CHAT_WORKER_MAX_THREADS", "5")
    monkeypatch.setenv("CHAT_WORKER_MAX_PROCESSES", "3")
    monkeypatch.setenv("CHAT_WORKER_IDLE_SECONDS", "15")
    pool = configured_pool("--max-processes", "1")
    assert (pool.concurrency, pool.max_processes, pool.idle_seconds) == (
        5,
        1,
        15,
    )
    monkeypatch.setenv("CHAT_WORKER_MAX_THREADS", "0")
    with pytest.raises(CommandError, match="--concurrency"):
        configured_pool()


def test_child_inherits_thread_limit_and_cannot_start_children(monkeypatch):
    monkeypatch.setenv("CHAT_WORKER_MAX_PROCESSES", "3")
    pool = configured_pool("--concurrency", "4")

    # Capture the actual launch arguments without starting a second Django
    # process against the developer's database.
    with (
        patch("asyncio.create_subprocess_exec", side_effect=OSError) as spawn,
        pytest.raises(OSError),
    ):
        asyncio.run(pool._start(asyncio.TaskGroup()))
    assert spawn.await_args is not None
    args = spawn.await_args.args
    child = configured_pool(*args[args.index("chat_worker") + 1 :])
    assert child.parent_fd == spawn.await_args.kwargs["pass_fds"][0]
    assert child.concurrency == 4
    assert child.max_processes == 1


def test_freeing_a_slot_during_the_queue_check_prevents_scale_up():
    async def exercise():
        pool = WorkerPool(
            concurrency=1, max_processes=2, idle_seconds=30, parent_fd=None
        )
        checking = asyncio.Event()
        finished = asyncio.Event()

        async def waiting():
            checking.set()
            await finished.wait()
            return True

        with (
            patch.object(scaling, "_has_waiting_chat", waiting),
            patch.object(pool, "_start") as start,
        ):
            async with asyncio.TaskGroup() as tasks:
                scale = tasks.create_task(pool._scale())
                await pool._track_job(checking.wait, Mock(), Mock())
                finished.set()
                await asyncio.sleep(0)
                scale.cancel()
            start.assert_not_awaited()

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_idle_child_drains_and_returns_its_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "SOCKET_DIR", tmp_path)

    async def exercise():
        local, remote = socket.socketpair()
        parent = WorkerPool(1, 2, 1, None)
        child = WorkerPool(1, 1, 1, remote.detach())
        process = Mock(wait=AsyncMock(return_value=0))
        finished = asyncio.Event()

        async def consume(**options):
            (track_job,) = options["worker_middleware"]
            await track_job(finished.wait, Mock(), Mock())
            await asyncio.Future()  # Wait for the parent to stop the queue.

        # Run both ends of the control socket on this loop without
        # replacing the test runner's signal handlers.
        loop = asyncio.get_running_loop()
        with (
            patch.object(loop, "add_signal_handler"),
            patch.object(loop, "remove_signal_handler"),
            patch.object(scaling.app, "run_worker_async", consume),
        ):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(parent._watch(process, local))
                tasks.create_task(
                    child._supervise(runtime.ChatRuntime(Mock()))
                )
                while not parent._child_full.get(process):
                    parent._changed.clear()
                    await parent._changed.wait()
                finished.set()
        process.wait.assert_awaited_once()
        assert not parent._child_full

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_only_the_original_thread_stays_warm_after_a_burst():
    async def burst():
        worker = runtime.ChatRuntime(Mock())
        threads = []
        started = asyncio.Event()
        release = threading.Event()

        def record_thread():
            threads.append(threading.current_thread())

        def block_first_turn():
            record_thread()
            worker.loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)

        async with worker.serve(recover=False):
            first = asyncio.create_task(worker.run_in_thread(block_first_turn))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await worker.run_in_thread(record_thread)
                warm, extra = threads
                extra.join(timeout=2)
                assert not extra.is_alive()
            finally:
                release.set()
                await first
            await worker.run_in_thread(record_thread)
            assert threads[-1] is warm
        warm.join(timeout=2)
        assert not warm.is_alive()

    # Keep the Unix socket path short on macOS.
    with (
        TemporaryDirectory(dir="/tmp") as directory,
        patch.object(runtime, "SOCKET_DIR", Path(directory)),
    ):
        asyncio.run(burst())
