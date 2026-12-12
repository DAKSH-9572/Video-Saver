"""
Video Saver — YouTube + Instagram downloader
On your PC:   python app.py   ->  http://127.0.0.1:5000
Hosted:       on Vercel (or with VS_HOSTED=1) it runs in "hosted" mode: nothing is stored on the
              server, each download is made and sent back inside one request.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file, send_from_directory
import yt_dlp

try:
    import yt_dlp_ejs  # noqa: F401  (YouTube JS challenge solver scripts)
    HAS_EJS = True
except Exception:
    HAS_EJS = False

HOSTED = bool(os.environ.get("VERCEL") or os.environ.get("VS_HOSTED"))
HOSTED_MAX_BYTES = 220 * 1024 * 1024      # serverless /tmp is small, and merging needs the space twice

BASE = Path(__file__).resolve().parent
DATA = Path(tempfile.gettempdir()) / "vsaver_data" if HOSTED else BASE / "data"   # hosted disk is read-only
THUMBS = DATA / "thumbs"
HISTORY_FILE = DATA / "history.json"
SETTINGS_FILE = DATA / "settings.json"
LOG_FILE = DATA / "app.log"
COOKIES = DATA / "cookies.txt"
for d in (DATA, THUMBS):
    d.mkdir(parents=True, exist_ok=True)

_legacy_cookies = BASE / "cookies.txt"          # old versions kept cookies next to app.py
if not HOSTED and _legacy_cookies.exists() and not COOKIES.exists():
    try:
        shutil.copy(_legacy_cookies, COOKIES)
    except Exception:
        pass

IS_TERMUX = "com.termux" in os.environ.get("PREFIX", "") or "TERMUX_VERSION" in os.environ


def default_folder():
    """PC: ~/Downloads/VideoSaver.  Phone (Termux): the phone's real Downloads folder."""
    if IS_TERMUX:
        for base in (Path("/storage/emulated/0/Download"), Path.home() / "storage" / "downloads"):
            if base.is_dir() and os.access(base, os.W_OK):
                return str(base / "VideoSaver")
    return str(Path.home() / "Downloads" / "VideoSaver")


def scan_media(path):
    """Tell Android's gallery/video apps about a new (or deleted) file."""
    if not IS_TERMUX:
        return
    try:
        p = str(Path(path).resolve())
        if shutil.which("termux-media-scan"):
            cmd = ["termux-media-scan", p]
        elif shutil.which("am"):
            cmd = ["am", "broadcast", "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d", "file://" + urllib.parse.quote(p)]
        else:
            return
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


DEFAULT_SETTINGS = {
    "folder": default_folder(),
    "parallel": 3,
    "quality_in_name": True,
}
THUMB_HOSTS = ("ytimg.com", "ggpht.com", "googleusercontent.com", "cdninstagram.com", "fbcdn.net")
Cancelled = getattr(yt_dlp.utils, "DownloadCancelled", Exception)

app = Flask(__name__, static_folder="static")
JOBS, JOBS_LOCK, HIST_LOCK = {}, threading.Lock(), threading.RLock()
RUN_COND = threading.Condition()
RUNNING = 0
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
HOSTED_ENDPOINTS = {"index", "static", "service_worker", "manifest", "health", "thumbproxy", "api_info", "api_stream"}
VIDEO_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "instagram.com")


@app.before_request
def guard():
    """Only our own page may talk to this server (blocks other websites / DNS-rebinding)."""
    host = urllib.parse.urlparse("//" + (request.host or "")).hostname
    if HOSTED:
        # Public address: any hostname is fine, but only the stateless routes exist. Everything that
        # touches files, settings or cookies belongs to one person's own computer.
        if request.endpoint not in HOSTED_ENDPOINTS:
            return jsonify(error="Not available on the website."), 404
        origin = request.headers.get("Origin")
        if origin and (urllib.parse.urlparse(origin).hostname or "").lower() != (host or "").lower():
            return "Forbidden", 403
        return
    if (host or "").lower() not in LOCAL_HOSTS:
        return "Forbidden", 403
    origin = request.headers.get("Origin")
    if origin and (urllib.parse.urlparse(origin).hostname or "").lower() not in LOCAL_HOSTS:
        return "Forbidden", 403


