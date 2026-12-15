import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from guestprep import books, cli, papers, plan, cluster, discover, extract, report, transcripts
from guestprep.models import Cluster, Episode, Question, Segment, Video, format_timestamp, parse_timestamp

FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------- parsing

def test_timestamps_roundtrip():
    assert parse_timestamp("1:02:03") == 3723
    assert parse_timestamp("[12:34]") == 754
    assert parse_timestamp("") is None
    assert parse_timestamp("abc") is None
    assert format_timestamp(3723) == "1:02:03"
    assert format_timestamp(754) == "12:34"


def test_video_id_from_url():
    vid = "JKoDsRyZUZk"
    for u in (f"https://www.youtube.com/watch?v={vid}&t=30s", f"https://youtu.be/{vid}", f"https://youtube.com/live/{vid}", vid):
        assert discover.video_id_from_url(u) == vid
    assert discover.video_id_from_url("https://example.com") is None


def test_mentions_guest():
    assert discover.mentions_guest("Morgan Housel on wealth", "Morgan Housel")
    assert discover.mentions_guest("so housel what do you think", "Morgan Housel")
    assert not discover.mentions_guest("Morgan Freeman", "Morgan Housel")
    # very short last names alone are too ambiguous
    assert not discover.mentions_guest("the li family", "Jet Li")
    assert discover.mentions_guest("an interview with jet li", "Jet Li")


def test_parse_json3():
    raw = json.dumps({"events": [{"tStartMs": 1500, "segs": [{"utf8": "hello "}, {"utf8": "there"}]}, {"tStartMs": 2000, "segs": [{"utf8": "\n"}]}]})
    assert transcripts.parse_json3(raw) == [Segment(start=1.5, text="hello there")]


def test_parse_vtt_dedupes_rolling_lines():
    raw = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello <c>world</c>\n\n00:00:02.000 --> 00:00:03.000\nhello world\nnext line\n"
    segs = transcripts.parse_cues(raw)
    assert [s.text for s in segs] == ["hello world", "next line"]
    assert segs[0].start == 1.0


def test_local_loading_all_formats():
    vids = transcripts.local_videos(FIXTURES)
    assert [v.title for v, _ in vids] == ["ep1", "ep2", "ep3"]
    ep1 = vids[0][1]
    assert ep1[1].start == 40 and ep1[1].text.startswith("So Jane")
    assert vids[2][1][1].start == 30  # srt comma millis


def test_prompt_text_has_timestamps():
    segs = [Segment(0, "a"), Segment(5, "b"), Segment(25, "c")]
    assert transcripts.to_prompt_text(segs) == "[0:00] a b\n[0:25] c"


def test_search_filters_and_dedupes(monkeypatch):
    entries = [
        {"id": "AAAAAAAAAAA", "title": "Jane Ortiz on money", "duration": 3600, "channel": "Show A"},
        {"id": "BBBBBBBBBBB", "title": "Clip", "duration": 60, "channel": "Show A"},
        {"id": "CCCCCCCCCCC", "title": "The Savings Expert!", "duration": 4000, "channel": "Show B"},
        {"id": "DDDDDDDDDDD", "title": "Jane Ortiz FULL", "duration": 3630, "channel": "Show A"},  # re-upload
        {"id": "UCchannelid_xx", "title": "a channel", "channel": "x"},
    ]

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def extract_info(self, q, download): return {"entries": entries}

    import yt_dlp
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    found = discover.search_youtube("Jane Ortiz", per_query=5, min_minutes=20)
    assert [v.id for v in found] == ["AAAAAAAAAAA", "CCCCCCCCCCC"]
    assert found[0].confirmed and not found[1].confirmed


def test_blocked_detection(monkeypatch, tmp_path):
    def boom(*a):
        raise RuntimeError("Sign in to confirm you're not a bot")
    monkeypatch.setattr(transcripts, "_via_transcript_api", boom)
    monkeypatch.setattr(transcripts, "_via_ytdlp", boom)
    with pytest.raises(transcripts.TranscriptBlocked):
        transcripts.fetch_youtube(Video(id="AAAAAAAAAAA", title="t"), tmp_path)


def test_transcript_cache(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(transcripts, "_via_transcript_api", lambda vid, proxy: calls.append(vid) or [Segment(1.0, "hi")])
    v = Video(id="AAAAAAAAAAA", title="t")
    assert transcripts.fetch_youtube(v, tmp_path) == [Segment(1.0, "hi")]
    assert transcripts.fetch_youtube(v, tmp_path) == [Segment(1.0, "hi")]
    assert calls == ["AAAAAAAAAAA"]


# ---------------------------------------------------------------- heuristics

def _local_episodes():
    return [Episode(video=v, segments=s) for v, s in transcripts.local_videos(FIXTURES)]


def test_heuristic_pipeline():
    eps = _local_episodes()
    for ep in eps:
        extract.extract_heuristic(ep)
    qs = [q.question for q in eps[0].questions]
    assert "So Jane, how did you first get started writing about money?" in qs
    assert not any("thank" in q.lower() for q in qs)
    clusters = cluster.cluster_heuristic(eps)
    top = clusters[0]
    assert top.times_asked == 3
    assert "started" in top.canonical_question


class _Wrap:
    def __init__(self, resp): self.resp = resp
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get_final_message(self): return self.resp


def streaming(create):
    """Turn a fake messages.create into a fake messages.stream (context manager)."""
    return lambda **kw: _Wrap(create(**kw))


# ---------------------------------------------------------------- Claude paths (stubbed)

class FakeStream:
    def __init__(self, payload, stop_reason="end_turn", content=None):
        self.msg = SimpleNamespace(
            stop_reason=stop_reason,
            stop_details=None,
            content=content if content is not None else [SimpleNamespace(type="text", text=json.dumps(payload))],
        )
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get_final_message(self): return self.msg


class FakeClient:
    """Answers extraction calls from a per-title table and clustering calls by gist."""
    def __init__(self, extractions):
        self.extractions = extractions
        self.calls = []
        self.creates = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream, create=self._create))

    def _create(self, **kw):
        self.creates.append(kw)
        assert kw["tools"][-1]["name"] == "submit_guide"
        block = SimpleNamespace(type="tool_use", name="submit_guide", input=GUIDE)
        return SimpleNamespace(content=[block], stop_reason="tool_use")

    def _stream(self, **kw):
        if "tools" in kw:  # web research loop (guide)
            return _Wrap(self._create(**kw))
        self.calls.append(kw)
        user_ = kw["messages"][0]["content"]
        # transcripts are read by the fast model; grouping/suggestions use the main one
        assert kw["model"] in ("claude-sonnet-5-5", "claude-opus-5-5")
        assert kw["extra_body"] == {"fallbacks": "default"}
        assert kw["output_config"]["format"]["type"] == "json_schema"
        user = kw["messages"][0]["content"]
        if "<transcript>" in user:
            title = user.split("Episode title: ")[1].split("\n")[0]
            return FakeStream(self.extractions[title])
        if "Already asked" in user:
            return FakeStream(SUGGESTIONS)
        # clustering: group ids whose gist text matches
        groups = {}
        for line in user.split("Questions:\n")[1].splitlines():
            qid, gist = line.split(" ", 1)[0], line.split("): ", 1)[1]
            groups.setdefault(gist, []).append(qid)
        # deliberately drop one id and include a bogus one to exercise validation
        clusters = [{"label": g[:20], "canonical_question": g, "ids": ids} for g, ids in groups.items()]
        clusters[-1]["ids"] = clusters[-1]["ids"][:-1] + ["e99q99"]
        return FakeStream({"clusters": clusters})


