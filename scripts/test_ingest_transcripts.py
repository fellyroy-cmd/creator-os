"""Automated tests for ingest_transcripts.py's pure chunking logic.

Follows the same pattern CONTRIBUTING.md documents (see test_search_transcripts.py): only the
two functions here that don't touch the filesystem get tested — strip_captions (turns raw
.vtt/.srt caption text into plain prose) and chunk_words (splits a word list into overlapping
windows). check_staleness, build_index and main all read content/transcripts/ from disk, so
they're left to hand-testing with real throwaway files, same as before.

Uses only unittest (Python's standard library) — no new dependency.

Run: python scripts/test_ingest_transcripts.py
"""
import unittest

from ingest_transcripts import chunk_words, decode_transcript, strip_captions


class TestStripCaptions(unittest.TestCase):
    def test_strips_vtt_header_cue_numbers_and_timestamps(self):
        vtt = (
            "WEBVTT\n\n"
            "1\n"
            "00:00:00.000 --> 00:00:02.000\n"
            "Hey everyone, welcome back.\n\n"
            "2\n"
            "00:00:02.000 --> 00:00:04.500\n"
            "Today we're talking about pricing.\n"
        )
        text, first_timestamp = strip_captions(vtt)
        self.assertEqual(text, "Hey everyone, welcome back. Today we're talking about pricing.")
        self.assertEqual(first_timestamp, "00:00:00")

    def test_strips_inline_cue_tags(self):
        # Auto-generated .vtt files sometimes wrap individual words in timing/style tags.
        # The leading space survives because it sits between the stripped tags, not around them.
        vtt = (
            "WEBVTT\n\n"
            "00:00:01.040 --> 00:00:03.000\n"
            "<00:00:01.040><c> word</c> one <c>two</c>\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, " word one two")

    def test_no_timestamp_lines_gives_none(self):
        text, first_timestamp = strip_captions("WEBVTT\n\njust some text with no cue lines\n")
        self.assertEqual(text, "just some text with no cue lines")
        self.assertIsNone(first_timestamp)

    def test_empty_input_gives_empty_text_and_no_timestamp(self):
        text, first_timestamp = strip_captions("")
        self.assertEqual(text, "")
        self.assertIsNone(first_timestamp)

    def test_spoken_bare_number_followed_by_timestamp_is_kept_not_dropped(self):
        # A real cue number is a standalone digit line immediately followed by a timestamp
        # line. But spoken content can *also* be a bare number on its own line — a creator
        # saying a year, a price, or a step number — and that line is ALSO immediately
        # followed by the next cue's timestamp line. Without a lookahead, strip_captions
        # can't tell the two apart and silently drops the spoken number.
        srt = (
            "1\n00:00:00,000 --> 00:00:02,000\nWelcome back everyone\n\n"
            "2\n00:00:02,000 --> 00:00:04,500\n2026\n\n"
            "3\n00:00:04,500 --> 00:00:06,000\nis going to be a huge year for AI\n"
        )
        text, _ = strip_captions(srt)
        self.assertEqual(text, "Welcome back everyone 2026 is going to be a huge year for AI")

    def test_spoken_bare_number_with_nothing_after_it_is_kept(self):
        # A bare-number line at the very end of the file has no following line at all, so it
        # can't be confirmed as a cue number — it must be spoken content.
        srt = "1\n00:00:00,000 --> 00:00:02,000\nAnd the final score was\n\n2\n00:00:02,000 --> 00:00:04,000\n42\n"
        text, _ = strip_captions(srt)
        self.assertEqual(text, "And the final score was 42")

    def test_real_cue_numbers_still_stripped(self):
        # The lookahead must not break the original, common case: a genuine cue sequence
        # number immediately followed by its timestamp line is still dropped.
        vtt = (
            "WEBVTT\n\n"
            "1\n00:00:00.000 --> 00:00:02.000\nHey everyone, welcome back.\n\n"
            "2\n00:00:02.000 --> 00:00:04.500\nToday we're talking about pricing.\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hey everyone, welcome back. Today we're talking about pricing.")

    def test_multiline_note_block_is_dropped_not_indexed_as_speech(self):
        # NOTE is a standard WebVTT comment block ("ignored by the parser" per the spec), used
        # by some export tools to leave notes in the file. It can span multiple lines, ending
        # at the next blank line. Without handling it, this text gets indexed as if the creator
        # said it on camera.
        vtt = (
            "WEBVTT\n\n"
            "NOTE\n"
            "This is a multi-line\n"
            "comment block from the export tool\n\n"
            "1\n00:00:00.000 --> 00:00:02.000\nHey everyone, welcome back.\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hey everyone, welcome back.")

    def test_single_line_note_block_is_dropped(self):
        vtt = (
            "WEBVTT\n\n"
            "1\n00:00:00.000 --> 00:00:02.000\nHey everyone, welcome back.\n\n"
            "NOTE this one is inline single-line\n\n"
            "2\n00:00:02.000 --> 00:00:04.500\nToday we talk pricing.\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hey everyone, welcome back. Today we talk pricing.")

    def test_note_block_at_end_of_file_with_no_trailing_blank_line_is_dropped(self):
        vtt = (
            "WEBVTT\n\n"
            "1\n00:00:00.000 --> 00:00:02.000\nHello there.\n\n"
            "NOTE\nexported by caption-tool v2\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hello there.")

    def test_spoken_word_starting_with_note_is_not_mistaken_for_a_comment_block(self):
        # Only an exact "NOTE" line, or one starting with "NOTE " (a space), starts a comment
        # block per spec — a spoken word that happens to start with those letters, like
        # "NOTEBOOK", must still be indexed as content.
        vtt = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:02.000\nNOTEBOOK computers are great.\n"
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "NOTEBOOK computers are great.")

    def test_youtube_header_metadata_lines_are_dropped_not_indexed_as_speech(self):
        # Every real YouTube "Download captions" .vtt starts with "WEBVTT" immediately
        # followed by metadata lines ("Kind: captions", "Language: en") before the first
        # blank line — the header is a block, not one line. Without handling this, those
        # two lines got fused straight into the transcript as if the creator said them.
        vtt = (
            "WEBVTT\n"
            "Kind: captions\n"
            "Language: en\n\n"
            "00:00:00.000 --> 00:00:02.000\n"
            "Hey everyone, welcome back.\n\n"
            "00:00:02.000 --> 00:00:04.500\n"
            "Today we talk pricing.\n"
        )
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hey everyone, welcome back. Today we talk pricing.")

    def test_webvtt_signature_line_with_title_is_dropped(self):
        # Per spec, "WEBVTT" can be followed on the same line by a space/tab and a
        # title/signature, e.g. "WEBVTT - Episode 12" or "WEBVTT Kind: captions". A bare
        # `line == "WEBVTT"` check misses this form entirely.
        vtt = "WEBVTT - Episode 12\n\n00:00:00.000 --> 00:00:02.000\nHello there.\n"
        text, _ = strip_captions(vtt)
        self.assertEqual(text, "Hello there.")

    def test_header_block_ends_at_first_blank_line_real_content_after_still_kept(self):
        # Guard against overreaching: the header block must only cover the very start of the
        # file, up to the first blank line — it must not act like a second NOTE-style filter
        # that could swallow unrelated later lines. This is the existing no-timestamp test's
        # shape, just confirming the header-block change didn't touch what comes after it.
        text, first_timestamp = strip_captions("WEBVTT\n\njust some text with no cue lines\n")
        self.assertEqual(text, "just some text with no cue lines")
        self.assertIsNone(first_timestamp)

    def test_srt_with_no_webvtt_line_is_unaffected_by_header_handling(self):
        # SRT files never start with "WEBVTT" at all — the header-block flag must start
        # False for them and never accidentally trigger.
        srt = "1\n00:00:00,000 --> 00:00:02,000\nHey everyone, welcome back.\n"
        text, _ = strip_captions(srt)
        self.assertEqual(text, "Hey everyone, welcome back.")


