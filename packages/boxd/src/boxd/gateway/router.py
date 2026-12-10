"""OpenAI-compatible gateway (SPEC §8.1, ARCHITECTURE §3.2).

auth (API key → app) → resolve model (alias / assistant / policy) → access check (Chat
only) → assistant instructions → forward to the engine → stream back.
Every response carries ``X-Box-Call-Id`` so clients can send feedback about a call.
Forwarded calls are recorded (``boxd.traces``) unless the app has recording turned off:
streamed answers are teed through ``capture.StreamAssembler`` on their way to the client.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from functools import partial
from typing import Any

import anyio
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from boxd.assistants.access import AccessDenied, check_chat_access
from boxd.assistants.assistants import (
    AGENT_PREFIX,
    list_assistants,
    resolve_target,
    with_instructions,
)
from boxd.assistants.items import apply_settings
from boxd.assistants.usage import UsageCounter
from boxd.auth.api_keys import OPEN_WEBUI_PRESET, authenticate
from boxd.db import Database
from boxd.db.tables import App
from boxd.engines.base import Engine, EngineError
from boxd.gateway.stats import GatewayStats
from boxd.models.aliases import ModelNotAllowed, callable_models, list_aliases
from boxd.traces import capture
from boxd.traces.feedback import api_feedback
from boxd.traces.recorder import CallRecord, Recorder, headers_context

CALL_ID_HEADER = "X-Box-Call-Id"
MAX_BODY_BYTES = 32 * 1024 * 1024  # request bodies over this are refused (413)


class GatewayError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
    """Errors in OpenAI format, so OpenAI client libraries show a readable message."""
    err_type = "server_error" if exc.status >= 500 else "invalid_request_error"
    body = {"error": {"message": exc.message, "type": err_type, "param": None, "code": exc.code}}
    headers = {}
    if call_id := getattr(request.state, "call_id", None):
        headers[CALL_ID_HEADER] = call_id
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=exc.status, headers=headers)


def assign_call_id(request: Request) -> str:
    request.state.call_id = str(uuid.uuid4())
    return request.state.call_id


async def require_app(request: Request) -> App:
    auth = request.headers.get("authorization", "")
    scheme, _, key = auth.partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise GatewayError(
            401, "Missing API key. Send 'Authorization: Bearer <app key>'.", "invalid_api_key"
        )
    db: Database = request.app.state.db
    async with db.session() as session:
        app = await authenticate(session, key.strip())
    if app is None:
        raise GatewayError(401, "Invalid or disabled API key.", "invalid_api_key")
    return app


async def read_json(request: Request) -> Any:
    """The request body as JSON, refusing bodies over MAX_BODY_BYTES before parsing."""
    too_large = GatewayError(
        413,
        f"Request body too large (at most {MAX_BODY_BYTES >> 20} MiB).",
        "request_too_large",
    )
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise too_large
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise too_large
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise GatewayError(400, "Request body must be JSON.") from None


router = APIRouter(prefix="/v1", dependencies=[Depends(assign_call_id)])


@router.get("/models")
async def list_models(request: Request, app: App = Depends(require_app)) -> dict[str, Any]:
    async with request.app.state.db.session() as session:
        if app.preset == OPEN_WEBUI_PRESET:
            # Chat's model picker: chat aliases only (``embed`` is used by document search).
            names = [a.name for a in await list_aliases(session) if a.category == "chat"]
        else:
            try:
                names = await callable_models(session, request.app.state.engine)
            except EngineError as e:  # e.g. Ollama down while any installed model is allowed
                raise GatewayError(503, e.message, e.code) from None
        # Assistants are models too; Open WebUI shows each person only the ones shared
        # with their groups (SPEC §13.2).
        names += [a.slug for a in await list_assistants(session) if a.enabled]
    return {
        "object": "list",
        "data": [{"id": n, "object": "model", "created": 0, "owned_by": "box"} for n in names],
    }


KINDS = {
    "/v1/chat/completions": "chat",
    "/v1/completions": "completion",
    "/v1/embeddings": "embedding",
}


class _CallTrace:
    """One forwarded call: always counted in the gateway stats (heartbeats), recorded as a
    trace only when the app has recording on."""

    def __init__(
        self,
        request: Request,
        app: App,
        path: str,
        body: dict[str, Any],
        model: str,
        agent: str | None = None,
        on_done: Callable[[bool], None] | None = None,
    ):
        self.recorder: Recorder = request.app.state.recorder
        self.stats: GatewayStats = request.app.state.gateway_stats
        self.recording = app.recording
        self.started_at = time.time()
        self._t0 = time.monotonic()
        self.base = {
            "id": request.state.call_id,
            "app_id": app.id,
            "app_preset": app.preset,
            "kind": KINDS[path],
            "alias": body["model"],
            "model": model,
            **headers_context(request.headers),
        }
        if agent and not self.base["agent"]:  # an app's own X-Box-Agent label wins
            self.base["agent"] = agent
        self.on_done = on_done  # usage counting (assistants): called with ok / not ok

    def done(
        self,
        request_body: dict[str, Any],
        status: str,
        response: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        latency = int((time.monotonic() - self._t0) * 1000)
        self.stats.record(latency, ok=status == "ok")
        if self.on_done is not None:
            self.on_done(status != "error")  # an answer the person stopped still counts
        if not self.recording:
            return
        if response is not None and self.base["kind"] == "embedding":
            response = capture.strip_embeddings(response)
        self.recorder.record(
            CallRecord(
                **self.base,
                started_at=self.started_at,
                latency_ms=latency,
                status=status,
                request=request_body,
                response=response,
                error=error,
            )
        )


async def _forward(request: Request, app: App, path: str, streamable: bool = True):
    call_id: str = request.state.call_id
    engine: Engine = request.app.state.engine
    body = await read_json(request)
    if not isinstance(body, dict):
        raise GatewayError(400, "Request body must be a JSON object.")

    requested = body.get("model")
    if not isinstance(requested, str) or not requested.strip():
        raise GatewayError(
            400, "The 'model' field must be a model name. Use 'assistant' for the default model."
        )

    async with request.app.state.db.session() as session:
        try:
            target = await resolve_target(session, engine, requested)
        except ModelNotAllowed as e:
            raise GatewayError(404, e.reason, "model_not_found") from None
        except EngineError as e:
            raise GatewayError(e.status, e.message, e.code) from None
        person = None
        if app.preset == OPEN_WEBUI_PRESET:
            # Chat names the person (Open WebUI sets the header server-side, and the app key
            # is boxd's own): boxd checks access itself, not only Open WebUI (SPEC §13.2).
            email = request.headers.get("x-openwebui-user-email", "").strip()
            try:
                person = await check_chat_access(session, email, target)
            except AccessDenied as e:
                raise GatewayError(403, str(e), "model_access_denied") from None
    model = target.model
    agent = None
    on_done = None
    assistant = target.assistant
    if assistant is not None:
        if path != "/v1/chat/completions":
            raise GatewayError(
                400, f"'{requested}' is an assistant: use /v1/chat/completions.", "wrong_endpoint"
            )
        agent = AGENT_PREFIX + assistant.slug
        # Open WebUI's background tasks (titles, tags, follow-ups) expect a fixed answer
        # format, so they get the plain model.
        if not capture.is_background(body.get("messages") or []):
            usage: UsageCounter = request.app.state.usage
            user_id = person.id if person is not None else None
            on_done = partial(usage.record, "assistant", assistant.id, user_id)
            body = apply_settings(
                {
                    **body,
                    "messages": with_instructions(body.get("messages"), assistant.instructions),
                },
                assistant.model_settings,
            )
    trace = _CallTrace(request, app, path, body, model, agent, on_done)
    upstream_body = {**body, "model": model}
    headers = {CALL_ID_HEADER: call_id}
    stream = streamable and bool(body.get("stream"))

    client_wants_usage = True
    if stream and trace.recording:
        # Ask for token usage so it's recorded; drop that extra chunk unless the client
        # asked for it too.
        opts = body.get("stream_options")
        opts = opts if isinstance(opts, dict) else {}
        client_wants_usage = bool(opts.get("include_usage"))
        upstream_body["stream_options"] = {**opts, "include_usage": True}

    try:
        if stream:
            chunks = await engine.open_stream(path, upstream_body)
        else:
            data = await engine.request(path, upstream_body)
    except EngineError as e:
        trace.done(body, "error", error=e.message)
        raise GatewayError(e.status, e.message, e.code) from None

    if not stream:
        trace.done(body, "ok", data)
        return JSONResponse(data, headers=headers)
    headers["Cache-Control"] = "no-cache"
    chunks = _tee(chunks, trace, body, client_wants_usage)
    return StreamingResponse(chunks, media_type="text/event-stream", headers=headers)


async def _tee(
    upstream: AsyncIterator[bytes],
    trace: _CallTrace,
    request_body: dict[str, Any],
    client_wants_usage: bool,
) -> AsyncIterator[bytes]:
    """Pass SSE events through to the client while reassembling the answer for the trace.
    If the client goes away mid-answer the call is recorded as ``aborted``."""
    splitter = capture.SSESplitter()
    assembler = capture.StreamAssembler()
    status, error = "aborted", None

    def events(raw: list[bytes]) -> bytes:
        out = []
        for event in raw:
            data = capture.event_data(event)
            if data is not None:
                assembler.add(data)
                if not client_wants_usage and capture.is_usage_only(data):
                    continue
            out.append(event)
        return b"".join(out)

    try:
        async for chunk in upstream:
            if out := events(splitter.feed(chunk)):
                yield out
        if rest := splitter.rest():
            yield events([rest]) or b""
        if assembler.error:
            status, error = "error", assembler.error
        elif assembler.done:
            status = "ok"
        else:
            status, error = "error", "The model's answer ended early."
    except Exception as e:
        status, error = "error", str(e) or type(e).__name__
        raise
    finally:
        trace.done(request_body, status, assembler.result(), error)
        aclose = getattr(upstream, "aclose", None)
        if aclose is not None:
            # Close the engine connection even when the client went away (this task is
            # being cancelled): that's what tells Ollama to stop generating.
            with anyio.move_on_after(5, shield=True):
                await aclose()


@router.post("/chat/completions")
async def chat_completions(request: Request, app: App = Depends(require_app)):
    return await _forward(request, app, "/v1/chat/completions")


@router.post("/completions")
async def completions(request: Request, app: App = Depends(require_app)):
    return await _forward(request, app, "/v1/completions")


@router.post("/embeddings")
async def embeddings(request: Request, app: App = Depends(require_app)):
    return await _forward(request, app, "/v1/embeddings", streamable=False)


@router.post("/box/feedback")
async def feedback(request: Request, app: App = Depends(require_app)) -> dict[str, Any]:
    """Rate a call or session, or send a corrected answer (SPEC §9.4)."""
    body = await read_json(request)
    try:
        return await api_feedback(request.app.state, app, body)
    except LookupError as e:
        raise GatewayError(404, str(e), "not_found") from None
    except ValueError as e:
        raise GatewayError(400, str(e)) from None


# Must stay the last route on the router: anything else under /v1 (e.g. the audio API,
# which comes later) gets an OpenAI-shaped 404 instead of the SPA's 405/404.
@router.api_route(
    "/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False
)
async def unknown_endpoint(path: str):
    raise GatewayError(404, f"Unknown endpoint: /v1/{path}", "unknown_url")


async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Bugs still get a JSON body (OpenAI-shaped under /v1). Starlette logs the traceback."""
    if request.url.path.startswith("/v1/"):
        return await gateway_error_handler(
            request, GatewayError(500, "Internal error in the box gateway.")
        )
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


def install(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)
    app.include_router(router)
