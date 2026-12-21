import hashlib

import pytest

from torrent_scout.magnet import magnet_infohash, torrent_infohash


def test_magnet_hex_and_base32():
    hexhash = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
    assert magnet_infohash(f"magnet:?xt=urn:btih:{hexhash.upper()}&dn=x") == hexhash
    b32 = "YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK"
    assert magnet_infohash(f"magnet:?xt=urn:btih:{b32}") == hexhash
    assert magnet_infohash("http://example.com") is None


def test_torrent_infohash():
    info = b"d6:lengthi12e4:name5:hello12:piece lengthi16384e6:pieces20:" + b"a" * 20 + b"e"
    data = b"d8:announce14:http://tracker4:info" + info + b"e"
    assert torrent_infohash(data) == hashlib.sha1(info).hexdigest()


@pytest.mark.parametrize("bad", [b"", b"<html>", b"d4:infoi1e", b"d3:abc", b"d4:info" + b"l" * 200])
def test_torrent_infohash_rejects_garbage(bad):
    with pytest.raises(ValueError):
        torrent_infohash(bad)


def test_jackett_error_is_shortened():
    from torrent_scout.jackett import short_error

    trace = (
        "Jackett.Common.IndexerException: Exception (1337x): Challenge detected but FlareSolverr is not configured\n"
        " ---> FlareSolverrSharp.Exceptions.FlareSolverrException: Challenge detected\n   at Foo.Bar()"
    )
    msg = short_error(trace)
    assert msg.startswith("Challenge detected but FlareSolverr is not configured")
    assert "install the FlareSolverr app" in msg and "\n" not in msg
