"""Read small PDFs through Open WebUI's own PDFLoader and pin what it returns.

Two pypdf releases are pinned: 6.21.4, which upstream 0.14.3 selects, and
7.2.0, the package's override. Where they differ, the case names both results
in CHANGED, so a difference is recorded rather than hidden.

The loader's bytes are the pristine 0.14.3 files, bound by hash. Only
`open_webui.env` is replaced, because importing it configures the service.

OPEN_WEBUI_PRIVATE_SITE  folder whose pypdf is tested (a built package's
                         private library folder); a wrong version then fails.
                         Without it, an unpinned pypdf skips the tests.
"""
import datetime as dt
import hashlib
import importlib
import logging
import os
import sys
import tempfile
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = next((p for p in (REPO_ROOT / "tools/fixtures/open-webui-household", Path(__file__).resolve().parent)
                 if (p / "open-webui-0.14.3-pristine-pdf-loader.py").exists()), None)
CONSTRAINTS = REPO_ROOT / "packages/open-webui/open-webui-private-constraints.txt"
SOURCES = {
    "base": ("open-webui-0.14.3-pristine-loader-base.py", "0c04089f5f8217a00b2832dfb1c13840e9179b5f091a618ee8aa22c804e6b68a"),
    "pdf": ("open-webui-0.14.3-pristine-pdf-loader.py", "cadd7ec89c4e6fc017fe3b35bba30e6f4777d0d959ca41fd10ef11043f019cd9"),
}
PINNED = ("6.21.4", "7.2.0")
TOO_MANY_BYTES = "PDF content is too large after decompression"
TOO_MANY_CHARS = "PDF extracted text exceeds limit"

PRIVATE_SITE = os.environ.get("OPEN_WEBUI_PRIVATE_SITE")
if PRIVATE_SITE:
    sys.path.insert(0, PRIVATE_SITE)
try:
    import pydantic  # noqa: F401  (the loader's Document model)
    import pypdf
except ImportError as error:
    if PRIVATE_SITE:
        raise
    raise unittest.SkipTest(f"the PDF loader's libraries are not installed: {error}")
VERSION = pypdf.__version__


def load_pdf_module():
    """Import the pristine loader with only its settings module replaced."""
    env = types.ModuleType("open_webui.env")
    env.PDF_LOADER_MAX_CONTENT_BYTES = env.PDF_LOADER_MAX_TEXT_CHARS = None
    env.RAPIDOCR_PARAMS = {}
    modules = {name: types.ModuleType(name) for name in ("open_webui", "open_webui.retrieval", "open_webui.retrieval.loaders")}
    modules["open_webui.env"] = env
    with mock.patch.dict(sys.modules, modules):
        for name, (filename, digest) in SOURCES.items():
            data = (FIXTURES / filename).read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise AssertionError(f"{filename} is not the pristine 0.14.3 source")
            module = types.ModuleType(f"open_webui.retrieval.loaders.{name}")
            sys.modules[module.__name__] = module
            exec(compile(data, filename, "exec"), module.__dict__)
    return module


class Pdf:
    """A minimal PDF writer: enough to state each case exactly."""

    def __init__(self):
        self.objects = [b"", b""]  # 1 catalog, 2 page tree
        self.pages, self.catalog, self.info = [], b"", None

    def add(self, body, stream=None):
        if stream is not None:
            packed = zlib.compress(stream)
            body = b"<< %s /Filter /FlateDecode /Length %d >>\nstream\n%s\nendstream" % (body, len(packed), packed)
        self.objects.append(body)
        return len(self.objects)

    def font(self, name=b"Helvetica", encoding=b"/Encoding /WinAnsiEncoding"):
        return self.add(b"<< /Type /Font /Subtype /Type1 /BaseFont /%s %s >>" % (name, encoding))

    def page(self, content, fonts, xobjects=b""):
        content_id = self.add(b"", content)
        names = b" ".join(b"/F%d %d 0 R" % pair for pair in enumerate(fonts, 1))
        self.pages.append(self.add(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
                                   b"/Resources << /Font << %s >> /XObject << %s >> >> >>" % (content_id, names, xobjects)))

    def data(self):
        self.objects[0] = b"<< /Type /Catalog /Pages 2 0 R %s >>" % self.catalog
        self.objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (
            len(self.pages), b" ".join(b"%d 0 R" % page for page in self.pages))
        out, offsets = b"%PDF-1.7\n", []
        for number, body in enumerate(self.objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
        start = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1)
        out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        info = b"/Info %d 0 R " % self.info if self.info else b""
        return out + b"trailer\n<< /Size %d /Root 1 0 R %s>>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets) + 1, info, start)


