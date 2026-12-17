'''Podcast player node for the eisy Podcast Player plugin.

Finds podcasts (the Podcast Index open directory search, or a pasted feed address), lists the
newest 25 episodes of a show, and plays them with ffmpeg on either the Bluetooth speaker
(virtual_oss, /dev/dsp) or the USB-audio back jack (found by name in /dev/sndstat).
Output selection, the stray-ffmpeg protection and the retry logic follow the Internet Radio
plugin. Pause, resume and skip work by stopping ffmpeg and starting it again at a position
(ffmpeg -ss), so the position is always known to the plugin.
'''
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque

import udi_interface

LOGGER = udi_interface.LOGGER
Node = udi_interface.Node

VERSION = '1.0.0'
USER_AGENT = 'eisy-podcast-player/1.0.0'
PODCAST_SEARCH = 'https://api.podcastindex.org/search'
BT_DEVICE = '/dev/dsp'
MAX_FAVORITES = 10
MAX_EPISODES = 25
FEED_MAX_BYTES = 8 * 1024 * 1024    # most of a feed we will read before giving up
REWIND_ON_RESUME = 2                # seconds to back up when resuming
RESUME_MIN = 10                     # a position under this is treated as 'start'
END_GRACE = 120                     # ffmpeg ending this close to the listed length is a normal end
MIN_MEASURED = 5                    # seconds that must have played before a length is trusted
MAX_POSITIONS = 300                 # remembered episode positions
MAX_SEEN = 60                       # remembered episode ids per favorite (for new-episode alerts)
MAX_NEW_AT_ONCE = 10                # more than this at once is a re-ordered feed, not news
FLASH_SECONDS = 60

# Playback state (the ST driver)
STOPPED, PLAYING, STARTING, ERROR, NO_OUTPUT, PAUSED = 0, 1, 2, 3, 4, 5
STATE_TEXT = {0: 'Stopped', 1: 'Playing', 2: 'Starting', 3: 'Error', 4: 'No speaker found', 5: 'Paused'}
OUT_AUTO, OUT_BT, OUT_JACK = 0, 1, 2
OUT_NAMES = {0: 'Auto', 1: 'Bluetooth', 2: 'Back jack'}
# Search / feed state (the SEARCH_ST driver)
SRCH_IDLE, SRCH_BUSY, SRCH_DONE, SRCH_NONE, SRCH_FAIL, SRCH_LOAD = 0, 1, 2, 3, 4, 5
SRCH_TEXT = {0: 'Idle', 1: 'Searching', 2: 'Done', 3: 'No results', 4: 'Failed', 5: 'Loading feed'}

# A feed that cannot be read or has nothing playable in it. (Built with type() because the
# plugin generator wants every 'class' statement in this file to be a node.)
FeedError = type('FeedError', (Exception,), {'__doc__': 'A feed could not be read.'})


# ----------------------------------------------------------------- small helpers

def _to_int(v, default=None):
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return default


def _cmd_value(command):
    '''The value sent with a command (command['value'], else the first query value).'''
    if not isinstance(command, dict):
        return None
    v = command.get('value')
    if v is None:
        q = command.get('query')
        if isinstance(q, dict) and q:
            v = next(iter(q.values()))
    return v


def _clean_text(s):
    s = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(s or ''))
    return re.sub(r'\s+', ' ', s).strip()


def label_safe(text):
    '''Text as it is put into a label on the eisy screen (& becomes 'and', < > become parentheses).'''
    s = str(text or '')
    s = re.sub(r'\s*&\s*', ' and ', s)
    s = s.replace('<', '(').replace('>', ')')
    return re.sub(r'\s+', ' ', s).strip()


def short_error(e):
    return _clean_text(str(e) or e.__class__.__name__)[:120]


def flag(value, default=True):
    s = str(value if value is not None else '').strip().lower()
    if s in ('no', 'false', '0', 'off', 'n'):
        return False
    if s in ('yes', 'true', '1', 'on', 'y'):
        return True
    return default


def parse_duration(text):
    '''itunes:duration ('1234', '12:34' or '1:02:03') in seconds; 0 when unknown.'''
    s = str(text or '').strip()
    if not s:
        return 0
    try:
        if ':' in s:
            parts = [float(p) for p in s.split(':')]
            if len(parts) > 3 or any(p < 0 for p in parts):
                return 0
            total = 0.0
            for p in parts:
                total = total * 60 + p
        else:
            total = float(s)
        return max(0, min(86400, int(total)))
    except (ValueError, OverflowError):
        return 0


def format_time(sec):
    sec = max(0, int(sec or 0))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return '%d:%02d:%02d' % (h, m, s) if h else '%d:%02d' % (m, s)


def valid_http_url(u):
    u = str(u or '').strip()
    if not u or len(u) > 2000 or re.search(r'[\s\x00-\x1f]', u):
        return False
    try:
        p = urllib.parse.urlsplit(u)
        return p.scheme.lower() in ('http', 'https') and bool(p.hostname)
    except ValueError:
        return False


def volume_to_gain(pct):
    try:
        pct = max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        pct = 50
    return round((pct / 100.0) ** 1.6, 4)


def find_ffmpeg():
    for p in ('/usr/local/bin/ffmpeg', '/usr/bin/ffmpeg'):
        if os.path.exists(p):
            return p
    return shutil.which('ffmpeg')


def build_ffmpeg_cmd(ffmpeg, url, start, gain, dev, fmt='oss'):
    '''The ffmpeg command line: play `url` from `start` seconds, with progress on stdout.'''
    cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostats',
           '-protocol_whitelist', 'http,https,tcp,tls,crypto',
           '-user_agent', USER_AGENT, '-rw_timeout', '20000000']
    if start and start >= 1:
        cmd += ['-ss', str(int(start))]
    cmd += ['-i', url, '-vn', '-af', 'volume@v=%s:eval=once' % gain,
            '-ar', '48000', '-ac', '2', '-progress', 'pipe:1', '-f', fmt, dev]
    return cmd


# ----------------------------------------------------------------- sound output

def read_sndstat(path='/dev/sndstat'):
    try:
        with open(path, 'r') as f:
            return f.read()
    except OSError:
        return ''


def find_bluetooth_device(sndstat=None, exists=os.path.exists):
    '''/dev/dsp exists only while virtual_oss is serving a connected Bluetooth speaker.'''
    text = read_sndstat() if sndstat is None else sndstat
    if re.search(r'^dsp:\s*<Virtual OSS>', text, re.M) and exists(BT_DEVICE):
        return BT_DEVICE
    return None


