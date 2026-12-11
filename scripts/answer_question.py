"""Turn chat-with-channel's ranked passages into one written answer, cited to the source video.

Until now, Step 2 of the chat-with-channel skill asked Claude (running the skill) to read the
raw passages from search_transcripts.py and write the answer itself, every time, from scratch.
That works, but it means the "answer from your own words only, cited" rule lives only in a
Markdown instruction — nothing stops a future edit to the skill from loosening it by accident,
and there's no single place to test that citations always point at a real source.

This script is that place. It always runs the free, no-API default: stitches the single
highest-scoring passage per distinct source into a short, clearly-cited answer, using only text
that's actually in the index. No paid API required for this to work end to end — matching this
repo's own CONTRIBUTING.md rule ("No paid APIs required for core skills").

If the creator has set ANTHROPIC_API_KEY in .env, --smart asks Claude to turn the same passages
into a more naturally-phrased summary instead of stitched quotes — still grounded only in the
passages it's given (the prompt instructs it not to use outside knowledge), still cited the same
way. That call lives behind one small function, call_claude(), so it's the only thing that needs
a real key to test; everything else here is tested with no key at all.

Usage:
    python scripts/answer_question.py "what's my take on pricing a first sponsorship"
    python scripts/answer_question.py "ai editing tools" --top 3
    python scripts/answer_question.py "claude code" --smart
    python scripts/answer_question.py "claude code" --json
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from search_transcripts import INDEX_PATH, keywords, search  # noqa: E402  (needs sys.path set first)

CLAUDE_API_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL = "claude-3-5-haiku-20241022"


def load_env(path: Path = ROOT / ".env") -> None:
    """Read KEY=VALUE lines from .env into os.environ, without needing python-dotenv.

    Same helper as send_alert.py / fetch_sponsor_emails.py — kept local rather than imported
    so this script has no import-time dependency on either of those unrelated scripts.
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def best_per_source(passages: list[dict]) -> list[dict]:
    """Keep only the highest-scoring passage from each distinct source video.

    search() already ranks every matching passage, but two or three top results often come
    from the same video (neighbouring, overlapping chunks saying almost the same thing) — citing
    all of them reads like padding, not three separate pieces of evidence. This keeps the
    ranking order but drops any passage whose source has already appeared higher in the list.
    """
    seen_sources = set()
    kept = []
    for passage in passages:
        if passage["source"] in seen_sources:
            continue
        seen_sources.add(passage["source"])
        kept.append(passage)
    return kept


def format_citation(passage: dict) -> str:
    """One passage as a "— source#chunk (~timestamp)" citation line, matching the skill's format."""
    where = f"{passage['source']}#{passage['chunk']}"
    if passage.get("timestamp"):
        where += f" (~{passage['timestamp']})"
    return where


def stitch_answer(query: str, passages: list[dict]) -> str:
    """The free, no-API default: quote the top passage per source, newest-ranked first.

    This never paraphrases or infers — every sentence in the output is copied straight from
    index.jsonl, so there's no way for it to say something the creator didn't actually say.
    That honesty guarantee is the whole point of chat-with-channel; the trade-off is that it
    reads like quotes stitched together, not a flowing written answer (that's what --smart is for).
    """
    if not passages:
        return (
            f"You haven't said anything about \"{query}\" in an indexed video yet - might be a "
            f"good topic for a new one."
        )
    lines = [f"Here's what you've said about \"{query}\":", ""]
    for passage in passages:
        quote = passage["text"].strip()
        if len(quote) > 280:
            quote = quote[:280].rsplit(" ", 1)[0] + "..."
        # Plain hyphen, not an em dash: Windows' default console encoding (cp1252) can't print
        # U+2014 and raises UnicodeEncodeError on a plain `print()` call — a real crash a
        # creator would hit the first time they ran this, not a cosmetic choice.
        lines.append(f"- \"{quote}\" - {format_citation(passage)}")
    return "\n".join(lines)


def build_smart_prompt(query: str, passages: list[dict]) -> str:
    """The prompt sent to Claude for --smart: grounded strictly in the passages given."""
    numbered = "\n\n".join(
        f"[{i + 1}] (source: {format_citation(p)})\n{p['text']}"
        for i, p in enumerate(passages)
    )
    return (
        "You are summarising what a content creator has actually said in their own videos, "
        "using ONLY the numbered passages below. Do not add anything from outside knowledge, "
        "even if you know more about the topic — if the passages don't fully answer the "
        "question, say what they do cover and stop there.\n\n"
        f"Question: {query}\n\n"
        f"Passages:\n{numbered}\n\n"
        "Write a direct 1-3 sentence answer in the creator's own words where possible, then on "
        "new lines list which passage number(s) support each part of the answer, like "
        "\"[1] ...\"."
    )


