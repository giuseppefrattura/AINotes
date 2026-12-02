from __future__ import annotations

import json
import os
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DATA_DIR = Path(os.getenv("DATA_DIR", "/data")).resolve()
STATIC_DIR = Path(__file__).resolve().parent / "static"

AI_BASE_URL = os.getenv("AI_BASE_URL", "http://host.docker.internal:20128/v1").rstrip("/")
AI_API_KEY = os.getenv("AI_API_KEY", "")
AI_DEFAULT_MODEL = os.getenv("AI_DEFAULT_MODEL", "auto")

NOTE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,100}$")
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


# ---------------------------------------------------------------------------
# Lifespan & HTTP client
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        app.state.http_client = client
        yield


app = FastAPI(title="AINotes", version="1.0.0", lifespan=lifespan)
security = HTTPBasic(auto_error=False)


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
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".md.tmp")
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Impossibile scrivere in DATA_DIR ({DATA_DIR}): {exc}. Verifica i permessi (es. chown -R 1000:1000 data).",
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
    content: str = Field(default="")


class AIStreamRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    context: str = Field(default="")
    model: str | None = Field(default=None)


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
async def list_notes(q: str = Query(default="", max_length=200)) -> list[NoteSummary]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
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
async def get_note(note_id: str) -> NoteDetail:
    path = resolve_note_path(note_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")

    raw = path.read_text(encoding="utf-8")
    title, updated_at, body = parse_markdown_file(raw, note_id, path.stat().st_mtime)
    return NoteDetail(id=note_id, title=title, content=body, updated_at=updated_at)


@api_router.post("/notes", response_model=NoteDetail, status_code=status.HTTP_201_CREATED)
async def create_note(payload: NotePayload) -> NoteDetail:
    title = payload.title.strip() or "Senza titolo"
    note_id = generate_note_id(title)
    path = resolve_note_path(note_id)
    updated_at = utc_now_iso()
    write_note_atomic(path, serialize_markdown_file(title, updated_at, payload.content))
    return NoteDetail(id=note_id, title=title, content=payload.content, updated_at=updated_at)


@api_router.put("/notes/{note_id}", response_model=NoteDetail)
async def update_note(note_id: str, payload: NotePayload) -> NoteDetail:
    path = resolve_note_path(note_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")

    title = payload.title.strip() or "Senza titolo"
    updated_at = utc_now_iso()
    write_note_atomic(path, serialize_markdown_file(title, updated_at, payload.content))
    return NoteDetail(id=note_id, title=title, content=payload.content, updated_at=updated_at)


@api_router.delete("/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_note(note_id: str) -> None:
    path = resolve_note_path(note_id)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")
    path.unlink()


# ---------------------------------------------------------------------------
# AI API (9router / OpenAI-compatible)
# ---------------------------------------------------------------------------


def _ai_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if AI_API_KEY:
        headers["Authorization"] = f"Bearer {AI_API_KEY}"
    return headers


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
        error_msg = f"Impossibile raggiungere 9router ({exc})"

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
        user_content = f"{user_content}\n\n---\nContesto:\n{payload.context}"

    request_body = {
        "model": model,
        "stream": True,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }

    async def event_generator() -> AsyncIterator[str]:
        try:
            async with client.stream(
                "POST",
                f"{AI_BASE_URL}/chat/completions",
                headers=_ai_headers(),
                json=request_body,
            ) as upstream:
                if upstream.status_code >= 400:
                    err_body = (await upstream.aread()).decode("utf-8", errors="replace")
                    yield f"data: {json.dumps({'error': f'HTTP {upstream.status_code}: {err_body[:300]}'})}\n\n"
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
        except Exception as exc:
            yield f"data: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


app.include_router(api_router)
