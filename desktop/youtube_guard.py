"""
YouTube restrictions for Browser Guardian.

Why this exists
---------------
The general classifier treats youtube.com as a known "streaming" site and never
looks at individual videos, so YouTube was a complete blind spot. On 2026-11-27
his history showed 182 Shorts against 2 normal videos, with a cluster of
dating-themed Shorts from two channels whose titles looked harmless while the
content was not. Title checks cannot see video frames, so the rules here are
layered:

  1. Block Shorts outright (the infinite feed is how he drifted into it).
  2. Block videos whose real title/hashtags carry dating or mature words.
  3. Block specific channels by @handle or display name.
  4. Enforce YouTube Strict Restricted Mode via browser policy, which uses
     YouTube's own age signals and catches some misleading titles.

Window-title trap
-----------------
YouTube is a single-page app: the browser window title often still shows the
PREVIOUS page when the address bar has already moved on (seen in the wild: a
Short's URL paired with the title "Miss Ella"). So the authoritative title and
channel come from YouTube's public oEmbed endpoint, looked up per video id in a
background thread. The window title is only used as a fast first pass.
"""
import logging
import re
import threading
from urllib.parse import parse_qs, urlparse

import requests

log = logging.getLogger(__name__)

_YT_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com'}
_SHORT_HOST = 'youtu.be'

# ── Built-in rules ────────────────────────────────────────────────────────────
# Kept in code (not only config.json) so later builds can improve the defaults.
# The parent can ADD to them via config keys youtube_extra_blocked_words and
# youtube_extra_blocked_channels.

# Whole words / phrases, matched on word boundaries, case-insensitive.
# Deliberately avoids words with common innocent uses in his viewing
# ("hinge" is a Lego part, "single" is single-player, "hot take" is everyday).
DEFAULT_BLOCKED_WORDS = [
    # dating / romance
    'dating', 'date me', 'would you date', 'swipe right', 'tinder', 'bumble',
    'situationship', 'your crush', 'my crush', 'crush on', 'my type',
    'most attractive', 'flirt', 'flirting', 'kissing', 'first kiss',
    # mature / sexual
    'sexy', 'sex', 'sexual', 'nsfw', 'nude', 'nudes', 'nudity', 'naked',
    'porn', 'onlyfans', 'lingerie', 'bikini', 'twerk', 'twerking',
    'thirst trap', 'seductive', 'stripper', 'strip club', 'booty', 'thicc',
    'cleavage', 'baddie', '18+', 'adults only', 'adult only',
]

# Hashtag PREFIXES: any hashtag starting with these is blocked, which catches
# #datingtalk, #datingadvice, #relationshiptalk, #relationshipadvice, etc.
DEFAULT_BLOCKED_HASHTAG_PREFIXES = [
    'dating', 'relationship', 'flirt', 'sexy', 'crush', 'thirst', 'baddie',
]

# Channels seen serving this content on 2026-11-27. @handles are the reliable
# identifier; display names are a fallback.
DEFAULT_BLOCKED_CHANNELS = [
    '@ellatherightone', '@EllaAndersonOfficial',
]


# ── URL helpers ───────────────────────────────────────────────────────────────
def _parsed(url):
    try:
        return urlparse(url)
    except Exception:
        return None


def is_youtube(url):
    p = _parsed(url)
    if not p:
        return False
    host = (p.netloc or '').lower().split(':')[0]
    return host in _YT_HOSTS or host == _SHORT_HOST


def is_short(url):
    """A Shorts player URL. A channel's /@x/shorts LISTING page is not a Short."""
    p = _parsed(url)
    if not p or not is_youtube(url):
        return False
    return (p.path or '').lower().startswith('/shorts/')


def video_id(url):
    p = _parsed(url)
    if not p or not is_youtube(url):
        return None
    host = (p.netloc or '').lower()
    path = p.path or ''
    if host.endswith(_SHORT_HOST):
        vid = path.strip('/').split('/')[0]
        return vid or None
    if path == '/watch':
        return (parse_qs(p.query).get('v') or [None])[0]
    m = re.match(r'^/(?:shorts|live|embed)/([\w-]{6,})', path)
    return m.group(1) if m else None


