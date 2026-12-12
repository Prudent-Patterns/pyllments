"""
The HTTP transport every REST chat backend shares.

A backend builds its own URL, headers and body; this module sends them, through
the Workers ``fetch`` inside a Cloudflare Worker and the standard library
elsewhere, retries what failed before the first chunk, and turns a streamed
response into the JSON objects of its server-sent events.
"""

import asyncio
import codecs
import contextlib
import contextvars
import json
import urllib.error
import urllib.request
from typing import Any, AsyncIterator

import param

from pyllments.base.model_base import Model

DONE = object()
_UNSET = object()

_REQ_FIRST_BYTE_TIMEOUT: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "pyllments_first_byte_timeout", default=_UNSET
)
_REQ_STREAM_IDLE_TIMEOUT: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "pyllments_stream_idle_timeout", default=_UNSET
)


class _AttrMap:
    """Attribute access over a JSON object so MessageModel can read OpenAI-shaped chunks."""

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any]):
        object.__setattr__(self, "_data", data)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return wrap_json(self._data.get(name))

    def model_dump(self) -> dict[str, Any]:
        return self._data


def wrap_json(value: Any):
    """A chunk dict as the attribute-access object MessageModel reads."""
    if isinstance(value, dict):
        return _AttrMap(value)
    if isinstance(value, list):
        return [wrap_json(item) for item in value]
    return value


def parse_sse_line(line: str):
    """The JSON object on a ``data:`` line, ``DONE`` for ``[DONE]``, or None.

    ``event:`` lines are skipped: every provider here repeats the event name as
    the ``type`` field of its data.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith(":"):
        return None
    if not stripped.startswith("data:"):
        return None
    data = stripped[5:].strip()
    if data == "[DONE]":
        return DONE
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


_CONTEXT_TOO_LONG_MARKERS = (
    "prompt is too long",
    "context_length_exceeded",
    "maximum context length",
    "input is too long",
    "too many tokens",
    "exceeds the maximum number of tokens",
    "exceeds the context window",
)

# The provider's own error type, where its body names one (Anthropic, OpenAI).
_KIND_BY_ERROR_TYPE = {
    "overloaded_error": "overloaded",
    "rate_limit_error": "rate_limited",
    "rate_limit_exceeded": "rate_limited",
    "api_error": "server",
    "server_error": "server",
    "timeout_error": "timeout",
    "authentication_error": "auth",
    "permission_error": "auth",
    "invalid_request_error": "bad_request",
    "not_found_error": "bad_request",
    "request_too_large": "bad_request",
}

_RETRYABLE_KINDS = frozenset({"rate_limited", "overloaded", "server", "timeout", "network"})

PROVIDER_ERROR_KINDS = (
    "rate_limited",
    "overloaded",
    "server",
    "timeout",
    "network",
    "bad_request",
    "auth",
    "context_too_long",
    "refused",
    "stalled",
)


class ProviderError(Exception):
    """
    A model provider call that failed, described for the code that decides what next.

    ``kind`` is one of ``PROVIDER_ERROR_KINDS``. ``phase`` is ``"request"`` when it
    failed before the first chunk arrived (nothing downstream has seen output, so a
    retry is invisible) and ``"stream"`` after it. ``retryable`` says whether the
    same request could succeed if sent again: the provider was busy, the line
    dropped, or it timed out; never a bad request. Only a ``"request"``-phase
    failure is retried by the transport; a ``"stream"`` one ends the run.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status: int | None = None,
        phase: str = "request",
        retryable: bool | None = None,
        body: Any = None,
    ):
        super().__init__(message)
        if kind not in PROVIDER_ERROR_KINDS:
            raise ValueError(f"Unknown provider error kind {kind!r}")
        if phase not in ("request", "stream"):
            raise ValueError(f"Unknown provider error phase {phase!r}")
        self.kind = kind
        self.status = status
        self.phase = phase
        self.retryable = kind in _RETRYABLE_KINDS if retryable is None else bool(retryable)
        self.body = body

    def in_stream(self) -> "ProviderError":
        """The same failure, marked as having happened after output began."""
        self.phase = "stream"
        return self


class ContextTooLongError(ProviderError, ValueError):
    """The provider refused the request because the prompt passes its context window."""

    def __init__(self, message: str, *, status: int | None = 400, body: Any = None):
        super().__init__(message, kind="context_too_long", status=status, body=body)


def is_context_too_long(payload: Any, status: int | None = None) -> bool:
    """Return True if an HTTP 400 provider error indicates the prompt exceeded the context window."""
    if status is not None and status not in (400, 413):
        return False
    text = str(payload).lower()
    return any(marker in text for marker in _CONTEXT_TOO_LONG_MARKERS)


def _error_type(payload: Any) -> str | None:
    """The ``error.type`` (or ``code``) a provider put in its JSON error body."""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        found = error.get("type") or error.get("code")
        return str(found) if found else None
    if isinstance(error, str):
        return error
    found = payload.get("type") if payload.get("type") != "error" else None
    return str(found) if found else None


