from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import datetime
import functools
import os
import re
import signal
import sys
import threading
import warnings
from base64 import b64decode, b64encode
from platform import python_implementation
from queue import Empty
from typing import Any
from unittest.mock import MagicMock, Mock

import nbformat
import pytest
import xmltodict
from jupyter_client._version import version_info
from jupyter_client.client import KernelClient
from jupyter_client.kernelspec import KernelSpecManager
from jupyter_client.manager import AsyncKernelManager, KernelManager
from jupyter_client.provisioning import LocalProvisioner
from nbconvert.filters import strip_ansi
from nbformat import NotebookNode
from testpath import modified_env
from traitlets import TraitError

from nbclient import NotebookClient, execute
from nbclient.exceptions import CellExecutionError
from nbclient.util import ensure_async, run_sync

from .base import NBClientTestsBase

# mypy: disable-error-code="no-untyped-call,no-untyped-def"

addr_pat = re.compile(r"0x[0-9a-f]{7,9}")
current_dir = os.path.dirname(__file__)
ipython_input_pat = re.compile(
    r"(<ipython-input-\d+-[0-9a-f]+>|<IPY-INPUT>) in (<module>|<cell line: \d>\(\))"
)
# Tracebacks look different in IPython 8,
# see: https://github.com/ipython/ipython/blob/master/docs/source/whatsnew/version8.rst#traceback-improvements  # noqa
ipython8_input_pat = re.compile(
    r"((Cell|Input) In\s?\[\d+\]|<IPY-INPUT>), (in )?(line \d|<module>|<cell line: \d>\(\))"
)


# Avoid warnings from pydev.
os.environ["PYDEVD_DISABLE_FILE_VALIDATION"] = "1"

hook_methods = [
    "on_cell_start",
    "on_cell_execute",
    "on_cell_complete",
    "on_cell_executed",
    "on_cell_error",
    "on_notebook_start",
    "on_notebook_complete",
    "on_notebook_error",
]


def get_executor_with_hooks(nb=None, executor=None, async_hooks=False):
    if async_hooks:
        hooks = {key: AsyncMock() for key in hook_methods}
    else:
        hooks = {key: MagicMock() for key in hook_methods}
    if nb is not None:
        if executor is not None:
            raise RuntimeError("Cannot pass nb and executor at the same time")
        executor = NotebookClient(nb)
    for k, v in hooks.items():
        setattr(executor, k, v)
    return executor, hooks


EXECUTE_REPLY_OK = {
    "parent_header": {"msg_id": "fake_id"},
    "content": {"status": "ok", "execution_count": 1},
}
EXECUTE_REPLY_ERROR = {
    "parent_header": {"msg_id": "fake_id"},
    "content": {"status": "error"},
    "msg_type": "execute_reply",
    "header": {"msg_type": "execute_reply"},
}


class AsyncMock(Mock):
    pass


def make_future(obj: Any) -> asyncio.Future[Any]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    future: asyncio.Future[Any] = asyncio.Future(loop=loop)
    future.set_result(obj)
    return future


def normalize_base64(b64_text):
    # if it's base64, pass it through b64 decode/encode to avoid
    # equivalent values from being considered unequal
    try:
        return b64encode(b64decode(b64_text.encode("ascii"))).decode("ascii")
    except (ValueError, TypeError):
        return b64_text


def run_notebook(filename, opts, resources=None):
    """Loads and runs a notebook, returning both the version prior to
    running it and the version after running it.

    """
    with open(filename) as f:
        input_nb = nbformat.read(f, 4)

    cleaned_input_nb = copy.deepcopy(input_nb)
    for cell in cleaned_input_nb.cells:
        if "execution_count" in cell:
            del cell["execution_count"]
        cell["outputs"] = []

    if resources:
        opts = {"resources": resources, **opts}
    executor = NotebookClient(cleaned_input_nb, **opts)

    with warnings.catch_warnings():
        # suppress warning from jupyter_client's deprecated cleanup()
        warnings.simplefilter(action="ignore", category=FutureWarning)
        # Override terminal size to standardise traceback format
        with modified_env({"COLUMNS": "80", "LINES": "24"}):
            output_nb = executor.execute()

    return input_nb, output_nb


def run_notebook_wrapper(args):
    # since concurrent.futures.ProcessPoolExecutor doesn't have starmap,
    # we need to unpack the arguments
    return run_notebook(*args)


async def async_run_notebook(filename, opts, resources=None):
    """Loads and runs a notebook, returning both the version prior to
    running it and the version after running it.

    """
    with open(filename) as f:
        input_nb = nbformat.read(f, 4)

    cleaned_input_nb = copy.deepcopy(input_nb)
    for cell in cleaned_input_nb.cells:
        if "execution_count" in cell:
            del cell["execution_count"]
        cell["outputs"] = []

    if resources:
        opts = {"resources": resources, **opts}
    executor = NotebookClient(cleaned_input_nb, **opts)

    # Override terminal size to standardise traceback format
    with modified_env({"COLUMNS": "80", "LINES": "24"}):
        output_nb = await executor.async_execute()

    return input_nb, output_nb


def prepare_cell_mocks(*messages_input, reply_msg=None):
    """
    This function prepares a executor object which has a fake kernel client
    to mock the messages sent over zeromq. The mock kernel client will return
    the messages passed into this wrapper back from ``preproc.kc.iopub_channel.get_msg``
    callbacks. It also appends a kernel idle message to the end of messages.
    """
    parent_id = "fake_id"
    messages = list(messages_input)
    # Always terminate messages with an idle to exit the loop
    messages.append({"msg_type": "status", "content": {"execution_state": "idle"}})

    def shell_channel_message_mock():
        # Return the message generator for
        # self.kc.shell_channel.get_msg => {'parent_header': {'msg_id': parent_id}}
        return AsyncMock(
            return_value=make_future(
                NBClientTestsBase.merge_dicts(
                    {
                        "parent_header": {"msg_id": parent_id},
                        "content": {"status": "ok", "execution_count": 1},
                    },
                    reply_msg or {},
                )
            )
        )

    def iopub_messages_mock():
        # Return the message generator for
        # self.kc.iopub_channel.get_msg => messages[i]
        return AsyncMock(
            side_effect=[
                # Default the parent_header so mocks don't need to include this
                make_future(
                    NBClientTestsBase.merge_dicts({"parent_header": {"msg_id": parent_id}}, msg)
                )
                for msg in messages
            ]
        )

    def prepared_wrapper(func):
        @functools.wraps(func)
        def test_mock_wrapper(self):
            """
            This inner function wrapper populates the executor object with
            the fake kernel client. This client has its iopub and shell
            channels mocked so as to fake the setup handshake and return
            the messages passed into prepare_cell_mocks as the execute_cell loop
            processes them.
            """
            cell_mock = NotebookNode(
                source='"foo" = "bar"', metadata={}, cell_type="code", outputs=[]
            )

            class NotebookClientWithParentID(NotebookClient):
                parent_id: str

            nb = nbformat.v4.new_notebook()
            executor = NotebookClientWithParentID(nb)
            executor.nb.cells = [cell_mock]

            # self.kc.iopub_channel.get_msg => message_mock.side_effect[i]
            message_mock = iopub_messages_mock()
            executor.kc = MagicMock(
                iopub_channel=MagicMock(get_msg=message_mock),
                shell_channel=MagicMock(get_msg=shell_channel_message_mock()),
                execute=MagicMock(return_value=parent_id),
                is_alive=MagicMock(return_value=make_future(True)),
            )
            executor.parent_id = parent_id
            return func(self, executor, cell_mock, message_mock)

        return test_mock_wrapper

    return prepared_wrapper


def normalize_output(output):
    """
    Normalizes outputs for comparison.
    """
    output = dict(output)
    if "metadata" in output:
        del output["metadata"]
    if "text" in output:
        output["text"] = re.sub(addr_pat, "<HEXADDR>", output["text"])
    if "text/plain" in output.get("data", {}):
        output["data"]["text/plain"] = re.sub(addr_pat, "<HEXADDR>", output["data"]["text/plain"])
    if "application/vnd.jupyter.widget-view+json" in output.get("data", {}):
        output["data"]["application/vnd.jupyter.widget-view+json"]["model_id"] = "<MODEL_ID>"
    if "image/svg+xml" in output.get("data", {}):
        output["data"]["image/svg+xml"] = xmltodict.parse(output["data"]["image/svg+xml"])
    for key, value in output.get("data", {}).items():
        if isinstance(value, str):
            output["data"][key] = normalize_base64(value)
    if "traceback" in output:
        tb = []
        for line in output["traceback"]:
            line = re.sub(ipython_input_pat, "<IPY-INPUT>", strip_ansi(line))
            line = re.sub(ipython8_input_pat, "<IPY-INPUT>", strip_ansi(line))
            tb.append(line)
        output["traceback"] = tb

    return output


def assert_notebooks_equal(expected, actual):
    expected_cells = expected["cells"]
    actual_cells = actual["cells"]
    assert len(expected_cells) == len(actual_cells)

    for expected_cell, actual_cell in zip(expected_cells, actual_cells, strict=False):
        # Uncomment these to help debug test failures better
        # from pprint import pprint
        # pprint(expected_cell)
        # pprint(actual_cell)
        expected_outputs = expected_cell.get("outputs", [])
        actual_outputs = actual_cell.get("outputs", [])
        normalized_expected_outputs = list(map(normalize_output, expected_outputs))
        normalized_actual_outputs = list(map(normalize_output, actual_outputs))
        assert normalized_expected_outputs == normalized_actual_outputs

        expected_execution_count = expected_cell.get("execution_count", None)
        actual_execution_count = actual_cell.get("execution_count", None)
        assert expected_execution_count == actual_execution_count


