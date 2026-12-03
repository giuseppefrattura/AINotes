from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from youtube_transcript_api import (
    AgeRestricted,
    IpBlocked,
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeTranscriptApi,
)

logger = logging.getLogger("ainotes")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DATA_DIR = Path(os.getenv("DATA_DIR", "/data")).resolve()
STATIC_DIR = Path(__file__).resolve().parent / "static"

AI_BASE_URL = os.getenv("AI_BASE_URL", "http://host.docker.internal:20128/v1").rstrip("/")
AI_API_KEY = os.getenv("AI_API_KEY", "")
AI_DEFAULT_MODEL = os.getenv("AI_DEFAULT_MODEL", "auto")

NOTE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,100}$")
FRONTMATTER_RE = re.compile(
    r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n(?:\r?\n)?|$)(.*)$",
    re.DOTALL,
)
YOUTUBE_ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
MAX_YOUTUBE_TRANSCRIPT_CHARS = 80_000
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


# ---------------------------------------------------------------------------
# Lifespan & HTTP client
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if not os.getenv("APP_USER") or not os.getenv("APP_PASSWORD"):
        logger.error("APP_USER and APP_PASSWORD must be configured; requests will fail with 500.")
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Could not initialize DATA_DIR (%s): %s", DATA_DIR, exc)

    timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        app.state.http_client = client
        yield


app = FastAPI(title="AINotes", version="1.0.0", lifespan=lifespan)
security = HTTPBasic(auto_error=False)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


# ---------------------------------------------------------------------------
# Authentication (HTTP Basic Auth, constant-time)
# ---------------------------------------------------------------------------


def verify_credentials(
    credentials: HTTPBasicCredentials | None = Depends(security),
) -> str:
    expected_user = os.getenv("APP_USER", "")
    expected_password = os.getenv("APP_PASSWORD", "")

    if not expected_user or not expected_password:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="APP_USER and APP_PASSWORD must be configured.",
        )

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": 'Basic realm="AINotes"'},
        )

    user_ok = secrets.compare_digest(
        credentials.username.encode("utf-8"),
        expected_user.encode("utf-8"),
    )
    pass_ok = secrets.compare_digest(
        credentials.password.encode("utf-8"),
        expected_password.encode("utf-8"),
    )

    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": 'Basic realm="AINotes"'},
        )

    return credentials.username


# ---------------------------------------------------------------------------
# Markdown / Frontmatter Helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        try:
            decoded = json.loads(val)
            return str(decoded)
        except json.JSONDecodeError:
            return val[1:-1]
    if len(val) >= 2 and val.startswith("'") and val.endswith("'"):
        return val[1:-1].replace("''", "'")
    return val


def parse_markdown_file(raw_text: str, fallback_id: str, mtime: float) -> tuple[str, str, str]:
    """Return (title, updated_at, body) from a Markdown file with optional YAML frontmatter."""
    match = FRONTMATTER_RE.match(raw_text)
    title = fallback_id
    updated_at = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = raw_text

    if match:
        header_block, body = match.group(1), match.group(2)
        for line in header_block.splitlines():
            if ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip()
            if key == "title":
                parsed_title = _parse_yaml_scalar(value)
                if parsed_title:
                    title = parsed_title
            elif key == "updated_at":
                parsed_ts = _parse_yaml_scalar(value)
                if parsed_ts:
                    updated_at = parsed_ts

    return title, updated_at, body


def serialize_markdown_file(title: str, updated_at: str, content: str) -> str:
    safe_title = json.dumps(title.strip() or "Senza titolo", ensure_ascii=False)
    safe_updated = json.dumps(updated_at, ensure_ascii=False)
    return f"---\ntitle: {safe_title}\nupdated_at: {safe_updated}\n---\n\n{content}"