class TestDecodeTranscript(unittest.TestCase):
    def test_valid_utf8_decodes_unchanged_no_fallback(self):
        # The common case (most editors save UTF-8 already) must not trigger the fallback
        # path at all, and must come back byte-for-byte as written, special characters
        # included — a false "needed cp1252" here would mean this function doesn't actually
        # tell the two cases apart.
        raw = "café — it's great, 100% real".encode("utf-8")
        text, used_fallback = decode_transcript(raw)
        self.assertEqual(text, "café — it's great, 100% real")
        self.assertFalse(used_fallback)

    def test_utf8_with_bom_strips_the_bom_no_fallback(self):
        # Windows Notepad's "UTF-8" save option writes a byte-order-mark prefix. A plain
        # "utf-8" decode would leave "﻿" stuck to the first word; utf-8-sig strips it.
        raw = "hey everyone, welcome back".encode("utf-8-sig")
        text, used_fallback = decode_transcript(raw)
        self.assertEqual(text, "hey everyone, welcome back")
        self.assertFalse(used_fallback)

    def test_windows_ansi_bytes_fall_back_to_cp1252_and_recover_the_real_text(self):
        # The real-world case this function exists for: a creator pastes a transcript into
        # Notepad and saves with its ANSI default, not UTF-8. The old behaviour (UTF-8 decode
        # with errors="replace") didn't crash - it silently turned the curly apostrophe and
        # em dash into "�", corrupting the creator's own words with no warning. This must
        # recover the real text instead, and say it had to fall back.
        raw = "It’s a tricky topic — especially for new creators".encode("cp1252")
        text, used_fallback = decode_transcript(raw)
        self.assertEqual(text, "It’s a tricky topic — especially for new creators")
        self.assertTrue(used_fallback)

    def test_byte_undefined_in_cp1252_does_not_crash(self):
        # A handful of byte values (0x81 among them) aren't assigned any character in
        # cp1252 either. A corrupt or mixed-encoding file shouldn't crash the whole ingest
        # run - it should still come back as text (with a replacement character where the
        # undefined byte was) rather than raising.
        text, used_fallback = decode_transcript(b"hello \x81 world")
        self.assertEqual(text, "hello � world")
        self.assertTrue(used_fallback)


