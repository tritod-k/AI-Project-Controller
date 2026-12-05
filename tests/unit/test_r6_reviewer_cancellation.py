"""Exercise the native Reviewer process executor without provider dispatch."""

import asyncio
import sys

import pytest

from aipc.review.llm.errors import LLMReviewError
from aipc.review.subscription_reviewer_gate import _run_sanitized_subprocess_exec


@pytest.mark.parametrize("boundary", ["inner", "outer", "cancel"])
def test_launched_reviewer_is_reaped(tmp_path, monkeypatch, boundary):
    async def exercise():
        spawn = asyncio.create_subprocess_exec
        processes = []
        launched = asyncio.Event()

        async def record(*args, **kwargs):
            process = await spawn(*args, **kwargs)
            processes.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
        call = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                tmp_path,
                {},
                None,
                0.05 if boundary == "inner" else 5,
                on_launch=launched.set,
            )
        )
        try:
            await asyncio.wait_for(launched.wait(), timeout=3)
            if boundary == "inner":
                with pytest.raises(LLMReviewError, match="timeout"):
                    await call
            elif boundary == "outer":
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(call, timeout=0.05)
            else:
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            return [process.returncode for process in processes]
        finally:
            for process in processes:
                if process.returncode is None:
                    process.kill()
                    await process.communicate()

    returncodes = asyncio.run(exercise())
    assert len(returncodes) == 1 and returncodes[0] is not None


@pytest.mark.parametrize("outcome", ["spawn-failed", "exited", "active", "kill-failed"])
def test_cancellation_during_spawn_preserves_launch_truth(tmp_path, monkeypatch, outcome):
    async def exercise():
        started, finish = asyncio.Event(), asyncio.Event()
        events = []

        class Child:
            returncode = 0 if outcome == "exited" else None

            def kill(self):
                if outcome == "kill-failed":
                    raise OSError("kill failed")
                events.append("kill")

            async def communicate(self):
                events.append("reap")

        async def spawn(*args, **kwargs):
            started.set()
            await finish.wait()
            if outcome == "spawn-failed":
                raise OSError("spawn failed")
            return Child()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        task = asyncio.create_task(
            _run_sanitized_subprocess_exec(
                ["local-test"], tmp_path, {}, None, 5, on_launch=lambda: events.append("launch")
            )
        )
        await started.wait()
        task.cancel()
        finish.set()
        if outcome == "kill-failed":
            with pytest.raises(LLMReviewError, match="cleanup_unconfirmed"):
                await task
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        return events

    assert (
        asyncio.run(exercise())
        == {
            "spawn-failed": [],
            "exited": ["launch", "reap"],
            "active": ["launch", "kill", "reap"],
            "kill-failed": ["launch"],
        }[outcome]
    )