def resolve_note_path(note_id: str) -> Path:
    if not NOTE_ID_RE.match(note_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid note ID")
    target = (DATA_DIR / f"{note_id}.md").resolve()
    if target.parent != DATA_DIR:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid note path")
    return target


def generate_note_id(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]
    suffix = uuid.uuid4().hex[:8]
    return f"{slug}-{suffix}" if slug else f"note-{suffix}"


def write_note_atomic(path: Path, text: str) -> None:
    tmp_name: str | None = None
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=DATA_DIR,
            prefix=f".{path.stem}-",
            suffix=".tmp",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except OSError as exc:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        logger.exception("Failed to write note %s", path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Impossibile salvare la nota sul server. Verifica i permessi della directory dati.",
        ) from exc


def make_preview(content: str, limit: int = 120) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class NoteSummary(BaseModel):
    id: str
    title: str
    updated_at: str
    preview: str


class NoteDetail(BaseModel):
    id: str
    title: str
    content: str
    updated_at: str


class NotePayload(BaseModel):
    title: str = Field(default="Senza titolo", max_length=200)
    content: str = Field(default="", max_length=1_000_000)


class AIStreamRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    context: str = Field(default="", max_length=200_000)
    model: str | None = Field(default=None, max_length=200)


class YouTubeSummarizeRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    prompt: str | None = Field(default=None, max_length=2000)


# ---------------------------------------------------------------------------
# UI Route
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def serve_index(_user: str = Depends(verify_credentials)) -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_path, media_type="text/html; charset=utf-8")


# ---------------------------------------------------------------------------
# Notes API
# ---------------------------------------------------------------------------

api_router = APIRouter(prefix="/api", dependencies=[Depends(verify_credentials)])


@api_router.get("/notes", response_model=list[NoteSummary])
def list_notes(q: str = Query(default="", max_length=200)) -> list[NoteSummary]:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.exception("Failed to access DATA_DIR")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Impossibile accedere alla directory delle note.",
        ) from exc

    query = q.strip().lower()
    notes: list[NoteSummary] = []

    for md_file in DATA_DIR.glob("*.md"):
        if not md_file.is_file():
            continue
        note_id = md_file.stem
        try:
            raw = md_file.read_text(encoding="utf-8")
            stat = md_file.stat()
        except OSError:
            continue

        title, updated_at, body = parse_markdown_file(raw, note_id, stat.st_mtime)
        if query and query not in title.lower() and query not in body.lower():
            continue

        notes.append(
            NoteSummary(
                id=note_id,
                title=title,
                updated_at=updated_at,
                preview=make_preview(body),
            )
        )

    notes.sort(key=lambda n: n.updated_at, reverse=True)
    return notes


@api_router.get("/notes/{note_id}", response_model=NoteDetail)
def get_note(note_id: str) -> NoteDetail:
    path = resolve_note_path(note_id)
    try:
        raw = path.read_text(encoding="utf-8")
        stat = path.stat()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found") from exc
    except OSError as exc:
        logger.exception("Failed to read note %s", path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Impossibile leggere la nota sul server.",
        ) from exc

    title, updated_at, body = parse_markdown_file(raw, note_id, stat.st_mtime)
    return NoteDetail(id=note_id, title=title, content=body, updated_at=updated_at)


@api_router.post("/notes", response_model=NoteDetail, status_code=status.HTTP_201_CREATED)
def create_note(payload: NotePayload) -> NoteDetail:
    title = payload.title.strip() or "Senza titolo"
    note_id = generate_note_id(title)
    path = resolve_note_path(note_id)
    updated_at = utc_now_iso()
    write_note_atomic(path, serialize_markdown_file(title, updated_at, payload.content))
    return NoteDetail(id=note_id, title=title, content=payload.content, updated_at=updated_at)