# ====================== settings / storage ======================
def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    # phone: an old default inside Termux's private home is useless -> use phone Downloads
    if IS_TERMUX and Path(s["folder"]) == Path.home() / "Downloads" / "VideoSaver":
        s["folder"] = default_folder()
    return s


def save_settings(s):
    SETTINGS_FILE.write_text(json.dumps(s, indent=1), encoding="utf-8")


SETTINGS = load_settings()


def out_dir():
    p = Path(SETTINGS["folder"]).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_history():
    with HIST_LOCK:
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []


def save_history(items):
    with HIST_LOCK:
        tmp = HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(HISTORY_FILE)


def log(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


# ====================== environment ======================
def _script_dirs():
    out = []
    for scheme in (None, f"{os.name}_user"):
        try:
            out.append(Path(sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")))
        except Exception:
            pass
    return out


def _executable(path, name):
    """Return a runnable path. If the deployment lost the +x bit, run from a copy in temp."""
    if os.access(path, os.X_OK):
        return str(path)
    dest = Path(tempfile.gettempdir()) / "vsaver_bin" / name
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f"{name}.{uuid.uuid4().hex}")
        shutil.copyfile(path, part)
        part.chmod(0o755)
        part.replace(dest)
    return str(dest)


def find_js_runtime():
    """Find a JavaScript runtime for YouTube (Deno is best), also in common install folders."""
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home))
    candidates = {
        "deno": [shutil.which("deno"), home / ".deno" / "bin" / "deno.exe", home / ".deno" / "bin" / "deno",
                 local / "Microsoft" / "WinGet" / "Links" / "deno.exe",
                 *[d / "deno.exe" for d in _script_dirs()]],
        "node": [shutil.which("node"), Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "nodejs" / "node.exe"],
    }
    for name, paths in candidates.items():
        for p in paths:
            if p and Path(p).exists():
                return name, str(p)
    return None, None


def find_ffmpeg():
    p = shutil.which("ffmpeg")
    if p:
        return p
    links = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
    if links.exists():
        return str(links)
    try:
        import imageio_ffmpeg
        return _executable(imageio_ffmpeg.get_ffmpeg_exe(), "ffmpeg")
    except Exception:
        return None


def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "windowsfilenames": True,
         "retries": 5, "fragment_retries": 5, "concurrent_fragment_downloads": 4}
    rt, path = find_js_runtime()
    if rt:
        o["js_runtimes"] = {rt: {"path": path}}
    if not HAS_EJS:
        o["remote_components"] = ["ejs:github"]
    ff = find_ffmpeg()
    if ff:
        o["ffmpeg_location"] = ff
    if HOSTED:
        o["cachedir"] = str(DATA / "cache")
        o["noprogress"] = True
    elif COOKIES.exists():
        o["cookiefile"] = str(COOKIES)
    return o


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def clean_err(e):
    s = ANSI.sub("", str(e)).strip()
    s = re.sub(r"^(ERROR:\s*)+", "", s)
    if "unable to obtain file audio codec" in s:
        return "This video has no sound, so there is nothing to save as audio."
    if HOSTED and "not a bot" in s:            # yt-dlp's own text is advice for its command line
        return "YouTube refused the website's request."
    return s.splitlines()[-1][:400] if s else "Unknown error"


def hosted_hint(m, plat):
    if "too large for the website" in m:
        return "Pick a lower quality, or use the Android or PC app. They have no size limit."
    if plat == "youtube" and any(k in m for k in ("refused the website", "http error 403", "http error 429", "sign in", "login",
                                                   "failed to extract", "requested format is not available")):
        return "YouTube refuses requests from web servers. Use the Android or PC app for YouTube: they download over your own internet."
    if plat == "instagram" and any(k in m for k in ("login", "rate-limit", "rate limit", "private", "empty media", "401", "403", "429")):
        return "Instagram refused the website's request, or this post is private. Public posts usually work in the Android or PC app."
    return None