def notebook_resources():
    """
    Prepare a notebook resources dictionary for executing test
    notebooks in the ``files`` folder.
    """
    return {"metadata": {"path": os.path.join(current_dir, "files")}}


def filter_messages_on_error_output(err_output):
    allowed_prefixes = [
        # ipykernel might be installed without debugpy extension
        "[IPKernelApp] WARNING | debugpy_stream undefined",
        # ipykernel warns when kernel runs over TCP without CurveZMQ encryption
        "[IPKernelApp] WARNING | Kernel is running over TCP without encryption.",
    ]
    filtered_result = [
        line
        for line in err_output.splitlines()
        if not any(line.startswith(prefix) for prefix in allowed_prefixes)
    ]
    # Known benign race condition: kernel sends a status message on a socket already
    # closed during parallel shutdown. Filter the entire traceback block.
    in_zmq_traceback = False
    final_filtered_result = []
    for line in filtered_result:
        if "ERROR:tornado.general:Uncaught exception in ZMQStream callback" in line:
            in_zmq_traceback = True
        if in_zmq_traceback:
            if "zmq.error.ZMQError: Socket operation on non-socket" in line:
                in_zmq_traceback = False
            continue
        final_filtered_result.append(line)

    return os.linesep.join(final_filtered_result)


@pytest.mark.parametrize(
    ["input_name", "opts"],
    [
        ("Other Comms.ipynb", {"kernel_name": "python"}),
        ("Clear Output.ipynb", {"kernel_name": "python"}),
        ("Empty Cell.ipynb", {"kernel_name": "python"}),
        ("Factorials.ipynb", {"kernel_name": "python"}),
        ("HelloWorld.ipynb", {"kernel_name": "python"}),
        ("Inline Image.ipynb", {"kernel_name": "python"}),
        pytest.param(
            "Interrupt.ipynb",
            {
                "kernel_name": "python",
                "timeout": 3,
                "interrupt_on_timeout": True,
                "allow_errors": True,
            },
            marks=pytest.mark.skipif(python_implementation() == "PyPy", reason="PyPy hangs"),
        ),
        ("JupyterWidgets.ipynb", {"kernel_name": "python"}),
        ("Skip Exceptions with Cell Tags.ipynb", {"kernel_name": "python"}),
        ("Skip Exceptions.ipynb", {"kernel_name": "python", "allow_errors": True}),
        ("Skip Execution with Cell Tag.ipynb", {"kernel_name": "python"}),
        ("SVG.ipynb", {"kernel_name": "python"}),
        ("Unicode.ipynb", {"kernel_name": "python"}),
        ("UnicodePy3.ipynb", {"kernel_name": "python"}),
        ("update-display-id.ipynb", {"kernel_name": "python"}),
        ("Check History in Memory.ipynb", {"kernel_name": "python"}),
    ],
)
def test_run_all_notebooks(input_name, opts):
    """Runs a series of test notebooks and compares them to their actual output"""
    input_file = os.path.join(current_dir, "files", input_name)
    input_nb, output_nb = run_notebook(input_file, opts, notebook_resources())
    assert_notebooks_equal(input_nb, output_nb)


@pytest.mark.flaky
def test_parallel_notebooks(capfd, tmpdir):
    """Two notebooks should be able to be run simultaneously without problems.

    The two notebooks spawned here use the filesystem to check that the other notebook
    wrote to the filesystem."""

    opts = {"kernel_name": "python"}
    input_name = "Parallel Execute {label}.ipynb"
    input_file = os.path.join(current_dir, "files", input_name)
    res = notebook_resources()

    with modified_env({"NBEXECUTE_TEST_PARALLEL_TMPDIR": str(tmpdir)}):
        threads = [
            threading.Thread(target=run_notebook, args=(input_file.format(label=label), opts, res))
            for label in ("A", "B")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2)

    captured = capfd.readouterr()
    assert filter_messages_on_error_output(captured.err) == ""


@pytest.mark.flaky
@pytest.mark.skipif(os.name == "nt", reason="warns about event loop on Windows")
def test_many_parallel_notebooks(capfd):
    """Ensure that when many IPython kernels are run in parallel, nothing awful happens.

    Specifically, many IPython kernels when run simultaneously would encounter errors
    due to using the same SQLite history database.
    """
    opts = {"kernel_name": "python", "timeout": 5}
    input_name = "HelloWorld.ipynb"
    input_file = os.path.join(current_dir, "files", input_name)
    res = NBClientTestsBase().build_resources()
    res["metadata"]["path"] = os.path.join(current_dir, "files")

    with warnings.catch_warnings():
        # suppress warning from jupyter_client's deprecated cleanup()
        warnings.simplefilter(action="ignore", category=FutureWarning)

        # run once, to trigger creating the original context
        run_notebook(input_file, opts, res)

        with concurrent.futures.ProcessPoolExecutor(max_workers=2) as executor:
            executor.map(run_notebook_wrapper, [(input_file, opts, res) for i in range(8)])

    captured = capfd.readouterr()
    assert filter_messages_on_error_output(captured.err) == ""


@pytest.mark.flaky
def test_async_parallel_notebooks(capfd, tmpdir):
    """Two notebooks should be able to be run simultaneously without problems.

    The two notebooks spawned here use the filesystem to check that the other notebook
    wrote to the filesystem."""

    opts = {"kernel_name": "python"}
    input_name = "Parallel Execute {label}.ipynb"
    input_file = os.path.join(current_dir, "files", input_name)
    res = notebook_resources()

    with modified_env({"NBEXECUTE_TEST_PARALLEL_TMPDIR": str(tmpdir)}):

        async def run_tasks():
            tasks = [
                async_run_notebook(input_file.format(label=label), opts, res)
                for label in ("A", "B")
            ]
            await asyncio.gather(*tasks)

        asyncio.run(run_tasks())

    captured = capfd.readouterr()
    assert filter_messages_on_error_output(captured.err) == ""


@pytest.mark.flaky
def test_many_async_parallel_notebooks(capfd):
    """Ensure that when many IPython kernels are run in parallel, nothing awful happens.

    Specifically, many IPython kernels when run simultaneously would encounter errors
    due to using the same SQLite history database.
    """
    opts = {"kernel_name": "python", "timeout": 5}
    input_name = "HelloWorld.ipynb"
    input_file = os.path.join(current_dir, "files", input_name)
    res = NBClientTestsBase().build_resources()
    res["metadata"]["path"] = os.path.join(current_dir, "files")

    # run once, to trigger creating the original context
    run_notebook(input_file, opts, res)

    async def run_tasks():
        tasks = [async_run_notebook(input_file, opts, res) for i in range(4)]
        await asyncio.gather(*tasks)

    asyncio.run(run_tasks())

    captured = capfd.readouterr()
    assert filter_messages_on_error_output(captured.err) == ""


def test_execution_timing():
    """Compare the execution timing information stored in the cell with the
    actual time it took to run the cell. Also check for the cell timing string
    format."""
    opts = {"kernel_name": "python"}
    input_name = "Sleep1s.ipynb"
    input_file = os.path.join(current_dir, "files", input_name)
    res = notebook_resources()
    input_nb, output_nb = run_notebook(input_file, opts, res)

    def get_time_from_str(s):
        time_format = "%Y-%m-%dT%H:%M:%S.%fZ"
        return datetime.datetime.strptime(s, time_format)

    execution_timing = output_nb["cells"][1]["metadata"]["execution"]
    status_busy = get_time_from_str(execution_timing["iopub.status.busy"])
    execute_input = get_time_from_str(execution_timing["iopub.execute_input"])
    execute_reply = get_time_from_str(execution_timing["shell.execute_reply"])
    status_idle = get_time_from_str(execution_timing["iopub.status.idle"])

    cell_start = get_time_from_str(output_nb["cells"][2]["outputs"][0]["text"])
    cell_end = get_time_from_str(output_nb["cells"][3]["outputs"][0]["text"])

    delta = datetime.timedelta(milliseconds=100)
    assert status_busy - cell_start < delta
    assert execute_input - cell_start < delta
    assert execute_reply - cell_end < delta
    assert status_idle - cell_end < delta


def test_synchronous_setup_kernel():
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    with executor.setup_kernel():
        # Prove it initialized client
        assert executor.kc is not None
    # Prove it removed the client (and hopefully cleaned up)
    assert executor.kc is None


def test_startnewkernel_with_kernelmanager():
    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    executor = NotebookClient(nb, km=km)
    executor.start_new_kernel()
    kc = executor.start_new_kernel_client()
    # prove it initialized client
    assert kc is not None
    # since we are not using the setup_kernel context manager,
    # cleanup has to be done manually
    kc.shutdown()
    km.cleanup_resources()
    kc.stop_channels()


def test_start_new_kernel_history_file_setting():
    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    executor = NotebookClient(nb, km=km)
    kc = km.client()

    # Should start empty
    assert executor.extra_arguments == []
    # Should assign memory setting for ipykernel
    executor.start_new_kernel()
    assert executor.extra_arguments == ["--HistoryManager.hist_file=:memory:"]
    # Should not add a second hist_file assignment
    executor.start_new_kernel()
    assert executor.extra_arguments == ["--HistoryManager.hist_file=:memory:"]

    # since we are not using the setup_kernel context manager,
    # cleanup has to be done manually
    kc.shutdown()
    km.cleanup_resources()
    kc.stop_channels()