def call_claude(prompt: str, api_key: str) -> str:
    """One call to Claude's Messages API. Isolated here so it's the only function that needs
    a real ANTHROPIC_API_KEY to run — everything else in this script is testable without one.
    """
    body = json.dumps({
        "model": CLAUDE_MODEL,
        "max_tokens": 400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    request = urllib.request.Request(
        CLAUDE_API_URL,
        data=body,
        headers={
            "content-type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload["content"][0]["text"].strip()


def smart_answer(query: str, passages: list[dict]) -> str:
    """The --smart path: call_claude() if ANTHROPIC_API_KEY is set, else fall back to stitch_answer().

    Falling back instead of erroring matters here: --smart is an enhancement, not a requirement
    (CONTRIBUTING.md's "no paid APIs required for core skills" rule), so a creator who hasn't
    set a key yet still gets a real, correctly-cited answer back, just the plainer version.
    """
    if not passages:
        return stitch_answer(query, passages)
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        print(
            "No ANTHROPIC_API_KEY set in .env - --smart needs one for a naturally-phrased "
            "summary. Falling back to the free quote-based answer below. (This is optional: "
            "chat-with-channel works fully without it.)",
            file=sys.stderr,
        )
        return stitch_answer(query, passages)
    prompt = build_smart_prompt(query, passages)
    try:
        return call_claude(prompt, api_key)
    except (urllib.error.URLError, urllib.error.HTTPError, KeyError, json.JSONDecodeError) as error:
        print(f"Claude API call failed ({error}) - falling back to the free quote-based answer.",
              file=sys.stderr)
        return stitch_answer(query, passages)


def answer(query: str, top: int = 5, smart: bool = False) -> dict:
    """Search, dedupe to one passage per source, then answer either way. Returns a dict so
    main() can print it as plain text or --json without duplicating this logic.
    """
    results = search(query, top)
    passages = best_per_source(results)
    text = smart_answer(query, passages) if smart else stitch_answer(query, passages)
    return {
        "query": query,
        "answer": text,
        "mode": "smart" if smart else "quotes",
        "sources": [format_citation(p) for p in passages],
    }


def main():
    # The quoted text printed here comes straight from the creator's own transcript, not from
    # this script's own strings - and transcripts routinely carry characters Windows' default
    # console encoding (cp1252) can't print: an em dash from a pasted YouTube transcript, a
    # curly quote, an accented name, an emoji. Using the hyphen instead of an em dash in this
    # script's own text (see stitch_answer) only fixed half the problem; reconfiguring stdout to
    # UTF-8 fixes the other half, for every character in every creator's actual words, including
    # --json output. Wrapped in try/except because reconfigure() doesn't exist on very old Python
    # or certain non-standard stdout streams - falling through silently there is fine, since this
    # is a display improvement, not something the answer's correctness depends on.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    load_env()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("query", help="the question to answer, in quotes")
    parser.add_argument("--top", type=int, default=5,
                         help="how many ranked passages to consider before deduping by source (default 5)")
    parser.add_argument("--smart", action="store_true",
                         help="use Claude to phrase the answer naturally (needs ANTHROPIC_API_KEY in .env; "
                              "falls back to the free quote-based answer if it's missing or the call fails)")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args()

    if args.top <= 0:
        parser.error(f"--top must be a positive number (got {args.top}).")

    if not keywords(args.query):
        # Same check as search_transcripts.py's own --top/query validation: a question made
        # entirely of stopwords ("what did I say about this") or an empty string has no
        # specific word to search on at all. Without this, search() legitimately returns no
        # results and this script prints the same "you haven't said anything about that" message
        # as a genuine no-match - misleading the creator into thinking a topic isn't covered
        # when the real problem is the question itself had nothing specific to match on.
        parser.error(
            f"\"{args.query}\" has no specific words to search on (only common words like "
            f"\"what\"/\"did\"/\"about\", or nothing at all). Try asking with at least one "
            f"specific word, e.g. \"what's my take on pricing\" instead of \"what did I say\"."
        )

    if not INDEX_PATH.exists():
        # Without this check, search() (via load_passages()) returns [] whether the index is
        # missing entirely or it exists and genuinely has no match - and stitch_answer()/
        # smart_answer() print the identical "you haven't said anything about X yet" message
        # either way. That's misleading in the exact same shape as search_transcripts.py's own
        # missing-index check one script over: a brand-new creator who runs this before ever
        # running ingest_transcripts.py gets told their content doesn't cover the topic, when
        # really there's no index to search at all. Same message and exit code as that script's
        # check, so the two scripts behave identically at this boundary.
        print(f"No index found at {INDEX_PATH.relative_to(ROOT)}. Run "
              f"scripts/ingest_transcripts.py first to build one from your transcripts.")
        sys.exit(1)

    try:
        result = answer(args.query, args.top, args.smart)
    except ValueError as error:
        # load_passages() raises this for a corrupted index.jsonl (invalid JSON on some line) -
        # same failure search_transcripts.py already catches and prints cleanly one script over.
        print(error)
        sys.exit(1)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print(result["answer"])


if __name__ == "__main__":
    main()
