from torrent_scout.parsing import (
    parse_query,
    parse_release,
    term_matches,
    title_matches,
)


def test_query_extracts_quality_and_season():
    spec = parse_query("The Bear S03 2160p")
    assert spec.title == "the bear"
    assert spec.seasons == [3]
    assert spec.episode is None
    assert spec.resolution == "2160p"
    assert spec.search_text == "The Bear S03 2160p"  # quality kept so indexers return that quality first


def test_query_4k_alias_and_episode():
    spec = parse_query("Severance s02e05 4K")
    assert spec.resolution == "2160p"
    assert spec.seasons == [2] and spec.episode == 5
    assert spec.title == "severance"


def test_explicit_resolution_wins():
    spec = parse_query("Show 720p", "1080p")
    assert spec.resolution == "1080p"
    assert spec.search_text == "Show 1080p"


def test_search_text_quality_forms():
    assert parse_query("Severance 4K").search_text == "Severance 2160p"
    assert parse_query("Severance", "2160p").search_text == "Severance 2160p"
    assert parse_query("Severance").search_text == "Severance"
    assert parse_query("Severance UHD").season_text(2) == "Severance S02 2160p"
    assert parse_query("Severance").season_text(10) == "Severance S10"


def test_episode_release():
    r = parse_release("The.Bear.S03E01.2160p.WEB-DL.DDP5.1.H.265-NTb")
    assert r.kind == "episode"
    assert r.keys == ["ep:the bear:3:1"]
    assert r.resolution == "2160p"
    assert r.quality_label.startswith("2160p Web")


def test_season_pack_and_multi_episode():
    assert parse_release("The Bear S02 1080p WEBRip x265").keys == ["season:the bear:2"]
    assert parse_release("Show.S01E01E02.1080p.HDTV").keys == ["ep:show:1:1", "ep:show:1:2"]
    assert parse_release("Show.Complete.Series.S01-S05.1080p").keys == [f"season:show:{s}" for s in range(1, 6)]


def test_movie_daily_anime_other():
    assert parse_release("Dune.Part.Two.2024.2160p.UHD.BluRay.REMUX").keys == ["movie:dune part 2:2024"]
    assert parse_release("The.Daily.Show.2024.05.01.720p.WEB").keys == ["date:the daily show:2024-05-01"]
    assert parse_release("[SubsPlease] Frieren - 12 (1080p) [ABCD1234].mkv").keys == ["ep:frieren:a:12"]
    assert parse_release("Artist - Album (2020) [FLAC]").kind == "other"


def test_quality_ranking():
    remux = parse_release("Movie.2020.2160p.BluRay.REMUX")
    webdl = parse_release("Movie.2020.2160p.WEB-DL")
    webrip = parse_release("Movie.2020.2160p.WEBRip")
    hd = parse_release("Movie.2020.1080p.BluRay.REMUX")
    cam = parse_release("Movie 2020 HDCAM")
    assert remux.source_score > webdl.source_score > webrip.source_score
    assert (webrip.resolution_score, webrip.source_score) > (hd.resolution_score, hd.source_score)
    assert cam.blocked_source


def test_strict_title_matching():
    spec = parse_query("The Bear")
    assert title_matches(spec, parse_release("The.Bear.S01E01.1080p.WEB"))
    assert not title_matches(spec, parse_release("The.Bear.Grylls.Show.S01E01.1080p.WEB"))
    assert not title_matches(spec, parse_release("Bear.S01E01.1080p.WEB"))


def test_title_with_year_and_parts():
    assert title_matches(parse_query("Doctor Who 2005"), parse_release("Doctor.Who.2005.S01E01.720p.BluRay"))
    assert title_matches(parse_query("Doctor Who"), parse_release("Doctor.Who.2005.S01E01.720p.BluRay"))
    assert title_matches(parse_query("Dune Part Two"), parse_release("Dune.Part.Two.2024.2160p.UHD.BluRay.REMUX"))
    assert not title_matches(parse_query("Dune"), parse_release("Dune.Part.Two.2024.2160p.UHD.BluRay.REMUX"))
    assert not title_matches(parse_query("Toy Story"), parse_release("Toy.Story.2.1999.1080p.BluRay"))
    assert title_matches(parse_query("Blade Runner 2049"), parse_release("Blade.Runner.2049.2017.1080p.BluRay.x264"))
    assert title_matches(parse_query("Shogun"), parse_release("Shōgun.2024.S01E01.2160p.WEB"))


def test_loose_match_for_non_video():
    spec = parse_query("Artist Album")
    assert title_matches(spec, parse_release("Artist - Album (2020) [FLAC]"))
    assert not title_matches(spec, parse_release("Artist - Other (2020) [FLAC]"))


def test_terms():
    assert term_matches("hevc", "Show.S01E01.1080p.HEVC-GRP")
    assert not term_matches("hdr", "Show.S01E01.1080p.HDRip")  # whole words only
    assert term_matches("/x26[45]/", "Show.S01E01.x265")
