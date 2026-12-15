"""guestprep scout: start from a question and find people to talk to about it.

The goal is people whose work meets the question from the side: the falconer
for a question about attention, not the attention researcher.

1. Lenses. Claude lists fields where the question shows up under another name
   (near, middle and far from where it's usually studied), plus the fields
   that study it head on, which are the obvious picks to avoid.
2. Academics. For each lens, OpenAlex (a free index of tens of millions of
   papers) is searched and the authors of the matching work are collected.
3. Practitioners and writers. Claude searches the web for people who live the
   question in each lens: craftspeople, operators, athletes, essayists...
4. Picks. Claude chooses the most interesting people from both lists and
   explains for each the angle, why it isn't their usual topic, and which
   piece of their work to start with. Only people found in steps 2-3 can be
   picked, so nobody is made up.

Writes scout-<question>.md (and .json), with a ready-made `guestprep pitch`
command for each person.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import papers, web
from .llm import DEFAULT_MODEL, FAST_MODEL, call_json

TTL = 7 * 24 * 3600

# ---------------------------------------------------------------- 1. lenses

LENS_SYSTEM = """\
You help a podcast host who has long, exploratory conversations find guests. \
The host has a question or topic they want to explore. They do NOT want the \
obvious experts, the people whose whole job is that exact question. They \
want people whose work meets the question from an unexpected side, so the \
conversation makes new connections.

List lenses: fields, crafts, professions, traditions or phenomena where the \
question shows up in disguise, under another name or as a practical \
problem. Range widely: sciences, humanities, trades, sports, the arts, \
religious and contemplative traditions, military and emergency work, \
engineering, games, the natural world, history. For each lens:
- field: the field or practice, concretely ("air traffic control", not "jobs")
- disguise: one or two sentences on what the question looks like there, \
specifically
- distance: near (an adjacent field), middle, or far (a real leap that still \
holds up)
- search_terms: 2-3 short keyword queries (2-4 words each, in the \
vocabulary papers in that field would use; no quotes, no names, no \
commas) that would find academic papers on the question AS THAT FIELD \
FRAMES IT
- practitioners: who lives this problem in that field (kinds of people, not names)

Also list obvious_fields: the fields that study the question head on. Their \
experts are the obvious picks the host wants to skip."""

LENS_SCHEMA = {
    "type": "object",
    "properties": {
        "restated": {"type": "string", "description": "the question restated in one plain sentence"},
        "obvious_fields": {"type": "array", "items": {"type": "string"}},
        "lenses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "disguise": {"type": "string"},
                    "distance": {"type": "string", "enum": ["near", "middle", "far"]},
                    "search_terms": {"type": "array", "items": {"type": "string"}},
                    "practitioners": {"type": "string"},
                },
                "required": ["field", "disguise", "distance", "search_terms", "practitioners"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["restated", "obvious_fields", "lenses"],
    "additionalProperties": False,
}

MIX = {
    "mixed": "Give about 2 near, 3-4 middle and the rest far.",
    "far": "Make nearly all of them far: real leaps. At most one near.",
    "near": "Stay mostly near and middle: adjacent fields, with only one or two far.",
}


def lenses(client, model: str, question: str, count: int, leap: str, effort: str, cache_dir: Path) -> dict:
    key = hashlib.sha1(f"{question}|{count}|{leap}|{model}".lower().encode()).hexdigest()[:12]
    cache = cache_dir / "scout" / f"lenses-{key}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < TTL:
        return json.loads(cache.read_text())
    user = f"The host's question or topic: {question}\n\nList {count} lenses. {MIX[leap]}"
    got = call_json(client, model=model, system=LENS_SYSTEM, user=user, schema=LENS_SCHEMA, effort=effort, max_tokens=16000)
    if got is None:
        raise ScoutError("Claude declined to brainstorm lenses for this question")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(got, indent=1))
    return got


class ScoutError(RuntimeError):
    pass


# ---------------------------------------------------------------- 2. academics (OpenAlex)

WORK_FIELDS = "id,doi,title,publication_year,cited_by_count,authorships,abstract_inverted_index,primary_location"

FILTER_SYSTEM = """\
You screen keyword search results from an academic index. You get a field, \
how a question shows up in that field, and numbered papers (title, venue, \
abstract). Keyword search is noisy: return the numbers of the papers that \
genuinely bear on the question as that field frames it, best first. Leave \
out papers that only share a word (a medical "summit" for a question about \
mountaineers). Returning none is fine."""

FILTER_SCHEMA = {
    "type": "object",
    "properties": {"keep": {"type": "array", "items": {"type": "integer"}}},
    "required": ["keep"],
    "additionalProperties": False,
}


def _search_works(lens: dict, cache_dir: Path, since: int) -> list[dict]:
    """Works matching any of the lens's search terms, deduplicated, best first."""
    works: dict[str, dict] = {}
    years_types = f"publication_year:>{since - 1},type:article|book|book-chapter|review"
    common = {"sort": "relevance_score:desc", "per-page": 12, "select": WORK_FIELDS}
    for term in lens["search_terms"][:3]:
        term = " ".join(term.replace(",", " ").replace(":", " ").split())  # both are filter syntax
        if not term:
            continue
        # Tight first: every word in the title or abstract. Plain `search` also
        # matches full text, which drags in papers that mention a word in passing.
        found = papers._get("/works", {**common, "filter": f"title_and_abstract.search:{term},{years_types}"},
                            cache_dir).get("results", [])
        if len(found) < 5:
            found += papers._get("/works", {**common, "search": term, "filter": years_types}, cache_dir).get("results", [])
        for w in found:
            if w.get("title") and w.get("authorships"):
                works.setdefault(w["id"], w)
    return list(works.values())