def find_jack_device(match, sndstat=None, exists=os.path.exists):
    '''Find /dev/dspN for the sound card whose name contains `match`.'''
    text = read_sndstat() if sndstat is None else sndstat
    needle = (match or '').strip().lower()
    if not needle:
        return None
    for m in re.finditer(r'^pcm(\d+):\s*<([^>]*)>', text, re.M):
        if needle in m.group(2).lower():
            dev = '/dev/dsp%s' % m.group(1)
            if exists(dev):
                return dev
    return None


def resolve_output(mode, jack_match, sndstat=None, exists=os.path.exists):
    '''Return (device_path_or_None, kind) for the requested output mode.'''
    text = read_sndstat() if sndstat is None else sndstat
    bt = find_bluetooth_device(text, exists)
    jack = find_jack_device(jack_match, text, exists)
    if mode == OUT_BT:
        return (bt, OUT_BT)
    if mode == OUT_JACK:
        return (jack, OUT_JACK)
    if bt:
        return (bt, OUT_BT)
    if jack:
        return (jack, OUT_JACK)
    return (None, OUT_AUTO)


# ------------------------------------------- stray-ffmpeg protection (same as Internet Radio)
#
# ffmpeg runs in its own session so a stop can signal its whole group. If the plugin process
# is killed, ffmpeg would otherwise keep playing: a tiny watchdog shell process per stream
# stops it when the plugin is gone, and a pid file lets the next start stop a leftover one.

WATCHDOG_SH = '''
parent=$1; child=$2; name=$3
ps -o command= -p "$child" 2>/dev/null | grep -q "$name" || exit 0
while kill -0 "$parent" 2>/dev/null; do
  kill -0 "$child" 2>/dev/null || exit 0
  sleep 1
done
kill -TERM -- "-$child" 2>/dev/null || kill -TERM "$child" 2>/dev/null
sleep 2
if kill -0 "$child" 2>/dev/null; then
  kill -KILL -- "-$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null
fi
exit 0
'''