def text_pdf(*contents, name=b"Helvetica", encoding=b"/Encoding /WinAnsiEncoding"):
    document = Pdf()
    font = document.font(name, encoding)
    for content in contents:
        document.page(content, [font])
    return document


def lines(*texts):
    return b"BT /F1 12 Tf 14 TL 72 760 Td " + b" ".join(b"(%s) Tj T*" % text for text in texts) + b" ET"


def cells(*texts):
    """A table row as ReportLab writes it: one text object per cell, each ending with T*."""
    return b"\n".join(b"BT 1 0 0 1 %d 700 Tm /F1 10 Tf 12 TL (%s) Tj T* ET" % (72 + 90 * n, text) for n, text in enumerate(texts))


# name -> (page content, font, the text both versions return)
SAME = {
    "paragraph": (lines(b"The valve was repaired on 3 April.", b"Water use fell by 12.5%."), b"Helvetica",
                  "The valve was repaired on 3 April.\nWater use fell by 12.5%."),
    "accents and quotes": (lines(rb"\223Good enough,\224 said the caf\351\227owner \200 5."), b"Helvetica",
                           "“Good enough,” said the café—owner € 5."),
    "word gap in an array": (b"BT /F1 12 Tf 72 760 Td [(Total) -400 (due)] TJ ET", b"Helvetica", "Total due"),
    "rotated note": (b"BT /F1 12 Tf 0 1 -1 0 300 300 Tm (Margin note) Tj ET", b"Helvetica", "Margin note"),
}
# name -> (page content, font, text from 6.21.4, text from 7.2.0)
CHANGED = {
    "table row": (cells(b"Item", b"Qty", b"Total"), b"Helvetica", "Item\nQty\nTotal", "Item Qty Total"),
    # Six points of character spacing; the second string starts exactly where the first one ends.
    "letter-spaced word": (b"BT /F1 12 Tf 6 Tc 72 760 Td (S) Tj 14.004 0 Td (MALL) Tj ET", b"Helvetica", "S MALL", "SMALL"),
    # Ten points of word spacing, as justified lines use; again there is no real gap.
    "word-spaced line": (b"BT /F1 12 Tf 10 Tw 72 760 Td (a figure can find w) Tj 137.38 0 Td (ater) Tj ET",
                         b"Helvetica", "a figure can find w ater", "a figure can find water"),
    "Symbol space and fraction bar": (b"BT /F1 12 Tf 72 760 Td (a b \\244) Tj ET", b"Symbol",
                                      "\u03b1\u00a0\u03b2\u00a0\u2215", "\u03b1 \u03b2 \u2044"),
    "ZapfDingbats space and brackets": (b"BT /F1 12 Tf 72 760 Td (4 \\200x\\201) Tj ET", b"ZapfDingbats",
                                        "\u2714\u00a0\uf8d7\u2758\uf8d8", "\u2714 \u2768\u2758\u2769"),
}


