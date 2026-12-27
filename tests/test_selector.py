from datetime import UTC, datetime

from torrent_scout.jackett import TorrentResult
from torrent_scout.parsing import parse_query
from torrent_scout.selector import Filters, Owned, choose


def r(title, seeders=10, published=None, size=None, infohash=None):
    return TorrentResult(
        title=title, indexer="test", guid=title, link=f"http://jackett/dl/{title}", seeders=seeders,
        published=published, size=size, infohash=infohash,
    )


def titles(decision):
    return [c.result.title for c in decision.chosen]


def test_best_copy_of_each_episode():
    results = [
        r("Show.S01E01.720p.HDTV", seeders=500),
        r("Show.S01E01.2160p.WEB-DL", seeders=5),
        r("Show.S01E01.1080p.WEB-DL", seeders=100),
        r("Show.S01E02.1080p.WEBRip"),
        r("Show.S01E02.1080p.WEB-DL"),
        r("Other.Show.S01E01.2160p.WEB-DL"),
    ]
    d = choose(results, parse_query("Show"), Filters(), Owned())
    assert titles(d) == ["Show.S01E01.2160p.WEB-DL", "Show.S01E02.1080p.WEB-DL"]


def test_resolution_filter_from_query():
    results = [r("Show.S01E01.2160p.WEB-DL"), r("Show.S01E01.1080p.WEB-DL"), r("Show.S01E02.1080p.WEB-DL")]
    spec = parse_query("Show 1080p")
    d = choose(results, spec, Filters(resolution=spec.resolution), Owned())
    assert titles(d) == ["Show.S01E01.1080p.WEB-DL", "Show.S01E02.1080p.WEB-DL"]


def test_owned_episodes_are_not_downloaded_again():
    owned = Owned(keys={"ep:show:1:1"})
    results = [r("Show.S01E01.2160p.REMUX.BluRay"), r("Show.S01E02.1080p.WEB-DL")]
    d = choose(results, parse_query("Show"), Filters(), owned)
    assert titles(d) == ["Show.S01E02.1080p.WEB-DL"]


def test_owned_by_infohash_or_guid():
    owned = Owned(hashes={"abc"}, guids={"Show.S01E02.1080p.WEB-DL"})
    results = [r("Show.S01E01.1080p.WEB-DL", infohash="abc"), r("Show.S01E02.1080p.WEB-DL")]
    assert titles(choose(results, parse_query("Show"), Filters(), owned)) == []


def test_season_pack_preferred_when_nothing_owned():
    results = [r("Show.S01.1080p.WEB-DL"), r("Show.S01E01.1080p.WEB-DL"), r("Show.S01E02.1080p.WEB-DL")]
    d = choose(results, parse_query("Show"), Filters(), Owned())
    assert titles(d) == ["Show.S01.1080p.WEB-DL"]


def test_pack_skipped_when_episodes_better_or_owned():
    results = [r("Show.S01.720p.HDTV"), r("Show.S01E01.1080p.WEB-DL")]
    assert titles(choose(results, parse_query("Show"), Filters(), Owned())) == ["Show.S01E01.1080p.WEB-DL"]

    owned = Owned(keys={"ep:show:1:3"})
    results = [r("Show.S01.2160p.WEB-DL"), r("Show.S01E01.1080p.WEB-DL")]
    assert titles(choose(results, parse_query("Show"), Filters(), owned)) == ["Show.S01E01.1080p.WEB-DL"]


def test_owned_pack_covers_its_episodes():
    owned = Owned(keys={"season:show:1"})
    results = [r("Show.S01E05.2160p.WEB-DL"), r("Show.S02E01.1080p.WEB-DL")]
    assert titles(choose(results, parse_query("Show"), Filters(), owned)) == ["Show.S02E01.1080p.WEB-DL"]


def test_new_mode_uses_publish_date():
    since = datetime(2026, 6, 1, tzinfo=UTC)
    results = [
        r("Show.S02E01.1080p.WEB-DL", published=datetime(2026, 5, 1, tzinfo=UTC)),
        r("Show.S02E02.1080p.WEB-DL", published=datetime(2026, 6, 8, tzinfo=UTC)),
        r("Show.S02E03.1080p.WEB-DL", published=None),
    ]
    d = choose(results, parse_query("Show"), Filters(mode="new", since=since), Owned())
    assert titles(d) == ["Show.S02E02.1080p.WEB-DL"]