@pytest.mark.skipif(int(version_info[0]) < 7, reason="requires client 7+")
def test_start_new_kernel_client_cleans_up_kernel_on_failure():
    class FakeClient(KernelClient):
        def start_channels(
            self,
            shell: bool = True,
            iopub: bool = True,
            stdin: bool = True,
            hb: bool = True,
            control: bool = True,
        ) -> None:
            raise Exception("Any error")

        def stop_channels(self) -> None:
            pass

    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    km.client_factory = FakeClient
    executor = NotebookClient(nb, km=km)
    executor.start_new_kernel()
    assert km.has_kernel
    assert executor.km is not None

    with pytest.raises(Exception) as err:
        executor.start_new_kernel_client()

    assert str(err.value.args[0]) == "Any error"
    assert executor.kc is None
    assert executor.km is None
    assert not km.has_kernel  # type:ignore[unreachable]


async def _kernel_is_alive(km):
    return await ensure_async(km.is_alive())


def _kill_kernel(km):
    async def kill():
        if km is not None and km.has_kernel and await ensure_async(km.is_alive()):
            await ensure_async(km.shutdown_kernel(now=True))
        if km is not None:
            await ensure_async(km.cleanup_resources())

    run_sync(kill)()


def _failing_start_hook(seen, error):
    def on_notebook_start(**kwargs):
        seen["km"] = seen["executor"].km
        seen["kc"] = seen["executor"].kc
        raise error

    return on_notebook_start


def test_start_hook_failure_cleans_up_owned_kernel():
    """An exception from on_notebook_start must not leave an owned kernel running."""
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    error = ValueError("start hook failed")
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, error)
    try:
        with pytest.raises(ValueError) as err:
            executor.execute()
        assert err.value is error
        assert seen["km"] is not None
        assert not run_sync(_kernel_is_alive)(seen["km"])
        assert executor.kc is None
        assert executor.km is None
    finally:
        _kill_kernel(seen.get("km"))


def test_start_hook_failure_is_not_reported_as_notebook_hooks():
    """A failed start runs no completion hooks and calls the start hook once."""
    nb = nbformat.v4.new_notebook()
    executor, hooks = get_executor_with_hooks(nb=nb)
    seen: dict[str, Any] = {"executor": executor}
    hooks["on_notebook_start"].side_effect = _failing_start_hook(seen, ValueError("x"))
    try:
        with pytest.raises(ValueError):
            executor.execute()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()
    finally:
        _kill_kernel(seen.get("km"))


def test_start_hook_failure_unregisters_exit_handlers(monkeypatch):
    import atexit

    registered = []
    unregistered = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, ValueError("x"))
    try:
        with pytest.raises(ValueError):
            executor.execute()
        assert len(registered) == 1
        assert unregistered == registered
    finally:
        _kill_kernel(seen.get("km"))


def test_start_hook_failure_preserves_error_when_cleanup_fails():
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    error = ValueError("start hook failed")
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, error)

    async def broken_cleanup():
        raise OSError("cleanup failed")

    original_cleanup = executor._async_cleanup_kernel
    executor._async_cleanup_kernel = broken_cleanup  # type:ignore[method-assign]
    try:
        with pytest.raises(ValueError) as err:
            executor.execute()
        assert err.value is error
    finally:
        executor._async_cleanup_kernel = original_cleanup  # type:ignore[method-assign]
        _kill_kernel(seen.get("km"))


def test_executor_can_run_again_after_start_hook_failure():
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("print(42)"))
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, ValueError("x"))
    try:
        with pytest.raises(ValueError):
            executor.execute()
        failed_km = seen["km"]
        executor.on_notebook_start = None
        executor.execute()
        assert nb.cells[0].outputs[0].text == "42\n"
        assert not run_sync(_kernel_is_alive)(failed_km)
    finally:
        _kill_kernel(seen.get("km"))


def test_start_hook_failure_keeps_borrowed_kernel_running():
    """A kernel manager the client does not own is left to its owner by default."""
    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    executor = NotebookClient(nb, km=km)
    error = ValueError("start hook failed")
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, error)
    try:
        with pytest.raises(ValueError) as err:
            executor.execute()
        assert err.value is error
        assert km.has_kernel
        assert km.is_alive()
        assert executor.km is km
    finally:
        if executor.kc is not None:
            executor.kc.stop_channels()
        _kill_kernel(km)


def test_start_hook_failure_cleans_borrowed_kernel_when_requested():
    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    executor = NotebookClient(nb, km=km)
    error = ValueError("start hook failed")
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, error)
    try:
        with pytest.raises(ValueError) as err:
            executor.execute(cleanup_kc=True)
        assert err.value is error
        assert not km.is_alive()
        assert executor.kc is None
    finally:
        _kill_kernel(km)


def test_client_start_failure_cleans_up_once():
    """The existing cleanup for a failed kernel client must not be repeated."""

    class FakeClient(KernelClient):
        def start_channels(self, *args, **kwargs) -> None:
            raise Exception("Any error")

        def stop_channels(self) -> None:
            pass

    nb = nbformat.v4.new_notebook()
    km = KernelManager()
    km.client_factory = FakeClient
    executor = NotebookClient(nb, km=km)
    calls = []
    original_cleanup = executor._async_cleanup_kernel

    async def counting_cleanup():
        calls.append(1)
        await original_cleanup()

    executor._async_cleanup_kernel = counting_cleanup  # type:ignore[method-assign]
    try:
        with pytest.raises(Exception, match="Any error"):
            executor.execute(cleanup_kc=True)
        assert len(calls) == 1
        assert not km.has_kernel
    finally:
        _kill_kernel(km)


def test_kernel_start_failure_preserves_error_and_releases_handlers(monkeypatch):
    import atexit

    registered = []
    unregistered = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    error = RuntimeError("kernel did not start")

    async def failing_start(**kwargs):
        raise error

    executor.async_start_new_kernel = failing_start  # type:ignore[method-assign]
    with pytest.raises(RuntimeError) as err:
        executor.execute()
    assert err.value is error
    assert unregistered == registered


def test_cancelling_execution_during_start_hook_cleans_up_owned_kernel(monkeypatch):
    """Cancelling a task that is starting a notebook is honored and still cleans up."""
    import atexit

    registered = []
    unregistered = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {}

    async def run():
        in_hook = asyncio.Event()

        async def on_notebook_start(**kwargs):
            seen["km"] = executor.km
            in_hook.set()
            await asyncio.sleep(3600)

        executor.on_notebook_start = on_notebook_start
        task = asyncio.ensure_future(executor.async_execute())
        await asyncio.wait_for(in_hook.wait(), timeout=60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=60)
        assert not await _kernel_is_alive(seen["km"])

    try:
        asyncio.run(run())
        assert executor.km is None
        assert executor.kc is None
        assert unregistered == registered
    finally:
        _kill_kernel(seen.get("km"))


