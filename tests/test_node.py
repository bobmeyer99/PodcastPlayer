import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import podcast_player as pp  # noqa: E402


class _SyncThread:
    def __init__(self, target=None, args=(), daemon=None):
        self._t, self._a = target, args

    def start(self):
        self._t(*self._a)


class _NoTimer:
    def __init__(self, *a, **k):
        self.daemon = False

    def start(self):
        pass


def _eps():
    return [{'guid': 'g%d' % i, 'title': 'T%d' % i, 'url': 'http://x/%d.mp3' % i, 'dur': 3000, 'pub': ''}
            for i in (1, 2, 3)]


def _node(tmp_path, monkeypatch):
    ctrl = mock.Mock()
    ctrl.persist_dir = str(tmp_path)
    n = pp.PodcastPlayer(mock.MagicMock(), 'ctl', 'podcast', 'Podcast Player', ctrl)
    n.setDriver = lambda d, v, **kw: None
    n.apply_params({})
    monkeypatch.setattr(pp.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(pp.threading, 'Timer', _NoTimer)
    started = []
    monkeypatch.setattr(n, '_start_stream', lambda: started.append(n._pos))
    monkeypatch.setattr(n, '_kill_proc', lambda: None)
    return n, started


def test_params_defaults_and_clamps(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    assert (n.skip_seconds, n.max_results, n.check_minutes, n.auto_next, n.alerts, n.udm_alerts) == (30, 20, 60, False, True, False)
    n.apply_params({'SKIP_SECONDS': '1', 'MAX_RESULTS': '999', 'CHECK_MINUTES': '1', 'AUTO_NEXT': 'Yes',
                    'ALERTS': 'no', 'UD_MOBILE_ALERTS': 'yes', 'SEARCH_TEXT': '  npr\n news '})
    assert (n.skip_seconds, n.max_results, n.check_minutes, n.auto_next, n.alerts, n.udm_alerts) == (5, 50, 15, True, False, True)
    assert n.search_text == 'npr news'


def test_next_prev_direction_and_bounds(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._episodes = _eps()
    n._ep = n._episodes[1]
    n._sync_ep_idx()
    n.cmd_next()                       # newer
    assert n._ep['guid'] == 'g1' and n._ep_idx == 0 and len(started) == 1
    n.cmd_next()                       # already newest: nothing happens
    assert n._ep['guid'] == 'g1' and len(started) == 1
    n.cmd_prev()
    n.cmd_prev()                       # older
    assert n._ep['guid'] == 'g3' and len(started) == 3
    n.cmd_prev()                       # no older one
    assert n._ep['guid'] == 'g3' and len(started) == 3


def test_seek_only_clamps_at_zero_and_restarts_only_when_playing(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._ep = _eps()[0]
    n._pos = 100.0
    n._seek(30)
    assert n._pos == 130.0 and started == []        # not playing: only the position moves
    n._want = True
    n._seek(-500)
    assert n._pos == 0.0 and started == [0.0]
    n._seek(10 ** 6)                                 # no upper clamp: the listed length may be wrong
    assert n._pos == 1000000.0 and started == [0.0, 1000000.0]
    n._ep = None
    n._seek(30)                                      # nothing to skip in: no crash
    n2, _ = _node(tmp_path, monkeypatch)
    n2.apply_params({'SKIP_SECONDS': '45'})
    n2._ep = _eps()[0]
    n2._pos = 10.0
    n2.cmd_skip_fwd()
    assert n2._pos == 55.0
    n2.cmd_skip_back()
    assert n2._pos == 10.0


def test_pause_remembers_and_resume_backs_up(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._ep = _eps()[0]
    n._pos = 100.0
    n._pstate = pp.PLAYING
    n._want = True
    n.cmd_pause()
    assert n._pstate == pp.PAUSED and n._want is False and n._positions['g1']['pos'] == 100
    n.cmd_resume()
    assert started == [98.0] and n._want is True
    n._pstate = pp.PLAYING
    n.cmd_play_pause()
    assert n._pstate == pp.PAUSED
    n.cmd_play_pause()
    assert len(started) == 2


def test_begin_resumes_saved_position_and_restart(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    eps = _eps()
    n._episodes = eps
    n._positions['g1'] = {'pos': 500, 'dur': 3000, 't': 1}
    n._begin(eps[0])
    assert started == [498.0]
    n._positions['g2'] = {'pos': 0, 'dur': 3000, 't': 1, 'done': True}
    n._begin(eps[1])
    assert started[-1] == 0.0
    n._begin(eps[0])
    n.cmd_restart()
    assert started[-1] == 0.0 and 'g1' not in n._positions


def test_finished_auto_next_and_plain_stop(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._episodes = _eps()
    n._ep = n._episodes[1]
    n._sync_ep_idx()
    n._want = True
    n._finished(n._ep)
    assert n._pstate == pp.STOPPED and n._positions['g2']['done'] and started == []
    n.auto_next = True
    n._finished(n._ep)
    assert n._ep['guid'] == 'g1' and started == [0.0]        # went to the next newer one
    n._finished(n._ep)                                       # newest has no newer: stops
    assert n._pstate == pp.STOPPED and len(started) == 1


def test_on_exit_end_vs_failure(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    monkeypatch.setattr(pp.time, 'sleep', lambda s: None)
    n._ep = _eps()[0]
    n._episodes = [n._ep]
    n._want = True
    n._token = 5
    n._base, n._pos = 0.0, 2990.0
    n._on_exit(5, 0, [])                                     # normal end
    assert n._pstate == pp.STOPPED and n._want is False
    n._want = True
    n._token = 6
    n._base, n._pos = 0.0, 400.0
    n._on_exit(6, 1, ['Server returned 401 Unauthorized'])  # failure: retried from the same spot
    assert started == [400.0]
    n._token = 7
    n._on_exit(8, 1, [])                                     # stale token ignored
    assert len(started) == 1
    n._restarts = 3
    n._launched = pp.time.time()
    n._on_exit(7, 1, ['boom'])
    assert n._pstate == pp.ERROR and n._want is False


def test_favorites_save_move_delete(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._episodes = _eps()
    n._cur_feed = {'name': 'Show', 'feed': 'http://f1'}
    n.cmd_save_fav()
    n.cmd_save_fav()                                         # duplicate ignored
    assert [f['feed'] for f in n._favs] == ['http://f1']
    assert n._seen['http://f1'] == ['g1', 'g2', 'g3']        # what exists now is not news
    n._cur_feed = {'name': 'Two', 'feed': 'http://f2'}
    n.cmd_save_fav()
    n.cmd_fav_up()
    assert [f['feed'] for f in n._favs] == ['http://f2', 'http://f1']
    n.cmd_fav_down()
    n.cmd_del_fav()
    assert [f['feed'] for f in n._favs] == ['http://f1']
    for i in range(12):
        n._cur_feed = {'name': 'S%d' % i, 'feed': 'http://s%d' % i}
        n.cmd_save_fav()
    assert len(n._favs) == pp.MAX_FAVORITES


def test_check_new_alerts_once_and_clear(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    monkeypatch.setattr(pp.time, 'sleep', lambda s: None)
    n._favs = [{'name': 'S', 'feed': 'http://f'}]
    n._seen = {'http://f': ['g2', 'g3']}
    monkeypatch.setattr(pp, 'fetch_feed', lambda url, *a, **k: ('S', _eps()))
    n.udm_alerts = True
    n._check_new()
    assert [p['guid'] for p in n._pending] == ['g1']
    assert n.poly.udm_alert.call_count == 1
    n._last_check = 0
    n._check_new()                                           # same episode is not announced twice
    assert len(n._pending) == 1 and n.poly.udm_alert.call_count == 1
    n._begin(_eps()[0])                                      # playing it clears its alert
    assert n._pending == []
    n._pending = [{'guid': 'x', 'show': 'S', 'feed': 'http://f', 'title': 'T'}]
    n.cmd_clear_new()
    assert n._pending == []


def test_alerts_off_means_no_check(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._favs = [{'name': 'S', 'feed': 'http://f'}]
    called = []
    monkeypatch.setattr(pp, 'fetch_feed', lambda *a, **k: called.append(1) or ('S', _eps()))
    n.alerts = False
    n.long_poll()
    assert called == []
    n.alerts = True
    n._last_check = pp.time.time()                           # checked a moment ago: not due
    n.long_poll()
    assert called == []
    n._last_check = 0
    monkeypatch.setattr(pp.time, 'sleep', lambda s: None)
    n.long_poll()
    assert called == [1]


def test_state_round_trip(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    n._favs = [{'name': 'F', 'artist': '', 'feed': 'http://f', 'count': 1}]
    n._results = [{'name': 'R', 'artist': 'A', 'feed': 'http://r', 'count': 2}]
    n._cur_feed = dict(n._favs[0])
    n._ep = _eps()[1]
    n._positions = {'g2': {'pos': 777, 'dur': 3000, 't': 5}}
    n._seen = {'http://f': ['g1'], 'http://gone': ['x']}
    n._volume, n._mode = 33, pp.OUT_JACK
    n._save_state()
    m, _ = _node(tmp_path, monkeypatch)
    m._load_state()
    assert m._favs == n._favs and m._results == n._results and m._cur_feed == n._cur_feed
    assert m._ep['guid'] == 'g2' and m._pos == 777.0 and m._volume == 33 and m._mode == pp.OUT_JACK
    assert m._seen == {'http://f': ['g1']}                   # a removed favorite's memory is dropped


def test_load_state_ignores_garbage(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    with open(n._state_file, 'w') as f:
        f.write('{"favorites": [1, {"name": "x", "feed": "ftp://bad"}], "positions": {"a": 5}, "volume": "loud"}')
    n._load_state()
    assert n._favs == [] and n._positions == {} and n._volume == 50
    with open(n._state_file, 'w') as f:
        f.write('not json')
    n._load_state()


def test_select_commands_validate(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._results = [{'name': 'R', 'artist': '', 'feed': 'http://r', 'count': 0}]
    loaded = []
    monkeypatch.setattr(n, '_load_feed_async', lambda pod, action=None: loaded.append((pod['feed'], action)))
    n.cmd_select_podcast({'value': '1'})
    n.cmd_select_podcast({'value': '0'})
    n.cmd_select_podcast({'value': '9'})
    n.cmd_select_podcast(None)
    n.cmd_select_fav({'value': '1'})                         # no favorites yet
    n._favs = [{'name': 'F', 'artist': '', 'feed': 'http://f', 'count': 0}]
    n.cmd_select_fav({'query': {'': '1'}})
    assert loaded == [('http://r', None), ('http://f', 'latest')]
    n._episodes = _eps()
    n.cmd_select_episode({'value': '2'})
    assert n._ep['guid'] == 'g2' and len(started) == 1
    n.cmd_select_episode({'value': '99'})
    assert len(started) == 1


def test_volume_and_output_commands(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n.cmd_volume({'value': '250'})
    assert n._volume == 100
    n.cmd_volume({'value': 'x'})
    assert n._volume == 100
    n.cmd_output({'value': '2'})
    assert n._mode == pp.OUT_JACK and started == []          # not playing: no restart
    n._ep, n._want = _eps()[0], True
    n.cmd_output({'value': '1'})
    assert started == [0.0]
    n.cmd_output({'value': '7'})
    assert n._mode == pp.OUT_BT


def test_search_without_text_and_commands_table(tmp_path, monkeypatch):
    n, _ = _node(tmp_path, monkeypatch)
    assert n.search_async() is False and n._srch == pp.SRCH_FAIL
    n.search_text = 'npr'
    monkeypatch.setattr(pp, 'search_podcasts', lambda term, limit: [{'name': 'N', 'artist': '', 'feed': 'http://n', 'count': 1}])
    assert n.search_async() is True
    assert n._results[0]['feed'] == 'http://n' and n._srch == pp.SRCH_DONE
    import json
    prof = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'profile.json')))
    accepted = {c['id'] for nd in prof['nodedefs'] if nd['id'] == 'podcast_player' for c in nd['cmds']['accepts']}
    assert accepted == set(pp.PodcastPlayer.commands)       # every accepted command has a handler


def test_finished_stores_measured_length_when_audio_played(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._episodes = _eps()
    n._ep = dict(n._episodes[0])
    n._sync_ep_idx()
    n._want = True
    n._base, n._pos = 30.0, 888.4                   # 858 s played after a 30 s start: measured length 888 (listed is 3000)
    n._finished(n._ep)
    assert n._positions['g1'] == {'pos': 0, 'dur': 888, 't': n._positions['g1']['t'], 'done': True}
    assert n._episodes[0]['dur'] == 888 and n._ep['dur'] == 888


def test_finished_keeps_listed_length_when_nothing_played(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._episodes = _eps()
    n._ep = dict(n._episodes[0])
    n._sync_ep_idx()
    n._want = True
    n._base, n._pos = 5000.0, 5000.0                # skipped past the real end: nothing played
    n._finished(n._ep)
    assert n._positions['g1']['dur'] == 3000 and n._positions['g1']['done']
    assert n._episodes[0]['dur'] == 3000


def test_reloaded_feed_uses_measured_length_of_finished_episode(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    n._positions['g1'] = {'pos': 0, 'dur': 888, 't': 1, 'done': True}
    monkeypatch.setattr(pp, 'fetch_feed', lambda url: ('Show', _eps()))
    n._load_feed_async({'name': 'Show', 'feed': 'http://x/feed'})
    assert n._episodes[0]['dur'] == 888 and n._episodes[1]['dur'] == 3000


def test_play_latest_leaves_a_playing_newest_episode_alone(tmp_path, monkeypatch):
    n, started = _node(tmp_path, monkeypatch)
    monkeypatch.setattr(pp, 'fetch_feed', lambda url: ('Show', _eps()))
    n._cur_feed = {'name': 'Show', 'feed': 'http://x/feed', 'artist': '', 'count': 3}
    n._ep = _eps()[0]
    n._pstate = pp.PLAYING
    n.cmd_play_latest()
    assert started == []                             # newest is already playing: nothing restarted
    n._pstate = pp.STARTING
    n.cmd_play_latest()
    assert started == []
    n._pstate = pp.PAUSED                            # paused is not playing: it starts it
    n.cmd_play_latest()
    assert len(started) == 1
    n._ep = _eps()[1]                                # an older episode is playing: switch to the newest
    n._pstate = pp.PLAYING
    n.cmd_play_latest()
    assert len(started) == 2 and n._ep['guid'] == 'g1'
