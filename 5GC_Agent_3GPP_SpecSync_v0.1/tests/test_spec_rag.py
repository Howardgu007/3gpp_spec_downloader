import json
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape
from zipfile import ZipFile

from ingestion.download_specs import SpecVersion, load_json, manifest_path, sha256, spec_dir, write_json
from spec_rag.__main__ import index_version, main, search_version
from spec_rag.index import open_index, replace_clauses

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def paragraph(text: str, style="Normal") -> str:
    return (
        f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
        f'<w:r><w:t>{escape(text)}</w:t></w:r></w:p>'
    )


def synthetic_docx(path: Path, revision: str):
    body = (
        paragraph("4.0 Registration contents", "TOC1")
        + paragraph("4.2.2.2.2 General Registration", "SpecHeading")
        + paragraph(f"The UE sends a Registration Request. Fixture marker: {revision}.")
        + paragraph("1 Example of a numbered body line")
        + "<w:tbl><w:tr><w:tc>" + paragraph("AMF context") + "</w:tc></w:tr></w:tbl>"
        + paragraph("4.2.2.3.1 General Deregistration", "Heading2")
        + paragraph("The network releases the UE registration context.")
    )
    with ZipFile(path, "w") as docx:
        docx.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
        docx.writestr(
            "word/styles.xml",
            f'<w:styles xmlns:w="{W}">'
            '<w:style w:type="paragraph" w:styleId="SpecHeading"><w:name w:val="heading 1"/>'
            '</w:style></w:styles>',
        )


class RagTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.spec = "23.502"

    def prepare_version(self, version: str, code: str, revision: str) -> Path:
        destination = self.root / "data" / "raw" / "3gpp" / self.spec / version / "extracted"
        destination.mkdir(parents=True)
        filename = f"23502-{code}.zip"
        document = destination / f"23502-{code}.docx"
        synthetic_docx(document, revision)
        manifest_file = manifest_path(self.root)
        manifest = load_json(manifest_file, {"specifications": {}})
        manifest["specifications"][f"{self.spec}@{version}"] = {
            "status": "complete",
            "filename": filename,
            "source_url": spec_dir(self.spec) + filename,
            "extracted_path": destination.relative_to(self.root).as_posix(),
            "files": [{"path": document.name, "bytes": document.stat().st_size, "sha256": sha256(document)}],
        }
        write_json(manifest_file, manifest)
        return document

    def test_command_line_indexes_and_returns_numbered_citations(self):
        document = self.prepare_version("17.15.0", "hf0", "Alpha")
        args = ["--root", str(self.root)]
        pinned = ["--spec", self.spec, "--version", "17.15.0"]
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(args + ["index"] + pinned), 0)
        self.assertEqual(json.loads(output.getvalue())["clauses"], 2)

        for query in ("registration request", "4.2.2.2.2"):
            with self.subTest(query=query):
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(args + ["search"] + pinned + ["--query", query]), 0)
                first = json.loads(output.getvalue())["hits"][0]
                self.assertEqual((first["spec_id"], first["release"], first["version"], first["clause"]),
                                 ("23.502", 17, "17.15.0", "4.2.2.2.2"))
                self.assertEqual(first["document_sha256"], sha256(document))
                self.assertEqual(first["source_url"], spec_dir(self.spec) + "23502-hf0.zip")
                self.assertIn("Registration Request", first["excerpt"])

        table = search_version(self.root, self.spec, "17.15.0", "AMF context", 4)
        self.assertEqual(table[0]["clause"], "4.2.2.2.2")
        self.assertEqual(search_version(self.root, self.spec, "17.15.0", "4.0", 4), [])

    def test_reindex_preserves_other_versions_and_does_not_duplicate(self):
        self.prepare_version("17.15.0", "hf0", "Alpha")
        self.prepare_version("17.16.0", "hg0", "Beta")
        for version in ("17.15.0", "17.16.0", "17.15.0"):
            self.assertEqual(index_version(self.root, self.spec, version)["clauses"], 2)
        for version, marker in (("17.15.0", "Alpha"), ("17.16.0", "Beta")):
            hits = search_version(self.root, self.spec, version, "registration request", 5)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["version"], version)
            self.assertIn(marker, hits[0]["excerpt"])

    def test_keyword_search_promotes_exact_title_when_bm25_favors_mentions(self):
        version = "17.15.0"
        entry = SpecVersion(self.spec, version, "23502-hf0.zip", spec_dir(self.spec) + "23502-hf0.zip")
        source = (self.spec, entry.release, version, entry.source_url, "23502-hf0.docx", "a" * 64)
        exact = ("General Registration", "The UE may use either access. " * 180, "4.2.2.2.2", *source)
        mentions = [
            (f"Registration variant {i}", "The general registration request applies. " * 4, f"4.8.{i}", *source)
            for i in range(1, 8)
        ]
        with closing(open_index(self.root)) as conn, conn:
            replace_clauses(conn, entry, [exact, *mentions])

        hits = search_version(self.root, self.spec, version, "  GENERAL   registration  ", 5)
        self.assertEqual(hits[0]["clause"], exact[2])
        self.assertEqual(len(hits), 5)
        other_query = search_version(self.root, self.spec, version, "registration request", 5)
        self.assertEqual(len(other_query), 5)
        self.assertNotIn(exact[2], [hit["clause"] for hit in other_query])

    def test_failed_refresh_keeps_the_previous_version_searchable(self):
        document = self.prepare_version("17.15.0", "hf0", "Alpha")
        index_version(self.root, self.spec, "17.15.0")
        document.write_bytes(b"untrusted replacement")
        with self.assertRaisesRegex(ValueError, "do not match"):
            index_version(self.root, self.spec, "17.15.0")
        hits = search_version(self.root, self.spec, "17.15.0", "registration request", 5)
        self.assertIn("Alpha", hits[0]["excerpt"])