def spawn_watchdog(parent_pid, child_pid, name='ffmpeg', sh='/bin/sh'):
    try:
        wd = subprocess.Popen([sh, '-c', WATCHDOG_SH, 'sh', str(parent_pid), str(child_pid), name],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    except Exception as e:
        LOGGER.warning('Could not start the ffmpeg watchdog: %s', e)
        return None
    threading.Thread(target=wd.wait, daemon=True).start()
    return wd


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _signal_pid(pid, sig):
    try:
        os.killpg(pid, sig)
        return True
    except OSError:
        pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def pid_is_ffmpeg(pid):
    '''True only if pid is really an 'ffmpeg ... -f oss' process (guards against pid reuse).'''
    try:
        out = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return False
    return 'ffmpeg' in out and '-f oss' in out


def reap_stale_ffmpeg(pid_file, is_ffmpeg=pid_is_ffmpeg):
    '''Stop an ffmpeg left over from a previous run. Returns True if one was stopped.'''
    try:
        with open(pid_file, 'r') as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        pid = 0
    stopped = False
    if pid > 1 and pid != os.getpid() and _pid_alive(pid) and is_ffmpeg(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not _signal_pid(pid, sig):
                break
            stopped = True
            for _ in range(30):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
            if not _pid_alive(pid):
                break
    try:
        os.remove(pid_file)
    except OSError:
        pass
    return stopped


def load_json(path, default):
    try:
        with open(path, 'r') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)


# ----------------------------------------------------------------- web access

def _make_redirect_handler():
    '''A redirect handler that follows redirects only to http/https addresses.'''
    base = urllib.request.HTTPRedirectHandler

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ('http', 'https'):
            raise urllib.error.HTTPError(newurl, code, 'redirect to a non-web address refused', headers, fp)
        return base.redirect_request(self, req, fp, code, msg, headers, newurl)

    return type('SafeRedirect', (base,), {'redirect_request': redirect_request})


def _opener():
    return urllib.request.build_opener(urllib.request.HTTPHandler, urllib.request.HTTPSHandler,
                                       _make_redirect_handler())


def http_get_json(url, timeout=15, max_bytes=2 * 1024 * 1024):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    with _opener().open(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError('the answer was too large')
    return json.loads(data.decode('utf-8', 'replace'))


def normalize_results(data, limit):
    '''Podcasts from a directory search answer: name, artist, feed address, episode count.

    The answer is a JSON object with a 'results' list (the Apple-style shape the Podcast Index
    search address returns). Only these fields are kept (no artwork or preview links). Entries
    without a usable feed address are skipped, and the list is cut to `limit` here because the
    search service does not honor a result limit itself.
    '''
    out, seen = [], set()
    rows = data.get('results') if isinstance(data, dict) else None
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        feed = str(r.get('feedUrl') or '').strip()
        name = _clean_text(r.get('collectionName') or r.get('trackName') or '')
        if not name or not valid_http_url(feed) or feed in seen:
            continue
        seen.add(feed)
        out.append({'name': name[:100], 'artist': _clean_text(r.get('artistName') or '')[:80],
                    'feed': feed, 'count': _to_int(r.get('trackCount'), 0) or 0})
        if len(out) >= limit:
            break
    return out


def search_podcasts(term, limit):
    q = urllib.parse.urlencode({'term': term, 'limit': int(limit)})
    return normalize_results(http_get_json(PODCAST_SEARCH + '?' + q), limit)


# ----------------------------------------------------------------- podcast feeds

def make_reader(resp, cap=FEED_MAX_BYTES):
    '''A file-like wrapper for a feed download: caps its size and refuses XML entity declarations.'''
    state = {'n': 0, 'tail': b''}

    def read(size=-1):
        if size is None or size < 0 or size > 65536:
            size = 65536
        chunk = resp.read(size)
        state['n'] += len(chunk)
        if state['n'] > cap:
            raise FeedError('the feed is too large')
        probe = state['tail'] + chunk
        if b'<!ENTITY' in probe:
            raise FeedError('the feed uses XML entity declarations, which are not accepted')
        state['tail'] = probe[-8:]
        return chunk

    return types.SimpleNamespace(read=read)


def _local(tag):
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


def _parse_item(item):
    title = guid = pub = durtxt = url = ''
    for c in item:
        n = _local(c.tag)
        if n == 'title' and not title:
            title = _clean_text(c.text)
        elif n == 'guid':
            guid = _clean_text(c.text)
        elif n == 'pubDate':
            pub = _clean_text(c.text)
        elif n == 'duration':
            durtxt = c.text or ''
        elif n == 'enclosure' and not url:
            u = str(c.get('url') or '').strip()
            t = str(c.get('type') or '').strip().lower()
            if valid_http_url(u) and (not t or t.startswith(('audio/', 'video/')) or 'octet-stream' in t):
                url = u
    if not url:
        return None
    return {'guid': (guid or url)[:500], 'title': (title or 'Untitled episode')[:200], 'url': url,
            'dur': parse_duration(durtxt), 'pub': pub[:40]}


def parse_feed(fileobj, limit=MAX_EPISODES):
    '''Read a podcast RSS feed: (show title, newest `limit` playable episodes).

    Reads only as far as needed, in feed order (newest first is the usual order). Items with
    no http(s) audio/video enclosure are skipped.
    '''
    title, episodes, stack = '', [], []
    try:
        for event, elem in ET.iterparse(fileobj, events=('start', 'end')):
            name = _local(elem.tag)
            if event == 'start':
                stack.append(name)
                continue
            if stack:
                stack.pop()
            if name == 'title' and not title and stack and stack[-1] == 'channel':
                title = _clean_text(elem.text)[:100]
            elif name == 'item' and stack and stack[-1] == 'channel':
                ep = _parse_item(elem)
                if ep:
                    episodes.append(ep)
                elem.clear()
                if len(episodes) >= limit:
                    break
    except ET.ParseError as e:
        if not episodes:
            raise FeedError('the feed is not valid XML (%s)' % e)
    if not episodes:
        raise FeedError('the feed has no playable episodes')
    return title, episodes


def fetch_feed(url, limit=MAX_EPISODES, timeout=20):
    if not valid_http_url(url):
        raise FeedError('not a web address')
    req = urllib.request.Request(url, headers={
        'User-Agent': USER_AGENT, 'Accept': 'application/rss+xml, application/xml, text/xml, */*'})
    with _opener().open(req, timeout=timeout) as resp:
        return parse_feed(make_reader(resp), limit)


def find_new_episodes(episodes, seen, max_new=MAX_NEW_AT_ONCE):
    '''(new episodes, all current ids). `seen` None = first look: nothing is new, just note them.

    More than `max_new` unknown episodes at once means the feed was re-ordered or re-issued,
    not that there is news, so none are reported.
    '''
    guids = [e['guid'] for e in episodes]
    if seen is None:
        return [], guids
    known = set(seen)
    new = [e for e in episodes if e['guid'] not in known]
    if len(new) > max_new:
        return [], guids
    return new, guids


def merge_seen(old, guids):
    gs = set(guids)
    return (list(guids) + [g for g in (old or []) if g not in gs])[:MAX_SEEN]


def resume_position(rec, dur=0):
    '''Where to start an episode: the saved position (backed up a little), else 0.

    Only the 'done' flag (set when ffmpeg really reached the end) makes an episode start over.
    The feed's listed length is not used: it is often wrong (one real feed listed 758 s for
    audio that ran about 888 s), so a rule based on it could wrongly discard a real position.
    `dur` is accepted for compatibility and ignored.
    '''
    if not isinstance(rec, dict) or rec.get('done'):
        return 0
    pos = _to_int(rec.get('pos'), 0) or 0
    if pos < RESUME_MIN:
        return 0
    return max(0, pos - REWIND_ON_RESUME)


def exit_is_end(rc, start, pos, dur):
    '''True if ffmpeg stopped because the episode ended, False if it looks like a failure.'''
    if rc != 0:
        return False
    if not dur:
        return True
    if pos - start < 5:
        return True         # nothing played: the start was at or past the end
    return pos >= dur - END_GRACE


def _find_feed(items, feed):
    for i, s in enumerate(items):
        if s.get('feed') == feed:
            return i
    return -1


def _clean_pod(x):
    if not isinstance(x, dict):
        return None
    feed = str(x.get('feed') or '').strip()
    name = _clean_text(x.get('name') or '')
    if not name or not valid_http_url(feed):
        return None
    return {'name': name[:100], 'artist': _clean_text(x.get('artist') or '')[:80], 'feed': feed,
            'count': _to_int(x.get('count'), 0) or 0}


def _clean_ep(x):
    if not isinstance(x, dict) or not x.get('guid') or not valid_http_url(x.get('url')):
        return None
    return {'guid': str(x['guid'])[:500], 'title': _clean_text(x.get('title') or 'Untitled episode')[:200],
            'url': str(x['url']).strip(), 'dur': _to_int(x.get('dur'), 0) or 0, 'pub': str(x.get('pub') or '')[:40]}


def _choice_editor(editor_id, labels):
    '''An editor with 'None' as choice 0 and one named choice per entry (choice N = entry N-1).'''
    names = {'0': 'None'}
    for i, text in enumerate(labels, 1):
        names[str(i)] = label_safe('%d. %s' % (i, text or 'Untitled'))[:60]
    return {'id': editor_id, 'ranges': [{'uom': '56', 'subset': ','.join(names.keys()), 'names': names}]}


def build_podcast_editor(pods):
    return _choice_editor('ed_podcast_sel', [p.get('name') for p in pods or []])


def build_fav_editor(favs):
    return _choice_editor('ed_fav_sel', [p.get('name') for p in favs or []])


def build_episode_editor(eps):
    return _choice_editor('ed_episode_sel', [e.get('title') for e in eps or []])


# ----------------------------------------------------------------- the node

class PodcastPlayer(Node):
    id = 'podcast_player'
    drivers = [
        {'driver': 'ST', 'value': 0, 'uom': 25, 'name': 'Playback'},
        {'driver': 'PODCAST_NO', 'value': 0, 'uom': 56, 'name': 'Podcast'},
        {'driver': 'FAV_NO', 'value': 0, 'uom': 56, 'name': 'Favorite'},
        {'driver': 'EPISODE_NO', 'value': 0, 'uom': 56, 'name': 'Episode'},
        {'driver': 'EP_POS', 'value': 0, 'uom': 58, 'name': 'Position'},
        {'driver': 'DUR', 'value': 0, 'uom': 58, 'name': 'Length'},
        {'driver': 'SVOL', 'value': 50, 'uom': 51, 'name': 'Volume'},
        {'driver': 'OUTPUT', 'value': 0, 'uom': 25, 'name': 'Output'},
        {'driver': 'NEW_EPS', 'value': 0, 'uom': 56, 'name': 'New Episodes'},
        {'driver': 'SEARCH_ST', 'value': 0, 'uom': 25, 'name': 'Search'},
    ]

    def __init__(self, poly, primary, address, name, ctrl):
        super(PodcastPlayer, self).__init__(poly, primary, address, name)
        self._ctrl = ctrl
        self._lock = threading.RLock()
        self._push_lock = threading.Lock()
        self._editor_key = None
        self._proc = None
        self._token = 0
        self._want = False          # the customer wants audio playing
        self._pstate = STOPPED
        self._active_kind = 0
        self._launched = 0.0
        self._restarts = 0
        self._base = 0.0            # where the running ffmpeg started in the episode (seconds)
        self._pos = 0.0             # current position in the episode (seconds)
        self._results = []          # latest search results (podcasts)
        self._favs = []             # favorite podcasts, in slot order (max 10)
        self._cur_feed = None       # the podcast whose episodes are listed {name, feed}
        self._episodes = []         # its newest episodes, newest first
        self._ep = None             # the episode that is playing / paused / selected
        self._ep_idx = -1           # its index in _episodes, or -1
        self._positions = {}        # episode guid -> {pos, dur, t, done?}
        self._seen = {}             # favorite feed -> episode guids already known
        self._pending = []          # new-episode alerts not yet cleared
        self._last_check = 0.0
        self._check_busy = False
        self._feed_seq = 0
        self._search_busy = False
        self._srch = SRCH_IDLE
        self._srch_msg = None
        self._volume = 50
        self._mode = OUT_AUTO
        self.search_text = ''
        self.feed_url = ''
        self.max_results = 20
        self.skip_seconds = 30
        self.auto_next = False
        self.alerts = True
        self.udm_alerts = False
        self.check_minutes = 60
        self.jack_match = 'ATE1133'
        pdir = getattr(ctrl, 'persist_dir', None) or os.path.join(os.getcwd(), 'persist')
        try:
            os.makedirs(pdir, exist_ok=True)
        except OSError as e:
            LOGGER.error('Cannot create persist dir %s: %s', pdir, e)
        self._state_file = os.path.join(pdir, 'podcast_state.json')
        self._pid_file = os.path.join(pdir, 'ffmpeg.pid')

    # ---- setup / settings / saved state
    def setup(self, params):
        try:
            if reap_stale_ffmpeg(self._pid_file):
                LOGGER.warning('Stopped an ffmpeg left running by the previous plugin process')
        except Exception as e:
            LOGGER.error('Could not check for a leftover ffmpeg: %s', e)
        self.apply_params(params)
        self._load_state()
        self._publish_lists()
        self.update_drivers()
        with self._lock:
            self._show_pending()
            cur = dict(self._cur_feed) if self._cur_feed else None
        if cur:
            self._load_feed_async(cur)      # bring back the episode list of the last show
        elif self.search_text and not self._results:
            self.search_async()

    def apply_params(self, params):
        params = params or {}
        self.search_text = _clean_text(params.get('SEARCH_TEXT'))[:100]
        self.feed_url = str(params.get('FEED_URL') or '').strip()
        self.max_results = max(5, min(50, _to_int(params.get('MAX_RESULTS'), 20) or 20))
        self.skip_seconds = max(5, min(300, _to_int(params.get('SKIP_SECONDS'), 30) or 30))
        self.auto_next = flag(params.get('AUTO_NEXT'), False)
        self.alerts = flag(params.get('ALERTS'), True)
        self.udm_alerts = flag(params.get('UD_MOBILE_ALERTS'), False)
        self.check_minutes = max(15, min(1440, _to_int(params.get('CHECK_MINUTES'), 60) or 60))
        self.jack_match = str(params.get('JACK_NAME_MATCH') or 'ATE1133').strip()
        LOGGER.info('Settings: search=%r feed=%s max=%d skip=%d auto_next=%s alerts=%s udm=%s every=%dmin jack=%r',
                    self.search_text, 'set' if self.feed_url else 'empty', self.max_results, self.skip_seconds,
                    self.auto_next, self.alerts, self.udm_alerts, self.check_minutes, self.jack_match)
        with self._lock:
            self._show_pending()

    def _load_state(self):
        d = load_json(self._state_file, {})
        if not isinstance(d, dict):
            d = {}
        with self._lock:
            self._favs = [p for p in (_clean_pod(x) for x in d.get('favorites') or []) if p][:MAX_FAVORITES]
            self._results = [p for p in (_clean_pod(x) for x in d.get('results') or []) if p]
            self._volume = max(0, min(100, _to_int(d.get('volume'), 50)))
            m = _to_int(d.get('output'), OUT_AUTO)
            self._mode = m if m in (OUT_AUTO, OUT_BT, OUT_JACK) else OUT_AUTO
            self._cur_feed = _clean_pod(d.get('current_feed'))
            self._ep = _clean_ep(d.get('current_ep'))
            pos = {}
            for g, r in (d.get('positions') or {}).items():
                if isinstance(r, dict):
                    pos[str(g)] = {'pos': _to_int(r.get('pos'), 0) or 0, 'dur': _to_int(r.get('dur'), 0) or 0,
                                   't': _to_int(r.get('t'), 0) or 0, 'done': bool(r.get('done'))}
            self._positions = pos
            seen = {}
            for f, gs in (d.get('seen') or {}).items():
                if isinstance(gs, list):
                    seen[str(f)] = [str(g) for g in gs][:MAX_SEEN]
            self._seen = seen
            self._pending = [{'guid': str(p.get('guid')), 'show': _clean_text(p.get('show'))[:100],
                              'feed': str(p.get('feed') or ''), 'title': _clean_text(p.get('title'))[:200]}
                             for p in d.get('pending') or [] if isinstance(p, dict) and p.get('guid')][-50:]
            self._last_check = float(d.get('last_check') or 0)
            if self._ep:
                rec = self._positions.get(self._ep['guid'])
                self._pos = float(rec['pos']) if rec and not rec.get('done') else 0.0

    def _save_state(self):
        with self._lock:
            keep = {f['feed'] for f in self._favs}
            data = {'favorites': self._favs, 'results': self._results, 'volume': self._volume,
                    'output': self._mode, 'current_feed': self._cur_feed, 'current_ep': self._ep,
                    'positions': self._positions, 'seen': {k: v for k, v in self._seen.items() if k in keep},
                    'pending': self._pending, 'last_check': self._last_check}
            try:
                save_json(self._state_file, data)
            except (OSError, TypeError, ValueError) as e:
                LOGGER.error('Could not save podcast state: %s', e)

    def _write_pid(self, pid):
        try:
            with open(self._pid_file, 'w') as f:
                f.write(str(pid))
        except OSError as e:
            LOGGER.warning('Could not write %s: %s', self._pid_file, e)

    def _clear_pid(self, pid):
        try:
            with open(self._pid_file, 'r') as f:
                if f.read().strip() != str(pid):
                    return
            os.remove(self._pid_file)
        except OSError:
            pass

    # ---- drivers / notices / editors
    def _set(self, driver, value, text=None, force=False):
        try:
            kw = {}
            if text:
                kw['text'] = text
            if force:
                kw['force'] = True
            self.setDriver(driver, value, **kw)
        except TypeError:
            self.setDriver(driver, value)
        except Exception as e:
            LOGGER.error('setDriver %s failed: %s', driver, e)

    def _set_st(self):
        text = STATE_TEXT.get(self._pstate)
        if self._pstate == PLAYING and self._active_kind in OUT_NAMES:
            text = 'Playing on %s' % OUT_NAMES[self._active_kind]
        self._set('ST', self._pstate, text)

    def _set_state(self, st):
        self._pstate = st
        self._set_st()

    def _set_search(self, state, msg=None):
        self._srch = state
        self._srch_msg = msg
        self._set('SEARCH_ST', state, msg or SRCH_TEXT.get(state), force=True)

    def _set_pos(self):
        self._set('EP_POS', int(self._pos), format_time(self._pos))

    def update_drivers(self):
        with self._lock:
            self._set_st()
            feed = self._cur_feed['feed'] if self._cur_feed else ''
            ri = _find_feed(self._results, feed) if feed else -1
            fi = _find_feed(self._favs, feed) if feed else -1
            self._set('PODCAST_NO', ri + 1 if ri >= 0 else 0, self._results[ri]['name'] if ri >= 0 else None)
            self._set('FAV_NO', fi + 1 if fi >= 0 else 0, self._favs[fi]['name'] if fi >= 0 else None)
            ep = self._ep
            self._set('EPISODE_NO', self._ep_idx + 1 if self._ep_idx >= 0 else 0,
                      ep['title'][:80] if ep and self._ep_idx >= 0 else None)
            self._set_pos()
            self._set('DUR', int(ep.get('dur') or 0) if ep else 0)
            self._set('SVOL', self._volume)
            self._set('OUTPUT', self._mode)
            self._set('SEARCH_ST', self._srch, self._srch_msg or SRCH_TEXT.get(self._srch))
            self._show_pending()

    def _notice(self, key, text):
        try:
            self.poly.Notices[key] = text
        except Exception as e:
            LOGGER.warning('Notice failed: %s', e)

    def _clear_notice(self, key):
        try:
            self.poly.Notices.delete(key)
        except Exception:
            pass

    def _flash(self, key, text, seconds=FLASH_SECONDS):
        '''A short message on the configuration page that clears itself.'''
        self._notice(key, text)
        t = threading.Timer(seconds, self._clear_notice, (key,))
        t.daemon = True
        t.start()

    def _publish_lists(self):
        with self._lock:
            editors = [build_podcast_editor(self._results), build_fav_editor(self._favs),
                       build_episode_editor(self._episodes)]
            key = json.dumps(editors, sort_keys=True)
            if key == self._editor_key:
                return
            self._editor_key = key
        # updateJsonProfile(waitResponse) blocks, so never run it on the caller's thread.
        threading.Thread(target=self._send_editors, args=(editors, key), daemon=True).start()

    def _send_editors(self, editors, key):
        with self._push_lock:
            try:
                resp = self.poly.updateJsonProfile({'editors': editors}, {'waitResponse': True})
                LOGGER.info('Choices updated: %s', resp)
            except Exception as e:
                LOGGER.warning('Could not update the podcast choices: %s', e)
                with self._lock:
                    if self._editor_key == key:
                        self._editor_key = None

    # ---- position memory
    def _sync_ep_idx(self):
        self._ep_idx = -1
        if self._ep:
            for i, e in enumerate(self._episodes):
                if e['guid'] == self._ep['guid']:
                    self._ep_idx = i
                    break

    def _remember(self):
        '''Keep the current episode's position (lock held; the caller saves).'''
        ep = self._ep
        if not ep or not ep.get('guid'):
            return
        pos = int(self._pos)
        if pos < 1:
            return
        self._positions[ep['guid']] = {'pos': pos, 'dur': ep.get('dur') or 0, 't': int(time.time())}
        extra = len(self._positions) - MAX_POSITIONS
        if extra > 0:
            for g, _r in sorted(self._positions.items(), key=lambda kv: kv[1].get('t', 0))[:extra]:
                del self._positions[g]

    # ---- new-episode alerts
    def _show_pending(self):
        n = len(self._pending)
        last = self._pending[-1] if n else None
        self._set('NEW_EPS', n, ('%s: %s' % (last['show'], last['title']))[:80] if last else None, force=True)
        if n and self.alerts:
            lines = ['%s: %s' % (p['show'], p['title']) for p in self._pending[-5:]]
            extra = n - len(lines)
            text = 'New episodes: ' + ' | '.join(lines) + (' | ...and %d more' % extra if extra > 0 else '')
            self._notice('podcast_new', text[:500])
        else:
            self._clear_notice('podcast_new')

    def _clear_pending(self, guid=None, feed=None):
        before = len(self._pending)
        self._pending = [p for p in self._pending
                         if not ((guid and p['guid'] == guid) or (feed and p['feed'] == feed))]
        if len(self._pending) != before:
            self._show_pending()

    def long_poll(self):
        '''Called from the controller's long poll: look for new episodes when it is time.'''
        with self._lock:
            if not self.alerts or not self._favs or self._check_busy:
                return
            if time.time() - self._last_check < self.check_minutes * 60:
                return
            self._check_busy = True
        threading.Thread(target=self._check_new, daemon=True).start()

    def _check_new(self):
        try:
            with self._lock:
                favs = [dict(f) for f in self._favs]
            found = []
            for f in favs:
                try:
                    _show, eps = fetch_feed(f['feed'])
                except Exception as e:
                    LOGGER.debug('New-episode check of %s failed: %s', f['name'], e)
                    continue
                with self._lock:
                    old = self._seen.get(f['feed'])
                    new, guids = find_new_episodes(eps, old)
                    self._seen[f['feed']] = merge_seen(old, guids)
                    for e in new:
                        rec = self._positions.get(e['guid'])
                        if not (rec and rec.get('done')):
                            found.append((f, e))
                time.sleep(2)       # be gentle with the hosts
            with self._lock:
                self._last_check = time.time()
            if found:
                self._announce(found)
            self._save_state()
        except Exception as e:
            LOGGER.error('New-episode check failed: %s', e)
        finally:
            with self._lock:
                self._check_busy = False

    def _announce(self, found):
        added = []
        with self._lock:
            for f, e in found:
                if any(p['guid'] == e['guid'] for p in self._pending):
                    continue
                item = {'guid': e['guid'], 'show': f['name'], 'feed': f['feed'], 'title': e['title']}
                self._pending.append(item)
                added.append(item)
            self._pending = self._pending[-50:]
            self._show_pending()
        LOGGER.info('New episodes: %s', ['%s: %s' % (a['show'], a['title']) for a in added])
        if added and self.udm_alerts:
            try:
                body = '; '.join('%s: %s' % (a['show'], a['title']) for a in added[:5])
                self.poly.udm_alert('New podcast episode' + ('s' if len(added) > 1 else ''), body[:300])
            except Exception as e:
                LOGGER.warning('UD Mobile alert failed: %s', e)

    # ---- search and feed loading
    def search_async(self):
        with self._lock:
            if self._search_busy:
                return False
            term = self.search_text
            if not term:
                self._set_search(SRCH_FAIL, 'Set SEARCH_TEXT on the plugin page first')
                return False
            self._search_busy = True
            self._set_search(SRCH_BUSY, "Searching for '%s'" % term)
        threading.Thread(target=self._do_search, args=(term,), daemon=True).start()
        return True

    def _do_search(self, term):
        try:
            results, err = search_podcasts(term, self.max_results), None
        except Exception as e:
            results, err = None, e
        with self._lock:
            self._search_busy = False
            if err is not None:
                LOGGER.warning('Podcast search failed: %s', err)
                self._set_search(SRCH_FAIL, 'Search failed: %s' % short_error(err))
                return
            if not results:
                self._set_search(SRCH_NONE, "No podcasts found for '%s'" % term)
                return
            self._results = results
            self._save_state()
            self._set_search(SRCH_DONE, "Found %d podcast%s for '%s'" % (len(results), '' if len(results) == 1 else 's', term))
        self._publish_lists()
        self.update_drivers()

    def _load_feed_async(self, podcast, action=None):
        '''Read a show's feed in the background. action 'latest' then plays its newest episode.'''
        with self._lock:
            self._feed_seq += 1
            seq = self._feed_seq
            self._set_search(SRCH_LOAD, "Loading '%s'" % (podcast.get('name') or podcast.get('feed')))
        threading.Thread(target=self._do_load_feed, args=(podcast, action, seq), daemon=True).start()

    def _do_load_feed(self, podcast, action, seq):
        try:
            show, eps = fetch_feed(podcast['feed'])
            err = None
        except Exception as e:
            show, eps, err = '', None, e
        with self._lock:
            if seq != self._feed_seq:
                return      # a newer request replaced this one
            if err is not None or not eps:
                LOGGER.warning('Could not read feed %s: %s', podcast.get('feed'), err)
                self._set_search(SRCH_FAIL, 'Could not read the feed: %s' % short_error(err or 'no episodes'))
                return
            name = (podcast.get('name') or show or podcast['feed'])[:100]
            if podcast.get('adopt'):
                entry = {'name': name, 'artist': '', 'feed': podcast['feed'], 'count': len(eps)}
                self._results = ([entry] + [r for r in self._results if r.get('feed') != podcast['feed']])[:max(5, self.max_results)]
            self._cur_feed = {'name': name, 'artist': podcast.get('artist', ''), 'feed': podcast['feed'], 'count': len(eps)}
            for e in eps:       # a length measured on an earlier full play beats the feed's listed one
                rec = self._positions.get(e['guid'])
                if rec and rec.get('done') and rec.get('dur'):
                    e['dur'] = rec['dur']
            self._episodes = eps
            self._sync_ep_idx()
            self._save_state()
            self._set_search(SRCH_DONE, "Loaded %d episode%s of '%s'" % (len(eps), '' if len(eps) == 1 else 's', name))
        self._publish_lists()
        self.update_drivers()
        if action == 'latest':
            with self._lock:
                already = (bool(eps) and self._ep is not None and self._ep.get('guid') == eps[0]['guid']
                           and self._pstate in (PLAYING, STARTING))
            if already:
                LOGGER.info('The newest episode is already playing; leaving it')
                return
            self._play_index(0)

    # ---- playing
    def _play_index(self, i):
        with self._lock:
            if not 0 <= i < len(self._episodes):
                self._flash('podcast_info', 'That episode is not in the list.')
                return
            self._begin(self._episodes[i])

    def _begin(self, ep, start=None):
        '''Start playing `ep` (lock held). start None = continue where it was left, else from `start`.'''
        self._remember()
        self._ep = dict(ep)
        if start is None:
            start = resume_position(self._positions.get(ep['guid']), ep.get('dur') or 0)
        self._pos = float(start)
        self._want = True
        self._restarts = 0
        self._sync_ep_idx()
        self._clear_pending(guid=ep['guid'])
        self._save_state()
        self._start_stream()

    def _kill_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
            self._token += 1
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            for sig, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                except Exception:
                    try:
                        proc.send_signal(sig)
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self._clear_pid(proc.pid)

    def _start_stream(self):
        '''(Re)start ffmpeg on the current episode, at the current position, on the chosen output.'''
        with self._lock:
            self._kill_proc()
            ep = self._ep
            if ep is None:
                self._want = False
                self._active_kind = 0
                self._set_state(STOPPED)
                return
            dev, kind = resolve_output(self._mode, self.jack_match)
            if not dev:
                self._active_kind = 0
                self._set_state(NO_OUTPUT)
                if self._mode == OUT_BT:
                    why = 'No Bluetooth speaker is connected.'
                elif self._mode == OUT_JACK:
                    why = 'The back earphone jack (USB audio) was not found.'
                else:
                    why = 'No Bluetooth speaker is connected and the back jack was not found.'
                self._notice('podcast_output', why + ' Playback will resume automatically when one appears.')
                return
            self._clear_notice('podcast_output')
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                self._want = False
                self._set_state(ERROR)
                self._notice('podcast_stream', 'ffmpeg was not found on this system.')
                return
            cmd = build_ffmpeg_cmd(ffmpeg, ep['url'], self._pos, volume_to_gain(self._volume), dev)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, close_fds=True, start_new_session=True)
            except Exception as e:
                LOGGER.error('Could not start ffmpeg: %s', e)
                self._want = False
                self._set_state(ERROR)
                self._notice('podcast_stream', 'Could not start playback: %s' % e)
                return
            self._proc = proc
            self._write_pid(proc.pid)
            spawn_watchdog(os.getpid(), proc.pid)
            self._token += 1
            token = self._token
            base = self._base = float(self._pos)
            self._active_kind = kind
            self._launched = time.time()
            self._set_state(STARTING)
            self.update_drivers()
            LOGGER.info('Playing "%s" from %s on %s (%s)', ep['title'], format_time(base), dev, OUT_NAMES.get(kind))
        threading.Thread(target=self._watch_progress, args=(proc, token, base), daemon=True).start()
        threading.Thread(target=self._watch, args=(proc, token), daemon=True).start()
        t = threading.Timer(4.0, self._mark_playing, (token,))
        t.daemon = True
        t.start()

    def _watch_progress(self, proc, token, base):
        '''Read ffmpeg's -progress lines: out_time_us is how far into the run it is.'''
        try:
            for raw in proc.stdout:
                line = raw.decode('utf-8', 'replace').strip()
                if line.startswith('out_time_us='):
                    us = _to_int(line.split('=', 1)[1])
                    if us is None or us < 0:
                        continue
                    with self._lock:
                        if token != self._token:
                            return
                        self._pos = base + us / 1e6
        except Exception:
            pass

    def _watch(self, proc, token):
        tail = deque(maxlen=8)
        try:
            for raw in proc.stderr:
                line = raw.decode('utf-8', 'replace').strip()
                if line:
                    tail.append(line)
                    LOGGER.debug('ffmpeg: %s', line)
        except Exception:
            pass
        rc = proc.wait()
        self._clear_pid(proc.pid)
        self._on_exit(token, rc, list(tail))

    def _mark_playing(self, token):
        with self._lock:
            if token == self._token and self._proc is not None and self._proc.poll() is None:
                self._clear_notice('podcast_stream')
                self._set_state(PLAYING)

    def _on_exit(self, token, rc, tail):
        with self._lock:
            if token != self._token:
                return  # stopped, paused or replaced on purpose
            self._proc = None
            if not self._want:
                self._set_state(STOPPED)
                return
            ep = self._ep or {}
            if exit_is_end(rc, self._base, self._pos, ep.get('dur') or 0):
                self._finished(ep)
                return
            self._remember()
            if time.time() - self._launched > 60:
                self._restarts = 0
            self._restarts += 1
            n = self._restarts
            last = tail[-1] if tail else 'exit code %s' % rc
        LOGGER.warning('Episode stream ended early (rc=%s, attempt %d): %s', rc, n, last)
        if n <= 3:
            with self._lock:
                self._set_state(STARTING)
            time.sleep(3)
            with self._lock:
                if self._token != token or not self._want or self._proc is not None:
                    return
            self._start_stream()       # carries on from the last known position
        else:
            with self._lock:
                self._want = False
                self._active_kind = 0
                self._set_state(ERROR)
                self._notice('podcast_stream', 'The episode stopped and could not be restarted: %s' % last)
            self._save_state()

    def _finished(self, ep):
        '''The episode played to its end (lock held).'''
        g = ep.get('guid')
        # A feed's listed length is often wrong, so when real audio played, keep the measured
        # length (where ffmpeg ended) instead. If nothing played (the start was already past
        # the end) the position proves nothing, so the listed length stays.
        measured = int(self._pos) if (self._pos - self._base) >= MIN_MEASURED else 0
        dur = measured or (ep.get('dur') or 0)
        if measured:
            ep['dur'] = measured
            for e in self._episodes:
                if e.get('guid') == g:
                    e['dur'] = measured
        if g:
            self._positions[g] = {'pos': 0, 'dur': dur, 't': int(time.time()), 'done': True}
        self._pos = 0.0
        self._want = False
        self._clear_pending(guid=g)
        nxt = self._ep_idx - 1          # the next newer episode in the list
        if self.auto_next and self._ep_idx >= 1 and nxt < len(self._episodes):
            self._begin(self._episodes[nxt])
            return
        self._active_kind = 0
        self._set_state(STOPPED)
        self._set_pos()
        self._set('DUR', int(dur))
        self._save_state()

    def _send_volume(self):
        with self._lock:
            proc = self._proc
            gain = volume_to_gain(self._volume)
        if proc is not None and proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(('cvolume@v -1 volume %s\n' % gain).encode())
                proc.stdin.flush()
            except Exception as e:
                LOGGER.warning('Live volume change failed: %s', e)

    def poll(self):
        '''Called from the controller's short poll.'''
        with self._lock:
            playing = self._pstate == PLAYING
            if playing:
                self._remember()
                self._set_pos()
            want = self._want
            waiting = self._pstate == NO_OUTPUT
            bt_gone = (self._active_kind == OUT_BT and self._proc is not None
                       and find_bluetooth_device() is None)
        if playing:
            self._save_state()
        if not want:
            return
        if waiting:
            self._start_stream()
        elif bt_gone:
            LOGGER.warning('Bluetooth speaker went away; restarting on the available output')
            self._start_stream()

    def shutdown(self):
        with self._lock:
            self._want = False
            self._remember()
        self._kill_proc()
        self._save_state()

    # ---- commands
    def cmd_play_latest(self, command=None):
        with self._lock:
            cur = dict(self._cur_feed) if self._cur_feed else None
        if not cur:
            self._flash('podcast_info', 'Pick a podcast or a favorite first.')
            return
        self._load_feed_async(cur, action='latest')     # re-read the feed so 'latest' is really the newest

    def cmd_pause(self, command=None):
        with self._lock:
            if self._pstate not in (PLAYING, STARTING):
                return
            self._want = False
            self._kill_proc()
            self._remember()
            self._set_state(PAUSED)
            self._set_pos()
        self._save_state()

    def cmd_resume(self, command=None):
        with self._lock:
            if self._pstate in (PLAYING, STARTING):
                return
            if self._ep is None:
                if self._episodes:
                    self._begin(self._episodes[0])
                else:
                    self._flash('podcast_info', 'Pick a podcast or a favorite first.')
                return
            self._begin(self._ep, start=max(0.0, self._pos - REWIND_ON_RESUME))

    def cmd_play_pause(self, command=None):
        with self._lock:
            active = self._pstate in (PLAYING, STARTING)
        if active:
            self.cmd_pause(command)
        else:
            self.cmd_resume(command)

    def cmd_stop(self, command=None):
        with self._lock:
            self._want = False
            self._kill_proc()
            self._remember()
            self._active_kind = 0
            self._set_state(STOPPED)
            self._set_pos()
        self._save_state()

    def _step(self, delta):
        '''delta -1 = next (newer) episode, +1 = previous (older) episode.'''
        with self._lock:
            if not self._episodes:
                self._flash('podcast_info', 'Pick a podcast or a favorite first.')
                return
            j = 0 if self._ep_idx < 0 else self._ep_idx + delta
            if j < 0:
                self._flash('podcast_info', 'This is already the newest episode.')
                return
            if j >= len(self._episodes):
                self._flash('podcast_info', 'There is no older episode in the list (the newest %d are kept).' % MAX_EPISODES)
                return
            self._begin(self._episodes[j])

    def cmd_next(self, command=None):
        self._step(-1)

    def cmd_prev(self, command=None):
        self._step(1)

    def _seek(self, delta):
        '''Move the position by `delta` seconds (never below 0).

        There is no upper limit: the feed's listed length can be wrong, so it is not used. A
        position past the real end makes ffmpeg play nothing and exit normally, which
        exit_is_end() treats as the end of the episode.
        '''
        with self._lock:
            if self._ep is None:
                self._flash('podcast_info', 'Nothing to skip in: play an episode first.')
                return
            self._pos = float(max(0.0, self._pos + delta))
            self._remember()
            if self._want:
                self._restarts = 0
                self._start_stream()        # carries on from the new position
            else:
                self._set_pos()
        self._save_state()

    def cmd_skip_fwd(self, command=None):
        self._seek(self.skip_seconds)

    def cmd_skip_back(self, command=None):
        self._seek(-self.skip_seconds)

    def cmd_restart(self, command=None):
        with self._lock:
            if self._ep is None:
                self._flash('podcast_info', 'Nothing to restart: play an episode first.')
                return
            self._positions.pop(self._ep['guid'], None)
            self._pos = 0.0
            self._begin(self._ep, start=0)

    def cmd_select_podcast(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            if not 1 <= n <= len(self._results):
                self._flash('podcast_info', 'Choose a podcast from the list (run Search Podcasts first).')
                return
            pod = dict(self._results[n - 1])
        self._load_feed_async(pod)

    def cmd_select_fav(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            if not 1 <= n <= len(self._favs):
                self._flash('podcast_info', 'Choose one of your favorites.')
                return
            pod = dict(self._favs[n - 1])
        self._load_feed_async(pod, action='latest')

    def cmd_select_episode(self, command=None):
        n = _to_int(_cmd_value(command), 0)
        with self._lock:
            if not 1 <= n <= len(self._episodes):
                self._flash('podcast_info', 'Choose an episode from the list (pick a podcast first).')
                return
            self._begin(self._episodes[n - 1])

    def cmd_volume(self, command=None):
        v = _to_int(_cmd_value(command))
        if v is None:
            return
        with self._lock:
            self._volume = max(0, min(100, v))
            self._set('SVOL', self._volume)
        self._save_state()
        self._send_volume()

    def cmd_output(self, command=None):
        m = _to_int(_cmd_value(command))
        if m not in OUT_NAMES:
            return
        with self._lock:
            self._mode = m
            self._set('OUTPUT', m)
            active = self._want and self._ep is not None
        self._save_state()
        if active:
            self._start_stream()

    def cmd_save_fav(self, command=None):
        with self._lock:
            cur = self._cur_feed
            if not cur:
                self._flash('podcast_info', 'Pick a podcast first.')
                return
            if _find_feed(self._favs, cur['feed']) >= 0:
                self._flash('podcast_info', "'%s' is already a favorite." % cur['name'])
                return
            if len(self._favs) >= MAX_FAVORITES:
                self._flash('podcast_info', 'Favorites are full (%d). Remove one first.' % MAX_FAVORITES)
                return
            self._favs.append({'name': cur['name'], 'artist': cur.get('artist', ''), 'feed': cur['feed'],
                               'count': cur.get('count', 0)})
            if self._episodes:      # what is there now is not news
                self._seen[cur['feed']] = merge_seen([], [e['guid'] for e in self._episodes])
        self._save_state()
        self._publish_lists()
        self.update_drivers()

    def cmd_del_fav(self, command=None):
        with self._lock:
            feed = self._cur_feed['feed'] if self._cur_feed else ''
            i = _find_feed(self._favs, feed) if feed else -1
            if i < 0:
                self._flash('podcast_info', 'The selected podcast is not a favorite.')
                return
            del self._favs[i]
            self._seen.pop(feed, None)
            self._clear_pending(feed=feed)
        self._save_state()
        self._publish_lists()
        self.update_drivers()

    def _move_fav(self, delta):
        with self._lock:
            feed = self._cur_feed['feed'] if self._cur_feed else ''
            i = _find_feed(self._favs, feed) if feed else -1
            if i < 0:
                self._flash('podcast_info', 'The selected podcast is not a favorite.')
                return
            j = i + delta
            if not 0 <= j < len(self._favs):
                return
            self._favs[i], self._favs[j] = self._favs[j], self._favs[i]
        self._save_state()
        self._publish_lists()
        self.update_drivers()

    def cmd_fav_up(self, command=None):
        self._move_fav(-1)

    def cmd_fav_down(self, command=None):
        self._move_fav(1)

    def cmd_search(self, command=None):
        self.search_async()

    def cmd_load_feed(self, command=None):
        url = self.feed_url
        if not valid_http_url(url):
            self._flash('podcast_info', 'Put a feed address (starting with http:// or https://) in FEED_URL on the plugin page first.')
            return
        self._load_feed_async({'name': '', 'feed': url, 'adopt': True})

    def cmd_clear_new(self, command=None):
        with self._lock:
            self._pending = []
            self._show_pending()
        self._save_state()

    commands = {
        'PLAYLATEST': cmd_play_latest, 'PLAYPAUSE': cmd_play_pause, 'PAUSEEP': cmd_pause,
        'RESUMEEP': cmd_resume, 'STOPEP': cmd_stop, 'NEXTEP': cmd_next, 'PREVEP': cmd_prev,
        'SKIPFWD': cmd_skip_fwd, 'SKIPBACK': cmd_skip_back, 'RESTARTEP': cmd_restart,
        'SETPOD': cmd_select_podcast, 'SETFAV': cmd_select_fav, 'SETEP': cmd_select_episode,
        'SETVOL': cmd_volume, 'SETOUT': cmd_output, 'SAVEFAV': cmd_save_fav, 'DELFAV': cmd_del_fav,
        'FAVUP': cmd_fav_up, 'FAVDOWN': cmd_fav_down, 'SEARCH': cmd_search,
        'LOADFEED': cmd_load_feed, 'CLRNEW': cmd_clear_new,
    }
