"""Waves - retro public radio explorer (Streamlit).

Stations : Radio Browser (radio-browser.info) + SomaFM
Now playing : ICY stream metadata / SomaFM songs API
Art & info : iTunes Search, MusicBrainz, Cover Art Archive, Wikipedia
All APIs used are free and need no API key.
"""
import re
import json
import html
import csv
import io
import random
from datetime import datetime
from pathlib import Path
import requests
import streamlit as st

st.set_page_config(page_title="Waves", page_icon="🌊", layout="wide")

UA = {"User-Agent": "PublicRadioExplorer/1.0 (streamlit hobby app)"}
RB_MIRRORS = [
    "https://de1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
]


# ───────────────────────── Favorites (saved to favorites.json) ─────────────────────────
FAV_PATH = Path(__file__).with_name("favorites.json")


def fav_key(s):
    return f"{s['source']}:{s['id']}"


def load_favorites():
    try:
        return {fav_key(s): s for s in json.loads(FAV_PATH.read_text())}
    except Exception:
        return {}


def save_favorites(favs):
    try:
        FAV_PATH.write_text(json.dumps(list(favs.values()), indent=2))
    except Exception:
        st.sidebar.warning("Couldn't write favorites.json; favorites last for this session only.")


if "favs" not in st.session_state:
    st.session_state["favs"] = load_favorites()


def toggle_fav(s):
    favs = st.session_state["favs"]
    k = fav_key(s)
    if k in favs:
        favs.pop(k)
    else:
        favs[k] = s
    save_favorites(favs)


# ───────────────────────── Song history (saved to history.json) ─────────────────────────
HIST_PATH = Path(__file__).with_name("history.json")
HIST_MAX = 200


def save_history(h):
    try:
        HIST_PATH.write_text(json.dumps(h, indent=2))
    except Exception:
        pass


if "history" not in st.session_state:
    try:
        st.session_state["history"] = json.loads(HIST_PATH.read_text())
    except Exception:
        st.session_state["history"] = []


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
def rb_search(name, country, tags, language, codec, min_bitrate, sort, limit):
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
    if country:
        params["country"] = country
        params["countryExact"] = "true"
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

CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Bungee&family=Space+Mono:wght@400;700&family=VT323&display=swap');
:root {--wood:#1b110a; --panel:#2b1a0f; --panel2:#3a2414; --cream:#f3e4c1; --amber:#ffb000;
       --orange:#ff6a1f; --teal:#3fb5a3; --red:#d9402a; --line:#5a3b22;}
#MainMenu, footer {visibility:hidden;}
header[data-testid="stHeader"] {background:transparent;}
.stApp {background:
   repeating-linear-gradient(90deg, #00000000 0 3px, #00000012 3px 4px),
   linear-gradient(180deg,#24160d 0%, #1b110a 100%);}
.block-container {padding-top: 3rem; max-width: 1400px;}
/* fonts (not on span, so icon fonts keep working) */
.stApp, .stApp p, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp button,
.stApp input, .stApp textarea {font-family:'Space Mono', ui-monospace, monospace !important;}
/* readable text everywhere */
.stApp, .stApp p, .stApp span, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4,
[data-testid="stWidgetLabel"] *, [data-testid="stMarkdownContainer"] * {color:var(--cream);}
.stApp h3, .stApp h4 {font-family:'Bungee', sans-serif !important; letter-spacing:.03em; font-weight:400;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * {color:#c9a977 !important;}
a {color:var(--amber) !important;}
/* brand */
.waves-brand {display:flex; align-items:center; gap:16px; margin-bottom:.5rem;}
.waves-logo {width:64px; height:64px;}
.waves-title {font-family:'Bungee', sans-serif !important; font-size:3.2rem; line-height:1; letter-spacing:.06em;
  color:var(--cream) !important; text-shadow:3px 3px 0 var(--orange), 6px 6px 0 var(--red);}
.waves-tag {font-family:'VT323', monospace !important; font-size:1.4rem; letter-spacing:.2em; color:var(--amber) !important;
  text-transform:uppercase; margin-top:8px;}
.retro-stripe {height:14px; margin:10px 0 18px; border-radius:2px;
  background:linear-gradient(180deg,#ffb000 0 25%, #ff6a1f 25% 50%, #d9402a 50% 75%, #7a2a1a 75% 100%);}
/* inputs */
[data-baseweb="select"] > div, [data-baseweb="input"], [data-baseweb="base-input"], input, textarea {
  background:var(--panel) !important; color:var(--cream) !important; border-color:var(--line) !important; border-radius:4px !important;}
[data-baseweb="select"] *, [data-baseweb="input"] * {color:var(--cream) !important;}
[data-baseweb="select"] svg {fill:var(--cream) !important;}
[data-baseweb="popover"], [data-baseweb="popover"] > div, [data-baseweb="menu"], ul[role="listbox"] {background:var(--panel) !important;}
[data-baseweb="popover"] li, [data-baseweb="popover"] li * {color:var(--cream) !important; background:transparent !important;}
[data-baseweb="popover"] li:hover, [data-baseweb="popover"] li[aria-selected="true"] {background:var(--panel2) !important;}
[data-baseweb="tag"] {background:var(--orange) !important;}
[data-baseweb="tag"] * {color:#1b110a !important;}
[data-testid="stAlert"] {background:var(--panel) !important; border:2px solid var(--line); border-radius:4px;}
[data-testid="stAlert"] * {color:var(--cream) !important;}
[data-testid="stExpander"] {border:2px solid var(--line); border-radius:4px; background:var(--panel);}
/* nav: chunky push-buttons */
div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {
  border-radius:4px !important; padding:.55rem 1.4rem !important; font-weight:700; text-transform:uppercase; letter-spacing:.08em;
  border:2px solid #0d0804 !important; background:linear-gradient(180deg,#58381f,#3a2414) !important; box-shadow:0 4px 0 #0d0804;}
div[data-testid="stSegmentedControl"] button *, div[data-testid="stButtonGroup"] button * {color:var(--cream) !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"], div[data-testid="stButtonGroup"] button[aria-checked="true"],
div[data-testid="stButtonGroup"] button[kind*="Active"] {
  background:linear-gradient(180deg,#ffc933,#ff9a00) !important; box-shadow:0 1px 0 #0d0804, 0 0 18px #ffb00088; transform:translateY(3px);}
div[data-testid="stSegmentedControl"] button[aria-checked="true"] *, div[data-testid="stButtonGroup"] button[aria-checked="true"] *,
div[data-testid="stButtonGroup"] button[kind*="Active"] * {color:#1b110a !important;}
/* buttons */
.stButton > button, .stDownloadButton > button {border-radius:4px; border:2px solid #0d0804; background:linear-gradient(180deg,#4a2f1a,#33200f);
  box-shadow:0 3px 0 #0d0804; text-align:left; justify-content:flex-start; transition:transform .08s, box-shadow .08s;}
.stButton > button *, .stDownloadButton > button * {color:var(--cream) !important;}
.stButton > button:hover {border-color:var(--amber); background:linear-gradient(180deg,#5a3a20,#3d2714);}
.stButton > button:active {transform:translateY(3px); box-shadow:0 0 0 #0d0804;}
div[data-testid="stVerticalBlockBorderWrapper"] {border-radius:6px; border:2px solid var(--line) !important; background:#22150c;}
hr {border-color:var(--line) !important;}
section[data-testid="stSidebar"] {background:linear-gradient(180deg,#2e1c10,#241509) !important; border-right:4px solid #0d0804;}
</style>
<div class="waves-brand">
  <svg class="waves-logo" viewBox="0 0 64 64">
    <line x1="18" y1="14" x2="40" y2="2" stroke="#f3e4c1" stroke-width="2.5" stroke-linecap="round"/>
    <rect x="4" y="14" width="56" height="42" rx="7" fill="#ff6a1f" stroke="#0d0804" stroke-width="3"/>
    <rect x="9" y="20" width="26" height="30" rx="4" fill="#3a2414" stroke="#0d0804" stroke-width="2"/>
    <g stroke="#ffb000" stroke-width="2"><line x1="14" y1="27" x2="30" y2="27"/><line x1="14" y1="33" x2="30" y2="33"/><line x1="14" y1="39" x2="30" y2="39"/><line x1="14" y1="45" x2="30" y2="45"/></g>
    <circle cx="47" cy="29" r="7" fill="#f3e4c1" stroke="#0d0804" stroke-width="2"/><line x1="47" y1="29" x2="47" y2="24" stroke="#0d0804" stroke-width="2"/>
    <circle cx="47" cy="45" r="4" fill="#ffb000" stroke="#0d0804" stroke-width="2"/>
  </svg>
  <div><div class="waves-title">WAVES</div><div class="waves-tag">★ radio from everywhere ★</div></div>
</div>
<div class="retro-stripe"></div>
"""
st.markdown(CSS, unsafe_allow_html=True)


def safe_img(container, url, width):
    """Let the browser load the image, so a dead logo URL can't crash the app."""
    if not url or not url.startswith(("http://", "https://")):
        return
    w = f"{width}px" if width else "100%"
    container.markdown(
        f'<img src="{html.escape(url, quote=True)}" referrerpolicy="no-referrer" loading="lazy" '
        f'style="width:{w};max-width:100%;border-radius:4px;border:2px solid #0d0804;object-fit:cover" alt="">',
        unsafe_allow_html=True)


def player_html(stream, name, logo, style):
    """Retro receiver-style audio player with an animated visualizer (runs in an iframe)."""
    return """
<style>
@import url('https://fonts.googleapis.com/css2?family=Space+Mono:wght@400;700&family=VT323&display=swap');
body{margin:0;background:transparent}
#rx{font-family:'Space Mono',monospace;color:#f3e4c1;padding:14px;border-radius:8px;border:3px solid #0d0804;
  background:repeating-linear-gradient(90deg,#00000000 0 5px,#0000001a 5px 6px),linear-gradient(180deg,#5a3a20,#3a2414);
  box-shadow:inset 0 0 0 2px #7b5230, 0 6px 0 #0d0804}
#top{display:flex;align-items:center;gap:14px;margin-bottom:12px}
#pp{flex:none;width:62px;height:62px;border-radius:50%;border:3px solid #0d0804;cursor:pointer;font-size:22px;color:#2b1a0f;
  background:radial-gradient(circle at 35% 30%,#ffe9a8,#d9a441 55%,#8a5a1a);box-shadow:0 4px 0 #0d0804, inset 0 -3px 6px #00000055}
#pp:active{transform:translateY(3px);box-shadow:0 1px 0 #0d0804}
#disp{flex:1;min-width:0;background:#120a05;border:3px solid #0d0804;border-radius:6px;padding:6px 12px;
  box-shadow:inset 0 0 14px #000, inset 0 0 0 1px #3a2414}
#st{font-family:'VT323',monospace;font-size:30px;line-height:1.05;color:#ffb000;text-shadow:0 0 8px #ff9a0099;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#sub{font-family:'VT323',monospace;font-size:19px;color:#c9a977;letter-spacing:.12em;text-transform:uppercase}
#volbox{flex:none;text-align:center;font-size:11px;letter-spacing:.15em;color:#f3e4c1}
#vol{width:100px;accent-color:#ffb000}
canvas{display:block;width:100%;height:170px;border-radius:6px;border:3px solid #0d0804;box-shadow:inset 0 0 12px #000}
</style>
<div id="rx">
 <div id="top">
  <button id="pp" aria-label="play">▶</button>
  <div id="disp"><div id="st">__NAME__</div><div id="sub">Press play to tune in</div></div>
  <div id="volbox">VOL<br><input id="vol" type="range" min="0" max="1" step="0.01" value="0.8"></div>
 </div>
 <canvas id="cv"></canvas>
 <audio id="au" preload="none" src="__STREAM__"></audio>
</div>
<script>
const au=document.getElementById('au'),pp=document.getElementById('pp'),cv=document.getElementById('cv'),
      sub=document.getElementById('sub'),vol=document.getElementById('vol'),ctx=cv.getContext('2d');
const STYLE="__STYLE__"; let amp=0,target=0,t=0,N=24,lv=new Array(N).fill(0),vl=0,vr=0;
function fit(){const r=window.devicePixelRatio||1;cv.width=cv.clientWidth*r;cv.height=cv.clientHeight*r;ctx.setTransform(r,0,0,r,0,0);}
fit(); addEventListener('resize',fit);
au.volume=.8; vol.oninput=()=>au.volume=vol.value;
pp.onclick=()=>{ if(au.paused){sub.textContent='Tuning…';au.play().catch(e=>sub.textContent='Cannot play ('+e.name+')');}
                 else{au.pause();} };
au.onplaying=()=>{pp.textContent='❚❚';sub.textContent='● On air';target=1};
au.onpause=()=>{pp.textContent='▶';sub.textContent='Paused';target=0};
au.onwaiting=()=>{sub.textContent='Buffering…'};
au.onerror=()=>{sub.textContent='Stream unavailable - try another';target=0;pp.textContent='▶'};
function scan(w,h){ctx.fillStyle='rgba(0,0,0,.18)';for(let y=0;y<h;y+=3)ctx.fillRect(0,y,w,1);}
function levels(){for(let i=0;i<N;i++){const v=(Math.sin(t*2.1+i*.45)+Math.sin(t*1.3+i*.21+1.7)+Math.sin(t*3.1+i*.9)*.6+2.6)/5.2;
  const beat=.65+.35*Math.max(0,Math.sin(t*2.6)); lv[i]+=((.04+v*beat*amp)-lv[i])*.3;}}
function leds(w,h){ctx.fillStyle='#0d0805';ctx.fillRect(0,0,w,h);const segs=14,sh=h/segs,cw=w/N;
  for(let i=0;i<N;i++){const lit=Math.round(lv[i]*segs);
    for(let j=0;j<segs;j++){const y=h-(j+1)*sh,f=j/segs;const c=f<.6?'93,255,122':f<.85?'255,210,63':'255,77,46';
      const on=j<lit;ctx.fillStyle=`rgba(${c},${on?1:.1})`;ctx.shadowColor=on?`rgb(${c})`:'transparent';ctx.shadowBlur=on?8:0;
      ctx.fillRect(i*cw+2,y+2,cw-4,sh-3);}}ctx.shadowBlur=0;}
function meter(x,y,w,h,val,label){ctx.save();ctx.beginPath();ctx.rect(x,y,w,h);ctx.clip();
  const g=ctx.createLinearGradient(0,y,0,y+h);g.addColorStop(0,'#fff1c9');g.addColorStop(1,'#e8c986');ctx.fillStyle=g;ctx.fillRect(x,y,w,h);
  const cx=x+w/2,cy=y+h*1.12,R=h*.95;
  for(let k=0;k<=10;k++){const a=Math.PI*(1.25+.5*k/10),r1=R*.8,r2=R*(k%5==0?.7:.74);
    ctx.strokeStyle=k>=7?'#c0301c':'#2b1a0f';ctx.lineWidth=k%5==0?3:1.5;ctx.beginPath();
    ctx.moveTo(cx+Math.cos(a)*r1,cy+Math.sin(a)*r1);ctx.lineTo(cx+Math.cos(a)*r2,cy+Math.sin(a)*r2);ctx.stroke();}
  ctx.strokeStyle='#c0301c';ctx.lineWidth=4;ctx.beginPath();ctx.arc(cx,cy,R*.84,Math.PI*(1.25+.35),Math.PI*1.75);ctx.stroke();
  ctx.fillStyle='#2b1a0f';ctx.font='bold 13px Space Mono';ctx.textAlign='center';ctx.fillText('VU  '+label,cx,y+h*.78);
  const a=Math.PI*(1.25+.5*val);ctx.strokeStyle='#1b110a';ctx.lineWidth=2.5;ctx.beginPath();
  ctx.moveTo(cx,cy);ctx.lineTo(cx+Math.cos(a)*R*.88,cy+Math.sin(a)*R*.88);ctx.stroke();ctx.restore();
  ctx.strokeStyle='#0d0804';ctx.lineWidth=3;ctx.strokeRect(x,y,w,h);}
function vu(w,h){ctx.fillStyle='#120a05';ctx.fillRect(0,0,w,h);
  const lo=(lv[1]+lv[3]+lv[5])/3,hi=(lv[14]+lv[17]+lv[20])/3;
  vl+=((.06+lo*1.5)-vl)*.18;vr+=((.06+hi*1.5)-vr)*.18;const pad=10,mw=(w-pad*3)/2;
  meter(pad,pad,mw,h-pad*2,Math.min(1,vl),'L');meter(pad*2+mw,pad,mw,h-pad*2,Math.min(1,vr),'R');}
function scope(w,h){ctx.fillStyle='#04100a';ctx.fillRect(0,0,w,h);ctx.strokeStyle='#0f3a1f';ctx.lineWidth=1;
  for(let x=0;x<=w;x+=w/10){ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,h);ctx.stroke();}
  for(let y=0;y<=h;y+=h/6){ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(w,y);ctx.stroke();}
  ctx.strokeStyle='#5dff7a';ctx.shadowColor='#5dff7a';ctx.shadowBlur=12;ctx.lineWidth=2.5;ctx.beginPath();
  for(let x=0;x<=w;x+=3){const p=x/w,y=h/2+(Math.sin(p*14+t*6)*.5+Math.sin(p*5-t*3)*.35+Math.sin(p*31+t*9)*.15)*h*.38*amp
        +(Math.random()-.5)*(2+amp*3);x?ctx.lineTo(x,y):ctx.moveTo(x,y);}ctx.stroke();ctx.shadowBlur=0;}
function draw(){t+=.035;amp+=(target-amp)*.06;const w=cv.clientWidth,h=cv.clientHeight;ctx.clearRect(0,0,w,h);levels();
  if(STYLE==='VU Meters')vu(w,h);else if(STYLE==='Scope')scope(w,h);else leds(w,h);
  scan(w,h);requestAnimationFrame(draw);}
draw();
</script>""".replace("__STREAM__", stream.replace(chr(34), "%22")).replace("__NAME__", name.replace("<", "&lt;")).replace("__STYLE__", style)


view = st.segmented_control("nav", ["Browse", "⭐ Favorites", "🕘 History"], default="Browse",
                            label_visibility="collapsed") or "Browse"


def reset_filters():
    for k, v in {"f_sources": ["Radio Browser", "SomaFM"], "f_q": "", "f_genres": [], "f_country": "",
                 "f_language": "", "f_codec": "", "f_bitrate": 0, "f_sort": "Most votes"}.items():
        st.session_state[k] = v


GENRE_PRESETS = ["rock", "pop", "jazz", "classical", "country", "hip hop", "electronic", "news", "talk", "oldies", "blues", "reggae"]

with st.sidebar:
    st.markdown("### 📻 Filters")
    viz = st.selectbox("Visualizer", ["LED Bars", "VU Meters", "Scope"])
    st.divider()
    if view == "Browse":
        st.button("↺ Reset filters", on_click=reset_filters)
        sources = st.multiselect("Sources", ["Radio Browser", "SomaFM"], default=["Radio Browser", "SomaFM"], key="f_sources")
        if not sources:
            sources = ["Radio Browser", "SomaFM"]  # nothing picked = search everywhere
        q = st.text_input("Station name contains", key="f_q")
        try:
            countries = [""] + rb_countries()
            all_tags = rb_tags()
            languages = [""] + rb_languages()
        except Exception as e:
            countries, all_tags, languages = [""], [], [""]
            st.warning(str(e))
        genres = st.multiselect("Genres (all must match)", sorted(set(GENRE_PRESETS + all_tags)),
                                help="Pick several to narrow results, e.g. rock + classic.", key="f_genres")
        country = st.selectbox("Country", countries, key="f_country")
        language = st.selectbox("Language", languages, key="f_language")
        codec = st.selectbox("Format", ["", "MP3", "AAC", "AAC+", "OGG"], format_func=lambda x: x or "Any", key="f_codec")
        min_bitrate = st.select_slider("Minimum bitrate (kbps)", [0, 64, 96, 128, 192, 256], value=0, key="f_bitrate")
        sort = st.selectbox("Sort by", list(SORTS), key="f_sort")
        limit = st.slider("Max Radio Browser results", 10, 200, 50, 10)
    elif view == "🕘 History":
        hq = st.text_input("Search history (artist, song, station)")
        st.caption(f"{len(st.session_state['history'])} songs logged (last {HIST_MAX} kept)")
        if st.session_state["history"]:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["time", "artist", "title", "album", "year", "station"])
            for e in st.session_state["history"]:
                w.writerow([e["time"], e["artist"], e["title"], e.get("album") or "", e.get("year") or "", e["station"]["name"]])
            st.download_button("Download CSV", buf.getvalue(), "radio_history.csv", "text/csv")
            if st.button("Clear history"):
                st.session_state["history"] = []
                save_history([])
                st.rerun()
    else:
        q = st.text_input("Search favorites")
        genres = st.multiselect("Genres", sorted({t.strip().lower() for f in st.session_state["favs"].values()
                                                  for t in f.get("tags", "").split(",") if t.strip()}))
        st.caption(f"{len(st.session_state['favs'])} saved")

if view == "🕘 History":
    st.subheader("Recently played songs")
    items = st.session_state["history"]
    if hq:
        items = [e for e in items if hq.lower() in f"{e['artist']} {e['title']} {e['station']['name']}".lower()]
    if not items:
        st.info("Nothing here yet. Songs are logged while a station is playing and the app is open.")
    for n, e in enumerate(items):
        c1, c2, c3 = st.columns([1, 6, 2])
        if e.get("art"):
            safe_img(c1, e["art"], 64)
        c2.markdown(f"**{e['title']}** · {e['artist']}  \n"
                    f"{' · '.join(x for x in [e.get('album'), e.get('year')] if x)}  \n"
                    f"_{e['station']['name']} · {e['time']}_")
        if c3.button("▶ Tune in", key=f"h{n}"):
            st.session_state["pick"] = fav_key(e["station"])
            st.session_state["jump"] = e["station"]
            st.toast("Switch the view to Browse or Favorites to play it.")
    st.stop()

stations = []
if view == "⭐ Favorites":
    stations = list(st.session_state["favs"].values())
    if q:
        stations = [s for s in stations if q.lower() in s["name"].lower()]
    if genres:
        stations = [s for s in stations if all(g in s.get("tags", "").lower() for g in genres)]
else:
    try:
        if "Radio Browser" in sources:
            stations += rb_search(q, country, tuple(genres), language, codec, min_bitrate, sort, limit)
    except Exception as e:
        st.sidebar.error(f"Radio Browser: {e}")
    try:
        if "SomaFM" in sources and not language and (not country or country == "The United States Of America"):
            soma = somafm_stations()
            if q:
                soma = [s for s in soma if q.lower() in s["name"].lower()]
            soma = [s for s in soma if all(g in s["tags"].lower() for g in genres)]
            if codec and codec != "MP3":
                soma = []
            soma = [s for s in soma if s["bitrate"] >= min_bitrate]
            stations += soma
    except Exception as e:
        st.sidebar.error(f"SomaFM: {e}")

jump = st.session_state.get("jump")
if jump and fav_key(jump) not in {fav_key(x) for x in stations}:
    stations.insert(0, jump)

if not stations:
    st.info("No stations match these filters. Try removing a genre, country or language, or press ↺ Reset filters in the sidebar." if view == "Browse"
            else "No favorites yet. Browse stations and tap ☆ Save on one you like.")
    st.stop()

if st.session_state.get("pick") not in {fav_key(s) for s in stations}:
    st.session_state["pick"] = fav_key(stations[0])
station = next(s for s in stations if fav_key(s) == st.session_state["pick"])

left, right = st.columns([2, 3], gap="large")

with left:
    st.subheader(f"Stations ({len(stations)})")
    with st.container(height=560):
        for s in stations:
            c1, c2 = st.columns([1, 6])
            if s["logo"]:
                safe_img(c1, s["logo"], 36)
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

    st.markdown(f"### 🎵 {title}")
    st.markdown(f"**{artist}**")

    itu = itunes_lookup(artist, title)
    mb = musicbrainz_info(artist, title)
    art = itu.get("art") or mb.get("art")
    year = mb.get("year") or itu.get("year")
    album = itu.get("album") or mb.get("album") or album_hint

    log_song(station, artist, title, art, year, album)

    c1, c2 = st.columns([1, 1.4])
    with c1:
        if art:
            safe_img(st, art, None)
        else:
            st.caption("No album art found.")
    with c2:
        st.markdown(f"**Album:** {album or '—'}")
        st.markdown(f"**Year released:** {year or '—'}")
        if itu.get("genre"):
            st.markdown(f"**Genre:** {itu['genre']}")
        if itu.get("link"):
            st.markdown(f"[Open in Apple Music]({itu['link']})")

    st.divider()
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


with right:
    h1, h2 = st.columns([1, 5])
    if station["logo"]:
        safe_img(h1, station["logo"], 64)
    h2.subheader(station["name"])
    h2.caption(" · ".join(x for x in [station["country"], station["tags"][:60], station["codec"],
                                      f"{station['bitrate']} kbps" if station["bitrate"] else ""] if x))
    is_fav = fav_key(station) in st.session_state["favs"]
    st.button("⭐ Saved - click to remove" if is_fav else "☆ Save to favorites",
              on_click=toggle_fav, args=(station,), key="favbtn")
    components.html(player_html(station["stream"], station["name"], station["logo"], viz), height=330)
    with st.expander("Player not working? Use the basic player"):
        st.audio(station["stream"])
    if station.get("desc"):
        st.caption(station["desc"])
    if station["stream"].startswith("http://"):
        st.warning("This stream is plain HTTP. If the app is hosted on HTTPS (e.g. Streamlit Cloud), "
                   "browsers may block it. It will work when running locally.")
    if station["homepage"]:
        st.markdown(f"[Station website]({station['homepage']})")
    st.divider()
    now_playing(station)
