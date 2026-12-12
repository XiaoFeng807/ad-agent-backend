"""Check relative links in the published guide, including case on Windows."""
from pathlib import Path
import posixpath
import re
import unittest
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def prose(page):
    text = page.read_text(encoding="utf-8-sig")
    return re.sub(r"^```[^\n]*\n.*?^```\s*$", "", text, flags=re.M | re.S)


def links(page):
    for href in re.findall(r"\]\(([^)\n]+)\)", prose(page)):
        url = urlsplit(href)
        if not url.scheme and not url.netloc:
            yield unquote(url.path), unquote(url.fragment)


def anchors(page):
    for heading in re.findall(r"^#{1,6} +(.+)$", prose(page), re.M):
        yield re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")


class PublishedDocsTests(unittest.TestCase):
    def test_local_links_and_sections(self):
        for page in PAGES:
            for filename, fragment in links(page):
                with self.subTest(page=page.relative_to(ROOT), href=filename, fragment=fragment):
                    item = page
                    if filename:
                        target = posixpath.normpath(posixpath.join(page.parent.relative_to(ROOT).as_posix(), filename))
                        self.assertFalse(target.startswith(("../", "/")))
                        item = ROOT
                        for part in target.split("/"):
                            self.assertIn(part, {child.name for child in item.iterdir()})
                            item = item / part
                    if fragment and item.suffix == ".md":
                        self.assertIn(fragment, set(anchors(item)))

    def test_showcase_images_are_referenced(self):
        gallery = ROOT / "docs/showcase"
        images = {p.resolve() for p in gallery.glob("*.png")}
        referenced = {(page.parent / name).resolve() for page in PAGES
                      for name, _ in links(page) if name.endswith(".png")}
        self.assertTrue(images)
        self.assertEqual(images, images & referenced)

    def test_machine_inputs_stay_outside_docs(self):
        extensions = {".json", ".jsonl", ".tsv", ".csv", ".sql", ".sqlite3", ".db", ".log"}
        self.assertEqual([], [p.relative_to(ROOT) for p in (ROOT / "docs").rglob("*")
                              if p.is_file() and p.suffix.lower() in extensions])