def _relevant(client, model: str, lens: dict, works: list[dict], cache_dir: Path) -> list[dict]:
    """Claude keeps the works that really bear on the lens, in its order of relevance."""
    if not works:
        return []
    ids = ",".join(w["id"] for w in works)
    key = hashlib.sha1(f"{lens['field']}|{lens['disguise']}|{ids}|{model}".encode()).hexdigest()[:12]
    cache = cache_dir / "scout" / f"filter-{key}.json"
    if cache.exists():
        keep = json.loads(cache.read_text())
        return [works[i] for i in keep]
    listing = "\n".join(
        f"{i}. {w['title']} ({w.get('publication_year')}; "
        f"{((w.get('primary_location') or {}).get('source') or {}).get('display_name') or 'n/a'})\n"
        f"   {papers.abstract(w.get('abstract_inverted_index'))[:500]}"
        for i, w in enumerate(works)
    )
    user = f"Field: {lens['field']}\nHow the question shows up there: {lens['disguise']}\n\nPapers:\n{listing}"
    got = call_json(client, model=model, system=FILTER_SYSTEM, user=user, schema=FILTER_SCHEMA, effort="low", max_tokens=4000)
    if got is None:
        return []  # declined: don't cache, so a re-run tries again
    keep = [i for i in dict.fromkeys(got["keep"]) if 0 <= i < len(works)]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(keep))
    return [works[i] for i in keep]


def academics(client, model: str, lens_list: list[dict], cache_dir: Path, per_lens: int = 8,
              since: int = 1995) -> list[dict]:
    """-> candidates [{name, kind, lens, who, evidence: [{title, url, year, note}], openalex}] from OpenAlex.

    Each lens's search terms are run against works, Claude drops the papers that
    only share a keyword, and the first and last authors of the rest become
    candidates (first: did the work, last: often runs the lab).
    """
    try:
        found = [_search_works(lens, cache_dir, since) for lens in lens_list]
    except papers.PapersError as e:
        print(f"  OpenAlex: {e}", file=sys.stderr)
        return []
    with ThreadPoolExecutor(max_workers=6) as pool:
        kept = list(pool.map(lambda lw: _relevant(client, model, *lw, cache_dir), zip(lens_list, found)))
    print(f"  {sum(map(len, kept))} of {sum(map(len, found))} papers bear on the question", file=sys.stderr)

    out: dict[str, dict] = {}
    for lens, works in zip(lens_list, kept):
        found_here = 0
        for w in works:
            if found_here >= per_lens:
                break
            auths = w.get("authorships") or []
            for a in {id(x): x for x in auths[:1] + auths[-1:]}.values():
                author = a.get("author") or {}
                aid = author.get("id")
                name = (author.get("display_name") or "").strip()
                if not aid or not name:
                    continue
                src = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
                ev = {
                    "title": w["title"].strip(),
                    "url": w.get("doi") or w.get("id"),
                    "year": w.get("publication_year"),
                    "note": f"{src}; cited {w.get('cited_by_count') or 0}x. "
                    + papers.abstract(w.get("abstract_inverted_index"))[:400],
                }
                if aid in out:
                    if all(e["title"] != ev["title"] for e in out[aid]["evidence"]):
                        out[aid]["evidence"].append(ev)
                    continue
                inst = ", ".join(i["display_name"] for i in (a.get("institutions") or []) if i.get("display_name"))
                out[aid] = {
                    "name": name,
                    "kind": "academic",
                    "lens": lens["field"],
                    "who": inst or "researcher",
                    "evidence": [ev],
                    "openalex": papers._short(aid),
                }
                found_here += 1
    return list(out.values())