def channel_handle_from_url(url):
    """'@handle' (lower-case) if this is a channel page, else None."""
    p = _parsed(url)
    if not p or not is_youtube(url):
        return None
    m = re.match(r'^/(@[\w.\-]+)', p.path or '')
    return m.group(1).lower() if m else None


def _handle_from_author_url(author_url):
    m = re.search(r'/(@[\w.\-]+)', author_url or '')
    return m.group(1).lower() if m else None


# ── Rule matching ─────────────────────────────────────────────────────────────
def _word_patterns(words):
    pats = []
    for w in words:
        w = (w or '').strip().lower()
        if not w:
            continue
        # Custom boundaries so things like '18+' still match, and '#datingtalk'
        # is handled separately by the hashtag-prefix rule.
        pats.append((w, re.compile(r'(?<![a-z0-9])' + re.escape(w) + r'(?![a-z0-9])')))
    return pats


def title_hit(title, words=None, hashtag_prefixes=None):
    """Return the matched word/hashtag if the title is restricted, else None."""
    if not title:
        return None
    text = title.lower()
    for tag in re.findall(r'#([a-z0-9_]+)', text):
        for pre in (hashtag_prefixes or DEFAULT_BLOCKED_HASHTAG_PREFIXES):
            if tag.startswith(pre.lower()):
                return '#' + tag
    # Hashtags are handled above; strip them so a word rule can't double-fire
    # on fragments of a hashtag.
    plain = re.sub(r'#[a-z0-9_]+', ' ', text)
    for w, pat in _word_patterns(words if words is not None else DEFAULT_BLOCKED_WORDS):
        if pat.search(plain):
            return w
    return None


def _norm_name(s):
    return re.sub(r'\s+', ' ', (s or '').strip()).casefold()


def channel_hit(handle=None, display_name=None, blocked=None):
    """Return the blocked entry that matches this channel, else None."""
    entries = blocked if blocked is not None else DEFAULT_BLOCKED_CHANNELS
    h = (handle or '').lower()
    n = _norm_name(display_name)
    for e in entries:
        e = (e or '').strip()
        if not e:
            continue
        if e.startswith('@'):
            if h and h == e.lower():
                return e
        elif n and n == _norm_name(e):
            return e
    return None


def effective_rules(cfg):
    """Built-in defaults plus anything the parent added in config.json."""
    cfg = cfg or {}
    words = DEFAULT_BLOCKED_WORDS + list(cfg.get('youtube_extra_blocked_words') or [])
    chans = DEFAULT_BLOCKED_CHANNELS + list(cfg.get('youtube_extra_blocked_channels') or [])
    return {
        'block_shorts':     bool(cfg.get('youtube_block_shorts', True)),
        'restricted_mode':  bool(cfg.get('youtube_restricted_mode', True)),
        'words':            words,
        'hashtag_prefixes': DEFAULT_BLOCKED_HASHTAG_PREFIXES,
        'channels':         chans,
    }


# ── Fast check: URL + window title only, no network ──────────────────────────
def quick_check(url, window_title, cfg):
    """Return (kind, reason) to block, or None. kind is 'shorts', 'channel' or
    'title'. Shorts is a policy block, not an adult judgement, so callers should
    not report it as adult content."""
    if not is_youtube(url):
        return None
    r = effective_rules(cfg)
    if r['block_shorts'] and is_short(url):
        return ('shorts', 'YouTube Shorts are blocked')
    handle = channel_handle_from_url(url)
    if handle:
        name = re.sub(r'\s*-\s*YouTube$', '', window_title or '')
        hit = channel_hit(handle, name, r['channels'])
        if hit:
            return ('channel', f'YouTube channel blocked ({hit})')
    # Only judge the window title on an actual video page. On other pages the
    # title belongs to whatever the SPA showed last and is unreliable.
    if video_id(url):
        hit = title_hit(window_title, r['words'], r['hashtag_prefixes'])
        if hit:
            return ('title', f"YouTube title has restricted word '{hit}'")
    return None


# ── Authoritative check: oEmbed lookup (background thread) ────────────────────
_meta_cache = {}
_meta_lock = threading.Lock()