def error_kind(payload: Any, status: int | None) -> str:
    """Classify a provider error by its HTTP status, then the error type its body names."""
    if is_context_too_long(payload, status):
        return "context_too_long"
    by_type = _KIND_BY_ERROR_TYPE.get(_error_type(payload) or "")
    if by_type is not None:
        return by_type
    if status is None:
        return "server"
    if status == 429:
        return "rate_limited"
    if status in (503, 529):
        return "overloaded"
    if status in (408, 504):
        return "timeout"
    if status >= 500:
        return "server"
    if status in (401, 403):
        return "auth"
    return "bad_request"


def provider_error(label: str, payload: Any, status: int | None = None, *, phase: str = "request") -> ProviderError:
    """The ProviderError for an HTTP error response, or an error event inside a stream."""
    prefix = f"{label} ({status})" if status is not None else label
    message = f"{prefix}: {payload}"
    kind = error_kind(payload, status)
    if kind == "context_too_long":
        error: ProviderError = ContextTooLongError(message, status=status, body=payload)
    else:
        error = ProviderError(message, kind=kind, status=status, body=payload)
    error.phase = phase
    return error


def is_transient(exc: BaseException) -> bool:
    """Worth sending again: a retryable provider failure from before any output."""
    if isinstance(exc, ProviderError):
        return exc.retryable and exc.phase == "request"
    return isinstance(exc, (ConnectionError, OSError)) and not isinstance(exc, TimeoutError)


def js_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if hasattr(value, "to_py"):
        converted = value.to_py()
        if isinstance(converted, (bytes, bytearray, memoryview)):
            return bytes(converted)
        try:
            return bytes(converted)
        except Exception:
            pass
    return bytes(value)