def hint_for(msg, plat=None):
    m = msg.lower()
    if HOSTED:
        return hosted_hint(m, plat)
    if "permission denied" in m or "operation not permitted" in m or "errno 13" in m:
        return "Can't write to the save folder. On a phone, run termux-setup-storage in Termux, allow access, then restart the app."
    if "ffmpeg" in m:
        return "ffmpeg is missing. Install it (see Settings → System check) and restart the app."
    if "requested format is not available" in m or "javascript" in m or "challenge" in m or "http error 403" in m:
        return "YouTube blocked this download. Install Deno (Settings → System check), update yt-dlp, then restart."
    if "sign in to confirm" in m or "not a bot" in m:
        return "YouTube is asking for a bot check. Wait a bit, or add cookies in Settings."
    if "login" in m or "rate-limit" in m or "rate limit" in m or (plat == "instagram" and "private" in m):
        return "Instagram needs you to be logged in. Add your cookies.txt in Settings → Instagram."
    if "unsupported url" in m:
        return "This link isn't supported. Paste a YouTube or Instagram video link."
    return None


def supported_url(url):
    """Hosted: only real YouTube/Instagram addresses, so the server can't be used to reach anything else."""
    try:
        p = urllib.parse.urlparse(url)
        host = (p.hostname or "").lower()
        return p.scheme in ("http", "https") and any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS)
    except ValueError:
        return False


def platform_of(url):
    u = url.lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "instagram.com" in u:
        return "instagram"
    return "other"


