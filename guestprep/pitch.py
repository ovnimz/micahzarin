"""guestprep pitch: threads to open an email with, linking someone's work to your question.

Not an email: a handful of hooks, each one anchored in a specific piece of
their work (a paper, an essay, an example, a passage) and making a leap toward
the host's question that the person hasn't made themselves. The host writes
the email in their own voice around whichever hook they like.

Sources, all optional except the web research:
- web search and fetch: Claude reads several pieces of their own work, and
  checks what they're always asked about, so the threads can avoid it
- --writing: their Substack or posts, read directly
- --papers / --openalex-author: their publications and abstracts from OpenAlex
- a guestprep sheet (guestprep-<name>.json in this folder, or --sheet): the
  questions they've already been asked in interviews, to stay clear of

Quotes are checked word for word against the page they came from.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

from . import papers, web, writing
from .guide import _norm, quote_in
from .llm import DEFAULT_MODEL, FAST_MODEL

TTL = 7 * 24 * 3600

SYSTEM = """\
You help a podcast host write a first email inviting someone to a long, \
exploratory conversation. The host doesn't want a generic invitation \
("I loved your work on X, would you come on the show?"), and doesn't want to \
ask the person about the things they always talk about. The host wants to \
open with an interesting thread: a connection between something specific \
in the person's work and the host's question, one the person probably \
hasn't made themselves, so they think "huh, I've never thought about it \
that way" and want to keep talking.

First research the person with web search and web fetch. Read several of \
their OWN pieces (papers, essays, posts, talks, book excerpts), not just \
profiles of them. Look for the specific: examples they use, odd details, \
footnotes, early or side work, methods, a case they studied, something they \
said in passing. Also look at how interviewers usually approach them, so you \
know their standard topics and stock answers.

Then write threads. Each thread:
- is anchored in ONE specific piece of their work, with its link, and a \
concrete detail from it (an example, a finding, a passage, a method)
- makes a leap from that detail toward the host's question. The leap can \
be associative, even a little manic: an analogy to a distant field, an \
inversion, pushing their example further than they took it, a collision \
between two of their own pieces, a tension between their work and the \
host's question. It must still hold up when they read it; it should feel \
like a real thought, not a pun.
- is NOT just restating what they already think or asking for their \
standard take. If they have written about the host's question directly, \
go somewhere next to it instead.
- vary the moves across threads.

For each thread write:
- title: a few words
- piece_title, piece_url: the piece of their work it's anchored in. A url \
you actually opened or saw.
- detail: the specific thing in that piece, in one or two sentences
- quote: a short exact quote from that piece (copied character for \
character from the page you fetched) that the host could cite, or "" if \
you didn't fetch the page or there's no good line. Never paraphrase inside \
a quote.
- leap: 2-4 sentences: the connection to the host's question, and why it's \
interesting
- move: which kind of move this is
- why_fresh: what you checked that suggests they haven't been asked this or \
written about it
- opener: one or two plain sentences the host could adapt to open the \
email with this thread. Write like a curious person, not a fan: no \
flattery, no "I loved", no "as a huge admirer". Refer to the piece by name.
- follow_up: a question to pull on next if they bite

Also list their_usual: the topics, stories and stock positions they're \
always asked about or always give, which the host should steer clear of.

Also write chains: 6-8 quick association chains, each 3-5 hops written as \
"A → B → C → D", starting from something specific in their work and ending \
at the host's question by a route nobody would take on purpose. These are \
looser than the threads: raw material for the host to riff on.

When you're done, call submit_threads once."""

SUBMIT_TOOL = {
    "name": "submit_threads",
    "description": "Submit the threads. Call once, at the end.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "who": {"type": "string", "description": "one line on who they are"},
            "their_usual": {"type": "array", "items": {"type": "string"}},
            "chains": {"type": "array", "items": {"type": "string"}},
            "threads": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "piece_title": {"type": "string"},
                        "piece_url": {"type": "string"},
                        "detail": {"type": "string"},
                        "quote": {"type": "string"},
                        "leap": {"type": "string"},
                        "move": {
                            "type": "string",
                            "enum": ["analogy", "inversion", "extension", "collision", "tension", "detail", "other"],
                        },
                        "why_fresh": {"type": "string"},
                        "opener": {"type": "string"},
                        "follow_up": {"type": "string"},
                    },
                    "required": ["title", "piece_title", "piece_url", "detail", "quote", "leap", "move",
                                 "why_fresh", "opener", "follow_up"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["who", "their_usual", "chains", "threads"],
        "additionalProperties": False,
    },
}


