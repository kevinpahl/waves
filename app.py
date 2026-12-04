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


@st.cache_data(ttl=86400, show_spinner=False)
def discography(artist):
    """Albums for an artist via the iTunes Search/Lookup API (free, no key)."""
    try:
        r = requests.get("https://itunes.apple.com/search", headers=UA, timeout=8,
                         params={"term": artist, "entity": "musicArtist", "limit": 5, "country": "US"})
        cands = r.json().get("results", [])
        match = next((c for c in cands if c.get("artistName", "").lower() == artist.lower()), cands[0] if cands else None)
        if not match or not match.get("artistId"):
            return []
        r2 = requests.get("https://itunes.apple.com/lookup", headers=UA, timeout=10,
                          params={"id": match["artistId"], "entity": "album", "limit": 200, "country": "US"})
        seen, out = set(), []
        for x in r2.json().get("results", []):
            if x.get("wrapperType") != "collection" or not x.get("collectionName"):
                continue
            name = re.sub(r"\s*[\(\[](deluxe|remaster|expanded|bonus|anniversary|explicit)[^\)\]]*[\)\]]", "",
                          x["collectionName"], flags=re.I).strip()
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            out.append({"title": name, "date": x.get("releaseDate") or "", "year": (x.get("releaseDate") or "")[:4],
                        "art": (x.get("artworkUrl100") or "").replace("100x100", "300x300"),
                        "tracks": x.get("trackCount"), "link": x.get("collectionViewUrl") or ""})
        return out
    except Exception:
        return []


def render_discography(artist):
    albums = discography(artist)
    if not albums:
        st.caption("No discography found for this artist.")
        return
    order = st.radio("Order", ["Newest first", "Oldest first"], horizontal=True, key=f"disc_{artist}",
                     label_visibility="collapsed")
    albums = sorted(albums, key=lambda a: a["date"], reverse=(order == "Newest first"))[:60]
    cards = []
    for a in albums:
        meta = " · ".join(v for v in [a["year"], f"{a['tracks']} tracks" if a.get("tracks") else ""] if v)
        img = f'<img src="{html.escape(a["art"], quote=True)}" loading="lazy" referrerpolicy="no-referrer" alt="">' if a["art"] else ""
        card = f'{img}<div class="t">{html.escape(a["title"])}</div><div class="y">{html.escape(meta)}</div>'
        cards.append(f'<a href="{html.escape(a["link"], quote=True)}" target="_blank" rel="noopener">{card}</a>' if a["link"] else f"<div>{card}</div>")
    st.markdown(f'<div class="disc">{"".join(cards)}</div>', unsafe_allow_html=True)
    st.caption(f"{len(albums)} albums · via iTunes")


