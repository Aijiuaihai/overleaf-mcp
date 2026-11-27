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
    out = root / "out.zip"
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
    out = root / "out.zip"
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


def test_export_rejects_outside_paths_and_symlinked_parents(tmp_path):
    root = tmp_path / "paper"
    root.mkdir()
    destination = tmp_path / "outside.zip"
    destination.write_bytes(b"outside file")
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    assert not export_overleaf_zip(root, destination).ok
    assert not export_overleaf_zip(root, Path("../outside.zip")).ok
    assert not export_overleaf_zip(root, Path("link/outside.zip")).ok
    assert destination.read_bytes() == b"outside file"


def test_export_atomic_commit_never_follows_swapped_output_symlink(tmp_path, monkeypatch):
    from overleaf_mcp.tools import zip_bridge

    root = tmp_path / "paper"
    root.mkdir()
    (root / "main.tex").write_bytes(b"tex")
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"preserve")
    target = root / "export.zip"
    target.write_bytes(b"old export")
    original = zipfile.ZipFile

    def swap_output(*args, **kwargs):
        target.unlink()
        target.symlink_to(outside)
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(zip_bridge.zipfile, "ZipFile", swap_output)
        result = export_overleaf_zip(root, target)
    assert not result.ok and "changed" in result.error
    assert outside.read_bytes() == b"preserve"
    assert not list(root.glob(".overleaf-tmp-*"))


def test_import_checks_full_expanded_size_before_opening_any_member(tmp_path, monkeypatch):
    from overleaf_mcp.tools import sync_files

    root = tmp_path / "paper"
    root.mkdir()
    source = tmp_path / "incoming.zip"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("short.tex", b"abc")
        archive.writestr("large.tex", b"a" * 100)
    monkeypatch.setattr(sync_files, "MAX_PROJECT_BYTES", 32)
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *a, **k: _unexpected_decompression())
    result = import_overleaf_zip(root, source)
    assert not result.ok and "expanded size limit" in result.error
    assert list(root.iterdir()) == []


def _unexpected_decompression():
    raise AssertionError("ZIP entry opened before validating the total size")


def test_relative_import_uses_workspace_archive_before_working_directory(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(tmp_path)
    for directory, content in ((project, "project archive"), (tmp_path, "working directory archive")):
        with zipfile.ZipFile(directory / "backup.zip", "w") as archive:
            archive.writestr("main.tex", content)

    result = import_overleaf_zip(project, Path("backup.zip"))

    assert result.ok, result
    assert (project / "main.tex").read_text() == "project archive"


def test_relative_import_rejects_archive_outside_workspace(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    with zipfile.ZipFile(tmp_path / "backup.zip", "w") as archive:
        archive.writestr("main.tex", "outside archive")

    result = import_overleaf_zip(project, Path("../backup.zip"))

    assert not result.ok
    assert not (project / "main.tex").exists()
