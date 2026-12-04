"""The sender calls only the proxy, with the key it's given, and stops at its cap."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from common.config import load
from common.litellm import CallCapReached, Sender

ANSWER = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}


def sender(tmp_path: Path, seen: list[httpx.Request], status: int = 200, **kw) -> Sender:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=ANSWER if status == 200 else {"echo": "the prompt"})

    kw.setdefault("tick", lambda: False)
    return Sender(load(home=tmp_path), "sk-test", transport=httpx.MockTransport(answer), **kw)


def test_a_call_goes_to_the_proxy_with_the_key(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    assert sender(tmp_path, seen)({"model": "crew-code-think", "messages": []}) == ANSWER
    assert str(seen[0].url) == "http://localhost:4000/chat/completions"
    assert seen[0].headers["Authorization"] == "Bearer sk-test"


def test_an_alias_replaces_the_roles_model(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    send = sender(tmp_path, seen, alias="crew-candidate")
    send({"model": "crew-code-think", "messages": []})
    assert json.loads(seen[0].content)["model"] == "crew-candidate"
    assert send.models == {"crew-candidate"}


def test_the_call_past_the_cap_is_refused_before_it_is_sent(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    send = sender(tmp_path, seen, cap=2)
    send({"model": "m"})
    send({"model": "m"})
    with pytest.raises(CallCapReached):
        send({"model": "m"})
    assert len(seen) == 2


def test_a_refusal_says_its_status_and_not_its_body(tmp_path: Path) -> None:
    with pytest.raises(httpx.HTTPStatusError) as raised:
        sender(tmp_path, [], status=400)({"model": "m"})
    assert "400" in str(raised.value)
    assert "prompt" not in str(raised.value)


def litellm_500(said: str) -> str:
    """LiteLLM's 500 passing on SGLang's failure, as crew's own test has it (crew#1057)."""
    message = (
        f"litellm.InternalServerError: InternalServerError: OpenAIException - {said}. "
        "Received Model Group=crew-code-think\nAvailable Model Group Fallbacks=None"
    )
    return json.dumps({"error": {"message": message, "type": None, "param": None, "code": "500"}})


BROKEN = litellm_500("Malformed Qwen4 tool call: text outside a parameter")
TOOL_CALL = {
    "choices": [
        {
            "message": {"content": "", "tool_calls": [{"id": "c1", "type": "function"}]},
            "finish_reason": "tool_calls",
        }
    ]
}


def answering(tmp_path: Path, *answers: httpx.Response) -> tuple[Sender, list[httpx.Request]]:
    """A sender whose proxy gives these answers, in order."""
    seen: list[httpx.Request] = []
    left = list(answers)

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return left.pop(0)

    send = Sender(
        load(home=tmp_path), "k", transport=httpx.MockTransport(answer), tick=lambda: False
    )
    return send, seen


def test_a_broken_tool_call_is_crews_bad_reply_in_sglangs_words(tmp_path: Path) -> None:
    from crew_org.calls import MalformedToolCall
    from crew_org.llm import backend_down

    send, _ = answering(tmp_path, httpx.Response(500, text=BROKEN))
    with pytest.raises(MalformedToolCall) as raised:
        send({"model": "m"})
    assert str(raised.value) == "500: Malformed Qwen4 tool call: text outside a parameter."
    assert not backend_down(raised.value)


def test_crews_session_call_asks_again_after_a_broken_tool_call(tmp_path: Path) -> None:
    """The replay's sender lets crew's own retry run, as it does in a tick (crew#1058)."""
    from crew_org.calls import converse

    send, seen = answering(
        tmp_path, httpx.Response(500, text=BROKEN), httpx.Response(200, json=TOOL_CALL)
    )
    answered = converse("developer", [{"role": "system", "content": "s"}], [], send=send)
    assert answered.finish_reason == "tool_calls"
    assert answered.malformed == ("500: Malformed Qwen4 tool call: text outside a parameter.",)
    assert len(seen) == 2 and send.calls == 2


def test_a_broken_tool_call_past_crews_retries_stands(tmp_path: Path) -> None:
    from crew_org.calls import MALFORMED_RETRIES, MalformedToolCall, converse

    tries = MALFORMED_RETRIES + 1
    send, seen = answering(tmp_path, *(httpx.Response(500, text=BROKEN) for _ in range(tries)))
    with pytest.raises(MalformedToolCall) as raised:
        converse("developer", [{"role": "system", "content": "s"}], [], send=send)
    assert len(raised.value.tries) == tries and len(seen) == tries


def test_a_call_that_never_reached_the_model_is_crews_no_response(tmp_path: Path) -> None:
    from crew_org.calls import NoResponse

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    send = Sender(
        load(home=tmp_path), "k", transport=httpx.MockTransport(refuse), tick=lambda: False
    )
    with pytest.raises(NoResponse):
        send({"model": "m"})
    proxy_said = json.dumps({"error": {"message": "Connection error. the prompt"}})
    send, _ = answering(tmp_path, httpx.Response(500, text=proxy_said))
    with pytest.raises(NoResponse) as raised:
        send({"model": "m"})
    assert "prompt" not in str(raised.value)


def test_a_timeout_is_not_asked_again(tmp_path: Path) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    send = Sender(load(home=tmp_path), "k", transport=httpx.MockTransport(slow), tick=lambda: False)
    with pytest.raises(httpx.ReadTimeout):
        send({"model": "m"})


def test_any_other_5xx_says_its_status_and_not_its_body(tmp_path: Path) -> None:
    with pytest.raises(httpx.HTTPStatusError) as raised:
        sender(tmp_path, [], status=500)({"model": "m"})
    assert "500" in str(raised.value)
    assert "prompt" not in str(raised.value)


def test_lists_says_whether_the_proxy_knows_an_alias(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://localhost:4000/models"
        return httpx.Response(200, json={"data": [{"id": "crew-code-think"}]})

    send = Sender(load(home=tmp_path), "k", transport=httpx.MockTransport(answer))
    assert send.lists("crew-code-think")
    assert not send.lists("crew-candidate")
    assert send.calls == 0


def test_calls_made_while_a_tick_runs_are_counted(tmp_path: Path) -> None:
    ticks = iter([False, True, True])
    send = sender(tmp_path, [], tick=lambda: next(ticks))
    for _ in range(3):
        send({"model": "m"})
    assert (send.tick_calls, send.tick_seen) == (2, True)