def _q(ts, gist, topic="origin"):
    return {"timestamp": ts, "question": gist + " (as asked)", "gist": gist, "topic": topic}


GUIDE = {
    "summary": "Jane Ortiz is a nurse turned money writer.",
    "background": "Para one.\n\nPara two.",
    "timeline": [{"when": "2015", "what": "Started a debt blog"}],
    "ideas": [{
        "name": "Slow money",
        "explanation": "Getting rich slowly.",
        "quotes": [
            {"quote": "I was a hospital nurse and I started a blog about my debt.", "source_title": "Ep 1", "source_url": "tests/fixtures/ep1.txt"},
            {"quote": "Money is a feeling, not a number.", "source_title": "Made up", "source_url": "about:blank"},
        ],
    }],
    "reading_list": [{"title": "Slow Money", "url": "https://example.com/book", "kind": "book", "background_needed": "none", "why": "Her main book."}],
    "criticisms": [{"point": "Too cautious.", "source_url": "https://example.com/crit"}],
}

SUGGESTIONS = {
    "fresh_questions": [{"question": "What did your father's bankruptcies teach you?", "why": "Raised, never explored.", "builds_on": "Her father went bankrupt twice"}],
    "no_context_prompts": [{"prompt": "You get $1M but can never check your balance. Take it?", "technique": "forced choice", "why": "Tests her looking-rich idea."}],
}

EXTRACTIONS = {
    "ep1": {"guest_is_interviewed": True, "questions": [_q("0:40", "How did you get started?"), _q("3:00", "Biggest savings mistake?", "savings")], "unexplored_threads": ["Her father went bankrupt twice"]},
    "ep2": {"guest_is_interviewed": True, "questions": [_q("1:00", "How did you get started?"), _q("2:00", "Biggest savings mistake?", "savings"), _q("3:00", "Crypto?", "crypto")], "unexplored_threads": []},
    "ep3": {"guest_is_interviewed": True, "questions": [_q("0:30", "How did you get started?"), _q("2:10", "Why do smart people decide badly?")], "unexplored_threads": []},
}


def test_claude_pipeline_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    fake = FakeClient(EXTRACTIONS)
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "prep.md"
    rc = cli.main(["Jane Ortiz", "--no-search", "--transcripts", str(FIXTURES), "-o", str(out), "--cache-dir", str(tmp_path / "cache")])
    assert rc == 0
    md = out.read_text()
    worn = md.split("## Worn out")[1].split("##")[0]
    assert "3/3" in worn and "How did you get started?" in worn
    assert "Biggest savings mistake?" in md.split("## Asked more than once")[1]
    assert "Her father went bankrupt twice" in md
    data = json.loads(out.with_suffix(".json").read_text())
    # every extracted question lands in exactly one cluster despite the bad ids
    assert sum(len(c["members"]) for c in data["clusters"]) == 7
    assert len(fake.calls) == 5
    # each stage gets its own model: interviews on Sonnet (medium), grouping on Opus (medium),
    # guide and fresh questions on Opus (high; not xhigh, since no books or papers were given)
    for kw in fake.calls + fake.creates:
        user = kw["messages"][0]["content"]
        got = (kw["model"], kw["output_config"]["effort"])
        if "<transcript>" in user:
            assert got == ("claude-sonnet-5-5", "medium")
        elif "Already asked" in user or "tools" in kw:
            assert got == ("claude-opus-5-5", "high")
        else:
            assert got == ("claude-opus-5-5", "medium")
    fresh = md.split("## Fresh questions")[1].split("##")[0]
    assert "father's bankruptcies" in fresh and "Builds on: Her father" in fresh
    assert "forced choice" in md.split("## No-context prompts")[1]
    assert md.index("## Worn out") < md.index("## Fresh questions") < md.index("## Asked more than once")
    assert data["suggestions"]["fresh_questions"][0]["builds_on"]

    # guide: rendered before the questions, real quote verified, invented one flagged
    assert md.index("## Who they are") < md.index("## Their ideas") < md.index("# Questions") < md.index("## Worn out")
    assert "Para two." in md and "**2015**: Started a debt blog" in md
    assert "1. **[Slow Money](https://example.com/book)** _(book)_" in md
    ideas = md.split("## Their ideas")[1].split("## What to read")[0]
    real, fake_q = ideas.split("> \"I was a hospital nurse")[1], ideas.split("> \"Money is a feeling")[1]
    assert "couldn't find" not in real.split("> \"Money")[0]
    assert "couldn't find this exact wording" in fake_q
    assert len(fake.creates) == 1

    # second run is served from the caches: only clustering + suggestions repeat
    fake.calls.clear()
    cli.main(["Jane Ortiz", "--no-search", "--transcripts", str(FIXTURES), "-o", str(out), "--cache-dir", str(tmp_path / "cache")])
    assert len(fake.calls) == 2 and len(fake.creates) == 1


