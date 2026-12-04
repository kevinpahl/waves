"""Waves - US radio explorer + song search (Streamlit).

Stations : Radio Browser (radio-browser.info) + SomaFM
Now playing : ICY stream metadata / SomaFM songs API
Art & info : iTunes Search, MusicBrainz, Cover Art Archive, Wikipedia
All APIs used are free and need no API key.
"""
import re
import json
import base64
import time
import hmac
import hashlib
import secrets
import html
import csv
import io
import random
from datetime import datetime
from pathlib import Path
import requests
import streamlit as st

st.set_page_config(page_title="Waves", page_icon="🌊", layout="wide", initial_sidebar_state="collapsed")

UA = {"User-Agent": "PublicRadioExplorer/1.0 (streamlit hobby app)"}
RB_MIRRORS = [
    "https://de1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
]


# ───────────────────────── Accounts + storage ─────────────────────────
# Remote mode : Supabase (free Postgres) via its REST API; needs [supabase] url + key in Streamlit secrets.
# Local mode  : users.json next to app.py (fine for your own computer; NOT permanent on Streamlit Cloud).
USERS_PATH = Path(__file__).with_name("users.json")
TOKEN_DAYS = 30
USER_RE = re.compile(r"^[a-z0-9_.-]{3,32}$")


def _sha(x):
    return hashlib.sha256(x.encode()).hexdigest()


def hash_pw(pw, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), 200_000).hex()


class LocalStore:
    mode = "local"

    def _all(self):
        try:
            return json.loads(USERS_PATH.read_text())
        except Exception:
            return {}

    def get(self, u):
        return self._all().get(u)

    def create(self, rec):
        d = self._all()
        if rec["username"] in d:
            return False
        d[rec["username"]] = rec
        USERS_PATH.write_text(json.dumps(d, indent=2))
        return True

    def update(self, u, fields):
        d = self._all()
        if u in d:
            d[u].update(fields)
            USERS_PATH.write_text(json.dumps(d, indent=2))

    def find_by_token(self, th):
        now = time.time()
        for rec in self._all().values():
            if any(t["h"] == th and t["exp"] > now for t in rec.get("tokens") or []):
                return rec
        return None


class RemoteStore:
    mode = "supabase"

    def __init__(self, url, key):
        url = url.strip().rstrip("/")
        if url.endswith("/rest/v1"):  # people often paste the API URL that already ends in /rest/v1
            url = url[: -len("/rest/v1")]
        self.base = url + "/rest/v1/waves_users"
        key = key.strip()
        self.h = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):  # legacy JWT-style keys also go in the Authorization header; sb_secret_ keys must not
            self.h["Authorization"] = f"Bearer {key}"

    def get(self, u):
        r = requests.get(self.base, headers=self.h, params={"username": f"eq.{u}", "select": "*"}, timeout=10)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None

    def create(self, rec):
        r = requests.post(self.base, headers={**self.h, "Prefer": "return=minimal"}, json=rec, timeout=10)
        if r.status_code == 409:
            return False
        r.raise_for_status()
        return True

    def update(self, u, fields):
        r = requests.patch(self.base, headers=self.h, params={"username": f"eq.{u}"}, json=fields, timeout=10)
        r.raise_for_status()

    def find_by_token(self, th):
        r = requests.get(self.base, headers=self.h, timeout=10,
                         params={"tokens": 'cs.[{"h":"%s"}]' % th, "select": "*"})
        r.raise_for_status()
        now = time.time()
        for rec in r.json():
            if any(t["h"] == th and t["exp"] > now for t in rec.get("tokens") or []):
                return rec
        return None


@st.cache_data(ttl=60, show_spinner=False)
def _supabase_problem(url, key):
    """Empty string if Supabase works, otherwise a short description of what is wrong."""
    k = key.strip()
    role = ""
    if k.startswith("eyJ"):
        try:
            seg = k.split(".")[1]
            role = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))).get("role", "")
        except Exception:
            pass
    if role == "anon" or k.startswith("sb_publishable_"):
        return ("The key in Secrets is the public (anon / publishable) key. "
                "Replace it with the service_role / secret key from Supabase: Project Settings, then API Keys.")
    try:
        r = RemoteStore(url, key)
        resp = requests.get(r.base, headers=r.h, params={"select": "username", "limit": 1}, timeout=10)
        if resp.status_code == 200:
            return ""
        return f"HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as e:
        return str(e)[:160]


def get_store():
    """Returns (store, note). note explains why we fell back to the local file, or is None."""
    try:
        cfg = st.secrets["supabase"]
        url, key = cfg["url"], cfg["key"]
    except Exception:
        return LocalStore(), "No [supabase] section with url and key was found in Secrets."
    problem = _supabase_problem(url, key)
    if problem:
        return LocalStore(), "Supabase is set up in Secrets but the connection failed. " + problem
    return RemoteStore(url, key), None


STORE, STORE_NOTE = get_store()

st.session_state.setdefault("favs", {})
st.session_state.setdefault("history", [])


def sign_up(username, pw):
    u = username.strip().lower()
    if not USER_RE.match(u):
        return "Username: 3-32 characters, letters, numbers, . _ - only."
    if len(pw) < 6:
        return "Password must be at least 6 characters."
    salt = secrets.token_hex(16)
    rec = {"username": u, "salt": salt, "pw_hash": hash_pw(pw, salt), "favorites": [], "history": [], "tokens": []}
    try:
        if not STORE.create(rec):
            return "That username is taken."
    except Exception as e:
        return f"Could not reach the account database: {e}"
    return None


def check_login(username, pw):
    """Returns (username, None) on success or (None, error message)."""
    if st.session_state.get("fails", 0) >= 5:
        return None, "Too many failed attempts. Reload the page to try again."
    u = username.strip().lower()
    try:
        rec = STORE.get(u)
    except Exception as e:
        return None, f"Could not reach the account database: {e}"
    if not rec or not hmac.compare_digest(hash_pw(pw, rec["salt"]), rec["pw_hash"]):
        st.session_state["fails"] = st.session_state.get("fails", 0) + 1
        return None, "Wrong username or password."
    return u, None


def start_session(rec, remember):
    st.session_state["user"] = rec["username"]
    st.session_state["favs"] = {fav_key(s): s for s in rec.get("favorites") or []}
    st.session_state["history"] = rec.get("history") or []
    st.session_state.pop("guest", None)
    if remember:
        tok = secrets.token_urlsafe(32)
        toks = [t for t in rec.get("tokens") or [] if t["exp"] > time.time()][-4:]
        toks.append({"h": _sha(tok), "exp": time.time() + TOKEN_DAYS * 86400})
        try:
            STORE.update(rec["username"], {"tokens": toks})
            st.query_params["t"] = tok  # bookmark this URL to stay signed in
        except Exception:
            pass


