"""Offline tests for bookpair.py: temp folders, fake EPUBs, no network."""

import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import bookpair  # noqa: E402

OPF = """<?xml version="1.0"?><package><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator></metadata></package>"""


class BookPair(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        bookpair.AUDIO_DIR = self.tmp / "audiobooks"
        bookpair.EBOOK_DIR = self.tmp / "ebooks"
        bookpair.STATE = self.tmp / "config" / "bookpair.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def epub(self, rel, title, author, name=None):
        d = bookpair.EBOOK_DIR / rel
        d.mkdir(parents=True, exist_ok=True)
        p = d / (name or f"{d.name}.epub")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("mimetype", "application/epub+zip")
            z.writestr("OEBPS/content.opf", OPF.format(title=title, author=author))
        return p

    def audio(self, rel, title=None, authors=None):
        d = bookpair.AUDIO_DIR / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{d.name}.m4b").write_bytes(b"audio")
        if title:
            (d / "metadata.json").write_text(json.dumps({"title": title, "authors": authors or []}))
        return d

    def test_chaptarr_pair_is_hardlinked_and_ebook_hidden(self):
        e = self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        a = self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        self.assertEqual(bookpair.pair_once(), 1)
        t = a / "How to Love Better.epub"
        self.assertEqual(os.stat(t).st_ino, os.stat(e).st_ino)
        self.assertTrue((e.parent / ".ignore").exists())
        self.assertEqual(bookpair.pair_once(), 0)  # idempotent

    def test_shelfmark_subtitle_name_and_middle_name_author(self):
        # Shelfmark writes ':' as '_'; Chaptarr filed the audio under 'Arthur Doyle' with the full name in metadata.json
        self.epub("Arthur Conan Doyle/A Study in Scarlet_ A Sherlock Holmes Mystery",
                  "A Study in Scarlet: A Sherlock Holmes Mystery", "Doyle, Arthur Conan")
        a = self.audio("Arthur Doyle/Sherlock Holmes/01 - A Study in Scarlet", "A Study in Scarlet",
                       ["Arthur Conan Doyle"])
        self.assertEqual(bookpair.pair_once(), 1)
        self.assertTrue((a / "01 - A Study in Scarlet.epub").exists())

    def test_different_book_or_author_is_not_paired(self):
        self.epub("Yung Pueblo/Lighter", "Lighter", "Yung Pueblo")
        self.epub("Someone Else/How to Love Better", "How to Love Better", "Someone Else")
        self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        self.assertEqual(bookpair.pair_once(), 0)
        self.assertFalse(list((bookpair.AUDIO_DIR / "Yung Pueblo/How to Love Better").glob("*.epub")))

    def test_ambiguous_match_is_left_alone(self):
        self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        self.audio("Yung Pueblo/How to Love Better (Unabridged)", "How to Love Better", ["Yung Pueblo"])
        self.assertEqual(bookpair.pair_once(), 0)

    def test_audiobook_with_its_own_epub_is_not_touched(self):
        self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        a = self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        (a / "companion.epub").write_bytes(b"theirs")
        self.assertEqual(bookpair.pair_once(), 0)
        self.assertFalse((a / "How to Love Better.epub").exists())

    def test_replaced_ebook_is_relinked_but_a_foreign_one_is_kept(self):
        e = self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        a = self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        bookpair.pair_once()
        e.unlink()  # a Chaptarr upgrade: same name, new file
        e = self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        self.assertEqual(bookpair.pair_once(), 1)
        self.assertEqual(os.stat(a / "How to Love Better.epub").st_ino, os.stat(e).st_ino)

    def test_existing_hardlink_made_by_hand_is_adopted(self):
        e = self.epub("Yung Pueblo/How to Love Better", "How to Love Better", "Yung Pueblo")
        a = self.audio("Yung Pueblo/How to Love Better", "How to Love Better", ["Yung Pueblo"])
        os.link(e, a / "How to Love Better.epub")
        self.assertEqual(bookpair.pair_once(), 0)
        self.assertTrue((e.parent / ".ignore").exists())
        self.assertIn(str(a / "How to Love Better.epub"), json.loads(bookpair.STATE.read_text()))

    def test_main_title(self):
        self.assertEqual(bookpair.main_title("How to Love Better: The Path"), "howtolovebetter")
        self.assertEqual(bookpair.main_title("How to Love Better_ The Path"), "howtolovebetter")
        self.assertEqual(bookpair.main_title("01 - A Study in Scarlet"), "astudyinscarlet")


if __name__ == "__main__":
    unittest.main()