def test_non_interview_dropped(tmp_path):
    fake = FakeClient({"ep1": {"guest_is_interviewed": False, "questions": [], "unexplored_threads": []}})
    ep = _local_episodes()[0]
    assert extract.extract_with_claude(fake, "claude-opus-5-5", "Jane Ortiz", ep, tmp_path) is False


def test_refusal_and_fallback_text_handling():
    from guestprep.llm import call_json

    def client_with(stream):
        return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: stream)))

    kw = dict(model="claude-opus-5-5", system="s", user="u", schema={})
    assert call_json(client_with(FakeStream(None, stop_reason="refusal", content=[])), **kw) is None
    content = [
        SimpleNamespace(type="text", text='{"partial'),
        SimpleNamespace(type="fallback"),
        SimpleNamespace(type="text", text='{"ok": true}'),
    ]
    assert call_json(client_with(FakeStream(None, content=content)), **kw) == {"ok": True}


def test_report_tiers_and_links():
    v1 = Video(id="AAAAAAAAAAA", title="Ep | One", channel="Show", duration=3600)
    v2 = Video(id="BBBBBBBBBBB", title="Ep Two", channel="Show 2")
    q1 = Question("AAAAAAAAAAA", "q", "g", seconds=75)
    q2 = Question("BBBBBBBBBBB", "q", "g")
    eps = [Episode(v1, questions=[q1]), Episode(v2, questions=[q2])]
    md = report.render_markdown("X", eps, [Cluster("L", "Canon?", [q1, q2])], worn_min=2)
    assert "| 2/2 | **L**: Canon? | [#1 1:15](https://www.youtube.com/watch?v=AAAAAAAAAAA&t=75s), [#2](https://www.youtube.com/watch?v=BBBBBBBBBBB) |" in md
    assert "Ep \\| One" in md


def test_missing_key_is_a_clear_error(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert cli.main(["Jane Ortiz", "--no-search", "--transcripts", str(FIXTURES)]) == 2
    assert "ANTHROPIC_API_KEY isn't set" in capsys.readouterr().err


def test_about_reaches_prompt_and_cache_key(tmp_path):
    fake = FakeClient(EXTRACTIONS)
    ep = _local_episodes()[0]
    extract.extract_with_claude(fake, "claude-opus-5-5", "Jane Ortiz", ep, tmp_path, about="personal finance author")
    assert "Who this guest is: personal finance author" in fake.calls[0]["messages"][0]["content"]
    # a different --about must not reuse the cached answer
    extract.extract_with_claude(fake, "claude-opus-5-5", "Jane Ortiz", ep, tmp_path, about="a different person")
    extract.extract_with_claude(fake, "claude-opus-5-5", "Jane Ortiz", ep, tmp_path, about="personal finance author")
    assert len(fake.calls) == 2


def test_rate_limit_classified_separately(monkeypatch, tmp_path):
    def api(*a):
        raise RuntimeError("IpBlocked: YouTube is blocking requests from your IP. You have done too many requests")
    def ytdlp(*a):
        raise RuntimeError("ERROR: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests")
    monkeypatch.setattr(transcripts, "_via_transcript_api", api)
    monkeypatch.setattr(transcripts, "_via_ytdlp", ytdlp)
    with pytest.raises(transcripts.TranscriptRateLimited):
        transcripts.fetch_youtube(Video(id="AAAAAAAAAAA", title="t"), tmp_path)


def test_rate_limit_backoff_then_success(monkeypatch, tmp_path):
    attempts = []
    def fetch(v, cache_dir, proxy, cookies):
        attempts.append(1)
        if len(attempts) < 3:
            raise transcripts.TranscriptRateLimited("429")
        return [Segment(0, "hi")]
    monkeypatch.setattr(transcripts, "fetch_youtube", fetch)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    args = SimpleNamespace(cache_dir=tmp_path, proxy=None, cookies=None)
    assert cli._fetch_with_backoff(Video(id="AAAAAAAAAAA", title="t"), args) == [Segment(0, "hi")]
    assert len(attempts) == 3


def test_ytdlp_opts_cookies():
    assert transcripts.ytdlp_opts(None, "browser:chrome")["cookiesfrombrowser"] == ("chrome",)
    assert transcripts.ytdlp_opts(None, "c.txt")["cookiefile"] == "c.txt"
    assert "cookiefile" not in transcripts.ytdlp_opts(None, None)


# ---------------------------------------------------------------- --web

def _resp(content, stop_reason="end_turn"):
    return SimpleNamespace(content=content, stop_reason=stop_reason)


def test_web_discover_resumes_pause_turn_and_caches(tmp_path):
    from guestprep import web

    report = SimpleNamespace(type="tool_use", name="report_appearances", input={"appearances": [
        {"url": "https://www.youtube.com/watch?v=AAAAAAAAAAA", "title": "Show", "outlet": "S", "kind": "youtube"},
        {"url": "https://pod.example/ep1", "title": "Ep 1", "outlet": "Pod", "kind": "transcript_page"},
        {"url": "https://audio.example/ep", "title": "Audio", "outlet": "A", "kind": "audio_only"},
        {"url": "not a url", "title": "x", "outlet": "", "kind": "other"},
    ]})
    replies = [_resp([SimpleNamespace(type="server_tool_use")], "pause_turn"), _resp([report], "tool_use")]
    calls = []

    def create(**kw):
        calls.append(kw)
        assert kw["tools"][0]["type"] == "web_search_20260209"
        assert kw["extra_body"] == {"fallbacks": "default"}
        return replies.pop(0)

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=streaming(create))))
    found = web.discover(client, "claude-opus-5-5", "Jane Ortiz", "author", tmp_path)
    assert len(found) == 3 and len(calls) == 2
    assert calls[1]["messages"][-1]["role"] == "assistant"  # paused turn echoed back, no extra user message
    yt, pages, audio = web.split_appearances(found)
    assert yt == ["https://www.youtube.com/watch?v=AAAAAAAAAAA"]
    assert [p["url"] for p in pages] == ["https://pod.example/ep1"]
    assert [a["url"] for a in audio] == ["https://audio.example/ep"]
    # cached: no further API calls
    assert web.discover(client, "claude-opus-5-5", "Jane Ortiz", "author", tmp_path) == found