def human_size(n):
    if not n:
        return None
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def fetch_bytes(url, limit=5_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(limit), r.headers.get("Content-Type", "image/jpeg")


def allowed_thumb(url):
    p = urllib.parse.urlparse(url or "")
    host = (p.hostname or "").lower()
    return p.scheme == "https" and bool(host) and any(host == h or host.endswith("." + h) for h in THUMB_HOSTS)


# ====================== quality list ======================
def youtube_options(info):
    formats = info.get("formats") or []
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    audio_size = max([(a.get("filesize") or a.get("filesize_approx") or 0) for a in audios] or [0])

    groups = {}
    for f in formats:
        if f.get("vcodec") in (None, "none") or not f.get("height"):
            continue
        if (f.get("protocol") or "").startswith("m3u8"):
            continue
        h, w = f["height"], f.get("width") or f["height"]
        q = min(h, w)
        fps = f.get("fps") or 30
        hdr = (f.get("dynamic_range") or "SDR").upper() != "SDR"
        key = (q, 60 if fps >= 48 else 30, hdr)
        if key not in groups or (f.get("tbr") or 0) > (groups[key].get("tbr") or 0):
            groups[key] = f

    opts = []
    for (q, fps, hdr), f in sorted(groups.items(), key=lambda kv: kv[0], reverse=True):
        vsize = f.get("filesize") or f.get("filesize_approx") or 0
        tags = []
        name = {4320: "8K", 2160: "4K", 1440: "2K", 1080: "Full HD", 720: "HD"}.get(q)
        if name:
            tags.append(name)
        if fps == 60:
            tags.append(f"{int(round(f.get('fps') or 60))}fps")
        if hdr:
            tags.append("HDR")
        codec = {"avc1": "H.264", "vp09": "VP9", "vp9": "VP9", "av01": "AV1"}.get(
            (f.get("vcodec") or "").split(".")[0].lower(), "")
        opts.append({"id": f["format_id"], "label": f"{q}p", "height": q, "fps": fps, "hdr": hdr,
                     "vertical": bool(f.get("width")) and f["width"] < h, "tags": tags,
                     "ext": "mp4" if f.get("ext") == "mp4" else "webm", "codec": codec,
                     "size": human_size(vsize + audio_size) if vsize else None, "kind": "video",
                     "too_big": HOSTED and vsize + audio_size > HOSTED_MAX_BYTES})
    if audios:
        opts.append({"id": "audio", "label": "Audio", "height": 0, "tags": ["M4A"], "ext": "m4a",
                     "codec": "AAC", "size": human_size(audio_size), "kind": "audio"})
    opts.append({"id": "mp3", "label": "MP3", "height": 0, "tags": ["Audio"], "ext": "mp3",
                 "codec": "", "size": None, "kind": "audio"})
    return opts


# ====================== routes: basic ======================
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/sw.js")
def service_worker():
    return send_from_directory("static", "sw.js", mimetype="text/javascript", max_age=0)


@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory("static", "manifest.webmanifest", mimetype="application/manifest+json")


@app.get("/api/health")
def health():
    rt, rt_path = find_js_runtime()
    if HOSTED:                                 # no paths or settings on a public address
        return jsonify(hosted=True, ffmpeg=bool(find_ffmpeg()), js_runtime=rt, ejs=HAS_EJS,
                       ytdlp=yt_dlp.version.__version__)
    return jsonify(hosted=False, ffmpeg=bool(find_ffmpeg()), js_runtime=rt, js_path=rt_path, ejs=HAS_EJS,
                   ytdlp=yt_dlp.version.__version__, python=sys.version.split()[0],
                   cookies=COOKIES.exists(), settings=SETTINGS, platform=sys.platform, termux=IS_TERMUX)


@app.get("/api/thumbproxy")
def thumbproxy():
    u = request.args.get("u", "")
    if not allowed_thumb(u):
        return "", 404
    try:
        data, ctype = fetch_bytes(u)
        return Response(data, mimetype=ctype, headers={"Cache-Control": "max-age=86400"})
    except Exception:
        return "", 404


# ====================== routes: info ======================
def is_playlist_url(url):
    p = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(p.query)
    return "youtube.com" in (p.hostname or "") and "list" in qs and ("v" not in qs or p.path.startswith("/playlist"))


@app.post("/api/info")
def api_info():
    url = (request.json or {}).get("url", "").strip()
    if not url:
        return jsonify(error="The link is empty."), 400
    if HOSTED and not supported_url(url):
        return jsonify(error="Paste a YouTube or Instagram video link."), 400
    plat = platform_of(url)

    if is_playlist_url(url):
        try:
            o = base_opts()
            o.update(extract_flat="in_playlist", noplaylist=False, playlistend=300)
            with yt_dlp.YoutubeDL(o) as ydl:
                info = ydl.extract_info(url, download=False)
            entries = [{"url": e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}",
                        "title": e.get("title")} for e in (info.get("entries") or []) if e]
            return jsonify(playlist=True, platform=plat, title=info.get("title") or "Playlist",
                           uploader=info.get("uploader") or info.get("channel") or "", entries=entries)
        except Exception as e:
            msg = clean_err(e)
            log(f"playlist {url}: {msg}")
            return jsonify(error=msg, hint=hint_for(msg, plat)), 400

    try:
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        msg = clean_err(e)
        log(f"info {url}: {msg}")
        return jsonify(error=msg, hint=hint_for(msg, plat)), 400
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(iter(info["entries"]))

    if plat == "youtube":
        options = youtube_options(info)
    else:
        best = max((f for f in info.get("formats") or [] if f.get("height")),
                   key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), default=None)
        q = min(best["height"], best.get("width") or best["height"]) if best else 0
        options = [{"id": "best", "label": f"{q}p" if q else "Best", "height": q, "tags": ["Best quality"],
                    "ext": "mp4", "codec": "", "size": None, "kind": "video"},
                   {"id": "mp3", "label": "MP3", "height": 0, "tags": ["Audio"], "ext": "mp3",
                    "codec": "", "size": None, "kind": "audio"}]
        if info.get("formats") and all(f.get("acodec") == "none" for f in info["formats"]):
            options.pop()                      # silent video: there is no sound to turn into an MP3

    title = info.get("title") or (info.get("description") or "")[:80] or "Video"
    return jsonify(playlist=False, platform=plat, title=title,
                   uploader=info.get("uploader") or info.get("channel") or "",
                   duration=info.get("duration"), thumbnail=info.get("thumbnail"),
                   views=info.get("view_count"), upload_date=info.get("upload_date"),
                   url=info.get("webpage_url") or url, options=options)


# ====================== download jobs ======================
PUBLIC = ("id", "title", "platform", "uploader", "label", "tags", "status", "percent", "speed", "speed_bps",
          "eta", "error", "hint", "created", "finished", "thumb", "history_id", "size", "downloaded", "total")


def job_public(j):
    return {k: j.get(k) for k in PUBLIC}


