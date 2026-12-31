"""Regression: detect the output cap when a fast writer exits between polls."""

from tools.auto import executor


def test_fast_runaway_output_still_reports_output_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "_MAX_OUTPUT_FILE_BYTES", 2 * 1024 * 1024)
    result = executor.Executor(base_dir=tmp_path, timeout_sec=10)._execute(
        "yes", cwd=tmp_path, task_id="fast-output-cap")

    assert not result.timed_out
    assert result.exit_code != 0
    assert "command killed: its output passed" in result.stderr