def load_sheet(path: Path) -> str:
    """What a guestprep sheet says they've already been asked, as prompt text."""
    data = json.loads(path.read_text())
    asked = sorted((c for c in data.get("clusters", []) if c.get("times_asked", 0) >= 2), key=lambda c: -c["times_asked"])
    lines = [f"- {c['canonical_question']} (asked in {c['times_asked']} interviews)" for c in asked[:40]]
    guide = data.get("guide") or {}
    ideas = [i["name"] for i in guide.get("ideas", [])]
    out = ""
    if lines:
        out += "Questions they've already been asked in several interviews:\n" + "\n".join(lines)
    if ideas:
        out += "\n\nTheir main, well-known ideas (from a research guide):\n" + "\n".join(f"- {i}" for i in ideas)
    return out.strip()


def research(client, model: str, effort: str, name: str, about: str, topic: str, count: int, cache_dir: Path,
             extra: str = "") -> dict | None:
    key = hashlib.sha1(f"{name}|{about}|{topic}|{count}|{model}|{extra}".lower().encode()).hexdigest()[:12]
    cache = cache_dir / "pitch" / f"{key}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < TTL:
        return json.loads(cache.read_text())
    user = (
        f"The person: {name}" + (f" ({about})" if about else "")
        + f"\nThe host's question or topic: {topic}\n\nWrite {count} threads."
        + (f"\n\n{extra}" if extra else "")
    )
    tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 8},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 6},
        SUBMIT_TOOL,
    ]
    try:
        got, _ = web.run_until_tool(client, model, SYSTEM, user, tools, "submit_threads", effort=effort,
                                    max_tokens=32000, rounds=12)
    except web.Refused:
        print("  the request was declined", file=sys.stderr)
        return None
    if got is None:
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(got, indent=1))
    return got


def verify_quotes(result: dict, cache_dir: Path, known_texts: dict[str, str]) -> None:
    """Mark each thread's quote verified=True/False by finding it on its page (or in writing we already read)."""
    for t in result.get("threads", []):
        if not t.get("quote"):
            t["verified"] = None
            continue
        url = t.get("piece_url", "")
        texts = []
        if url.split("#")[0] in known_texts:
            texts.append(known_texts[url.split("#")[0]])
        elif url.startswith("http"):
            got = web.page_text(url, cache_dir, quiet=True)
            if got:
                texts.append(_norm(got[1]))
        texts += list(known_texts.values())
        t["verified"] = any(quote_in(t["quote"], x) for x in texts)


def _esc(s: str) -> str:
    return " ".join(str(s).split())