@api_router.put("/notes/{note_id}", response_model=NoteDetail)
def update_note(note_id: str, payload: NotePayload) -> NoteDetail:
    path = resolve_note_path(note_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")

    title = payload.title.strip() or "Senza titolo"
    updated_at = utc_now_iso()
    write_note_atomic(path, serialize_markdown_file(title, updated_at, payload.content))
    return NoteDetail(id=note_id, title=title, content=payload.content, updated_at=updated_at)


@api_router.delete("/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_note(note_id: str) -> None:
    path = resolve_note_path(note_id)
    try:
        path.unlink()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found") from exc
    except OSError as exc:
        logger.exception("Failed to delete note %s", path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Impossibile eliminare la nota sul server.",
        ) from exc


# ---------------------------------------------------------------------------
# AI API (9router / OpenAI-compatible)
# ---------------------------------------------------------------------------


def _ai_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if AI_API_KEY:
        headers["Authorization"] = f"Bearer {AI_API_KEY}"
    return headers


def extract_youtube_video_id(url: str) -> str | None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_ALLOWED_HOSTS:
        return None

    parts = [part for part in parsed.path.split("/") if part]
    candidate: str | None = None
    if host == "youtu.be":
        candidate = parts[0] if parts else None
    elif parsed.path == "/watch":
        candidate = parse_qs(parsed.query).get("v", [None])[0]
    elif len(parts) >= 2 and parts[0] in {"shorts", "embed", "live"}:
        candidate = parts[1]

    if candidate and YOUTUBE_VIDEO_ID_RE.match(candidate):
        return candidate
    return None


def format_timestamp_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _fetch_youtube_transcript_sync(video_id: str) -> tuple[str, str, bool]:
    transcript_list = YouTubeTranscriptApi().list(video_id)
    try:
        transcript = transcript_list.find_transcript(["it", "en"])
    except NoTranscriptFound:
        transcript = next(iter(transcript_list), None)
        if transcript is None:
            raise

    snippets = list(transcript.fetch())
    if not snippets:
        raise NoTranscriptFound(video_id, ["it", "en"], transcript_list)

    lines: list[str] = []
    current_group: list[str] = []
    group_start: float | None = None

    for snippet in snippets:
        text = re.sub(r"\s+", " ", getattr(snippet, "text", "")).strip()
        if not text:
            continue
        start = float(getattr(snippet, "start", 0.0))
        if group_start is None:
            group_start = start
        elif start - group_start >= 30.0 and current_group:
            lines.append(f"[{format_timestamp_mmss(group_start)}] {' '.join(current_group)}")
            current_group = []
            group_start = start
        current_group.append(text)

    if current_group and group_start is not None:
        lines.append(f"[{format_timestamp_mmss(group_start)}] {' '.join(current_group)}")

    if not lines:
        raise NoTranscriptFound(video_id, ["it", "en"], transcript_list)

    formatted = "\n".join(lines)
    truncated = len(formatted) > MAX_YOUTUBE_TRANSCRIPT_CHARS
    if truncated:
        formatted = formatted[:MAX_YOUTUBE_TRANSCRIPT_CHARS].rstrip()
    return formatted, transcript.language_code, truncated


async def _fetch_youtube_metadata(client: httpx.AsyncClient, video_id: str) -> tuple[str, str]:
    try:
        resp = await client.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=5.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("title", "")).strip(), str(data.get("author_name", "")).strip()
    except Exception as exc:
        logger.debug("YouTube oEmbed unavailable for %s: %s", video_id, exc)
    return "", ""


async def _stream_openai_chat(
    client: httpx.AsyncClient,
    model: str,
    messages: list[dict[str, str]],
) -> AsyncIterator[str]:
    request_body = {
        "model": model,
        "stream": True,
        "messages": messages,
    }
    try:
        async with client.stream(
            "POST",
            f"{AI_BASE_URL}/chat/completions",
            headers=_ai_headers(),
            json=request_body,
        ) as upstream:
            if upstream.status_code >= 400:
                err_body = (await upstream.aread()).decode("utf-8", errors="replace")
                logger.warning("9router /chat/completions HTTP %s: %s", upstream.status_code, err_body[:500])
                yield f"data: {json.dumps({'error': f'Errore dal servizio AI (HTTP {upstream.status_code}).'})}\n\n"
                return

            async for line in upstream.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[len("data:") :].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                token = delta.get("content")
                if token:
                    yield f"data: {json.dumps({'token': token}, ensure_ascii=False)}\n\n"

        yield f"data: {json.dumps({'done': True})}\n\n"
    except Exception:
        logger.exception("9router stream error")
        yield f"data: {json.dumps({'error': 'Connessione al servizio AI interrotta.'}, ensure_ascii=False)}\n\n"


@api_router.get("/ai/models")
async def list_ai_models() -> dict[str, object]:
    client: httpx.AsyncClient = app.state.http_client
    models: list[str] = []
    error_msg: str | None = None

    try:
        resp = await client.get(f"{AI_BASE_URL}/models", headers=_ai_headers(), timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        raw_items = data.get("data", []) if isinstance(data, dict) else []
        for item in raw_items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                models.append(item["id"])
    except Exception as exc:
        logger.warning("9router /models error: %s", exc)
        error_msg = "Servizio AI non raggiungibile."

    if AI_DEFAULT_MODEL and AI_DEFAULT_MODEL not in models:
        models.insert(0, AI_DEFAULT_MODEL)

    return {
        "models": models,
        "default_model": AI_DEFAULT_MODEL,
        "error": error_msg,
    }


@api_router.post("/ai/stream")
async def stream_ai_completion(payload: AIStreamRequest) -> StreamingResponse:
    client: httpx.AsyncClient = app.state.http_client
    model = (payload.model or AI_DEFAULT_MODEL).strip() or AI_DEFAULT_MODEL

    system_prompt = (
        "Sei un assistente AI integrato in AINotes, un editor di note Markdown e snippet di codice. "
        "Rispondi in modo chiaro, preciso e ben formattato in Markdown. "
        "Quando ti viene chiesto di modificare, riassumere, tradurre o formattare un testo, "
        "restituisci direttamente il risultato pronto per essere inserito nella nota, senza preamboli superflui."
    )

    user_content = payload.prompt.strip()
    if payload.context.strip():
        user_content = f"{user_content}\n\n<context>\n{payload.context}\n</context>"

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    return StreamingResponse(
        _stream_openai_chat(client, model, messages),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@api_router.post("/youtube/summarize")
async def summarize_youtube_video(payload: YouTubeSummarizeRequest) -> StreamingResponse:
    video_id = extract_youtube_video_id(payload.url)
    if not video_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="URL YouTube non valido.")

    client: httpx.AsyncClient = app.state.http_client
    model = (payload.model or AI_DEFAULT_MODEL).strip() or AI_DEFAULT_MODEL
    extra_prompt = (payload.prompt or "").strip()

    async def event_generator() -> AsyncIterator[str]:
        meta_task = asyncio.create_task(_fetch_youtube_metadata(client, video_id))
        try:
            transcript_text, lang_code, truncated = await asyncio.to_thread(
                _fetch_youtube_transcript_sync, video_id
            )
        except TranscriptsDisabled:
            meta_task.cancel()
            yield f"data: {json.dumps({'error': 'I sottotitoli sono disabilitati per questo video.'})}\n\n"
            return
        except NoTranscriptFound:
            meta_task.cancel()
            yield f"data: {json.dumps({'error': 'Nessuna trascrizione o sottotitolo disponibile per questo video.'})}\n\n"
            return
        except (VideoUnavailable, AgeRestricted, VideoUnplayable):
            meta_task.cancel()
            yield f"data: {json.dumps({'error': 'Video YouTube non disponibile o privato.'})}\n\n"
            return
        except (RequestBlocked, IpBlocked):
            meta_task.cancel()
            yield f"data: {json.dumps({'error': 'YouTube ha bloccato temporaneamente il recupero dei sottotitoli da questo server.'})}\n\n"
            return
        except Exception:
            meta_task.cancel()
            logger.exception("Unexpected error fetching YouTube transcript for %s", video_id)
            yield f"data: {json.dumps({'error': 'Impossibile recuperare la trascrizione del video.'})}\n\n"
            return

        title, author = await meta_task
        meta_payload = {
            "video_id": video_id,
            "title": title,
            "author": author,
            "language": lang_code,
            "truncated": truncated,
        }
        yield f"data: {json.dumps({'meta': meta_payload}, ensure_ascii=False)}\n\n"

        system_prompt = (
            "Sei un assistente AI integrato in AINotes. Il tuo compito è riassumere video YouTube "
            "a partire dalla loro trascrizione con timestamp. Scrivi sempre in italiano in Markdown chiaro e conciso, "
            "pronto per essere inserito direttamente in una nota, senza preamboli."
        )

        header_lines = [f"Video ID: {video_id}"]
        if title:
            header_lines.append(f"Titolo: {title}")
        if author:
            header_lines.append(f"Canale: {author}")
        header_lines.append(f"Lingua trascrizione: {lang_code}")
        if truncated:
            header_lines.append("Nota: la trascrizione è stata troncata per limiti di lunghezza.")

        instruction = (
            "Produci un riassunto Markdown strutturato con:\n"
            "1. **Sintesi breve** (2-4 frasi)\n"
            "2. **Punti chiave** con i relativi timestamp `[mm:ss]`\n"
            "3. **Conclusioni / Takeaway**"
        )
        if extra_prompt:
            instruction += f"\n\nIstruzione aggiuntiva dell'utente: {extra_prompt}"

        user_content = (
            f"{instruction}\n\n"
            + "\n".join(header_lines)
            + f"\n\n<transcript>\n{transcript_text}\n</transcript>"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        async for chunk in _stream_openai_chat(client, model, messages):
            yield chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


app.include_router(api_router)