def first_queued_id():
    queued = [j for j in JOBS.values() if j["status"] == "queued"]
    return min(queued, key=lambda j: j["created"])["id"] if queued else None


def acquire_slot(job):
    global RUNNING
    with RUN_COND:
        while not job.get("cancel") and (RUNNING >= int(SETTINGS["parallel"]) or first_queued_id() != job["id"]):
            RUN_COND.wait(0.5)
        if job.get("cancel"):
            return False
        RUNNING += 1
        job["status"] = "downloading"
        return True


def release_slot():
    global RUNNING
    with RUN_COND:
        RUNNING -= 1
        RUN_COND.notify_all()


def run_job(job):
    if not acquire_slot(job):
        job["status"] = "cancelled"
        job["finished"] = time.time()
        return
    tmp = Path(tempfile.mkdtemp(prefix="vsaver_"))
    try:
        _download(job, tmp)
    except Exception as e:
        if job.get("cancel"):
            job["status"] = "cancelled"
        else:
            msg = clean_err(e)
            job.update(status="error", error=msg, hint=hint_for(msg, job.get("platform")))
            log(f"download {job['url']} [{job['fmt']}]: {msg}\n{traceback.format_exc()}")
    finally:
        job["finished"] = time.time()
        job["speed"] = job["speed_bps"] = job["eta"] = None
        shutil.rmtree(tmp, ignore_errors=True)
        release_slot()


def build_format(job):
    fmt, ext, q = job["fmt"], job["ext"], int(job.get("height") or 0)
    pp = []
    merge = None
    if fmt == "mp3":
        f = "bestaudio/best"
        pp = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"}]
    elif fmt == "audio":
        f = "bestaudio[ext=m4a]/bestaudio"
    elif fmt == "best":
        f = "bv*+ba/b"
        merge = "mp4"
    else:
        audio = "bestaudio[ext=m4a]" if ext == "mp4" else "bestaudio[ext=webm]"
        dim = "width" if job.get("vertical") else "height"
        fpsf = "[fps>=48]" if (job.get("fps") or 30) >= 48 else ""
        # pehle exact format, phir same quality ka koi aur, phir jo best mile
        f = (f"{fmt}+{audio}/{fmt}+ba/"
             f"bv*[{dim}={q}]{fpsf}+ba/bv*[{dim}<={q}]+ba/bv*+ba/b")
        merge = ext
    return f, merge, pp


def fetch_file(job, tmp, max_bytes=None):
    """Download + merge into tmp and return the finished file."""
    fmt, merge, pp = build_format(job)
    opts = base_opts()
    suffix = ""
    if SETTINGS.get("quality_in_name") and job.get("label"):
        extra = [t for t in job.get("tags", []) if t == "HDR" or t.endswith("fps")]
        suffix = " [" + re.sub(r"[^\w .+-]", "", " ".join([job["label"]] + extra)) + "]"
    opts.update(outtmpl=str(tmp / f"%(title).120B{suffix}.%(ext)s"), format=fmt)
    if merge:
        opts["merge_output_format"] = merge
    if pp:
        opts["postprocessors"] = pp

    state = {"part": 0, "sizes": []}

    def hook(d):
        if job.get("cancel"):
            raise Cancelled("Cancelled")
        if d["status"] == "downloading":
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if not state["sizes"]:
                rf = (d.get("info_dict") or {}).get("requested_formats")
                if rf:
                    state["sizes"] = [p.get("filesize") or p.get("filesize_approx") or 0 for p in rf]
            sizes, i = state["sizes"], state["part"]
            if max_bytes and max(sum(sizes), total, done) > max_bytes:
                raise Cancelled(f"This file is too large for the website (limit {human_size(max_bytes)}).")
            if sizes and all(sizes) and i < len(sizes):
                whole = sum(sizes)
                before = sum(sizes[:i])
                pct, got = (before + done) / whole * 100, before + done
            else:
                n = max(len(sizes), 1)
                pct = (i + (done / total if total else 0)) / n * 100
                whole, got = total, done
            job["percent"] = round(min(99, pct), 1)
            job["downloaded"], job["total"] = human_size(got), human_size(whole)
            sp = d.get("speed")
            job["speed_bps"] = sp
            job["speed"] = human_size(sp) + "/s" if sp else None
            job["eta"] = int((whole - got) / sp) if sp and whole > got else d.get("eta")
        elif d["status"] == "finished":
            state["part"] += 1

    def pp_hook(d):
        if d.get("status") == "started":
            job["status"] = "processing"
            job["percent"] = 99

    opts["progress_hooks"] = [hook]
    opts["postprocessor_hooks"] = [pp_hook]

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([job["url"]])
    if job.get("cancel"):                      # cancelled while merging
        raise Cancelled("Cancelled")

    files = [p for p in tmp.iterdir() if p.is_file() and p.suffix not in (".part", ".ytdl", ".temp")]
    if not files:
        raise RuntimeError("No file was created (is ffmpeg installed?)")
    return max(files, key=lambda p: p.stat().st_size)