def sign_out():
    u, tok = st.session_state.get("user"), st.query_params.get("t")
    if u and tok:
        try:
            rec = STORE.get(u)
            STORE.update(u, {"tokens": [t for t in rec.get("tokens") or [] if t["h"] != _sha(tok)]})
        except Exception:
            pass
    st.query_params.clear()
    for k in ("user", "guest", "pick", "jump", "persist_err"):
        st.session_state.pop(k, None)
    st.session_state["favs"], st.session_state["history"] = {}, []


def leave_guest():
    for k in ("guest", "pick", "jump"):
        st.session_state.pop(k, None)
    st.session_state["favs"], st.session_state["history"] = {}, []


def persist():
    u = st.session_state.get("user")
    if not u:
        return  # guests: session only
    try:
        STORE.update(u, {"favorites": list(st.session_state["favs"].values()),
                         "history": st.session_state["history"]})
        st.session_state.pop("persist_err", None)
    except Exception as e:
        st.session_state["persist_err"] = str(e)


# ───────────────────────── Favorites + song history ─────────────────────────
HIST_MAX = 200


def fav_key(s):
    return f"{s['source']}:{s['id']}"


def save_favorites(favs):
    persist()


def save_history(h):
    persist()


def toggle_fav(s):
    favs = st.session_state["favs"]
    k = fav_key(s)
    if k in favs:
        favs.pop(k)
    else:
        favs[k] = s
    save_favorites(favs)


def log_song(station, artist, title, art=None, year=None, album=None):
    h = st.session_state["history"]
    if h and h[0]["artist"] == artist and h[0]["title"] == title and h[0]["station"]["id"] == station["id"]:
        return  # same song still playing
    h.insert(0, {"time": datetime.now().strftime("%Y-%m-%d %H:%M"), "artist": artist, "title": title,
                 "art": art, "year": year, "album": album, "station": station})
    del h[HIST_MAX:]
    save_history(h)


# ───────────────────────── Station sources ─────────────────────────
def _rb_get(path, params=None):
    mirrors = RB_MIRRORS[:]
    random.shuffle(mirrors)
    last = None
    for base in mirrors:
        try:
            r = requests.get(base + path, params=params, headers=UA, timeout=12)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # try next mirror
            last = e
    raise RuntimeError(f"All Radio Browser mirrors failed: {last}")


@st.cache_data(ttl=3600, show_spinner=False)
def rb_countries():
    data = _rb_get("/json/countries", {"order": "stationcount", "reverse": "true"})
    return [c["name"] for c in data if c["name"] and c["stationcount"] > 0]


@st.cache_data(ttl=3600, show_spinner=False)
def rb_tags():
    data = _rb_get("/json/tags", {"order": "stationcount", "reverse": "true", "limit": 150, "hidebroken": "true"})
    return [t["name"] for t in data if t["name"]]


@st.cache_data(ttl=3600, show_spinner=False)
def rb_languages():
    data = _rb_get("/json/languages", {"order": "stationcount", "reverse": "true", "limit": 80, "hidebroken": "true"})
    return [l["name"] for l in data if l["name"]]


SORTS = {"Most votes": ("votes", True), "Most popular (clicks)": ("clickcount", True),
         "Trending": ("clicktrend", True), "Highest bitrate": ("bitrate", True),
         "Name A-Z": ("name", False)}


@st.cache_data(ttl=600, show_spinner=False)
def rb_search(name, state, tags, language, codec, min_bitrate, sort, limit):
    order, rev = SORTS[sort]
    params = {"limit": limit, "hidebroken": "true", "order": order, "reverse": str(rev).lower()}
    if language:
        params["language"] = language
        params["languageExact"] = "true"
    if codec:
        params["codec"] = codec
    if min_bitrate:
        params["bitrateMin"] = min_bitrate
    if name:
        params["name"] = name
    params["countrycode"] = "US"  # United States only
    if state:
        params["state"] = state
    if tags:
        params["tagList"] = ",".join(tags)  # all selected genres must match
        params["tagExact"] = "true"
    out = []
    for s in _rb_get("/json/stations/search", params):
        url = s.get("url_resolved") or s.get("url")
        if not url:
            continue
        out.append({
            "source": "Radio Browser", "id": s["stationuuid"], "name": s["name"].strip(),
            "stream": url, "logo": s.get("favicon") or "", "country": s.get("country", ""),
            "tags": s.get("tags", ""), "codec": s.get("codec", ""), "bitrate": s.get("bitrate", 0),
            "homepage": s.get("homepage", ""),
        })
    return out


@st.cache_data(ttl=600, show_spinner=False)
def somafm_stations():
    r = requests.get("https://somafm.com/channels.json", headers=UA, timeout=12)
    r.raise_for_status()
    out = []
    for c in r.json()["channels"]:
        pls = sorted(c.get("playlists", []), key=lambda p: (p["format"] != "aac", p["quality"] != "highest"))
        # direct stream URL via the SomaFM ice servers
        stream = f"https://ice1.somafm.com/{c['id']}-128-mp3"
        out.append({
            "source": "SomaFM", "id": c["id"], "name": "SomaFM · " + c["title"], "stream": stream,
            "logo": c.get("largeimage") or c.get("image", ""), "country": "USA",
            "tags": c.get("genre", ""), "codec": "MP3", "bitrate": 128,
            "homepage": "https://somafm.com/" + c["id"], "desc": c.get("description", ""),
        })
    return out


