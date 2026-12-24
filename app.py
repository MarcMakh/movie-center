#!/usr/bin/env python3
"""Movie Center — local movie & TV library/launcher. Sibling of Game Center / Emu Center.

Scans movie folders (flat films, franchise folders, season dirs, scene releases),
splits everything into Movies and Shows with per-episode tracking, and pulls art
and info with no API keys: TVmaze for shows (poster, rating, genres, episode
guide), IMDb's public suggestion endpoint for movie posters, IMDb's public
ratings dataset for real IMDb scores, and Wikipedia for plots.
Serves the launcher UI at http://127.0.0.1:8132
"""
import ctypes
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if getattr(sys, "frozen", False):
    RES_DIR = Path(sys._MEIPASS)                    # bundled read-only assets
    APP_DIR = Path(sys.executable).resolve().parent  # writable, next to the exe
else:
    RES_DIR = APP_DIR = Path(__file__).resolve().parent
DATA_FILE = APP_DIR / "library.json"
COVERS_DIR = APP_DIR / "covers"
CACHE_DIR = APP_DIR / "cache"
HTML_FILE = RES_DIR / "index.html"
ICON_FILE = RES_DIR / "movie-clap.ico"
PORT = 8132
UA = {"User-Agent": "Mozilla/5.0 (MovieCenter local library)"}
CREATE_NO_WINDOW = 0x08000000

LOCK = threading.Lock()
DIALOG_LOCK = threading.Lock()  # one native picker dialog at a time
SCAN = {"scanning": False, "stage": "", "done": 0, "total": 0}
db = {"folders": [], "items": {}}

DEFAULT_FOLDERS = [r"F:\Movies"]

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".webm",
              ".mpg", ".mpeg", ".ts", ".flv"}
SKIP_DIRS = {"screens", "screenshots", "extras", "featurettes", "sample",
             "samples", "subs", "subtitles", "proof", "covers", "artwork"}
MIN_SIZE = 15 * 1024 * 1024   # skip stubs/samples under 15 MB

# ---------------------------------------------------------------- storage

def load_db():
    global db
    if DATA_FILE.exists():
        try:
            db = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    db.setdefault("folders", [])
    db.setdefault("items", {})
    db.setdefault("queue", [])
    db.setdefault("qi", 0)
    db.setdefault("playlists", [])
    if not db.get("seeded"):
        db["seeded"] = True
        for f in DEFAULT_FOLDERS:
            if Path(f).is_dir() and f not in db["folders"]:
                db["folders"].append(f)

def save_db():
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=1), encoding="utf-8")
    for delay in (0.1, 0.3, 0.6, 1.2):
        try:
            tmp.replace(DATA_FILE)
            return
        except PermissionError:
            time.sleep(delay)  # cloud sync can briefly lock the file
    tmp.replace(DATA_FILE)

# ---------------------------------------------------------------- parsing

def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())

def item_id(kind, key):
    return hashlib.md5(f"{kind}:{key}".encode()).hexdigest()[:12]

# S01E01 / s02ep1 / S01.E01 / S07X01 / 1x01 / Season 1 Episode 2 / Book 2 Chapter 7
EP_PATS = [
    re.compile(r"\bs\s?(\d{1,2})[\s._-]*(?:e|ep|episode|x)[\s._-]*(\d{1,3})\b", re.I),
    re.compile(r"\b(\d{1,2})x(\d{2,3})\b", re.I),
    re.compile(r"\bseason[\s._-]*(\d{1,2})[\s._-]*(?:episode|ep|e)[\s._-]*(\d{1,3})\b", re.I),
    re.compile(r"\bbook[\s._-]*(\d{1,2})\b.{0,24}?\bchapter[\s._-]*(\d{1,3})\b", re.I),
]
# "Episode 01" / "Episode - 1" / "Ep 12" with no season → season 1
EP_ONLY = re.compile(r"\bep(?:isode)?\.?[\s._-]*-?[\s._-]*(\d{1,3})\b", re.I)
# "Season 5" / "S05" in a folder name; not ranges like "S01-S10" or "Season 1-6"
SEASON_MARK = re.compile(r"(?<![\w-])s(?:eason)?[\s._-]*(\d{1,2})\b(?!\s*-\s*s?\d)", re.I)

QUALITY_NOISE = re.compile(
    r"\b(1080p|2160p|720p|576p|480p|360p|4k|uhd|bluray|blu-?ray|brrip|bdrip|blurip"
    r"|re-?blurip|webrip|re-?webrip|web-?dl|hdtv|dvdrip|dvd|hdrip|camrip|x-?26[45]"
    r"|h-?26[45]|hevc|avc|xvid|divx|10-?bit|8-?bit|[2678]ch|dd[p+]?[257]?[ .]?[01]?"
    r"|aac([ .]?[2579])?([ .]?[01])?|ac-?3|eac-?3|dts(-?hd)?([ .-]?ma)?|atmos|truehd|remux|proper"
    r"|repack|internal|limited|unrated|imax|hdr10\+?|hdr|dolby[ .]?vision|dv"
    r"|multi(sub)?|dual[ .]?audio|dualaudio|eng?[ .]?subs?|subbed|dubbed|sub[ .]?ita"
    r"|amzn|nf|dsnp|hulu|hmax|web|rip|reenc|mixed|extended|remastered|theatrical"
    r"|directors?[ .]?cut|final[ .]?cut|collectors?[ .]?edition|special[ .]?edition"
    r"|anniversary[ .]?edition|ultimate[ .]?edition|edition|original|v\d+"
    r"|complete([ .]?(series|collection|set))?"
    r"|rarbg|eztv([ .]?re)?|yify|yts([ .]?\w{1,4})?|etrg|ettv|shaanig|lumi|silence"
    r"|galaxytv|galaxy|tgx|psa|tigole|qxr|joy|ntb|minx|kotuwa|laxus|fgt|evo|sparks"
    r"|geckos|drones|deflate|ntg|cm|khz|kbps|bit)\b", re.I)
AUDIO_CH = re.compile(r"\b[257][ .][01]\b")             # 5.1 / 7.1 / 2.0 audio tags
COUNTRY_TAGS = {"US", "UK", "AU", "CA", "NZ", "JP", "FR"}
LEAD_IDX = re.compile(r"^\d{1,3}\s*[-–.)]\s+")           # "1. Title" / "12 - Title"
LEAD_DEC = re.compile(r"^\d{1,3}\.\d\s+")                 # "0.1 The Hobbit ..."
LEAD_ZIDX = re.compile(r"^0\d\s+")                        # "01 Star Wars ..."
LEAD_CODE = re.compile(r"^\d{4,}[A-Za-z]{2,5}\s+")        # "010144DVD Title"
TAIL_CODE = re.compile(r"(\s+(MM|LT|SS|DVD|BR))+$")       # Looney Tunes disc codes
YEAR_MIN, YEAR_MAX = 1920, 2028