def test_filters():
    results = [
        r("Show.S01E01.1080p.WEB-DL", seeders=0),
        r("Show.S01E02.1080p.WEB-DL.HDR", seeders=9),
        r("Show.S01E03.1080p.WEB-DL", seeders=9, size=40 * 1024**3),
        r("Show.S01E04.1080p.WEB-DL", seeders=9),
        r("Show 2020 HDCAM"),
    ]
    f = Filters(min_seeders=1, must_not_contain="hdr", max_size_gb=20)
    assert titles(choose(results, parse_query("Show"), f, Owned())) == ["Show.S01E04.1080p.WEB-DL"]


def test_season_constraint_from_query():
    results = [r("Show.S01E01.1080p.WEB-DL"), r("Show.S02E01.1080p.WEB-DL"), r("Show.S02.1080p.WEB-DL")]
    assert titles(choose(results, parse_query("Show S02"), Filters(), Owned())) == ["Show.S02.1080p.WEB-DL"]
    assert titles(choose(results, parse_query("Show S02E01"), Filters(), Owned())) == ["Show.S02E01.1080p.WEB-DL"]


def test_movies_best_copy():
    results = [r("Movie.2023.1080p.BluRay.x264"), r("Movie.2023.2160p.WEB-DL"), r("Movie 2023 HDCAM")]
    assert titles(choose(results, parse_query("Movie"), Filters(), Owned())) == ["Movie.2023.2160p.WEB-DL"]


def test_same_torrent_on_two_indexers_uses_the_better_offer():
    def offer(indexer, seeders):
        return TorrentResult(
            title="Show.S01E01.1080p.WEB-DL", indexer=indexer, guid=indexer, infohash="a" * 40,
            link="http://jackett/x", seeders=seeders,
        )

    for offers in ([offer("A", 0), offer("B", 5), offer("C", 100)], [offer("C", 100), offer("B", 5), offer("A", 0)]):
        decision = choose(offers, parse_query("Show"), Filters(min_seeders=1), Owned())
        assert [c.result.indexer for c in decision.chosen] == ["C"]
        assert decision.matched == 1


def test_movie_without_year_counts_as_any_year():
    spec = parse_query("Dune")
    for owned, offered, taken in [
        ("movie:dune:", "Dune.2021.1080p.WEB-DL", False),
        ("movie:dune:2021", "Dune.1080p.WEB-DL", False),
        ("movie:dune:2021", "Dune.2021.2160p.WEB-DL", False),
        ("movie:dune:1984", "Dune.2021.1080p.WEB-DL", True),
    ]:
        assert bool(choose([r(offered)], spec, Filters(), Owned({owned})).chosen) is taken, (owned, offered)


def test_yearless_copy_competes_only_when_the_year_is_clear():
    spec = parse_query("Dune")
    yearless, new, old = r("Dune.2160p.WEB-DL"), r("Dune.2021.1080p.WEB-DL"), r("Dune.1984.1080p.WEB-DL")
    assert titles(choose([yearless, new], spec, Filters(), Owned())) == ["Dune.2160p.WEB-DL"]
    assert sorted(titles(choose([yearless, new, old], spec, Filters(), Owned()))) == [
        "Dune.1984.1080p.WEB-DL", "Dune.2021.1080p.WEB-DL",
    ]


def test_shows_sharing_a_title_are_separate_only_when_both_years_are_known():
    spec = parse_query("Show")
    for owned, offered, taken in [
        ("ep:show@1978:1:1", "Show.2003.S01E01.1080p", True),
        ("ep:show@2003:1:1", "Show.2003.S01E01.1080p", False),
        ("ep:show:1:1", "Show.2003.S01E01.1080p", False),
        ("ep:show@2003:1:1", "Show.S01E01.1080p", False),
        ("season:show@1978:1", "Show.2003.S01E01.1080p", True),
        ("season:show@2003:1", "Show.S01E01.1080p", False),
        ("ep:show@1978:1:1", "Show.2003.S01.1080p", True),
        ("ep:show:1:1", "Show.2003.S01.1080p", False),
    ]:
        assert bool(choose([r(offered)], spec, Filters(), Owned({owned})).chosen) is taken, (owned, offered)
