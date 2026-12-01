#!/usr/bin/env python3
"""
Apple Music Playlist Telegram Scanner
Scans an Apple Music playlist (like CTRL+ALT+DROP) and sends a notification
to a Telegram channel when 10+ songs are added.
"""

import os
import sys
import json
import time
import re
import html as html_lib
import base64
import socket
import argparse
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime

# Ensure utf-8 output on Windows terminals
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


class _RotatingLogStream:
    """Mirror stdout/stderr to a size-capped log file (essential under pythonw.exe)."""

    def __init__(self, log_path, orig_stream=None, max_bytes=512 * 1024):
        self.log_path = log_path
        self.orig_stream = orig_stream
        self.max_bytes = max_bytes

    def write(self, data):
        if self.orig_stream is not None:
            try:
                self.orig_stream.write(data)
            except Exception:
                pass
        if data:
            try:
                if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > self.max_bytes:
                    old_path = self.log_path + ".old"
                    if os.path.exists(old_path):
                        os.remove(old_path)
                    os.replace(self.log_path, old_path)
                with open(self.log_path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(data)
            except Exception:
                pass
        return len(data) if data else 0

    def flush(self):
        if self.orig_stream is not None:
            try:
                self.orig_stream.flush()
            except Exception:
                pass


def load_env_file(filepath=".env"):
    """Simple zero-dependency .env file loader."""
    if not os.path.exists(filepath):
        return {}
    env_vars = {}
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip("'\"")
                env_vars[key] = val
    return env_vars


def get_config():
    """Load configuration from environment or .env file."""
    # Look for .env in current directory or script directory
    script_dir = os.path.dirname(os.path.abspath(__file__))
    env_path = os.path.join(script_dir, ".env")
    if not os.path.exists(env_path):
        env_path = ".env"

    file_env = load_env_file(env_path)

    def env(key, default=""):
        return os.environ.get(key, file_env.get(key, default))

    return {
        "PLAYLIST_URL": env("PLAYLIST_URL", ""),
        "TELEGRAM_BOT_TOKEN": env("TELEGRAM_BOT_TOKEN", ""),
        "TELEGRAM_CHAT_ID": env("TELEGRAM_CHAT_ID", ""),
        "GETSONGBPM_API_KEY": env("GETSONGBPM_API_KEY", ""),
        "THRESHOLD": int(env("THRESHOLD", "1")),
        "SCAN_INTERVAL_MINUTES": int(env("SCAN_INTERVAL_MINUTES", "30")),

        "STATE_FILE": env("STATE_FILE", os.path.join(script_dir, "state.json")),
    }



def fetch_playlist_html(url):
    """Fetch the Apple Music playlist web page."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP Error {e.code}: {e.reason} when accessing {url}")
    except Exception as e:
        raise RuntimeError(f"Failed to fetch playlist: {e}")


_CACHED_APPLE_TOKEN = None


def _is_jwt_valid(token, leeway_sec=300):
    """Verify a JWT Bearer token is structurally valid and not expired."""
    if not token or token.count(".") != 2:
        return False
    try:
        payload_b64 = token.split(".")[1]
        padding = "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))
        exp = payload.get("exp")
        if exp is not None and (time.time() + leeway_sec) >= float(exp):
            return False
        return True
    except Exception:
        return False


def get_apple_token(html=None, force_refresh=False):
    """Extract a valid, unexpired Apple Music web Bearer token from Apple Music JS bundles."""
    global _CACHED_APPLE_TOKEN
    if not force_refresh and _CACHED_APPLE_TOKEN and _is_jwt_valid(_CACHED_APPLE_TOKEN):
        return _CACHED_APPLE_TOKEN

    _CACHED_APPLE_TOKEN = None
    if html:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        # Prioritize index*.js bundles, then fall back to any other JS script tags on the page
        priority_paths = re.findall(r'src=["\']([^"\']*index[^"\']*\.js)["\']', html)
        all_paths = re.findall(r'<script[^>]+src=["\']([^"\']+\.js)["\']', html)
        candidate_paths = []
        seen_paths = set()
        for p in priority_paths + all_paths:
            if p not in seen_paths:
                seen_paths.add(p)
                candidate_paths.append(p)

        for js_path in candidate_paths[:12]:
            js_url = "https://music.apple.com" + js_path if not js_path.startswith("http") else js_path
            try:
                req = urllib.request.Request(js_url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    content = resp.read().decode("utf-8", errors="ignore")
                    tokens = re.findall(r'eyJ0[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+', content)
                    for t in tokens:
                        if len(t) > 150 and _is_jwt_valid(t):
                            _CACHED_APPLE_TOKEN = t
                            return _CACHED_APPLE_TOKEN
            except Exception:
                continue

    raise RuntimeError("Could not extract a valid Apple Music web API token from playlist page.")


def fetch_paginated_tracks(initial_next_url, playlist_id, html=None, playlist_url=None):
    """
    Fetch paginated tracks beyond the 300 track HTML cap using Apple Music's Web API.
    Raises RuntimeError if pagination fails so partial track lists are never treated as complete.
    """
    global _CACHED_APPLE_TOKEN
    tracks = []
    token = get_apple_token(html)
    next_url = initial_next_url
    seen_next_urls = set()
    max_pages = 50

    while next_url:
        if next_url in seen_next_urls or len(seen_next_urls) >= max_pages:
            break
        seen_next_urls.add(next_url)

        full_url = "https://amp-api.music.apple.com" + next_url if not next_url.startswith("http") else next_url
        headers = {
            "Authorization": f"Bearer {token}",
            "Origin": "https://music.apple.com",
            "Referer": "https://music.apple.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        res = None
        try:
            req = urllib.request.Request(full_url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                # Token expired or rejected; refresh from fresh HTML if available and retry once
                _CACHED_APPLE_TOKEN = None
                fresh_html = html
                if playlist_url:
                    try:
                        fresh_html = fetch_playlist_html(playlist_url)
                    except Exception:
                        pass
                token = get_apple_token(fresh_html, force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                try:
                    req = urllib.request.Request(full_url, headers=headers)
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                except Exception as retry_err:
                    raise RuntimeError(f"Pagination retry failed after 401: {retry_err}") from retry_err
            else:
                raise RuntimeError(f"Pagination HTTP error {e.code}: {e.reason}") from e
        except Exception as e:
            raise RuntimeError(f"Pagination fetch error: {e}") from e

        if not isinstance(res, dict):
            raise RuntimeError("Unexpected non-JSON response during playlist pagination.")

        data = res.get("data", [])
        for item in data:
            item_id = str(item.get("id", ""))
            attrs = item.get("attributes", {})
            title = attrs.get("name") or "Unknown Title"
            artist = attrs.get("artistName") or "Unknown Artist"
            song_url = attrs.get("url") or (f"https://music.apple.com/song/{item_id}" if item_id else "")
            unique_key = f"track-lockup - {playlist_id} - {item_id}" if playlist_id and item_id else item_id
            tracks.append({
                "id": unique_key,
                "title": title,
                "artist": artist,
                "url": song_url,
            })
        next_url = res.get("next")

    return tracks


def parse_playlist(html, default_url=""):
    """
    Extract playlist metadata and tracklist from Apple Music HTML.
    Returns:
        dict: {
            "name": str,
            "song_count": int,
            "tracks": list of dicts [{"id", "title", "artist"}],
            "url": str
        }
    """
    # 1. Playlist Name
    title_match = re.search(r'<meta\s+property=["\']og:title["\']\s+content=["\'](.*?)["\']', html)
    name = html_lib.unescape(title_match.group(1)) if title_match else "Apple Music Playlist"
    # Clean standard suffixes like " by ... on Apple Music"
    if " by " in name and " on Apple Music" in name:
        name = name.split(" by ")[0]
    elif " on Apple Music" in name:
        name = name.replace(" on Apple Music", "")

    # 2. Canonical or OG URL
    url_match = re.search(r'<meta\s+property=["\']og:url["\']\s+content=["\'](.*?)["\']', html)
    playlist_url = url_match.group(1) if url_match else default_url

    # 3. Song Count from meta tags
    song_count = None
    count_meta = re.search(r'<meta\s+property=["\']music:song_count["\']\s+content=["\'](\d+)["\']', html)
    if count_meta:
        song_count = int(count_meta.group(1))

    if song_count is None:
        # Fallback to description: "Playlist · 42 Songs" or "... 42 Songs."
        desc_match = re.search(r'<meta\s+(?:property=["\']og:description["\']|name=["\']description["\'])\s+content=["\'][^"\']*?(\d+)\s+Songs?', html)
        if desc_match:
            song_count = int(desc_match.group(1))

    # 4. Extract individual tracks and song URLs
    tracks = []
    seen_ids = set()

    # Pre-parse meta songs for fallback URLs
    meta_songs = re.findall(r'<meta\s+property=["\']music:song["\']\s+content=["\'](.*?)["\']', html)
    meta_url_map = {}
    for ms in meta_songs:
        tid = ms.rstrip("/").split("/")[-1]
        meta_url_map[tid] = ms

    script_match = re.search(
        r'<script\s+type=["\']application/json["\']\s+id=["\']serialized-server-data["\']>(.*?)</script>',
        html,
        re.DOTALL,
    )
    next_intent = None
    if script_match:
        try:
            raw_data = json.loads(script_match.group(1))
            data_arr = raw_data.get("data", [])
            for entry in data_arr:
                inner_data = entry.get("data", {})
                if not next_intent:
                    if "nextIntent" in inner_data:
                        next_intent = inner_data["nextIntent"]
                for section in inner_data.get("sections", []):
                    if not next_intent and "nextIntent" in section:
                        next_intent = section["nextIntent"]
                    if section.get("itemKind") == "trackLockup":
                        for item in section.get("items", []):
                            cd = item.get("contentDescriptor", {})
                            identifiers = cd.get("identifiers", {})
                            adam_id = str(identifiers.get("storeAdamID", ""))
                            track_id = item.get("id") or adam_id
                            title = item.get("title") or "Unknown Title"
                            artist = item.get("artistName") or "Unknown Artist"

                            # Direct song URL
                            song_url = cd.get("url") or meta_url_map.get(adam_id) or ""
                            if not song_url and adam_id:
                                song_url = f"https://music.apple.com/song/{adam_id}"

                            # Create a unique key
                            unique_key = track_id if track_id else f"{title} - {artist}"
                            if unique_key not in seen_ids:
                                seen_ids.add(unique_key)
                                tracks.append({
                                    "id": unique_key,
                                    "title": title,
                                    "artist": artist,
                                    "url": song_url,
                                })
        except Exception as e:
            print(f"Warning: Failed to parse serialized-server-data JSON: {e}")

    # Follow pagination beyond the 300 track HTML cap if nextIntent is present
    if next_intent and next_intent.get("url"):
        next_url = next_intent.get("url")
        playlist_id = next_intent.get("id") or ""
        paginated_tracks = fetch_paginated_tracks(
            next_url,
            playlist_id,
            html=html,
            playlist_url=playlist_url or default_url,
        )
        for pt in paginated_tracks:
            if pt["id"] not in seen_ids:
                seen_ids.add(pt["id"])
                tracks.append(pt)

    # 5. Fallback for tracks using <meta property="music:song">
    if not tracks:
        for link in meta_songs:
            track_id = link.rstrip("/").split("/")[-1]
            if track_id not in seen_ids:
                seen_ids.add(track_id)
                tracks.append({
                    "id": track_id,
                    "title": f"Song {track_id}",
                    "artist": "",
                    "url": link,
                })

    if not tracks and (song_count is None or song_count > 0):
        raise RuntimeError("Failed to extract tracks from Apple Music playlist HTML.")

    # Update song_count: Apple's meta tag caps at 300, so tracks count is authoritative if higher
    if song_count is None or len(tracks) > song_count:
        song_count = len(tracks)

    return {
        "name": name.strip(),
        "song_count": max(song_count, len(tracks)),
        "tracks": tracks,
        "url": playlist_url,
    }


def send_telegram_message(token, chat_id, message_html, disable_preview=False):
    """Send an HTML-formatted message via the Telegram Bot API."""
    if not token or not chat_id:
        raise ValueError("Telegram Bot Token and Chat ID must be configured.")

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res_body = resp.read().decode("utf-8")
            return json.loads(res_body)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"Telegram HTTP {e.code}: {err_body or e.reason}") from e


def get_telegram_updates(token):
    """Retrieve recent updates to inspect chat IDs for easy setup."""
    if not token:
        raise ValueError("Telegram Bot Token is required.")
    endpoint = f"https://api.telegram.org/bot{token}/getUpdates"
    req = urllib.request.Request(endpoint, headers={"User-Agent": "Scanner"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_telegram_updates_long_poll(token, offset=None, timeout=20):
    """Fetch updates using Telegram long-polling."""
    if not token:
        raise ValueError("Telegram Bot Token is required.")
    endpoint = f"https://api.telegram.org/bot{token}/getUpdates?timeout={timeout}"
    if offset is not None:
        endpoint += f"&offset={offset}"
    req = urllib.request.Request(endpoint, headers={"User-Agent": "Scanner"})
    with urllib.request.urlopen(req, timeout=timeout + 15) as resp:
        return json.loads(resp.read().decode("utf-8"))


# Camelot Wheel Mapping for DJ Mixing
CAMELOT_MAP = {
    # Minors (A)
    "abm": "1A", "g#m": "1A", "g# minor": "1A", "ab minor": "1A",
    "ebm": "2A", "d#m": "2A", "d# minor": "2A", "eb minor": "2A",
    "bbm": "3A", "a#m": "3A", "a# minor": "3A", "bb minor": "3A",
    "fm": "4A", "f minor": "4A",
    "cm": "5A", "c minor": "5A",
    "gm": "6A", "g minor": "6A",
    "dm": "7A", "d minor": "7A",
    "am": "8A", "a minor": "8A",
    "em": "9A", "e minor": "9A",
    "bm": "10A", "b minor": "10A",
    "f#m": "11A", "gbm": "11A", "f# minor": "11A", "gb minor": "11A",
    "c#m": "12A", "dbm": "12A", "c# minor": "12A", "db minor": "12A",
    # Majors (B)
    "b": "1B", "b major": "1B", "b maj": "1B",
    "f#": "2B", "gb": "2B", "f# major": "2B", "gb major": "2B",
    "c#": "3B", "db": "3B", "c# major": "3B", "db major": "3B",
    "g#": "4B", "ab": "4B", "g# major": "4B", "ab major": "4B",
    "d#": "5B", "eb": "5B", "d# major": "5B", "eb major": "5B",
    "a#": "6B", "bb": "6B", "a# major": "6B", "bb major": "6B",
    "f": "7B", "f major": "7B", "f maj": "7B",
    "c": "8B", "c major": "8B", "c maj": "8B",
    "g": "9B", "g major": "9B", "g maj": "9B",
    "d": "10B", "d major": "10B", "d maj": "10B",
    "a": "11B", "a major": "11B", "a maj": "11B",
    "e": "12B", "e major": "12B", "e maj": "12B",
}


def to_camelot(key_str):
    """Convert musical key string to Camelot Wheel notation."""
    if not key_str:
        return ""
    k = key_str.strip().lower()
    if re.match(r'^\d{1,2}[ab]$', k, re.I):
        return key_str.upper()
    return CAMELOT_MAP.get(k, "")


def clean_search_term(term):
    """Clean track title or artist for lookup by stripping feat, remix, etc."""
    if not term:
        return ""
    cleaned = re.sub(r'[\(\[\{](?:feat|ft|with|remix|edit|mix)[^\)\]\}]*[\)\]\}]', '', term, flags=re.I)
    cleaned = re.sub(r'[,&/].*$', '', cleaned)
    cleaned = re.sub(r'[^\w\s-]', '', cleaned).strip()
    return cleaned


def fetch_bpm_and_key(title, artist, api_key=None):
    """Query GetSongBPM API to retrieve BPM and Musical Key with Camelot notation."""
    if not api_key:
        return None

    clean_title = clean_search_term(title)
    clean_artist = clean_search_term(artist)
    if not clean_title:
        clean_title = title

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    # Attempt 1: type=both with song:X artist:Y
    query_both = f"song:{clean_title} artist:{clean_artist}".strip()
    url_both = f"https://api.getsong.co/search/?api_key={api_key}&type=both&lookup={urllib.parse.quote(query_both)}"

    result_entry = None
    try:
        req = urllib.request.Request(url_both, headers=headers)
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            results = data.get("search", [])
            if isinstance(results, list) and results:
                result_entry = results[0]
    except Exception:
        pass

    # Attempt 2: fallback to type=song with clean_title
    if not result_entry:
        url_song = f"https://api.getsong.co/search/?api_key={api_key}&type=song&lookup={urllib.parse.quote(clean_title)}"
        try:
            req = urllib.request.Request(url_song, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                results = data.get("search", [])
                if isinstance(results, list) and results:
                    # Match by artist name if possible
                    for r in results:
                        r_artist = r.get("artist", {}).get("name", "").lower()
                        if clean_artist.lower() in r_artist or r_artist in clean_artist.lower():
                            result_entry = r
                            break
                    if not result_entry:
                        result_entry = results[0]
        except Exception:
            pass

    if result_entry and isinstance(result_entry, dict):
        tempo = result_entry.get("tempo") or result_entry.get("bpm")
        key_raw = result_entry.get("key_of") or result_entry.get("key")
        if tempo or key_raw:
            try:
                bpm_val = int(round(float(tempo)))
            except (ValueError, TypeError):
                bpm_val = tempo

            # Normalize musical sharps and flats
            if key_raw:
                key_raw = key_raw.replace("\u266f", "#").replace("\u266d", "b")

            camelot = to_camelot(key_raw) if key_raw else ""
            key_display = key_raw or ""
            if camelot and key_display:
                key_annot = f"{camelot} ({key_display})"
            elif camelot:
                key_annot = camelot
            else:
                key_annot = key_display

            annotation_parts = []
            if bpm_val:
                annotation_parts.append(f"{bpm_val} BPM")
            if key_annot:
                annotation_parts.append(key_annot)

            return {
                "bpm": bpm_val,
                "key": key_display,
                "camelot": camelot,
                "annotation": " • ".join(annotation_parts),
            }

    return None



def load_state(filepath):

    """Load persistent scanner state."""
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not read state file ({e}). Starting fresh.")
    return None


def save_state(filepath, state):
    """Save scanner state safely to disk."""
    dir_name = os.path.dirname(filepath)
    if dir_name and not os.path.exists(dir_name):
        os.makedirs(dir_name, exist_ok=True)
    tmp_path = filepath + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    # Atomic replace
    if os.path.exists(filepath):
        os.replace(tmp_path, filepath)
    else:
        os.rename(tmp_path, filepath)


def build_alert_message(playlist_name, playlist_url, added_count, total_count, new_tracks=None):
    """Construct a clean, HTML-safe Telegram notification within Telegram's 4096-char limit."""
    now_str = datetime.now().strftime("%b %d, %Y - %I:%M %p")
    safe_playlist_name = html_lib.escape(playlist_name or "Apple Music Playlist", quote=True)
    safe_playlist_url = html_lib.escape(playlist_url or "", quote=True)

    header_alert = (
        "🔥 <b>New track added!</b>"
        if added_count == 1
        else f"🔥 <b>+{added_count} new songs added!</b>"
    )
    header_lines = [
        f"🎧 <b>{safe_playlist_name} Update!</b> 🎧",
        f"<i>{now_str}</i>\n",
        header_alert,
        f"📊 <b>Total tracks:</b> {total_count} songs\n",
    ]
    footer_line = f'📁 <b>Full Playlist:</b>\n<a href="{safe_playlist_url}">{safe_playlist_url}</a>'

    body_lines = []
    if new_tracks and len(new_tracks) > 0:
        body_lines.append("<b>🎵 Newly Added Tracks:</b>")
        max_total_chars = 3900
        reserved = len("\n".join(header_lines)) + len(footer_line) + 120
        used = len(body_lines[0])
        shown = 0

        for t in new_tracks[:20]:
            title = html_lib.escape(t.get("title") or "Unknown", quote=True)
            artist = html_lib.escape(t.get("artist") or "", quote=True)
            song_url = html_lib.escape(t.get("url") or "", quote=True)
            bpm_info = t.get("bpm_info")
            artist_part = f" — {artist}" if artist else ""
            if song_url:
                entry_lines = [f'• <a href="{song_url}"><b>{title}</b></a>{artist_part}']
            else:
                entry_lines = [f"• <b>{title}</b>{artist_part}"]

            if bpm_info and bpm_info.get("annotation"):
                safe_annot = html_lib.escape(str(bpm_info["annotation"]), quote=True)
                entry_lines.append(f"  ⚡ <i>{safe_annot}</i>")

            entry_text = "\n".join(entry_lines)
            if reserved + used + len(entry_text) + 1 > max_total_chars:
                break
            body_lines.extend(entry_lines)
            used += len(entry_text) + 1
            shown += 1

        remaining = len(new_tracks) - shown
        if remaining > 0:
            body_lines.append(f"<i>...and {remaining} more track{'s' if remaining != 1 else ''}</i>")
        body_lines.append("")

    return "\n".join(header_lines + body_lines + [footer_line])


def run_scan(config, dry_run=False, force_alert=False, init_only=False):
    """
    Execute a single scan cycle.
    Returns:
        dict: summary of scan results
    """
    url = config.get("PLAYLIST_URL")
    if not url:
        raise ValueError("PLAYLIST_URL is not set. Please add it to your .env file.")

    threshold = config.get("THRESHOLD", 1)

    state_file = config.get("STATE_FILE", "state.json")
    bot_token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Scanning playlist...")
    html = fetch_playlist_html(url)
    data = parse_playlist(html, default_url=url)

    playlist_name = data["name"]
    current_count = data["song_count"]
    tracks = data["tracks"]

    print(f"Playlist: '{playlist_name}'")
    print(f"Current song count: {current_count} (parsed {len(tracks)} track details)")

    state = load_state(state_file)

    if state is None or init_only:
        # First-time initialization
        new_state = {
            "playlist_name": playlist_name,
            "playlist_url": url,
            "last_notified_count": current_count,
            "last_notified_time": datetime.now().isoformat(),
            "known_track_ids": sorted({t["id"] for t in tracks}),
            "last_seen_count": current_count,
            "last_scan_time": datetime.now().isoformat(),
        }
        if not dry_run:
            save_state(state_file, new_state)
        print(f"✅ Baseline established with {current_count} songs.")
        print(f"Next alert will trigger when {threshold}+ new songs are added (at {current_count + threshold} songs).")
        return {
            "action": "initialized",
            "current_count": current_count,
            "threshold": threshold,
        }

    last_count = state.get("last_notified_count", current_count)
    known_ids = set(state.get("known_track_ids", []))

    # Calculate newly added tracks
    new_tracks = [t for t in tracks if t["id"] not in known_ids]
    new_by_ids = len(new_tracks)
    new_by_count = max(0, current_count - last_count)
    added_count = max(new_by_ids, new_by_count)

    print(f"Last notified count: {last_count}")
    print(f"New songs accumulated: {added_count} / {threshold} needed")

    # Update latest scan metadata in state
    state["last_seen_count"] = current_count
    state["last_scan_time"] = datetime.now().isoformat()
    state["playlist_name"] = playlist_name

    should_alert = (added_count >= threshold) or force_alert

    if should_alert:
        print(f"🚀 Trigger condition met! (+{added_count} songs >= threshold {threshold})")

        # Optional BPM / Key annotation lookup
        bpm_api_key = config.get("GETSONGBPM_API_KEY")
        if bpm_api_key and new_tracks:
            print("🎧 Looking up BPM and Key for new tracks...")
            for t in new_tracks[:15]:
                info = fetch_bpm_and_key(t.get("title", ""), t.get("artist", ""), bpm_api_key)
                if info:
                    t["bpm_info"] = info
                    print(f"  ⚡ {t.get('title')} -> {info.get('annotation')}")

        msg = build_alert_message(
            playlist_name=playlist_name,
            playlist_url=url,
            added_count=added_count,
            total_count=current_count,
            new_tracks=new_tracks if new_tracks else None,
        )


        if dry_run:
            print("\n--- [DRY RUN] Telegram Message Preview ---")
            print(msg)
            print("------------------------------------------\n")
        else:
            if not bot_token or not chat_id:
                raise RuntimeError("Cannot send Telegram notification: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing.")

            print("Sending notification to Telegram channel...")
            resp = send_telegram_message(bot_token, chat_id, msg)
            if not resp.get("ok"):
                raise RuntimeError(f"Telegram API Error: {resp}")

            print("✅ Notification successfully sent to Telegram!")

            # Advance baseline only after Telegram delivery succeeds
            state["last_notified_count"] = current_count
            state["last_notified_time"] = datetime.now().isoformat()
            current_ids = set(state.get("known_track_ids", []))
            for t in tracks:
                current_ids.add(t["id"])
            state["known_track_ids"] = sorted(current_ids)
            save_state(state_file, state)

        return {
            "action": "alerted",
            "added_count": added_count,
            "total_count": current_count,
        }
    else:
        # Still below threshold: preserve known_track_ids so pending tracks aren't lost before alerting
        needed = threshold - added_count
        print(f"⏳ Waiting for {needed} more song{'s' if needed != 1 else ''} to trigger notification.")
        state["known_track_ids"] = sorted(set(state.get("known_track_ids", [])))
        if not dry_run:
            save_state(state_file, state)

        return {
            "action": "pending",
            "added_count": added_count,
            "needed": needed,
            "total_count": current_count,
        }


def acquire_single_instance_lock(port=48921):
    """Ensure only one instance of the listener runs at a time on this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except (socket.error, OSError):
        return None


def run_listener_loop(config):
    """
    Run interactive bot listener that:
    1. Responds immediately when you post 'scan' or '/scan' in Telegram.
    2. Runs automatic periodic scans every SCAN_INTERVAL_MINUTES.
    """
    lock_sock = acquire_single_instance_lock()
    if not lock_sock:
        print("⚠️ Another instance of AppleBOT listener is already running on this PC.")
        print("Exiting duplicate process to avoid polling conflicts.")
        return

    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scanner.log")
    sys.stdout = _RotatingLogStream(log_path, sys.stdout)
    sys.stderr = _RotatingLogStream(log_path, sys.stderr)

    token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = str(config.get("TELEGRAM_CHAT_ID", ""))
    interval_sec = config.get("SCAN_INTERVAL_MINUTES", 30) * 60
    state_file = config.get("STATE_FILE", "state.json")

    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN is required to run the listener.")

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🎧 AppleBOT Interactive Listener Starting...")
    print(f"• Listening for 'scan' command in channel/chat: {chat_id}")
    print(f"• Automatic periodic scans every {config.get('SCAN_INTERVAL_MINUTES', 30)} minutes.")
    print("Press Ctrl+C to stop.\n")

    offset = None
    try:
        init_res = get_telegram_updates(token)
        results = init_res.get("result", [])
        if results:
            # Only advance offset past old messages (> 3 minutes ago)
            # so recent user commands sent right before start are immediately handled!
            now_ts = time.time()
            old_results = [
                r for r in results
                if (r.get("message") or r.get("channel_post") or {}).get("date", 0) < (now_ts - 180)
            ]
            if old_results:
                offset = old_results[-1]["update_id"] + 1
            else:
                offset = results[0]["update_id"]
    except Exception as e:
        print(f"Notice during init check: {e}")

    last_periodic_scan = time.time()

    while True:
        try:
            # Check periodic scan
            now = time.time()
            if now - last_periodic_scan >= interval_sec:
                print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Running scheduled scan...")
                try:
                    run_scan(config)
                except Exception as ex:
                    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Scheduled scan error: {ex}")
                last_periodic_scan = now

            # Poll for new Telegram messages (10 seconds timeout)
            updates_data = get_telegram_updates_long_poll(token, offset=offset, timeout=10)
            updates = updates_data.get("result", [])

            for u in updates:
                offset = u["update_id"] + 1
                msg_obj = u.get("channel_post") or u.get("message")
                if not msg_obj:
                    continue

                raw_text = (msg_obj.get("text") or "").strip()
                cmd = raw_text.split()[0].lower() if raw_text else ""
                if cmd.startswith("/") and "@" in cmd:
                    cmd = cmd.split("@", 1)[0]
                target_chat = str(msg_obj.get("chat", {}).get("id"))

                if cmd in ["scan", "/scan", "!scan", "check", "/check"]:
                    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Received '{cmd}' command from chat {target_chat}!")
                    try:
                        send_telegram_message(
                            token,
                            target_chat,
                            "🔍 <i>Scanning playlist now...</i>",
                        )
                        res = run_scan(config)
                        if res.get("action") == "pending":
                            send_telegram_message(
                                token,
                                target_chat,
                                f"✅ <b>Scan complete!</b> No new songs added since last drop.\n"
                                f"📊 Total tracks: <b>{res.get('total_count')}</b> songs\n"
                                f"⏳ Waiting for next drop.",
                            )
                        elif res.get("action") == "alerted":
                            print("Drop alert sent successfully!")
                            if chat_id and target_chat != chat_id:
                                send_telegram_message(
                                    token,
                                    target_chat,
                                    f"🚀 <b>Drop alert sent to channel!</b> (+{res.get('added_count')} new, {res.get('total_count')} total)",
                                )
                    except Exception as ex:
                        safe_ex = html_lib.escape(str(ex), quote=True)
                        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Manual scan error: {ex}")
                        try:
                            send_telegram_message(token, target_chat, f"❌ Error during scan: <code>{safe_ex}</code>")
                        except Exception as send_err:
                            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Failed to send error reply: {send_err}")

                elif cmd in ["status", "/status"]:
                    st = load_state(state_file)
                    if st:
                        safe_pl_name = html_lib.escape(str(st.get("playlist_name", "")), quote=True)
                        status_text = (
                            f"📊 <b>Playlist Status:</b>\n"
                            f"🎵 <b>{safe_pl_name}</b>\n"
                            f"🔢 Total tracks: <b>{st.get('last_notified_count')}</b>\n"
                            f"🕒 Last checked: {st.get('last_scan_time', '')[:19].replace('T', ' ')}"
                        )
                    else:
                        status_text = "📊 No state recorded yet."
                    send_telegram_message(token, target_chat, status_text)

                elif cmd in ["help", "/help", "/start"]:
                    help_text = (
                        "🤖 <b>AppleBOT Commands:</b>\n"
                        "• <code>scan</code> — Scan playlist immediately for new tracks\n"
                        "• <code>status</code> — View current track count &amp; last check"
                    )
                    send_telegram_message(token, target_chat, help_text)

        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Telegram HTTP {e.code}: {err_body or e.reason}")
            time.sleep(5 if e.code in (409, 429) else 3)
        except urllib.error.URLError as e:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Network error during poll: {e.reason}")
            time.sleep(3)
        except Exception as e:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Listener error: {e}")
            time.sleep(3)


def run_daemon_loop(config):
    """Alias to run_listener_loop."""
    run_listener_loop(config)


def main():
    parser = argparse.ArgumentParser(description="Apple Music Playlist Scanner for Telegram")
    parser.add_argument("--check", action="store_true", help="Run a single check now")
    parser.add_argument("--listen", action="store_true", help="Listen for 'scan' commands in Telegram while scanning periodically")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in the background (listens for 'scan')")

    parser.add_argument("--init", action="store_true", help="Initialize or reset baseline without sending an alert")
    parser.add_argument("--dry-run", action="store_true", help="Scan and simulate alert without sending to Telegram")
    parser.add_argument("--force-alert", action="store_true", help="Force send an alert message regardless of threshold")
    parser.add_argument("--test-telegram", action="store_true", help="Send a simple test message to verify Telegram bot setup")
    parser.add_argument("--get-chat-id", action="store_true", help="Inspect Telegram bot updates to find your channel or chat ID")
    parser.add_argument("--status", action="store_true", help="Display current tracking state")
    parser.add_argument("--threshold", type=int, default=None, help="Override threshold of songs")
    parser.add_argument("--interval", type=int, default=None, help="Override scan interval in minutes")
    parser.add_argument("--url", type=str, default=None, help="Override playlist URL")

    args = parser.parse_args()
    config = get_config()

    if args.threshold is not None:
        config["THRESHOLD"] = args.threshold
    if args.interval is not None:
        config["SCAN_INTERVAL_MINUTES"] = args.interval
    if args.url:
        config["PLAYLIST_URL"] = args.url

    # Action 1: Discover Chat ID
    if args.get_chat_id:
        token = config.get("TELEGRAM_BOT_TOKEN")
        if not token:
            print("❌ TELEGRAM_BOT_TOKEN is not set in .env! Please set it first.")
            sys.exit(1)
        print("Fetching recent updates from Telegram Bot API...")
        try:
            updates = get_telegram_updates(token)
            results = updates.get("result", [])
            if not results:
                print("No recent messages found. Please post a message in your Telegram channel or DM the bot, then run this command again.")
            else:
                print(f"Found {len(results)} recent update(s):\n")
                for u in results[-5:]:
                    chat = None
                    if "channel_post" in u:
                        chat = u["channel_post"].get("chat", {})
                        text = u["channel_post"].get("text", "")
                        print(f"📢 Channel Post: ID={chat.get('id')} | Title='{chat.get('title')}' | Username=@{chat.get('username')} | Text='{text}'")
                    elif "message" in u:
                        chat = u["message"].get("chat", {})
                        text = u["message"].get("text", "")
                        print(f"💬 Direct/Group Message: ID={chat.get('id')} | Type={chat.get('type')} | Name='{chat.get('title') or chat.get('first_name')}' | Text='{text}'")
                print("\n👉 Copy the negative number (e.g. -100xxxxxxxxxx) or @username and put it in TELEGRAM_CHAT_ID in .env")
        except Exception as e:
            print(f"Error fetching updates: {e}")
        return

    # Action 2: Test Telegram
    if args.test_telegram:
        token = config.get("TELEGRAM_BOT_TOKEN")
        chat_id = config.get("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            print("❌ TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is missing from .env!")
            sys.exit(1)
        test_msg = (
            "✅ <b>Apple Music Scanner Connection Test</b>\n\n"
            "Your Telegram Bot is successfully connected! You will receive notifications here when 10+ new songs are added to your playlist."
        )
        print(f"Sending test message to {chat_id}...")
        try:
            res = send_telegram_message(token, chat_id, test_msg)
            if res.get("ok"):
                print("🎉 Success! Test message sent successfully.")
            else:
                print(f"❌ Telegram Error: {res}")
        except Exception as e:
            print(f"❌ Error sending test message: {e}")
        return

    # Action 3: Status
    if args.status:
        state = load_state(config.get("STATE_FILE", "state.json"))
        if not state:
            print("No state file found. Run with --init or --check to start tracking.")
        else:
            print("📊 Current Scanner State:")
            print(f"  Playlist Name: {state.get('playlist_name')}")
            print(f"  Playlist URL: {state.get('playlist_url')}")
            print(f"  Last Notified Count: {state.get('last_notified_count')}")
            print(f"  Last Notified Time: {state.get('last_notified_time')}")
            print(f"  Known Track IDs count: {len(state.get('known_track_ids', []))}")
            print(f"  Last Scan Time: {state.get('last_scan_time')}")
            print(f"  Configured Threshold: {config.get('THRESHOLD')}")
        return

    # Action 4: Run scan or daemon/listener
    if args.daemon or args.listen:
        run_daemon_loop(config)

    else:
        # Default is single check
        try:
            run_scan(
                config,
                dry_run=args.dry_run,
                force_alert=args.force_alert,
                init_only=args.init,
            )
        except Exception as e:
            print(f"❌ Scan failed: {e}")
            sys.exit(1)


if __name__ == "__main__":
    main()
