import json
import os
import re
import shutil
import socket
import tempfile
import threading
import unicodedata
import urllib.request
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from yt_dlp import YoutubeDL
from yt_dlp.version import __version__ as YTDLP_VERSION

MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "./music")).expanduser().resolve()
MUSIC_DIR.mkdir(parents=True, exist_ok=True)

MUSIC_DIR_LABEL = os.environ.get("MUSIC_DIR_LABEL", str(MUSIC_DIR))
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
# Proveedor de PO tokens (bgutil) para IPs de datacenter.
POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "").strip()
# Clientes de YouTube a probar, separados por coma (ej. "mweb,tv,web_safari").
YTDLP_PLAYER_CLIENTS = os.environ.get("YTDLP_PLAYER_CLIENTS", "").strip()
# Bitrate del MP3 final. 128k ≈ 1 MB por minuto; suficiente para música.
_MP3_BITRATE_RAW = os.environ.get("MP3_BITRATE", "128k").strip().lower()
MP3_BITRATE = (
    _MP3_BITRATE_RAW
    if re.fullmatch(r"\d{2,3}k?", _MP3_BITRATE_RAW)
    else "128k"
)
if not MP3_BITRATE.endswith("k"):
    MP3_BITRATE += "k"

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com"}
ACTIVE_STATES = {"queued", "downloading", "converting"}

app = FastAPI(title="Music DL")

# Permite abrir/descargar el MP3 desde el navegador si no encuentras la carpeta.
app.mount("/files", StaticFiles(directory=MUSIC_DIR), name="files")


@app.middleware("http")
async def no_cache(request, call_next):
    """Evita que CloudFront/nginx cacheen la API y el HTML viejo."""
    if request.url.path.startswith("/files/") and "/." in request.url.path:
        # No exponer archivos ocultos, como el índice de descargas.
        return JSONResponse({"detail": "Not found"}, status_code=404)
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response

# vid -> {state, status, progress, ...}
status: dict[str, dict] = {}
status_lock = threading.Lock()

BASE_YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "noplaylist": True,
    "retries": 3,
    "fragment_retries": 3,
    "socket_timeout": 30,
    "windowsfilenames": True,
    "continuedl": True,
    # yt-dlp prueba formatos HLS creando archivos temporales en el cwd.
    # El contenedor corre sin permiso de escritura en /app; usa /tmp.
    "paths": {"temp": tempfile.gettempdir()},
}
COOKIE_COPY_PREFIX = "musicdl-cookies-"

# Índice persistente video_id -> archivo. Permite bloquear descargas repetidas
# incluso después de reiniciar el contenedor. Vive en la biblioteca porque es
# el único volumen persistente, pero empieza por punto y no se sirve por HTTP.
INDEX_FILE = MUSIC_DIR / ".musicdl-index.json"
index_lock = threading.Lock()


def _load_download_index() -> dict[str, dict]:
    try:
        raw = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    result: dict[str, dict] = {}
    if not isinstance(raw, dict):
        return result
    for vid, item in raw.items():
        if not isinstance(vid, str) or not VIDEO_ID_RE.fullmatch(vid):
            continue
        if not isinstance(item, dict):
            continue
        relative = item.get("file")
        if not isinstance(relative, str) or not relative:
            continue
        if not (MUSIC_DIR / relative).is_file():
            continue
        result[vid] = item
    return result


download_index = _load_download_index()


