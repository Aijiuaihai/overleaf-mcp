from pathlib import Path

import pytest

from overleaf_mcp.tools.compile import compile_file


def test_returns_install_hint_when_latexmk_missing(
    tmp_path: Path, has_latexmk: bool
) -> None:
    if has_latexmk:
        pytest.skip("latexmk present")
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}hi\\end{document}\n"
    )
    r = compile_file(tmp_path, "main.tex")
    assert r.ok is False
    assert "latexmk" in (r.suggestion or "").lower() or "tex live" in (r.suggestion or "").lower()


def test_compiles_trivial_document(tmp_path: Path, has_latexmk: bool) -> None:
    if not has_latexmk:
        pytest.skip("latexmk not installed")
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}hello\\end{document}\n"
    )
    r = compile_file(tmp_path, "main.tex")
    assert r.ok is True
    assert r.data["success"] is True
    assert r.data["pdf_path"].endswith(".pdf")
    assert (tmp_path / r.data["pdf_path"]).exists()


def test_returns_parsed_errors_for_broken_document(
    tmp_path: Path, has_latexmk: bool
) -> None:
    if not has_latexmk:
        pytest.skip("latexmk not installed")
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}\\undefinedthing\\end{document}\n"
    )
    r = compile_file(tmp_path, "main.tex")
    assert r.ok is True
    assert r.data["success"] is False
    assert len(r.data["errors"]) > 0
    assert any(e["kind"] == "undefined_control_sequence" for e in r.data["errors"])


@pytest.mark.parametrize("engine, binary", [("xelatex", "xelatex"), ("lualatex", "lualatex")])
def test_compiles_with_selected_engine(tmp_path, has_latexmk, engine, binary):
    from shutil import which

    if not has_latexmk or not which(binary):
        pytest.skip(f"requires latexmk and {binary}")
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\\begin{document}hello\\end{document}\n"
    )
    (tmp_path / ".latexmkrc").write_text('die "unexpected project rc";')
    result = compile_file(tmp_path, "main.tex", engine)
    assert result.ok and result.data["success"], result
    assert (tmp_path / result.data["pdf_path"]).read_bytes().startswith(b"%PDF")
    assert {"xelatex": "XeTeX", "lualatex": "Lua"}[engine] in result.data["raw_log"]


def test_compile_timeout_is_structured_and_cleans_build_directory(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from overleaf_mcp.tools import compile as compiler

    (tmp_path / "main.tex").write_text("source")
    monkeypatch.setattr(compiler, "detect_capabilities", lambda: {"latexmk": SimpleNamespace(available=True)})

    def timeout(command, **kwargs):
        assert "-norc" in command and "-no-shell-escape" in command and "-pdf" in command
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(compiler.subprocess, "run", timeout)
    result = compile_file(tmp_path, "main.tex")
    assert not result.ok and "timed out" in result.error
    assert list((tmp_path / ".build").iterdir()) == []