def render_artist(artist, mb):
    """About + Discography tabs for an artist."""
    tab_about, tab_disc = st.tabs(["About", "Discography"])
    with tab_about:
        render_about(artist, mb)
    with tab_disc:
        render_discography(artist)


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
:root {--bg:#ffffff; --surface:#f6f7f9; --surface2:#eceff3; --line:#e3e6eb; --text:#1a1f2b; --muted:#667085;
       --accent:#2563eb; --accent2:#0ea5e9;}
#MainMenu, footer {visibility:hidden;}
header[data-testid="stHeader"] {background:transparent;}
section[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="collapsedControl"] {display:none !important;}
.stApp {background:var(--bg);}
.block-container {padding: 1.4rem 1.2rem 4rem; max-width: 1180px;}
/* text */
.stApp, .stApp p, .stApp span, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4,
[data-testid="stWidgetLabel"] *, [data-testid="stMarkdownContainer"] * {color:var(--text);}
.stApp, .stApp p, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp button,
.stApp input, .stApp textarea {font-family:'Inter', system-ui, sans-serif !important;}
.stApp h3 {font-weight:650; letter-spacing:-.01em;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * {color:var(--muted) !important;}
a {color:var(--accent) !important;}
/* brand */
.waves-brand {display:flex; align-items:center; gap:10px;}
.waves-brand svg {width:30px; height:30px; flex:none;}
.waves-word {font-size:1.5rem; font-weight:700; letter-spacing:-.02em; line-height:1; color:var(--text);}
div[data-testid="stHorizontalBlock"]:has(.waves-brand):not(:has(div[data-testid="stHorizontalBlock"])) {flex-wrap:nowrap !important; align-items:center;}
div[data-testid="stHorizontalBlock"]:has(.waves-brand):not(:has(div[data-testid="stHorizontalBlock"])) > div {min-width:0 !important;}
/* list rows (logo + text) stay side by side on phones; only innermost row blocks */
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) {flex-wrap:nowrap !important; gap:.7rem !important; align-items:center;}
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) > div:first-child {flex:0 0 52px !important; min-width:52px !important; width:52px !important;}
div[data-testid="stHorizontalBlock"]:has(.rowm):not(:has(div[data-testid="stHorizontalBlock"])) > div:last-child {flex:1 1 auto !important; min-width:0 !important;}
.ph {width:48px; height:48px; border-radius:8px; background:var(--surface2); display:flex; align-items:center; justify-content:center; font-size:20px;}
/* top navigation */
div[data-testid="stSegmentedControl"], div[data-testid="stButtonGroup"] {width:100%;}
div[data-testid="stSegmentedControl"] > div, div[data-testid="stButtonGroup"] > div {width:100%; gap:4px;}
div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {
  flex:1 1 0; min-height:42px; border-radius:8px !important; font-weight:600; justify-content:center;
  border:1px solid var(--line) !important; background:#fff !important;}
div[data-testid="stSegmentedControl"] button *, div[data-testid="stButtonGroup"] button * {color:var(--text) !important;}
div[data-testid="stSegmentedControl"] button p, div[data-testid="stButtonGroup"] button p {white-space:nowrap; overflow:visible !important; text-overflow:clip !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"], div[data-testid="stButtonGroup"] button[aria-checked="true"],
div[data-testid="stButtonGroup"] button[kind*="Active"] {background:var(--accent) !important; border-color:var(--accent) !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"] *, div[data-testid="stButtonGroup"] button[aria-checked="true"] *,
div[data-testid="stButtonGroup"] button[kind*="Active"] * {color:#fff !important;}
/* buttons */
.stButton > button, .stDownloadButton > button, .stLinkButton > a {border-radius:8px; min-height:44px; border:1px solid var(--line);
  background:#fff; text-align:left; justify-content:flex-start; box-shadow:0 1px 2px rgba(16,24,40,.04);}
.stButton > button *, .stDownloadButton > button *, .stLinkButton > a * {color:var(--text) !important;}
.stButton > button:hover, .stLinkButton > a:hover {border-color:var(--accent); background:var(--surface);}
[data-testid="stFormSubmitButton"] button, button[data-testid="stBaseButton-secondaryFormSubmit"],
button[kind="secondaryFormSubmit"], button[kind="primaryFormSubmit"] {background:var(--accent) !important; border:0 !important; justify-content:center; font-weight:600;}
[data-testid="stFormSubmitButton"] button *, button[data-testid="stBaseButton-secondaryFormSubmit"] *,
button[kind="secondaryFormSubmit"] *, button[kind="primaryFormSubmit"] * {color:#fff !important;}
/* account popover */
[data-testid="stPopover"] button, button[data-testid="stPopoverButton"] {background:#fff !important; border:1px solid var(--line) !important;
  border-radius:8px !important; min-height:42px; justify-content:center;}
[data-testid="stPopover"] button *, button[data-testid="stPopoverButton"] * {color:var(--text) !important;}
[data-testid="stPopoverBody"] {background:#fff !important; border:1px solid var(--line);}
/* inputs: standard selectors, light */
[data-baseweb="select"] > div, [data-baseweb="input"], [data-baseweb="base-input"], input, textarea {
  background:#fff !important; color:var(--text) !important; border-color:var(--line) !important; border-radius:8px !important;}
[data-baseweb="input"] div, [data-baseweb="base-input"] div, [data-baseweb="input"] button {background-color:#fff !important;}
input, textarea {font-size:16px !important;}
[data-baseweb="select"] *, [data-baseweb="input"] * {color:var(--text) !important;}
[data-baseweb="select"] svg, [data-baseweb="input"] svg {fill:var(--muted) !important;}
[data-baseweb="popover"], [data-baseweb="popover"] > div, [data-baseweb="menu"], ul[role="listbox"] {background:#fff !important;}
[data-baseweb="popover"] li, [data-baseweb="popover"] li * {color:var(--text) !important; background:transparent !important;}
[data-baseweb="popover"] li:hover, [data-baseweb="popover"] li[aria-selected="true"] {background:var(--surface) !important;}
[data-baseweb="tag"] {background:var(--accent) !important;}
[data-baseweb="tag"] * {color:#fff !important;}
input:-webkit-autofill, input:-webkit-autofill:focus {-webkit-box-shadow:0 0 0 100px #fff inset !important;
  -webkit-text-fill-color:#1a1f2b !important;}
[data-baseweb="tab-highlight"] {background-color:var(--accent) !important;}
[data-baseweb="tab-border"] {background-color:var(--line) !important;}
[data-baseweb="tab"], [data-baseweb="tab"] * {color:var(--text) !important;}
[data-testid="stAlert"], [data-testid="stAlertContainer"], [data-baseweb="notification"] {
  background:var(--surface) !important; border:1px solid var(--line); border-radius:8px;}
[data-testid="stAlert"] *, [data-testid="stAlertContainer"] *, [data-baseweb="notification"] * {color:var(--text) !important;}
[data-testid="stForm"] {border:1px solid var(--line); border-radius:12px; background:#fff;}
[data-testid="stExpander"] {border:1px solid var(--line); border-radius:10px; background:#fff;}
div[data-testid="stVerticalBlockBorderWrapper"] {border-radius:12px; border-color:var(--line) !important; background:#fff;}
img {border-radius:8px;}
hr {border-color:var(--line) !important;}
/* discography grid */
.disc {display:grid; grid-template-columns:repeat(auto-fill,minmax(130px,1fr)); gap:14px; margin-top:6px;}
.disc a {text-decoration:none; display:block;}
.disc img {width:100%; aspect-ratio:1/1; object-fit:cover; border:1px solid var(--line); box-shadow:0 1px 3px rgba(16,24,40,.08);}
.disc .t {font-size:.85rem; font-weight:600; color:var(--text); margin-top:6px; line-height:1.25;}
.disc .y {font-size:.78rem; color:var(--muted);}
@media (max-width: 760px) {
  .block-container {padding: .9rem .7rem 4rem;}
  .stApp h3 {font-size:1.2rem;}
  div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {font-size:.8rem; padding:0 .25rem;}
  .disc {grid-template-columns:repeat(auto-fill,minmax(105px,1fr)); gap:10px;}
}
</style>
"""
BRAND = """
<div class="waves-brand">
  <svg viewBox="0 0 64 64" fill="none" stroke-linecap="round" stroke-width="6">
    <defs><linearGradient id="g" x1="0" x2="1"><stop offset="0" stop-color="#2563eb"/><stop offset="1" stop-color="#0ea5e9"/></linearGradient></defs>
    <path d="M6 20c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)"/>
    <path d="M6 34c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".7"/>
    <path d="M6 48c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".4"/>
  </svg>
  <div class="waves-word">Waves</div>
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
        f'style="width:{w};{h}max-width:100%;border-radius:8px;border:1px solid #e3e6eb;object-fit:cover" alt="">',
        unsafe_allow_html=True)


def player_html(stream, name, style):
    """Radio player with a mixing-board / tuner display (runs in an iframe)."""
    return """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700&display=swap');
body{margin:0;background:transparent;font-family:Inter,system-ui,sans-serif}
#c{color:#1a1f2b;background:#fff;border:1px solid #e3e6eb;border-radius:12px;padding:14px;box-shadow:0 1px 2px rgba(16,24,40,.05)}
#top{display:flex;align-items:center;gap:12px;margin-bottom:12px}
#pp{flex:none;width:52px;height:52px;border-radius:50%;border:0;cursor:pointer;font-size:19px;color:#fff;background:#2563eb;
  box-shadow:0 2px 6px rgba(37,99,235,.35)}
#pp:active{transform:scale(.96)}
#meta{flex:1;min-width:0}
#st{font-weight:650;font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#sub{font-size:13px;color:#667085;margin-top:2px}
#vol{width:90px;accent-color:#2563eb}
canvas{display:block;width:100%;height:210px;border-radius:8px;background:#1d2330}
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
let amp=0,target=0,t=0,mode='idle',N=26,lv=new Array(N).fill(0);
let h=0;for(const ch of NAME)h=(h*31+ch.charCodeAt(0))>>>0;
const FREQ=88+(h%200)/10; let nx=(FREQ-88)/20;
function fit(){const r=window.devicePixelRatio||1;cv.width=cv.clientWidth*r;cv.height=cv.clientHeight*r;ctx.setTransform(r,0,0,r,0,0);}
fit();addEventListener('resize',fit);
au.volume=.8;vol.oninput=()=>au.volume=vol.value;
pp.onclick=()=>{if(au.paused){sub.textContent='Tuning in…';mode='seek';au.play().catch(e=>{sub.textContent='Cannot play ('+e.name+')';mode='idle'});}else{au.pause();}};
au.onplaying=()=>{pp.textContent='❚❚';sub.textContent='Live';target=1;mode='lock'};
au.onpause=()=>{pp.textContent='▶';sub.textContent='Paused';target=0;mode='idle'};
au.onwaiting=()=>{sub.textContent='Buffering…';mode='seek'};
au.onerror=()=>{sub.textContent='Stream unavailable. Try another station.';target=0;mode='idle';pp.textContent='▶'};
function levels(){for(let i=0;i<N;i++){const tilt=1-.5*i/N;
  const v=(Math.sin(t*2.1+i*.5)+Math.sin(t*1.3+i*.23+1.7)+Math.sin(t*3.1+i*.9)*.6+2.6)/5.2;
  const beat=.6+.4*Math.max(0,Math.sin(t*2.6+(i<6?0:1.3)));
  lv[i]+=((.03+v*beat*tilt*amp)-lv[i])*.22;}}
const CH=[['60',1],['150',4],['400',8],['1k',12],['2.4k',16],['6k',20],['12k',23],['16k',25]];
function rr(x,y,w,h,r){ctx.beginPath();ctx.roundRect(x,y,w,h,r);}
function meter(x,y,w,hh,val){const segs=14,sh=hh/segs;
  for(let j=0;j<segs;j++){const f=j/segs,on=j<Math.round(val*segs);
    const c=f<.62?'74,222,128':f<.86?'250,204,21':'248,113,113';
    ctx.fillStyle=on?`rgb(${c})`:'#11151f';ctx.fillRect(x,y+hh-(j+1)*sh+1,w,sh-2);}}
function board(w,hh){
  ctx.fillStyle='#1d2330';ctx.fillRect(0,0,w,hh);
  const pad=8,mw=74,n=CH.length,sw=(w-pad*2-mw-6)/n,top=14,bot=hh-26;
  for(let i=0;i<n;i++){const x0=pad+i*sw,cx=x0+sw/2;
    ctx.fillStyle='#262d3d';rr(x0+2,6,sw-4,hh-12,6);ctx.fill();ctx.strokeStyle='#323b50';ctx.lineWidth=1;rr(x0+2,6,sw-4,hh-12,6);ctx.stroke();
    // rotary knob
    const ky=top+14,kr=Math.min(13,sw*.22),ang=-2.2+(.5+.5*Math.sin(t*.15+i*1.3))*(4.4*.35)+Math.PI*.1;
    ctx.fillStyle='#0f131c';ctx.beginPath();ctx.arc(cx,ky,kr+2,0,7);ctx.fill();
    const kg=ctx.createRadialGradient(cx-kr*.3,ky-kr*.3,1,cx,ky,kr);kg.addColorStop(0,'#cfd6e4');kg.addColorStop(1,'#7c879c');
    ctx.fillStyle=kg;ctx.beginPath();ctx.arc(cx,ky,kr,0,7);ctx.fill();
    ctx.strokeStyle='#1d2330';ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(cx,ky);ctx.lineTo(cx+Math.cos(ang-Math.PI/2)*kr*.9,ky+Math.sin(ang-Math.PI/2)*kr*.9);ctx.stroke();
    // fader slot + ticks
    const fy0=ky+kr+16,fy1=bot,len=fy1-fy0,fx=cx-sw*.14;
    ctx.fillStyle='#0f131c';rr(fx-2,fy0,4,len,2);ctx.fill();
    ctx.strokeStyle='#4a566e';ctx.lineWidth=1;for(let k=0;k<=8;k++){const y=fy0+len*k/8;ctx.beginPath();ctx.moveTo(fx-11,y);ctx.lineTo(fx-6,y);ctx.stroke();}
    const L=lv[CH[i][1]],fyc=fy1-(.12+.8*Math.min(1,L*1.15))*len;
    const fg=ctx.createLinearGradient(0,fyc-8,0,fyc+8);fg.addColorStop(0,'#e7ebf3');fg.addColorStop(1,'#a3adc0');
    ctx.fillStyle=fg;rr(fx-11,fyc-8,22,16,3);ctx.fill();ctx.fillStyle='#2563eb';ctx.fillRect(fx-9,fyc-1,18,2);
    // LED meter
    meter(cx+sw*.14,fy0,Math.max(5,sw*.12),len,Math.min(1,L*1.25));
    ctx.fillStyle='#9aa7bd';ctx.font='600 10px Inter';ctx.textAlign='center';ctx.fillText(CH[i][0],cx,hh-11);}
  // master section
  const mx=w-pad-mw,avg=lv.reduce((a,b)=>a+b,0)/N;
  ctx.fillStyle='#2b3345';rr(mx+2,6,mw-4,hh-12,6);ctx.fill();ctx.strokeStyle='#323b50';rr(mx+2,6,mw-4,hh-12,6);ctx.stroke();
  const ml=Math.min(1,avg*1.9+(amp>0.2?.08:0)),mr=Math.min(1,avg*1.9*(.92+.08*Math.sin(t*3))+(amp>0.2?.07:0));
  meter(mx+mw/2-16,top+6,10,bot-top-12,ml);meter(mx+mw/2+6,top+6,10,bot-top-12,mr);
  ctx.fillStyle='#9aa7bd';ctx.font='600 10px Inter';ctx.textAlign='center';ctx.fillText('MASTER',mx+mw/2,hh-11);}
function tuner(w,hh){const pad=22,sx=pad,ex=w-pad,sy=hh*.62;
  ctx.fillStyle='#1d2330';ctx.fillRect(0,0,w,hh);
  const tgt=mode==='seek'?.5+Math.sin(t*1.6)*.42:(mode==='lock'?(FREQ-88)/20+(Math.sin(t*5)*.0015):nx);
  nx+=(tgt-nx)*(mode==='seek'?.12:.06);
  ctx.fillStyle='#9aa7bd';ctx.font='600 11px Inter';ctx.textAlign='center';
  for(let k=0;k<=40;k++){const x=sx+(ex-sx)*k/40,major=k%4==0;ctx.strokeStyle=major?'#9aa7bd':'#4a566e';ctx.lineWidth=major?2:1;
    ctx.beginPath();ctx.moveTo(x,sy);ctx.lineTo(x,sy+(major?18:9));ctx.stroke();if(major)ctx.fillText(88+k/2,x,sy+34);}
  ctx.strokeStyle='#4a566e';ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(sx,sy);ctx.lineTo(ex,sy);ctx.stroke();
  const f=88+nx*20;ctx.textAlign='left';ctx.fillStyle=mode==='lock'?'#4ade80':'#e7ebf3';ctx.font='700 38px Inter';
  ctx.fillText(f.toFixed(1),pad,hh*.4);
  ctx.font='600 13px Inter';ctx.fillStyle='#9aa7bd';ctx.fillText('FM  MHz',pad+92,hh*.4);
  const nxp=sx+(ex-sx)*nx;ctx.strokeStyle='#f87171';ctx.lineWidth=3;
  ctx.beginPath();ctx.moveTo(nxp,sy-34);ctx.lineTo(nxp,sy+22);ctx.stroke();
  const lvl=Math.round(((lv[2]+lv[6]+lv[10]+lv[14])/4)*1.6*5*amp+(mode==='lock'?2:0));
  for(let i=0;i<5;i++){ctx.fillStyle=i<Math.min(5,lvl)?'#4ade80':'#11151f';ctx.fillRect(w-pad-62+i*13,hh*.4-6-i*5,9,6+i*5);}
  ctx.fillStyle='#9aa7bd';ctx.font='600 10px Inter';ctx.textAlign='right';ctx.fillText(mode==='lock'?'STEREO · LOCKED':mode==='seek'?'SEEKING…':'STANDBY',w-pad,hh*.4+16);}
function draw(){t+=.035;amp+=(target-amp)*.06;const w=cv.clientWidth,hh=cv.clientHeight;ctx.clearRect(0,0,w,hh);levels();
  if(STYLE==='Tuner')tuner(w,hh);else board(w,hh);requestAnimationFrame(draw);}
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
    bg, bd, fg = {"error": ("#fef2f2", "#fca5a5", "#991b1b"), "warn": ("#fffbeb", "#fcd34d", "#92400e"),
                  "info": ("#eff6ff", "#93c5fd", "#1e40af")}[kind]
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
        render_artist(sel["artist"], musicbrainz_info(sel["artist"], sel["title"]))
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
    render_artist(artist, mb)


with playcol:
    st.markdown(f"### {station['name']}")
    st.caption(" · ".join(x for x in [station.get("tags", "")[:50], station["codec"],
                                      f"{station['bitrate']} kbps" if station["bitrate"] else ""] if x))
    viz = st.segmented_control("Display", ["Mixing board", "Tuner"], default="Mixing board", key="viz",
                               label_visibility="collapsed") or "Mixing board"
    components.html(player_html(station["stream"], station["name"], viz), height=310)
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
