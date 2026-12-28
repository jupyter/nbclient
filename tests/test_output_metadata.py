"""Tests for output metadata handling."""

from nbformat.v4 import new_code_cell, new_notebook

from nbclient import NotebookClient


def _display_msg(msg_type, data, metadata, display_id="display-id"):
    """Build a minimal iopub output message."""
    return {
        "header": {"msg_type": msg_type},
        "msg_type": msg_type,
        "content": {
            "data": data,
            "metadata": metadata,
            "transient": {"display_id": display_id},
        },
        "parent_header": {"msg_id": "msg-id"},
    }


def test_update_display_data_with_none_metadata_is_normalized():
    nb = new_notebook(cells=[new_code_cell("1")])
    client = NotebookClient(nb)
    client.clear_before_next_output = False

    client.process_message(
        _display_msg("display_data", {"text/plain": "before"}, {}), nb.cells[0], 0
    )
    client.process_message(
        _display_msg("update_display_data", {"text/plain": "after"}, None), nb.cells[0], 0
    )

    output = nb.cells[0].outputs[0]
    assert output["data"] == {"text/plain": "after"}
    assert output["metadata"] == {}


def test_display_data_with_none_metadata_is_normalized():
    nb = new_notebook(cells=[new_code_cell("1")])
    client = NotebookClient(nb)
    client.clear_before_next_output = False

    client.process_message(
        _display_msg("display_data", {"text/plain": "value"}, None), nb.cells[0], 0
    )

    assert nb.cells[0].outputs[0]["metadata"] == {}