# ───────────────────────── Now playing ─────────────────────────
def split_artist_title(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, None
    for sep in (" - ", " – ", " — ", " / "):
        if sep in raw:
            a, t = raw.split(sep, 1)
            return a.strip(), t.strip()
    return None, raw


def icy_now_playing(stream_url):
    """Read one ICY metadata block from the stream."""
    try:
        with requests.get(stream_url, headers={**UA, "Icy-MetaData": "1"}, stream=True, timeout=(6, 8)) as r:
            metaint = int(r.headers.get("icy-metaint", 0))
            if not metaint:
                return None
            remaining = metaint
            while remaining > 0:  # skip audio bytes
                chunk = r.raw.read(min(remaining, 8192))
                if not chunk:
                    return None
                remaining -= len(chunk)
            length = r.raw.read(1)
            if not length or length[0] == 0:
                return None
            block = r.raw.read(length[0] * 16).decode("utf-8", "ignore")
            m = re.search(r"StreamTitle='(.*?)';", block, re.S)
            return m.group(1).strip() if m else None
    except Exception:
        return None


def somafm_now_playing(channel_id):
    try:
        r = requests.get(f"https://somafm.com/songs/{channel_id}.json", headers=UA, timeout=8)
        s = r.json()["songs"][0]
        return f"{s['artist']} - {s['title']}", s.get("album")
    except Exception:
        return None, None


# ───────────────────────── Metadata lookups ─────────────────────────
@st.cache_data(ttl=86400, show_spinner=False)
def itunes_lookup(artist, title):
    try:
        r = requests.get("https://itunes.apple.com/search", headers=UA, timeout=8,
                         params={"term": f"{artist} {title}", "entity": "song", "limit": 1})
        res = r.json().get("results", [])
        if not res:
            return {}
        s = res[0]
        return {
            "art": (s.get("artworkUrl100") or "").replace("100x100", "600x600"),
            "album": s.get("collectionName"), "year": (s.get("releaseDate") or "")[:4],
            "genre": s.get("primaryGenreName"), "link": s.get("trackViewUrl"),
            "artist": s.get("artistName"), "title": s.get("trackName"),
        }
    except Exception:
        return {}


def _mb(path, params):
    r = requests.get("https://musicbrainz.org/ws/2/" + path, headers=UA, timeout=10,
                     params={**params, "fmt": "json"})
    r.raise_for_status()
    return r.json()


@st.cache_data(ttl=86400, show_spinner=False)
def musicbrainz_info(artist, title):
    """Artist details (founded, origin, members) + earliest release year + cover art."""
    info = {}
    try:
        rec = _mb("recording", {"query": f'recording:"{title}" AND artist:"{artist}"', "limit": 1})
        recs = rec.get("recordings", [])
        if recs:
            r0 = recs[0]
            info["year"] = (r0.get("first-release-date") or "")[:4]
            for rel in r0.get("releases", []):
                try:
                    cov = requests.get(f"https://coverartarchive.org/release/{rel['id']}/front-500",
                                       headers=UA, timeout=8, allow_redirects=True)
                    if cov.status_code == 200 and cov.headers.get("content-type", "").startswith("image"):
                        info["art"] = cov.url
                        info["album"] = rel.get("title")
                        break
                except Exception:
                    pass
        a = _mb("artist", {"query": f'artist:"{artist}"', "limit": 1}).get("artists", [])
        if a:
            mbid = a[0]["id"]
            full = _mb(f"artist/{mbid}", {"inc": "artist-rels+url-rels+genres"})
            span = full.get("life-span", {})
            info.update({
                "mbid": mbid, "name": full.get("name"), "type": full.get("type"),
                "country": full.get("country") or (full.get("area") or {}).get("name"),
                "begin": span.get("begin"), "end": span.get("end"),
                "genres": [g["name"] for g in sorted(full.get("genres", []), key=lambda g: -g["count"])[:5]],
                "disambiguation": full.get("disambiguation"),
            })
            members = []
            for rel in full.get("relations", []):
                if rel.get("type") == "member of band" and rel.get("direction") == "backward" and rel.get("artist"):
                    p = rel.get("begin"), rel.get("end")
                    members.append({"name": rel["artist"]["name"], "from": p[0], "to": p[1], "ended": rel.get("ended")})
            info["members"] = members
            for rel in full.get("relations", []):
                if rel.get("type") == "wikipedia":
                    info["wiki_title"] = rel["url"]["resource"].rsplit("/", 1)[-1]
    except Exception:
        pass
    return info


@st.cache_data(ttl=86400, show_spinner=False)
def wikipedia_summary(artist, wiki_title=None):
    try:
        title = wiki_title or artist
        r = requests.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + requests.utils.quote(title),
                         headers=UA, timeout=8)
        if r.status_code != 200:
            return None
        j = r.json()
        if j.get("type") == "disambiguation":
            return None
        return {"extract": j.get("extract"), "url": j.get("content_urls", {}).get("desktop", {}).get("page"),
                "thumb": (j.get("thumbnail") or {}).get("source")}
    except Exception:
        return None


# ───────────────────────── UI ─────────────────────────

import streamlit.components.v1 as components

US_STATES = ["Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware",
    "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana",
    "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana",
    "Nebraska", "Nevada", "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina",
    "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania", "Rhode Island", "South Carolina",
    "South Dakota", "Tennessee", "Texas", "Utah", "Vermont", "Virginia", "Washington", "West Virginia",
    "Wisconsin", "Wyoming", "District of Columbia"]


def render_about(artist, mb):
    st.markdown(f"#### About {mb.get('name') or artist}")
    bits = []
    if mb.get("type"):
        bits.append(mb["type"])
    if mb.get("country"):
        bits.append(mb["country"])
    if mb.get("begin"):
        span = mb["begin"] + (f" – {mb['end']}" if mb.get("end") else " – present")
        bits.append(f"Active {span}")
    if bits:
        st.markdown(" · ".join(bits))
    if mb.get("genres"):
        st.markdown("**Genres:** " + ", ".join(mb["genres"]))
    wiki = wikipedia_summary(artist, mb.get("wiki_title"))
    if wiki and wiki.get("extract"):
        st.write(wiki["extract"])
        if wiki.get("url"):
            st.markdown(f"[Read more on Wikipedia]({wiki['url']})")
    if mb.get("members"):
        st.markdown("**Members**")
        current = [m for m in mb["members"] if not m.get("ended")]
        former = [m for m in mb["members"] if m.get("ended")]
        if current:
            st.markdown(", ".join(m["name"] for m in current))
        if former:
            with st.expander(f"Former members ({len(former)})"):
                st.markdown("\n".join(f"- {m['name']} ({m.get('from') or '?'}–{m.get('to') or '?'})" for m in former))
    st.caption("Data: iTunes Search, MusicBrainz, Cover Art Archive, Wikipedia")


@st.cache_data(ttl=3600, show_spinner=False)
def song_search(q):
    """Search iTunes (free, no key). Every result has a playable 30-second preview."""
    r = requests.get("https://itunes.apple.com/search", headers=UA, timeout=10,
                     params={"term": q, "media": "music", "entity": "song", "limit": 30, "country": "US"})
    r.raise_for_status()
    out = []
    for x in r.json().get("results", []):
        if not x.get("previewUrl"):
            continue
        out.append({"id": x["trackId"], "title": x["trackName"], "artist": x["artistName"],
                    "album": x.get("collectionName"), "year": (x.get("releaseDate") or "")[:4],
                    "genre": x.get("primaryGenreName"), "preview": x["previewUrl"], "link": x.get("trackViewUrl"),
                    "art": (x.get("artworkUrl100") or "").replace("100x100", "400x400")})
    return out


def youtube_key():
    try:
        return st.secrets["youtube"]["key"]
    except Exception:
        return None


