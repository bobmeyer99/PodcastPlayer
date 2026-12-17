import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import podcast_player as pp  # noqa: E402

FEED = b'''<?xml version="1.0"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
<title>Show &amp; Tell</title><image><title>Img</title></image>
<item><title>Ep 3</title><guid>g3</guid><pubDate>Wed, 16 Dec 2026 10:00:00 +0000</pubDate>
<itunes:duration>01:02:03</itunes:duration><enclosure url="https://x/3.mp3" type="audio/mpeg" length="1"/></item>
<item><title>No audio</title><guid>g2</guid></item>
<item><title>Bad scheme</title><enclosure url="ftp://x/1.mp3" type="audio/mpeg"/></item>
<item><title>Ep 0</title><enclosure url="http://x/0.mp3" type="audio/mpeg"/><itunes:duration>90</itunes:duration></item>
</channel></rss>'''


def test_parse_duration():
    assert pp.parse_duration('1234') == 1234
    assert pp.parse_duration('12:34') == 754
    assert pp.parse_duration('1:02:03') == 3723
    for bad in ('', None, 'abc', '-5', '1:2:3:4', 'inf', 'nan'):
        assert pp.parse_duration(bad) == 0


def test_format_time():
    assert pp.format_time(0) == '0:00'
    assert pp.format_time(754) == '12:34'
    assert pp.format_time(3723) == '1:02:03'


def test_valid_http_url():
    assert pp.valid_http_url('https://a.com/x.xml')
    for bad in ('ftp://a.com/x', 'file:///etc/passwd', 'http://', '', None, 'http://a b.com', 'javascript:1'):
        assert not pp.valid_http_url(bad)


def test_parse_feed_basic():
    title, eps = pp.parse_feed(io.BytesIO(FEED))
    assert title == 'Show & Tell'
    assert [e['guid'] for e in eps] == ['g3', 'http://x/0.mp3']
    assert eps[0]['dur'] == 3723 and eps[1]['dur'] == 90
    assert eps[0]['url'] == 'https://x/3.mp3'


def test_parse_feed_limit_and_truncated():
    items = ''.join('<item><title>E%d</title><guid>g%d</guid><enclosure url="http://x/%d.mp3" type="audio/mpeg"/></item>' % (i, i, i) for i in range(40))
    xml = ('<rss><channel><title>T</title>%s</channel></rss>' % items).encode()
    assert len(pp.parse_feed(io.BytesIO(xml))[1]) == 25
    cut = xml[:xml.index(b'<item><title>E5<')] + b'<item><title>broken'
    assert len(pp.parse_feed(io.BytesIO(cut))[1]) == 5      # keeps what it read before the break


def test_parse_feed_errors():
    with pytest.raises(pp.FeedError):
        pp.parse_feed(io.BytesIO(b'<rss><channel><title>T</title></channel></rss>'))
    with pytest.raises(pp.FeedError):
        pp.parse_feed(io.BytesIO(b'not xml at all'))


def test_reader_refuses_entities_and_big_feeds():
    evil = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "b">]><rss><channel/></rss>'
    with pytest.raises(pp.FeedError):
        pp.parse_feed(pp.make_reader(io.BytesIO(evil)))
    with pytest.raises(pp.FeedError):
        pp.parse_feed(pp.make_reader(io.BytesIO(FEED), cap=50))
    assert pp.parse_feed(pp.make_reader(io.BytesIO(FEED)))[0] == 'Show & Tell'


def test_normalize_results():
    data = {'results': [
        {'collectionName': 'A', 'artistName': 'X', 'feedUrl': 'https://a/f.xml', 'trackCount': 5, 'artworkUrl600': 'https://img'},
        {'collectionName': 'No feed'},
        {'collectionName': 'Dup', 'feedUrl': 'https://a/f.xml'},
        {'collectionName': 'Bad', 'feedUrl': 'ftp://a/f'},
        'junk',
        {'collectionName': 'B', 'feedUrl': 'http://b/f'}]}
    out = pp.normalize_results(data, 10)
    assert [o['name'] for o in out] == ['A', 'B']
    assert set(out[0]) == {'name', 'artist', 'feed', 'count'}       # no artwork or preview fields kept
    assert len(pp.normalize_results(data, 1)) == 1
    assert pp.normalize_results(None, 5) == [] and pp.normalize_results({'results': 3}, 5) == []