def _download(job, tmp):
    src = fetch_file(job, tmp)
    folder = out_dir()
    dest, i = folder / src.name, 2
    while dest.exists():
        dest = folder / f"{src.stem} ({i}){src.suffix}"
        i += 1
    shutil.move(str(src), dest)
    scan_media(dest)

    hid = job["id"]
    if job.get("thumb") and allowed_thumb(job["thumb"]):
        try:
            (THUMBS / f"{hid}.img").write_bytes(fetch_bytes(job["thumb"])[0])
        except Exception:
            pass

    size = dest.stat().st_size
    entry = {"id": hid, "title": job["title"], "uploader": job.get("uploader", ""), "platform": job["platform"],
             "url": job["url"], "label": job["label"], "tags": job["tags"], "path": str(dest),
             "size": human_size(size), "bytes": size, "duration": job.get("duration"),
             "date": datetime.now().isoformat(timespec="seconds"), "kind": job.get("kind", "video"),
             "ext": dest.suffix.lstrip(".")}
    with HIST_LOCK:                            # parallel jobs must not overwrite each other
        items = load_history()
        items.insert(0, entry)
        save_history(items)
    job.update(status="done", percent=100, history_id=hid, size=human_size(size))


JOB_FIELDS = ("url", "fmt", "ext", "title", "uploader", "platform", "label", "tags", "thumb", "duration",
              "kind", "height", "fps", "vertical")


def start_job(data):
    jid = uuid.uuid4().hex[:12]
    job = {k: data.get(k) for k in JOB_FIELDS}
    job.update(id=jid, status="queued", percent=0, created=time.time(), tags=data.get("tags") or [],
               title=data.get("title") or "Video", platform=data.get("platform") or "other")
    with JOBS_LOCK:
        JOBS[jid] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jid