def clean_title(raw, want_year=True):
    """Human title (and year) out of a filename fragment. Returns (title, year|None)."""
    s = raw.replace("_", " ")
    if s.count(".") >= 2 and s.count(".") > s.count(" "):
        s = s.replace(".", " ")                           # scene dots → spaces
    year = None
    def paren(m):
        nonlocal year
        inner = m.group(1).strip()
        ym = re.fullmatch(r"(19|20)\d{2}", inner)
        if ym and YEAR_MIN <= int(inner) <= YEAR_MAX:
            year = int(inner)
            return " "
        if inner.upper() in COUNTRY_TAGS:
            return f" ({inner.upper()}) "
        return " "
    s = re.sub(r"\[[^\]]*\]", " ", s)                     # [tags] are always junk
    s = re.sub(r"\(([^)]*)\)", paren, s)
    s = LEAD_CODE.sub("", s)
    s = LEAD_DEC.sub("", s)
    s = LEAD_IDX.sub("", s)
    s = LEAD_ZIDX.sub("", s)
    had_noise = bool(QUALITY_NOISE.search(s))
    s = QUALITY_NOISE.sub(" ", s)
    s = AUDIO_CH.sub(" ", s)
    s = re.sub(r"\bs\d{1,2}\s?m\d{1,2}\b", " ", s, flags=re.I)  # "S05M01" DVD-movie tag
    s = re.sub(r"\s+", " ", s).strip(" -–_.·,")
    s = TAIL_CODE.sub("", s)
    s = re.sub(r"\s+-\w*\d\w*$", "", s)          # "-GalaxyRG265" release groups
    s = re.sub(r"\s+-[A-Z]{2,6}$", "", s)        # "-CPG"
    s = re.sub(r"\s+-\s+[A-Z0-9]{2,6}$", "", s)  # "- CODY" / "- FIX"
    if want_year:
        m = re.search(r"\s\(?((19|20)\d{2})\)?$", s)
        if m and YEAR_MIN <= int(m.group(1)) <= YEAR_MAX and s[:m.start()].strip():
            year = year or int(m.group(1))
            s = s[:m.start()].strip(" -–_.")
    # leftover release-group orphan: junk was stripped and 1-2 cryptic tokens remain
    if had_noise and s and len(s.split()) <= 2 and not re.search(r"[aeiou]", s, re.I):
        s = ""
    return s, year

def ep_title(fragment, show=""):
    """Episode name from what follows the SxxEyy marker (may be pure junk)."""
    segs = [p for p in re.split(r"\s+-\s+", fragment.replace(".", " ")) if p.strip()]
    keep = []
    for seg in segs:
        t, _ = clean_title(seg, want_year=False)
        if t and not (show and match_score(show, t) >= 70):
            keep.append(t)
    return keep[0] if keep else ""

def ep_match(stem):
    """Earliest marker in the name wins (crossover titles mention other episodes)."""
    hits = [m for m in (p.search(stem) for p in EP_PATS) if m]
    if not hits:
        return None
    m = min(hits, key=lambda m: m.start())
    return int(m.group(1)), int(m.group(2)), m

def scan_root(root, out):
    base = Path(root)
    for cur, dirs, files in os.walk(root):
        if len(Path(cur).parts) - len(base.parts) >= 6:
            dirs[:] = []
        dirs[:] = [d for d in dirs if norm(d) not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            if f.startswith("."):
                continue
            p = Path(cur) / f
            if p.suffix.lower() not in VIDEO_EXTS:
                continue
            if re.search(r"\b(sample|trailer)\b", p.stem, re.I):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            if size < MIN_SIZE:
                continue
            out.append((base, p, size))

def show_from_dirs(dir_names, collection):
    """Best show name from the folder chain when the filename doesn't say."""
    for i in range(len(dir_names) - 1, -1, -1):
        m = SEASON_MARK.search(dir_names[i])
        if m:
            pre, _ = clean_title(dir_names[i][:m.start()])
            if pre:
                return pre
            if i > 0 and not SEASON_MARK.search(dir_names[i - 1]):
                up, _ = clean_title(dir_names[i - 1])
                if up:
                    return up
            return collection
    if dir_names:
        t, _ = clean_title(dir_names[-1])
        if t:
            return t
    return collection

def season_from_dirs(dir_names):
    for d in reversed(dir_names):
        m = SEASON_MARK.search(d)
        if m:
            return int(m.group(1))
    return None

def ep_key(season, num, fname):
    return hashlib.md5(f"{season}:{num}:{fname.lower()}".encode()).hexdigest()[:10]

TAIL_SHOW = re.compile(r"\s+(book|vol|volume|part|season)$", re.I)

def show_key(name):
    """Grouping key: 'Marvel's Daredevil'/'Daredevil' and ordinal-season variants meet."""
    k = norm(name)
    for pre in ("the", "marvels"):
        if k.startswith(pre) and len(k) > len(pre) + 3:
            k = k[len(pre):]
    k2 = re.sub(r"\d+(st|nd|rd|th)season$", "", k)
    return k2 or k or norm(name)

def initials(name):
    ws = re.findall(r"[A-Za-z0-9]+", name)
    return "".join(w[0].lower() for w in ws) if len(ws) >= 2 else ""

def pick_name(counter):
    """Most common nicely-cased variant; ALL-CAPS acronyms lose to full names."""
    def nice(n):
        return n != n.lower() and n != n.upper()
    name = max(counter.items(), key=lambda kv: (nice(kv[0]), kv[1]))[0]
    if name == name.lower():
        name = re.sub(r"\b[a-z]", lambda m: m.group(0).upper(), name)
    return name

def find_items():
    files = []
    for root in db["folders"]:
        rp = Path(root)
        if rp.is_dir():
            scan_root(rp, files)
    movies, shows = {}, {}

    def add_ep(name, collection, year, season, num, etitle, p, size):
        sh = shows.setdefault(show_key(name), {"names": Counter(), "colls": Counter(),
                                               "years": Counter(), "eps": []})
        sh["names"][name] += 1
        sh["colls"][collection] += 1
        if year:
            sh["years"][year] += 1
        sh["eps"].append({"s": season, "e": num, "t": etitle,
                          "path": str(p), "size": size})

    for base, p, size in files:
        rel = p.relative_to(base)
        dir_names = list(rel.parts[:-1])
        collection = dir_names[0] if dir_names else ""
        coll_title = clean_title(collection)[0] or collection
        stem = p.stem
        hit = ep_match(stem)
        if hit:
            season, num, m = hit
            name = year = None
            pre = stem[:m.start()]
            if pre.strip(" .-_·"):
                name, year = clean_title(pre)
                name = TAIL_SHOW.sub("", name)
            if not name:
                name = show_from_dirs(dir_names, coll_title)
            add_ep(name, collection, year, season, num,
                   ep_title(stem[m.end():], name), p, size)
            continue
        dsea = season_from_dirs(dir_names)
        monly = EP_ONLY.search(stem)
        if dsea is not None:
            lead = re.match(r"^\s*(\d{1,3})\b", stem)
            num = int(monly.group(1)) if monly else (int(lead.group(1)) if lead else None)
            name = show_from_dirs(dir_names, coll_title)
            add_ep(name, collection, None, dsea, num, ep_title(stem, name), p, size)
            continue
        if monly:
            pre = stem[:monly.start()]
            name = clean_title(pre)[0] if pre.strip(" .-_·") else ""
            if not name:
                name = show_from_dirs(dir_names, coll_title)
            add_ep(name, collection, None, 1, int(monly.group(1)),
                   ep_title(stem[monly.end():], name), p, size)
            continue
        # ---- movie
        title, year = clean_title(stem)
        if not title:
            title = stem
        mid = item_id("movie", f"{norm(title)}:{year or ''}")
        mv = movies.get(mid)
        if not mv:
            movies[mid] = {"id": mid, "type": "movie", "name": title, "year": year,
                           "collection": collection, "files": [str(p)], "size": size}
        else:
            mv["files"].append(str(p))
            mv["size"] += size

    # fold spin-off keys into their parent ("mushishizokushou" -> "mushishi") and
    # acronym groups into the full name ("sao" -> "swordartonline")
    def merge(src, dst):
        shows[dst]["names"] += shows[src]["names"]
        shows[dst]["colls"] += shows[src]["colls"]
        shows[dst]["years"] += shows[src]["years"]
        shows[dst]["eps"] += shows[src]["eps"]
        del shows[src]
    for key in sorted(list(shows), key=len, reverse=True):
        tgt = next((k for k in sorted(shows, key=len)
                    if k != key and len(k) >= 6 and key.startswith(k)), None)
        if tgt:
            merge(key, tgt)
    for key in list(shows):
        if key not in shows:
            continue
        tgt = next((k for k in shows if k != key and
                    initials(pick_name(shows[k]["names"])) == key), None)
        if tgt:
            merge(key, tgt)

    found = {}
    for mid, mv in movies.items():
        mv["files"].sort(key=lambda f: -Path(f).stat().st_size if Path(f).exists() else 0)
        mv["file"] = mv["files"][0]
        found[mid] = mv
    for key, sh in shows.items():
        sid = item_id("show", key)
        eps = sh["eps"]
        # assign numbers to unnumbered episodes: alphabetical order within a season
        for s in {e["s"] for e in eps}:
            blank = sorted((e for e in eps if e["s"] == s and e["e"] is None),
                           key=lambda e: Path(e["path"]).name.lower())
            taken = {e["e"] for e in eps if e["s"] == s and e["e"] is not None}
            n = 1
            for e in blank:
                while n in taken:
                    n += 1
                e["e"] = n
                taken.add(n)
                n += 1
        # same episode twice (rip + re-rip): named copy beats unnamed, then biggest;
        # distinct named parts sharing one number (multi-part specials) both stay
        by_se = {}
        for e in eps:
            by_se.setdefault((e["s"], e["e"]), []).append(e)
        eps = []
        for grp in by_se.values():
            named = {}
            for e in grp:
                if e["t"]:
                    tk = norm(e["t"])
                    if tk not in named or e["size"] > named[tk]["size"]:
                        named[tk] = e
            if named:
                eps += named.values()
            else:
                eps.append(max(grp, key=lambda e: e["size"]))
        for e in eps:
            e["k"] = ep_key(e["s"], e["e"], Path(e["path"]).name)
        eps.sort(key=lambda e: (e["s"] == 0, e["s"], e["e"], e["t"]))
        yr = sh["years"].most_common(1)[0][0] if sh["years"] else None
        found[sid] = {"id": sid, "type": "show", "name": pick_name(sh["names"]),
                      "year": yr, "collection": sh["colls"].most_common(1)[0][0],
                      "episodes": eps, "size": sum(e["size"] for e in eps)}
    return found

# ---------------------------------------------------------------- matching

def fetch_json(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))

ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
         "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13"}