def test_cancellation_during_cleanup_after_failed_start_wins(monkeypatch):
    """A cancellation that arrives while cleaning up propagates in place of the
    start error, which stays available as its context. The exit handlers are
    still released."""
    import atexit

    registered = []
    unregistered = []
    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: registered.append(fn))
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))
    nb = nbformat.v4.new_notebook()
    executor = NotebookClient(nb)
    error = ValueError("start hook failed")
    seen: dict[str, Any] = {"executor": executor}
    executor.on_notebook_start = _failing_start_hook(seen, error)

    async def run():
        in_cleanup = asyncio.Event()

        async def slow_cleanup():
            in_cleanup.set()
            await asyncio.sleep(3600)

        executor._async_cleanup_kernel = slow_cleanup  # type:ignore[method-assign]
        task = asyncio.ensure_future(executor.async_execute())
        await asyncio.wait_for(in_cleanup.wait(), timeout=60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as err:
            await asyncio.wait_for(task, timeout=60)
        return err.value

    try:
        cancelled = asyncio.run(run())
        assert cancelled.__context__ is error or error in (
            cancelled.__context__,
            getattr(cancelled.__context__, "__context__", None),
        )
        assert unregistered == registered
    finally:
        _kill_kernel(seen.get("km"))


def _fail_start_once(monkeypatch, step, seen):
    """Make one kernel start raise, before or after the process is launched."""
    real = getattr(LocalProvisioner, step)

    async def fail_once(self, *args, **kwargs):
        monkeypatch.setattr(LocalProvisioner, step, real)
        seen["km"] = self.parent
        seen["process"] = self.process
        seen["error"] = OSError("transient start failure")
        raise seen["error"]

    monkeypatch.setattr(LocalProvisioner, step, fail_once)


def _reap(seen):
    """Stop only the kernel process this test launched."""
    process = seen.get("process")
    if process is not None and process.poll() is None:
        process.kill()
        process.wait(timeout=10)


def _answer_notebook():
    return nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(6 * 7)")])


@pytest.mark.parametrize("step", ["launch_kernel", "post_launch"])
def test_executor_can_run_again_after_kernel_start_failure(monkeypatch, step):
    """A failed start must not leave a manager that cannot start another kernel."""
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {}
    _fail_start_once(monkeypatch, step, seen)
    cleanup = executor._async_cleanup_kernel
    calls = []

    async def counted_cleanup():
        calls.append(True)
        await cleanup()

    executor._async_cleanup_kernel = counted_cleanup  # type:ignore[method-assign]
    try:
        with pytest.raises(OSError) as err:
            executor.execute()
        assert err.value is seen["error"]
        assert len(calls) == 1
        assert executor.km is None
        if step == "post_launch":
            assert seen["process"].poll() is not None
        executor.execute()
        assert nb.cells[0].outputs[0].text == "42\n"
    finally:
        _reap(seen)


@pytest.mark.parametrize("cleanup_kc", [False, True])
@pytest.mark.parametrize("step", ["launch_kernel", "post_launch"])
def test_kernel_start_failure_with_borrowed_manager(monkeypatch, step, cleanup_kc):
    """A borrowed manager is only shut down and forgotten when asked, as on normal exit."""
    nb = _answer_notebook()
    km = KernelManager()
    executor = NotebookClient(nb, km=km)
    seen: dict[str, Any] = {}
    _fail_start_once(monkeypatch, step, seen)
    launched = step == "post_launch"
    try:
        with pytest.raises(OSError):
            executor.execute(cleanup_kc=cleanup_kc)
        if cleanup_kc:
            assert executor.km is None
            if launched:
                assert seen["process"].poll() is not None
        else:
            assert executor.km is km
            if launched:
                assert seen["process"].poll() is None
            executor.execute()
            assert nb.cells[0].outputs[0].text == "42\n"
    finally:
        if executor.kc is not None:
            executor.kc.stop_channels()
        _kill_kernel(km)
        _reap(seen)


@pytest.mark.parametrize("step", ["launch_kernel", "post_launch"])
def test_reset_kc_after_kernel_start_failure(monkeypatch, step):
    """With no manager left to reset, reset_kc starts a new one."""
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {}
    _fail_start_once(monkeypatch, step, seen)
    try:
        with pytest.raises(OSError):
            executor.execute()
        executor.execute(reset_kc=True)
        assert nb.cells[0].outputs[0].text == "42\n"
    finally:
        _reap(seen)


def test_reset_kc_after_successful_execution():
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    executor.execute()
    executor.execute(reset_kc=True)
    assert nb.cells[0].outputs[0].text == "42\n"


def test_kernel_that_cannot_be_stopped_is_not_forgotten(monkeypatch):
    """If cleanup fails and the process is still there, keep the manager."""
    executor = NotebookClient(_answer_notebook())
    seen: dict[str, Any] = {}
    _fail_start_once(monkeypatch, "post_launch", seen)

    async def broken_shutdown(self, *args, **kwargs):
        raise OSError("shutdown failed")

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", broken_shutdown)
    try:
        with pytest.raises(OSError) as err:
            executor.execute()
        assert err.value is seen["error"]
        assert executor.km is seen["km"]
        assert seen["process"].poll() is None
    finally:
        _reap(seen)


@pytest.fixture
def kernel_processes(monkeypatch):
    """Every kernel process launched by the test; any survivor is killed."""
    processes: list[Any] = []
    real = LocalProvisioner.launch_kernel

    async def launch_kernel(self, *args, **kwargs):
        info = await real(self, *args, **kwargs)
        processes.append(self.process)
        return info

    monkeypatch.setattr(LocalProvisioner, "launch_kernel", launch_kernel)
    yield processes
    for process in _live(processes):
        process.kill()
        process.wait(timeout=10)


def _live(processes):
    return [process for process in processes if process.poll() is None]


def _fail_shutdown(monkeypatch, error_type=OSError, times=1):
    """Make kernel shutdown raise, ``fault["remaining"]`` times."""
    real = AsyncKernelManager.shutdown_kernel
    fault = {"remaining": times}

    async def shutdown_kernel(self, *args, **kwargs):
        if fault["remaining"]:
            fault["remaining"] -= 1
            raise error_type("shutdown failed")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", shutdown_kernel)
    return fault


def _fail_first_start(monkeypatch, executor, where):
    """Fail the first start after the kernel is launched; return the error type."""
    if where == "post_launch":
        _fail_start_once(monkeypatch, "post_launch", {})
        return OSError

    def on_notebook_start(**kwargs):
        executor.on_notebook_start = None
        raise ValueError("start hook failed")

    executor.on_notebook_start = on_notebook_start
    return ValueError


@pytest.mark.parametrize("reset_kc", [False, True])
@pytest.mark.parametrize("where", ["post_launch", "hook"])
def test_retry_after_failed_start_and_failed_shutdown(
    monkeypatch, kernel_processes, where, reset_kc
):
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    error_type = _fail_first_start(monkeypatch, executor, where)
    _fail_shutdown(monkeypatch)

    with pytest.raises(error_type):
        executor.execute()
    # the kernel is still reachable, with what is needed to stop it
    km = executor.km
    assert km is not None
    assert executor.kc is None
    assert len(_live(kernel_processes)) == 1
    assert os.path.exists(km.connection_file)
    assert not km.context.closed

    executor.execute(reset_kc=reset_kc)
    assert nb.cells[0].outputs[0].text == "42\n"
    assert executor.km is None
    assert len(kernel_processes) == 2
    assert not _live(kernel_processes)


def test_kernel_that_will_not_stop_blocks_the_next_start(monkeypatch, kernel_processes):
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    _fail_start_once(monkeypatch, "post_launch", {})
    fault = _fail_shutdown(monkeypatch, times=-1)

    with pytest.raises(OSError, match="transient start failure"):
        executor.execute()
    km = executor.km
    for reset_kc in (False, True):
        with pytest.raises(OSError, match="shutdown failed"):
            executor.execute(reset_kc=reset_kc)
        assert executor.km is km
        assert len(kernel_processes) == 1
        assert _live(kernel_processes)
        assert os.path.exists(km.connection_file)
        assert not km.context.closed

    fault["remaining"] = 0
    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


def test_failed_release_drops_the_client_with_the_manager(kernel_processes):
    """A client left behind would be reused against the next manager's kernel."""
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {}

    async def broken_cleanup_resources(*args, **kwargs):
        raise OSError("cleanup failed")

    def on_notebook_start(**kwargs):
        executor.on_notebook_start = None
        seen["kc"] = executor.kc
        executor.km.cleanup_resources = broken_cleanup_resources  # type:ignore
        raise ValueError("start hook failed")

    executor.on_notebook_start = on_notebook_start
    with pytest.raises(ValueError):
        executor.execute()
    assert executor.km is None
    assert executor.kc is None
    assert not seen["kc"].channels_running
    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


def _interrupt_next_shutdown(monkeypatch):
    """Send SIGINT while the next shutdown is waiting, leaving its task unfinished."""
    real = AsyncKernelManager.shutdown_kernel
    seen: dict[str, Any] = {}

    async def interrupted_shutdown(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", real)
        seen["release"] = asyncio.Event()
        seen["task"] = asyncio.current_task()
        main = threading.main_thread().ident
        # delivered while the event loop is waiting, as Ctrl-C would be
        threading.Timer(0.5, signal.pthread_kill, (main, signal.SIGINT)).start()
        await seen["release"].wait()

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", interrupted_shutdown)
    return seen


def _resume(seen):
    """Let an abandoned shutdown, and whatever awaited it, run to completion."""

    async def resume():
        seen["release"].set()
        await seen["task"]

    run_sync(resume)()


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT to this thread")
def test_interrupt_while_stopping_keeps_the_kernel_reachable(monkeypatch, kernel_processes):
    """A real interrupt through run_sync abandons the helper before its finally."""
    executor = NotebookClient(_answer_notebook())
    executor.create_kernel_manager()
    executor.start_new_kernel()
    km = executor.km
    seen = _interrupt_next_shutdown(monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        run_sync(executor._async_cleanup_after_failed_start)()
    assert not seen["task"].done()
    assert executor.km is km
    assert executor._unstopped_km is km
    assert _live(kernel_processes)

    run_sync(executor._async_stop_unstopped_kernel)()
    assert executor.km is None
    assert not _live(kernel_processes)

    # the abandoned helper resumes later and must leave a newer manager alone
    replacement = AsyncKernelManager()
    executor.km = replacement
    cleaned = []

    async def recording_cleanup():
        cleaned.append(executor.km)

    executor._async_cleanup_kernel = recording_cleanup  # type:ignore[method-assign]

    _resume(seen)
    assert executor.km is replacement
    assert cleaned == []


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT to this thread")
@pytest.mark.parametrize("suspend_in", ["is_alive", "cleanup_resources", "stop_channels"])
def test_resumed_cleanup_leaves_a_newer_manager_alone(monkeypatch, kernel_processes, suspend_in):
    """A cleanup abandoned by an interrupt must not touch a manager created since."""
    executor = NotebookClient(_answer_notebook())

    def start():
        executor.create_kernel_manager()
        executor.start_new_kernel()
        executor.start_new_kernel_client()
        return executor.km, executor.kc

    km, kc = start()
    target = kc if suspend_in == "stop_channels" else km
    real = getattr(target, suspend_in)
    seen: dict[str, Any] = {}

    async def interrupted(*args, **kwargs):
        monkeypatch.setattr(target, suspend_in, real)
        result = await ensure_async(real(*args, **kwargs))
        seen["release"] = asyncio.Event()
        seen["task"] = asyncio.current_task()
        main = threading.main_thread().ident
        threading.Timer(0.5, signal.pthread_kill, (main, signal.SIGINT)).start()
        await seen["release"].wait()
        return result

    monkeypatch.setattr(target, suspend_in, interrupted)

    with pytest.raises(KeyboardInterrupt):
        executor._cleanup_kernel()

    newer_km, newer_kc = start()
    _resume(seen)
    assert executor.km is newer_km
    assert executor.kc is newer_kc
    assert newer_kc.channels_running
    assert len(_live(kernel_processes)) == 1

    executor._cleanup_kernel()
    kc.stop_channels()
    assert not _live(kernel_processes)


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT to this thread")
def test_resumed_stop_leaves_a_newer_stuck_kernel_recorded(monkeypatch, kernel_processes):
    import atexit

    handlers: list[Any] = []

    def unregister(function):
        handlers[:] = [handler for handler in handlers if handler != function]

    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: handlers.append(fn))
    monkeypatch.setattr(atexit, "unregister", unregister)
    nb = _answer_notebook()
    executor = NotebookClient(nb)

    def leave_a_kernel_stuck():
        _fail_start_once(monkeypatch, "post_launch", {})
        fault = _fail_shutdown(monkeypatch)
        with pytest.raises(OSError, match="transient start failure"):
            executor.execute()
        assert fault["remaining"] == 0

    leave_a_kernel_stuck()
    seen = _interrupt_next_shutdown(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        run_sync(executor._async_stop_unstopped_kernel)()
    run_sync(executor._async_stop_unstopped_kernel)()
    assert not _live(kernel_processes)

    leave_a_kernel_stuck()
    newer = executor.km
    handlers[:] = [executor._cleanup_kernel]
    _resume(seen)
    assert executor._unstopped_km is newer
    assert handlers == [executor._cleanup_kernel]

    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


def test_shutdown_that_leaves_the_kernel_running_is_reported(monkeypatch, kernel_processes):
    executor = NotebookClient(_answer_notebook())
    _fail_start_once(monkeypatch, "post_launch", {})
    _fail_shutdown(monkeypatch)
    with pytest.raises(OSError, match="transient start failure"):
        executor.execute()
    km = executor.km
    real = AsyncKernelManager.shutdown_kernel

    async def does_nothing(self, *args, **kwargs):
        pass

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", does_nothing)
    with pytest.raises(RuntimeError, match="Could not stop"):
        executor.execute()
    assert executor.km is km
    assert len(kernel_processes) == 1

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", real)
    executor.execute()
    assert not _live(kernel_processes)


def test_cancelled_shutdown_keeps_the_kernel_reachable(monkeypatch, kernel_processes):
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    _fail_start_once(monkeypatch, "post_launch", {})
    _fail_shutdown(monkeypatch, asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        executor.execute()
    assert executor.km is not None
    assert _live(kernel_processes)

    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


def test_shutdown_error_after_the_kernel_stopped_releases_the_manager(
    monkeypatch, kernel_processes
):
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    _fail_start_once(monkeypatch, "post_launch", {})
    real = AsyncKernelManager.shutdown_kernel

    async def stop_then_raise(self, *args, **kwargs):
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", real)
        await real(self, *args, **kwargs)
        raise OSError("shutdown failed")

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", stop_then_raise)

    with pytest.raises(OSError, match="transient start failure"):
        executor.execute()
    assert executor.km is None
    assert not _live(kernel_processes)
    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"


@pytest.mark.parametrize("recover", ["at_exit", "next_run"])
def test_exit_handler_stays_while_a_kernel_is_unstopped(monkeypatch, kernel_processes, recover):
    import atexit

    handlers: list[Any] = []

    def unregister(function):
        handlers[:] = [handler for handler in handlers if handler != function]

    monkeypatch.setattr(atexit, "register", lambda fn, *a, **k: handlers.append(fn))
    monkeypatch.setattr(atexit, "unregister", unregister)
    executor = NotebookClient(_answer_notebook())
    _fail_start_once(monkeypatch, "post_launch", {})
    _fail_shutdown(monkeypatch)

    with pytest.raises(OSError, match="transient start failure"):
        executor.execute()
    assert handlers == [executor._cleanup_kernel]

    if recover == "at_exit":
        handlers[0]()
    else:
        executor.execute()
        assert handlers == []
    assert not _live(kernel_processes)


def test_failed_start_cleanup_leaves_a_replacement_manager_alone(monkeypatch, kernel_processes):
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    _fail_start_once(monkeypatch, "post_launch", {})
    real = AsyncKernelManager.shutdown_kernel
    replacement = AsyncKernelManager()

    async def replace_manager(self, *args, **kwargs):
        # recorded before the first await, so an interrupt cannot lose it
        assert executor._unstopped_km is self
        monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", real)
        executor.km = replacement
        await real(self, *args, **kwargs)

    monkeypatch.setattr(AsyncKernelManager, "shutdown_kernel", replace_manager)
    cleanup = executor._async_cleanup_kernel
    cleaned = []

    async def recording_cleanup():
        cleaned.append(executor.km)
        await cleanup()

    executor._async_cleanup_kernel = recording_cleanup  # type:ignore[method-assign]

    with pytest.raises(OSError, match="transient start failure"):
        executor.execute()
    assert executor.km is replacement
    assert cleaned == []
    executor.execute()
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


def test_borrowed_manager_left_unstopped_is_stopped_before_the_next_start(
    monkeypatch, kernel_processes
):
    nb = _answer_notebook()
    km = AsyncKernelManager()
    executor = NotebookClient(nb, km=km)
    _fail_start_once(monkeypatch, "post_launch", {})
    _fail_shutdown(monkeypatch)

    with pytest.raises(OSError, match="transient start failure"):
        executor.execute(cleanup_kc=True)
    assert executor.km is km
    assert _live(kernel_processes)

    executor.execute(cleanup_kc=True)
    assert nb.cells[0].outputs[0].text == "42\n"
    assert not _live(kernel_processes)


@pytest.mark.parametrize("error_type", [OSError, asyncio.CancelledError])
def test_manager_is_forgotten_when_cleanup_fails_after_stopping(monkeypatch, error_type):
    """Cleanup may fail or be cancelled once the kernel is gone; the next run must work."""
    nb = _answer_notebook()
    executor = NotebookClient(nb)
    seen: dict[str, Any] = {}
    _fail_start_once(monkeypatch, "post_launch", seen)
    cleanup = executor._async_cleanup_kernel

    async def cleanup_then_fail():
        executor._async_cleanup_kernel = cleanup  # type:ignore[method-assign]
        await cleanup()
        raise error_type

    executor._async_cleanup_kernel = cleanup_then_fail  # type:ignore[method-assign]
    expected = OSError if error_type is OSError else asyncio.CancelledError
    try:
        with pytest.raises(expected):
            executor.execute()
        assert seen["process"].poll() is not None
        assert executor.km is None
        executor.execute()
        assert nb.cells[0].outputs[0].text == "42\n"
    finally:
        _reap(seen)


class TestExecute(NBClientTestsBase):
    """Contains test functions for execute.py"""

    maxDiff = None

    def test_constructor(self):
        NotebookClient(nbformat.v4.new_notebook())

    def test_populate_language_info(self):
        nb = nbformat.v4.new_notebook()  # Certainly has no language_info.
        executor = NotebookClient(nb, kernel_name="python")
        nb = executor.execute()
        assert "language_info" in nb.metadata

    def test_empty_path(self):
        """Can the kernel be started when the path is empty?"""
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = ""
        input_nb, output_nb = run_notebook(filename, {}, res)
        assert_notebooks_equal(input_nb, output_nb)

    @pytest.mark.xfail(
        "python3" not in KernelSpecManager().find_kernel_specs(),
        reason="requires a python3 kernelspec",
    )
    def test_empty_kernel_name(self):
        """Can kernel in nb metadata be found when an empty string is passed?

        Note: this pattern should be discouraged in practice.
        Passing in no kernel_name to NotebookClient is recommended instead.
        """
        filename = os.path.join(current_dir, "files", "UnicodePy3.ipynb")
        res = self.build_resources()
        input_nb, output_nb = run_notebook(filename, {"kernel_name": ""}, res)
        assert_notebooks_equal(input_nb, output_nb)
        with pytest.raises(TraitError):
            input_nb, output_nb = run_notebook(filename, {"kernel_name": None}, res)

    def test_disable_stdin(self):
        """Test disabling standard input"""
        filename = os.path.join(current_dir, "files", "Disable Stdin.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)
        input_nb, output_nb = run_notebook(filename, {"allow_errors": True}, res)

        # We need to special-case this particular notebook, because the
        # traceback contains machine-specific stuff like where IPython
        # is installed. It is sufficient here to just check that an error
        # was thrown, and that it was a StdinNotImplementedError
        self.assertEqual(len(output_nb["cells"]), 1)
        self.assertEqual(len(output_nb["cells"][0]["outputs"]), 1)
        output = output_nb["cells"][0]["outputs"][0]
        self.assertEqual(output["output_type"], "error")
        self.assertEqual(output["ename"], "StdinNotImplementedError")
        self.assertEqual(
            output["evalue"],
            "raw_input was called, but this frontend does not support input requests.",
        )

    def test_timeout(self):
        """Check that an error is raised when a computation times out"""
        filename = os.path.join(current_dir, "files", "Interrupt.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)

        with pytest.raises(TimeoutError) as err:
            run_notebook(filename, {"timeout": 1}, res)
        self.assertEqual(
            str(err.value.args[0]),
            """A cell timed out while it was being executed, after 1 seconds.
The message was: Cell execution timed out.
Here is a preview of the cell contents:
-------------------
while True: continue
-------------------
""",
        )

    def test_timeout_func(self):
        """Check that an error is raised when a computation times out"""
        filename = os.path.join(current_dir, "files", "Interrupt.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)

        def timeout_func(source):
            return 10

        with pytest.raises(TimeoutError):
            run_notebook(filename, {"timeout_func": timeout_func}, res)

    def test_sync_kernel_manager(self):
        nb = nbformat.v4.new_notebook()  # Certainly has no language_info.
        executor = NotebookClient(nb, kernel_name="python", kernel_manager_class=KernelManager)
        nb = executor.execute()
        assert "language_info" in nb.metadata
        with executor.setup_kernel():
            assert executor.kc is not None
            info_msg = executor.wait_for_reply(executor.kc.kernel_info())
            assert info_msg is not None
            assert "name" in info_msg["content"]["language_info"]

    @pytest.mark.flaky
    def test_kernel_death_after_timeout(self):
        """Check that an error is raised when the kernel is_alive is false after a cell timed out"""
        filename = os.path.join(current_dir, "files", "Interrupt.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)

        executor = NotebookClient(input_nb, timeout=1)

        with pytest.raises(TimeoutError):
            executor.execute()
        km = executor.create_kernel_manager()

        async def is_alive():
            return False

        km.is_alive = is_alive  # type:ignore[method-assign]
        # Will be a RuntimeError, TimeoutError, or subclass DeadKernelError
        # depending
        # on if jupyter_client or nbconvert catches the dead client first
        with pytest.raises((RuntimeError, TimeoutError)):
            input_nb, output_nb = executor.execute()

    def test_kernel_death_during_execution(self):
        """Check that an error is raised when the kernel is_alive is false during a cell
        execution.
        """
        filename = os.path.join(current_dir, "files", "Autokill.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        executor = NotebookClient(input_nb)

        with pytest.raises(RuntimeError):
            executor.execute()

    def test_allow_errors(self):
        """
        Check that conversion halts if ``allow_errors`` is False.
        """
        filename = os.path.join(current_dir, "files", "Skip Exceptions.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)
        with pytest.raises(CellExecutionError) as exc:
            run_notebook(filename, {"allow_errors": False}, res)

        assert isinstance(str(exc.value), str)
        exc_str = strip_ansi(str(exc.value))
        # FIXME: we seem to have an encoding problem on Windows
        # same check in force_raise_errors
        if not sys.platform.startswith("win"):
            assert "# üñîçø∂é" in exc_str

    def test_force_raise_errors(self):
        """
        Check that conversion halts if the ``force_raise_errors`` traitlet on
        NotebookClient is set to True.
        """
        filename = os.path.join(current_dir, "files", "Skip Exceptions with Cell Tags.ipynb")
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(filename)
        with pytest.raises(CellExecutionError) as exc:
            run_notebook(filename, {"force_raise_errors": True}, res)

        # verify CellExecutionError contents
        exc_str = strip_ansi(str(exc.value))
        # print for better debugging with captured output
        # print(exc_str)
        assert "Exception: message" in exc_str
        # FIXME: unicode handling seems to have a problem on Windows
        # same check in allow_errors
        if not sys.platform.startswith("win"):
            assert "# üñîçø∂é" in exc_str
        assert "stderr" in exc_str
        assert "stdout" in exc_str
        assert "hello\n" in exc_str
        assert "errorred\n" in exc_str
        # stricter check for stream output format
        assert "\n".join(["", "----- stdout -----", "hello", "---"]) in exc_str
        assert "\n".join(["", "----- stderr -----", "errorred", "---"]) in exc_str

    def test_reset_kernel_client(self):
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")

        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        executor = NotebookClient(
            input_nb,
            resources=self.build_resources(),
        )

        executor.execute(cleanup_kc=False)
        # we didn't ask to reset the kernel client, a new one must have been created
        kc = executor.kc
        assert kc is not None

        executor.execute(cleanup_kc=False)
        # we didn't ask to reset the kernel client, the previously created one must have been reused
        assert kc == executor.kc

        executor.execute(reset_kc=True, cleanup_kc=False)
        # we asked to reset the kernel client, the previous one must have been cleaned up,
        # a new one must have been created
        assert kc != executor.kc

    def test_cleanup_kernel_client(self):
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")

        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        executor = NotebookClient(
            input_nb,
            resources=self.build_resources(),
        )

        executor.execute()
        # we asked to cleanup the kernel client (default is True)
        assert executor.kc is None

        executor.execute(cleanup_kc=False)
        # we didn't ask to reset the kernel client
        # a new one must have been created and should still be available
        assert executor.kc is not None

    def test_custom_kernel_manager(self):
        from .fake_kernelmanager import FakeCustomKernelManager

        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")

        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        cleaned_input_nb = copy.deepcopy(input_nb)
        for cell in cleaned_input_nb.cells:
            if "execution_count" in cell:
                del cell["execution_count"]
            cell["outputs"] = []

        executor = NotebookClient(
            cleaned_input_nb,
            resources=self.build_resources(),
            kernel_manager_class=FakeCustomKernelManager,
        )

        # Override terminal size to standardise traceback format
        with modified_env({"COLUMNS": "80", "LINES": "24"}):
            executor.execute()

        expected = FakeCustomKernelManager.expected_methods.items()

        for method, call_count in expected:
            self.assertNotEqual(call_count, 0, f"{method} was called")

    def test_process_message_wrapper(self):
        outputs: list[Any] = []

        class WrappedPreProc(NotebookClient):
            def process_message(self, msg, cell, cell_index):
                result = super().process_message(msg, cell, cell_index)
                if result:
                    outputs.append(result)
                return result

        current_dir = os.path.dirname(__file__)
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")

        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        original = copy.deepcopy(input_nb)
        wpp = WrappedPreProc(input_nb)
        executed = wpp.execute()
        assert outputs == [{"name": "stdout", "output_type": "stream", "text": "Hello World\n"}]
        assert_notebooks_equal(original, executed)

    def test_execute_function(self):
        # Test the execute() convenience API
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")

        with open(filename) as f:
            input_nb = nbformat.read(f, 4)

        original = copy.deepcopy(input_nb)
        executed = execute(original, os.path.dirname(filename))
        assert_notebooks_equal(original, executed)

    def test_widgets(self):
        """Runs a test notebook with widgets and checks the widget state is saved."""
        input_file = os.path.join(current_dir, "files", "JupyterWidgets.ipynb")
        opts = {"kernel_name": "python"}
        res = self.build_resources()
        res["metadata"]["path"] = os.path.dirname(input_file)
        input_nb, output_nb = run_notebook(input_file, opts, res)

        output_data = [
            output.get("data", {}) for cell in output_nb["cells"] for output in cell["outputs"]
        ]

        model_ids = [
            data["application/vnd.jupyter.widget-view+json"]["model_id"]
            for data in output_data
            if "application/vnd.jupyter.widget-view+json" in data
        ]

        wdata = output_nb["metadata"]["widgets"]["application/vnd.jupyter.widget-state+json"]
        for k in model_ids:
            d = wdata["state"][k]
            assert "model_name" in d
            assert "model_module" in d
            assert "state" in d
        assert "version_major" in wdata
        assert "version_minor" in wdata

    def test_execution_hook(self):
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        executor, hooks = get_executor_with_hooks(nb=input_nb)
        executor.execute()
        hooks["on_cell_start"].assert_called_once()
        hooks["on_cell_execute"].assert_called_once()
        hooks["on_cell_complete"].assert_called_once()
        hooks["on_cell_executed"].assert_called_once()
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_called_once()
        hooks["on_notebook_error"].assert_not_called()

    def test_error_execution_hook_error(self):
        filename = os.path.join(current_dir, "files", "Error.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        executor, hooks = get_executor_with_hooks(nb=input_nb)
        with pytest.raises(CellExecutionError):
            executor.execute()
        hooks["on_cell_start"].assert_called_once()
        hooks["on_cell_execute"].assert_called_once()
        hooks["on_cell_complete"].assert_called_once()
        hooks["on_cell_executed"].assert_called_once()
        hooks["on_cell_error"].assert_called_once()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_called_once()
        hooks["on_notebook_error"].assert_not_called()

    def test_error_notebook_hook(self):
        filename = os.path.join(current_dir, "files", "Autokill.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        executor, hooks = get_executor_with_hooks(nb=input_nb)
        with pytest.raises(RuntimeError):
            executor.execute()
        hooks["on_cell_start"].assert_called_once()
        hooks["on_cell_execute"].assert_called_once()
        hooks["on_cell_complete"].assert_called_once()
        hooks["on_cell_executed"].assert_not_called()
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_called_once()
        hooks["on_notebook_error"].assert_called_once()

    def test_async_execution_hook(self):
        filename = os.path.join(current_dir, "files", "HelloWorld.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        executor, hooks = get_executor_with_hooks(nb=input_nb)
        executor.execute()
        hooks["on_cell_start"].assert_called_once()
        hooks["on_cell_execute"].assert_called_once()
        hooks["on_cell_complete"].assert_called_once()
        hooks["on_cell_executed"].assert_called_once()
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_called_once()
        hooks["on_notebook_error"].assert_not_called()

    def test_error_async_execution_hook(self):
        filename = os.path.join(current_dir, "files", "Error.ipynb")
        with open(filename) as f:
            input_nb = nbformat.read(f, 4)
        executor, hooks = get_executor_with_hooks(nb=input_nb)
        with pytest.raises(CellExecutionError):
            executor.execute()
        hooks["on_cell_start"].assert_called_once()
        hooks["on_cell_execute"].assert_called_once()
        hooks["on_cell_complete"].assert_called_once()
        hooks["on_cell_executed"].assert_called_once()
        hooks["on_cell_error"].assert_called_once()
        hooks["on_notebook_start"].assert_called_once()
        hooks["on_notebook_complete"].assert_called_once()
        hooks["on_notebook_error"].assert_not_called()


class TestRunCell(NBClientTestsBase):
    """Contains test functions for NotebookClient.execute_cell"""

    @prepare_cell_mocks()
    def test_idle_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # Just the exit message should be fetched
        assert message_mock.call_count == 1
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "execute_reply"},
            "parent_header": {"msg_id": "wrong_parent"},
            "content": {"name": "stdout", "text": "foo"},
        }
    )
    def test_message_for_wrong_parent(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An ignored stream followed by an idle
        assert message_mock.call_count == 2
        # Ensure no output was written
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "status",
            "header": {"msg_type": "status"},
            "content": {"execution_state": "busy"},
        }
    )
    def test_busy_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # One busy message, followed by an idle
        assert message_mock.call_count == 2
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar"},
        },
    )
    def test_deadline_exec_reply(self, executor, cell_mock, message_mock):
        # exec_reply is never received, so we expect to hit the timeout.
        async def get_msg(timeout):
            await asyncio.sleep(timeout)
            raise Empty

        executor.kc.shell_channel.get_msg = get_msg
        executor.timeout = 1

        with pytest.raises(TimeoutError):
            executor.execute_cell(cell_mock, 0)

        assert message_mock.call_count == 3
        # Ensure the output was captured
        self.assertListEqual(
            cell_mock.outputs,
            [
                {"output_type": "stream", "name": "stdout", "text": "foo"},
                {"output_type": "stream", "name": "stderr", "text": "bar"},
            ],
        )

    @prepare_cell_mocks()
    def test_deadline_iopub(self, executor, cell_mock, message_mock):
        # The shell_channel will complete, so we expect only to hit the iopub timeout.
        message_mock.side_effect = Empty()
        executor.raise_on_iopub_timeout = True

        with pytest.raises(TimeoutError):
            executor.execute_cell(cell_mock, 0)

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar"},
        },
    )
    def test_eventual_deadline_iopub(self, executor, cell_mock, message_mock):
        # Process a few messages before raising a timeout from iopub
        def message_seq(messages):
            yield from messages
            while True:
                yield Empty()

        message_mock.side_effect = message_seq(list(message_mock.side_effect)[:-1])
        executor.kc.shell_channel.get_msg = Mock(
            return_value=make_future({"parent_header": {"msg_id": executor.parent_id}})
        )
        executor.raise_on_iopub_timeout = True

        with pytest.raises(TimeoutError):
            executor.execute_cell(cell_mock, 0)

        assert message_mock.call_count >= 3
        # Ensure the output was captured
        self.assertListEqual(
            cell_mock.outputs,
            [
                {"output_type": "stream", "name": "stdout", "text": "foo"},
                {"output_type": "stream", "name": "stderr", "text": "bar"},
            ],
        )

    @prepare_cell_mocks(
        {"msg_type": "execute_input", "header": {"msg_type": "execute_input"}, "content": {}}
    )
    def test_execute_input_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # One ignored execute_input, followed by an idle
        assert message_mock.call_count == 2
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar"},
        },
    )
    def test_stream_messages(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An stdout then stderr stream followed by an idle
        assert message_mock.call_count == 3
        # Ensure the output was captured
        self.assertListEqual(
            cell_mock.outputs,
            [
                {"output_type": "stream", "name": "stdout", "text": "foo"},
                {"output_type": "stream", "name": "stderr", "text": "bar"},
            ],
        )

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "execute_reply"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {"msg_type": "clear_output", "header": {"msg_type": "clear_output"}, "content": {}},
    )
    def test_clear_output_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A stream, followed by a clear, and then an idle
        assert message_mock.call_count == 3
        # Ensure the output was cleared
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "clear_output",
            "header": {"msg_type": "clear_output"},
            "content": {"wait": True},
        },
    )
    def test_clear_output_wait_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A stream, followed by a clear, and then an idle
        assert message_mock.call_count == 3
        # Should be true without another message to trigger the clear
        self.assertTrue(executor.clear_before_next_output)
        # Ensure the output wasn't cleared yet
        assert cell_mock.outputs == [{"output_type": "stream", "name": "stdout", "text": "foo"}]

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "clear_output",
            "header": {"msg_type": "clear_output"},
            "content": {"wait": True},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar"},
        },
    )
    def test_clear_output_wait_then_message_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An stdout stream, followed by a wait clear, an stderr stream, and then an idle
        assert message_mock.call_count == 4
        # Should be false after the stderr message
        assert not executor.clear_before_next_output
        # Ensure the output wasn't cleared yet
        assert cell_mock.outputs == [{"output_type": "stream", "name": "stderr", "text": "bar"}]

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo"},
        },
        {
            "msg_type": "clear_output",
            "header": {"msg_type": "clear_output"},
            "content": {"wait": True},
        },
        {
            "msg_type": "update_display_data",
            "header": {"msg_type": "update_display_data"},
            "content": {"metadata": {"metafoo": "metabar"}, "data": {"foo": "bar"}},
        },
    )
    def test_clear_output_wait_then_update_display_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An stdout stream, followed by a wait clear, an stderr stream, and then an idle
        assert message_mock.call_count == 4
        # Should be false after the stderr message
        assert executor.clear_before_next_output
        # Ensure the output wasn't cleared yet because update_display doesn't add outputs
        assert cell_mock.outputs == [{"output_type": "stream", "name": "stdout", "text": "foo"}]

    @prepare_cell_mocks(
        {
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            "content": {"execution_count": 42},
        }
    )
    def test_execution_count_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An execution count followed by an idle
        assert message_mock.call_count == 2
        assert cell_mock.execution_count == 42
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            "content": {"execution_count": 42},
        }
    )
    def test_execution_count_message_ignored_on_override(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0, execution_count=21)
        # An execution count followed by an idle
        assert message_mock.call_count == 2
        assert cell_mock.execution_count == 21
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"execution_count": 42, "name": "stdout", "text": "foo"},
        }
    )
    def test_execution_count_with_stream_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An execution count followed by an idle
        assert message_mock.call_count == 2
        assert cell_mock.execution_count == 42
        # Should also consume the message stream
        assert cell_mock.outputs == [{"output_type": "stream", "name": "stdout", "text": "foo"}]

    @prepare_cell_mocks(
        {
            "msg_type": "comm",
            "header": {"msg_type": "comm"},
            "content": {"comm_id": "foobar", "data": {"state": {"foo": "bar"}}},
        }
    )
    def test_widget_comm_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A comm message without buffer info followed by an idle
        assert message_mock.call_count == 2
        self.assertEqual(executor.widget_state, {"foobar": {"foo": "bar"}})
        # Buffers should still be empty
        assert not executor.widget_buffers
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "comm",
            "header": {"msg_type": "comm"},
            "buffers": [b"123"],
            "content": {
                "comm_id": "foobar",
                "data": {"state": {"foo": "bar"}, "buffer_paths": [["path"]]},
            },
        }
    )
    def test_widget_comm_buffer_message_single(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A comm message with buffer info followed by an idle
        assert message_mock.call_count == 2
        assert executor.widget_state == {"foobar": {"foo": "bar"}}
        assert executor.widget_buffers == {
            "foobar": {("path",): {"data": "MTIz", "encoding": "base64", "path": ["path"]}}
        }
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "comm",
            "header": {"msg_type": "comm"},
            "buffers": [b"123"],
            "content": {
                "comm_id": "foobar",
                "data": {"state": {"foo": "bar"}, "buffer_paths": [["path"]]},
            },
        },
        {
            "msg_type": "comm",
            "header": {"msg_type": "comm"},
            "buffers": [b"123"],
            "content": {
                "comm_id": "foobar",
                "data": {"state": {"foo2": "bar2"}, "buffer_paths": [["path2"]]},
            },
        },
    )
    def test_widget_comm_buffer_messages(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A comm message with buffer info followed by an idle
        assert message_mock.call_count == 3
        assert executor.widget_state == {"foobar": {"foo": "bar", "foo2": "bar2"}}
        assert executor.widget_buffers == {
            "foobar": {
                ("path",): {"data": "MTIz", "encoding": "base64", "path": ["path"]},
                ("path2",): {"data": "MTIz", "encoding": "base64", "path": ["path2"]},
            }
        }
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "comm",
            "header": {"msg_type": "comm"},
            "content": {
                "comm_id": "foobar",
                # No 'state'
                "data": {"foo": "bar"},
            },
        }
    )
    def test_unknown_comm_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An unknown comm message followed by an idle
        assert message_mock.call_count == 2
        # Widget states should be empty as the message has the wrong shape
        assert not executor.widget_state
        assert not executor.widget_buffers
        # Ensure no outputs were generated
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        {
            "msg_type": "execute_result",
            "header": {"msg_type": "execute_result"},
            "content": {
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
                "execution_count": 42,
            },
        }
    )
    def test_execute_result_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An execute followed by an idle
        assert message_mock.call_count == 2
        assert cell_mock.execution_count == 42
        # Should generate an associated message
        assert cell_mock.outputs == [
            {
                "output_type": "execute_result",
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
                "execution_count": 42,
            }
        ]
        # No display id was provided
        assert not executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "execute_result",
            "header": {"msg_type": "execute_result"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
                "execution_count": 42,
            },
        }
    )
    def test_execute_result_with_display_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An execute followed by an idle
        assert message_mock.call_count == 2
        assert cell_mock.execution_count == 42
        # Should generate an associated message
        assert cell_mock.outputs == [
            {
                "output_type": "execute_result",
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
                "execution_count": 42,
            }
        ]
        assert "foobar" in executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {"metadata": {"metafoo": "metabar"}, "data": {"foo": "bar"}},
        }
    )
    def test_display_data_without_id_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A display followed by an idle
        assert message_mock.call_count == 2
        # Should generate an associated message
        assert cell_mock.outputs == [
            {
                "output_type": "display_data",
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
            }
        ]
        # No display id was provided
        assert not executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
            },
        }
    )
    def test_display_data_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A display followed by an idle
        assert message_mock.call_count == 2
        # Should generate an associated message
        assert cell_mock.outputs == [
            {
                "output_type": "display_data",
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
            }
        ]
        assert "foobar" in executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
            },
        },
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar_other"},
                "metadata": {"metafoo_other": "metabar_other"},
                "data": {"foo": "bar_other"},
            },
        },
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
        },
    )
    def test_display_data_same_id_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A display followed by an idle
        assert message_mock.call_count == 4
        # Original output should be manipulated and a copy of the second now
        assert cell_mock.outputs == [
            {
                "output_type": "display_data",
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
            {
                "output_type": "display_data",
                "metadata": {"metafoo_other": "metabar_other"},
                "data": {"foo": "bar_other"},
            },
            {
                "output_type": "display_data",
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
        ]
        assert "foobar" in executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "update_display_data",
            "header": {"msg_type": "update_display_data"},
            "content": {"metadata": {"metafoo": "metabar"}, "data": {"foo": "bar"}},
        }
    )
    def test_update_display_data_without_id_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An update followed by an idle
        assert message_mock.call_count == 2
        # Display updates don't create any outputs
        assert cell_mock.outputs == []
        # No display id was provided
        assert not executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
        },
        {
            "msg_type": "update_display_data",
            "header": {"msg_type": "update_display_data"},
            "content": {
                "transient": {"display_id": "foobar2"},
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
        },
    )
    def test_update_display_data_mismatch_id_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An update followed by an idle
        assert message_mock.call_count == 3
        # Display updates don't create any outputs
        assert cell_mock.outputs == [
            {
                "output_type": "display_data",
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            }
        ]
        assert "foobar" in executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "display_data",
            "header": {"msg_type": "display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo": "metabar"},
                "data": {"foo": "bar"},
            },
        },
        {
            "msg_type": "update_display_data",
            "header": {"msg_type": "update_display_data"},
            "content": {
                "transient": {"display_id": "foobar"},
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            },
        },
    )
    def test_update_display_data_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # A display followed by an update then an idle
        assert message_mock.call_count == 3
        # Original output should be manipulated
        assert cell_mock.outputs == [
            {
                "output_type": "display_data",
                "metadata": {"metafoo2": "metabar2"},
                "data": {"foo": "bar2", "baz": "foobarbaz"},
            }
        ]
        assert "foobar" in executor._display_id_map

    @prepare_cell_mocks(
        {
            "msg_type": "error",
            "header": {"msg_type": "error"},
            "content": {"ename": "foo", "evalue": "bar", "traceback": ["Boom"]},
        }
    )
    def test_error_message(self, executor, cell_mock, message_mock):
        executor.execute_cell(cell_mock, 0)
        # An error followed by an idle
        assert message_mock.call_count == 2
        # Should also consume the message stream
        assert cell_mock.outputs == [
            {"output_type": "error", "ename": "foo", "evalue": "bar", "traceback": ["Boom"]}
        ]

    @prepare_cell_mocks(
        {
            "msg_type": "error",
            "header": {"msg_type": "error"},
            "content": {"ename": "foo", "evalue": "bar", "traceback": ["Boom"]},
        },
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        },
    )
    def test_error_and_error_status_messages(self, executor, cell_mock, message_mock):
        with self.assertRaises(CellExecutionError):
            executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 2
        # Cell outputs should still be copied
        assert cell_mock.outputs == [
            {"output_type": "error", "ename": "foo", "evalue": "bar", "traceback": ["Boom"]}
        ]

    @prepare_cell_mocks(
        {
            "msg_type": "error",
            "header": {"msg_type": "error"},
            "content": {"ename": "foo", "evalue": "bar", "traceback": ["Boom"]},
        },
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # OK
            "content": {"status": "ok"},
        },
    )
    def test_error_message_only(self, executor, cell_mock, message_mock):
        # Should NOT raise
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 2
        # Should also consume the message stream
        assert cell_mock.outputs == [
            {"output_type": "error", "ename": "foo", "evalue": "bar", "traceback": ["Boom"]}
        ]

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        }
    )
    def test_allow_errors(self, executor, cell_mock, message_mock):
        executor.allow_errors = True
        # Should NOT raise
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 1
        # Should also consume the message stream
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error", "ename": "NotImplementedError"},
        }
    )
    def test_allow_error_names(self, executor, cell_mock, message_mock):
        executor.allow_error_names = ["NotImplementedError"]
        # Should NOT raise
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 1
        # Should also consume the message stream
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        }
    )
    def test_raises_exception_tag(self, executor, cell_mock, message_mock):
        cell_mock.metadata["tags"] = ["raises-exception"]
        # Should NOT raise
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 1
        # Should also consume the message stream
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        }
    )
    def test_non_code_cell(self, executor, cell_mock, message_mock):
        cell_mock = NotebookNode(source='"foo" = "bar"', metadata={}, cell_type="raw", outputs=[])
        # Should NOT raise nor execute any code
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 0
        # Should also consume the message stream
        assert cell_mock.outputs == []

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        }
    )
    def test_no_source(self, executor, cell_mock, message_mock):
        cell_mock = NotebookNode(
            # Stripped source is empty
            source="     ",
            metadata={},
            cell_type="code",
            outputs=[],
        )
        # Should NOT raise nor execute any code
        executor.execute_cell(cell_mock, 0)

        # An error followed by an idle
        assert message_mock.call_count == 0
        # Should also consume the message stream
        assert cell_mock.outputs == []

    @prepare_cell_mocks()
    def test_cell_hooks(self, executor, cell_mock, message_mock):
        executor, hooks = get_executor_with_hooks(executor=executor)
        executor.execute_cell(cell_mock, 0)
        hooks["on_cell_start"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_execute"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_complete"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_executed"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_OK
        )
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_not_called()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()

    @prepare_cell_mocks(
        {
            "msg_type": "error",
            "header": {"msg_type": "error"},
            "content": {"ename": "foo", "evalue": "bar", "traceback": ["Boom"]},
        },
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        },
    )
    def test_error_cell_hooks(self, executor, cell_mock, message_mock):
        executor, hooks = get_executor_with_hooks(executor=executor)
        with self.assertRaises(CellExecutionError):
            executor.execute_cell(cell_mock, 0)
        hooks["on_cell_start"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_execute"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_complete"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_executed"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_ERROR
        )
        hooks["on_cell_error"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_ERROR
        )
        hooks["on_notebook_start"].assert_not_called()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()

    @prepare_cell_mocks(
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        }
    )
    def test_non_code_cell_hooks(self, executor, cell_mock, message_mock):
        cell_mock = NotebookNode(source='"foo" = "bar"', metadata={}, cell_type="raw", outputs=[])
        executor, hooks = get_executor_with_hooks(executor=executor)
        executor.execute_cell(cell_mock, 0)
        hooks["on_cell_start"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_execute"].assert_not_called()
        hooks["on_cell_complete"].assert_not_called()
        hooks["on_cell_executed"].assert_not_called()
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_not_called()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()

    @prepare_cell_mocks()
    def test_async_cell_hooks(self, executor, cell_mock, message_mock):
        executor, hooks = get_executor_with_hooks(executor=executor, async_hooks=True)
        executor.execute_cell(cell_mock, 0)
        hooks["on_cell_start"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_execute"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_complete"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_executed"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_OK
        )
        hooks["on_cell_error"].assert_not_called()
        hooks["on_notebook_start"].assert_not_called()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()

    @prepare_cell_mocks(
        {
            "msg_type": "error",
            "header": {"msg_type": "error"},
            "content": {"ename": "foo", "evalue": "bar", "traceback": ["Boom"]},
        },
        reply_msg={
            "msg_type": "execute_reply",
            "header": {"msg_type": "execute_reply"},
            # ERROR
            "content": {"status": "error"},
        },
    )
    def test_error_async_cell_hooks(self, executor, cell_mock, message_mock):
        executor, hooks = get_executor_with_hooks(executor=executor, async_hooks=True)
        with self.assertRaises(CellExecutionError):
            executor.execute_cell(cell_mock, 0)
        hooks["on_cell_start"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_execute"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_complete"].assert_called_once_with(cell=cell_mock, cell_index=0)
        hooks["on_cell_executed"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_ERROR
        )
        hooks["on_cell_error"].assert_called_once_with(
            cell=cell_mock, cell_index=0, execute_reply=EXECUTE_REPLY_ERROR
        )
        hooks["on_notebook_start"].assert_not_called()
        hooks["on_notebook_complete"].assert_not_called()
        hooks["on_notebook_error"].assert_not_called()

    @prepare_cell_mocks(
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo1"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar1"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stdout", "text": "foo2"},
        },
        {
            "msg_type": "stream",
            "header": {"msg_type": "stream"},
            "content": {"name": "stderr", "text": "bar2"},
        },
    )
    def test_coalesce_streams(self, executor, cell_mock, message_mock):
        executor.coalesce_streams = True
        executor.execute_cell(cell_mock, 0)

        assert cell_mock.outputs == [
            {"output_type": "stream", "name": "stdout", "text": "foo1foo2"},
            {"output_type": "stream", "name": "stderr", "text": "bar1bar2"},
        ]
