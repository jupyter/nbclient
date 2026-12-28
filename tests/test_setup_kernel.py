"""Startup failures in the synchronous ``NotebookClient.setup_kernel``."""

from __future__ import annotations

import asyncio
import copy
import os
import signal
import sys
import threading
from typing import Any

import nbformat
import pytest
from jupyter_client.asynchronous.client import AsyncKernelClient
from jupyter_client.blocking.client import BlockingKernelClient
from jupyter_client.manager import AsyncKernelManager, KernelManager
from jupyter_client.provisioning import LocalProvisioner
from nbconvert.preprocessors import ExecutePreprocessor

from nbclient import NotebookClient
from nbclient.util import ensure_async, run_sync


async def _is_alive(km: Any) -> bool:
    return await ensure_async(km.is_alive())


async def _stop(km: Any) -> None:
    await ensure_async(km.shutdown_kernel(now=True))


is_alive = run_sync(_is_alive)
stop = run_sync(_stop)


@pytest.fixture
def started_managers(monkeypatch):
    """Collect kernel managers and stop whatever a failing test leaves behind."""
    managers: list[Any] = []
    yield managers
    monkeypatch.undo()
    for km in managers:
        if km.has_kernel and is_alive(km):
            stop(km)


def failing_hook(client: NotebookClient, error: BaseException, managers: list[Any]):
    def hook(**kwargs):
        managers.append(client.km)
        raise error

    return hook


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_failed_start_stops_owned_kernel(error_type, started_managers):
    client = NotebookClient(nbformat.v4.new_notebook())
    error = error_type("start hook failed")
    client.on_notebook_start = failing_hook(client, error, started_managers)

    with pytest.raises(error_type) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert not is_alive(started_managers[0])
    assert client.km is None
    assert client.kc is None


def test_interrupt_while_waiting_for_kernel_stops_it(monkeypatch, started_managers):
    """An interrupt is not an ``Exception``, so the client startup handler misses it."""
    client = NotebookClient(nbformat.v4.new_notebook())

    def interrupted(self, *args, **kwargs):
        started_managers.append(client.km)
        raise KeyboardInterrupt

    monkeypatch.setattr(AsyncKernelClient, "wait_for_ready", interrupted)

    with pytest.raises(KeyboardInterrupt), client.setup_kernel():
        pytest.fail("the body must not run")

    assert not is_alive(started_managers[0])
    assert client.km is None
    assert client.kc is None


def test_failed_start_stops_kernel_of_execute_preprocessor(started_managers):
    """nbconvert's ``ExecutePreprocessor`` runs notebooks through ``setup_kernel``."""
    preprocessor = ExecutePreprocessor()
    error = RuntimeError("start hook failed")
    preprocessor.on_notebook_start = failing_hook(preprocessor, error, started_managers)

    with pytest.raises(RuntimeError) as raised:
        preprocessor.preprocess(nbformat.v4.new_notebook())

    assert raised.value is error
    assert not is_alive(started_managers[0])


@pytest.mark.parametrize("cleanup_kc", [None, True])
def test_failed_start_with_borrowed_manager(cleanup_kc, started_managers):
    """A caller's manager is only shut down when ``cleanup_kc=True``."""
    km = KernelManager()
    client = NotebookClient(nbformat.v4.new_notebook(), km=km)
    error = RuntimeError("start hook failed")
    client.on_notebook_start = failing_hook(client, error, started_managers)
    kwargs = {} if cleanup_kc is None else {"cleanup_kc": cleanup_kc}

    with pytest.raises(RuntimeError) as raised, client.setup_kernel(**kwargs):
        pytest.fail("the body must not run")

    assert raised.value is error
    if cleanup_kc:
        assert not is_alive(km)
        assert client.km is None
        assert client.kc is None
    else:
        assert is_alive(km)
        assert client.km is km
        client.kc.stop_channels()


