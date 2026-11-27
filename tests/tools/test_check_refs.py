from pathlib import Path

from overleaf_mcp.tools.check_refs import find_unused_labels_and_refs


def test_detects_dangling_unused_label_and_unused_bib(tmp_path: Path):
    (tmp_path / "main.tex").write_text(
        "\\label{sec:intro}\n"
        "\\label{sec:orphan}\n"
        "See \\ref{sec:intro} and \\ref{sec:missing}.\n"
        "Cited: \\cite{used}.\n"
        "\\bibliography{refs}\n"
    )
    (tmp_path / "refs.bib").write_text(
        "@article{used,title={A}}\n@article{unused,title={B}}\n"
    )
    r = find_unused_labels_and_refs(tmp_path)
    assert r.ok is True
    codes = {f["code"] for f in r.data}
    assert {"REF_DANGLING", "LABEL_UNUSED", "BIB_UNUSED"} <= codes


def test_reference_check_ignores_comments_and_accepts_optional_citations(tmp_path):
    (tmp_path / "main.tex").write_text(
        "% \\ref{hidden} \\label{hidden} \\cite{only-commented}\n"
        "\\\\% \\ref{hidden-after-linebreak}\n"
        "\\% \\ref{visible}\n"
        "\\cite[p. 5]{first}\n"
        "\\autocite[see][p. 9]{second, third}\n"
        "\\parencite% comment after command\n"
        "[p. 10]{fourth}\n"
    )
    (tmp_path / "refs.bib").write_text(
        "".join(f"@article{{{key},title={{A}}}}\n" for key in ("first", "second", "third", "fourth", "only-commented"))
    )
    result = find_unused_labels_and_refs(tmp_path)
    assert result.ok
    findings = result.data
    assert [(row["code"], row["line"]) for row in findings] == [("REF_DANGLING", 3), ("BIB_UNUSED", 5)]
    assert "visible" in findings[0]["message"]
    assert "only-commented" in findings[1]["message"]