def toks(s):
    s = s.replace("™", "").replace("®", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.replace("'", "").replace("’", "").replace("&", " and ").replace("+", " and ")
    out = []
    for w in re.sub(r"[^a-z0-9 ]", " ", s.lower()).split():
        w = ROMAN.get(w, w)
        if w == "the":
            continue
        out.append(w)
    return out

def match_score(query, candidate):
    qt, ct = toks(query), toks(candidate)
    if not qt or not ct:
        return 0
    if qt == ct:
        return 100
    # acronyms: "SAO" == "Sword Art Online"
    if len(ct) >= 2 and "".join(qt) == "".join(w[0] for w in ct):
        return 85
    if len(qt) >= 2 and "".join(ct) == "".join(w[0] for w in qt):
        return 85
    if ct[:len(qt)] == qt and not any(w.isdigit() for w in ct[len(qt):]):
        return 80
    if qt[:len(ct)] == ct and not any(w.isdigit() for w in qt[len(ct):]):
        return 70
    qs, cs = set(qt), set(ct)
    if qs <= cs:
        extra = cs - qs
        if not (extra and all(w.isdigit() for w in extra)):
            return 40 + 20 * len(qs) / len(cs)
    return 40 * len(qs & cs) / len(qs | cs)

def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()

# ---------------------------------------------------------------- TVmaze (shows)

def tvmaze_search(name):
    q = urllib.parse.quote_plus(name)
    return fetch_json(f"https://api.tvmaze.com/search/shows?q={q}")

def tvmaze_pick(name, year=None, eps=None):
    """Best TVmaze show id for a scanned name; country tag and year break ties,
    and near-ties (remakes) are settled by which guide covers our scanned episodes."""
    want_cc = None
    mcc = re.search(r"\((US|UK|AU|CA|NZ|JP|FR)\)", name, re.I)
    bare = name
    if mcc:
        want_cc = "GB" if mcc.group(1).upper() == "UK" else mcc.group(1).upper()
        bare = re.sub(r"\s*\((US|UK|AU|CA|NZ|JP|FR)\)", "", name, flags=re.I).strip()
    results = tvmaze_search(bare)
    scored = []
    for r in results[:10]:
        sh = r.get("show") or {}
        s = match_score(bare, sh.get("name") or "")
        cc = ((sh.get("network") or sh.get("webChannel") or {}).get("country") or {}).get("code")
        if want_cc and cc == want_cc:
            s += 25
        prem = (sh.get("premiered") or "")[:4]
        if year and prem.isdigit() and abs(int(prem) - year) <= 1:
            s += 20
        if s >= 50:
            scored.append((s, sh))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    top = [sh for s, sh in scored if s >= scored[0][0] - 15][:3]
    if len(top) == 1 or not eps:
        return top[0].get("id")
    want = set(list(eps)[:150])
    best, cov = top[0], -1.0
    for sh in top:
        try:
            guide = fetch_json(f"https://api.tvmaze.com/shows/{sh['id']}/episodes")
            have = {(e.get("season"), e.get("number")) for e in guide}
        except Exception:
            continue
        c = len(want & have) / max(len(want), 1)
        if c > cov:
            best, cov = sh, c
        time.sleep(0.25)
    return best.get("id")

def tvmaze_meta(show_id):
    d = fetch_json(f"https://api.tvmaze.com/shows/{show_id}?embed=episodes")
    guide = {}
    for e in d.get("_embedded", {}).get("episodes") or []:
        if e.get("season") is None or e.get("number") is None:
            continue
        guide[f"{e['season']}x{e['number']}"] = {
            "name": e.get("name") or "",
            "airdate": e.get("airdate") or "",
            "rating": (e.get("rating") or {}).get("average"),
        }
    img = d.get("image") or {}
    net = (d.get("network") or d.get("webChannel") or {}).get("name")
    return {
        "source": "tvmaze", "tvmaze_id": d["id"],
        "canon_name": d.get("name") or "",
        "description": strip_tags(d.get("summary")),
        "genres": d.get("genres") or [],
        "premiered": d.get("premiered") or "",
        "ended": d.get("ended") or "",
        "status": d.get("status") or "",
        "network": net or "",
        "runtime": d.get("averageRuntime") or d.get("runtime"),
        "imdb": (d.get("externals") or {}).get("imdb"),
        "rating_tvmaze": (d.get("rating") or {}).get("average"),
        "cover": img.get("original") or img.get("medium"),
        "url": d.get("url") or "",
        "epguide": guide,
    }

# ------------------------------------------------- IMDb suggestion (movies)

def imdb_suggest(query):
    q = re.sub(r"\s+", " ", query.strip())
    first = q[0].lower() if q and q[0].isalnum() and q[0].isascii() else "x"
    url = f"https://v2.sg.media-imdb.com/suggestion/{first}/{urllib.parse.quote(q)}.json"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode("utf-8")
    if not raw.lstrip().startswith("{"):                  # JSONP fallback
        raw = raw[raw.index("(") + 1:raw.rindex(")")]
    return json.loads(raw).get("d") or []

def imdb_img(url, width=400):
    if not url:
        return None
    return re.sub(r"\._V1_[^.]*\.jpg$", f"._V1_QL75_UX{width}_.jpg", url)

MOVIE_QS = ("feature", "TV movie", "video", "short", "TV special")
BTS_WORDS = {"stream", "story", "cast", "character", "characters", "scene", "scenes",
             "unlocked", "behind", "featurette", "making", "blooper", "bloopers",
             "trailer", "promo", "interview", "access", "premiere", "commentary"}

def imdb_pick(name, year=None):
    cands, seen = [], set()
    queries = ([f"{name} {year}", name] if year else [name])
    for i, q in enumerate(queries):
        if i:
            time.sleep(0.2)
        for c in imdb_suggest(q):
            cid = str(c.get("id", ""))
            if (cid.startswith("tt") and cid not in seen
                    and (c.get("q") in MOVIE_QS or c.get("q") is None)):
                seen.add(cid)
                cands.append(c)
    qt = toks(name)
    best, score = None, 0
    for c in cands[:20]:
        cl = c.get("l") or ""
        ct = toks(cl)
        s = match_score(name, cl)
        if len(ct) > len(qt):
            if ct[:len(qt)] == qt and set(ct[len(qt):]) & BTS_WORDS:
                s = 35            # "Insurgent Live Stream" and other extras
            elif ct[-len(qt):] == qt:
                s = max(s, 75)    # "The Divergent Series: Insurgent"
        cy = c.get("y")
        if year and cy:
            if abs(cy - year) <= 1:
                s += 30
            elif abs(cy - year) > 3:
                s -= 25
        if c.get("q") == "feature":
            s += 6
        elif c.get("q") in ("video", "TV special", "short"):
            s -= 5
        if c.get("i"):
            s += 3
        if s > score:
            best, score = c, s
    if not best or score < 50:
        return None
    return {"source": "imdb", "imdb": best["id"],
            "canon_name": best.get("l") or name, "myear": best.get("y"),
            "cover": imdb_img((best.get("i") or {}).get("imageUrl")),
            "url": f"https://www.imdb.com/title/{best['id']}/"}

# ------------------------------------------------------- Wikipedia (plots)

GENRE_WORDS = re.compile(
    r"\b(animated|animation|action|adventure|comedy|drama|horror|thriller|fantasy"
    r"|science.fiction|sci-fi|romance|romantic|crime|western|war|musical|music"
    r"|documentary|mystery|superhero|biographical|biopic|heist|spy|disaster"
    r"|slasher|noir|epic|family|sports?|dance|monster|zombie|vampire|martial.arts"
    r"|psychological|erotic|satire|parody|anthology|coming.of.age|christmas)\b", re.I)
GENRE_CANON = {"animated": "Animation", "sci fi": "Science Fiction",
               "science fiction": "Science Fiction", "romantic": "Romance",
               "biopic": "Biography", "biographical": "Biography", "sport": "Sports"}

WIKI_UA = {"User-Agent": "MovieCenter/1.0 (personal local media library)"}
WIKI_BLOCK = {"until": 0.0}   # 429 backoff — plots are retried on a later pass

def wiki_movie(name, year):
    """Plot + genres from Wikipedia. {} on transient errors (retried later);
    wiki_miss=True when the page genuinely isn't there (never retried)."""
    if time.time() < WIKI_BLOCK["until"]:
        return {}
    try:
        q = urllib.parse.quote_plus(f"{name} {year or ''} film".strip())
        d = fetch_json(f"https://en.wikipedia.org/w/rest.php/v1/search/page?q={q}&limit=3",
                       headers=WIKI_UA)
        page = next((pg for pg in d.get("pages") or []
                     if match_score(name, re.sub(r"\(.*?\)", "", pg.get("title") or "")) >= 50),
                    None)
        if not page:
            return {"wiki_miss": True}
        time.sleep(0.4)
        key = urllib.parse.quote(page["key"])
        s = fetch_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{key}",
                       headers=WIKI_UA)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            WIKI_BLOCK["until"] = time.time() + 600
        return {}
    except Exception:
        return {}
    extract = s.get("extract") or ""
    out = {"wiki_miss": True}
    if extract and "film" in extract[:300].lower():
        out = {"description": extract,
               "wiki_url": (s.get("content_urls") or {}).get("desktop", {}).get("page")}
        first = extract.split(". ")[0]
        genres, seen = [], set()
        for m in GENRE_WORDS.finditer(first):
            g = re.sub(r"[-.]", " ", m.group(0).lower())
            g = GENRE_CANON.get(g, g.title())
            if g not in seen:
                seen.add(g)
                genres.append(g)
        if genres:
            out["genres"] = genres[:3]
    return out