def render(name: str, topic: str, result: dict) -> str:
    out = [f"# Threads for {_esc(name)}", "", f"_{_esc(result.get('who', ''))}_", "", f"**Your question:** {_esc(topic)}", ""]
    if result.get("their_usual"):
        out += ["**Steer clear of (what they always get asked or always say):** "
                + "; ".join(_esc(u) for u in result["their_usual"]), ""]
    for i, t in enumerate(result.get("threads", []), 1):
        out += [f"## {i}. {_esc(t['title'])}", f"_{t['move']}_ · from [{_esc(t['piece_title'])}]({t['piece_url']})", ""]
        out += [f"**In their work:** {_esc(t['detail'])}", ""]
        if t.get("quote"):
            flag = "" if t.get("verified") else "  \n> _⚠ couldn't find this exact wording on the page; check before quoting_"
            out += [f"> \"{_esc(t['quote'])}\"{flag}", ""]
        out += [f"**The leap:** {_esc(t['leap'])}", ""]
        out += [f"**Why it's fresh:** {_esc(t['why_fresh'])}", ""]
        out += [f"**Open with:** {_esc(t['opener'])}", ""]
        out += [f"**If they bite:** {_esc(t['follow_up'])}", ""]
    if result.get("chains"):
        out += ["## Chains to riff on", ""] + [f"- {_esc(c)}" for c in result["chains"]] + [""]
    return "\n".join(out)


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="guestprep pitch",
        description="Write email-opening threads that link someone's specific work to your question.",
    )
    p.add_argument("name", help='their full name, e.g. "Helen Macdonald"')
    p.add_argument("--topic", required=True, help="the question or topic you want to explore with them")
    p.add_argument("--about", default="", help='who they are, to rule out namesakes, e.g. "falconer and writer"')
    p.add_argument("-n", "--threads", type=int, default=5, help="how many threads (default 5)")
    p.add_argument("--writing", action="append", default=[], metavar="URL",
                   help="their Substack or a post URL, read directly (repeatable)")
    p.add_argument("--max-posts", type=int, default=10, help="posts to read per Substack (default 10)")
    p.add_argument("--papers", action="store_true", help="look up their publications on OpenAlex")
    p.add_argument("--openalex-author", default="", metavar="ID", help="OpenAlex author ID (A...); implies --papers")
    p.add_argument("--sheet", type=Path, help="a guestprep .json for them (default: guestprep-<name>.json here, if any)")
    p.add_argument("--model", default=None, help=f"model (default {DEFAULT_MODEL})")
    p.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--fast", action="store_true", help=f"cheaper: {FAST_MODEL} at medium")
    p.add_argument("-o", "--out", type=Path, help="output path (default pitch-<name>.md); a .json is written alongside")
    p.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache" / "guestprep")
    return p.parse_args(argv)


def run(args: argparse.Namespace, client) -> int:
    from .cli import _slug
    from .scout import slug

    model = FAST_MODEL if args.fast else args.model or DEFAULT_MODEL
    effort = args.effort or "medium"
    extra: list[str] = []
    known: dict[str, str] = {}

    sheet = args.sheet or Path(f"guestprep-{_slug(args.name)}.json")  # what `guestprep NAME` writes
    if sheet.exists():
        text = load_sheet(sheet)
        if text:
            print(f"Using {sheet} for what they've already been asked", file=sys.stderr)
            extra.append(text)
    elif args.sheet:
        print(f"  no such sheet: {sheet}", file=sys.stderr)

    if args.writing:
        print("Reading their writing...", file=sys.stderr)
        posts = writing.collect(args.writing, args.cache_dir, args.max_posts)
        print(f"  {len(posts)} pieces", file=sys.stderr)
        if posts:
            extra.append("Their own writing (read these closely; anchor threads in them where you can):\n\n"
                         + writing.for_prompt(posts))
            known.update({p["url"]: _norm(p["text"]) for p in posts})

    if args.papers or args.openalex_author:
        print("Looking up their publications on OpenAlex...", file=sys.stderr)
        try:
            author = papers.find_author(client, FAST_MODEL, args.name, args.about, args.cache_dir, args.openalex_author)
            works = papers.list_works(author, args.cache_dir, limit=30) if author else []
        except papers.PapersError as e:
            print(f"  papers skipped: {e}", file=sys.stderr)
            works = []
        if works:
            print(f"  {len(works)} publications", file=sys.stderr)
            extra.append("Their publications (newest first; abstracts included):\n" + papers.for_prompt(works))

    print(f"Reading {args.name}'s work and writing {args.threads} threads...", file=sys.stderr)
    result = research(client, model, effort, args.name, args.about, args.topic, args.threads, args.cache_dir,
                      "\n\n".join(extra))
    if not result or not result.get("threads"):
        print("Couldn't write threads for this person.", file=sys.stderr)
        return 1
    verify_quotes(result, args.cache_dir, known)
    quotes = [t for t in result["threads"] if t.get("quote")]
    if quotes:
        print(f"  {sum(bool(t['verified']) for t in quotes)} of {len(quotes)} quotes checked against their sources",
              file=sys.stderr)

    out = args.out or Path(f"pitch-{slug(args.name)}.md")
    out.write_text(render(args.name, args.topic, result), encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps({"name": args.name, "topic": args.topic, **result}, indent=1),
                                        encoding="utf-8")
    print(f"\nWrote {out} ({len(result['threads'])} threads)", file=sys.stderr)
    return 0
