"""Chunk a creator's video transcripts into passages for chat-with-channel to search.

Reads every transcript in content/transcripts/ (plain .txt or .md, or .vtt/.srt caption
files exported from YouTube) and writes content/transcripts/index.jsonl: one JSON object per
passage, each a few hundred words with a little overlap into the next one so an answer
that spans a chunk boundary doesn't get cut in half.

This is retrieval, not an API call: no embeddings, no paid service, nothing leaves the
creator's computer. chat-with-channel finds passages by keyword match over this file.
A smarter (embedding-based) search can replace the matching step later without touching
this script — the index format stays the same.

Usage:
    python scripts/ingest_transcripts.py
    python scripts/ingest_transcripts.py --words-per-chunk 250 --overlap-words 40
    python scripts/ingest_transcripts.py --dry-run
    python scripts/ingest_transcripts.py --check

--dry-run prints how many files and chunks it would write, without touching index.jsonl —
safe to run first to sanity-check a new batch of transcripts before committing to it.

--check reports whether index.jsonl is stale (a transcript file is newer than the index, or
a transcript was removed) and exits — it doesn't read or chunk any transcript, so it's fast
enough to run before every chat-with-channel question as a cheap "is this still current?"
check. Exit code is 0 if the index is current, 1 if it's stale or missing (handy for scripts
or a future scheduled task to key off of).

Supported formats:
    .txt   plain text, one video's transcript, any length
    .md    plain text, same handling as .txt (headers and formatting are indexed as-is)
    .vtt   WebVTT captions (YouTube's "Download captions" export) — timestamp cues stripped,
           text joined into continuous prose, first cue's start time kept per chunk
    .srt   SubRip captions (the other common export) — same handling as .vtt

File naming: name each file after the video so the creator can tell chunks apart later,
e.g. "2026-09-12-how-i-use-claude-code.txt". The filename (minus extension) becomes each
chunk's "source" field.
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRANSCRIPTS_DIR = ROOT / "content" / "transcripts"
INDEX_PATH = TRANSCRIPTS_DIR / "index.jsonl"

TIMESTAMP_LINE = re.compile(
    r"^\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}"
)
CUE_NUMBER_LINE = re.compile(r"^\d+$")
FIRST_TIMESTAMP = re.compile(r"(\d{2}:\d{2}:\d{2})")


def strip_captions(text: str) -> tuple[str, str | None]:
    """Turn .vtt/.srt caption text into plain prose, plus the first timestamp seen (or None).

    Drops the WEBVTT header block, cue numbers, timestamp lines, NOTE comment blocks and
    caption styling tags (like <c> or <00:00:01.500>), then joins what's left into one block
    of text.
    """
    first_timestamp = None
    lines = []
    raw_lines = text.splitlines()
    in_note_block = False
    # The WEBVTT header is a *block*, not one line: per spec the file's very first line is
    # "WEBVTT" optionally followed by a space/tab and a title/signature (e.g.
    # "WEBVTT - Episode 12"), and that can be followed by metadata lines (YouTube's own
    # "Download captions" export always writes "Kind: captions" and "Language: en" right
    # after it) that run until the first blank line, same shape as a NOTE block. Before this,
    # only a bare "WEBVTT" line was dropped — the signature-line form and every metadata line
    # after it sailed straight through and got indexed as if the creator had said them.
    in_header_block = bool(raw_lines) and (
        raw_lines[0].strip() == "WEBVTT" or raw_lines[0].strip().startswith("WEBVTT ")
    )
    for index, raw_line in enumerate(raw_lines):
        line = raw_line.strip()
        if not line:
            # A blank line always ends a NOTE block or the header block (per spec, neither
            # ever contains a blank line itself).
            in_note_block = False
            in_header_block = False
            continue
        if in_header_block:
            continue
        if in_note_block:
            continue
        # NOTE is a standard WebVTT comment block — "ignored by the parser" per spec, used by
        # some export tools to leave notes in the file (e.g. who generated it). It starts with
        # a line that's exactly "NOTE" or starts with "NOTE " and runs until the next blank
        # line, same as every other caption-only line here it has nothing to do with what the
        # creator actually said, so without this it got indexed as if it were spoken content.
        if line == "NOTE" or line.startswith("NOTE "):
            in_note_block = True
            continue
        # A real cue number is a standalone digit line immediately followed by a timestamp
        # line (SRT numbers every cue; some .vtt exports do too). Checking the next line
        # before dropping this one matters because spoken content can *also* be a bare
        # number on its own line — a creator saying a year ("2026"), a price, a step number
        # or a countdown — and without the lookahead that word silently disappears from the
        # transcript instead of being indexed, which is worse than keeping a stray cue number
        # (a rare case, since real cue numbers are already filtered out whenever they do
        # precede a timestamp).
        if CUE_NUMBER_LINE.match(line):
            next_line = next(
                (candidate.strip() for candidate in raw_lines[index + 1:] if candidate.strip()),
                "",
            )
            if TIMESTAMP_LINE.match(next_line):
                continue
        match = TIMESTAMP_LINE.match(line)
        if match:
            if first_timestamp is None:
                found = FIRST_TIMESTAMP.search(line)
                if found:
                    first_timestamp = found.group(1)
            continue
        # Inline cue tags like <00:00:01.040><c> word</c> show up in some auto-generated .vtt files.
        line = re.sub(r"<[^>]+>", "", line)
        if line:
            lines.append(line)
    return " ".join(lines), first_timestamp


def decode_transcript(raw: bytes) -> tuple[str, bool]:
    """Decode a transcript file's raw bytes, returning (text, used_fallback_encoding).

    Most creators' own text editors save as UTF-8, but a very common real case doesn't:
    pasting a YouTube transcript into Windows Notepad and hitting Save writes ANSI
    (Windows-1252) by default, not UTF-8, in anything but the newest Notepad builds. Reading
    that file as UTF-8 with errors="replace" (the old behaviour here) didn't crash — it
    silently turned every curly quote, em dash and accented character into "�", corrupting
    the creator's own words with no warning at all. That's the opposite of this tool's one
    job: answer in the creator's own exact words, cited, never altered.

    Tries utf-8-sig first (this also strips the byte-order-mark Notepad adds when it saves
    "as UTF-8" — same Windows-creator story, for free). Falls back to cp1252 only on an actual
    decode failure, not by guessing — a genuinely UTF-8 file that happens to contain a literal
    "�" character must decode as UTF-8 and stay untouched. cp1252 itself is given
    errors="replace" as a last-resort backstop: a handful of byte values (0x81, 0x8d, 0x8f,
    0x90, 0x9d) aren't defined in cp1252 either, and a creator's file being slightly corrupt
    shouldn't crash the whole ingest run — it should still index what it safely can.
    """
    try:
        return raw.decode("utf-8-sig"), False
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), True


def load_transcript(path: Path) -> tuple[str, str | None]:
    """Read one transcript file, return (plain_text, first_timestamp_or_None).

    Prints a warning (not silent) if the file wasn't valid UTF-8 and had to be read as
    Windows-1252 instead — see decode_transcript for why that matters.
    """
    text, used_fallback = decode_transcript(path.read_bytes())
    if used_fallback:
        print(
            f"Warning: {path.name} wasn't valid UTF-8 - read it as Windows-1252 instead. "
            f"If any words look wrong in the index, re-save this file as UTF-8 and re-run."
        )
    if path.suffix.lower() in (".vtt", ".srt"):
        return strip_captions(text)
    return " ".join(text.split()), None


def chunk_words(words: list[str], words_per_chunk: int, overlap_words: int) -> list[list[str]]:
    """Split a word list into overlapping windows, each words_per_chunk long (last one shorter)."""
    if not words:
        return []
    step = max(words_per_chunk - overlap_words, 1)
    chunks = []
    start = 0
    while start < len(words):
        chunks.append(words[start:start + words_per_chunk])
        if start + words_per_chunk >= len(words):
            break
        start += step
    return chunks


def find_transcript_files() -> list[Path]:
    """List every supported transcript file currently in content/transcripts/, sorted by name."""
    return sorted(
        p for p in TRANSCRIPTS_DIR.glob("*")
        if p.suffix.lower() in (".txt", ".vtt", ".srt", ".md")
    )


def find_duplicate_stems(files: list[Path]) -> dict[str, list[Path]]:
    """Group files that share the same name once the extension is dropped (the "source" field).

    "source" (and the passage "id" built from it) comes from path.stem — the filename without
    its extension — so "ep12.txt" and "ep12.vtt" both become source "ep12". That's a real
    situation, not a hypothetical one: a creator re-exports captions for a video they already
    had a plain-text transcript for, or keeps both the raw .srt export and a cleaned-up .md
    version. Returns only the stems with more than one file, each mapped to its colliding paths.
    """
    by_stem: dict[str, list[Path]] = {}
    for path in files:
        by_stem.setdefault(path.stem, []).append(path)
    return {stem: paths for stem, paths in by_stem.items() if len(paths) > 1}


def check_staleness() -> tuple[bool, str]:
    """Compare index.jsonl's age and sources against what's in content/transcripts/ right now.

    Returns (is_stale, message). "Stale" covers three cases: the index doesn't exist yet, a
    transcript file is newer than the index (edited or added since the last ingest run), or a
    transcript that's listed in the index no longer exists on disk (deleted since last ingest).
    This only reads file metadata (mtimes) and the index's "source"/"text" fields — it never
    opens or re-chunks a transcript itself, so it's cheap enough to run before every question.
    When the index is current, the message also includes a rough word count (summed straight
    from the already-written passage text) purely as an at-a-glance size indicator — it has no
    effect on the is_stale result.
    """
    files = find_transcript_files()

    if not INDEX_PATH.exists():
        if not files:
            return False, "No transcripts indexed yet, and none found to index."
        return True, f"No index yet, but {len(files)} transcript file(s) are waiting to be indexed."

    index_mtime = INDEX_PATH.stat().st_mtime
    newer = [p.name for p in files if p.stat().st_mtime > index_mtime]

    indexed_sources = set()
    total_words = 0
    with INDEX_PATH.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if line:
                # index.jsonl is written with a plain open("w"), not an atomic write, so a
                # killed process, a full disk, or a Ctrl+C mid-write can leave a truncated last
                # line on disk. Without this try/except, json.loads() raises a raw
                # JSONDecodeError straight out of this function and --check crashes with a
                # Python traceback instead of a message that tells the creator what's wrong and
                # how to fix it — a corrupted index genuinely counts as "stale": it needs a
                # rebuild either way, so report that instead of failing to even report anything.
                try:
                    passage = json.loads(line)
                    indexed_sources.add(passage["source"])
                    total_words += len(passage["text"].split())
                except json.JSONDecodeError as error:
                    return True, (
                        f"Index is corrupted (invalid JSON on line {line_number} of "
                        f"{INDEX_PATH.relative_to(ROOT)}: {error}). Re-run without --check to "
                        f"rebuild it from your transcripts."
                    )
    current_sources = {p.stem for p in files}
    removed = sorted(indexed_sources - current_sources)

    if not newer and not removed:
        return False, (
            f"Index is current: {len(files)} file(s), ~{total_words} words, "
            f"matches content/transcripts/."
        )

    parts = []
    if newer:
        parts.append(f"{len(newer)} file(s) changed since last ingest ({', '.join(sorted(newer))})")
    if removed:
        parts.append(f"{len(removed)} indexed source(s) no longer on disk ({', '.join(removed)})")
    return True, "Index is stale: " + "; ".join(parts) + ". Re-run without --check to rebuild."


def build_index(words_per_chunk: int, overlap_words: int) -> list[dict]:
    """Chunk every transcript file in content/transcripts/ into passage records."""
    passages = []
    files = find_transcript_files()
    for path in files:
        source = path.stem
        text, timestamp = load_transcript(path)
        words = text.split()
        if not words:
            # Plain hyphen, not an em dash: belt-and-suspenders for the rare case reconfigure()
            # above no-ops (very old Python / non-standard stdout) - cp1252 can't print U+2014.
            print(f"Warning: {path.name} has no text to index (empty file?) - skipping.")
            continue
        for chunk_number, chunk in enumerate(chunk_words(words, words_per_chunk, overlap_words), start=1):
            passages.append({
                "id": f"{source}#{chunk_number}",
                "source": source,
                "chunk": chunk_number,
                "timestamp": timestamp,  # best-effort: the file's first caption time, not per-chunk
                "text": " ".join(chunk),
            })
    return passages


def main():
    # The warning below (line ~243) can print a creator's own filename, and messages elsewhere in
    # this function reference their transcripts folder - both can carry characters Windows' default
    # console encoding (cp1252) can't print: an em dash, a curly quote, an accented name, an emoji.
    # Same fix as answer_question.py / search_transcripts.py: reconfigure stdout to UTF-8 before
    # anything is printed, including argparse's own -h text (which is why this runs before
    # ArgumentParser is even constructed). Wrapped in try/except because reconfigure() doesn't
    # exist on very old Python or certain non-standard stdout streams - falling through silently
    # there is fine, since this is a display improvement, not something correctness depends on.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--words-per-chunk", type=int, default=220,
                         help="words per passage (default 220, roughly 90 seconds of talking)")
    parser.add_argument("--overlap-words", type=int, default=40,
                         help="words repeated at the start of the next chunk (default 40)")
    parser.add_argument("--dry-run", action="store_true",
                         help="report what would be written, without touching index.jsonl")
    parser.add_argument("--check", action="store_true",
                         help="report whether the index is stale, without reading or writing transcripts")
    args = parser.parse_args()

    if args.words_per_chunk <= 0:
        # Without this check, chunk_words() silently builds broken passages instead of failing:
        # --words-per-chunk 0 writes every passage with empty "text" (looks successful, the
        # index is quietly useless), and a negative value produces a mix of oversized and empty
        # chunks. Either way the script still prints "Wrote N passage(s)" as if nothing were
        # wrong — a clear, immediate error beats a corrupted index.jsonl discovered later.
        parser.error(f"--words-per-chunk must be a positive number (got {args.words_per_chunk}).")

    if args.overlap_words < 0:
        # chunk_words() already clamps the step size to at least 1 word (so a too-large overlap
        # can't cause an infinite loop), but a negative overlap doesn't mean anything — there's
        # no such thing as "removing" words between chunks — so it's rejected the same way.
        parser.error(f"--overlap-words cannot be negative (got {args.overlap_words}).")

    if args.overlap_words >= args.words_per_chunk:
        # chunk_words()'s step size is max(words_per_chunk - overlap_words, 1), so once overlap
        # reaches words_per_chunk that subtraction goes to zero or negative and silently clamps
        # to a 1-word step instead of erroring. The result looks fine at a glance (every chunk is
        # still words_per_chunk long, "Wrote N passage(s)" still prints) but N is enormous and
        # almost every passage is a near-duplicate of its neighbour shifted by one word — a
        # 1,000-word transcript that would normally make ~6 passages makes ~780 of them. That
        # bloats index.jsonl for no benefit and buries search() in redundant near-identical
        # matches. A clear, immediate error beats a technically-valid overlap silently producing
        # a useless, bloated index.
        parser.error(
            f"--overlap-words ({args.overlap_words}) must be smaller than --words-per-chunk "
            f"({args.words_per_chunk}), or chunks barely move forward and the index balloons "
            f"with near-duplicate passages. Try an overlap well under the chunk size, e.g. "
            f"--words-per-chunk {args.words_per_chunk} --overlap-words "
            f"{max(args.words_per_chunk // 5, 1)}."
        )

    if not TRANSCRIPTS_DIR.exists():
        print(f"No {TRANSCRIPTS_DIR.relative_to(ROOT)} folder yet. Create it and add your transcripts "
              f"(.txt, .md, .vtt or .srt) — see skills/chat-with-channel/references/ingest-setup.md.")
        sys.exit(1)

    duplicates = find_duplicate_stems(find_transcript_files())
    if duplicates:
        # Without this check, two files with the same name and different extensions (e.g.
        # "ep12.txt" and "ep12.vtt") both become source "ep12" — build_index() silently merges
        # them into one shared id/source namespace (duplicate, non-unique passage ids like
        # "ep12#1" appearing twice with different text), file_count under-reports how many
        # files were actually read, and --check can miss a real deletion entirely if a same-stem
        # sibling is still on disk. A clear, immediate error beats a silently merged index.
        lines = [
            f"  {stem}: {', '.join(p.name for p in sorted(paths))}"
            for stem, paths in sorted(duplicates.items())
        ]
        parser.error(
            "these transcript files share a name (only the extension differs), so they'd "
            "collide in the index under the same source:\n" + "\n".join(lines) +
            "\nRename one of each pair (e.g. \"ep12-captions.vtt\") so every file has a unique "
            "name, then run this again."
        )

    if args.check:
        is_stale, message = check_staleness()
        print(message)
        sys.exit(1 if is_stale else 0)

    passages = build_index(args.words_per_chunk, args.overlap_words)
    file_count = len({p["source"] for p in passages})

    if not passages:
        print(f"No .txt/.md/.vtt/.srt transcripts found in {TRANSCRIPTS_DIR.relative_to(ROOT)}. "
              f"Drop one or more in there and run this again.")
        sys.exit(1)

    if args.dry_run:
        print(f"Would write {len(passages)} passage(s) from {file_count} file(s) to "
              f"{INDEX_PATH.relative_to(ROOT)} (dry run, nothing written).")
        return

    with INDEX_PATH.open("w", encoding="utf-8") as handle:
        for passage in passages:
            handle.write(json.dumps(passage, ensure_ascii=False) + "\n")

    print(f"Wrote {len(passages)} passage(s) from {file_count} file(s) to "
          f"{INDEX_PATH.relative_to(ROOT)}.")


if __name__ == "__main__":
    main()