class TestChunkWords(unittest.TestCase):

    def test_empty_word_list_gives_no_chunks(self):
        self.assertEqual(chunk_words([], words_per_chunk=5, overlap_words=1), [])

    def test_shorter_than_one_chunk_gives_a_single_chunk(self):
        words = ["one", "two", "three"]
        self.assertEqual(chunk_words(words, words_per_chunk=10, overlap_words=2), [words])

    def test_splits_into_overlapping_windows(self):
        words = [str(n) for n in range(1, 11)]  # ["1", ..., "10"]
        chunks = chunk_words(words, words_per_chunk=4, overlap_words=1)
        # step = 4 - 1 = 3, so windows start at 0, 3, 6 — the loop stops once a window
        # reaches the end of the list (start=6 covers index 6..9, i.e. words 7-10, the last word).
        self.assertEqual(chunks, [
            ["1", "2", "3", "4"],
            ["4", "5", "6", "7"],
            ["7", "8", "9", "10"],
        ])

    def test_last_chunk_can_be_shorter_than_the_rest(self):
        words = [str(n) for n in range(1, 8)]  # 7 words
        chunks = chunk_words(words, words_per_chunk=5, overlap_words=0)
        self.assertEqual(chunks, [
            ["1", "2", "3", "4", "5"],
            ["6", "7"],
        ])

    def test_zero_overlap_never_repeats_a_word(self):
        words = [str(n) for n in range(1, 13)]
        chunks = chunk_words(words, words_per_chunk=4, overlap_words=0)
        flattened = [word for chunk in chunks for word in chunk]
        self.assertEqual(flattened, words)


if __name__ == "__main__":
    unittest.main()
