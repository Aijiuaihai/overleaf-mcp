import zipfile
from pathlib import Path

from overleaf_mcp.tools.zip_bridge import export_overleaf_zip, import_overleaf_zip


def test_import_extracts_files(tmp_path: Path):
    zip_path = tmp_path / "in.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("main.tex", "\\documentclass{article}\n")
        zf.writestr("refs.bib", "@article{a,title={x}}\n")
    root = tmp_path / "root"
    root.mkdir()
    r = import_overleaf_zip(root, zip_path)
    assert r.ok is True
    assert "documentclass" in (root / "main.tex").read_text()
    assert "@article" in (root / "refs.bib").read_text()


def test_import_rejects_zip_slip(tmp_path: Path):
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../evil.tex", "bad")
    root = tmp_path / "root"
    root.mkdir()
    r = import_overleaf_zip(root, zip_path)
    assert r.ok is False


def test_import_rejects_absolute_path(tmp_path: Path):
    zip_path = tmp_path / "abs.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("/etc/passwd", "bad")
    root = tmp_path / "root"
    root.mkdir()
    r = import_overleaf_zip(root, zip_path)
    assert r.ok is False


def test_export_creates_zip(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tex").write_text("hi")
    (root / "chapters").mkdir()
    (root / "chapters" / "intro.tex").write_text("intro")
    out = tmp_path / "out.zip"
    r = export_overleaf_zip(root, out)
    assert r.ok is True
    assert out.exists()
    with zipfile.ZipFile(out) as zf:
        names = sorted(zf.namelist())
    assert "main.tex" in names
    assert "chapters/intro.tex" in names


def test_export_excludes_git_build_and_venv(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tex").write_text("hi")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("x")
    (root / ".build").mkdir()
    (root / ".build" / "main.aux").write_text("x")
    (root / ".venv").mkdir()
    (root / ".venv" / "x").write_text("x")
    out = tmp_path / "out.zip"
    r = export_overleaf_zip(root, out)
    assert r.ok is True
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
    assert not any(n.startswith(".git/") for n in names)
    assert not any(n.startswith(".build/") for n in names)
    assert not any(n.startswith(".venv/") for n in names)


def test_export_excludes_cookie_ignore_and_linked_files(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    cookie = root / "session.data"
    cookie.write_bytes(b"private")
    (root / ".olauth").write_bytes(b"private")
    (root / "link.tex").symlink_to(cookie)
    (root / "notes.md").write_text("local")
    (root / ".overleafignore").write_text("notes.md\n!session.data\n")
    (root / "main.tex").write_text("paper")
    output = root / "export.zip"
    output.write_bytes(b"old export")
    assert export_overleaf_zip(root, output, str(cookie)).ok
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == ["main.tex"]


def test_import_excludes_private_paths_even_with_explicit_overwrite(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    incoming = tmp_path / "paper.zip"
    protected = [".olauth", "custom.auth", ".overleaf-sync/state.json", ".git/config", ".overleafignore"]
    (root / ".olauth").write_bytes(b"existing fixture")
    (root / "custom.auth").write_bytes(b"configured fixture")
    with zipfile.ZipFile(incoming, "w") as zf:
        for path in protected:
            zf.writestr(path, b"replacement")
        zf.writestr("sections/intro.tex", b"intro")
        zf.writestr("empty/", b"")

    result = import_overleaf_zip(root, incoming, str(root / "custom.auth"), overwrite=True)
    assert result.ok and result.data["files_extracted"] == 1
    assert (root / "sections/intro.tex").read_bytes() == b"intro"
    assert (root / "empty").is_dir()
    assert (root / ".olauth").read_bytes() == b"existing fixture"
    assert (root / "custom.auth").read_bytes() == b"configured fixture"
    assert all(not (root / path).exists() for path in protected[2:])


def test_zip_import_conflict_is_detected_before_any_file_is_written(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tex").write_bytes(b"local")
    incoming = tmp_path / "paper.zip"
    with zipfile.ZipFile(incoming, "w") as zf:
        zf.writestr("new.tex", b"new")
        zf.writestr("main.tex", b"remote")

    result = import_overleaf_zip(root, incoming)
    assert not result.ok
    assert result.data["conflicts"] == [{"path": "main.tex", "state": "existing_file_differs"}]
    assert (root / "main.tex").read_bytes() == b"local"
    assert not (root / "new.tex").exists()
    assert import_overleaf_zip(root, incoming, overwrite=True).ok
    assert (root / "main.tex").read_bytes() == b"remote"


def test_zip_export_refuses_to_overwrite_configured_cookie(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    cookie = tmp_path / "external.session"
    cookie.write_bytes(b"synthetic cookie")
    assert not export_overleaf_zip(root, cookie, str(cookie)).ok
    assert cookie.read_bytes() == b"synthetic cookie"