def _save_index_locked() -> None:
    tmp = INDEX_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(
            json.dumps(download_index, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, INDEX_FILE)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _remember_download(vid: str, relative: str, title: str = "") -> None:
    if not relative:
        return
    with index_lock:
        download_index[vid] = {"file": relative, "title": title}
        _save_index_locked()


def _indexed_download(vid: str) -> str | None:
    with index_lock:
        item = download_index.get(vid)
    if not item:
        return None
    relative = item.get("file") or ""
    if relative and (MUSIC_DIR / relative).is_file():
        return relative
    return None


def _normalize_title(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())


def _mp3_duration(path: Path) -> float | None:
    try:
        from mutagen.mp3 import MP3

        return MP3(path).info.length
    except Exception:  # noqa: BLE001 - el chequeo no debe romper la búsqueda
        return None


def _library_mp3s() -> list[Path]:
    try:
        return [
            p for p in MUSIC_DIR.rglob("*") if p.is_file() and p.suffix.lower() == ".mp3"
        ]
    except OSError:
        return []


def _find_existing(
    title: str, duration=None, candidates: list[Path] | None = None
) -> str | None:
    """Busca un MP3 con el mismo título (y duración parecida) en la biblioteca."""
    target = _normalize_title(title)
    if not target:
        return None
    for path in candidates if candidates is not None else _library_mp3s():
        if _normalize_title(path.stem) != target:
            continue
        if duration is not None:
            existing = _mp3_duration(path)
            try:
                if existing is not None and abs(existing - float(duration)) > 5:
                    continue
            except (TypeError, ValueError):
                pass
        try:
            return path.relative_to(MUSIC_DIR).as_posix()
        except ValueError:
            return path.name
    return None


def _download_url(relative: str) -> str:
    return f"/files/{quote(relative)}" if relative else ""


def _find_cookie_file() -> Path | None:
    candidates = []
    if COOKIES_FILE:
        candidates.append(COOKIES_FILE)
    candidates += ["/cookies/cookies.txt", str(Path(__file__).with_name("cookies.txt"))]
    for candidate in candidates:
        path = Path(candidate).expanduser()
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def _cookie_names(path: Path | None) -> set[str]:
    names = set()
    if not path:
        return names
    try:
        for raw in path.read_text(errors="replace").splitlines():
            if not raw or (raw.startswith("#") and not raw.startswith("#HttpOnly_")):
                continue
            parts = raw.split("\t")
            if len(parts) >= 7:
                names.add(parts[5])
    except OSError:
        pass
    return names


def _extractor_args() -> dict:
    args: dict[str, dict[str, list[str]]] = {}
    clients = [c.strip() for c in YTDLP_PLAYER_CLIENTS.split(",") if c.strip()]
    if clients:
        args.setdefault("youtube", {})["player_client"] = clients
    if POT_PROVIDER_URL:
        # El plugin bgutil-ytdlp-pot-provider consulta este servidor HTTP.
        args.setdefault("youtubepot-bgutilhttp", {})["base_url"] = [POT_PROVIDER_URL]
    return args


def _pot_reachable() -> bool | None:
    """Comprueba el /ping del proveedor; None si no está configurado."""
    if not POT_PROVIDER_URL:
        return None
    try:
        with urllib.request.urlopen(f"{POT_PROVIDER_URL.rstrip('/')}/ping", timeout=2) as resp:
            return resp.status == 200 and bool(json.load(resp))
    except Exception:  # noqa: BLE001 - el health no debe fallar por el proveedor
        return False


def _proxy_reachable() -> bool | None:
    """Comprueba que el proxy (tablet/Tailscale) acepta conexiones TCP."""
    if not PROXY_URL:
        return None
    raw = PROXY_URL if "://" in PROXY_URL else f"http://{PROXY_URL}"
    parsed = urlparse(raw)
    host = parsed.hostname
    if not host:
        return False
    default_port = 1080 if parsed.scheme.startswith("socks") else 8080
    try:
        with socket.create_connection((host, parsed.port or default_port), timeout=3):
            return True
    except OSError:
        return False


def _runtime_opts(copy_cookies: bool = True) -> dict:
    """Cookies/proxy se comprueban en cada petición para detectar archivos nuevos."""
    opts = {}
    path = _find_cookie_file()
    if path:
        if not copy_cookies:
            opts["cookiefile"] = str(path)
        else:
            # yt-dlp reescribe el cookiefile al terminar: usar una copia única
            # por operación para no borrar cookies del original ni pisar otra
            # descarga en curso.
            copy_path = None
            try:
                fd, name = tempfile.mkstemp(
                    prefix=COOKIE_COPY_PREFIX, suffix=".txt", dir=tempfile.gettempdir()
                )
                os.close(fd)
                copy_path = Path(name)
                shutil.copyfile(path, copy_path)
                copy_path.chmod(0o600)
                opts["cookiefile"] = str(copy_path)
            except OSError:
                if copy_path:
                    try:
                        copy_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                opts["cookiefile"] = str(path)
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    extractor_args = _extractor_args()
    if extractor_args:
        opts["extractor_args"] = extractor_args
    return opts


def _discard_cookie_copy(opts: dict) -> None:
    """Borra la copia temporal creada por _runtime_opts, nunca el original."""
    raw = opts.get("cookiefile")
    if not raw:
        return
    path = Path(raw)
    if path.parent != Path(tempfile.gettempdir()) or not path.name.startswith(
        COOKIE_COPY_PREFIX
    ):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


BOT_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "use --cookies",
)