class HttpChatModel(Model):
    """Base for chat backends that POST JSON to a provider's REST API."""

    transport_retries = param.Integer(
        default=2,
        bounds=(0, None),
        doc=(
            "Retries of a request that failed before its first chunk arrived, on a rate "
            "limit, an overload, a 5xx or a timeout. The model never sees these."
        ),
    )
    retry_backoff = param.Number(default=0.5, doc="Seconds before the first retry; doubles each time")
    first_byte_timeout = param.Number(
        default=120.0,
        allow_None=True,
        bounds=(0, None),
        doc="Slow limit (seconds) to receive response headers/first byte; retriable via transport_retries. None disables.",
    )
    stream_idle_timeout = param.Number(
        default=60.0,
        allow_None=True,
        bounds=(0, None),
        doc="Stalled limit (seconds) between SSE chunks once streaming has started; never retried. None disables.",
    )

    error_label = "Chat request failed"

    @contextlib.contextmanager
    def _scoped_timeouts(self, first_byte_timeout: Any = _UNSET, stream_idle_timeout: Any = _UNSET):
        """Bind snapshotted per-request timeouts across async execution without changing _http_post signatures."""
        fb_tok = _REQ_FIRST_BYTE_TIMEOUT.set(first_byte_timeout) if first_byte_timeout is not _UNSET else None
        idle_tok = _REQ_STREAM_IDLE_TIMEOUT.set(stream_idle_timeout) if stream_idle_timeout is not _UNSET else None
        try:
            yield
        finally:
            if fb_tok is not None:
                _REQ_FIRST_BYTE_TIMEOUT.reset(fb_tok)
            if idle_tok is not None:
                _REQ_STREAM_IDLE_TIMEOUT.reset(idle_tok)

    def _effective_first_byte_timeout(self, override: Any = _UNSET):
        if override is not _UNSET:
            return override
        scoped = _REQ_FIRST_BYTE_TIMEOUT.get()
        return self.first_byte_timeout if scoped is _UNSET else scoped

    def _effective_stream_idle_timeout(self, override: Any = _UNSET):
        if override is not _UNSET:
            return override
        scoped = _REQ_STREAM_IDLE_TIMEOUT.get()
        return self.stream_idle_timeout if scoped is _UNSET else scoped

    async def _await_with_timeout(self, coro, timeout: float | None, label: str):
        if timeout is None:
            return await coro
        try:
            return await asyncio.wait_for(coro, timeout=float(timeout))
        except asyncio.TimeoutError as exc:
            stalled = label == "stream stalled"
            raise ProviderError(
                f"{self.error_label}: {label} after {timeout}s",
                kind="stalled" if stalled else "timeout",
                phase="stream" if stalled else "request",
            ) from exc

    async def _iter_with_idle_timeout(
        self, events: AsyncIterator[Any], *, stream_idle_timeout: Any = _UNSET
    ) -> AsyncIterator[Any]:
        """Yield from ``events``, failing with TimeoutError if silence exceeds ``stream_idle_timeout``."""
        idle_limit = self._effective_stream_idle_timeout(stream_idle_timeout)
        iterator = aiter(events)
        try:
            while True:
                try:
                    event = await self._await_with_timeout(
                        anext(iterator),
                        idle_limit,
                        "stream stalled",
                    )
                except StopAsyncIteration:
                    break
                yield event
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass

    def _raise_http_error(self, payload: Any, status: int | None = None) -> None:
        raise provider_error(self.error_label, payload, status)

    def _stream_error(self, payload: Any) -> ProviderError:
        """An error event the provider sent after the stream began."""
        return provider_error(f"{self.error_label} mid-stream", payload, phase="stream")

    async def _iter_response_lines(
        self, response, *, stream_idle_timeout: Any = _UNSET
    ) -> AsyncIterator[str]:
        idle_limit = self._effective_stream_idle_timeout(stream_idle_timeout)
        body = getattr(response, "body", None)
        get_reader = getattr(body, "getReader", None) if body is not None else None
        if get_reader is None:
            text = await response.text()
            for line in text.splitlines():
                yield line
            return

        reader = get_reader()
        decoder = codecs.getincrementaldecoder("utf-8")()
        buffer = ""
        try:
            while True:
                try:
                    chunk = await self._await_with_timeout(
                        reader.read(),
                        idle_limit,
                        "stream stalled",
                    )
                except ProviderError:
                    raise
                except Exception as exc:
                    # The line dropped after the reply began (a JS read error on Workers).
                    raise ProviderError(
                        f"{self.error_label}: connection lost mid-stream: {exc}",
                        kind="network",
                        phase="stream",
                    ) from exc
                done = bool(getattr(chunk, "done", False))
                value = getattr(chunk, "value", None)
                if value is not None:
                    buffer += decoder.decode(js_bytes(value), final=False)
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    yield line.rstrip("\r")
                if done:
                    buffer += decoder.decode(b"", final=True)
                    if buffer:
                        yield buffer.rstrip("\r")
                    break
        finally:
            cancel = getattr(reader, "cancel", None)
            if cancel is not None:
                try:
                    await cancel()
                except Exception:
                    pass

    async def _iter_sse_payloads(self, lines: AsyncIterator[str]) -> AsyncIterator[dict[str, Any]]:
        async for line in lines:
            parsed = parse_sse_line(line)
            if parsed is None:
                continue
            if parsed is DONE:
                break
            yield parsed

    async def _workers_http_post(
        self,
        fetch,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        stream: bool,
        *,
        first_byte_timeout: Any = _UNSET,
        stream_idle_timeout: Any = _UNSET,
    ):
        fb_limit = self._effective_first_byte_timeout(first_byte_timeout)
        idle_limit = self._effective_stream_idle_timeout(stream_idle_timeout)
        try:
            response = await self._await_with_timeout(
                fetch(
                    url,
                    method="POST",
                    headers=headers,
                    body=json.dumps(body),
                ),
                fb_limit,
                "first-byte timeout",
            )
        except ProviderError:
            raise
        except Exception as exc:
            # The Workers fetch rejects with a JS error when the connection fails.
            raise ProviderError(f"{self.error_label}: {exc}", kind="network") from exc
        status = int(getattr(response, "status", 0) or 0)
        if status >= 400:
            text = await response.text()
            try:
                payload = json.loads(text) if text else text
            except json.JSONDecodeError:
                payload = text
            self._raise_http_error(payload, status)
        if stream:
            return self._iter_sse_payloads(
                self._iter_response_lines(response, stream_idle_timeout=idle_limit)
            )
        text = await response.text()
        return json.loads(text) if text else {}

    async def _stdlib_http_post(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        stream: bool,
        *,
        first_byte_timeout: Any = _UNSET,
    ):
        fb_limit = self._effective_first_byte_timeout(first_byte_timeout)
        timeout = float(fb_limit) if fb_limit is not None else None

        def _call() -> tuple[int, str]:
            request = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                kwargs = {"timeout": timeout} if timeout is not None else {}
                with urllib.request.urlopen(request, **kwargs) as response:
                    return int(response.status), response.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed: Any = json.loads(err_body) if err_body else err_body
                except json.JSONDecodeError:
                    parsed = err_body
                self._raise_http_error(parsed, exc.code)
            except urllib.error.URLError as exc:
                raise ProviderError(
                    f"{self.error_label}: {exc.reason}", kind="network"
                ) from exc

        _status, text = await self._await_with_timeout(
            asyncio.to_thread(_call),
            fb_limit,
            "first-byte timeout",
        )
        if stream:
            async def _lines():
                for line in text.splitlines():
                    yield line

            return self._iter_sse_payloads(_lines())
        return json.loads(text) if text else {}

    async def _http_post(self, url: str, headers: dict[str, str], body: dict[str, Any], *, stream: bool):
        """POST ``body``; the parsed JSON response, or its events as dicts when ``stream``."""
        try:
            from workers import fetch
        except ImportError:
            fetch = None

        async def attempt():
            if fetch is not None:
                return await self._workers_http_post(fetch, url, headers, body, stream)
            return await self._stdlib_http_post(url, headers, body, stream)

        return await self._with_transport_retries(attempt)

    async def _with_transport_retries(self, attempt):
        """Run ``attempt`` again on a transient failure, with backoff; safe because nothing
        downstream has seen a chunk until it returns."""
        delay = float(self.retry_backoff)
        for tries_left in range(int(self.transport_retries), -1, -1):
            try:
                return await attempt()
            except Exception as exc:
                if tries_left == 0 or not is_transient(exc):
                    raise
                await asyncio.sleep(delay)
                delay *= 2
