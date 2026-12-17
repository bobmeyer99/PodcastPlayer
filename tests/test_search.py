import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import podcast_player as pp  # noqa: E402


def test_search_uses_podcast_index_and_trims_to_limit(monkeypatch):
    seen = {}
    rows = [{'collectionName': 'S%d' % i, 'artistName': 'A', 'feedUrl': 'https://h/%d.xml' % i,
             'trackCount': i, 'artworkUrl600': 'https://img'} for i in range(60)]

    def fake(url, *a, **k):
        seen['url'] = url
        return {'resultCount': 60, 'results': rows}      # the service ignores 'limit' and sends them all

    monkeypatch.setattr(pp, 'http_get_json', fake)
    out = pp.search_podcasts('npr news', 20)
    assert seen['url'].startswith('https://api.podcastindex.org/search?')
    assert 'term=npr+news' in seen['url']
    assert 'apple.com' not in seen['url']
    assert len(out) == 20 and out[0]['name'] == 'S0' and out[-1]['name'] == 'S19'
    assert all(set(o) == {'name', 'artist', 'feed', 'count'} for o in out)


def test_search_empty_answer(monkeypatch):
    monkeypatch.setattr(pp, 'http_get_json', lambda url, *a, **k: {'resultCount': 0, 'results': []})
    assert pp.search_podcasts('zzzz', 20) == []