@app.post("/api/stream")
def api_stream():
    """Hosted download: one request does everything and sends the file back, keeping nothing."""
    d = request.get_json(silent=True) or {}
    url, fmt = str(d.get("url") or "").strip(), str(d.get("id") or "")
    if not supported_url(url) or not re.fullmatch(r"[\w.-]{1,40}", fmt):
        return jsonify(error="Missing link or quality."), 400
    try:
        height, fps = int(d.get("height") or 0), int(d.get("fps") or 30)
    except (TypeError, ValueError):
        return jsonify(error="Missing link or quality."), 400
    plat = platform_of(url)
    job = {"url": url, "fmt": fmt, "ext": "webm" if d.get("ext") == "webm" else "mp4", "height": height, "fps": fps,
           "vertical": bool(d.get("vertical")), "label": str(d.get("label") or "")[:20],
           "tags": [str(t)[:20] for t in (d.get("tags") or [])[:6]]}
    tmp = Path(tempfile.mkdtemp(prefix="vsaver_"))
    try:
        src = fetch_file(job, tmp, HOSTED_MAX_BYTES)
        size = src.stat().st_size
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        msg = clean_err(e)
        print(f"stream {plat} [{fmt}]: {msg}", file=sys.stderr)
        return jsonify(error=msg, hint=hint_for(msg, plat)), 502

    def body():
        try:
            with open(src, "rb") as f:
                while chunk := f.read(256 * 1024):
                    yield chunk
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    mime = {"mp4": "video/mp4", "webm": "video/webm", "m4a": "audio/mp4", "mp3": "audio/mpeg"}.get(
        src.suffix.lstrip(".").lower(), "application/octet-stream")
    return Response(body(), mimetype=mime, headers={
        "X-File-Size": str(size), "Cache-Control": "no-store",
        "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(src.name)})


@app.post("/api/download")
def api_download():
    d = dict(request.json or {})
    if not d.get("url") or not d.get("id"):
        return jsonify(error="Missing link or quality."), 400
    d["fmt"] = d.pop("id")
    return jsonify(job=start_job(d))


@app.get("/api/jobs")
def api_jobs():
    with JOBS_LOCK:
        jobs = sorted(JOBS.values(), key=lambda j: j["created"], reverse=True)
        return jsonify([job_public(j) for j in jobs])


@app.post("/api/jobs/<jid>/cancel")
def api_cancel(jid):
    j = JOBS.get(jid)
    if j and j["status"] in ("queued", "downloading", "processing"):
        j["cancel"] = True
        if j["status"] == "queued":
            j["status"] = "cancelled"
            j["finished"] = time.time()
        with RUN_COND:
            RUN_COND.notify_all()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/retry")
def api_retry(jid):
    j = JOBS.get(jid)
    if not j:
        return jsonify(error="Not found"), 404
    if j["status"] in ("queued", "downloading", "processing"):
        return jsonify(error="That download is still running."), 400
    with JOBS_LOCK:
        JOBS.pop(jid, None)
    return jsonify(job=start_job({k: j.get(k) for k in JOB_FIELDS}))


@app.post("/api/jobs/cancel-all")
def api_cancel_all():
    with JOBS_LOCK:
        for j in JOBS.values():
            if j["status"] in ("queued", "downloading", "processing"):
                j["cancel"] = True
                if j["status"] == "queued":
                    j["status"] = "cancelled"
                    j["finished"] = time.time()
    with RUN_COND:
        RUN_COND.notify_all()
    return jsonify(ok=True)


@app.post("/api/jobs/clear")
def api_clear_jobs():
    with JOBS_LOCK:
        for jid in [k for k, j in JOBS.items() if j["status"] in ("done", "error", "cancelled")]:
            JOBS.pop(jid, None)
    return jsonify(ok=True)


# ====================== history ======================
@app.get("/api/history")
def api_history():
    items = load_history()
    for it in items:
        it["exists"] = os.path.exists(it.get("path", ""))
        it["has_thumb"] = (THUMBS / f"{it['id']}.img").exists()
    return jsonify(items)


@app.delete("/api/history/<hid>")
def api_history_delete(hid):
    with HIST_LOCK:
        items, keep = load_history(), []
        for it in items:
            if it["id"] == hid:
                if request.args.get("file") == "1":
                    try:
                        os.remove(it["path"])
                        scan_media(it["path"])
                    except OSError:
                        pass
                (THUMBS / f"{hid}.img").unlink(missing_ok=True)
            else:
                keep.append(it)
        save_history(keep)
    return jsonify(ok=True)


@app.delete("/api/history")
def api_history_clear():
    save_history([])
    for p in THUMBS.iterdir():
        p.unlink(missing_ok=True)
    return jsonify(ok=True)


def find_entry(hid):
    return next((it for it in load_history() if it["id"] == hid), None)


@app.get("/api/thumb/<hid>")
def api_thumb(hid):
    p = THUMBS / f"{hid}.img"
    return send_file(p, mimetype="image/jpeg", max_age=86400) if p.exists() else ("", 404)


@app.get("/api/media/<hid>")
def api_media(hid):
    it = find_entry(hid)
    if not it or not os.path.exists(it["path"]):
        return "File not found", 404
    return send_file(it["path"], as_attachment=request.args.get("dl") == "1",
                     download_name=os.path.basename(it["path"]), conditional=True)


def reveal(path, select=True):
    try:
        if sys.platform.startswith("win"):
            if select and os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", path])
            else:
                os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path] if select and os.path.isfile(path) else ["open", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path) if select and os.path.isfile(path) else path])
    except Exception as e:
        log(f"open {path}: {e}")


@app.post("/api/open/<hid>")
def api_open(hid):
    it = find_entry(hid)
    reveal(it["path"] if it and os.path.exists(it["path"]) else str(out_dir()))
    return jsonify(ok=True)