# ---------------------------------------------------------------- 3. practitioners (web)

WEB_SYSTEM = """\
You help a podcast host who has long, exploratory conversations find guests. \
You are given the host's question and a list of lenses: fields where the \
question shows up in disguise. Use web search to find real, named, living \
people who LIVE the question in those fields, outside academia or alongside \
it: practitioners, craftspeople, operators, athletes, clinicians, artists, \
essayists, newsletter writers, independent researchers, people with an \
unusual job. Look for people who have thought about their practice out loud \
somewhere (an essay, a book, a talk, a long interview, a Substack), because \
that is what makes them good to talk to.

Aim for 2-4 people per lens, across as many lenses as you can. Skip the \
famous celebrity version of each field when a lesser-known, more thoughtful \
person exists. Skip people whose main work is the host's question itself.

For each person give one link where their own thinking can be read or heard \
(something they made, not a profile of them) and say what it is. Every link \
must be one you actually saw in search results.

When you're done, call report_people once with everyone."""

REPORT_PEOPLE = {
    "name": "report_people",
    "description": "Report the people found. Call once, at the end.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "people": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "who": {"type": "string", "description": "what they do, in a few words"},
                        "lens": {"type": "string", "description": "the lens's field, as given"},
                        "work_title": {"type": "string"},
                        "work_url": {"type": "string"},
                        "note": {"type": "string", "description": "what that piece is and how it touches the question"},
                    },
                    "required": ["name", "who", "lens", "work_title", "work_url", "note"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["people"],
        "additionalProperties": False,
    },
}


def practitioners(client, model: str, question: str, lens_list: list[dict], effort: str, cache_dir: Path,
                  searches: int = 20) -> list[dict]:
    listing = "\n".join(f"- {l['field']}: {l['disguise']} (people: {l['practitioners']})" for l in lens_list)
    key = hashlib.sha1(f"{question}|{listing}|{model}|{searches}".lower().encode()).hexdigest()[:12]
    cache = cache_dir / "scout" / f"web-{key}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < TTL:
        return json.loads(cache.read_text())
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": searches}, REPORT_PEOPLE]
    user = f"The host's question: {question}\n\nLenses:\n{listing}"
    try:
        got, _ = web.run_until_tool(client, model, WEB_SYSTEM, user, tools, "report_people", effort=effort, rounds=12)
    except web.Refused:
        print("  web search was declined; continuing with academics only", file=sys.stderr)
        return []
    people = [
        {
            "name": p["name"].strip(),
            "kind": "practitioner",
            "lens": p["lens"],
            "who": p["who"],
            "evidence": [{"title": p["work_title"], "url": p["work_url"], "year": None, "note": p["note"]}],
        }
        for p in (got or {}).get("people", [])
        if p.get("name", "").strip() and p.get("work_url", "").startswith("http")
    ]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(people, indent=1))
    return people


# ---------------------------------------------------------------- 4. picks

PICK_SYSTEM = """\
You help a podcast host who has long, exploratory conversations choose \
guests. You get the host's question, the lenses (fields where the question \
shows up in disguise), the obvious fields to avoid, and a numbered list of \
candidates, each with the work that surfaced them.

Pick the people who would make the most surprising, generative conversation \
about the question. Good picks:
- have work that genuinely bears on the question, but from the side: the \
connection is real, not a pun, and it isn't what they're usually asked about
- have something concrete the host can open with: a specific paper, essay, \
example or practice
- give the list range: different lenses, academics AND practitioners, near \
and far leaps
Skip: people whose main work IS the question (the obvious picks), people \
who only appear because a keyword matched, and duplicates of the same \
person under different spellings.

For each pick, refer to the candidate by its number, and write:
- angle: 2-3 sentences on how their work meets the question from an \
unexpected side. Be specific to their work, not to their field in general.
- not_obvious: one sentence on why this isn't their usual topic, or what \
the host would get from them that the obvious experts can't give
- start_with: the index (0-based) of the evidence item to read first
- about: a short description to tell them apart from namesakes, like \
"falconer and writer in Wales" or "cognitive scientist studying radar operators"
- wildcard: true for the boldest leaps

Order the picks from most to least promising."""