def test_web_discover_salvages_urls_from_prose(tmp_path):
    from guestprep import web

    text = SimpleNamespace(type="text", text="I found https://pod.example/a and (https://pod.example/b).")
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=streaming(lambda **kw: _resp([text])))))
    found = web.discover(client, "m", "X", "", tmp_path)
    assert [f["url"] for f in found] == ["https://pod.example/a", "https://pod.example/b"]


def test_html_to_text_strips_chrome():
    from guestprep import web

    html = "<html><head><title> Ep 1 | Pod </title><style>x{}</style></head><body><nav>Home About</nav>" \
           "<p>HOST: How did you start?</p><p>GUEST: By accident.</p><script>evil()</script><footer>(c)</footer></body></html>"
    title, text = web.html_to_text(html)
    assert title == "Ep 1 | Pod"
    assert text == "HOST: How did you start?\nGUEST: By accident."


def test_fetch_page_builds_episode(monkeypatch, tmp_path):
    import requests
    from guestprep import web

    body = "<p>" + "Q: How did you start? A: It was an accident. " * 60 + "</p>"
    resp = SimpleNamespace(text=body, headers={"content-type": "text/html"}, raise_for_status=lambda: None)
    monkeypatch.setattr(requests, "get", lambda url, **kw: resp)
    video, segs = web.fetch_page({"url": "https://www.pod.example/ep1", "title": "Ep 1", "outlet": ""}, tmp_path)
    assert video.id.startswith("web:") and video.link(75) == "https://www.pod.example/ep1"
    assert video.channel == "pod.example"
    assert segs[0].start is None
    # too-short pages are rejected
    resp.text = "<p>Listen on Spotify</p>"
    assert web.fetch_page({"url": "https://pod.example/short", "title": "", "outlet": ""}, tmp_path) is None


def test_web_requires_claude(capsys):
    assert cli.main(["X", "--web", "--no-llm"]) == 2


# ---------------------------------------------------------------- --topic

def test_topic_filters_report():
    v1 = Video(id="AAAAAAAAAAA", title="One", channel="S")
    v2 = Video(id="BBBBBBBBBBB", title="Two", channel="S")
    q = lambda e, g: Question(e, g, g)
    eps = [Episode(v1), Episode(v2)]
    on = Cluster("Self", "Who are you, really?", [q("AAAAAAAAAAA", "a"), q("BBBBBBBBBBB", "a")], on_topic=True)
    off = Cluster("Growth", "How did you grow your newsletter?", [q("AAAAAAAAAAA", "b"), q("BBBBBBBBBBB", "b")], on_topic=False)
    md = report.render_markdown("X", eps, [on, off], worn_min=2, topic="being a person")
    assert md.startswith("# Guest prep: X on being a person")
    worn = md.split("## Worn out")[1].split("<details>")[0].split("##")[0]
    assert "Who are you, really?" in worn and "newsletter" not in worn
    assert "Asked, but not about being a person (1)" in md and "How did you grow your newsletter?" in md
    # without a topic nothing is hidden
    md2 = report.render_markdown("X", eps, [on, off], worn_min=2)
    assert "newsletter" in md2.split("## Worn out")[1].split("##")[0]


def test_topic_reaches_cluster_and_suggest_prompts():
    seen = []

    def stream(**kw):
        seen.append(kw["messages"][0]["content"])
        if "Already asked" in kw["messages"][0]["content"]:
            return FakeStream({"fresh_questions": [], "no_context_prompts": []})
        return FakeStream({"clusters": [{"label": "L", "canonical_question": "C", "ids": ["e1q1"], "on_topic": False}]})

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    ep = Episode(Video(id="AAAAAAAAAAA", title="t"), questions=[Question("AAAAAAAAAAA", "q", "g")])
    clusters = cluster.cluster_with_claude(client, "m", "X", [ep], topic="being a person")
    assert clusters[0].on_topic is False
    assert "focus on: being a person" in seen[0]
    from guestprep import suggest
    suggest.suggest(client, "m", "X", "", [ep], clusters, topic="being a person")
    assert "focus on this topic: being a person" in seen[1]



# ---------------------------------------------------------------- guide

def test_quote_matching():
    from guestprep.guide import _norm, quote_in

    text = _norm("So honestly, I don\u2019t think nothing matters. Which means everything does, right? Yeah.")
    assert quote_in("I don't think nothing matters.", text)
    assert quote_in("i dont think nothing matters ... which means everything does", text)
    assert not quote_in("I think nothing matters, which means everything does", text)  # reworded
    assert not quote_in("Yeah.", text)  # too short to check


def test_extraction_keeps_quotes(tmp_path):
    payload = dict(EXTRACTIONS["ep1"], notable_quotes=[{"timestamp": "1:10", "quote": "It was an accident.", "about": "origin"}])
    fake = FakeClient({"ep1": payload})
    ep = _local_episodes()[0]
    extract.extract_with_claude(fake, "claude-opus-5-5", "Jane Ortiz", ep, tmp_path)
    assert ep.quotes == [{"quote": "It was an accident.", "about": "origin", "seconds": 70.0}]