@app.post("/api/openfile/<hid>")
def api_openfile(hid):
    it = find_entry(hid)
    if not it or not os.path.exists(it["path"]):
        return jsonify(error="File not found"), 404
    reveal(it["path"], select=False)
    return jsonify(ok=True)


@app.post("/api/open-folder")
def api_open_folder():
    reveal(str(out_dir()), select=False)
    return jsonify(ok=True)


# ====================== settings / tools ======================
@app.post("/api/settings")
def api_settings():
    d = request.json or {}
    new = dict(SETTINGS)
    if "folder" in d:
        try:
            p = Path(str(d["folder"]).strip().strip('"')).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            test = p / ".vs_write_test"
            test.write_text("ok")
            test.unlink()
            new["folder"] = str(p)
        except Exception as e:
            return jsonify(error=f"Can't use that folder: {e}"), 400
    if "parallel" in d:
        try:
            new["parallel"] = max(1, min(6, int(d["parallel"])))
        except (TypeError, ValueError):
            return jsonify(error="Downloads at once must be a number."), 400
    if "quality_in_name" in d:
        new["quality_in_name"] = bool(d["quality_in_name"])
    SETTINGS.update(new)
    save_settings(SETTINGS)
    with RUN_COND:
        RUN_COND.notify_all()
    return jsonify(settings=SETTINGS)


@app.post("/api/pick-folder")
def api_pick_folder():
    """Computer ka native folder picker kholo."""
    result = {}

    def pick():
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            result["path"] = filedialog.askdirectory(initialdir=SETTINGS["folder"], title="Choose download folder")
            root.destroy()
        except Exception as e:
            result["error"] = str(e)

    t = threading.Thread(target=pick)
    t.start()
    t.join(300)
    if result.get("error"):
        return jsonify(error="Folder picker isn't available. Paste the path instead."), 400
    return jsonify(path=result.get("path") or "")


@app.post("/api/cookies")
def api_cookies():
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file"), 400
    data = f.read(5_000_000).decode("utf-8", "ignore")
    if "\t" not in data:
        return jsonify(error="That doesn't look like a cookies.txt (Netscape format) file."), 400
    COOKIES.write_text(data, encoding="utf-8")
    return jsonify(ok=True)


@app.delete("/api/cookies")
def api_cookies_delete():
    COOKIES.unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/update")
def api_update():
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"],
                           capture_output=True, text=True, timeout=300)
        out = (r.stdout + r.stderr).strip().splitlines()
        return jsonify(ok=r.returncode == 0, output="\n".join(out[-6:]))
    except Exception as e:
        return jsonify(ok=False, output=str(e))


@app.get("/api/log")
def api_log():
    try:
        return Response(LOG_FILE.read_text(encoding="utf-8")[-20000:], mimetype="text/plain")
    except Exception:
        return Response("(empty)", mimetype="text/plain")


if __name__ == "__main__":
    rt, _ = find_js_runtime()
    print("\n  Video Saver  →  http://127.0.0.1:5000")
    print(f"  Saving to    →  {out_dir()}")
    if IS_TERMUX:
        if "/storage/" not in str(out_dir().resolve()) and "/storage/" not in str(out_dir()):
            print("  ! Videos are NOT going to your phone's Downloads yet.")
            print("    Run:  termux-setup-storage   (allow access), then restart this app.")
        if not find_ffmpeg():
            print("  ! ffmpeg not found   → pkg install ffmpeg")
        if not rt:
            print("  ! Node.js not found  → pkg install nodejs   (needed for YouTube)")
    else:
        if not find_ffmpeg():
            print("  ! ffmpeg not found   → winget install ffmpeg")
        if not rt:
            print("  ! Deno not found     → winget install DenoLand.Deno   (needed for YouTube)")
    if not HAS_EJS:
        print('  ! yt-dlp-ejs missing → pip install -U "yt-dlp[default]"')
    print()
    threading.Timer(1.5, lambda: webbrowser.open("http://127.0.0.1:5000")).start()
    try:
        app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
    except OSError as e:
        print(f"\n  Could not start: {e}\n  Is Video Saver already running? Close the other window and try again.\n")