def fetch_meta(url, timeout=5):
    """{'title','author_name','handle'} for a video URL via YouTube oEmbed, or
    None. Cached per video id; no API key needed."""
    vid = video_id(url)
    if not vid:
        return None
    with _meta_lock:
        if vid in _meta_cache:
            return _meta_cache[vid]
    meta = None
    try:
        resp = requests.get(
            'https://www.youtube.com/oembed',
            params={'url': f'https://www.youtube.com/watch?v={vid}', 'format': 'json'},
            timeout=timeout,
        )
        if resp.status_code == 200:
            j = resp.json()
            meta = {
                'title':       j.get('title') or '',
                'author_name': j.get('author_name') or '',
                'handle':      _handle_from_author_url(j.get('author_url')),
            }
    except Exception as e:
        log.debug('[youtube_guard] oembed failed for %s: %s', vid, e)
    with _meta_lock:
        _meta_cache[vid] = meta
        if len(_meta_cache) > 2000:          # bound memory on a long uptime
            _meta_cache.pop(next(iter(_meta_cache)))
    return meta


def deep_check(url, cfg, meta=None):
    """Return (kind, reason) using the video's REAL title and channel, or None."""
    if not video_id(url):
        return None
    meta = meta if meta is not None else fetch_meta(url)
    if not meta:
        return None
    r = effective_rules(cfg)
    hit = channel_hit(meta.get('handle'), meta.get('author_name'), r['channels'])
    if hit:
        return ('channel', f"YouTube channel blocked ({hit})")
    hit = title_hit(meta.get('title'), r['words'], r['hashtag_prefixes'])
    if hit:
        return ('title', f"YouTube title has restricted word '{hit}'")
    return None


# ── Browser policies: Strict Restricted Mode + Shorts URL block ──────────────
_POLICY_ROOTS = {
    'Chrome': r'Software\Policies\Google\Chrome',
    'Edge':   r'Software\Policies\Microsoft\Edge',
}
_SHORTS_PATTERN = 'youtube.com/shorts'


def _set_list_policy(winreg, root, entry, present):
    """Add or remove one entry in a Chromium list policy (URLBlocklist).

    Chromium reads list policies as values named 1, 2, 3 ... and stops at the
    first gap, so the list is rewritten contiguously and other entries kept.
    """
    path = root + r'\URLBlocklist'
    key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0,
                             winreg.KEY_READ | winreg.KEY_SET_VALUE)
    try:
        values = []
        i = 0
        while True:
            try:
                _name, val, _typ = winreg.EnumValue(key, i)
                values.append(val)
                i += 1
            except OSError:
                break
        kept = [v for v in values if v != entry]
        want = kept + ([entry] if present else [])
        if want == values:
            return False
        for j in range(len(values)):
            try:
                winreg.DeleteValue(key, str(j + 1))
            except OSError:
                pass
        # Also clear any oddly named leftovers so numbering stays contiguous.
        i = 0
        while True:
            try:
                name, _v, _t = winreg.EnumValue(key, i)
                winreg.DeleteValue(key, name)
            except OSError:
                break
        for j, v in enumerate(want):
            winreg.SetValueEx(key, str(j + 1), 0, winreg.REG_SZ, v)
        return True
    finally:
        winreg.CloseKey(key)


def apply_browser_policies(cfg):
    """Enforce Strict Restricted Mode and the Shorts URL block for Chrome and
    Edge in THIS user's hive. Returns a short summary for the log."""
    import winreg
    r = effective_rules(cfg)
    done = []
    for browser, root in _POLICY_ROOTS.items():
        try:
            key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, root, 0, winreg.KEY_SET_VALUE)
            if r['restricted_mode']:
                # 2 = Strict Restricted Mode (1 = Moderate)
                winreg.SetValueEx(key, 'ForceYouTubeRestrict', 0, winreg.REG_DWORD, 2)
            winreg.CloseKey(key)
            _set_list_policy(winreg, root, _SHORTS_PATTERN, r['block_shorts'])
            done.append(browser)
        except PermissionError:
            log.warning('[youtube_guard] no permission to set %s policies', browser)
        except Exception as e:
            log.warning('[youtube_guard] %s policy error: %s', browser, e)
    return done
