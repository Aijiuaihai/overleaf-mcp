import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from overleaf_mcp.tools.format import check_formatting, format_file, format_snippet


def _messy() -> str:
    return (Path(__file__).resolve().parents[1] / "fixtures" / "messy.tex").read_text()


def test_format_snippet_returns_install_hint_when_missing(
    has_latexindent: bool,
) -> None:
    if has_latexindent:
        pytest.skip("latexindent present; cannot test missing-binary path")
    r = format_snippet(_messy())
    assert r.ok is False
    assert "latexindent" in (r.suggestion or "")


def test_format_snippet_formats_messy_input(has_latexindent: bool) -> None:
    if not has_latexindent:
        pytest.skip("latexindent not installed")
    r = format_snippet(_messy())
    assert r.ok is True
    assert len(r.data["formatted"]) > 0


def test_check_formatting_does_not_modify_disk(
    tmp_path: Path, has_latexindent: bool
) -> None:
    if not has_latexindent:
        pytest.skip("latexindent not installed")
    target = tmp_path / "m.tex"
    target.write_text(_messy())
    before = target.read_text()
    r = check_formatting(tmp_path, "m.tex")
    assert r.ok is True
    assert target.read_text() == before


def test_format_file_modifies_disk(
    tmp_path: Path, has_latexindent: bool
) -> None:
    if not has_latexindent:
        pytest.skip("latexindent not installed")
    target = tmp_path / "m.tex"
    target.write_text(_messy())
    r = format_file(tmp_path, "m.tex")
    assert r.ok is True


def test_format_file_refuses_empty_formatter_output(tmp_path, monkeypatch):
    from overleaf_mcp.tools import format as formatter

    target = tmp_path / "m.tex"
    original = _messy()
    target.write_text(original)
    monkeypatch.setattr(formatter, "detect_capabilities",
                        lambda: {"latexindent": SimpleNamespace(available=True)})
    monkeypatch.setattr(formatter, "_run_latexindent", lambda _: "")
    result = format_file(tmp_path, target.name)
    assert not result.ok
    assert target.read_text() == original


def test_formatter_uses_private_log_and_preserves_concurrent_edit(tmp_path, monkeypatch):
    from overleaf_mcp.tools import format as formatter

    target = tmp_path / "main.tex"
    target.write_text("original")
    monkeypatch.setattr(formatter, "detect_capabilities",
                        lambda: {"latexindent": SimpleNamespace(available=True)})
    scratch_paths = []

    def run(command, *, cwd, **kwargs):
        assert command[:2] == ["latexindent", "-g"]
        log, source = map(Path, command[2:])
        assert cwd == log.parent == source.parent and cwd != tmp_path
        assert source.read_text() == "original"
        log.write_text("formatter log")
        scratch_paths.append(log)
        target.write_text("concurrent edit")
        return subprocess.CompletedProcess(command, 0, stdout="formatted")

    monkeypatch.setattr(formatter.subprocess, "run", run)
    result = format_file(tmp_path, target.name)
    assert not result.ok and "changed while latexindent ran" in result.error
    assert target.read_text() == "concurrent edit"
    assert scratch_paths and not scratch_paths[0].exists()
    assert list(tmp_path.iterdir()) == [target]


def test_formatter_timeout_is_structured_for_all_entry_points(tmp_path, monkeypatch):
    from overleaf_mcp.tools import format as formatter

    target = tmp_path / "main.tex"
    target.write_text("original")
    monkeypatch.setattr(formatter, "detect_capabilities",
                        lambda: {"latexindent": SimpleNamespace(available=True)})

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(formatter.subprocess, "run", timeout)
    for result in (
        format_file(tmp_path, target.name), check_formatting(tmp_path, target.name), format_snippet("original"),
    ):
        assert not result.ok and "timed out" in result.error
    assert target.read_text() == "original"


def test_format_cleans_staged_file_if_atomic_replace_fails(tmp_path, monkeypatch):
    from overleaf_mcp.tools import format as formatter
    from overleaf_mcp.tools import sync_files

    target = tmp_path / "main.tex"
    target.write_text("original")
    monkeypatch.setattr(formatter, "detect_capabilities",
                        lambda: {"latexindent": SimpleNamespace(available=True)})
    monkeypatch.setattr(formatter, "_run_latexindent", lambda _: "formatted")

    def failed_replace(*args, **kwargs):
        raise OSError("fixture write failure")

    monkeypatch.setattr(sync_files.os, "replace", failed_replace)
    result = format_file(tmp_path, target.name)
    assert not result.ok and "fixture write failure" in result.error
    assert target.read_text() == "original"
    assert list(tmp_path.iterdir()) == [target]