def test_failed_start_keeps_owned_kernel_without_cleanup(started_managers):
    client = NotebookClient(nbformat.v4.new_notebook())
    client.on_notebook_start = failing_hook(client, RuntimeError("boom"), started_managers)

    with pytest.raises(RuntimeError), client.setup_kernel(cleanup_kc=False):
        pytest.fail("the body must not run")

    assert client.km is started_managers[0]
    assert is_alive(client.km)
    client.kc.stop_channels()


def test_cleanup_error_does_not_replace_start_error(monkeypatch, started_managers):
    client = NotebookClient(nbformat.v4.new_notebook())
    error = ValueError("start hook failed")
    client.on_notebook_start = failing_hook(client, error, started_managers)
    attempts = []

    async def cannot_stop(self, *args, **kwargs):
        attempts.append(self)
        raise OSError("cleanup failed")

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", cannot_stop)

    with pytest.raises(ValueError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert attempts == started_managers
    assert client.km is started_managers[0]
    assert client.kc is None
    assert is_alive(client.km)


def test_interrupt_during_cleanup_is_not_swallowed(monkeypatch, started_managers):
    client = NotebookClient(nbformat.v4.new_notebook())
    error = ValueError("start hook failed")
    client.on_notebook_start = failing_hook(client, error, started_managers)

    async def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", interrupted)

    with pytest.raises(KeyboardInterrupt) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value.__context__ is error
    assert client.km is started_managers[0]
    assert is_alive(client.km)


def test_kernel_launch_failure_keeps_its_error(monkeypatch):
    client = NotebookClient(nbformat.v4.new_notebook())
    error = OSError("cannot launch")

    def fail(**kwargs):
        raise error

    monkeypatch.setattr(client, "start_new_kernel", fail)

    with pytest.raises(OSError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error


def test_client_start_failure_cleans_up_once(monkeypatch, started_managers):
    km = KernelManager()
    client = NotebookClient(nbformat.v4.new_notebook(), km=km)
    cleanup = client._async_cleanup_kernel
    cleanups = []

    async def counted_cleanup():
        cleanups.append(True)
        await cleanup()

    monkeypatch.setattr(client, "_async_cleanup_kernel", counted_cleanup)

    def not_ready(self, *args, **kwargs):
        started_managers.append(km)
        raise RuntimeError("kernel never became ready")

    monkeypatch.setattr(BlockingKernelClient, "wait_for_ready", not_ready)

    with pytest.raises(RuntimeError, match="never became ready"):
        with client.setup_kernel(cleanup_kc=True):
            pytest.fail("the body must not run")

    assert not is_alive(km)
    assert client.km is None
    assert cleanups == [True]


def test_client_can_be_reused_after_failed_start(started_managers):
    nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(42)")])
    client = NotebookClient(nb)
    client.on_notebook_start = failing_hook(client, RuntimeError("boom"), started_managers)

    with pytest.raises(RuntimeError), client.setup_kernel():
        pytest.fail("the body must not run")

    client.on_notebook_start = None
    with client.setup_kernel():
        assert client.km is not started_managers[0]
        started_managers.append(client.km)
        cell = client.execute_cell(nb.cells[0], 0)

    assert cell.outputs[0]["text"] == "42\n"
    assert not is_alive(started_managers[-1])


def fail_start_once(monkeypatch, step: str, error: BaseException, managers: list[Any]):
    """Make the provisioner raise once at ``step`` of starting a kernel."""
    real = getattr(LocalProvisioner, step)

    async def fail(self, *args, **kwargs):
        monkeypatch.setattr(LocalProvisioner, step, real)
        managers.append(self.parent)
        raise error

    monkeypatch.setattr(LocalProvisioner, step, fail)


def run_again(client: NotebookClient, managers: list[Any], **kwargs: Any) -> None:
    with client.setup_kernel(**kwargs):
        managers.append(client.km)
        cell = client.execute_cell(client.nb.cells[0], 0)
    assert cell.outputs[0]["text"] == "42\n"


def answer_notebook():
    return nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(6 * 7)")])


# before and after the kernel process exists
START_STEPS = ["launch_kernel", "post_launch"]


@pytest.mark.parametrize("step", START_STEPS)
@pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
def test_client_runs_again_after_failed_kernel_start(
    step, error_type, monkeypatch, started_managers
):
    client = NotebookClient(answer_notebook())
    error = error_type("start failed")
    fail_start_once(monkeypatch, step, error, started_managers)

    with pytest.raises(error_type) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert not is_alive(started_managers[0])
    assert client.km is None

    run_again(client, started_managers)
    assert not is_alive(started_managers[-1])


@pytest.mark.parametrize("step", START_STEPS)
def test_client_runs_again_with_borrowed_manager_cleaned_up(step, monkeypatch, started_managers):
    """As on a normal exit, ``cleanup_kc=True`` also releases a caller's manager."""
    km = KernelManager()
    client = NotebookClient(answer_notebook(), km=km)
    fail_start_once(monkeypatch, step, OSError("start failed"), started_managers)

    with pytest.raises(OSError), client.setup_kernel(cleanup_kc=True):
        pytest.fail("the body must not run")

    assert not is_alive(km)
    assert client.km is None

    run_again(client, started_managers, cleanup_kc=True)
    assert not is_alive(started_managers[-1])


def test_failed_kernel_start_keeps_borrowed_manager(monkeypatch, started_managers):
    km = KernelManager()
    client = NotebookClient(answer_notebook(), km=km)
    fail_start_once(monkeypatch, "post_launch", OSError("x"), started_managers)

    with pytest.raises(OSError), client.setup_kernel():
        pytest.fail("the body must not run")

    assert client.km is km
    assert is_alive(km)


def test_manager_is_kept_when_its_kernel_could_not_be_stopped(monkeypatch, started_managers):
    client = NotebookClient(answer_notebook())
    error = ValueError("start failed")
    start = client.start_new_kernel
    attempts = []

    def start_then_fail(**kwargs):
        start(**kwargs)
        started_managers.append(client.km)
        raise error

    async def cannot_stop(self, *args, **kwargs):
        attempts.append(self)
        raise OSError("cannot stop")

    monkeypatch.setattr(client, "start_new_kernel", start_then_fail)
    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", cannot_stop)

    with pytest.raises(ValueError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert attempts == started_managers
    assert client.km is started_managers[0]
    assert is_alive(client.km)
    # the retained manager is still a way to stop that kernel
    monkeypatch.undo()
    stop(client.km)
    assert not is_alive(client.km)


def test_manager_is_dropped_when_cleanup_fails_after_the_kernel_stopped(
    monkeypatch, started_managers
):
    client = NotebookClient(answer_notebook())
    error = OSError("start failed")
    fail_start_once(monkeypatch, "post_launch", error, started_managers)
    stop_kernel = AsyncKernelManager.shutdown_kernel
    attempts = []

    async def stop_then_fail(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
        attempts.append(self)
        await stop_kernel(self, *args, **kwargs)
        raise OSError("cleanup failed")

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_then_fail)

    with pytest.raises(OSError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert attempts == started_managers
    assert not is_alive(started_managers[0])
    assert client.km is None

    run_again(client, started_managers)


def test_client_runs_again_after_kernel_died_during_start(monkeypatch, started_managers):
    """The dead process stays attached to the manager, so it still counts as a kernel."""
    client = NotebookClient(answer_notebook())
    error = RuntimeError("kernel died")
    start = client.start_new_kernel

    def start_then_die(**kwargs):
        monkeypatch.setattr(client, "start_new_kernel", start)
        start(**kwargs)
        started_managers.append(client.km)
        process = client.km.provisioner.process
        process.kill()
        process.wait()
        raise error

    monkeypatch.setattr(client, "start_new_kernel", start_then_die)

    with pytest.raises(RuntimeError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    assert client.km is None
    run_again(client, started_managers)


@pytest.mark.parametrize("step", START_STEPS)
def test_execute_with_reset_kc_after_failed_start(step, monkeypatch, started_managers):
    """``reset_kc`` cleans up the previous kernel, which a failed start has none of."""
    client = NotebookClient(answer_notebook())
    fail_start_once(monkeypatch, step, OSError("start failed"), started_managers)

    with pytest.raises(OSError), client.setup_kernel():
        pytest.fail("the body must not run")

    nb = client.execute(reset_kc=True)

    assert nb.cells[0].outputs[0]["text"] == "42\n"


@pytest.mark.parametrize("fail_hook", [False, True])
def test_execute_with_reset_kc_after_previous_run(fail_hook, started_managers):
    """Both a normal exit and a failed start hook leave no manager to clean up."""
    client = NotebookClient(answer_notebook())
    if fail_hook:
        client.on_notebook_start = failing_hook(client, RuntimeError("boom"), started_managers)
        with pytest.raises(RuntimeError), client.setup_kernel():
            pytest.fail("the body must not run")
        client.on_notebook_start = None
    else:
        run_again(client, started_managers)

    nb = client.execute(reset_kc=True)

    assert nb.cells[0].outputs[0]["text"] == "42\n"


def test_interrupted_cleanup_after_the_kernel_stopped_drops_the_manager(
    monkeypatch, started_managers
):
    client = NotebookClient(answer_notebook())
    error = OSError("start failed")
    fail_start_once(monkeypatch, "post_launch", error, started_managers)
    stop_kernel = AsyncKernelManager.shutdown_kernel

    async def stop_then_interrupt(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
        await stop_kernel(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_then_interrupt)

    with pytest.raises(KeyboardInterrupt) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value.__context__ is error
    assert not is_alive(started_managers[0])
    assert client.km is None

    run_again(client, started_managers)


def fail_start_and_first_stop(monkeypatch, client, where: str, managers: list[Any]):
    """Fail a start at ``where``, and make the shutdown that follows fail once."""
    error = ValueError("start failed")
    if where == "start hook":
        client.on_notebook_start = failing_hook(client, error, managers)
    else:
        fail_start_once(monkeypatch, where, error, managers)
    stop_kernel = AsyncKernelManager.shutdown_kernel

    async def cannot_stop(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
        raise OSError("cannot stop")

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", cannot_stop)
    return error


def again_with_setup_kernel(client: NotebookClient, managers: list[Any]):
    run_again(client, managers)


def again_with_execute(client: NotebookClient, managers: list[Any], **kwargs: Any):
    nb = client.execute(**kwargs)
    assert nb.cells[0].outputs[0]["text"] == "42\n"


def again_with_execute_reset_kc(client: NotebookClient, managers: list[Any]):
    again_with_execute(client, managers, reset_kc=True)


@pytest.mark.parametrize(
    "again", [again_with_setup_kernel, again_with_execute, again_with_execute_reset_kc]
)
@pytest.mark.parametrize("where", ["post_launch", "start hook"])
def test_kernel_that_could_not_be_stopped_is_stopped_before_the_next_start(
    where, again, monkeypatch, started_managers
):
    client = NotebookClient(answer_notebook())
    error = fail_start_and_first_stop(monkeypatch, client, where, started_managers)

    with pytest.raises(ValueError) as raised, client.setup_kernel():
        pytest.fail("the body must not run")

    assert raised.value is error
    stuck = started_managers[0]
    assert client.km is stuck
    assert client.kc is None
    assert is_alive(stuck)

    client.on_notebook_start = None
    again(client, started_managers)

    assert not stuck.has_kernel
    assert client.km is None


async def _raise(self, *args, **kwargs):
    raise OSError("cannot stop")


async def _return_without_stopping(self, *args, **kwargs):
    return None


@pytest.mark.parametrize(
    "broken_stop,error_type", [(_raise, OSError), (_return_without_stopping, RuntimeError)]
)
def test_kernel_that_stays_unstoppable_blocks_the_next_start(
    broken_stop, error_type, monkeypatch, started_managers
):
    client = NotebookClient(answer_notebook())
    client.on_notebook_start = failing_hook(client, ValueError("x"), started_managers)
    stop_kernel = AsyncKernelManager.shutdown_kernel
    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", broken_stop)
    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")
    stuck = client.km
    client.on_notebook_start = None

    for _ in range(2):
        with pytest.raises(error_type), client.setup_kernel():
            pytest.fail("the body must not run")
        assert client.km is stuck
        assert client.kc is None
        assert is_alive(stuck)

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
    run_again(client, started_managers)
    assert not stuck.has_kernel


def test_replaced_manager_is_left_to_the_caller(monkeypatch, started_managers):
    client = NotebookClient(answer_notebook())
    fail_start_and_first_stop(monkeypatch, client, "start hook", started_managers)
    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")
    stuck = client.km
    client.on_notebook_start = None
    client.km = client.create_kernel_manager()

    run_again(client, started_managers)

    assert is_alive(stuck)


def test_attached_manager_is_not_treated_as_a_stuck_kernel(started_managers):
    """``is_alive`` can stay true for a manager that does not own its kernel."""
    km = AsyncKernelManager(owns_kernel=False)
    client = NotebookClient(answer_notebook(), km=km)

    assert not run_sync(client._async_is_running)(km)


def interrupt_during_stop(monkeypatch, entered, seconds: float = 1.5, resumed=None):
    """Send a real SIGINT while the first ``shutdown_kernel`` call is waiting."""
    stop_kernel = AsyncKernelManager.shutdown_kernel
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))

    async def slow_stop(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
        entered.append(self)
        timer.start()
        await asyncio.sleep(seconds)
        if resumed is not None:
            resumed.append(self)
        await stop_kernel(self, *args, **kwargs)

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", slow_stop)


def slow_answer_notebook():
    source = "import time; time.sleep(3); print(6 * 7)"
    return nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell(source)])


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT delivery")
def test_real_interrupt_during_cleanup_of_a_failed_start(monkeypatch, started_managers):
    client = NotebookClient(slow_answer_notebook())
    client.on_notebook_start = failing_hook(client, ValueError("x"), started_managers)
    entered: list[Any] = []
    interrupt_during_stop(monkeypatch, entered)

    with pytest.raises(KeyboardInterrupt), client.setup_kernel():
        pytest.fail("the body must not run")

    stuck = entered[0]
    assert client.km is stuck
    assert is_alive(stuck)

    # the abandoned cleanup resumes while this run is going on
    client.on_notebook_start = None
    run_again(client, started_managers)

    assert not stuck.has_kernel
    assert not is_alive(started_managers[-1])


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT delivery")
def test_real_interrupt_while_stopping_the_leftover_kernel(monkeypatch, started_managers):
    client = NotebookClient(slow_answer_notebook())
    fail_start_and_first_stop(monkeypatch, client, "start hook", started_managers)
    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")
    stuck = client.km
    client.on_notebook_start = None
    entered: list[Any] = []
    interrupt_during_stop(monkeypatch, entered)

    with pytest.raises(KeyboardInterrupt), client.setup_kernel():
        pytest.fail("the body must not run")

    assert client.km is stuck
    assert is_alive(stuck)

    run_again(client, started_managers)

    assert not stuck.has_kernel
    assert not is_alive(started_managers[-1])


def test_failed_cleanup_does_not_leave_a_client_behind(monkeypatch, started_managers):
    """A client kept here would be reused against the next manager's kernel."""
    client = NotebookClient(answer_notebook())
    client.on_notebook_start = failing_hook(client, ValueError("x"), started_managers)
    cleanup = AsyncKernelManager.cleanup_resources
    attempts = []

    async def clean_then_fail(self, *args, **kwargs):
        # ``shutdown_kernel`` cleans up by itself too, so fail the second call
        attempts.append(True)
        await cleanup(self, *args, **kwargs)
        monkeypatch.setattr(AsyncKernelManager, "cleanup_resources", cleanup)
        raise OSError("cleanup failed")

    monkeypatch.setattr(AsyncKernelManager, "cleanup_resources", clean_then_fail)

    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")

    assert attempts == [True]
    assert client.km is None
    assert client.kc is None

    client.on_notebook_start = None
    run_again(client, started_managers)


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT delivery")
def test_abandoned_stop_keeps_the_record_of_a_newer_kernel(monkeypatch, started_managers):
    client = NotebookClient(answer_notebook())
    fail_start_and_first_stop(monkeypatch, client, "start hook", started_managers)
    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")
    first = client.km
    entered: list[Any] = []
    resumed: list[Any] = []
    # long enough that the abandoned stop cannot resume before the second failed start ends
    interrupt_during_stop(monkeypatch, entered, seconds=6, resumed=resumed)
    with pytest.raises(KeyboardInterrupt), client.setup_kernel():
        pytest.fail("the body must not run")

    def fail_hook_and_next_stop(**kwargs):
        stop_kernel = AsyncKernelManager.shutdown_kernel

        async def cannot_stop(self, *args, **kwargs):
            monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_kernel)
            raise OSError("cannot stop")

        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", cannot_stop)
        started_managers.append(client.km)
        raise ValueError("start failed again")

    client.on_notebook_start = fail_hook_and_next_stop
    with pytest.raises(ValueError), client.setup_kernel():
        pytest.fail("the body must not run")
    second = client.km
    assert second is not first
    assert client._unstopped_km is second
    assert resumed == []

    run_sync(asyncio.sleep)(7)

    assert resumed == [first]
    assert client._unstopped_km is second
    client.on_notebook_start = None
    run_again(client, started_managers)
    assert not second.has_kernel


START_AWAITS = [
    (LocalProvisioner, "pre_launch"),
    (LocalProvisioner, "post_launch"),
    (AsyncKernelClient, "wait_for_ready"),
    (None, "start hook"),
]


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGINT delivery")
@pytest.mark.parametrize("loop_running", [False, True])
@pytest.mark.parametrize(("owner", "step"), START_AWAITS, ids=[step for _, step in START_AWAITS])
def test_real_interrupt_during_start_does_not_resume_it_later(
    owner, step, loop_running, monkeypatch, started_managers
):
    """An interrupt leaves the start coroutine pending; it must not run on after the cleanup."""
    client = NotebookClient(answer_notebook())
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))
    interrupted: list[Any] = []
    resumed: list[Any] = []

    async def interrupted_wait():
        interrupted.append(True)
        started_managers.append(client.km)
        timer.start()
        await asyncio.sleep(1.5)
        resumed.append(True)

    if owner is None:

        async def hook(**kwargs):
            if not interrupted:
                await interrupted_wait()

        client.on_notebook_start = hook
    else:
        original = getattr(owner, step)

        async def slow(self, *args, **kwargs):
            if not interrupted:
                await interrupted_wait()
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(owner, step, slow)

    def start():
        with pytest.raises(KeyboardInterrupt), client.setup_kernel():
            pytest.fail("the body must not run")

    def call(function):
        """Call ``function``, from inside a running loop as in Jupyter if asked to."""
        if not loop_running:
            return function()

        async def inside():
            function()

        # not ``asyncio.run``, which replaces the SIGINT handler
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(inside())
        finally:
            loop.close()

    call(start)
    # long enough for an abandoned start to finish, had it been left pending
    call(lambda: run_sync(asyncio.sleep)(2))

    assert resumed == []
    assert not started_managers[0].has_kernel
    assert client.km is None
    assert client.kc is None
    call(lambda: run_again(client, started_managers))


def test_client_can_still_be_copied_after_setup_kernel():
    """A task kept on the client would make it uncopyable."""
    client = NotebookClient(answer_notebook())
    with client.setup_kernel():
        pass
    copy.deepcopy(client)