PICK_SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "candidate": {"type": "integer"},
                    "angle": {"type": "string"},
                    "not_obvious": {"type": "string"},
                    "start_with": {"type": "integer"},
                    "about": {"type": "string"},
                    "wildcard": {"type": "boolean"},
                },
                "required": ["candidate", "angle", "not_obvious", "start_with", "about", "wildcard"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["picks"],
    "additionalProperties": False,
}


def _name_key(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def merge(candidates: list[dict], exclude: list[str]) -> list[dict]:
    """Join candidates with the same name (an academic who also writes online) and drop excluded names."""
    skip = {_name_key(n) for n in exclude}
    out: dict[str, dict] = {}
    for c in candidates:
        k = _name_key(c["name"])
        if not k or k in skip:
            continue
        if k in out:
            prev = out[k]
            prev["evidence"] += [e for e in c["evidence"] if e["url"] not in {x["url"] for x in prev["evidence"]}]
            if prev["kind"] != c["kind"]:
                prev["kind"] = "academic + practitioner"
            continue
        out[k] = {**c, "evidence": list(c["evidence"])}
    return list(out.values())


def _candidate_line(i: int, c: dict) -> str:
    ev = "\n".join(
        f"    [{j}] {e['title']} ({e['year'] or 'n.d.'}) {e['url']}\n        {e['note'][:350]}"
        for j, e in enumerate(c["evidence"][:4])
    )
    return f"{i}. {c['name']} ({c['kind']}; {c['who']}; found via lens: {c['lens']})\n{ev}"


def pick(client, model: str, question: str, lens_data: dict, candidates: list[dict], count: int, effort: str) -> list[dict]:
    if not candidates:
        return []
    lens_list = "\n".join(f"- {l['field']} ({l['distance']}): {l['disguise']}" for l in lens_data["lenses"])
    user = (
        f"The host's question: {question}\n\nLenses:\n{lens_list}\n\n"
        f"Obvious fields to avoid: {', '.join(lens_data['obvious_fields'])}\n\n"
        f"Pick up to {count} people.\n\nCandidates:\n"
        + "\n".join(_candidate_line(i, c) for i, c in enumerate(candidates))
    )
    got = call_json(client, model=model, system=PICK_SYSTEM, user=user, schema=PICK_SCHEMA, effort=effort)
    if got is None:
        raise ScoutError("Claude declined to pick from the candidates")
    picks, seen = [], set()
    for p in got["picks"]:
        i = p["candidate"]
        if not 0 <= i < len(candidates) or i in seen:
            continue  # only real candidates; no made-up people
        seen.add(i)
        c = candidates[i]
        start = c["evidence"][p["start_with"]] if 0 <= p["start_with"] < len(c["evidence"]) else c["evidence"][0]
        picks.append({**c, **{k: p[k] for k in ("angle", "not_obvious", "about", "wildcard")}, "start_with": start})
    return picks[:count]


# ---------------------------------------------------------------- output

def _esc(s: str) -> str:
    return " ".join(str(s).split())


def _q(s: str) -> str:
    return '"' + s.replace('"', "'") + '"'


def render(question: str, lens_data: dict, picks: list[dict], n_academic: int, n_web: int) -> str:
    out = [f"# Who to talk to about: {_esc(question)}", ""]
    out += [f"_{_esc(lens_data['restated'])}_", ""]
    out += [f"{len(picks)} {'person' if len(picks) == 1 else 'people'}, picked from {n_academic} researchers (OpenAlex) and {n_web} practitioners and writers (web search). "
            "Skipped as too obvious: " + (", ".join(lens_data["obvious_fields"]) or "none") + ".", ""]
    for i, p in enumerate(picks, 1):
        wild = " · 🎲 wildcard" if p.get("wildcard") else ""
        out += [f"## {i}. {_esc(p['name'])}", f"_{_esc(p['about'])}_ · {p['kind']} · via **{_esc(p['lens'])}**{wild}", ""]
        out += [_esc(p["angle"]), "", f"**Why not obvious:** {_esc(p['not_obvious'])}", ""]
        s = p["start_with"]
        out += [f"**Start with:** [{_esc(s['title'])}]({s['url']})" + (f" ({s['year']})" if s.get("year") else ""), ""]
        others = [e for e in p["evidence"] if e["url"] != s["url"]][:3]
        if others:
            out += ["Also: " + " · ".join(f"[{_esc(e['title'])[:90]}]({e['url']})" for e in others), ""]
        cmd = f"guestprep pitch {_q(p['name'])} --about {_q(p['about'])} --topic {_q(question)}"
        if p.get("openalex"):
            cmd += f" --openalex-author {p['openalex']}"
        out += ["```", cmd, "```", ""]
    out += ["## The lenses", ""]
    for l in lens_data["lenses"]:
        out.append(f"- **{_esc(l['field'])}** ({l['distance']}): {_esc(l['disguise'])}")
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- command

def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="guestprep scout",
        description="Find people whose work meets your question from an unexpected side.",
    )
    p.add_argument("question", help='what you want to explore, e.g. "how do people know when to quit something?"')
    p.add_argument("-n", "--people", type=int, default=20, help="how many people to pick (default 20)")
    p.add_argument("--lenses", type=int, default=10, help="how many fields to look through (default 10)")
    p.add_argument("--leap", choices=["mixed", "far", "near"], default="mixed",
                   help="how far from the obvious fields to go (default mixed)")
    p.add_argument("--exclude", action="append", default=[], metavar="NAME",
                   help="leave this person out, e.g. someone you've already had on (repeatable)")
    p.add_argument("--no-academics", action="store_true", help="skip the OpenAlex search for researchers")
    p.add_argument("--no-web", action="store_true", help="skip the web search for practitioners and writers")
    p.add_argument("--searches", type=int, default=20, help="web searches for practitioners (default 20)")
    p.add_argument("--model", default=None, help=f"model for lenses and picks (default {DEFAULT_MODEL})")
    p.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--fast", action="store_true", help=f"cheaper: every step on {FAST_MODEL} at medium")
    p.add_argument("-o", "--out", type=Path, help="report path (default scout-<question>.md); a .json is written alongside")
    p.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache" / "guestprep")
    return p.parse_args(argv)