# ------------------------------------------------- IMDb ratings dataset

RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
RATINGS_TTL = 14 * 86400
_ratings = {"data": None, "loaded": 0}
_ratings_lock = threading.Lock()

def _ratings_file():
    f = CACHE_DIR / "title.ratings.tsv.gz"
    if not f.exists() or time.time() - f.stat().st_mtime > RATINGS_TTL:
        CACHE_DIR.mkdir(exist_ok=True)
        req = urllib.request.Request(RATINGS_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            tmp = f.with_suffix(".tmp")
            tmp.write_bytes(r.read())
            tmp.replace(f)
    return f

def imdb_ratings():
    """tconst -> (rating, votes) for titles with >=50 votes. Cached in RAM 1h."""
    with _ratings_lock:
        if _ratings["data"] is not None and time.time() - _ratings["loaded"] < 3600:
            return _ratings["data"]
        f = _ratings_file()
        data = {}
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            next(fh, None)
            for line in fh:
                try:
                    t, r, v = line.rstrip("\n").split("\t")
                    v = int(v)
                    if v >= 50:
                        data[t] = (float(r), v)
                except ValueError:
                    continue
        _ratings.update(data=data, loaded=time.time())
        return data

def drop_ratings_cache():
    with _ratings_lock:
        _ratings.update(data=None, loaded=0)

def fill_rating(meta):
    t = meta.get("imdb")
    if not t:
        return
    try:
        hit = imdb_ratings().get(t)
    except Exception:
        return
    if hit:
        meta["rating"], meta["votes"] = hit

# ---------------------------------------------------------------- meta glue

def fetch_meta(it, force_name=None):
    name = force_name or it["name"]
    err = False
    meta = None
    if it["type"] == "show":
        try:
            eps = {(e["s"], e["e"]) for e in it.get("episodes", [])}
            sid = tvmaze_pick(name, it.get("year"), eps)
            if sid:
                meta = tvmaze_meta(sid)
        except Exception:
            err = True
    else:
        try:
            meta = imdb_pick(name, it.get("year"))
        except Exception:
            err = True
        if meta:
            try:
                meta.update(wiki_movie(meta.get("canon_name") or name,
                                       meta.get("myear") or it.get("year")))
            except Exception:
                pass   # plot is a nice-to-have; never blocks the poster
    if meta:
        fill_rating(meta)
        it["meta"] = meta
        if not it.get("custom_cover"):
            it["cover"] = meta.get("cover")
        # adopt the canonical title ("SAO" -> "Sword Art Online") unless user-named
        if meta.get("canon_name") and not it.get("custom_name"):
            it["name"] = meta["canon_name"]
    if not err:
        it["meta_done"] = True

# ------------------------------------------------------- player / streaming

# Containers the WebView2 (Edge) engine can't demux — always external player.
EXT_ONLY = {".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts"}
VIDEO_CT = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
            ".mkv": "video/x-matroska", ".webm": "video/webm",
            ".avi": "video/x-msvideo", ".ts": "video/mp2t"}

MP4_V = {"avc1": "h264", "avc3": "h264", "hev1": "hevc", "hvc1": "hevc",
         "vp08": "vp8", "vp09": "vp9", "av01": "av1", "mp4v": "mpeg4",
         "xvid": "mpeg4", "divx": "mpeg4", "s263": "h263"}
MP4_A = {"mp4a": "aac", "ac-3": "ac3", "ec-3": "eac3", "dtsc": "dts",
         "dtsh": "dts", "dtsl": "dts", "dtse": "dts", "opus": "opus",
         "alac": "alac", "flac": "flac", "fLaC": "flac", ".mp3": "mp3",
         "mp3 ": "mp3", "twos": "pcm", "sowt": "pcm", "lpcm": "pcm"}

