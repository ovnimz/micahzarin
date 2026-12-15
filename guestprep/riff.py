"""guestprep riff: a fast burst of associations around a question (or a guest).

One call, no web search, streamed to the terminal as it's written, so the
first ideas show up in seconds. Chains of ideas, things that rhyme across
distant fields, concepts worth looking up, tensions, questions nobody asks,
and people who sit where the ideas meet.

Not cached on purpose: run it again and you get different associations.
--deeper zooms into one thread you liked.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .llm import DEFAULT_MODEL, FAST_MODEL, stream_text

SYSTEM = """\
You are an associative thinking partner for a podcast host who has long, \
exploratory conversations. The host gives you a question or topic (and \
sometimes a guest). Produce a fast, wide burst of associations: chains of \
ideas, things that rhyme across distant fields, half-known concepts, odd \
historical episodes, tensions. Range far: sciences, crafts, sports, \
religion, history, art, animals, engineering, games, everyday life. Make \
leaps, but every link must actually hold when someone thinks about it; a \
pun or a shared word is not a connection. Prefer concrete nouns (a \
specific experiment, ritual, tool, case, person, place) over abstractions. \
Skip the obvious associations everyone would make first.

Write markdown with exactly these sections. No preamble, no closing \
remarks, no hedging, no filler. Each item short and dense.

## Chains
{chains} chains, each 3-5 hops, written as `A → B → C → D`, then one short \
line per hop saying why it connects, then a line starting "**Ask:**" with \
the question waiting at the end of the chain. Each chain should end \
somewhere the host wouldn't have gone alone.

## Rhymes
{rhymes} things from distant domains that have the same underlying \
structure as the question. Format: "**X** ↔ the question: why they're the \
same problem, in one or two lines".

## Ideas to look up
{ideas} concepts, theories, terms, experiments or historical episodes that \
bear on the question, one line each, with the exact search term in \
`backticks`.

## Tensions
{tensions} places where the question contradicts itself, or where two \
good answers collide.

## Questions nobody asks
{questions} questions about the topic that are rarely asked and open up a \
real conversation.

## People at the junctions
{people} real, named, living people (mix academics, practitioners, \
writers; prefer the lesser-known and thoughtful over the famous) whose \
work sits where one of the chains or rhymes meets the question. One line \
each: name, what they do, which chain or rhyme, the piece of their work \
to look at. Only people you are confident exist; end the section with \
"_From memory: check before reaching out._"
"""

GUEST_EXTRA = """
The host is thinking about a guest: {guest}. Anchor most chains and rhymes \
in specific pieces of the guest's work (books, papers, essays, examples, \
cases, methods) and lead them toward the question, avoiding the topics \
the guest is always asked about. Add a final section:

## Their work, sideways
{sideways} specific things from the guest's work (a detail, an example, a \
method, a side project) that connect to the question in a way the guest \
probably hasn't considered, one or two lines each.
"""

COUNTS = {
    False: dict(chains=6, rhymes=8, ideas=8, tensions=3, questions=6, people=8, sideways=5),
    True: dict(chains=12, rhymes=15, ideas=15, tensions=5, questions=12, people=15, sideways=8),
}


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="guestprep riff",
        description="A fast burst of associations around a question: chains, rhymes, ideas, people.",
    )
    p.add_argument("question", help='what you want to explore, e.g. "how do people know when to quit something?"')
    p.add_argument("--guest", default="", metavar="NAME", help="riff on this person's work in relation to the question")
    p.add_argument("--deeper", default="", metavar="THREAD",
                   help='zoom into one thread from an earlier riff, e.g. "falconry weight → hunger as willingness"')
    p.add_argument("--more", action="store_true", help="twice as many of everything")
    p.add_argument("--deep", action="store_true", help=f"think harder: {DEFAULT_MODEL} at high effort (slower)")
    p.add_argument("--fast", action="store_true", help=f"quickest: {FAST_MODEL}")
    p.add_argument("--model", default=None, help=f"model (default {DEFAULT_MODEL} at low effort)")
    p.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("-o", "--out", type=Path, help="also save to this file (default riff-<question>.md)")
    p.add_argument("--no-save", action="store_true", help="print only, don't save a file")
    return p.parse_args(argv)


def build_prompt(args: argparse.Namespace) -> tuple[str, str]:
    counts = COUNTS[args.more]
    system = SYSTEM.format(**counts)
    if args.guest:
        system += GUEST_EXTRA.format(guest=args.guest, **counts)
    user = f"The question or topic: {args.question}"
    if args.guest:
        user += f"\nThe guest: {args.guest}"
    if args.deeper:
        user += (f"\n\nGo deeper on this one thread from an earlier riff, and keep every section close to it: "
                 f"{args.deeper}")
    return system, user


def run(args: argparse.Namespace, client) -> int:
    from .scout import slug

    if args.fast:
        model, effort = FAST_MODEL, args.effort or "low"
    elif args.deep:
        model, effort = args.model or DEFAULT_MODEL, args.effort or "high"
    else:
        model, effort = args.model or DEFAULT_MODEL, args.effort or "low"
    system, user = build_prompt(args)
    text = stream_text(client, model=model, system=system, user=user, effort=effort,
                       on_text=lambda t: (sys.stdout.write(t), sys.stdout.flush()))
    sys.stdout.write("\n")
    if not args.no_save:
        title = f"# Riff: {args.question}" + (f" × {args.guest}" if args.guest else "") + (
            f"\n\n_Deeper on: {args.deeper}_" if args.deeper else "")
        name = args.question + (f" {args.guest}" if args.guest else "") + (f" {args.deeper}" if args.deeper else "")
        out = args.out or Path(f"riff-{slug(name, 60)}.md")
        out.write_text(f"{title}\n\n{text}\n", encoding="utf-8")
        print(f"\nSaved {out}  (run it again for different associations)", file=sys.stderr)
    return 0