def test_find_new_episodes():
    eps = [{'guid': g} for g in ('a', 'b', 'c')]
    assert pp.find_new_episodes(eps, None) == ([], ['a', 'b', 'c'])
    assert pp.find_new_episodes(eps, ['b', 'c'])[0] == [{'guid': 'a'}]
    assert pp.find_new_episodes(eps, ['a', 'b', 'c'])[0] == []
    many = [{'guid': 'n%d' % i} for i in range(11)]
    assert pp.find_new_episodes(many, ['x'])[0] == []          # re-ordered feed: no flood
    assert pp.merge_seen(['x', 'a'], ['a', 'b']) == ['a', 'b', 'x']
    assert len(pp.merge_seen([str(i) for i in range(100)], ['a'])) == pp.MAX_SEEN


def test_resume_position():
    assert pp.resume_position(None) == 0
    assert pp.resume_position({'pos': 5}) == 0
    assert pp.resume_position({'pos': 500, 'dur': 3000}) == 498
    assert pp.resume_position({'pos': 500, 'dur': 0}) == 498
    # the listed length is NOT used: a real feed listed 758 s for audio of ~888 s
    assert pp.resume_position({'pos': 2990, 'dur': 3000}) == 2988
    assert pp.resume_position({'pos': 800, 'dur': 758}) == 798
    # only the 'done' flag (ffmpeg really reached the end) makes an episode start over
    assert pp.resume_position({'pos': 0, 'dur': 3000, 'done': True}) == 0
    assert pp.resume_position({'pos': 2990, 'dur': 3000, 'done': True}) == 0


def test_exit_is_end():
    assert not pp.exit_is_end(1, 0, 50, 3000)
    assert pp.exit_is_end(0, 0, 2990, 3000)
    assert not pp.exit_is_end(0, 0, 2400, 3000)       # stopped early with rc 0: looks cut off
    assert pp.exit_is_end(0, 2400, 2400, 3000)        # started past the real end: nothing played
    assert pp.exit_is_end(0, 0, 10, 0)


def test_build_ffmpeg_cmd():
    c = pp.build_ffmpeg_cmd('/usr/local/bin/ffmpeg', 'https://h/e.mp3', 125.7, 0.5, '/dev/dsp')
    assert c[c.index('-ss') + 1] == '125'
    assert c.index('-ss') < c.index('-i')
    assert c[c.index('-i') + 1] == 'https://h/e.mp3'
    assert c[-3:] == ['-f', 'oss', '/dev/dsp'] and '-f oss' in ' '.join(c)
    assert c[c.index('-protocol_whitelist') + 1] == 'http,https,tcp,tls,crypto'
    assert c[c.index('-progress') + 1] == 'pipe:1'
    assert '-ss' not in pp.build_ffmpeg_cmd('f', 'u', 0, 1, 'd')


SNDSTAT = '''Installed devices:
pcm0: <Realtek ALC233> (play/rec)
pcm1: <Anlya.cn ATE1133> (play)
dsp: <Virtual OSS> (play/rec)
'''


def test_resolve_output():
    ex = lambda p: True  # noqa: E731
    assert pp.resolve_output(pp.OUT_AUTO, 'ATE1133', SNDSTAT, ex) == ('/dev/dsp', pp.OUT_BT)
    assert pp.resolve_output(pp.OUT_JACK, 'ATE1133', SNDSTAT, ex) == ('/dev/dsp1', pp.OUT_JACK)
    no_bt = SNDSTAT.replace('dsp: <Virtual OSS> (play/rec)\n', '')
    assert pp.resolve_output(pp.OUT_AUTO, 'ATE1133', no_bt, ex) == ('/dev/dsp1', pp.OUT_JACK)
    assert pp.resolve_output(pp.OUT_BT, 'ATE1133', no_bt, ex) == (None, pp.OUT_BT)
    assert pp.resolve_output(pp.OUT_AUTO, 'nomatch', no_bt, ex)[0] is None


def test_editors_and_labels():
    ed = pp.build_episode_editor([{'title': 'A & B'}, {'title': 'x' * 200}])
    names = ed['ranges'][0]['names']
    assert names['0'] == 'None' and names['1'] == '1. A and B' and len(names['2']) <= 60
    assert ed['ranges'][0]['subset'] == '0,1,2' and ed['ranges'][0]['uom'] == '56'
    assert pp.build_podcast_editor([])['ranges'][0]['subset'] == '0'


def test_flag_and_volume():
    assert pp.flag('No', True) is False and pp.flag('YES', False) is True
    assert pp.flag('', True) is True and pp.flag('maybe', False) is False
    assert pp.volume_to_gain(100) == 1.0 and pp.volume_to_gain(0) == 0.0 and pp.volume_to_gain('x') == round(0.5 ** 1.6, 4)
