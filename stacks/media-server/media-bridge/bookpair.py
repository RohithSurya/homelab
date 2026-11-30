"""Pair each ebook with its audiobook in Audiobookshelf, so the two are ONE library item.

Why: AudioBooth's Read Along (pages follow the narration) and BookBridge's audio <-> ebook position
sync both work on an ABS item that holds the audio files AND the EPUB. Chaptarr and Shelfmark put
the two formats in separate libraries (data/media/audiobooks/... and data/media/ebooks/...), so
every book with both would otherwise be two items with two unrelated positions.

What it does, every BOOKPAIR_INTERVAL seconds:
- finds ebook folders (an .epub directly inside) and audiobook folders (audio files directly inside);
- matches them by author + main title (the part before a ":" subtitle), read from the EPUB's own
  OPF metadata and from the metadata.json Chaptarr writes for ABS, falling back to folder names;
  an ebook that matches more than one audiobook (or the reverse) is skipped -- never guessed;
- HARDLINKS the EPUB into the audiobook folder as "<folder name>.epub" (same disk: no extra space;
  never a copy -- across filesystems it is skipped) and writes ".ignore" into the ebook folder, so
  ABS hides the duplicate ebook-only item (ABS's scanner skips a folder holding a ".ignore" file);
- re-links when the ebook file is replaced (a Chaptarr upgrade gives it a new inode).
It never deletes or overwrites anything it did not create itself (tracked in config/bookpair.json).
Log tag [bookpair].
"""

import json
import os
import pathlib
import re
import time
import unicodedata
import zipfile

from common import clog

ROOT = pathlib.Path(os.environ.get("BOOKPAIR_ROOT", "/data/media"))
AUDIO_DIR = ROOT / "audiobooks"
EBOOK_DIR = ROOT / "ebooks"
INTERVAL = int(os.environ.get("BOOKPAIR_INTERVAL", "900"))
STATE = pathlib.Path(os.environ.get("BOOKPAIR_STATE", "/config/bookpair.json"))
AUDIO_EXT = (".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wav", ".wma")


def log(msg):
    clog("bookpair", msg)


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", s)


def main_title(t):
    """'How to Love Better: The Path to ...' -> 'How to Love Better'; also drops a leading '01 - '
    (Chaptarr's series position) and a Shelfmark '_' stand-in for ':'."""
    t = re.sub(r"^\s*\d+(\.\d+)?\s*-\s*", "", t or "")
    t = re.split(r"\s*[:_]\s+|\s+-\s+", t, maxsplit=1)[0]
    return _norm(t)


def author_keys(name):
    """Comparable forms of an author: full name ('Last, First' turned around) and surname."""
    name = (name or "").strip()
    if "," in name:
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}"
    words = [w for w in re.split(r"[\s.]+", name) if w]
    keys = {_norm(name)} if name else set()
    if words:
        keys.add("~" + _norm(words[-1]))  # surname: 'Arthur Doyle' and 'Arthur Conan Doyle' agree
    return keys


def epub_meta(path):
    """(title, [authors]) from the EPUB's OPF, or (None, [])."""
    try:
        with zipfile.ZipFile(path) as z:
            opf = next((n for n in z.namelist() if n.lower().endswith(".opf")), None)
            if not opf:
                return None, []
            t = z.read(opf).decode("utf-8", "ignore")
    except (OSError, zipfile.BadZipFile, KeyError):
        return None, []
    title = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", t, re.S)
    authors = re.findall(r"<dc:creator[^>]*>(.*?)</dc:creator>", t, re.S)
    return (title.group(1).strip() if title else None), [a.strip() for a in authors]


def audio_meta(folder):
    """(title, [authors]) from the ABS metadata.json Chaptarr writes, else ({}, [])."""
    f = folder / "metadata.json"
    try:
        d = json.loads(f.read_text())
        return d.get("title"), list(d.get("authors") or [])
    except (OSError, ValueError):
        return None, []