def mp4_codecs(path):
    """First video + audio codec from an MP4/M4V by walking its boxes."""
    v = a = None
    with open(path, "rb") as f:
        f.seek(0, 2)
        fsize = f.tell()
        def walk(start, end, depth):
            nonlocal v, a
            pos = start
            while pos + 8 <= end and (v is None or a is None):
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    return
                blen = int.from_bytes(hdr[:4], "big")
                typ = hdr[4:8]
                hlen = 8
                if blen == 1:
                    blen = int.from_bytes(f.read(8), "big")
                    hlen = 16
                elif blen == 0:
                    blen = end - pos
                if blen < hlen:
                    return
                if typ in (b"moov", b"trak", b"mdia", b"minf", b"stbl") and depth < 8:
                    walk(pos + hlen, min(pos + blen, end), depth + 1)
                elif typ == b"stsd":
                    f.seek(pos + hlen + 8)          # skip version/flags + count
                    entry = f.read(8)
                    if len(entry) == 8:
                        cc = entry[4:8].decode("latin1", "ignore")
                        if v is None and cc in MP4_V:
                            v = MP4_V[cc]
                        elif a is None and cc in MP4_A:
                            a = MP4_A[cc]
                pos += blen
        walk(0, fsize, 0)
    return v, a

MKV_CODEC = [("V_MPEG4/ISO/AVC", "h264"), ("V_MPEGH/ISO/HEVC", "hevc"),
             ("V_VP9", "vp9"), ("V_VP8", "vp8"), ("V_AV1", "av1"),
             ("V_MPEG4", "mpeg4"), ("V_MS/VFW", "mpeg4"),
             ("A_AAC", "aac"), ("A_EAC3", "eac3"), ("A_AC3", "ac3"),
             ("A_DTS", "dts"), ("A_TRUEHD", "truehd"), ("A_OPUS", "opus"),
             ("A_VORBIS", "vorbis"), ("A_FLAC", "flac"), ("A_MPEG/L3", "mp3"),
             ("A_PCM", "pcm")]

def _vint(f, keep_marker):
    first = f.read(1)
    if not first or first[0] == 0:
        return None
    b = first[0]
    ln, mask = 1, 0x80
    while not (b & mask):
        ln += 1
        mask >>= 1
    val = b if keep_marker else (b & (mask - 1))
    for _ in range(ln - 1):
        nb = f.read(1)
        if not nb:
            return None
        val = (val << 8) | nb[0]
    if not keep_marker and val == (1 << (7 * ln)) - 1:
        return -1                                     # "unknown size"
    return val

def mkv_codecs(path):
    """First video + audio CodecID from a Matroska/WebM file (EBML walk)."""
    v = a = None
    limit = 16 * 1024 * 1024
    with open(path, "rb") as f:
        def parse(end):
            nonlocal v, a
            while f.tell() < end and (v is None or a is None):
                if f.tell() > limit:
                    return
                eid = _vint(f, True)
                if eid is None:
                    return
                esz = _vint(f, False)
                if esz is None:
                    return
                pos = f.tell()
                if esz == -1:                          # unknown size: scan to bound
                    if eid in (0x18538067, 0x1654AE6B, 0xAE):
                        parse(end)
                    return
                if eid == 0x1F43B675:                  # Cluster: media data begins
                    return
                if eid in (0x18538067, 0x1654AE6B, 0xAE):  # Segment/Tracks/TrackEntry
                    parse(min(pos + esz, end))
                    f.seek(min(pos + esz, end))
                elif eid == 0x86:                      # CodecID
                    cid = f.read(min(esz, 64)).decode("latin1", "ignore")
                    for pre, name in MKV_CODEC:
                        if cid.startswith(pre):
                            if pre[0] == "V" and v is None:
                                v = name
                            elif pre[0] == "A" and a is None:
                                a = name
                            break
                    f.seek(pos + esz)
                else:
                    f.seek(pos + esz)
        f.seek(0, 2)
        fsize = f.tell()
        f.seek(0)
        parse(fsize)
    return v, a

def probe_codecs(path):
    try:
        ext = path.suffix.lower()
        if ext in (".mp4", ".m4v", ".mov"):
            return mp4_codecs(path)
        if ext in (".mkv", ".webm"):
            return mkv_codecs(path)
    except Exception:
        pass
    return None, None

# --- optional ffmpeg tier -------------------------------------------------
# Chromium plays h264/hevc video but refuses AC3/E-AC3/DTS audio, which is most
# of the .mkv library. When ffmpeg is present we copy the video untouched and
# transcode only the audio to AAC — cheap, and it keeps playback in-app.
FF = {"checked": False, "ffmpeg": None, "ffprobe": None}
BROWSER_V = {"h264", "hevc", "vp8", "vp9", "av1"}
BROWSER_A = {"aac", "mp3", "opus", "vorbis", "flac", "pcm", "alac"}

def ff_tools():
    if not FF["checked"]:
        FF["checked"] = True
        import shutil
        for name in ("ffmpeg", "ffprobe"):
            p = shutil.which(name)
            if not p:
                for base in (r"%ProgramFiles%\ffmpeg\bin", r"%LocalAppData%\Microsoft\WinGet\Links",
                             r"%UserProfile%\scoop\shims", r"C:\ffmpeg\bin"):
                    cand = Path(os.path.expandvars(base)) / f"{name}.exe"
                    if cand.is_file():
                        p = str(cand)
                        break
            FF[name] = p
    return FF["ffmpeg"], FF["ffprobe"]

def media_duration(path):
    _ff, probe = ff_tools()
    if not probe:
        return 0
    try:
        r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=20,
                           creationflags=CREATE_NO_WINDOW)
        return int(float((r.stdout or "0").strip() or 0))
    except Exception:
        return 0

def play_mode(path, v, a):
    """direct = stream the file as-is; transcode = remux audio; external = OS player."""
    if path.suffix.lower() in EXT_ONLY:
        return "external"
    if v is None and a is None:
        return "direct"                       # unprobed: let the engine try
    if v in BROWSER_V and a in BROWSER_A:
        return "direct"
    if v in BROWSER_V and ff_tools()[0]:
        return "transcode"                    # video is fine, only the audio isn't
    return "external"

def resolve_media(it, key):
    """(path, episode|None) for a queue entry."""
    if key and it["type"] == "show":
        ep = next((e for e in it["episodes"] if e["k"] == key), None)
        return (Path(ep["path"]), ep) if ep else (None, None)
    return (Path(it["file"]), None) if it.get("file") else (None, None)

_last_pos_save = [0.0]

def save_db_throttled():
    now = time.time()
    if now - _last_pos_save[0] >= 25:
        _last_pos_save[0] = now
        save_db()

# ---------------------------------------------------------------- scan job

def run_scan(refetch=False):
    SCAN.update(scanning=True, stage="Scanning folders…", done=0, total=0)
    try:
        while True:
            scan_once(refetch)
            refetch = False
            if not SCAN.pop("queued", False):
                break
    finally:
        SCAN.update(scanning=False, stage="", done=0, total=0)
        drop_ratings_cache()
    schedule_plot_retry()

# Wikipedia rate-limits bursts; plots trickle in via self-rescheduling passes
PLOT_RETRY = {"n": 0}

def missing_plots():
    return [it for it in db["items"].values()
            if it["type"] == "movie" and not it.get("missing") and it.get("meta")
            and not it["meta"].get("description") and not it["meta"].get("wiki_miss")]

def plot_pass():
    plots = missing_plots()
    if not plots or time.time() < WIKI_BLOCK["until"]:
        return 0
    SCAN.update(stage="Fetching plots…", done=0, total=len(plots))
    got = 0
    for i, it in enumerate(plots):
        if time.time() < WIKI_BLOCK["until"]:
            break                      # rate-limited: stop, a later pass resumes
        w = wiki_movie(it["meta"].get("canon_name") or it["name"],
                       it["meta"].get("myear") or it.get("year"))
        if w:
            it["meta"].update(w)
            got += 1
            with LOCK:
                save_db()
        SCAN["done"] = i + 1
        time.sleep(1.2)
    return got

