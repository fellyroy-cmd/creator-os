"""Automated tests for answer_question.py's pure logic: deduping, citation formatting, and
the free quote-stitching answer. Same convention as test_search_transcripts.py and
test_ingest_transcripts.py — stdlib unittest only, no new dependency, small fixed inputs built
right here.

call_claude() (the one function that makes a real network call and needs ANTHROPIC_API_KEY) is
deliberately not covered here — it has no logic of its own to unit test, and this repo's
established split keeps anything that touches the filesystem or network hand-tested with real
throwaway data instead of mocked. smart_answer()'s fallback-when-no-key branch IS covered below,
since that's a real decision with no network call involved.

Run: python scripts/test_answer_question.py
"""
import os
import unittest

from answer_question import (
    best_per_source,
    format_citation,
    smart_answer,
    stitch_answer,
)

PRICING_PASSAGE = {
    "id": "pricing-talk#1",
    "source": "pricing-talk",
    "chunk": 1,
    "timestamp": "00:00:02",
    "text": "Pricing a first sponsorship deal starts with your average views, not a guess.",
}
PRICING_PASSAGE_2 = {
    "id": "pricing-talk#2",
    "source": "pricing-talk",
    "chunk": 2,
    "timestamp": None,
    "text": "A second, lower-ranked passage from the same video as PRICING_PASSAGE.",
}
EDITING_PASSAGE = {
    "id": "editing-tools#1",
    "source": "editing-tools",
    "chunk": 1,
    "timestamp": None,
    "text": "I switched from DaVinci Resolve plugins to Claude Code scripts for editing.",
}


class TestBestPerSource(unittest.TestCase):
    def test_keeps_only_highest_ranked_passage_per_source(self):
        # PRICING_PASSAGE outranks PRICING_PASSAGE_2 (both from "pricing-talk") because
        # search_transcripts.py's search() already returns results sorted best-first — this
        # function must preserve that order, not re-sort or pick arbitrarily.
        kept = best_per_source([PRICING_PASSAGE, PRICING_PASSAGE_2, EDITING_PASSAGE])
        self.assertEqual([p["id"] for p in kept], ["pricing-talk#1", "editing-tools#1"])

    def test_empty_list_gives_empty_list(self):
        self.assertEqual(best_per_source([]), [])

    def test_no_duplicate_sources_keeps_everything(self):
        kept = best_per_source([PRICING_PASSAGE, EDITING_PASSAGE])
        self.assertEqual(len(kept), 2)


class TestFormatCitation(unittest.TestCase):
    def test_includes_timestamp_when_present(self):
        self.assertEqual(format_citation(PRICING_PASSAGE), "pricing-talk#1 (~00:00:02)")

    def test_omits_timestamp_when_none(self):
        self.assertEqual(format_citation(EDITING_PASSAGE), "editing-tools#1")


class TestStitchAnswer(unittest.TestCase):
    def test_no_passages_gives_honest_no_match_message(self):
        result = stitch_answer("unicorn spaceship dinosaur", [])
        self.assertIn("haven't said anything", result)
        self.assertIn("unicorn spaceship dinosaur", result)

    def test_every_word_in_output_traces_back_to_a_real_passage(self):
        # The whole point of the free default: it must never say anything that isn't a direct
        # quote from an indexed passage. This checks the actual passage text appears verbatim,
        # not paraphrased, in the output.
        result = stitch_answer("pricing", [PRICING_PASSAGE])
        self.assertIn(PRICING_PASSAGE["text"], result)
        self.assertIn("pricing-talk#1 (~00:00:02)", result)

    def test_long_quote_is_truncated_not_cut_mid_word(self):
        long_passage = {**PRICING_PASSAGE, "text": "word " * 100}
        result = stitch_answer("pricing", [long_passage])
        # Truncated text ends in "..." and never splits a word in half.
        quoted_line = [line for line in result.splitlines() if line.startswith("-")][0]
        self.assertIn("...", quoted_line)
        self.assertNotRegex(quoted_line, r"wor\.\.\.|wo\.\.\.|w\.\.\.")

    def test_multiple_passages_each_get_their_own_cited_line(self):
        result = stitch_answer("pricing editing", [PRICING_PASSAGE, EDITING_PASSAGE])
        self.assertIn("pricing-talk#1", result)
        self.assertIn("editing-tools#1", result)

    def test_output_has_no_em_dash(self):
        # Windows' default console encoding (cp1252) can't print U+2014 and raises
        # UnicodeEncodeError on a plain print() call. Every string this function can return
        # must stick to plain ASCII punctuation so it's safe on any platform's default terminal.
        result = stitch_answer("pricing", [PRICING_PASSAGE])
        self.assertNotIn("—", result)
        no_match_result = stitch_answer("nothing matches this", [])
        self.assertNotIn("—", no_match_result)

    def test_preserves_special_characters_inside_a_creators_own_quote(self):
        # Unlike this script's own strings (forced to plain hyphens above), a creator's actual
        # transcript text is never rewritten - a pasted YouTube transcript can genuinely contain
        # an em dash, curly quotes, or an emoji (ingest-setup.md tells creators to copy-paste from
        # YouTube's transcript panel, which is exactly how curly punctuation gets in). This checks
        # that text is passed through byte-for-byte, not stripped or substituted - printing it
        # safely on every platform is main()'s job (stdout reconfigured to UTF-8), not this
        # function's.
        passage_with_special_chars = {
            **PRICING_PASSAGE,
            "text": "I don’t think pricing is hard — it just takes practice.",
        }
        result = stitch_answer("pricing", [passage_with_special_chars])
        self.assertIn(passage_with_special_chars["text"], result)


class TestSmartAnswerFallback(unittest.TestCase):
    def setUp(self):
        self._original = os.environ.pop("ANTHROPIC_API_KEY", None)

    def tearDown(self):
        if self._original is not None:
            os.environ["ANTHROPIC_API_KEY"] = self._original

    def test_falls_back_to_stitched_quotes_when_no_api_key_set(self):
        # No network call should happen at all when the key is missing — if this test ever
        # hangs or errors with a connection failure instead of returning cleanly, the fallback
        # check in smart_answer() has been removed or reordered after the network call.
        result = smart_answer("pricing", [PRICING_PASSAGE])
        self.assertEqual(result, stitch_answer("pricing", [PRICING_PASSAGE]))

    def test_no_passages_skips_api_entirely(self):
        result = smart_answer("unicorn spaceship dinosaur", [])
        self.assertIn("haven't said anything", result)


if __name__ == "__main__":
    unittest.main()
