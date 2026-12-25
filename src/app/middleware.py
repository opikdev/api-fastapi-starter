"""ASGI middleware, outermost first: request IDs and logs, headers, CORS, HEAD, and /v1 guards."""

import logging
import secrets
import time
from contextvars import ContextVar

from opentelemetry import trace
from opentelemetry.trace import StatusCode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import ratelimit
from app.problems import ProblemError, Slug

MAX_BODY_BYTES = 100 * 1024
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Strict-Transport-Security": "max-age=15552000; includeSubDomains",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}
API_CSP = "default-src 'none'; frame-ancestors 'none'"
DOCS_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
DOCS_PATH = "/docs"
HEALTH_PATHS = {"/healthz", "/readyz"}

# Response headers a browser script may read. Browsers hide every other non-basic header.
EXPOSED_HEADERS = ", ".join(
    [
        "ETag",
        "Location",
        "X-Request-Id",
        "Retry-After",
        "RateLimit",
        "RateLimit-Policy",
        "Idempotency-Replayed",
    ]
)

request_id: ContextVar[str] = ContextVar("request_id", default="")
logger = logging.getLogger("app.http")


async def _send_problem(scope: Scope, send: Send, problem: ProblemError) -> None:
    async def receive() -> Message:  # pragma: no cover - the response never reads the body
        return {"type": "http.request", "body": b""}

    await problem.response(scope["path"])(scope, receive, send)


class RequestContext:
    """Gives each request an ID, adds security headers, and logs it once it completes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = secrets.token_hex(16)
        token = request_id.set(rid)
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                status, response_started = message["status"], True
                headers = MutableHeaders(scope=message)
                headers["X-Request-Id"] = rid
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                headers["Content-Security-Policy"] = (
                    DOCS_CSP if _is_docs(scope["path"]) else API_CSP
                )
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as error:
            # The error boundary: log and trace the real error, and show the client only an ID.
            logger.exception("Unhandled error", extra={"requestId": rid})
            span = trace.get_current_span()
            span.record_exception(error)
            span.set_status(StatusCode.ERROR, "unhandled error")
            if not response_started:
                problem = ProblemError(
                    Slug.INTERNAL_ERROR,
                    f"Something went wrong on our side. Retry, and quote request {rid} if it persists.",
                )
                await _send_problem(scope, send_with_headers, problem)
        finally:
            logger.log(
                logging.DEBUG if scope["path"] in HEALTH_PATHS else logging.INFO,
                "Request completed",
                extra={
                    "requestId": rid,
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status,
                    "durationMs": round((time.perf_counter() - started) * 1000),
                },
            )
            request_id.reset(token)


class Cors:
    """Allows only the configured browser origins, and only on /v1."""

    def __init__(self, app: ASGIApp, origins: list[str]) -> None:
        self.app = app
        self.origins = set(origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        origin = Headers(scope=scope).get("origin") if scope["type"] == "http" else None
        if not origin or origin not in self.origins or not scope["path"].startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        if scope["method"] == "OPTIONS":
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": [
                        (b"access-control-allow-origin", origin.encode()),
                        (b"vary", b"Origin"),
                        (b"access-control-allow-methods", b"GET, POST, PATCH, DELETE"),
                        (
                            b"access-control-allow-headers",
                            b"Authorization, Content-Type, Idempotency-Key, If-Match",
                        ),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_origin(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Access-Control-Allow-Origin"] = origin
                headers["Access-Control-Expose-Headers"] = EXPOSED_HEADERS
                headers.append("Vary", "Origin")
            await send(message)

        await self.app(scope, receive, send_with_origin)


class HeadAsGet:
    """Answers HEAD like GET without a body, so routes only need GET."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "HEAD":
            await self.app(scope, receive, send)
            return

        async def send_headers_only(message: Message) -> None:
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, send_headers_only)


class CrossOrigin:
    """On /v1: blocks cross-origin browser requests that change data, like Go's CrossOriginProtection."""

    def __init__(self, app: ASGIApp, origins: list[str]) -> None:
        self.app = app
        self.origins = set(origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/") or self._allows(scope):
            await self.app(scope, receive, send)
            return
        problem = ProblemError(
            Slug.FORBIDDEN,
            "Cross-origin requests that change data are blocked. Send the request from the same "
            "origin, or add the origin to CORS_ORIGINS.",
        )
        await _send_problem(scope, send, problem)

    def _allows(self, scope: Scope) -> bool:
        if scope["method"] in SAFE_METHODS:
            return True
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin in self.origins:
            return True
        if fetch_site := headers.get("sec-fetch-site"):
            return fetch_site in {"same-origin", "none"}
        return origin is None or origin.partition("://")[2] == headers.get("host")


class GuardV1:
    """On /v1: counts the global rate limit, caps the body at 100 KiB, and requires JSON bodies.

    It also stamps every /v1 response with `Cache-Control: no-store` and the RateLimit fields of
    every limit counted during the request, including limits counted by routes.
    """

    def __init__(
        self,
        app: ASGIApp,
        sessions: async_sessionmaker[AsyncSession],
        limit: int,
        proxy_hops: int,
    ) -> None:
        self.app = app
        self.sessions = sessions
        self.policy = ratelimit.Policy("global", limit, 60)
        self.proxy_hops = proxy_hops

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        counted = ratelimit.usages(scope)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                for name, value in ratelimit.response_headers(counted).items():
                    headers[name] = value
            await send(message)

        headers = Headers(scope=scope)
        try:
            async with self.sessions() as session:
                client = ratelimit.client_key(HTTPConnection(scope), self.proxy_hops)
                await ratelimit.enforce(session, scope, f"global:{client}", self.policy)
            self._check_length(headers)
        except ProblemError as problem:
            await _send_problem(scope, send_with_headers, problem)
            return

        # Read the body up front, so a chunked body over the limit gets a 413 before the app runs.
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                break
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY_BYTES:
                too_large = ProblemError(Slug.PAYLOAD_TOO_LARGE, _too_large())
                await _send_problem(scope, send_with_headers, too_large)
                return
        try:
            # The body, not its headers, because a proxy can send an empty one in chunks.
            self._check_content_type(scope, headers, body)
        except ProblemError as problem:
            await _send_problem(scope, send_with_headers, problem)
            return
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send_with_headers)

    @staticmethod
    def _check_length(headers: Headers) -> None:
        length = headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
            raise ProblemError(Slug.PAYLOAD_TOO_LARGE, _too_large())

    @staticmethod
    def _check_content_type(scope: Scope, headers: Headers, body: bytes) -> None:
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if (
            scope["method"] in {"POST", "PATCH", "PUT", "DELETE"}
            and body
            and content_type != "application/json"
        ):
            raise ProblemError(
                Slug.UNSUPPORTED_MEDIA_TYPE,
                "Send the body as JSON, with the header Content-Type: application/json.",
            )


def _is_docs(path: str) -> bool:
    return path == DOCS_PATH or path.startswith(f"{DOCS_PATH}/")


def _too_large() -> str:
    return f"The request body is over the {MAX_BODY_BYTES}-byte limit."