PROXY_FAIL_MARKERS = (
    "sockshttpsconnection",
    "socksconnection",
    "proxyerror",
    "connection refused",
    "connection reset",
    "failed to establish a new connection",
    "timed out",
    "timeout",
    "unable to connect",
    "could not connect",
    "network is unreachable",
    "name or service not known",
)


def _friendly_error(message: str) -> str:
    lower = message.lower()
    if "downloaded file is empty" in lower:
        return (
            "YouTube devolvió un archivo vacío porque el cliente elegido usa "
            "SABR. Define YTDLP_PLAYER_CLIENTS=default,-web_embedded, "
            "actualiza yt-dlp y vuelve a intentarlo."
        )
    if any(marker in lower for marker in BOT_MARKERS):
        return (
            "YouTube bloqueó la IP del servidor con su verificación anti-bot. "
            "Revisa /api/health: si cookies_auth y pot_reachable son true, "
            "la IP está marcada y necesitas PROXY_URL con un proxy "
            "residencial/móvil; recrea el contenedor después de configurarlo."
        )
    if ("proxy" in lower or PROXY_URL) and any(
        marker in lower for marker in PROXY_FAIL_MARKERS
    ):
        return (
            "No se pudo conectar al proxy residencial (tablet/Tailscale). "
            "Comprueba que la tablet esté encendida, con Tailscale activo y "
            "el proxy (microsocks) corriendo. Revisa proxy_reachable en /api/health."
        )
    if "cookiefile" in lower and ("does not exist" in lower or "no such file" in lower):
        return "El archivo de cookies no existe. Revisa COOKIES_FILE y el volumen /cookies."
    return message


def _set_status(vid: str, **fields):
    with status_lock:
        status.setdefault(vid, {}).update(fields)


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _format_duration(seconds) -> str:
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _video_id(value: str) -> str | None:
    """Accept a bare video ID or any common YouTube URL."""
    value = value.strip()
    if VIDEO_ID_RE.fullmatch(value):
        return value

    try:
        parsed = urlparse(value if "://" in value else f"https://{value}")
    except ValueError:
        return None

    host = (parsed.hostname or "").lower().removeprefix("www.")
    candidate = ""

    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/")[0]
    elif host in YOUTUBE_HOSTS:
        if parsed.path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        else:
            match = re.match(r"^/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", parsed.path)
            if match:
                candidate = match.group(1)

    return candidate if VIDEO_ID_RE.fullmatch(candidate) else None


def _set_album(final_file: str, title: str):
    """Usa el título de la canción como álbum, igual que el resto de la biblioteca."""
    if not title:
        return
    try:
        from mutagen.id3 import ID3, TALB

        try:
            tags = ID3(final_file)
        except Exception:
            tags = ID3()
        tags.setall("TALB", [TALB(encoding=3, text=title)])
        tags.save(final_file)
    except Exception:
        pass


def _cleanup_thumbnail(final_file: str):
    path = Path(final_file)
    for ext in (".webp", ".jpg", ".jpeg", ".png"):
        thumb = path.with_suffix(ext)
        try:
            if thumb != path and thumb.is_file():
                thumb.unlink()
        except OSError:
            pass