@unittest.skipIf(FIXTURES is None, "the pristine loader fixtures are not present")
@unittest.skipIf(VERSION not in PINNED and not PRIVATE_SITE, f"pypdf {VERSION} is not a pinned version")
class PdfLoaderTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.pdf = load_pdf_module()
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.path = Path(directory.name) / "case.pdf"
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        cls.addClassCleanup(logging.disable, previous)

    def load(self, document, mode="page", max_bytes=None, max_chars=None):
        self.path.write_bytes(document.data())
        with mock.patch.multiple(self.pdf, PDF_LOADER_MAX_CONTENT_BYTES=max_bytes, PDF_LOADER_MAX_TEXT_CHARS=max_chars):
            return self.pdf.PDFLoader(self.path, mode=mode).load()

    def texts(self, document, **options):
        return [result.page_content for result in self.load(document, **options)]

    def labels(self, document):
        return [result.metadata["page_label"] for result in self.load(document)]

    def by_version(self, old, new):
        return old if VERSION == "6.21.4" else new

    def test_version_under_test(self):
        self.assertIn(VERSION, PINNED)
        if PRIVATE_SITE and CONSTRAINTS.exists():
            self.assertIn(f"pypdf=={VERSION}", CONSTRAINTS.read_text().splitlines())

    def test_text_that_both_versions_agree_on(self):
        for name, (content, font, expected) in SAME.items():
            with self.subTest(name):
                self.assertEqual(self.texts(text_pdf(content, name=font)), [expected])

    def test_text_that_changed(self):
        for name, (content, font, old, new) in CHANGED.items():
            with self.subTest(name):
                encoding = b"" if font in (b"Symbol", b"ZapfDingbats") else b"/Encoding /WinAnsiEncoding"
                self.assertNotEqual(old, new)
                self.assertEqual(self.texts(text_pdf(content, name=font, encoding=encoding)), [self.by_version(old, new)])

    def test_modes(self):
        document = text_pdf(lines(b"First page"), b"", lines(b"Third page"))
        self.assertEqual(self.texts(document), ["First page", "", "Third page"])
        self.assertEqual([d.metadata["page"] for d in self.load(document)], [0, 1, 2])
        single, = self.load(document, mode="single")
        self.assertEqual(single.page_content, "First page\n\f\n\fThird page")
        self.assertEqual(single.metadata["total_pages"], 3)
        self.assertNotIn("page_label", single.metadata)

    def test_form_objects(self):
        document = Pdf()
        font = document.font()
        fonts = b"/Resources << /Font << /F1 %d 0 R >> " % font
        inner = document.add(b"/Type /XObject /Subtype /Form /BBox [0 0 595 842] " + fonts + b">>",
                             b"BT /F1 9 Tf 72 780 Td (1 Example Street) Tj ET")
        outer = document.add(b"/Type /XObject /Subtype /Form /BBox [0 0 595 842] " + fonts + b"/XObject << /Fm2 %d 0 R >> >>" % inner,
                             b"BT /F1 14 Tf 72 800 Td (Example Household) Tj ET /Fm2 Do")
        for number in (1, 2):
            document.page(b"/Fm1 Do " + lines(b"Sheet %d" % number), [font], b"/Fm1 %d 0 R" % outer)
        self.assertEqual(self.texts(document), [f"Example Household\n1 Example Street\nSheet {n}" for n in (1, 2)])

    def test_filled_form_field_is_not_extracted(self):
        document = text_pdf(lines(b"Full name:"))
        field = document.add(b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (name) /V (Zoe Example) /Rect [150 700 350 720] >>")
        document.catalog = b"/AcroForm << /Fields [%d 0 R] >>" % field
        page = document.pages[0] - 1
        document.objects[page] = document.objects[page][:-2] + b"/Annots [%d 0 R] >>" % field
        self.assertEqual(self.texts(document), ["Full name:"])

    def test_page_labels(self):
        document = text_pdf(*[lines(b"p")] * 7)
        self.assertEqual(self.labels(document), list("1234567"))
        document.catalog = b"/PageLabels << /Nums [0 << /S /r >> 2 << /S /D >> 4 << /P (A-) /S /D /St 7 >> 6 << /S /A >>] >>"
        self.assertEqual(self.labels(document), ["i", "ii", "1", "2", "A-7", "A-8", "A"])

    def test_page_labels_split_over_a_number_tree(self):
        """Pages 2 and 3 lie between the /Limits of the two branches."""
        document = text_pdf(*[lines(b"p")] * 6)
        document.catalog = (b"/PageLabels << /Kids [<< /Limits [0 1] /Nums [0 << /S /r >> 1 << /S /D /St 10 >>] >> "
                            b"<< /Limits [4 4] /Nums [4 << /S /A >>] >>] >>")
        self.assertEqual(self.labels(document), self.by_version(["i", "10", "3", "4", "A", "6"], ["i", "10", "11", "12", "A", "B"]))

    def test_document_information(self):
        document = text_pdf(lines(b"p"))
        document.info = document.add(
            b"<< /Title <FEFF005A006F00EB> /Author ( Zo\353 Example ) /Producer (Example Writer 1) /Pages 7 /Trapped /False "
            b"/CreationDate (D:20260403091500+02'00') /ModDate (last week) >>")
        self.assertEqual(self.load(document)[0].metadata, {
            "title": "Zoë", "author": "Zoë Example", "producer": "Example Writer 1", "creator": "PyPDF", "pages": "7",
            "trapped": "/False", "creationdate": dt.datetime(2026, 4, 3, 9, 15, tzinfo=dt.timezone(dt.timedelta(hours=2))).isoformat(),
            "moddate": "last week", "source": str(self.path), "total_pages": 1, "page": 0, "page_label": "1"})
        self.assertEqual(self.load(text_pdf(lines(b"p")))[0].metadata, {
            "producer": "PyPDF", "creator": "PyPDF", "creationdate": "", "source": str(self.path),
            "total_pages": 1, "page": 0, "page_label": "1"})

    def test_document_information_in_utf8(self):
        """PDF 2.0 allows UTF-8 text strings that start with a byte order mark."""
        document = text_pdf(lines(b"p"))
        document.info = document.add(b"<< /Title (\xef\xbb\xbfZo\xc3\xab) >>")
        self.assertEqual(self.load(document)[0].metadata["title"], self.by_version("ï»¿ZoÃ«", "Zoë"))

    def test_byte_limit_covers_the_whole_file(self):
        contents = lines(b"First page"), lines(b"Second page")
        document, size = text_pdf(*contents), sum(map(len, contents))
        self.assertEqual(self.texts(document, max_bytes=size), ["First page", "Second page"])
        with self.assertRaisesRegex(ValueError, TOO_MANY_BYTES):
            self.load(document, max_bytes=size - 1)

    def test_byte_limit_stops_a_small_file_that_unpacks_large(self):
        document = text_pdf(lines(b"Small") + b" " * 5_000_000)
        self.assertLess(len(document.data()), 10_000)
        self.assertEqual(self.texts(document), ["Small"])
        with self.assertRaisesRegex(ValueError, TOO_MANY_BYTES):
            self.load(document, max_bytes=1_000_000)

    def test_byte_limit_drops_an_oversized_form_object(self):
        """Both versions skip the form's text without an error; only the page's own content is refused."""
        document = Pdf()
        font = document.font()
        form = document.add(b"/Type /XObject /Subtype /Form /BBox [0 0 595 842] /Resources << /Font << /F1 %d 0 R >> >>" % font,
                            lines(b"In the form") + b" " * 50_000)
        document.page(b"/Fm1 Do", [font], b"/Fm1 %d 0 R" % form)
        self.assertEqual(self.texts(document, max_bytes=60_000), ["In the form"])
        self.assertEqual(self.texts(document, max_bytes=10_000), [""])

    def test_byte_limit_and_an_embedded_font(self):
        """7.2.0 unpacks an embedded Type 1 font that has no /Encoding even when /ToUnicode maps it."""
        document = Pdf()
        program = document.add(b"", b"%!PS-AdobeFont-1.0\n/Encoding 256 array\ndup 65 /A put\nreadonly def\neexec\n" + b"0" * 20_000)
        cmap = document.add(b"", b"1 begincodespacerange <00> <FF> endcodespacerange\n1 beginbfchar\n<41> <0041>\nendbfchar\n")
        font = document.font(b"ABCDEF+Example", b"/ToUnicode %d 0 R /FontDescriptor << /Type /FontDescriptor "
                             b"/FontName /ABCDEF+Example /Flags 4 /FontFile %d 0 R >>" % (cmap, program))
        document.page(lines(b"A"), [font])
        self.assertEqual(self.texts(document), ["A"])
        self.assertEqual(self.texts(document, max_bytes=30_000), ["A"])
        if VERSION == "6.21.4":
            self.assertEqual(self.texts(document, max_bytes=10_000), ["A"])
        else:
            with self.assertRaisesRegex(ValueError, TOO_MANY_BYTES):
                self.load(document, max_bytes=10_000)

    def test_character_limit_covers_the_whole_file(self):
        document = text_pdf(b"BT /F1 12 Tf 72 760 Td (abcde) Tj ET", b"BT /F1 12 Tf 72 760 Td (fghij) Tj ET")
        self.assertEqual(self.texts(document, max_chars=10), ["abcde", "fghij"])
        with self.assertRaisesRegex(ValueError, TOO_MANY_CHARS):
            self.load(document, max_chars=9)

    def test_character_limit_applies_to_a_form_object(self):
        document = Pdf()
        font = document.font()
        form = document.add(b"/Type /XObject /Subtype /Form /BBox [0 0 595 842] /Resources << /Font << /F1 %d 0 R >> >>" % font,
                            b"BT /F1 12 Tf 72 760 Td (%s) Tj ET" % (b"x" * 5_000))
        document.page(b"/Fm1 Do", [font], b"/Fm1 %d 0 R" % form)
        self.assertEqual(self.texts(document, max_chars=6_000), ["x" * 5_000])
        with self.assertRaisesRegex(ValueError, TOO_MANY_CHARS):
            self.load(document, max_chars=1_000)


if __name__ == "__main__":
    unittest.main()