@st.cache_data(ttl=86400, show_spinner=False)
def youtube_find(query, key):
    """Top embeddable music video for a query (YouTube Data API v3, needs a free key)."""
    r = requests.get("https://www.googleapis.com/youtube/v3/search", timeout=10,
                     params={"part": "snippet", "q": query, "type": "video", "videoEmbeddable": "true",
                             "videoCategoryId": "10", "maxResults": 1, "key": key})
    r.raise_for_status()
    items = r.json().get("items", [])
    return (items[0]["id"]["videoId"], items[0]["snippet"]["title"]) if items else None


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
:root {--bg:#0a0e14; --surface:#121923; --surface2:#1a2330; --line:#263244; --text:#eaf1fb; --muted:#8b9bb4;
       --accent:#38e8c6; --accent2:#6c8cff;}
#MainMenu, footer {visibility:hidden;}
header[data-testid="stHeader"] {background:transparent;}
section[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="collapsedControl"] {display:none !important;}
.stApp {background: radial-gradient(900px 500px at 85% -10%, #38e8c618 0%, transparent 60%), var(--bg);}
.block-container {padding: 1.4rem 1.2rem 4rem; max-width: 1200px;}
/* text */
.stApp, .stApp p, .stApp span, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4,
[data-testid="stWidgetLabel"] *, [data-testid="stMarkdownContainer"] * {color:var(--text);}
.stApp, .stApp p, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp button,
.stApp input, .stApp textarea {font-family:'Inter', system-ui, sans-serif !important;}
.stApp h3 {font-weight:700; letter-spacing:-.01em;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * {color:var(--muted) !important;}
a {color:var(--accent) !important;}
/* brand */
.waves-brand {display:flex; align-items:center; gap:10px;}
.waves-brand svg {width:34px; height:34px; flex:none;}
.waves-word {font-size:1.7rem; font-weight:800; letter-spacing:-.03em; line-height:1;}
.waves-word b {background:linear-gradient(90deg,var(--accent),var(--accent2)); -webkit-background-clip:text;
  -webkit-text-fill-color:transparent;}
/* header row stays on one line, even on phones */
div[data-testid="stHorizontalBlock"]:has(.waves-brand):not(:has(div[data-testid="stHorizontalBlock"])) {flex-wrap:nowrap !important; align-items:center;}
div[data-testid="stHorizontalBlock"]:has(.waves-brand):not(:has(div[data-testid="stHorizontalBlock"])) > div {min-width:0 !important;}
/* list rows (logo + text) stay side by side on phones.
   Only the innermost row blocks: skip any block that contains another row block (e.g. the page layout). */
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) {flex-wrap:nowrap !important; gap:.7rem !important; align-items:center;}
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) > div:first-child {flex:0 0 52px !important; min-width:52px !important; width:52px !important;}
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) > div:last-child {flex:1 1 auto !important; min-width:0 !important;}
.ph {width:48px; height:48px; border-radius:10px; background:var(--surface2); display:flex; align-items:center; justify-content:center; font-size:20px;}
/* nav: full-width segmented pills */
div[data-testid="stSegmentedControl"], div[data-testid="stButtonGroup"] {width:100%;}
div[data-testid="stSegmentedControl"] > div, div[data-testid="stButtonGroup"] > div {width:100%; gap:6px;}
div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {
  flex:1 1 0; min-height:46px; border-radius:14px !important; font-weight:600; justify-content:center;
  border:1px solid var(--line) !important; background:var(--surface) !important;}
div[data-testid="stSegmentedControl"] button *, div[data-testid="stButtonGroup"] button * {color:var(--text) !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"], div[data-testid="stButtonGroup"] button[aria-checked="true"],
div[data-testid="stButtonGroup"] button[kind*="Active"] {
  background:linear-gradient(135deg,var(--accent),#2bb8d9) !important; border-color:transparent !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"] *, div[data-testid="stButtonGroup"] button[aria-checked="true"] *,
div[data-testid="stButtonGroup"] button[kind*="Active"] * {color:#04201a !important;}
/* buttons */
.stButton > button, .stDownloadButton > button, .stLinkButton > a {border-radius:12px; min-height:46px; border:1px solid var(--line);
  background:var(--surface); text-align:left; justify-content:flex-start; transition:background .15s, border-color .15s;}
.stButton > button *, .stDownloadButton > button *, .stLinkButton > a * {color:var(--text) !important;}
.stButton > button:hover, .stLinkButton > a:hover {border-color:var(--accent); background:var(--surface2);}
/* account popover button + nav labels */
[data-testid="stPopover"] button, button[data-testid="stPopoverButton"] {background:var(--surface) !important; border:1px solid var(--line) !important;
  border-radius:12px !important; min-height:46px; justify-content:center;}
[data-testid="stPopover"] button *, button[data-testid="stPopoverButton"] * {color:var(--text) !important;}
div[data-testid="stSegmentedControl"] button p, div[data-testid="stButtonGroup"] button p {white-space:nowrap; overflow:visible !important; text-overflow:clip !important;}
/* inputs */
[data-baseweb="select"] > div, [data-baseweb="input"], [data-baseweb="base-input"], input, textarea {
  background:var(--surface) !important; color:var(--text) !important; border-color:var(--line) !important; border-radius:12px !important;}
input, textarea {font-size:16px !important;}
[data-baseweb="select"] *, [data-baseweb="input"] * {color:var(--text) !important;}
[data-baseweb="select"] svg {fill:var(--text) !important;}
[data-baseweb="popover"], [data-baseweb="popover"] > div, [data-baseweb="menu"], ul[role="listbox"] {background:var(--surface) !important;}
[data-baseweb="popover"] li, [data-baseweb="popover"] li * {color:var(--text) !important; background:transparent !important;}
[data-baseweb="popover"] li:hover, [data-baseweb="popover"] li[aria-selected="true"] {background:var(--surface2) !important;}
[data-baseweb="tag"] {background:var(--accent2) !important;}
[data-baseweb="tag"] * {color:#fff !important;}
[data-testid="stAlert"], [data-testid="stAlertContainer"], [data-baseweb="notification"] {
  background:var(--surface) !important; border:1px solid var(--line); border-radius:12px;}
[data-testid="stAlert"] *, [data-testid="stAlertContainer"] *, [data-baseweb="notification"] * {color:var(--text) !important;}
/* form buttons, password eye, tabs, autofill */
[data-testid="stFormSubmitButton"] button, button[data-testid="stBaseButton-secondaryFormSubmit"],
button[kind="secondaryFormSubmit"], button[kind="primaryFormSubmit"] {
  background:linear-gradient(135deg,var(--accent),#2bb8d9) !important; border:0 !important; justify-content:center; font-weight:700;}
[data-testid="stFormSubmitButton"] button *, button[data-testid="stBaseButton-secondaryFormSubmit"] *,
button[kind="secondaryFormSubmit"] *, button[kind="primaryFormSubmit"] * {color:#04201a !important;}
[data-baseweb="input"] div, [data-baseweb="base-input"] div, [data-baseweb="input"] button {background-color:var(--surface) !important;}
[data-baseweb="input"] svg {fill:var(--muted) !important;}
[data-baseweb="tab-highlight"] {background-color:var(--accent) !important;}
[data-baseweb="tab-border"] {background-color:var(--line) !important;}
[data-baseweb="tab"] {color:var(--text) !important;}
input:-webkit-autofill, input:-webkit-autofill:focus {-webkit-box-shadow:0 0 0 100px #121923 inset !important;
  -webkit-text-fill-color:#eaf1fb !important; caret-color:#eaf1fb;}
[data-testid="stForm"] {border:1px solid var(--line); border-radius:16px; background:var(--surface);}
[data-testid="stExpander"] {border:1px solid var(--line); border-radius:14px; background:var(--surface);}
[data-testid="stPopoverBody"] {background:var(--surface) !important; border:1px solid var(--line);}
div[data-testid="stVerticalBlockBorderWrapper"] {border-radius:16px; border-color:var(--line) !important;}
img {border-radius:12px;}
hr {border-color:var(--line) !important;}
/* phones and small tablets */
@media (max-width: 760px) {
  .block-container {padding: .9rem .7rem 4rem;}
  .waves-word {font-size:1.45rem;}
  .stApp h3 {font-size:1.25rem;}
  div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {font-size:.82rem; padding:0 .3rem;}
}
</style>
"""
BRAND = """
<div class="waves-brand">
  <svg viewBox="0 0 64 64" fill="none" stroke-linecap="round" stroke-width="6">
    <defs><linearGradient id="g" x1="0" x2="1"><stop offset="0" stop-color="#38e8c6"/><stop offset="1" stop-color="#6c8cff"/></linearGradient></defs>
    <path d="M6 20c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)"/>
    <path d="M6 34c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".7"/>
    <path d="M6 48c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".4"/>
  </svg>
  <div class="waves-word"><b>waves</b></div>
</div>
"""
st.markdown(CSS, unsafe_allow_html=True)


def safe_img(container, url, width, marker=False):
    """Let the browser load the image, so a dead logo URL can't crash the app."""
    mk = '<span class="rowm"></span>' if marker else ""
    if not url or not url.startswith(("http://", "https://")):
        if width:
            container.markdown(f'{mk}<div class="ph" style="width:{width}px;height:{width}px">📻</div>', unsafe_allow_html=True)
        return
    w = f"{width}px" if width else "100%"
    h = f"height:{width}px;" if width else ""
    container.markdown(
        f'{mk}<img src="{html.escape(url, quote=True)}" referrerpolicy="no-referrer" loading="lazy" '
        f'style="width:{w};{h}max-width:100%;border-radius:10px;object-fit:cover" alt="">',
        unsafe_allow_html=True)


def player_html(stream, name, style):
    """Radio player with an animated equalizer / tuner display (runs in an iframe)."""
    return """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700&display=swap');
body{margin:0;background:transparent;font-family:Inter,system-ui,sans-serif}
#c{color:#eaf1fb;background:#121923;border:1px solid #263244;border-radius:18px;padding:14px}
#top{display:flex;align-items:center;gap:12px;margin-bottom:12px}
#pp{flex:none;width:58px;height:58px;border-radius:50%;border:0;cursor:pointer;font-size:22px;color:#04201a;
  background:linear-gradient(135deg,#38e8c6,#2bb8d9);box-shadow:0 0 22px #38e8c655}
#pp:active{transform:scale(.95)}
#meta{flex:1;min-width:0}
#st{font-weight:700;font-size:16px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#sub{font-size:13px;color:#8b9bb4;margin-top:2px}
#vol{width:90px;accent-color:#38e8c6}
canvas{display:block;width:100%;height:170px;border-radius:12px;background:#0a0e14}
</style>
<div id="c">
 <div id="top">
  <button id="pp" aria-label="play">▶</button>
  <div id="meta"><div id="st">__NAME__</div><div id="sub">Tap play to listen</div></div>
  <input id="vol" type="range" min="0" max="1" step="0.01" value="0.8" aria-label="volume">
 </div>
 <canvas id="cv"></canvas>
 <audio id="au" preload="none" src="__STREAM__"></audio>
</div>
<script>
const au=document.getElementById('au'),pp=document.getElementById('pp'),cv=document.getElementById('cv'),
      sub=document.getElementById('sub'),vol=document.getElementById('vol'),ctx=cv.getContext('2d');
const STYLE="__STYLE__",NAME="__NAME__";
let amp=0,target=0,t=0,mode='idle',N=26,lv=new Array(N).fill(0),pk=new Array(N).fill(0),pkv=new Array(N).fill(0);
let h=0;for(const ch of NAME)h=(h*31+ch.charCodeAt(0))>>>0;
const FREQ=88+(h%200)/10; let nx=(FREQ-88)/20;
function fit(){const r=window.devicePixelRatio||1;cv.width=cv.clientWidth*r;cv.height=cv.clientHeight*r;ctx.setTransform(r,0,0,r,0,0);}
fit();addEventListener('resize',fit);
au.volume=.8;vol.oninput=()=>au.volume=vol.value;
pp.onclick=()=>{if(au.paused){sub.textContent='Tuning in…';mode='seek';au.play().catch(e=>{sub.textContent='Cannot play ('+e.name+')';mode='idle'});}else{au.pause();}};
au.onplaying=()=>{pp.textContent='❚❚';sub.textContent='● Live';target=1;mode='lock'};
au.onpause=()=>{pp.textContent='▶';sub.textContent='Paused';target=0;mode='idle'};
au.onwaiting=()=>{sub.textContent='Buffering…';mode='seek'};
au.onerror=()=>{sub.textContent='Stream unavailable. Try another station.';target=0;mode='idle';pp.textContent='▶'};
function levels(){for(let i=0;i<N;i++){const tilt=1-.55*i/N;
  const v=(Math.sin(t*2.1+i*.5)+Math.sin(t*1.3+i*.23+1.7)+Math.sin(t*3.1+i*.9)*.6+2.6)/5.2;
  const beat=.6+.4*Math.max(0,Math.sin(t*2.6+(i<6?0:1.3)));
  lv[i]+=((.03+v*beat*tilt*amp)-lv[i])*.3;
  if(lv[i]>=pk[i]){pk[i]=lv[i];pkv[i]=0}else{pkv[i]+=.0007;pk[i]=Math.max(lv[i],pk[i]-pkv[i])}}}
function eq(w,h){const L=30,B=22,T=8,R=6,pw=w-L-R,ph=h-B-T,bw=pw/N;
  ctx.font='10px Inter';ctx.textAlign='right';ctx.fillStyle='#5d6e88';ctx.strokeStyle='#1c2635';ctx.lineWidth=1;
  [['0',0],['-6',.25],['-12',.5],['-24',.75]].forEach(([l,p])=>{const y=T+p*ph;ctx.beginPath();ctx.moveTo(L,y);ctx.lineTo(w-R,y);ctx.stroke();ctx.fillText(l,L-5,y+3)});
  const g=ctx.createLinearGradient(0,T,0,T+ph);g.addColorStop(0,'#ff6b6b');g.addColorStop(.25,'#ffd166');g.addColorStop(.55,'#38e8c6');g.addColorStop(1,'#2b7de9');
  ctx.textAlign='center';
  for(let i=0;i<N;i++){const x=L+i*bw+2,bh=Math.max(3,lv[i]*ph);ctx.fillStyle=g;ctx.beginPath();ctx.roundRect(x,T+ph-bh,bw-4,bh,3);ctx.fill();
    const py=T+ph-pk[i]*ph-4;ctx.fillStyle='#eaf1fb';ctx.fillRect(x,py,bw-4,2);}
  ctx.fillStyle='#5d6e88';[[1,'60'],[5,'150'],[9,'400'],[13,'1k'],[17,'2.4k'],[21,'6k'],[25,'16k']].forEach(([i,l])=>ctx.fillText(l,L+i*bw+bw/2,h-6));}
function tuner(w,h){const pad=22,sx=pad,ex=w-pad,sy=h*.62;
  const tgt=mode==='seek'?.5+Math.sin(t*1.6)*.42:(mode==='lock'?(FREQ-88)/20+(Math.sin(t*5)*.0015):nx);
  nx+=(tgt-nx)*(mode==='seek'?.12:.06);
  ctx.fillStyle='#8b9bb4';ctx.font='600 11px Inter';ctx.textAlign='center';
  for(let k=0;k<=40;k++){const x=sx+(ex-sx)*k/40,major=k%4==0;ctx.strokeStyle=major?'#8b9bb4':'#3a4a63';ctx.lineWidth=major?2:1;
    ctx.beginPath();ctx.moveTo(x,sy);ctx.lineTo(x,sy+(major?18:9));ctx.stroke();if(major)ctx.fillText(88+k/2,x,sy+34);}
  ctx.strokeStyle='#3a4a63';ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(sx,sy);ctx.lineTo(ex,sy);ctx.stroke();
  const f=88+nx*20;ctx.textAlign='left';ctx.fillStyle=mode==='lock'?'#38e8c6':'#eaf1fb';ctx.font='700 38px Inter';
  ctx.shadowColor='#38e8c6';ctx.shadowBlur=mode==='lock'?14:0;ctx.fillText(f.toFixed(1),pad,h*.4);ctx.shadowBlur=0;
  ctx.font='600 13px Inter';ctx.fillStyle='#8b9bb4';ctx.fillText('FM  MHz',pad+92,h*.4);
  const nxp=sx+(ex-sx)*nx;ctx.strokeStyle='#ff5a4e';ctx.shadowColor='#ff5a4e';ctx.shadowBlur=10;ctx.lineWidth=3;
  ctx.beginPath();ctx.moveTo(nxp,sy-34);ctx.lineTo(nxp,sy+22);ctx.stroke();ctx.shadowBlur=0;
  const lvl=Math.round(((lv[2]+lv[6]+lv[10]+lv[14])/4)*1.6*5*amp+(mode==='lock'?2:0));
  for(let i=0;i<5;i++){ctx.fillStyle=i<Math.min(5,lvl)?'#38e8c6':'#1c2635';ctx.fillRect(w-pad-62+i*13,h*.4-6-i*5,9,6+i*5);}
  ctx.fillStyle='#8b9bb4';ctx.font='600 10px Inter';ctx.textAlign='right';ctx.fillText(mode==='lock'?'STEREO · LOCKED':mode==='seek'?'SEEKING…':'STANDBY',w-pad,h*.4+16);}
function draw(){t+=.035;amp+=(target-amp)*.06;const w=cv.clientWidth,hh=cv.clientHeight;ctx.clearRect(0,0,w,hh);levels();
  if(STYLE==='Tuner')tuner(w,hh);else eq(w,hh);requestAnimationFrame(draw);}
draw();
</script>""".replace("__STREAM__", stream.replace(chr(34), "%22")).replace("__NAME__", name.replace("<", "&lt;").replace(chr(34), "")).replace("__STYLE__", style)


@st.cache_data(ttl=3600, show_spinner=False)
def audius_search(q):
    """Audius: free, full-length tracks from independent artists (no key needed)."""
    r = requests.get("https://api.audius.co/v1/tracks/search", headers=UA, timeout=10,
                     params={"query": q, "app_name": "waves", "limit": 25})
    r.raise_for_status()
    out = []
    for x in r.json().get("data", []):
        if x.get("is_streamable") is False:
            continue
        out.append({"id": str(x["id"]), "title": x["title"], "artist": (x.get("user") or {}).get("name", ""),
                    "album": None, "year": (x.get("release_date") or x.get("created_at") or "")[:4],
                    "genre": x.get("genre"), "art": (x.get("artwork") or {}).get("480x480", ""),
                    "stream": f"https://api.audius.co/v1/tracks/{x['id']}/stream?app_name=waves",
                    "link": "https://audius.co" + (x.get("permalink") or "")})
    return out



def notice(text, kind="error"):
    """Readable message box with its own inline colors (independent of Streamlit's theme)."""
    bg, bd, fg = {"error": ("#3a1a1d", "#ff6b6b", "#ffe3e3"), "warn": ("#3a2e14", "#ffd166", "#fff1cc"),
                  "info": ("#14283a", "#6c8cff", "#e3ecff")}[kind]
    st.markdown(f'<div style="background:{bg};border:1px solid {bd};color:{fg};border-radius:12px;'
                f'padding:12px 14px;margin:8px 0;font-size:15px;line-height:1.4;word-break:break-word">'
                f'{html.escape(str(text))}</div>', unsafe_allow_html=True)


NAV = ["📻 Radio", "🎵 Songs", "⭐ Saved", "🕘 History"]
GENRE_PRESETS = ["rock", "pop", "jazz", "classical", "country", "hip hop", "electronic", "news", "talk", "oldies", "blues", "reggae"]


def reset_filters():
    for k, v in {"f_sources": ["Radio Browser", "SomaFM"], "f_q": "", "f_genres": [], "f_state": "",
                 "f_language": "", "f_codec": "", "f_bitrate": 0, "f_sort": "Most votes"}.items():
        st.session_state[k] = v


def tune_in(station):
    st.session_state["pick"] = fav_key(station)
    st.session_state["jump"] = station
    st.session_state["nav"] = NAV[0]


# ───────────────────────── Sign-in gate ─────────────────────────
if "user" not in st.session_state and not st.session_state.get("guest"):
    tok = st.query_params.get("t")
    if tok and not st.session_state.get("tried_token"):
        st.session_state["tried_token"] = True
        try:
            rec = STORE.find_by_token(_sha(tok))
            if rec:
                start_session(rec, remember=False)
                st.rerun()
        except Exception:
            pass

if "user" not in st.session_state and not st.session_state.get("guest"):
    _, mid, _ = st.columns([1, 2, 1])
    with mid:
        st.markdown(BRAND, unsafe_allow_html=True)
        st.markdown("### Sign in to save your stations")
        tab_in, tab_new = st.tabs(["Sign in", "Create account"])
        with tab_in:
            with st.form("login"):
                u = st.text_input("Username")
                pw = st.text_input("Password", type="password")
                remember = st.checkbox("Keep me signed in on this device", value=True)
                go = st.form_submit_button("Sign in", use_container_width=True)
            if go:
                name, err = check_login(u, pw)
                if err:
                    notice(err)
                else:
                    start_session(STORE.get(name), remember)
                    st.rerun()
        with tab_new:
            with st.form("signup"):
                u2 = st.text_input("Pick a username")
                p1 = st.text_input("Password (6+ characters)", type="password")
                p2 = st.text_input("Repeat password", type="password")
                remember2 = st.checkbox("Keep me signed in on this device", value=True, key="rem2")
                go2 = st.form_submit_button("Create account", use_container_width=True)
            if go2:
                if p1 != p2:
                    notice("Passwords don't match.")
                else:
                    err = sign_up(u2, p1)
                    if err:
                        notice(err)
                    else:
                        name, _ = check_login(u2, p1)
                        start_session(STORE.get(name), remember2)
                        st.rerun()
        if st.button("Continue as guest (nothing is saved)", use_container_width=True):
            st.session_state["guest"] = True
            st.rerun()
        if STORE.mode == "supabase":
            st.caption("Storage: Supabase database (permanent).")
        else:
            notice("Accounts are being saved to a temporary file, so they disappear whenever the app restarts "
                   "or is redeployed. " + (STORE_NOTE or ""), "warn")
    st.stop()

# ───────────────────────── Header + top navigation ─────────────────────────
hc1, hc2 = st.columns([5, 1])
with hc1:
    st.markdown(BRAND, unsafe_allow_html=True)
with hc2:
    with st.popover("👤", use_container_width=True):
        if st.session_state.get("user"):
            st.markdown(f"Signed in as **{st.session_state['user']}**")
            st.button("Sign out", on_click=sign_out, key="signout")
            if st.session_state.get("persist_err"):
                notice("Couldn't save to your account: " + st.session_state["persist_err"][:120], "warn")
        else:
            st.caption("Guest mode: favorites and history last only for this visit.")
            st.button("Sign in / create account", on_click=leave_guest, key="signin")

nav = st.segmented_control("nav", NAV, default=NAV[0], key="nav", label_visibility="collapsed") or NAV[0]
st.write("")

# ───────────────────────── Songs ─────────────────────────
if nav == NAV[1]:
    src = st.segmented_control("Source", ["Popular songs", "Indie (free, full tracks)"], default="Popular songs",
                               key="song_src", label_visibility="collapsed") or "Popular songs"
    sq = st.text_input("Search", key="song_q", placeholder="Search a song or artist", label_visibility="collapsed")
    indie = src.startswith("Indie")
    results = []
    if sq.strip():
        try:
            results = audius_search(sq.strip()) if indie else song_search(sq.strip())
        except Exception as e:
            notice(f"Song search failed: {e}")
        if not results:
            st.info("No playable results. Try a different search.")
    sel = st.session_state.get("song")
    if results and (not sel or sel["id"] not in {x["id"] for x in results}):
        sel = results[0]
        st.session_state["song"] = sel
    if results:
        pc, lc = st.columns([3, 2], gap="large")  # player first, so phones see it before the list
        with lc:
            with st.container(height=520):
                for x in results:
                    c1, c2 = st.columns([1, 6])
                    safe_img(c1, x["art"], 48, marker=True)
                    mark = "▶ " if x["id"] == sel["id"] else ""
                    if c2.button(f"{mark}{x['title']} · {x['artist']}", key=f"sg{x['id']}", use_container_width=True):
                        st.session_state["song"] = x
                        st.rerun()
        with pc:
            sc1, sc2 = st.columns([1, 2])
            with sc1:
                safe_img(st, sel["art"], None)
            with sc2:
                st.markdown(f"### {sel['title']}")
                st.markdown(f"**{sel['artist']}**")
                st.caption(" · ".join(v for v in [sel.get("album"), sel.get("year"), sel.get("genre")] if v))
            if indie:
                st.audio(sel["stream"])
                st.caption("Full track via Audius.")
            else:
                key = youtube_key()
                vid = None
                if key:
                    try:
                        vid = youtube_find(f"{sel['artist']} {sel['title']}", key)
                    except Exception as e:
                        notice(f"YouTube search failed ({str(e)[:80]}). Showing the 30-second preview instead.", "warn")
                if vid:
                    st.video(f"https://www.youtube.com/watch?v={vid[0]}")
                    st.caption(f"Full song via YouTube: {vid[1]}")
                else:
                    st.audio(sel["preview"])
                    st.caption("30-second preview via iTunes." + ("" if key else " Add a YouTube API key in Secrets to play the full song here."))
                st.link_button("Open on YouTube ↗", "https://www.youtube.com/results?search_query="
                               + requests.utils.quote(f"{sel['artist']} {sel['title']}"))
            if sel.get("link"):
                st.link_button("More details ↗", sel["link"])
        st.divider()
        render_about(sel["artist"], musicbrainz_info(sel["artist"], sel["title"]))
    st.stop()

# ───────────────────────── History ─────────────────────────
if nav == NAV[3]:
    st.subheader("Recently played")
    hq = st.text_input("Search history", placeholder="Search artist, song or station", label_visibility="collapsed")
    hist = st.session_state["history"]
    items = [e for e in hist if hq.lower() in f"{e['artist']} {e['title']} {e['station']['name']}".lower()] if hq else hist
    if not items:
        st.info("Nothing here yet. Songs are logged while a station is playing and the app is open.")
    for n, e in enumerate(items):
        c1, c2 = st.columns([1, 6])
        safe_img(c1, e.get("art"), 48, marker=True)
        with c2:
            st.markdown(f"**{e['title']}** · {e['artist']}")
            st.caption(" · ".join(x for x in [e['station']['name'], e['time']] if x))
            st.button("▶ Tune in", key=f"h{n}", on_click=tune_in, args=(e["station"],))
    if hist:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "artist", "title", "album", "year", "station"])
        for e in hist:
            w.writerow([e["time"], e["artist"], e["title"], e.get("album") or "", e.get("year") or "", e["station"]["name"]])
        d1, d2 = st.columns(2)
        d1.download_button("Download CSV", buf.getvalue(), "radio_history.csv", "text/csv", use_container_width=True)
        if d2.button("Clear history", use_container_width=True):
            st.session_state["history"] = []
            save_history([])
            st.rerun()
    st.stop()

# ───────────────────────── Radio + Saved: pick the station list ─────────────────────────
stations = []
if nav == NAV[2]:
    st.subheader("Saved stations")
    q = st.text_input("Search saved", placeholder="Search your saved stations", label_visibility="collapsed")
    stations = list(st.session_state["favs"].values())
    if q:
        stations = [s for s in stations if q.lower() in s["name"].lower()]
else:
    q = st.text_input("Search stations", key="f_q", placeholder="Search US radio stations", label_visibility="collapsed")
    try:
        all_tags, languages = rb_tags(), [""] + rb_languages()
    except Exception as e:
        all_tags, languages = [], [""]
        notice(str(e), "warn")
    with st.expander("⚙️ Filters"):
        genres = st.multiselect("Genres (all must match)", sorted(set(GENRE_PRESETS + all_tags)), key="f_genres")
        f1, f2 = st.columns(2)
        with f1:
            state = st.selectbox("State", [""] + US_STATES, format_func=lambda x: x or "All states", key="f_state")
            codec = st.selectbox("Format", ["", "MP3", "AAC", "AAC+", "OGG"], format_func=lambda x: x or "Any", key="f_codec")
            sort = st.selectbox("Sort by", list(SORTS), key="f_sort")
        with f2:
            language = st.selectbox("Language", languages, key="f_language")
            min_bitrate = st.select_slider("Min bitrate (kbps)", [0, 64, 96, 128, 192, 256], value=0, key="f_bitrate")
            sources = st.multiselect("Sources", ["Radio Browser", "SomaFM"], default=["Radio Browser", "SomaFM"], key="f_sources")
        limit = st.slider("Max results", 10, 200, 50, 10)
        st.button("↺ Reset filters", on_click=reset_filters)
    if not sources:
        sources = ["Radio Browser", "SomaFM"]
    try:
        if "Radio Browser" in sources:
            stations += rb_search(q, state, tuple(genres), language, codec, min_bitrate, sort, limit)
    except Exception as e:
        notice(f"Radio Browser: {e}")
    try:
        if "SomaFM" in sources and not language and not state:
            soma = somafm_stations()
            if q:
                soma = [s for s in soma if q.lower() in s["name"].lower()]
            soma = [s for s in soma if all(g in s["tags"].lower() for g in genres)]
            if codec and codec != "MP3":
                soma = []
            stations += [s for s in soma if s["bitrate"] >= min_bitrate]
    except Exception as e:
        notice(f"SomaFM: {e}")
jump = st.session_state.get("jump")
if jump and fav_key(jump) not in {fav_key(x) for x in stations}:
    stations.insert(0, jump)

if not stations:
    st.info("No stations match these filters. Try removing a genre, state or language, or tap ↺ Reset filters." if nav == NAV[0]
            else "No saved stations yet. Open Radio and tap ☆ Save on one you like.")
    st.stop()

if st.session_state.get("pick") not in {fav_key(s) for s in stations}:
    st.session_state["pick"] = fav_key(stations[0])
station = next(s for s in stations if fav_key(s) == st.session_state["pick"])

playcol, listcol = st.columns([3, 2], gap="large")  # player first, so phones see it before the list

with listcol:
    st.markdown(f"**Stations** · {len(stations)}")
    with st.container(height=480):
        for s in stations:
            c1, c2 = st.columns([1, 6])
            safe_img(c1, s["logo"], 48, marker=True)
            star = "⭐ " if fav_key(s) in st.session_state["favs"] else ""
            playing = "▶ " if fav_key(s) == st.session_state["pick"] else ""
            if c2.button(f"{playing}{star}{s['name']}", key=f"b_{fav_key(s)}", use_container_width=True):
                st.session_state["pick"] = fav_key(s)
                if fav_key(s) != fav_key(st.session_state.get("jump") or {"source": "", "id": ""}):
                    st.session_state.pop("jump", None)
                st.rerun()


@st.fragment(run_every=20)
def now_playing(station):
    raw, album_hint = None, None
    if station["source"] == "SomaFM":
        raw, album_hint = somafm_now_playing(station["id"])
    if not raw:
        raw = icy_now_playing(station["stream"])
    artist, title = split_artist_title(raw)

    if not artist or not title:
        st.caption("This station isn't publishing artist/title info right now."
                   + (f"  \n_Stream says:_ {raw}" if raw else ""))
        return

    itu = itunes_lookup(artist, title)
    mb = musicbrainz_info(artist, title)
    art = itu.get("art") or mb.get("art")
    year = mb.get("year") or itu.get("year")
    album = itu.get("album") or mb.get("album") or album_hint
    log_song(station, artist, title, art, year, album)

    st.caption("NOW PLAYING")
    c1, c2 = st.columns([1, 2])
    with c1:
        if art:
            safe_img(st, art, None)
        else:
            st.caption("No album art found.")
    with c2:
        st.markdown(f"### {title}")
        st.markdown(f"**{artist}**")
        st.caption(" · ".join(v for v in [album, year, itu.get("genre")] if v))
        if itu.get("link"):
            st.markdown(f"[Open in Apple Music]({itu['link']})")
    st.divider()
    render_about(artist, mb)


with playcol:
    st.markdown(f"### {station['name']}")
    st.caption(" · ".join(x for x in [station.get("tags", "")[:50], station["codec"],
                                      f"{station['bitrate']} kbps" if station["bitrate"] else ""] if x))
    viz = st.segmented_control("Display", ["Equalizer", "Tuner"], default="Equalizer", key="viz",
                               label_visibility="collapsed") or "Equalizer"
    components.html(player_html(station["stream"], station["name"], viz), height=290)
    is_fav = fav_key(station) in st.session_state["favs"]
    st.button("⭐ Saved. Tap to remove" if is_fav else "☆ Save station", on_click=toggle_fav, args=(station,),
              key="favbtn", use_container_width=True)
    if station["stream"].startswith("http://"):
        notice("This stream is plain HTTP, so browsers may block it on an HTTPS site. Try another station.", "warn")
    with st.expander("Player not working? Use the basic player"):
        st.audio(station["stream"])
    if station.get("desc"):
        st.caption(station["desc"])
    if station["homepage"]:
        st.markdown(f"[Station website]({station['homepage']})")
    st.divider()
    now_playing(station)