def schedule_plot_retry():
    # Wikipedia 429s aggressively, so a pass only lands a handful before backing
    # off. Keep going as long as passes make progress; give up after 3 dry ones.
    if not missing_plots() or PLOT_RETRY["n"] >= 3:
        return
    delay = max(WIKI_BLOCK["until"] - time.time(), 0) + 45
    t = threading.Timer(delay, _plot_retry_job)
    t.daemon = True
    t.start()

def _plot_retry_job():
    if SCAN["scanning"]:
        return schedule_plot_retry()
    SCAN.update(scanning=True, stage="Fetching plots…", done=0, total=0)
    got = 0
    try:
        got = plot_pass()
    finally:
        SCAN.update(scanning=False, stage="", done=0, total=0)
    PLOT_RETRY["n"] = 0 if got else PLOT_RETRY["n"] + 1
    schedule_plot_retry()

def scan_once(refetch):
    SCAN.update(stage="Scanning folders…", done=0, total=0)
    found = find_items()
    with LOCK:
        # items whose id vanished (title re-parsed / renamed): their files now
        # belong to some new id — index them so stats can move over
        by_file = {}
        for it in db["items"].values():
            if it["id"] in found:
                continue
            files = it["files"] if it["type"] == "movie" else \
                [e["path"] for e in it.get("episodes", [])]
            for f in files:
                by_file.setdefault(f.lower(), it)
        for iid, it in found.items():
            old = db["items"].get(iid)
            if not old:
                it.update(added=time.time(), favorite=False, hidden=False,
                          playCount=0, lastPlayed=0, missing=False, watched=False,
                          meta=None, cover=None, meta_done=False)
                main = it["file"] if it["type"] == "movie" else it["episodes"][0]["path"]
                donor = by_file.get(main.lower())
                if donor and donor["type"] == it["type"]:
                    for k in ("favorite", "hidden", "playCount", "lastPlayed",
                              "added", "watched", "lastKey"):
                        if donor.get(k):
                            it[k] = donor[k]
                    if donor.get("custom_name"):
                        it["name"], it["custom_name"] = donor["name"], True
                    if donor.get("custom_cover") and donor.get("cover"):
                        cov = donor["cover"]
                        if cov.startswith("/covers/"):  # re-home the picked image file
                            src = COVERS_DIR / cov[8:].split("?")[0]
                            if src.is_file():
                                dst = COVERS_DIR / f"{iid}{src.suffix}"
                                dst.write_bytes(src.read_bytes())
                                cov = f"/covers/{dst.name}?v={int(time.time())}"
                        it["cover"], it["custom_cover"] = cov, True
                    if it["type"] == "show":
                        wmap = {e["k"]: e for e in donor.get("episodes", [])}
                        for e in it["episodes"]:
                            de = wmap.get(e["k"])
                            if de:
                                for kk in ("watched", "lastPlayed"):
                                    if de.get(kk):
                                        e[kk] = de[kk]
                db["items"][iid] = it
                continue
            old.update(missing=False, collection=it["collection"], size=it["size"])
            if it.get("year") is not None:
                old["year"] = it["year"]
            if not old.get("custom_name"):
                newname = (old.get("meta") or {}).get("canon_name") or it["name"]
                if old["name"] != newname and not old.get("meta"):
                    old["meta_done"] = False   # better-parsed name deserves a fresh lookup
                old["name"] = newname
            if it["type"] == "movie":
                old["files"] = it["files"]
                if not old.get("custom_file") or old["file"] not in it["files"]:
                    old["file"], old["custom_file"] = it["file"], False
            else:
                watched = {e["k"]: {kk: e.get(kk) for kk in ("watched", "lastPlayed")}
                           for e in old.get("episodes", [])}
                for e in it["episodes"]:
                    w = watched.get(e["k"])
                    if w:
                        e.update({kk: v for kk, v in w.items() if v})
                old["episodes"] = it["episodes"]
        # drop items outside every tracked folder
        roots = [r.lower().rstrip("\\/") for r in db["folders"]]
        def root_of(f):
            fl = f.lower()
            return next((r for r in roots if fl == r or fl.startswith(r + os.sep)
                         or fl.startswith(r + "/")), None)
        def main_path(it):
            return it["file"] if it["type"] == "movie" else \
                (it["episodes"][0]["path"] if it["episodes"] else "")
        db["items"] = {iid: it for iid, it in db["items"].items()
                       if root_of(main_path(it))}
        # not found this scan = deleted or re-parsed under a new id -> drop;
        # whole root offline (unplugged drive) -> keep, flag missing
        for iid in list(db["items"]):
            it = db["items"][iid]
            if iid in found:
                continue
            r = root_of(main_path(it))
            if r and Path(r).is_dir():
                del db["items"][iid]
                for f in COVERS_DIR.glob(f"{iid}.*"):
                    try:
                        f.unlink()
                    except OSError:
                        pass
            else:
                it["missing"] = True
        save_db()
    todo = [it for it in db["items"].values()
            if not it["missing"] and (refetch or not it.get("meta_done"))]
    if todo:
        SCAN.update(stage="Loading IMDb ratings…")
        try:
            imdb_ratings()   # one download + parse up front, then lookups are free
        except Exception:
            pass
    SCAN["total"] = len(todo)
    for i, it in enumerate(todo):
        if not refetch and it.get("meta_done"):
            SCAN["done"] = i + 1
            continue
        SCAN.update(stage=f"Art & info: {it['name']}")
        fetch_meta(it)
        SCAN["done"] = i + 1
        with LOCK:
            save_db()
        time.sleep(0.3)   # be polite to TVmaze / IMDb / Wikipedia
    # second pass: plots whose Wikipedia lookup got rate-limited earlier
    plot_pass()

# ---------------------------------------------------------------- server

ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}