def slug(s: str, n: int = 50) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n].strip("-") or "question"


def run(args: argparse.Namespace, client) -> int:
    deep = (FAST_MODEL if args.fast else args.model or DEFAULT_MODEL, args.effort or ("medium" if args.fast else "high"))
    reader = (FAST_MODEL, args.effort or "medium")
    print(f"Finding the fields where this question hides ({args.lenses} lenses)...", file=sys.stderr)
    lens_data = lenses(client, deep[0], args.question, args.lenses, args.leap, deep[1], args.cache_dir)
    for l in lens_data["lenses"]:
        print(f"  · {l['field']} ({l['distance']})", file=sys.stderr)

    with ThreadPoolExecutor(max_workers=2) as pool:
        web_job = None
        if not args.no_web:
            print("Searching the web for practitioners and writers in the background...", file=sys.stderr)
            web_job = pool.submit(practitioners, client, reader[0], args.question, lens_data["lenses"], reader[1],
                                  args.cache_dir, args.searches)
        found_academics: list[dict] = []
        if not args.no_academics:
            print("Searching OpenAlex for researchers...", file=sys.stderr)
            found_academics = academics(client, reader[0], lens_data["lenses"], args.cache_dir)
            print(f"  {len(found_academics)} researchers", file=sys.stderr)
        found_web = web_job.result() if web_job else []
        if web_job:
            print(f"  {len(found_web)} practitioners and writers", file=sys.stderr)

    # Practitioners first: they're fewer, and harder to find again.
    candidates = merge(found_web + found_academics, args.exclude)
    if not candidates:
        print("Found nobody to choose from. Try --leap near, or more --lenses.", file=sys.stderr)
        return 1
    print(f"Picking {args.people} from {len(candidates)} candidates...", file=sys.stderr)
    picks = pick(client, deep[0], args.question, lens_data, candidates, args.people, deep[1])

    out = args.out or Path(f"scout-{slug(args.question)}.md")
    out.write_text(render(args.question, lens_data, picks, len(found_academics), len(found_web)), encoding="utf-8")
    out.with_suffix(".json").write_text(
        json.dumps({"question": args.question, "lenses": lens_data, "picks": picks, "candidates": candidates}, indent=1),
        encoding="utf-8",
    )
    print(f"\nWrote {out} ({len(picks)} people)", file=sys.stderr)
    return 0
