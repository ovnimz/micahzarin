"""guestprep: list the questions a guest has already been asked on other podcasts."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from . import books, cluster, discover, extract, guide, papers, pitch, report, riff, scout, suggest, transcripts, web, writing
from .llm import DEFAULT_MODEL, FAST_MODEL, LLMError, make_client
from .plan import make_plan
from .models import Episode

BLOCKED_HELP = """\
YouTube is refusing transcript requests from this network ("sign in to confirm
you're not a bot"). Common on cloud/datacenter IPs and VPNs. Fixes, easiest first:
  - add --cookies-from-browser chrome (or safari / firefox), using a browser
    where you're logged in to YouTube
  - turn off any VPN, or run from your own computer / home network
  - pass --proxy http://user:pass@host:port (a residential proxy)
  - download transcripts yourself and pass --transcripts DIR"""

RATE_LIMIT_HELP = """\
YouTube is rate-limiting this network (HTTP 429: too many requests recently).
It clears up on its own. Options:
  - wait 30-60 minutes and run the same command again. Transcripts already
    downloaded are saved, so it picks up where it left off
  - add --cookies-from-browser chrome (or safari / firefox) to use your
    YouTube login, which gets a much higher limit
  - use -n 8 to fetch fewer interviews per run"""

RATE_LIMIT_WAITS = (60, 180)  # seconds to back off before retrying after a 429


NO_KEY_HELP = """\
ANTHROPIC_API_KEY isn't set in this Terminal window.
  - If you added it to ~/.zshrc, open a new Terminal window (or run: source ~/.zshrc),
    then cd back here and run: source .venv/bin/activate
  - Or set it just for this window: export ANTHROPIC_API_KEY=sk-ant-...
  - Or run without Claude (rough results): add --no-llm"""


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "guest"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="guestprep", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='also:\n'
               '  guestprep riff "a question"             a fast burst of associations: chains, rhymes, ideas, people\n'
               '  guestprep scout "a question"            find people whose work meets it from an unexpected side\n'
               '  guestprep pitch "Name" --topic "..."    threads to open an email with\n'
               '  (add -h to either for options)',
    )
    p.add_argument("guest", help='Guest\'s full name, e.g. "Morgan Housel"')
    p.add_argument("-n", "--max-interviews", type=int, default=15, help="stop after this many usable interviews (default 15)")
    p.add_argument("--per-query", type=int, default=15, help="YouTube results per search query (default 15)")
    p.add_argument("--min-minutes", type=float, default=20, help="ignore videos shorter than this; filters out clips (default 20)")
    p.add_argument("--about", default="", help='who the guest is, to rule out namesakes, e.g. "Australian VET and tertiary education policy expert"')
    p.add_argument("--topic", default="", help='focus the prep sheet on one topic, e.g. "being a person"')
    p.add_argument("--query", action="append", default=[], help="extra YouTube search query (repeatable)")
    p.add_argument("--url", action="append", default=[], help="YouTube URL of a known appearance (repeatable)")
    p.add_argument("--urls-file", type=Path, help="file with one YouTube URL per line")
    p.add_argument("--no-search", action="store_true", help="only use --url / --urls-file / --transcripts (and --web)")
    p.add_argument("--web", action="store_true", help="also search the whole web (podcast sites, written interviews, talks) with Claude")
    p.add_argument("--no-suggest", action="store_true", help="skip writing fresh questions and no-context prompts")
    p.add_argument("--writing", action="append", default=[], metavar="URL",
                   help="the guest's Substack (whole archive) or a post/blog URL; repeatable")
    p.add_argument("--book", "--pdf", dest="book", action="append", default=[], type=Path, metavar="PDF",
                   help="a PDF of the guest's book or paper, or a folder of PDFs; repeatable. Read in full for the guide")
    p.add_argument("--papers", action="store_true",
                   help="find their academic papers on OpenAlex: abstracts go to the guide, free PDFs are read in full")
    p.add_argument("--max-papers", type=int, default=6, help="free paper PDFs to read in full with --papers (default 6)")
    p.add_argument("--openalex-author", default="", metavar="ID",
                   help="OpenAlex author ID (A...) to use with --papers, if it picks the wrong person")
    p.add_argument("--dense", action="store_true",
                   help="treat the guest as dense/academic: the guide and questions think harder (automatic with --book/--papers)")
    p.add_argument("--max-posts", type=int, default=25, help="posts to read per Substack (default 25)")
    p.add_argument("--no-guide", action="store_true", help="skip the researched guide (bio, ideas, quotes, reading list)")
    p.add_argument("--transcripts", type=Path, help="directory of transcripts you already have (.txt .vtt .srt .json3)")
    p.add_argument("--cookies-from-browser", metavar="BROWSER", help="use YouTube login cookies from chrome / safari / firefox / edge / brave")
    p.add_argument("--cookies", help="Netscape cookies.txt for YouTube (alternative to --cookies-from-browser)")
    p.add_argument("--proxy", help="HTTP(S) proxy URL for YouTube requests")
    p.add_argument("--model", default=None,
                   help=f"model for grouping, the guide and fresh questions (default {DEFAULT_MODEL})")
    p.add_argument("--reader-model", default=None,
                   help=f"model that reads interviews and searches the web (default {FAST_MODEL})")
    p.add_argument("--effort", default=None, choices=["low", "medium", "high", "xhigh", "max"],
                   help="use this effort at every stage (default: chosen per stage, see the README)")
    p.add_argument("--fast", action="store_true", help=f"cheapest, quickest run: every stage on {FAST_MODEL} at medium")
    p.add_argument("--no-llm", action="store_true", help="keyword heuristics instead of Claude (rough; no API key needed)")
    p.add_argument("--worn-min", type=int, default=3, help="interviews a question must appear in to count as worn out (default 3)")
    p.add_argument("-o", "--out", type=Path, help="report path (default guestprep-<guest>.md); a .json is written alongside")
    p.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache" / "guestprep")
    p.add_argument("--list-only", action="store_true", help="just print the candidate videos and exit")
    return p.parse_args(argv)


def gather_episodes(args: argparse.Namespace, on_episode=None) -> tuple[list[Episode], list[dict]]:
    """-> (interviews with transcripts, audio-only appearances found on the web).

    on_episode(ep) is called as each transcript arrives, so analysis can start
    while the rest are still downloading.
    """
    episodes: list[Episode] = []
    audio_only: list[dict] = []

    def add(ep: Episode) -> None:
        episodes.append(ep)
        if on_episode:
            on_episode(ep)

    if args.transcripts:
        for video, segs in transcripts.local_videos(args.transcripts):
            add(Episode(video=video, segments=segs))
        print(f"Loaded {len(episodes)} local transcript(s) from {args.transcripts}", file=sys.stderr)

    urls = list(args.url)
    if args.urls_file:
        urls += [l.strip() for l in args.urls_file.read_text().splitlines() if l.strip() and not l.startswith("#")]
    candidates = discover.videos_from_urls(urls, args.guest)

    web_search: Future | None = None
    if args.web:
        print(f"Searching the web for {args.guest} in the background...", file=sys.stderr)
        bg = ThreadPoolExecutor(max_workers=1)
        web_search = bg.submit(web.discover, make_client(), args.plan.model("web"), args.guest, args.about, args.cache_dir, args.topic,
            args.plan.effort("web"))
        bg.shutdown(wait=False)

    if candidates:
        discover.fill_metadata(candidates, args.proxy, args.cookies)

    if not args.no_search:
        print(f"Searching YouTube for {args.guest}...", file=sys.stderr)
        found = discover.search_youtube(
            args.guest, args.per_query, args.min_minutes, args.proxy, args.cookies,
            args.query
            + ([f'"{args.guest}" {args.about}'] if args.about else [])
            + ([f'"{args.guest}" {args.topic}'] if args.topic else []),
        )
        known = {v.id for v in candidates}
        candidates += [v for v in found if v.id not in known]
        print(f"  {len(found)} long-form candidates ({sum(v.confirmed for v in found)} name the guest)", file=sys.stderr)

    if web_search is not None:
        found = web_search.result()
        yt_urls, pages, audio_only = web.split_appearances(found)
        print(f"  {len(found)} appearances: {len(yt_urls)} YouTube, {len(pages)} pages, {len(audio_only)} audio-only", file=sys.stderr)
        known = {v.id for v in candidates}
        extra = [v for v in discover.videos_from_urls(yt_urls, args.guest) if v.id not in known]
        if extra:
            discover.fill_metadata(extra, args.proxy, args.cookies)
        candidates = extra + candidates  # links Claude vetted go first
        for a in pages:
            if args.list_only:
                print(f"🌐 {a['url']}  [{a.get('outlet', '')}] {a.get('title', '')}")
                continue
            got = web.fetch_page(a, args.cache_dir)
            if got is None:
                print(f"  no readable transcript: {a['url']}", file=sys.stderr)
                continue
            video, segs = got
            print(f"  ✓ {video.title} [{video.channel}]", file=sys.stderr)
            add(Episode(video=video, segments=segs))
        if args.list_only:
            for a in audio_only:
                print(f"🔈 {a['url']}  [{a.get('outlet', '')}] {a.get('title', '')}")

    if args.list_only:
        for v in candidates:
            mark = "✓" if v.confirmed else "?"
            print(f"{mark} {v.link()}  [{v.channel}] {v.title}")
        sys.exit(0)

    for v in candidates:
        if len(episodes) >= args.max_interviews:
            break
        was_cached = transcripts.cache_path(v, args.cache_dir).exists()
        try:
            segs = _fetch_with_backoff(v, args)
        except transcripts.TranscriptRateLimited as e:
            print(f"\n  rate-limited: {e}\n\n{RATE_LIMIT_HELP}\n", file=sys.stderr)
            break
        except transcripts.TranscriptBlocked as e:
            print(f"\n  blocked: {e}\n\n{BLOCKED_HELP}\n", file=sys.stderr)
            break
        if not was_cached:
            time.sleep(1)  # be gentle; YouTube rate-limits bursts
        if not segs:
            continue
        if not v.confirmed:
            text = " ".join(s.text for s in segs)
            if not discover.mentions_guest(text, args.guest):
                print(f"  skip (guest not mentioned): {v.title}", file=sys.stderr)
                continue
            v.confirmed = True
        print(f"  ✓ {v.title} [{v.channel}]", file=sys.stderr)
        add(Episode(video=v, segments=segs))

    return episodes, audio_only


def _fetch_with_backoff(v, args) -> list:
    for wait in (*RATE_LIMIT_WAITS, None):
        try:
            return transcripts.fetch_youtube(v, args.cache_dir, args.proxy, args.cookies)
        except transcripts.TranscriptRateLimited:
            if wait is None:
                raise
            print(f"  YouTube says too many requests; waiting {wait}s before retrying...", file=sys.stderr)
            time.sleep(wait)
    raise AssertionError("unreachable")


def _read_papers(args: argparse.Namespace, client) -> tuple[list[dict], list[dict]]:
    """-> (works listed on OpenAlex, free PDFs among them read like books). Never raises."""
    try:
        author = papers.find_author(
            client, args.plan.model("web"), args.guest, args.about, args.cache_dir, args.openalex_author
        )
        if author is None:
            return [], []
        works = papers.list_works(author, args.cache_dir)
        pdfs = papers.download_pdfs(works, args.cache_dir, args.max_papers)
    except papers.PapersError as e:
        print(f"  papers skipped: {e}", file=sys.stderr)
        return [], []
    read = books.collect(
        [p for p, _ in pdfs], client, args.plan.model("books"), args.guest, args.cache_dir, args.plan.effort("books"),
        titles={str(p): t for p, t in pdfs},
    ) if pdfs else []
    return works, read


def run(args: argparse.Namespace) -> int:
    suggestions = None
    guide_data = None
    if args.no_llm:
        episodes, audio_only = gather_episodes(args)
        if not episodes:
            print("No usable interviews found yet.", file=sys.stderr)
            return 1
        for ep in episodes:
            extract.extract_heuristic(ep)
        clusters = cluster.cluster_heuristic(episodes)
    else:
        client = make_client()
        plan = args.plan

        def work(ep: Episode) -> Episode | None:
            try:
                ok = extract.extract_with_claude(
                    client, plan.model("transcripts"), args.guest, ep, args.cache_dir, args.about,
                    effort=plan.effort("transcripts"),
                )
            except LLMError as e:
                print(f"  extraction failed for {ep.video.title}: {e}", file=sys.stderr)
                return None
            if not ok:
                print(f"  dropped (not an interview of {args.guest}): {ep.video.title}", file=sys.stderr)
                return None
            print(f"  {len(ep.questions):3d} questions · {ep.video.title}", file=sys.stderr)
            return ep

        with ThreadPoolExecutor(max_workers=8) as pool:
            pending: list[Future] = []
            posts_job = books_job = papers_job = None
            if args.book:
                print("Reading their books in the background...", file=sys.stderr)
                books_job = pool.submit(
                    books.collect, args.book, client, plan.model("books"), args.guest, args.cache_dir, plan.effort("books"),
                )
            if args.papers:
                print("Looking up their papers on OpenAlex in the background...", file=sys.stderr)
                papers_job = pool.submit(_read_papers, args, client)
            if args.writing:
                print("Reading their writing in the background...", file=sys.stderr)
                posts_job = pool.submit(writing.collect, args.writing, args.cache_dir, args.max_posts)
            episodes, audio_only = gather_episodes(args, on_episode=lambda ep: pending.append(pool.submit(work, ep)))
            print(f"Reading {len(episodes)} interview(s)...", file=sys.stderr)
            episodes = [ep for ep in (f.result() for f in pending) if ep is not None]
            posts = posts_job.result() if posts_job else []
            if posts:
                print(f"  {len(posts)} pieces of their writing", file=sys.stderr)
            book_list = books_job.result() if books_job else []
            works, paper_books = papers_job.result() if papers_job else ([], [])
            if works:
                print(f"  {len(works)} papers listed, {len(paper_books)} read in full", file=sys.stderr)
            book_list += paper_books
            bibliography = papers.for_prompt(works)
            if book_list:
                sections = sum(len(b["digests"]) for b in book_list)
                print(f"  {len(book_list)} book(s) read ({sections} sections)", file=sys.stderr)
            if not episodes and not posts and not book_list and not works:
                print("No usable interviews, writing or books found.", file=sys.stderr)
                return 1

            guide_job = None
            if not args.no_guide:
                print("Researching the guide in the background (background, ideas, quotes, reading list)...", file=sys.stderr)
                guide_job = pool.submit(
                    guide.build_guide, client, plan.model("guide"), args.guest, args.about, args.topic, episodes, args.cache_dir,
                    plan.effort("guide"), posts, book_list, bibliography,
                )
            print("Grouping repeat questions across interviews...", file=sys.stderr)
            clusters = cluster.cluster_with_claude(
                client, plan.model("grouping"), args.guest, episodes, args.topic, effort=plan.effort("grouping")
            )
            if not args.no_suggest:
                print("Writing fresh questions...", file=sys.stderr)
                suggestions = suggest.suggest(
                    client, plan.model("questions"), args.guest, args.about, episodes, clusters, args.topic,
                    plan.effort("questions"), posts, book_list, papers.titles(works),
                )
            if guide_job is not None:
                print("Finishing the guide...", file=sys.stderr)
                try:
                    guide_data = guide_job.result()
                except Exception as e:  # keep the questions even if the research step fails
                    print(f"  guide failed ({type(e).__name__}: {e}); writing the sheet without it", file=sys.stderr)
            if guide_data:
                quotes = [q for i in guide_data.get("ideas", []) for q in i.get("quotes", [])]
                bad = sum(not q.get("verified") for q in quotes)
                print(f"  {len(quotes)} quotes, {len(quotes) - bad} checked against their sources", file=sys.stderr)

    out = args.out or Path(f"guestprep-{_slug(args.guest)}.md")
    out.write_text(
        report.render_markdown(args.guest, episodes, clusters, args.worn_min, suggestions, audio_only, args.topic, guide_data),
        encoding="utf-8",
    )
    out.with_suffix(".json").write_text(
        json.dumps(report.to_json(args.guest, episodes, clusters, suggestions, audio_only, guide_data), indent=1),
        encoding="utf-8",
    )
    worn = sum(c.times_asked >= args.worn_min and c.on_topic for c in clusters)
    print(f"\nWrote {out} ({worn} worn-out questions across {len(episodes)} interviews)", file=sys.stderr)
    return 0


def _has_key() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    print(NO_KEY_HELP, file=sys.stderr)
    return False


def _guarded(fn) -> int:
    """Run fn(), turning the usual API problems into one clear line instead of a traceback."""
    try:
        return fn()
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        import anthropic

        if isinstance(e, anthropic.AuthenticationError) or "Could not resolve authentication" in str(e):
            detail = getattr(e, "message", None) or str(e)
            print(f"Claude API authentication failed: {detail}", file=sys.stderr)
            print("Check the key with: echo ${ANTHROPIC_API_KEY:0:12}  (open a new Terminal window after changing ~/.zshrc)",
                  file=sys.stderr)
            return 2
        if isinstance(e, anthropic.APIConnectionError):
            print(f"Couldn't reach the Claude API: {e}", file=sys.stderr)
            return 2
        if isinstance(e, (LLMError, scout.ScoutError)):
            print(f"Stopped: {e}", file=sys.stderr)
            return 1
        raise


def subcommand(name: str, argv: list[str]) -> int:
    """`guestprep riff ...`, `guestprep scout ...` and `guestprep pitch ...`."""
    mod = {"riff": riff, "scout": scout, "pitch": pitch}[name]
    args = mod.parse_args(argv)
    if not _has_key():
        return 2
    return _guarded(lambda: mod.run(args, make_client()))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("riff", "scout", "pitch"):
        return subcommand(argv[0], argv[1:])
    args = parse_args(argv)
    args.plan = make_plan(
        fast=args.fast, dense=args.dense or bool(args.book or args.papers),
        model=args.model, reader_model=args.reader_model, effort=args.effort,
    )
    if not (args.no_llm or args.list_only):
        print(args.plan.describe(), file=sys.stderr)
    if args.cookies_from_browser:
        args.cookies = f"browser:{args.cookies_from_browser.lower()}"
    if args.papers and args.no_llm:
        print("--papers uses Claude to pick the right author and read the PDFs, so it can't be combined with --no-llm.",
              file=sys.stderr)
        return 2
    if args.book and args.no_llm:
        print("--book uses Claude to read the PDFs, so it can't be combined with --no-llm.", file=sys.stderr)
        return 2
    if args.web and args.no_llm:
        print("--web uses Claude to search, so it can't be combined with --no-llm.", file=sys.stderr)
        return 2
    needs_claude = args.web or not (args.no_llm or args.list_only)
    if needs_claude and not _has_key():
        return 2
    return _guarded(lambda: run(args))


if __name__ == "__main__":
    sys.exit(main())