def _top_author(folder, root):
    rel = folder.relative_to(root).parts
    return rel[0] if len(rel) > 1 else None


def books(root, want):
    """Folders under root holding `want` files directly: [(folder, file or None)]."""
    out = []
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        hits = sorted(f for f in filenames if f.lower().endswith(want) and not f.startswith("."))
        if hits:
            out.append((pathlib.Path(dirpath), hits))
    return out


def keyset(title, authors, folder, root):
    """Match keys: (main title, author key) for every author form we know."""
    t = main_title(title or folder.name)
    names = list(authors) or [_top_author(folder, root) or ""]
    if _top_author(folder, root):
        names.append(_top_author(folder, root))
    return {(t, a) for n in names for a in author_keys(n)} if t else set()


def _load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save(state):
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
        os.replace(tmp, STATE)
    except OSError as e:
        log(f"(warn) state not saved: {e}")


def _link(src, dst):
    """Hardlink src at dst (replacing only a link we made earlier). False across filesystems."""
    tmp = dst.with_name(f".{dst.name}.tmp")
    try:
        tmp.unlink(missing_ok=True)
        os.link(src, tmp)
        os.replace(tmp, dst)
        return True
    except OSError as e:
        tmp.unlink(missing_ok=True)
        log(f"(warn) cannot hardlink {src} -> {dst}: {e}")
        return False


def pair_once():
    """One pass. Returns the number of folders changed."""
    state = _load()
    audios = []
    for folder, _files in books(AUDIO_DIR, AUDIO_EXT):
        t, a = audio_meta(folder)
        audios.append((folder, keyset(t, a, folder, AUDIO_DIR)))
    changed = 0
    for folder, epubs in books(EBOOK_DIR, (".epub",)):
        epub = folder / epubs[0]
        t, a = epub_meta(epub)
        mine = keyset(t, a, folder, EBOOK_DIR)
        hits = [af for af, ak in audios if mine & ak]  # keys carry the surname too ('~doyle')
        if len(hits) != 1:
            if len(hits) > 1:
                log(f"'{folder.relative_to(EBOOK_DIR)}' matches {len(hits)} audiobooks -> left alone")
            continue
        adir = hits[0]
        target = adir / f"{adir.name}.epub"
        others = [p for p in adir.glob("*.epub") if p != target]
        if others and not target.exists():
            continue  # the audiobook already carries some other EPUB: never second-guess it
        key = str(target)
        ours = state.get(key)
        if target.exists():
            same = os.stat(target).st_ino == os.stat(epub).st_ino
            if not same:
                if ours != str(epub):
                    continue  # an EPUB we did not put there
                if not _link(epub, target):  # the ebook was replaced (upgrade): follow it
                    continue
                log(f"re-linked '{adir.relative_to(AUDIO_DIR)}' to the new '{epub.name}'")
                changed += 1
        else:
            if not _link(epub, target):
                continue
            log(f"paired '{folder.relative_to(EBOOK_DIR)}' -> audiobook '{adir.relative_to(AUDIO_DIR)}'")
            changed += 1
        state[key] = str(epub)
        ign = folder / ".ignore"
        if not ign.exists():
            try:
                ign.write_text("hidden by media-bridge bookpair: this EPUB lives in the audiobook item "
                               f"{adir.relative_to(AUDIO_DIR)}\n")
            except OSError as e:
                log(f"(warn) cannot write {ign}: {e}")
    _save(state)
    return changed


def run_forever():
    log(f"starting: {EBOOK_DIR} -> {AUDIO_DIR} every {INTERVAL}s")
    while True:
        try:
            n = pair_once()
            if n:
                log(f"{n} audiobook folder(s) changed")
        except Exception as e:  # never let one bad file stop the loop
            log(f"(warn) pass failed: {e!r}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    print(f"{pair_once()} changed")