def test_fast_uses_reader_model_everywhere(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    fake = FakeClient(EXTRACTIONS)
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    rc = cli.main(["Jane Ortiz", "--fast", "--no-search", "--transcripts", str(FIXTURES),
                   "-o", str(tmp_path / "p.md"), "--cache-dir", str(tmp_path / "c")])
    assert rc == 0
    assert {kw["model"] for kw in fake.calls + fake.creates} == {"claude-sonnet-5-5"}


# ---------------------------------------------------------------- --writing

def test_pick_posts_keeps_newest_and_most_liked():
    from guestprep.writing import pick_posts

    posts = [{"url": f"u{i}", "date": f"2026-01-{30 - i:02d}", "likes": l} for i, l in enumerate([1, 2, 3, 4, 5, 99, 0, 50])]
    picked = pick_posts(posts, 7)
    urls = [p["url"] for p in picked]
    assert {"u0", "u1", "u2", "u3", "u4"} <= set(urls) and "u5" in urls and "u7" in urls
    assert urls == sorted(urls, key=lambda u: int(u[1:]))  # newest first


def test_writing_only_run(tmp_path, monkeypatch):
    """No interviews found, but the guest's Substack still yields a guide and questions."""
    import requests
    from guestprep import writing as writing_mod

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    archive = [{"title": "Slow money", "subtitle": "why", "canonical_url": "https://jane.substack.com/p/slow", "post_date": "2026-01-01T00:00:00Z", "reaction_count": 9, "audience": "everyone", "type": "newsletter"}]
    body = "<p>I was a hospital nurse and I started a blog about my debt. " + "More words here. " * 200 + "</p>"

    def get(url, params=None, **kw):
        if url.endswith("/api/v1/archive"):
            return SimpleNamespace(status_code=200, json=lambda: archive if params["offset"] == 0 else [])
        return SimpleNamespace(text=body, headers={"content-type": "text/html"}, raise_for_status=lambda: None)

    monkeypatch.setattr(requests, "get", get)
    fake = FakeClient({})
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "p.md"
    rc = cli.main(["Jane Ortiz", "--no-search", "--writing", "https://jane.substack.com", "-o", str(out), "--cache-dir", str(tmp_path / "c")])
    assert rc == 0
    guide_prompt = fake.creates[0]["messages"][0]["content"]
    assert "The guest's own writing" in guide_prompt and "url: https://jane.substack.com/p/slow" in guide_prompt
    md = out.read_text()
    # the GUIDE fixture's real quote is found in the Substack post, so it's verified
    assert "## Fresh questions" in md and "Slow money" in [l for l in fake.calls if "Already asked" in l["messages"][0]["content"]][0]["messages"][0]["content"]
    assert md.split('> "I was a hospital nurse')[1].split("\n\n")[0].count("couldn't find") == 0


def test_substack_archive_pages_past_short_pages(monkeypatch, tmp_path):
    """Substack can return a short page mid-archive; keep paging until an empty one."""
    import requests
    from guestprep import writing as writing_mod

    def post(i):
        return {"title": f"P{i}", "canonical_url": f"https://x.substack.com/p/{i}", "post_date": f"2026-01-{i:02d}T00:00:00Z", "type": "newsletter"}
    pages = {0: [post(i) for i in range(1, 24)], 23: [post(i) for i in range(23, 31)], 31: []}  # overlap at 23
    monkeypatch.setattr(requests, "get", lambda url, params=None, **kw: SimpleNamespace(status_code=200, json=lambda: pages[params["offset"]]))
    posts = writing_mod._substack_archive("https://x.substack.com", tmp_path, 25)
    assert len(posts) == 30 and len({p["url"] for p in posts}) == 30



def test_guide_failure_keeps_the_questions(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    fake = FakeClient(EXTRACTIONS)

    def boom(**kw):
        raise ValueError("Streaming is required")
    fake._create = boom
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "p.md"
    assert cli.main(["Jane Ortiz", "--no-search", "--transcripts", str(FIXTURES), "-o", str(out), "--cache-dir", str(tmp_path / "c")]) == 0
    md = out.read_text()
    assert "## Worn out" in md and "## Fresh questions" in md and "## Who they are" not in md


def test_ytdlp_opts_tolerate_missing_formats():
    o = transcripts.ytdlp_opts(None, None)
    assert o["ignore_no_formats_error"] is True and o["skip_download"] is True


# ---------------------------------------------------------------- --book

def make_pdf(path, pages):
    """Write a minimal PDF with one text line per entry in each page's list (no extra deps)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        ops = "BT /F1 9 Tf 40 800 Td 11 TL " + " ".join(f"({l}) Tj T*" for l in lines) + " ET"
        objs.append(f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {len(objs)} 0 R /Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    path.write_bytes(out.encode("latin-1"))


BOOK_PAGES = [
    ["Chapter One"] + ["Filler sentence about slow and steady saving habits."] * 30,
    ["I was a hospital nurse and I started a blog about my debt."] + ["More filler about budgets and spending."] * 30,
]

DIGEST = {
    "summary": "Her origin story and the case for slow money.",
    "ideas": [{"name": "Debt as a teacher", "explanation": "Debt taught her to budget.",
               "quotes": [{"text": "I was a hospital nurse and I started a blog about my debt.", "page": 2}]}],
    "examples": [{"text": "The nurse's night-shift budget", "page": 2}],
    "personal": [],
}


class BookClient(FakeClient):
    def _stream(self, **kw):
        if "<book_section>" in kw["messages"][0]["content"]:
            self.calls.append(kw)
            return FakeStream(DIGEST)
        return super()._stream(**kw)


def test_book_sections_keep_whole_pages_and_markers():
    secs = books.sections(["a" * 60, "b" * 60, "c" * 60], max_chars=150)
    assert [(s[0], s[1]) for s in secs] == [(1, 2), (3, 3)]
    assert "[p. 2]" in secs[0][2] and secs[1][2].startswith("[p. 3]")


def test_scanned_pdf_is_skipped_with_ocr_hint(tmp_path, capsys):
    pdf = tmp_path / "scan.pdf"
    make_pdf(pdf, [["x"]])
    assert books.load_pdf(pdf) is None
    assert "ocrmypdf" in capsys.readouterr().err


def test_book_only_run(tmp_path, monkeypatch):
    """A PDF alone yields a guide built from it, with its quotes checked against the PDF text."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    pdf = tmp_path / "slow-money.pdf"
    make_pdf(pdf, BOOK_PAGES)
    fake = BookClient({})
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "p.md"
    args = ["Jane Ortiz", "--no-search", "--book", str(tmp_path), "-o", str(out), "--cache-dir", str(tmp_path / "c")]
    assert cli.main(args) == 0

    reads = [c for c in fake.calls if "<book_section>" in c["messages"][0]["content"]]
    assert len(reads) == 1 and reads[0]["model"] == "claude-opus-5-5"
    assert "[p. 2]" in reads[0]["messages"][0]["content"]
    guide_prompt = fake.creates[0]["messages"][0]["content"]
    assert "The guest's books" in guide_prompt and f"{pdf.resolve().as_uri()}#page=2" in guide_prompt
    suggest_prompt = [c for c in fake.calls if "Already asked" in c["messages"][0]["content"]][0]["messages"][0]["content"]
    assert "Debt as a teacher" in suggest_prompt and "night-shift budget (p. 2)" in suggest_prompt
    md = out.read_text()
    assert md.split('> "I was a hospital nurse')[1].split("\n\n")[0].count("couldn't find") == 0

    # digests are cached: a re-run doesn't read the book again
    fake.calls.clear()
    assert cli.main(args) == 0
    assert not [c for c in fake.calls if "<book_section>" in c["messages"][0]["content"]]


def test_book_needs_claude(tmp_path, capsys):
    assert cli.main(["Jane", "--book", str(tmp_path), "--no-llm"]) == 2
    assert "--book uses Claude" in capsys.readouterr().err


def test_book_titles_cleaned_from_download_metadata():
    junk = "Empiricism and Experience    Anil Gupta    Oxford University Press USA    isbn13 9780190293451    92f916b0"
    assert books.pick_title(junk, Path("x.pdf")) == "Empiricism and Experience"
    name = Path("Conscious Experience -- Anil Gupta -- Harvard, 2019 -- isbn13 9780674987784.pdf")
    assert books.pick_title("", name) == "Conscious Experience"
    assert books.pick_title("", Path("the-concept-of-truth.pdf")) == "the concept of truth"


# ---------------------------------------------------------------- per-stage models

def test_plan_per_stage_and_overrides():
    p = plan.make_plan()
    assert p.stages["transcripts"] == ("claude-sonnet-5-5", "medium")
    assert p.stages["books"] == ("claude-opus-5-5", "high")
    assert p.stages["guide"] == ("claude-opus-5-5", "high")
    assert plan.make_plan(dense=True).stages["guide"] == ("claude-opus-5-5", "xhigh")
    assert set(plan.make_plan(fast=True).stages.values()) == {("claude-sonnet-5-5", "medium")}
    o = plan.make_plan(reader_model="claude-opus-5-5", effort="low")
    assert o.stages["transcripts"] == ("claude-opus-5-5", "low") and o.stages["guide"][1] == "low"
    assert "Sonnet 5.5 (medium)" in p.describe()


def test_book_makes_guest_dense(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    make_pdf(tmp_path / "slow-money.pdf", BOOK_PAGES)
    fake = BookClient({})
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    assert cli.main(["Jane Ortiz", "--no-search", "--book", str(tmp_path), "-o", str(tmp_path / "p.md"),
                     "--cache-dir", str(tmp_path / "c")]) == 0
    read = [c for c in fake.calls if "<book_section>" in c["messages"][0]["content"]][0]
    assert (read["model"], read["output_config"]["effort"]) == ("claude-opus-5-5", "high")
    assert fake.creates[0]["output_config"]["effort"] == "xhigh"


# ---------------------------------------------------------------- --papers (OpenAlex)

AUTHORS = {"results": [
    {"id": "https://openalex.org/A1", "display_name": "Jane Ortiz", "works_count": 3,
     "last_known_institutions": [{"display_name": "Acme Dental"}], "topics": [{"display_name": "Dentistry"}]},
    {"id": "https://openalex.org/A2", "display_name": "Jane Ortiz", "works_count": 40,
     "last_known_institutions": [{"display_name": "Uni of Money"}], "topics": [{"display_name": "Household finance"}]},
]}

WORKS = {"results": [
    {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/slow", "title": "Slow Money", "publication_year": 2020,
     "type": "article", "cited_by_count": 50, "primary_location": {"source": {"display_name": "J. Finance"}},
     "best_oa_location": {"pdf_url": "https://example.org/slow.pdf"},
     "abstract_inverted_index": {"Debt": [0], "teaches": [1], "patience.": [2]}},
    {"id": "https://openalex.org/W2", "doi": None, "title": "Slow money", "publication_year": 2020, "type": "article",
     "cited_by_count": 1, "primary_location": None, "best_oa_location": None, "abstract_inverted_index": None},
    {"id": "https://openalex.org/W3", "doi": None, "title": "Blocked Paper", "publication_year": 2024, "type": "article",
     "cited_by_count": 5, "primary_location": None, "best_oa_location": {"pdf_url": "https://philarchive.org/x.pdf"},
     "abstract_inverted_index": None},
]}


def _fake_openalex(monkeypatch, pdf_bytes):
    import requests

    def get(url, params=None, **kw):
        if url.endswith("/authors"):
            return SimpleNamespace(status_code=200, json=lambda: AUTHORS, text="")
        if url.endswith("/works"):
            return SimpleNamespace(status_code=200, json=lambda: WORKS, text="")
        if url.endswith("slow.pdf"):
            return SimpleNamespace(status_code=200, content=pdf_bytes)
        return SimpleNamespace(status_code=403, content=b"<html>Just a moment...</html>")
    monkeypatch.setattr(requests, "get", get)


class PapersClient(BookClient):
    def _stream(self, **kw):
        if "Author records" in kw["messages"][0]["content"]:
            self.calls.append(kw)
            return FakeStream({"index": 1, "why": "finance, not dentistry"})
        return super()._stream(**kw)


def test_openalex_abstract_and_dedupe(tmp_path, monkeypatch):
    _fake_openalex(monkeypatch, b"")
    works = papers.list_works({"id": "https://openalex.org/A2"}, tmp_path)
    assert [w["title"] for w in works] == ["Blocked Paper", "Slow Money"]  # newest first; duplicate title dropped
    assert works[1]["abstract"] == "Debt teaches patience." and works[1]["venue"] == "J. Finance"


def test_papers_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    src = tmp_path / "src.pdf"
    make_pdf(src, BOOK_PAGES)
    _fake_openalex(monkeypatch, src.read_bytes())
    fake = PapersClient({})
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "p.md"
    assert cli.main(["Jane Ortiz", "--no-search", "--papers", "--about", "money writer", "-o", str(out),
                     "--cache-dir", str(tmp_path / "c")]) == 0
    err = capsys.readouterr().err
    assert "Uni of Money" in err and "A1 Jane Ortiz" in err  # chosen author, with the alternative named
    assert "1 free PDF(s) wouldn't download" in err
    guide_prompt = fake.creates[0]["messages"][0]["content"]
    assert "Their academic publications" in guide_prompt and "abstract: Debt teaches patience." in guide_prompt
    assert "### Slow Money" in guide_prompt  # the free PDF was read in full, under its OpenAlex title
    suggest_prompt = [c for c in fake.calls if "Already asked" in c["messages"][0]["content"]][0]["messages"][0]["content"]
    assert "Blocked Paper (2024)" in suggest_prompt


def test_openalex_rate_limit_message(tmp_path, monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: SimpleNamespace(status_code=429, text="Rate limit exceeded"))
    with pytest.raises(papers.PapersError, match="OPENALEX_API_KEY"):
        papers.list_works({"id": "A1"}, tmp_path)


# ---------------------------------------------------------------- scout / pitch

LENSES = {
    "restated": "How do people know when to stop?",
    "obvious_fields": ["decision science"],
    "lenses": [
        {"field": "falconry", "disguise": "when to fly the bird", "distance": "far",
         "search_terms": ["raptor training hunger"], "practitioners": "falconers"},
        {"field": "mountaineering", "disguise": "turnaround times", "distance": "middle",
         "search_terms": ["summit turnaround decisions"], "practitioners": "guides"},
    ],
}

SCOUT_WORKS = {"results": [
    {"id": "W1", "doi": "https://doi.org/1", "title": "Hunger and the Hawk", "publication_year": 2019, "cited_by_count": 12,
     "primary_location": {"source": {"display_name": "J. Raptors"}},
     "abstract_inverted_index": {"Weight": [0], "matters.": [1]},
     "authorships": [
         {"author": {"id": "https://openalex.org/A9", "display_name": "Ana Reyes"}, "institutions": [{"display_name": "Uni Falcon"}]},
         {"author": {"id": "https://openalex.org/A8", "display_name": "Bo Li"}, "institutions": []},
     ]},
]}


class ScoutClient:
    def __init__(self):
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kw):
        self.calls.append(kw)
        if "tools" in kw:  # practitioners web search
            assert kw["tools"][0]["type"] == "web_search_20260209"
            block = SimpleNamespace(type="tool_use", name="report_people", input={"people": [
                {"name": "Sam Ortiz", "who": "mountain guide", "lens": "mountaineering", "work_title": "Turning Back",
                 "work_url": "https://sam.example/turning-back", "note": "an essay on the 2pm rule"},
                {"name": "No Link", "who": "x", "lens": "falconry", "work_title": "x", "work_url": "", "note": ""},
            ]})
            return _Wrap(SimpleNamespace(content=[block], stop_reason="tool_use"))
        user_ = kw["messages"][0]["content"]
        if "List 2 lenses" in user_:
            return FakeStream(LENSES)
        if "Papers:" in user_:  # relevance screen of OpenAlex results, per lens
            assert kw["output_config"]["effort"] == "low" and kw["model"] == "claude-sonnet-5-5"
            return FakeStream({"keep": [0, 7]} if "falconry" in user_ else {"keep": []})
        assert "Candidates:" in user_ and "Obvious fields to avoid: decision science" in user_
        assert "Sam Ortiz" in user_ and "Ana Reyes" in user_ and "No Link" not in user_
        assert "Bo Li" not in user_  # excluded
        return FakeStream({"picks": [
            {"candidate": 0, "angle": "The 2pm rule is a pre-commitment.", "not_obvious": "Guides aren't asked this.",
             "start_with": 0, "about": "mountain guide", "wildcard": False},
            {"candidate": 99, "angle": "made up", "not_obvious": "", "start_with": 0, "about": "", "wildcard": True},
            {"candidate": 1, "angle": "Hunger sets the hawk's will to hunt.", "not_obvious": "Falconry!",
             "start_with": 5, "about": "raptor researcher", "wildcard": True},
        ]})


def test_scout_end_to_end(tmp_path, monkeypatch, capsys):
    import requests

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(requests, "get", lambda url, params=None, **kw: SimpleNamespace(
        status_code=200, json=lambda: SCOUT_WORKS, text=""))
    fake = ScoutClient()
    monkeypatch.setattr(cli, "make_client", lambda: fake)
    out = tmp_path / "s.md"
    assert cli.main(["scout", "when to quit?", "--lenses", "2", "-n", "5", "--exclude", "Bo Li",
                     "-o", str(out), "--cache-dir", str(tmp_path / "c")]) == 0
    md = out.read_text()
    assert md.index("## 1. Sam Ortiz") < md.index("## 2. Ana Reyes")  # made-up candidate 99 dropped
    assert "[Turning Back](https://sam.example/turning-back)" in md
    assert "[Hunger and the Hawk](https://doi.org/1)" in md  # out-of-range start_with falls back to first item
    assert 'guestprep pitch "Ana Reyes" --about "raptor researcher" --topic "when to quit?" --openalex-author A9' in md
    assert "🎲 wildcard" in md and "**falconry** (far)" in md
    data = json.loads(out.with_suffix(".json").read_text())
    assert [p["name"] for p in data["picks"]] == ["Sam Ortiz", "Ana Reyes"]
    # lenses and web results are cached: a re-run only repeats the picking call
    n = len(fake.calls)
    cli.main(["scout", "when to quit?", "--lenses", "2", "-n", "5", "--exclude", "Bo Li",
              "-o", str(out), "--cache-dir", str(tmp_path / "c")])
    assert len(fake.calls) == n + 1


def test_scout_merges_same_person():
    from guestprep import scout

    a = {"name": "Ana Reyes", "kind": "academic", "lens": "x", "who": "", "evidence": [{"url": "u1"}]}
    b = {"name": "ana  reyes", "kind": "practitioner", "lens": "y", "who": "", "evidence": [{"url": "u2"}, {"url": "u1"}]}
    merged = scout.merge([a, b], [])
    assert len(merged) == 1 and merged[0]["kind"] == "academic + practitioner"
    assert [e["url"] for e in merged[0]["evidence"]] == ["u1", "u2"]
    assert a["evidence"] == [{"url": "u1"}]  # inputs untouched


THREADS = {
    "who": "falconer and writer",
    "their_usual": ["grief", "nature writing"],
    "chains": ["flying weight → hunger → appetite for risk → when to quit"],
    "threads": [
        {"title": "Weight as will", "piece_title": "On Flying Weight", "piece_url": "https://hm.example/weight",
         "detail": "Hawks hunt only within a narrow weight band.", "quote": "a hawk at the right weight wants to fly",
         "leap": "Maybe quitting is a weight problem.", "move": "analogy", "why_fresh": "No interview mentions it.",
         "opener": "In On Flying Weight you describe...", "follow_up": "What is your flying weight?"},
        {"title": "Made up", "piece_title": "X", "piece_url": "https://hm.example/x", "detail": "d",
         "quote": "words that are not on the page", "leap": "l", "move": "detail", "why_fresh": "w",
         "opener": "o", "follow_up": "f"},
        {"title": "No quote", "piece_title": "Y", "piece_url": "https://hm.example/y", "detail": "d", "quote": "",
         "leap": "l", "move": "inversion", "why_fresh": "w", "opener": "o", "follow_up": "f"},
    ],
}


def test_pitch_end_to_end(tmp_path, monkeypatch, capsys):
    from guestprep import web

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.chdir(tmp_path)
    # a guestprep sheet for the same person, picked up automatically
    (tmp_path / "guestprep-helen-macdonald.json").write_text(json.dumps({
        "clusters": [{"canonical_question": "How did grief shape the book?", "times_asked": 5},
                     {"canonical_question": "Once only", "times_asked": 1}],
        "guide": {"ideas": [{"name": "Nature as consolation"}]},
    }))
    pages = {"https://hm.example/weight": ("t", "He said: A hawk at the right weight wants to fly. Then..."),
             "https://hm.example/x": ("t", "something else entirely")}
    monkeypatch.setattr(web, "page_text", lambda url, cache_dir, quiet=False: pages.get(url))
    calls = []

    def create(**kw):
        calls.append(kw)
        assert [t.get("name") for t in kw["tools"]] == ["web_search", "web_fetch", "submit_threads"]
        user_ = kw["messages"][0]["content"]
        assert "How did grief shape the book? (asked in 5 interviews)" in user_ and "Once only" not in user_
        assert "Nature as consolation" in user_ and "Write 3 threads" in user_
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", name="submit_threads", input=THREADS)],
                               stop_reason="tool_use")

    monkeypatch.setattr(cli, "make_client", lambda: SimpleNamespace(
        beta=SimpleNamespace(messages=SimpleNamespace(stream=streaming(create)))))
    assert cli.main(["pitch", "Helen Macdonald", "--topic", "when to quit", "-n", "3",
                     "--cache-dir", str(tmp_path / "c")]) == 0
    md = (tmp_path / "pitch-helen-macdonald.md").read_text()
    assert "**Steer clear of (what they always get asked or always say):** grief; nature writing" in md
    first, second, third = md.split("## ")[1:4]
    assert "⚠" not in first and "⚠" in second  # quote checked against its page
    assert ">" not in third.split("**The leap")[0]  # no quote block when there's no quote
    assert "1 of 2 quotes checked" in capsys.readouterr().err
    assert "## Chains to riff on\n\n- flying weight → hunger → appetite for risk → when to quit" in md
    # cached
    cli.main(["pitch", "Helen Macdonald", "--topic", "when to quit", "-n", "3", "--cache-dir", str(tmp_path / "c")])
    assert len(calls) == 1


def test_subcommands_need_key(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert cli.main(["scout", "anything"]) == 2
    assert cli.main(["pitch", "X", "--topic", "y"]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


class _TextStream:
    def __init__(self, chunks, content=None):
        self.text_stream = iter(chunks)
        self.msg = SimpleNamespace(stop_reason="end_turn", content=content or [SimpleNamespace(type="text", text="".join(chunks))])
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def get_final_message(self): return self.msg


def test_riff_streams_and_saves(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.chdir(tmp_path)
    calls = []

    def stream(**kw):
        calls.append(kw)
        return _TextStream(["## Chains\n", "hawk → hunger"])

    monkeypatch.setattr(cli, "make_client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream))))
    assert cli.main(["riff", "when to quit?", "--guest", "Helen Macdonald", "--deeper", "hunger"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## Chains\nhawk → hunger")  # streamed to the terminal as it arrived
    kw = calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["output_config"] == {"effort": "low"}  # fast by default
    assert "## Their work, sideways" in kw["system"] and "6 chains" in kw["system"]
    assert "Go deeper on this one thread" in kw["messages"][0]["content"]
    saved = (tmp_path / "riff-when-to-quit-helen-macdonald-hunger.md").read_text()
    assert saved.startswith("# Riff: when to quit? × Helen Macdonald") and "hawk → hunger" in saved

    calls.clear()
    assert cli.main(["riff", "x", "--more", "--fast", "--no-save"]) == 0
    assert calls[0]["model"] == "claude-sonnet-5-5" and "12 chains" in calls[0]["system"]
    assert "Their work, sideways" not in calls[0]["system"]
    assert list(tmp_path.glob("riff-x*")) == []


def test_riff_keeps_only_the_answer_after_a_fallback():
    from guestprep.llm import stream_text

    content = [SimpleNamespace(type="text", text="declined partial"), SimpleNamespace(type="fallback"),
               SimpleNamespace(type="text", text="real answer")]
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: _TextStream(["x"], content))))
    assert stream_text(client, model="m", system="s", user="u") == "real answer"
