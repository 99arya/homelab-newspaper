"""Tests for newsbot.py: feed parsing, ranking, dedupe, config checks and layout.

Everything here runs offline: network calls are replaced with fixtures.
"""
import datetime as dt
import json
import sys
from zoneinfo import ZoneInfo

import pytest

import newsbot

NOW = dt.datetime.now(dt.timezone.utc)


def story(title, source="BBC", age_hours=1, summary="A short summary.", link=None, date=None):
    if date is None:
        date = NOW - dt.timedelta(hours=age_hours)
    return {
        "title": title,
        "summary": summary,
        "date": date,
        "source": source,
        "link": link or "https://example.com/" + title.lower().replace(" ", "-"),
    }


def cfg(**overrides):
    base = {
        "paper_name": "The Test Times",
        "timezone": "UTC",
        "max_age_hours": 36,
        "summary_words": 40,
        "sections": [{"name": "World", "stories": 5, "feeds": ["https://example.com/rss"]}],
    }
    base.update(overrides)
    return base


# ---------- URLs ----------

def test_tidy_url_strips_tracking_and_fragment():
    url = "https://example.com/a?utm_source=x&id=7&fbclid=abc#section"
    assert newsbot.tidy_url(url) == "https://example.com/a?id=7"


def test_tidy_url_keeps_meaningful_parameters():
    url = "https://example.com/search?q=news&page=2"
    assert newsbot.tidy_url(url) == "https://example.com/search?q=news&page=2"


# ---------- text cleaning ----------

def test_sentences_does_not_split_abbreviations():
    text = "Dr. Smith met the U.S. envoy on Oct. 5. They talked."
    assert newsbot.sentences(text) == ["Dr. Smith met the U.S. envoy on Oct. 5.", "They talked."]


def test_whole_sentences_drops_the_feed_truncation_mark():
    text = "First sentence here. Second one is cut off…"
    out = newsbot.whole_sentences(text, 40)
    assert "…" not in out and out == "First sentence here."


def test_whole_sentences_keeps_a_one_line_deck():
    out = newsbot.whole_sentences("A short deck without a period", 40)
    assert out.endswith(".")


def test_whole_sentences_rejects_one_huge_sentence():
    text = "word " * 300
    assert newsbot.whole_sentences(text, 40) == ""


def test_norm_and_has_kw_use_word_boundaries():
    assert newsbot.norm("The AI market in 2026") == {"market", "2026"}
    assert newsbot.has_kw("An AI model ships", "AI")
    assert not newsbot.has_kw("Said again and again", "AI")


# ---------- dates ----------

def test_parse_date_rfc2822():
    got = newsbot.parse_date("Mon, 30 Nov 2026 06:00:00 GMT")
    assert got == dt.datetime(2026, 11, 30, 6, tzinfo=dt.timezone.utc)


def test_parse_date_iso_with_z():
    got = newsbot.parse_date("2026-11-30T06:00:00Z")
    assert got == dt.datetime(2026, 11, 30, 6, tzinfo=dt.timezone.utc)


def test_parse_date_naive_is_treated_as_utc():
    got = newsbot.parse_date("2026-11-30T06:00:00")
    assert got is not None and got.tzinfo == dt.timezone.utc


def test_parse_date_garbage_is_none():
    assert newsbot.parse_date("not a date") is None
    assert newsbot.parse_date("") is None


# ---------- feed parsing ----------

RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Example</title>
<item><title>Hello world</title><link>https://example.com/a</link>
<description>Some &lt;b&gt;bold&lt;/b&gt; text.</description>
<pubDate>Mon, 30 Nov 2026 06:00:00 GMT</pubDate></item>
<item><title>No link here</title><guid isPermaLink="true">https://example.com/b</guid></item>
<item><title>Guid is not a link</title><guid isPermaLink="false">abc123</guid></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Example</title>
<entry><title>Relative link</title><link rel="alternate" href="/story/1"/>
<summary>Body text.</summary><updated>2026-11-30T06:00:00Z</updated></entry>
<entry><title>Bad link</title><link rel="alternate" href="javascript:alert(1)"/>
<summary>x</summary></entry>
</feed>"""


def test_parse_rss_feed_fields(monkeypatch):
    monkeypatch.setattr(newsbot, "fetch", lambda url: RSS)
    items = newsbot.parse_feed("https://feeds.example.com/rss")
    assert len(items) == 2
    first = items[0]
    assert first["title"] == "Hello world"
    assert first["link"] == "https://example.com/a"
    assert first["summary"] == "Some bold text."
    assert first["date"] == dt.datetime(2026, 11, 30, 6, tzinfo=dt.timezone.utc)
    assert items[1]["link"] == "https://example.com/b"  # guid permalink fallback


def test_parse_atom_resolves_relative_links(monkeypatch):
    monkeypatch.setattr(newsbot, "fetch", lambda url: ATOM)
    items = newsbot.parse_feed("https://example.com/feed.xml")
    assert [i["title"] for i in items] == ["Relative link"]
    assert items[0]["link"] == "https://example.com/story/1"


def test_parse_feed_skips_non_http_links(monkeypatch):
    monkeypatch.setattr(newsbot, "fetch", lambda url: ATOM)
    items = newsbot.parse_feed("https://example.com/feed.xml")
    assert all(i["title"] != "Bad link" for i in items)


def test_item_link_without_any_link_is_empty():
    atom = newsbot.ET.fromstring(
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>x</title></entry></feed>')
    entry = atom[0]
    assert newsbot.item_link(entry, True, "https://example.com/feed") == ""


def test_source_name_maps_known_outlets_and_feedburner():
    assert newsbot.source_name("https://feeds.bbci.co.uk/news/world/rss.xml") == "BBC"
    assert newsbot.source_name("https://feeds.feedburner.com/TheHackersNews") == "The Hacker News"
    assert newsbot.source_name("https://example.org/rss") == "example.org"


# ---------- history ----------

def test_load_history_filters_by_window(monkeypatch, tmp_path):
    history = tmp_path / "history.json"
    history.write_text(json.dumps([
        {"date": "2026-11-30", "link": "https://example.com/today", "title": "Today"},
        {"date": "2026-11-29", "link": "https://example.com/yesterday", "title": "Yesterday"},
        {"date": "2026-11-01", "link": "https://example.com/old", "title": "Old"},
    ]))
    monkeypatch.setattr(newsbot, "HISTORY", history)
    links, titles = newsbot.load_history(1, today=dt.date(2026, 11, 30))
    assert links == {"https://example.com/yesterday"}
    assert titles == ["Yesterday"]


def test_load_history_skips_records_it_cannot_read(monkeypatch, tmp_path):
    history = tmp_path / "history.json"
    history.write_text(json.dumps([
        "not an object",
        {"date": "2026-13-01", "link": "https://example.com/bad", "title": "Bad date"},
        {"date": "2026-11-29", "link": None, "title": "No link"},
        {"date": "2026-11-29", "link": "https://example.com/ok", "title": "Good"},
    ]))
    monkeypatch.setattr(newsbot, "HISTORY", history)
    links, titles = newsbot.load_history(1, today=dt.date(2026, 11, 30))
    assert links == {"https://example.com/ok"}
    assert titles == ["Good"]


def test_save_history_replaces_same_day_and_keeps_the_rest(monkeypatch, tmp_path):
    history = tmp_path / "history.json"
    history.write_text(json.dumps([
        {"date": "2026-11-30", "link": "https://example.com/morning", "title": "Morning run"},
        {"date": "2026-11-28", "link": "https://example.com/old", "title": "Older story"},
    ]))
    monkeypatch.setattr(newsbot, "HISTORY", history)
    newsbot.save_history([("World", [story("Evening run", link="https://example.com/evening")])],
                         keep_days=30, today=dt.date(2026, 11, 30))
    saved = json.loads(history.read_text())
    links = [i["link"] for i in saved]
    assert "https://example.com/morning" not in links
    assert "https://example.com/evening" in links
    assert "https://example.com/old" in links


def test_write_json_is_atomic(monkeypatch, tmp_path):
    target = tmp_path / "state.json"
    newsbot.write_json(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert not (tmp_path / "state.json.tmp").exists()


def test_load_used_tolerates_garbage(monkeypatch, tmp_path):
    used = tmp_path / "used.json"
    used.write_text('{"quotes": "nope", "tips": [1, "Real tip"]}')
    monkeypatch.setattr(newsbot, "USED", used)
    assert newsbot.load_used() == {"quotes": [], "tips": ["Real tip"]}


# ---------- dedupe ----------

def test_already_printed_matches_link_ignoring_tracking():
    history = ({"https://example.com/a"}, [])
    assert newsbot.already_printed(story("Different headline", link="https://example.com/a?utm_source=x"), history)


def test_already_printed_matches_near_identical_headline():
    history = (set(), ["Toronto council approves the new transit plan"])
    assert newsbot.already_printed(story("Toronto council approves new transit plan"), history)


def test_already_printed_allows_a_followup_with_new_numbers():
    history = (set(), ["Storm leaves 12,000 homes without power"])
    assert not newsbot.already_printed(story("Storm leaves 30,000 homes without power"), history)


# ---------- selection ----------

def test_pick_stories_fills_a_section_fed_by_two_outlets():
    """Regression: 2 outlets x per-outlet cap of 2 capped a 5-story section at 4."""
    section = {"name": "World", "stories": 5, "feeds": ["https://a/rss", "https://b/rss"]}
    items = [story("Quake rattles northern Chile", "BBC"),
             story("Ferry strike halts islanders", "BBC"),
             story("Budget vote splits senate", "BBC"),
             story("Wildfire forces coastal evacuations", "BBC"),
             story("Museum returns looted bronzes", "NPR"),
             story("Drought shrinks reservoir levels", "NPR"),
             story("Rail union accepts contract", "NPR"),
             story("Dengue outbreak strains hospitals", "NPR")]
    chosen, reserve = newsbot.pick_stories(cfg(), section, items, [])
    assert len(chosen) == 5
    assert {s["source"] for s in chosen} == {"BBC", "NPR"}


def test_pick_stories_skips_stories_outside_the_window():
    section = {"name": "World", "stories": 5, "feeds": ["https://a/rss"]}
    items = [story("Fresh story", age_hours=1), story("Ancient story", age_hours=72)]
    chosen, _ = newsbot.pick_stories(cfg(max_age_hours=36), section, items, [])
    assert [s["title"] for s in chosen] == ["Fresh story"]


def test_pick_stories_honours_exclude_and_require_keywords():
    section = {"name": "AI", "stories": 5, "feeds": ["https://a/rss"],
               "require_keywords": ["model", "agent"]}
    items = [story("A model ships"), story("A model deal of the day"), story("Cooking with butter")]
    chosen, _ = newsbot.pick_stories(cfg(exclude_keywords=["deal of the day"]), section, items, [])
    assert [s["title"] for s in chosen] == ["A model ships"]


def test_pick_stories_dedupes_across_sections():
    seen = []
    first = {"name": "World", "stories": 5, "feeds": ["https://a/rss"]}
    second = {"name": "Tech", "stories": 5, "feeds": ["https://b/rss"]}
    same = "Nvidia announces its new data centre chip"
    chosen1, _ = newsbot.pick_stories(cfg(), first, [story(same, "BBC")], seen)
    chosen2, _ = newsbot.pick_stories(cfg(), second, [story(same, "Verge")], seen)
    assert len(chosen1) == 1
    assert chosen2 == []


def test_order_by_importance_gives_the_first_section_a_head_start():
    sections = [
        ("World", [dict(story("A"), importance=9.0)]),
        ("Tech", [dict(story("B"), importance=10.0)]),
    ]
    ordered, _ = newsbot.order_by_importance(sections, [[], []])
    assert [name for name, _ in ordered] == ["World", "Tech"]


def test_order_by_importance_puts_the_top_story_first():
    sections = [("World", [dict(story("Small"), importance=2.0),
                           dict(story("Big"), importance=9.0)])]
    ordered, _ = newsbot.order_by_importance(sections, [[]])
    assert [s["title"] for s in ordered[0][1]] == ["Big", "Small"]


def test_coverage_counts_other_outlets_only():
    items = [story("Election result shocks the country", "BBC"),
             story("Election result shocks the country", "NPR"),
             story("Election result shocks the country", "Verge")]
    count = newsbot.coverage_counter(items)
    assert count(items[0]) == 2
    assert newsbot.coverage_counter([items[0]])(items[0]) == 0


# ---------- config ----------

def test_validate_config_accepts_the_example():
    from pathlib import Path
    example = json.loads(Path("config.example.json").read_text())
    assert newsbot.validate_config(example) is example


def test_validate_config_rejects_unknown_timezone():
    with pytest.raises(newsbot.ConfigError, match="timezone"):
        newsbot.validate_config(cfg(timezone="Mars/Olympus"))


def test_validate_config_rejects_a_non_http_feed():
    bad = cfg(sections=[{"name": "World", "stories": 5, "feeds": ["javascript:alert(1)"]}])
    with pytest.raises(newsbot.ConfigError, match=r"feeds\[0\]"):
        newsbot.validate_config(bad)


def test_validate_config_rejects_zero_stories():
    bad = cfg(sections=[{"name": "World", "stories": 0, "feeds": ["https://example.com/rss"]}])
    with pytest.raises(newsbot.ConfigError, match="stories"):
        newsbot.validate_config(bad)


def test_validate_config_rejects_boolean_stories():
    bad = cfg(sections=[{"name": "World", "stories": True, "feeds": ["https://example.com/rss"]}])
    with pytest.raises(newsbot.ConfigError, match="stories"):
        newsbot.validate_config(bad)


def test_validate_config_rejects_bad_weather_coordinates():
    with pytest.raises(newsbot.ConfigError, match="weather.lat"):
        newsbot.validate_config(cfg(weather={"lat": 120, "lon": 0}))


def test_validate_config_rejects_bad_exchange_rate_code():
    with pytest.raises(newsbot.ConfigError, match="exchange_rate.to"):
        newsbot.validate_config(cfg(exchange_rate={"from": "CAD", "to": "RUPEE"}))


def test_load_config_explains_a_missing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(newsbot, "HERE", tmp_path)
    with pytest.raises(newsbot.ConfigError, match="setup.sh"):
        newsbot.load_config()


def test_configured_zone_round_trip():
    assert newsbot.configured_zone({"timezone": "Asia/Tokyo"}) == ZoneInfo("Asia/Tokyo")


def test_run_rejects_unknown_options(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["newsbot.py", "--nope"])
    code, msg = newsbot.run(cfg())
    assert code == 64 and msg == ""


# ---------- layout ----------

def test_when_uses_the_configured_timezone(monkeypatch):
    monkeypatch.setitem(newsbot.SETTINGS, "timezone", ZoneInfo("Asia/Tokyo"))
    assert newsbot.when(dt.datetime(2026, 11, 30, 15, 0, tzinfo=dt.timezone.utc)) == "12:00 am"


def test_short_date_uses_the_configured_timezone(monkeypatch):
    monkeypatch.setitem(newsbot.SETTINGS, "timezone", ZoneInfo("Asia/Tokyo"))
    assert newsbot.short_date(dt.datetime(2026, 11, 30, 23, 30, tzinfo=dt.timezone.utc)) == "Dec 1"


def test_build_html_uses_the_configured_zone_for_the_dateline(monkeypatch):
    monkeypatch.setitem(newsbot.SETTINGS, "timezone", ZoneInfo("Europe/Warsaw"))
    sections = [("World", [story("Lead story")]), ("Tech", [story("Second story")])]
    page = newsbot.build_html({"paper_name": "The Test", "tagline": ""}, sections,
                              now=dt.datetime(2026, 11, 30, 7, 5, tzinfo=ZoneInfo("Europe/Warsaw")))
    assert "Monday, November 30, 2026" in page
    assert "7:05 AM" in page
    assert "2 stories" in page


def test_build_html_escapes_titles_and_links():
    page = newsbot.build_html({"paper_name": "T & T", "tagline": ""},
                              [("World", [story("<script>alert(1)</script>", link="https://e.com/?a=1&b=2")])],
                              now=dt.datetime(2026, 11, 30, 7, 5, tzinfo=dt.timezone.utc))
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page
    assert "https://e.com/?a=1&amp;b=2" in page


def test_boxes_html_hides_an_unknown_rain_chance():
    weather = {"place": "Gdansk", "sky": "Cloudy", "hi": 4, "lo": -1, "rain": None,
               "sunrise": "7:20 AM", "sunset": "3:30 PM"}
    out = newsbot.boxes_html(None, None, weather=weather)
    assert "None%" not in out and "chance of rain" not in out


def test_prune_keeps_the_newest_editions(monkeypatch, tmp_path):
    monkeypatch.setattr(newsbot, "EDITIONS", tmp_path)
    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
        (tmp_path / f"{day}.pdf").write_text("pdf")
        (tmp_path / f"{day}.html").write_text("html")
    newsbot.prune(2)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "2026-11-02.html", "2026-11-02.pdf", "2026-11-03.html", "2026-11-03.pdf"]


def test_fill_pages_adds_spares_and_never_repeats_a_story(monkeypatch):
    def fake_page_count(cfg, sections, extras):
        return 1 + sum(len(s) for _, s in sections) // 10  # 10 stories per page

    monkeypatch.setattr(newsbot, "page_count", fake_page_count)
    sections = [("World", [story("Chosen alpha bravo charlie"), story("Chosen delta echo foxtrot"),
                           story("Chosen golf hotel india"), story("Chosen juliet kilo lima")])]
    spares = [[story("Chosen alpha bravo charlie"), story("Spare mike november oscar"),
               story("Spare papa quebec romeo")]]
    newsbot.fill_pages({"two_sided": False}, sections, spares, {})
    titles = [s["title"] for s in sections[0][1]]
    assert titles[0] == "Chosen alpha bravo charlie"
    assert len(titles) == 4 + 2  # duplicate spare rejected, two new ones added
    assert len(spares[0]) == 3


def test_print_pdf_reports_a_cups_failure(monkeypatch):
    class Result:
        returncode = 1
        stdout = ""
        stderr = "lp: The printer or class does not exist."

    monkeypatch.setattr(newsbot.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(RuntimeError, match="does not exist"):
        newsbot.print_pdf("/tmp/edition.pdf", "Office_Printer", False)


# ---------- --check ----------

def test_check_reports_working_and_broken_feeds(monkeypatch, capsys):
    def fake_parse(url):
        if "broken" in url:
            raise OSError("connection refused")
        if "empty" in url:
            return []
        return [story("One")]

    monkeypatch.setattr(newsbot, "parse_feed", fake_parse)
    config = cfg(sections=[{"name": "World", "stories": 5, "feeds": [
        "https://good.example/rss", "https://broken.example/rss", "https://empty.example/rss"]}])
    assert newsbot.check(config) == 0
    out = capsys.readouterr().out
    assert "ok" in out and "FAIL" in out and "EMPTY" in out
    assert "1/3 feeds returned stories" in out


def test_check_fails_when_no_feed_works(monkeypatch):
    def fake_parse(url):
        raise OSError("offline")

    monkeypatch.setattr(newsbot, "parse_feed", fake_parse)
    assert newsbot.check(cfg()) == 1


def test_main_returns_ex_config_without_a_config_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(newsbot, "HERE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["newsbot.py"])
    assert newsbot.main() == 78
    assert "Configuration problem" in capsys.readouterr().err
