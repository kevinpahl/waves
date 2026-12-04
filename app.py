"""Waves - public radio explorer (Streamlit).

Stations : Radio Browser (radio-browser.info) + SomaFM
Now playing : ICY stream metadata / SomaFM songs API
Art & info : iTunes Search, MusicBrainz, Cover Art Archive, Wikipedia
All APIs used are free and need no API key.
"""
import re
import json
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
#MainMenu, footer {visibility:hidden;}
header[data-testid="stHeader"] {background:transparent;}
.stApp {background: radial-gradient(1200px 600px at 10% -10%, #1b2a6b88 0%, transparent 60%),
        radial-gradient(900px 500px at 100% 0%, #0e749066 0%, transparent 55%), #070b1a;}
.block-container {padding-top: 3rem; max-width: 1400px;}
/* readable text everywhere, regardless of Streamlit theme */
.stApp, .stApp p, .stApp span, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3, .stApp h4,
[data-testid="stWidgetLabel"] *, [data-testid="stMarkdownContainer"] * {color:#e6ecff;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * {color:#8fa0d6 !important;}
a {color:#67e8f9 !important;}
.waves-title {color:transparent !important;}
.waves-tag {color:#8fa0d6 !important;}
/* inputs */
[data-baseweb="select"] > div, [data-baseweb="input"], [data-baseweb="base-input"], input, textarea {
  background:#0d1430 !important; color:#e6ecff !important; border-color:#2a3668 !important;}
[data-baseweb="select"] *, [data-baseweb="input"] * {color:#e6ecff !important;}
[data-baseweb="select"] svg {fill:#e6ecff !important;}
[data-baseweb="popover"], [data-baseweb="popover"] > div, [data-baseweb="menu"], ul[role="listbox"] {
  background:#0d1430 !important;}
[data-baseweb="popover"] li, [data-baseweb="popover"] li * {color:#e6ecff !important; background:transparent !important;}
[data-baseweb="popover"] li:hover, [data-baseweb="popover"] li[aria-selected="true"] {background:#1b2a6b !important;}
[data-testid="stAlert"] {background:#101733 !important; border:1px solid #2a3668; border-radius:12px;}
[data-testid="stAlert"] * {color:#e6ecff !important;}
[data-testid="stExpander"] {border:1px solid #1f2a55; border-radius:12px; background:#0b1128;}
.waves-brand {display:flex; align-items:center; gap:14px; margin-bottom:.6rem;}
.waves-logo {width:46px; height:46px;}
.waves-title {font-size:2.6rem; font-weight:800; letter-spacing:.04em; line-height:1;
  background:linear-gradient(90deg,#22d3ee,#818cf8 55%,#f472b6); -webkit-background-clip:text;
  -webkit-text-fill-color:transparent;}
.waves-tag {font-size:.85rem; letter-spacing:.25em; text-transform:uppercase; margin-top:4px;}
/* nav pills */
div[data-testid="stSegmentedControl"] button, div[data-testid="stButtonGroup"] button {
  border-radius:999px !important; padding:.45rem 1.2rem !important; font-weight:600;
  border:1px solid #2a3668 !important; background:#0d1430 !important;}
div[data-testid="stSegmentedControl"] button *, div[data-testid="stButtonGroup"] button * {color:#e6ecff !important;}
div[data-testid="stSegmentedControl"] button[aria-checked="true"], div[data-testid="stButtonGroup"] button[aria-checked="true"],
div[data-testid="stButtonGroup"] button[kind*="Active"] {
  background:linear-gradient(90deg,#0891b2,#6366f1) !important; border-color:transparent !important;}
/* buttons */
.stButton > button, .stDownloadButton > button {border-radius:12px; border:1px solid #1f2a55; background:#0d1430;
  transition:all .15s; text-align:left; justify-content:flex-start;}
.stButton > button *, .stDownloadButton > button * {color:#e6ecff !important;}
.stButton > button:hover {border-color:#22d3ee; transform:translateX(3px); background:#121b44;}
div[data-testid="stVerticalBlockBorderWrapper"] {border-radius:16px; border-color:#1f2a55 !important;}
img {border-radius:12px;}
hr {border-color:#1f2a55 !important;}
section[data-testid="stSidebar"] {background:#0a1026 !important; border-right:1px solid #1f2a55;}
</style>
<div class="waves-brand">
  <svg class="waves-logo" viewBox="0 0 64 64" fill="none" stroke-linecap="round" stroke-width="5">
    <defs><linearGradient id="g" x1="0" x2="1"><stop offset="0" stop-color="#22d3ee"/><stop offset="1" stop-color="#f472b6"/></linearGradient></defs>
    <path d="M6 22c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)"/>
    <path d="M6 34c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".75"/>
    <path d="M6 46c8-10 14 10 26 0s18 10 26 0" stroke="url(#g)" opacity=".5"/>
  </svg>
  <div><div class="waves-title">WAVES</div><div class="waves-tag">radio from everywhere</div></div>
</div>
"""
st.markdown(CSS, unsafe_allow_html=True)


def player_html(stream, name, logo, style):
    """Custom audio player with an animated visualizer (runs in an iframe)."""
    return """
<div id="wrap" style="font-family:system-ui,sans-serif;color:#e6ecff">
 <div style="display:flex;align-items:center;gap:14px;margin-bottom:10px">
  <button id="pp" aria-label="play" style="width:56px;height:56px;border-radius:50%;border:0;cursor:pointer;
    background:linear-gradient(135deg,#22d3ee,#6366f1);color:#fff;font-size:22px;box-shadow:0 0 24px #22d3ee66">▶</button>
  <div style="flex:1;min-width:0"><div id="st" style="font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">__NAME__</div>
   <div id="sub" style="font-size:12px;color:#8fa0d6">Press play to tune in</div></div>
  <span style="font-size:14px">🔈</span><input id="vol" type="range" min="0" max="1" step="0.01" value="0.8" style="width:110px;accent-color:#22d3ee">
 </div>
 <canvas id="cv" style="width:100%;height:150px;border-radius:14px;background:linear-gradient(180deg,#0b1128,#0a0f24);
   border:1px solid #1f2a55"></canvas>
 <audio id="au" preload="none" src="__STREAM__"></audio>
</div>
<script>
const au=document.getElementById('au'),pp=document.getElementById('pp'),cv=document.getElementById('cv'),
      sub=document.getElementById('sub'),vol=document.getElementById('vol'),ctx=cv.getContext('2d');
const STYLE="__STYLE__"; let amp=0, target=0, t=0, N=48, lv=new Array(N).fill(0);
function fit(){const r=window.devicePixelRatio||1;cv.width=cv.clientWidth*r;cv.height=cv.clientHeight*r;ctx.setTransform(r,0,0,r,0,0);}
fit(); addEventListener('resize',fit);
au.volume=.8; vol.oninput=()=>au.volume=vol.value;
pp.onclick=()=>{ if(au.paused){sub.textContent='Connecting…';au.play().catch(e=>sub.textContent='Could not play this stream ('+e.name+')');}
                 else{au.pause();} };
au.onplaying=()=>{pp.textContent='❚❚';sub.textContent='Live now';target=1};
au.onpause=()=>{pp.textContent='▶';sub.textContent='Paused';target=0};
au.onwaiting=()=>{sub.textContent='Buffering…'};
au.onerror=()=>{sub.textContent='Stream unavailable. Try another station.';target=0;pp.textContent='▶'};
function grad(w){const g=ctx.createLinearGradient(0,0,w,0);g.addColorStop(0,'#22d3ee');g.addColorStop(.55,'#818cf8');g.addColorStop(1,'#f472b6');return g;}
function draw(){
  t+=.035; amp+=(target-amp)*.06;
  const w=cv.clientWidth,h=cv.clientHeight; ctx.clearRect(0,0,w,h); const g=grad(w);
  for(let i=0;i<N;i++){ const x=i/N;
    const v=(Math.sin(t*2.1+i*.45)+Math.sin(t*1.3+i*.21+1.7)+Math.sin(t*3.1+i*.9)*.6+2.6)/5.2;
    const beat=.65+.35*Math.max(0,Math.sin(t*2.6));
    lv[i]+=((.08+v*beat*amp)-lv[i])*.25; }
  ctx.shadowColor='#22d3ee';ctx.shadowBlur=12;
  if(STYLE==='Bars'){ const bw=w/N; ctx.fillStyle=g;
    for(let i=0;i<N;i++){const bh=lv[i]*h*.9; ctx.beginPath();ctx.roundRect(i*bw+2,h-bh,bw-4,bh,4);ctx.fill();}
  } else if(STYLE==='Wave'){ ctx.lineWidth=3;
    for(let k=0;k<3;k++){ ctx.strokeStyle=g; ctx.globalAlpha=1-k*.3; ctx.beginPath();
      for(let x=0;x<=w;x+=4){ const p=x/w, y=h/2+Math.sin(p*10+t*(2+k)+k)*h*.32*(.1+amp*.9)*(.5+.5*Math.sin(p*3+t))+k*6;
        x?ctx.lineTo(x,y):ctx.moveTo(x,y);} ctx.stroke(); } ctx.globalAlpha=1;
  } else { const cx=w/2,cy=h/2,r0=Math.min(w,h)*.22; ctx.lineWidth=3; ctx.strokeStyle=g;
    for(let i=0;i<N*2;i++){const a=i/(N*2)*Math.PI*2, l=lv[i%N]*Math.min(w,h)*.3+4;
      ctx.beginPath();ctx.moveTo(cx+Math.cos(a)*r0,cy+Math.sin(a)*r0);ctx.lineTo(cx+Math.cos(a)*(r0+l),cy+Math.sin(a)*(r0+l));ctx.stroke();}
  }
  requestAnimationFrame(draw);
}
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
    st.markdown("### 🌊 Filters")
    viz = st.selectbox("Visualizer", ["Bars", "Wave", "Circle"])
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
            c1.image(e["art"], width=64)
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
                c1.image(s["logo"], width=36)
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
            st.image(art, use_container_width=True)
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
        h1.image(station["logo"], width=64)
    h2.subheader(station["name"])
    h2.caption(" · ".join(x for x in [station["country"], station["tags"][:60], station["codec"],
                                      f"{station['bitrate']} kbps" if station["bitrate"] else ""] if x))
    is_fav = fav_key(station) in st.session_state["favs"]
    st.button("⭐ Saved - click to remove" if is_fav else "☆ Save to favorites",
              on_click=toggle_fav, args=(station,), key="favbtn")
    components.html(player_html(station["stream"], station["name"], station["logo"], viz), height=250)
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
