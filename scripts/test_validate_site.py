"""Regression tests for the public artifact contract."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import validate_site as site


class SiteValidationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in site.PUBLIC:
            shutil.copyfile(site.ROOT / name, self.root / name)
        self.html = self.root / "index.html"
        patcher = patch.object(site, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def insert_html(self, fragment):
        content = self.html.read_text(encoding="utf-8")
        self.html.write_text(content.replace("</body>", fragment + "</body>"), encoding="utf-8")

    def test_valid_site(self):
        site.validate()

    def test_duplicate_attributes(self):
        content = self.html.read_text(encoding="utf-8")
        self.html.write_text(content.replace('id="projects"', 'id="wrong" ID="projects"'),
                             encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "duplicate attribute"):
            site.validate()

    def test_encoded_host_attribute(self):
        for fragment in ('<a href="https://stats&#46;ox0.uk/">Metrics</a>',
                         '<a href="https://stats%2eox0.uk/">Metrics</a>'):
            with self.subTest(fragment=fragment):
                original = self.html.read_text(encoding="utf-8")
                self.insert_html(fragment)
                with self.assertRaisesRegex(SystemExit, "operations host in HTML attribute"):
                    site.validate()
                self.html.write_text(original, encoding="utf-8")

    def test_encoded_host_text(self):
        self.insert_html("<p>stats&#46;ox0.uk</p>")
        with self.assertRaisesRegex(SystemExit, "operations host in HTML text"):
            site.validate()

    def test_split_host_text(self):
        self.insert_html("<p>stats<span>&#46;</span>ox0.uk</p>")
        with self.assertRaisesRegex(SystemExit, "operations host in HTML text"):
            site.validate()

    def test_decoded_display_attributes(self):
        for fragment in ('<input type="button" value="&#44032;">',
                         '<span aria-label="&#44032;">English</span>'):
            with self.subTest(fragment=fragment):
                original = self.html.read_text(encoding="utf-8")
                self.insert_html(fragment)
                with self.assertRaisesRegex(SystemExit, "invalid public attribute characters"):
                    site.validate()
                self.html.write_text(original, encoding="utf-8")

    def test_extended_hangul_decoded_text_and_attributes(self):
        original = self.html.read_text(encoding="utf-8")
        for char in ("&#xA960;", "&#xD7B0;", "&#xFFA1;", "&#x302E;", "&#x3200;", "&#x3260;"):
            for fragment in ("<p>" + char + "</p>", '<span aria-label="' + char + '">English</span>'):
                with self.subTest(fragment=fragment):
                    self.html.write_text(original, encoding="utf-8")
                    self.insert_html(fragment)
                    with self.assertRaisesRegex(SystemExit, "invalid public (text|attribute) characters"):
                        site.validate()

    def test_non_latin_display_not_structural_attributes(self):
        original = self.html.read_text(encoding="utf-8")
        for char in ("&#x4E2D;", "&#x0416;", "&#x03B1;", "&#x3042;", "&#x0627;"):
            for fragment in ("<p>" + char + "</p>", '<span title="' + char + '">English</span>',
                             '<meta name="description" content="' + char + '">'):
                with self.subTest(fragment=fragment):
                    self.html.write_text(original, encoding="utf-8")
                    self.insert_html(fragment)
                    with self.assertRaisesRegex(SystemExit, "invalid public (text|attribute) characters"):
                        site.validate()
        self.html.write_text(original, encoding="utf-8")
        self.insert_html('<a href="https://example.org/&#x4E2D;">Caf&#233; — notes</a>')
        site.validate()

    def test_boolean_href(self):
        self.insert_html("<a href>Invalid</a>")
        with self.assertRaisesRegex(SystemExit, "unsupported navigation"):
            site.validate()

    def test_sitemap_dtd(self):
        path = self.root / "sitemap.xml"
        xml = path.read_text(encoding="utf-8")
        path.write_text(xml.replace("<urlset", "<!DOCTYPE urlset>\n<urlset"), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "sitemap DTD"):
            site.validate()

    def test_stage_only_public_files(self):
        (self.root / "README.md").write_text("not public", encoding="utf-8")
        stage = self.root / "output"
        with patch("sys.argv", ["validate_site.py", "--stage", str(stage)]):
            site.main()
        self.assertEqual({path.name for path in stage.iterdir()}, set(site.PUBLIC))
        for name in site.PUBLIC:
            self.assertEqual((stage / name).read_bytes(), (self.root / name).read_bytes())


if __name__ == "__main__":
    unittest.main()