class Handler(BaseHTTPRequestHandler):
    # keep-alive: a seeking video player fires many Range requests
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _blocked(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self._json({"error": "forbidden"}, 403)
            return True
        origin = self.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS:
            self._json({"error": "forbidden"}, 403)
            return True
        return False

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        try:
            body = Path(path).read_bytes()
        except OSError:
            return self._json({"error": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, path, ctype):
        """Serve a media file with HTTP Range support (seeking)."""
        try:
            size = path.stat().st_size
        except OSError:
            return self._json({"error": "not found"}, 404)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = min(int(m.group(1)), size - 1)
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:                                     # suffix form: bytes=-N
                start = max(size - int(m.group(2)), 0)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(512 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            # client seeked away or closed the player: the promised Content-Length
            # was not delivered, so this connection can't be reused
            self.close_connection = True

    def _transcode(self, path, start):
        """Stream fragmented MP4 with the video copied and the audio re-encoded.
        Length is unknown up front, so this connection always closes at the end;
        seeking is the client re-requesting with a new start offset."""
        ffmpeg, _ = ff_tools()
        if not ffmpeg:
            return self._json({"error": "ffmpeg not available"}, 501)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
        if start > 0:
            cmd += ["-ss", str(start)]
        cmd += ["-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-f", "mp4", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL,
                                    creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            return self._json({"error": str(e)}, 500)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.kill()          # player moved on — don't leave ffmpeg transcoding
                proc.stdout.close()
            except Exception:
                pass

    def do_GET(self):
        if self._blocked():
            return
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            self._file(HTML_FILE, "text/html; charset=utf-8")
        elif p == "/api/library":
            self._json({"items": list(db["items"].values()),
                        "folders": db["folders"], "scan": SCAN,
                        "queue": db["queue"], "qi": db["qi"],
                        "playlists": db["playlists"]})
        elif p.startswith("/video/"):
            it = db["items"].get(p[7:])
            if not it:
                return self._json({"error": "not found"}, 404)
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            key = (qs.get("key") or [None])[0]
            path, _ep = resolve_media(it, key)
            if not path or not path.exists():
                return self._json({"error": "file not found"}, 404)
            if (qs.get("x") or ["0"])[0] == "1":
                try:
                    start = max(float((qs.get("t") or ["0"])[0]), 0)
                except ValueError:
                    start = 0
                return self._transcode(path, start)
            self._stream(path, VIDEO_CT.get(path.suffix.lower(), "application/octet-stream"))
        elif p.startswith("/covers/"):
            name = os.path.basename(p)
            ctypes_ = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                       ".webp": "image/webp", ".bmp": "image/bmp"}
            f = COVERS_DIR / name
            if f.suffix.lower() in ctypes_ and f.is_file():
                self._file(f, ctypes_[f.suffix.lower()])
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self._blocked():
            return
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json({"error": "expected application/json"}, 400)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > 1_000_000:
                return self._json({"error": "body too large"}, 413)
            body = json.loads(self.rfile.read(n) or b"{}")
            assert isinstance(body, dict)
        except Exception:
            return self._json({"error": "bad request"}, 400)
        try:
            self._post(urllib.parse.urlparse(self.path).path, body)
        except Exception as e:
            self._json({"error": f"bad request: {e}"}, 400)

    def _post(self, p, body):
        if p == "/api/folders":
            path, action = body.get("path", "").strip(), body.get("action")
            with LOCK:
                if action == "add":
                    if not Path(path).is_dir():
                        return self._json({"error": "That folder doesn't exist."}, 400)
                    if path not in db["folders"]:
                        db["folders"].append(path)
                elif action == "remove":
                    db["folders"] = [f for f in db["folders"] if f != path]
                save_db()
            return self._json({"ok": True, "folders": db["folders"]})

        if p == "/api/scan":
            if SCAN["scanning"]:
                SCAN["queued"] = True
            else:
                threading.Thread(target=run_scan,
                                 kwargs={"refetch": bool(body.get("refetch"))},
                                 daemon=True).start()
            return self._json({"ok": True})

        if p == "/api/openlink":
            u = str(body.get("url") or "")
            if not u.startswith(("http://", "https://")):
                return self._json({"error": "bad url"}, 400)
            for c in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                      r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                      r"%LocalAppData%\Google\Chrome\Application\chrome.exe"):
                exe = os.path.expandvars(c)
                if Path(exe).is_file():
                    subprocess.Popen([exe, u])
                    return self._json({"ok": True})
            webbrowser.open(u)
            return self._json({"ok": True})

        if p == "/api/pickfolder":
            if not DIALOG_LOCK.acquire(blocking=False):
                return self._json({"error": "A picker window is already open"}, 409)
            try:
                ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                      "$f=New-Object System.Windows.Forms.Form;$f.TopMost=$true;"
                      "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                      "$d.Description='Pick the folder that holds your movies and shows';"
                      "if($d.ShowDialog($f) -eq 'OK'){Write-Output $d.SelectedPath}")
                try:
                    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                       capture_output=True, text=True, timeout=300,
                                       creationflags=CREATE_NO_WINDOW)
                    path = (r.stdout or "").strip()
                except subprocess.TimeoutExpired:
                    path = ""
            finally:
                DIALOG_LOCK.release()
            return self._json({"path": path or None})

        if p == "/api/artsearch":
            term = str(body.get("term") or "").strip()
            kind = body.get("type") or "movie"
            if not term:
                return self._json({"results": []})
            try:
                if kind == "show":
                    res = [{"tvmaze_id": (r.get("show") or {}).get("id"),
                            "name": (r.get("show") or {}).get("name", ""),
                            "year": ((r.get("show") or {}).get("premiered") or "")[:4],
                            "cover": (((r.get("show") or {}).get("image")) or {}).get("medium")}
                           for r in tvmaze_search(term)[:8]]
                else:
                    res = [{"imdb": c["id"], "name": c.get("l", ""),
                            "year": c.get("y") or "",
                            "cover": imdb_img((c.get("i") or {}).get("imageUrl"), 200)}
                           for c in imdb_suggest(term)[:8]
                           if str(c.get("id", "")).startswith("tt")]
            except Exception:
                return self._json({"error": "Couldn't reach the art source — check your internet and try again."}, 502)
            return self._json({"results": res})

        if p == "/api/queue":
            items = body.get("items")
            with LOCK:
                if isinstance(items, list):
                    db["queue"] = [{"id": e["id"], "key": e.get("key") or None}
                                   for e in items[:500]
                                   if isinstance(e, dict) and e.get("id") in db["items"]]
                if "i" in body:
                    n = len(db["queue"])
                    db["qi"] = max(0, min(int(body["i"]), n - 1)) if n else 0
                save_db()
            return self._json({"ok": True, "queue": db["queue"], "qi": db["qi"]})

        if p == "/api/playlist":
            act = body.get("action")
            with LOCK:
                pls = db["playlists"]
                if act == "save":
                    name = (str(body.get("name") or "").strip() or "Playlist")[:60]
                    items = [{"id": e["id"], "key": e.get("key") or None}
                             for e in (body.get("items") or [])[:500]
                             if isinstance(e, dict) and e.get("id") in db["items"]]
                    if not items:
                        return self._json({"error": "Nothing to save."}, 400)
                    pid = hashlib.md5(f"{name}{time.time()}".encode()).hexdigest()[:8]
                    pls.append({"pid": pid, "name": name, "items": items,
                                "created": time.time()})
                elif act == "delete":
                    db["playlists"] = [x for x in pls if x["pid"] != body.get("pid")]
                elif act == "rename":
                    for x in pls:
                        if x["pid"] == body.get("pid"):
                            x["name"] = (str(body.get("name") or "").strip() or x["name"])[:60]
                elif act == "update":
                    for x in pls:
                        if x["pid"] == body.get("pid"):
                            x["items"] = [{"id": e["id"], "key": e.get("key") or None}
                                          for e in (body.get("items") or [])[:500]
                                          if isinstance(e, dict) and e.get("id") in db["items"]]
                else:
                    return self._json({"error": "bad action"}, 400)
                save_db()
            return self._json({"ok": True, "playlists": db["playlists"]})

        it = db["items"].get(body.get("id", ""))
        if not it:
            return self._json({"error": "unknown item"}, 404)

        if p == "/api/playinfo":
            key = body.get("key")
            path, ep = resolve_media(it, key)
            if not path or not path.exists():
                return self._json({"error": f"File not found: {path}"}, 400)
            ext = path.suffix.lower()
            rec = ep if ep else it
            v, a = rec.get("cv"), rec.get("ca")
            if v is None and a is None and ext not in EXT_ONLY:
                v, a = probe_codecs(path)
                rec["cv"], rec["ca"] = v, a
            mode = play_mode(path, v, a)
            dur = rec.get("dur") or 0
            if mode == "transcode" and not dur:
                dur = media_duration(path)          # native controls can't infer it
                if dur:
                    rec["dur"] = dur
            base = f"/video/{it['id']}?" + (f"key={key}&" if ep else "")
            with LOCK:
                it["playCount"] = it.get("playCount", 0) + 1
                it["lastPlayed"] = time.time()
                if ep:
                    it["lastKey"] = ep["k"]
                save_db()
            return self._json({"ok": True, "mode": mode, "url": base.rstrip("?&"),
                               "xurl": base + "x=1",
                               "v": v, "a": a, "container": ext.lstrip("."),
                               "external": mode == "external",
                               "pos": rec.get("pos") or 0, "dur": dur})

        if p == "/api/pos":
            key = body.get("key")
            _path, ep = resolve_media(it, key)
            rec = ep if ep else it
            pos = max(float(body.get("pos") or 0), 0)
            dur = max(float(body.get("dur") or 0), 0)
            with LOCK:
                if dur > 60 and pos / dur >= 0.92:    # finished, near enough
                    rec.pop("pos", None)
                    rec["dur"] = int(dur)
                    if ep:
                        ep["watched"] = True
                    else:
                        it["watched"] = True
                    save_db()
                else:
                    rec["pos"], rec["dur"] = int(pos), int(dur)
                    if body.get("final"):
                        save_db()
                    else:
                        save_db_throttled()
            return self._json({"ok": True})

        if p == "/api/launch":
            path = it.get("file")
            ep = None
            if body.get("key") and it["type"] == "show":
                ep = next((e for e in it["episodes"] if e["k"] == body["key"]), None)
                if not ep:
                    return self._json({"error": "unknown episode"}, 404)
                path = ep["path"]
            if not path or not Path(path).exists():
                return self._json({"error": f"File not found: {path}"}, 400)
            try:
                os.startfile(path)
            except OSError as e:
                return self._json({"error": str(e)}, 500)
            with LOCK:
                it["playCount"] = it.get("playCount", 0) + 1
                it["lastPlayed"] = time.time()
                if ep:
                    ep["watched"] = True
                    ep["lastPlayed"] = time.time()
                    it["lastKey"] = ep["k"]
                elif it["type"] == "movie":
                    it["watched"] = True
                save_db()
            return self._json({"ok": True})

        if p == "/api/openfolder":
            path = it.get("file")
            if body.get("key") and it["type"] == "show":
                ep = next((e for e in it["episodes"] if e["k"] == body["key"]), None)
                path = ep["path"] if ep else None
            if not path and it["type"] == "show" and it["episodes"]:
                path = it["episodes"][0]["path"]
            if not path or not Path(path).exists():
                return self._json({"error": "File not found"}, 400)
            subprocess.Popen(["explorer", "/select,", str(Path(path))])
            return self._json({"ok": True})

        if p == "/api/item":
            with LOCK:
                for k in ("favorite", "hidden", "watched"):
                    if k in body:
                        it[k] = bool(body[k])
                f = body.get("file")
                if f and it["type"] == "movie" and f in it.get("files", []):
                    it["file"], it["custom_file"] = f, True
                if body.get("cover"):
                    it["cover"], it["custom_cover"] = body["cover"], True
                save_db()
            return self._json({"ok": True, "item": it})

        if p == "/api/episode":
            keys = set(body.get("keys") or [])
            watched = bool(body.get("watched"))
            with LOCK:
                for e in it.get("episodes", []):
                    if e["k"] in keys:
                        e["watched"] = watched
                save_db()
            return self._json({"ok": True, "item": it})

        if p == "/api/artapply":
            try:
                if it["type"] == "show" and body.get("tvmaze_id"):
                    meta = tvmaze_meta(int(body["tvmaze_id"]))
                elif it["type"] == "movie" and body.get("imdb"):
                    meta = {"source": "imdb", "imdb": str(body["imdb"]),
                            "canon_name": str(body.get("name") or it["name"]),
                            "myear": body.get("year") or None,
                            "cover": imdb_img(str(body.get("raw_cover") or "")) or body.get("cover"),
                            "url": f"https://www.imdb.com/title/{body['imdb']}/"}
                    try:
                        meta.update(wiki_movie(meta["canon_name"], meta.get("myear")))
                    except Exception:
                        pass
                else:
                    return self._json({"error": "bad selection"}, 400)
                fill_rating(meta)
            except Exception:
                return self._json({"error": "Couldn't fetch that title — try again."}, 502)
            with LOCK:
                it["meta"], it["meta_done"] = meta, True
                it["custom_cover"] = False
                it["cover"] = meta.get("cover")
                if meta.get("canon_name"):
                    it["name"], it["custom_name"] = meta["canon_name"], True
                save_db()
            return self._json({"ok": True, "item": it})

        if p == "/api/pickimage":
            if not DIALOG_LOCK.acquire(blocking=False):
                return self._json({"error": "A picker window is already open"}, 409)
            try:
                ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                      "$f=New-Object System.Windows.Forms.Form;$f.TopMost=$true;"
                      "$d=New-Object System.Windows.Forms.OpenFileDialog;"
                      "$d.Filter='Images|*.jpg;*.jpeg;*.png;*.webp;*.bmp';"
                      "$d.Title='Pick a poster image';"
                      "if($d.ShowDialog($f) -eq 'OK'){Write-Output $d.FileName}")
                try:
                    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                                       capture_output=True, text=True, timeout=300,
                                       creationflags=CREATE_NO_WINDOW)
                    src = Path((r.stdout or "").strip())
                except subprocess.TimeoutExpired:
                    return self._json({"ok": False})
            finally:
                DIALOG_LOCK.release()
            if not (str(src) and src.is_file()):
                return self._json({"ok": False})
            dst = COVERS_DIR / f"{it['id']}{src.suffix.lower()}"
            dst.write_bytes(src.read_bytes())
            with LOCK:
                it["cover"] = f"/covers/{dst.name}?v={int(time.time())}"
                it["custom_cover"] = True
                save_db()
            return self._json({"ok": True, "item": it})

        if p == "/api/refetch":
            name = (body.get("name") or "").strip()
            if name:
                it["name"], it["custom_name"] = name, True
            it["custom_cover"] = False
            it["meta"], it["cover"] = None, None
            fetch_meta(it, force_name=name or None)
            with LOCK:
                save_db()
            return self._json({"ok": True, "item": it})

        return self._json({"error": "not found"}, 404)

