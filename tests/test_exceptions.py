"""Tests for nbclient.exceptions."""

from __future__ import annotations

import nbformat

from nbclient.exceptions import CellTimeoutError


def test_timeout_error_long_cell_preview_joins_lines():
    """Cells with >=11 lines should render newline-joined preview lines, not list reprs."""
    lines = [f"line_{i} = {i}" for i in range(1, 13)]
    cell = nbformat.v4.new_code_cell("\n".join(lines))

    err = CellTimeoutError.error_from_timeout_and_cell("timed out", 5, cell)
    expected_preview = "\n".join(lines[:5]) + "\n...\n" + "\n".join(lines[-5:])

    assert expected_preview in str(err)
    assert "['line_1 = 1'" not in str(err)


def test_timeout_error_short_cell_preview():
    """Cells with <11 lines should include the full cell source."""
    cell = nbformat.v4.new_code_cell("x = 1\ny = 2")
    err = CellTimeoutError.error_from_timeout_and_cell("timed out", 5, cell)
    assert "x = 1\ny = 2" in str(err)
