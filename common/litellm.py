"""The one way a model is called: LiteLLM on the Mac's :4000, with the builders' key.

A `Sender` is what crew's session takes as `send`: a request body in, the
response's JSON out. It reads the key once, inside this process, from the
builders' env file, and never shows it. It counts its calls and refuses the one
past its cap, so a run ends inside its budget: crew's session ends it as
interrupted, the same as any failed call.

It also notes, before each call, whether a `crew tick` is running: the tick
shares the Spark's model (Qwen4-35B-A3B since mqucifer/infra#92; the 27B
before), so a run's wall time and model time depend on it, and runs are
compared like for like. The Spark's own queue isn't read: nothing probes SGLang
directly, and LiteLLM's replies don't carry it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from common.config import Settings
from swap.runners import ticks_running

DEFAULT_TIMEOUT_S = 3600.0


class CallCapReached(RuntimeError):
    """The run has made every call its budget allows."""


class Sender:
    def __init__(
        self,
        settings: Settings,
        key: str,
        *,
        cap: int | None = None,
        alias: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
        tick: Callable[[], bool] = ticks_running,
    ) -> None:
        self.cap = settings.call_cap if cap is None else cap
        # A candidate's alias in place of the role's, so a swap measures the same session.
        self.alias = alias
        self.calls = 0
        self.models: set[str] = set()
        # The last call's LiteLLM deployment headers (`x-litellm-*`, none of the key's).
        self.served: dict[str, str] = {}
        self._tick = tick
        # Calls made while a tick ran, and whether one was seen at all.
        self.tick_calls = 0
        self.tick_seen = False
        self._client = httpx.Client(
            base_url=settings.base_url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
            transport=transport,
        )

    def __call__(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.calls >= self.cap:
            raise CallCapReached(f"the run's cap of {self.cap} calls is reached")
        body = self.wire(body)
        self.models.add(str(body.get("model")))
        self.calls += 1
        if self.ticking():
            self.tick_calls += 1
        answered = False
        try:
            with self._client.stream("POST", "/chat/completions", json=body) as response:
                answered = True
                response.read()
        except httpx.TransportError as exc:
            if isinstance(exc, httpx.TimeoutException) or answered:
                raise
            raise no_response(f"Connection error: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise failed(response)
        # Which deployment served it, as LiteLLM's headers name it: kept beside the
        # response, which stays as the proxy sent it (`cad_eval/session.py` reads it).
        self.served = {
            k.lower(): str(v)
            for k, v in response.headers.items()
            if k.lower().startswith("x-litellm-")
            and not any(p in k.lower() for p in ("key", "spend", "cost", "budget", "user", "team"))
        }
        result: dict[str, Any] = response.json()
        return result

    def wire(self, body: dict[str, Any]) -> dict[str, Any]:
        """The body as it's sent: the candidate's alias in place of the role's."""
        return {**body, "model": self.alias} if self.alias else body

    def ticking(self) -> bool:
        """Whether a `crew tick` runs now; remembered once seen."""
        now = self._tick()
        self.tick_seen = self.tick_seen or now
        return now

    def lists(self, alias: str) -> bool:
        """Whether the proxy knows `alias` for this key: a check that costs no model call."""
        response = self._client.get("/models")
        if response.status_code != 200:
            raise httpx.HTTPStatusError(
                f"LiteLLM answered {response.status_code} for its models",
                request=response.request,
                response=response,
            )
        return alias in {model.get("id") for model in response.json().get("data", [])}

    def close(self) -> None:
        self._client.close()


def failed(response: httpx.Response) -> Exception:
    """A failed call, as crew's own client reads it, so crew's session retries what it would.

    crew asks again only on its own errors (`crew_org.calls._sent`, `_answered`): a tool
    call the model wrote broken, which the model server fails as a 500, twice more at once
    (crew#1057); a call that never reached the model, once after a pause (crew#1020). Any
    other failure is the status only: a body can echo the request, and this text reaches
    the record. A broken call's text is crew's cut of the server's message, as crew keeps it.
    """
    from crew_org.calls import _malformed  # noqa: PLC0415
    from crew_org.llm import malformed_tool_call  # noqa: PLC0415

    status = response.status_code
    if status >= 500 and malformed_tool_call(response.text):
        return _malformed(status, response.text)
    if status >= 500 and "Connection error" in response.text:
        return no_response(f"LiteLLM answered {status}: Connection error")
    return httpx.HTTPStatusError(
        f"LiteLLM answered {status}", request=response.request, response=response
    )


def no_response(said: str) -> Exception:
    """crew's error for a call that never got a response, which crew asks once more."""
    from crew_org.calls import NoResponse  # noqa: PLC0415

    return NoResponse(said)


def builders_key(settings: Settings) -> str:
    """The builders' key, read inside this process; nothing is exported or shown."""
    from crew_org.config import load_env  # noqa: PLC0415

    key = load_env(settings.key_file).get(settings.key_name)
    if not key:
        raise LookupError(f"{settings.key_name} not set in {settings.key_file}")
    return key