def open_window(url):
    """Fallback only (pywebview missing): Chrome app-mode window, else default browser."""
    for p in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
              r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
              r"%LocalAppData%\Google\Chrome\Application\chrome.exe"):
        exe = os.path.expandvars(p)
        if Path(exe).is_file():
            subprocess.Popen([exe, f"--app={url}", "--window-size=1440,900"])
            return
    webbrowser.open(url)

def _set_window_icon():
    try:
        ico = str(ICON_FILE)
        u32 = ctypes.windll.user32
        hwnd = 0
        for _ in range(40):
            hwnd = u32.FindWindowW(None, "Movie Center")
            if hwnd:
                break
            time.sleep(0.25)
        if not hwnd:
            return
        LR_LOADFROMFILE = 0x10
        for big, size in ((0, 16), (1, 32)):
            hicon = u32.LoadImageW(None, ico, 1, size, size, LR_LOADFROMFILE)
            if hicon:
                u32.SendMessageW(hwnd, 0x0080, big, hicon)  # WM_SETICON
    except Exception:
        pass

def main():
    load_db()
    COVERS_DIR.mkdir(exist_ok=True)
    CACHE_DIR.mkdir(exist_ok=True)
    url = f"http://127.0.0.1:{PORT}"
    ThreadingHTTPServer.allow_reuse_address = 0
    srv = None
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        pass  # already running — a new window can attach to the existing server
    if srv and db["folders"] and not db["items"]:
        threading.Thread(target=run_scan, daemon=True).start()
    elif srv:
        schedule_plot_retry()
    headless = "--no-browser" in sys.argv
    try:
        import webview
    except ImportError:
        webview = None
    if webview and not headless:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Roy.MovieCenter")
        except Exception:
            pass
        # let the queue auto-advance to the next episode without a fresh click
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                              "--autoplay-policy=no-user-gesture-required")
        if srv:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        win = webview.create_window("Movie Center", url, width=1440, height=900,
                                    background_color="#0b0709")
        try:
            win.events.shown += lambda: threading.Thread(target=_set_window_icon, daemon=True).start()
        except Exception:
            threading.Thread(target=_set_window_icon, daemon=True).start()
        webview.start()
        return
    if srv is None:
        if not headless:
            open_window(url)
        return
    if not headless:
        threading.Timer(0.6, lambda: open_window(url)).start()
    print(f"Movie Center running at {url}")
    srv.serve_forever()

if __name__ == "__main__":
    main()