def _download_worker(vid: str):
    _set_status(vid, state="downloading", status="Iniciando descarga…", progress=0.0)

    def hook(data):
        state = data.get("status")
        if state == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            done = data.get("downloaded_bytes") or 0
            percent = (done / total * 100) if total else None
            speed = data.get("speed")
            label = "Descargando…"
            if percent is not None:
                label = f"Descargando… {percent:.0f}%"
            if speed:
                label += f" · {_human_size(speed)}/s"
            _set_status(
                vid,
                state="downloading",
                status=label,
                progress=round(percent, 1) if percent is not None else None,
            )
        elif state == "finished":
            _set_status(vid, state="converting", status="Convirtiendo a MP3…", progress=100.0)

    opts = {
        **BASE_YDL_OPTS,
        **_runtime_opts(),
        "format": "bestaudio/best",
        "outtmpl": str(MUSIC_DIR / "%(artist,uploader)s" / "%(title)s.%(ext)s"),
        "postprocessors": [
            # JPG es la carátula más compatible con reproductores y Navidrome.
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": MP3_BITRATE},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ],
        "writethumbnail": True,
        "progress_hooks": [hook],
    }

    try:
        url = f"https://www.youtube.com/watch?v={vid}"
        with YoutubeDL(opts) as ydl:
            # Primero metadatos: si la canción ya está en la biblioteca,
            # no se vuelve a descargar aunque se llame a la API directamente.
            probe = ydl.extract_info(url, download=False) or {}
            probe_title = probe.get("title") or ""
            existing = _find_existing(probe_title, probe.get("duration"))
            if existing:
                _remember_download(vid, existing, probe_title)
                _set_status(
                    vid,
                    state="done",
                    status="Ya estaba descargado ✅",
                    progress=100.0,
                    title=probe_title or vid,
                    file=str(MUSIC_DIR / existing),
                    relative=existing,
                    url=_download_url(existing),
                    downloaded=True,
                )
                return
            info = ydl.extract_info(url, download=True)

        requested = (info or {}).get("requested_downloads") or []
        final_file = requested[0].get("filepath") if requested else None
        title = (info or {}).get("title") or ""
        relative = ""
        if final_file:
            _cleanup_thumbnail(final_file)
            _set_album(final_file, title)
            try:
                relative = Path(final_file).relative_to(MUSIC_DIR).as_posix()
            except ValueError:
                relative = Path(final_file).name
            _remember_download(vid, relative, title)

        _set_status(
            vid,
            state="done",
            status="Listo ✅" if final_file else "Listo ✅ (ya estaba descargado)",
            progress=100.0,
            title=title or vid,
            file=final_file or "",
            relative=relative,
            url=f"/files/{quote(relative)}" if relative else "",
        )
    except Exception as exc:  # noqa: BLE001 - show any yt-dlp/fmpeg failure to the user
        message = re.sub(r"^ERROR:\s*", "", " ".join(str(exc).split()), flags=re.I)
        friendly = _friendly_error(message)
        if len(friendly) > 400:
            friendly = friendly[:400] + "…"
        _set_status(vid, state="error", status=f"Error: {friendly}", error=message)
    finally:
        _discard_cookie_copy(opts)


@app.get("/api/search")
def search(q: str = Query(..., min_length=1, max_length=300)):
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Escribe una canción o pega un enlace de YouTube")

    vid = _video_id(query)
    opts = {**BASE_YDL_OPTS, **_runtime_opts(), "extract_flat": True, "skip_download": True}

    try:
        with YoutubeDL(opts) as ydl:
            if vid:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                entries = [info] if info else []
            else:
                info = ydl.extract_info(f"ytsearch12:{query}", download=False)
                entries = (info or {}).get("entries") or []
    except Exception as exc:  # noqa: BLE001
        message = re.sub(r"^ERROR:\s*", "", " ".join(str(exc).split()), flags=re.I)
        raise HTTPException(status_code=502, detail=f"No se pudo buscar: {_friendly_error(message)}") from exc
    finally:
        _discard_cookie_copy(opts)

    results = []
    library = _library_mp3s()
    for entry in entries:
        if not entry or not entry.get("id"):
            continue
        if entry.get("live_status") in {"is_live", "is_upcoming"}:
            continue
        title = entry.get("title") or "Sin título"
        existing = _indexed_download(entry["id"]) or _find_existing(
            title, entry.get("duration"), library
        )
        results.append(
            {
                "id": entry["id"],
                "title": title,
                "channel": entry.get("channel") or entry.get("uploader") or "",
                "duration": _format_duration(entry.get("duration")),
                "thumb": f"https://i.ytimg.com/vi/{entry['id']}/mqdefault.jpg",
                "downloaded": bool(existing),
                "file": existing or "",
                "url": _download_url(existing or ""),
            }
        )
    return results


@app.post("/api/download/{vid}")
def start(vid: str):
    if not VIDEO_ID_RE.fullmatch(vid):
        raise HTTPException(status_code=400, detail="ID de video inválido")

    existing = _indexed_download(vid)
    if existing:
        return {
            "ok": True,
            "already": True,
            "downloaded": True,
            "file": str(MUSIC_DIR / existing),
            "url": _download_url(existing),
        }

    with status_lock:
        current = status.get(vid)
        if current and current.get("state") in ACTIVE_STATES:
            return {"ok": True, "already": True}
        status[vid] = {"state": "queued", "status": "En cola…", "progress": 0.0}

    threading.Thread(target=_download_worker, args=(vid,), daemon=True).start()
    return {"ok": True, "already": False}


@app.get("/api/status/{vid}")
def get_status(vid: str):
    with status_lock:
        return dict(status.get(vid, {"state": "unknown", "status": ""}))


@app.get("/api/health")
def health():
    runtime = _runtime_opts(copy_cookies=False)
    names = _cookie_names(_find_cookie_file())
    return {
        "ok": True,
        "cookies_configured": bool(COOKIES_FILE),
        "cookies_loaded": "cookiefile" in runtime,
        "cookies_auth": {"SID", "SAPISID", "LOGIN_INFO"}.issubset(names),
        "proxy": bool(runtime.get("proxy")),
        "proxy_reachable": _proxy_reachable(),
        "pot_provider": bool(POT_PROVIDER_URL),
        "pot_reachable": _pot_reachable(),
        "player_clients": YTDLP_PLAYER_CLIENTS or "default",
        "mp3_bitrate": MP3_BITRATE,
        "yt_dlp_version": YTDLP_VERSION,
        "music_dir": str(MUSIC_DIR),
    }


@app.get("/", response_class=HTMLResponse)
def index():
    page = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Music DL</title>
<style>
  :root{color-scheme:dark}
  *{box-sizing:border-box}
  body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:760px;margin:0 auto;padding:2rem 1rem 4rem;background:#0f1115;color:#e8eaf0}
  h1{font-size:1.5rem;margin:0 0 1.2rem}
  .search{display:flex;gap:.6rem}
  input{flex:1;min-width:0;padding:.75rem .9rem;border-radius:10px;border:1px solid #2a2f3a;background:#171a21;color:#e8eaf0;font-size:1rem}
  input:focus{outline:2px solid #3b82f6;outline-offset:1px}
  button{padding:.7rem 1rem;border-radius:10px;border:0;background:#2563eb;color:#fff;font-weight:600;font-size:.95rem;cursor:pointer;white-space:nowrap}
  button:hover:not(:disabled){background:#3b82f6}
  button:disabled{opacity:.65;cursor:default}
  button.done{background:#166534;color:#dcfce7;opacity:1;cursor:default}
  .hint{margin:.6rem 0 1.6rem;color:#8b93a7;font-size:.85rem}
  .row{display:flex;gap:.9rem;align-items:center;padding:.7rem;border:1px solid #222735;border-radius:12px;margin:.7rem 0;background:#141821}
  .row img{width:128px;height:72px;object-fit:cover;border-radius:8px;background:#222735;flex:none}
  .meta{flex:1;min-width:0}
  .title{font-weight:600;line-height:1.3;overflow-wrap:anywhere}
  .sub{color:#8b93a7;font-size:.85rem;margin-top:.25rem}
  .status{font-size:.85rem;margin-top:.35rem;color:#8b93a7;overflow-wrap:anywhere}
  .status.working{color:#93c5fd}
  .status.ok{color:#4ade80}
  .status.error{color:#f87171}
  .status a{color:#93c5fd;margin-left:.45rem}
  .msg{color:#f87171;margin-top:1rem}
  @media (max-width:560px){
    .row img{width:96px;height:54px}
    button{padding:.65rem .8rem}
  }
</style>
</head>
<body>
<h1>🎵 Buscar y descargar</h1>
<div class="search">
  <input id="q" placeholder="Canción, artista o enlace de YouTube" autocomplete="off" autofocus>
  <button id="searchBtn">Buscar</button>
</div>
<div class="hint">Escribe y pulsa Enter, o pega el enlace de un video. Los MP3 se guardan en <b>__MUSIC_LABEL__</b>.</div>
<div id="results"></div>
<script>
const input = document.getElementById('q');
const searchBtn = document.getElementById('searchBtn');
const resultsEl = document.getElementById('results');

// Funciona tanto en la raíz del dominio como en una subcarpeta (ej: /music/).
function pageBase() {
  return location.pathname.endsWith('/') ? location.pathname : location.pathname + '/';
}
function api(path) {
  return new URL(path.replace(/^\\//, ''), location.origin + pageBase()).toString();
}
async function readJson(res) {
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    if (!res.ok) throw new Error('HTTP ' + res.status);
    throw new Error('El servidor devolvió HTML en vez de JSON. Revisa que el proxy envíe /api/ a la app.');
  }
}

function youtubeId(value) {
  const s = value.trim();
  if (/^[A-Za-z0-9_-]{11}$/.test(s)) return s;
  let u;
  try { u = new URL(s.includes('://') ? s : 'https://' + s); } catch { return null; }
  const host = u.hostname.toLowerCase().replace(/^www\\./, '');
  if (host === 'youtu.be') {
    const id = (u.pathname.split('/')[1] || '');
    return /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
  }
  if (host === 'youtube.com' || host === 'm.youtube.com' || host === 'music.youtube.com') {
    if (u.pathname === '/watch') {
      const id = u.searchParams.get('v') || '';
      return /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
    }
    const m = u.pathname.match(/^\\/(shorts|embed|live)\\/([A-Za-z0-9_-]{11})/);
    return m ? m[2] : null;
  }
  return null;
}

function showMessage(text) {
  resultsEl.replaceChildren();
  const p = document.createElement('p');
  p.className = 'msg';
  p.textContent = text;
  resultsEl.append(p);
}

function markDownloaded(btn, st, file, url) {
  btn.textContent = 'Ya descargado';
  btn.disabled = true;
  btn.classList.add('done');
  st.className = 'status ok';
  st.replaceChildren();
  const line = document.createElement('span');
  line.textContent = file ? ('En biblioteca: ' + file) : 'Ya está en tu biblioteca';
  st.append(line);
  if (url) {
    const link = document.createElement('a');
    link.href = api(url);
    link.target = '_blank';
    link.rel = 'noopener';
    link.textContent = 'Abrir MP3';
    st.append(link);
  }
}

function render(list) {
  resultsEl.replaceChildren();
  if (!list.length) {
    showMessage('No se encontraron resultados.');
    return;
  }
  for (const v of list) {
    const row = document.createElement('div');
    row.className = 'row';

    const img = document.createElement('img');
    img.src = v.thumb;
    img.alt = '';
    img.loading = 'lazy';

    const meta = document.createElement('div');
    meta.className = 'meta';
    const title = document.createElement('div');
    title.className = 'title';
    title.textContent = v.title;
    const sub = document.createElement('div');
    sub.className = 'sub';
    sub.textContent = [v.channel, v.duration].filter(Boolean).join(' · ');
    const st = document.createElement('div');
    st.className = 'status';
    st.id = 's-' + v.id;
    meta.append(title, sub, st);

    const btn = document.createElement('button');
    if (v.downloaded) {
      markDownloaded(btn, st, v.file, v.url);
    } else {
      btn.textContent = 'Descargar';
      btn.addEventListener('click', () => download(v.id, btn, st));
    }

    row.append(img, meta, btn);
    resultsEl.append(row);
  }
}

async function search() {
  const q = input.value.trim();
  if (!q) return;
  searchBtn.disabled = true;
  resultsEl.replaceChildren();
  const loading = document.createElement('div');
  loading.className = 'hint';
  loading.textContent = 'Buscando…';
  resultsEl.append(loading);
  try {
    const res = await fetch(api('api/search?q=' + encodeURIComponent(q)));
    const body = await readJson(res);
    if (!res.ok) throw new Error(body.detail || ('HTTP ' + res.status));
    render(body);
  } catch (err) {
    showMessage('No se pudo buscar: ' + err.message);
  } finally {
    searchBtn.disabled = false;
  }
}

async function download(id, btn, st) {
  btn.disabled = true;
  btn.classList.remove('done');
  btn.textContent = 'Descargando…';
  st.className = 'status working';
  st.textContent = 'Iniciando…';
  try {
    const res = await fetch(api('api/download/' + encodeURIComponent(id)), { method: 'POST' });
    const body = await readJson(res);
    if (!res.ok) throw new Error(body.detail || ('HTTP ' + res.status));
    if (body.downloaded) {
      markDownloaded(btn, st, body.file, body.url);
      return;
    }
    poll(id, btn, st);
  } catch (err) {
    btn.disabled = false;
    btn.textContent = 'Reintentar';
    st.className = 'status error';
    st.textContent = err.message;
  }
}

async function poll(id, btn, st, failures = 0) {
  try {
    const res = await fetch(api('api/status/' + encodeURIComponent(id)));
    const s = await readJson(res);
    if (!res.ok) throw new Error(s.detail || ('HTTP ' + res.status));
    if (s.state === 'done') {
      st.className = 'status ok';
      st.replaceChildren();
      const line = document.createElement('span');
      line.textContent = s.downloaded
        ? ('Ya estaba en tu biblioteca: ' + (s.relative || s.file || ''))
        : (s.relative ? ('Guardado en: ' + s.relative) : (s.status || 'Listo'));
      st.append(line);
      if (s.url) {
        const link = document.createElement('a');
        link.href = api(s.url);
        link.target = '_blank';
        link.rel = 'noopener';
        link.textContent = 'Abrir MP3';
        st.append(link);
      }
      btn.textContent = 'Descargado ✅';
      btn.disabled = true;
      btn.classList.add('done');
      return;
    }
    if (s.state === 'error') {
      st.className = 'status error';
      st.textContent = s.status || 'Error al descargar';
      btn.disabled = false;
      btn.textContent = 'Reintentar';
      return;
    }
    st.className = 'status working';
    st.textContent = s.status || 'Descargando…';
    if (s.progress != null && s.state === 'downloading') {
      btn.textContent = Math.round(s.progress) + '%';
    } else {
      btn.textContent = 'Descargando…';
    }
    setTimeout(() => poll(id, btn, st), 1000);
  } catch (err) {
    if (failures >= 3) {
      st.className = 'status error';
      st.textContent = err.message || 'No se pudo consultar el estado';
      btn.disabled = false;
      btn.textContent = 'Reintentar';
      return;
    }
    setTimeout(() => poll(id, btn, st, failures + 1), 2000);
  }
}

searchBtn.addEventListener('click', search);
input.addEventListener('keydown', (e) => { if (e.key === 'Enter') search(); });
</script>
</body>
</html>"""
    return page.replace("__MUSIC_LABEL__", escape(MUSIC_DIR_LABEL))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
