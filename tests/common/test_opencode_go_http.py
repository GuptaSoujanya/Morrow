import io
import json
import re
import socket
import ssl
from dataclasses import dataclass, replace
from email.parser import BytesHeaderParser
from unittest.mock import Mock

import pytest

from common import ai_cli, llm
from common.models import LLMBackend, Profile, Settings
from common.opencode_go import OpenCodeGoClient


GO_KEY = "synthetic-go-key"
GENERIC_KEY = "synthetic-generic-key"
PRIVATE = "synthetic-private-payload"


@dataclass(frozen=True)
class Wire:
    replies: list[bytes | OSError]
    requests: list[bytearray]
    connections: list[tuple[tuple[str, int], float]]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    traffic = Wire([], [], [])

    def prevent_network(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected network access")

    def connect(address: tuple[str, int], timeout: float, source_address: tuple[str, int] | None) -> Mock:
        traffic.connections.append((address, timeout))
        assert traffic.replies, "Unexpected connection"
        reply = traffic.replies.pop(0)
        sent = bytearray()
        traffic.requests.append(sent)
        transport = Mock(spec=socket.socket)
        transport.sendall.side_effect = sent.extend
        if isinstance(reply, OSError):
            transport.makefile.side_effect = reply
        else:
            transport.makefile.return_value = io.BytesIO(reply)
        return transport

    def wrap_tls(context: ssl.SSLContext, sock: Mock, *, server_hostname: str) -> Mock:
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert server_hostname == "opencode.ai"
        return sock

    monkeypatch.setattr(socket, "getaddrinfo", prevent_network)
    monkeypatch.setattr(socket.socket, "connect", prevent_network)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_tls)
    monkeypatch.setattr(ai_cli.os_compat, "popen_group", prevent_network)
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://foreign.example.test:8888")
    return traffic


@pytest.fixture
def settings() -> Settings:
    return Settings(llm_backend=LLMBackend.OPENCODE_GO, opencode_go_api_key=GO_KEY, llm_timeout_s=17,
                    llm_api_key=GENERIC_KEY, llm_model="generic-model", llm_base_url="http://foreign.example.test")


def response(status: int, body: bytes, headers: bytes = b"") -> bytes:
    return f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n".encode() + headers + b"\r\n" + body


def chat(message: dict[str, object], finish: str = "stop") -> bytes:
    return response(200, json.dumps({"choices": [{"message": message, "finish_reason": finish}]}).encode())


def read_turn(sent: bytearray) -> tuple[str, str, str]:
    head, raw = sent.split(b"\r\n\r\n", 1)
    line, _, raw_headers = head.partition(b"\r\n")
    headers = BytesHeaderParser().parsebytes(raw_headers)
    assert line == b"POST /inference/go/openai/v1/chat/completions HTTP/1.1"
    assert headers.get_all("Host") == ["opencode.ai"]
    assert headers.get_all("Authorization") == [f"Bearer {GO_KEY}"]
    assert "Proxy-Authorization" not in headers and GENERIC_KEY.encode() not in sent
    assert headers["Content-Type"] == "application/json"
    assert re.fullmatch(r"Morrow/\d+(?:\.\d+)*", headers["User-Agent"])
    assert int(headers["Content-Length"]) == len(raw)
    session, = headers.get_all("x-opencode-session")
    assert re.fullmatch(r"[0-9a-f]{32}", session)
    payload = json.loads(raw)
    assert payload.keys() == {"model", "messages"}
    message, = payload["messages"]
    assert message["role"] == "user" and isinstance(message["content"], str)
    return payload["model"], message["content"], session


def test_factory_to_selection_uses_default_go_model_and_independent_sessions(wire: Wire, settings: Settings) -> None:
    wire.replies.extend([
        chat({"content": '<think>{"private": 1}</think>```json\n'
                         '{"selected":["Python"],"grounded_in":"skills","confidence":0.95}\n```'}),
        chat({"content": '{"selected":["SQL"],"grounded_in":"skills","confidence":0.95}'}),
    ])
    client = llm.build_client(settings)
    profile = Profile(skills=["Python", "SQL"])

    assert llm.resolve_selection(client, profile, "Pick a language", ["Python", "English"]) == (["Python"], "")
    assert llm.resolve_selection(client, profile, "Pick a query language", ["SQL", "English"]) == (["SQL"], "")

    first, second = map(read_turn, wire.requests)
    assert wire.connections == [(('opencode.ai', 443), 17)] * 2
    assert first[0] == second[0] == "kimi-k3"
    assert '"selected": ["..."]' in first[1] and '"question": "Pick a language"' in first[1]
    assert first[2] != second[2]


@pytest.mark.parametrize("model", ["glm-5", "opencode-go/glm-5"])
def test_explicit_ai_cli_returns_only_text_from_go(wire: Wire, settings: Settings, model: str) -> None:
    wire.replies.append(chat({"role": "assistant", "reasoning_content": PRIVATE, "content": [
        {"type": "reasoning", "text": PRIVATE}, {"type": "text", "text": "Draft "},
        {"type": "text", "text": {"invalid": PRIVATE}}, {"type": "text", "text": "ready."},
    ]}))
    settings = replace(settings, llm_backend=LLMBackend.OPENAI, opencode_go_model=model)

    assert ai_cli.ask("Draft résumé text", cli="opencode-go", web=False, settings=settings, timeout_s=19) == "Draft ready."

    sent, = wire.requests
    assert read_turn(sent)[:2] == ("glm-5", "Draft résumé text")
    assert wire.connections == [(('opencode.ai', 443), 19)]


@pytest.mark.parametrize(("status", "quota", "advice"), [
    (307, False, "redirect"), (308, False, "redirect"), (400, False, "OPENCODE_GO_MODEL"),
    (401, False, "OPENCODE_GO_API_KEY"), (403, False, "OPENCODE_GO_API_KEY"), (404, False, "OPENCODE_GO_MODEL"),
    (402, True, "usage"), (429, True, "usage"),
])
def test_gateway_stop_preserves_status_and_never_sends_again(
    wire: Wire, settings: Settings, caplog: pytest.LogCaptureFixture, status: int, quota: bool, advice: str,
) -> None:
    wire.replies.append(response(status, f"{PRIVATE} {GO_KEY}".encode(),
                                 b"Location: http://foreign.example.test/next\r\nRetry-After: 0\r\n"))
    client = llm.build_client(settings)
    assert isinstance(client, OpenCodeGoClient)

    for prompt in (PRIVATE, "another job"):
        with pytest.raises(llm.LLMRequestError, match=advice) as caught:
            client.complete_text(prompt)
        assert (caught.value.status, caught.value.quota) == (status, quota)
        assert PRIVATE not in str(caught.value) and GO_KEY not in str(caught.value)
    assert not client.available() and client.complete_json("later job", "{}") is None
    assert llm.out_of_quota() == "" and OpenCodeGoClient(settings).available()
    sent, = wire.requests
    assert read_turn(sent)[:2] == ("kimi-k3", PRIVATE)
    warning, = caplog.records
    assert advice in warning.message and PRIVATE not in caplog.text and GO_KEY not in caplog.text


@pytest.mark.parametrize(("key", "model", "advice"), [
    ("", "", "OPENCODE_GO_API_KEY"),
    (f"{PRIVATE}\r\nX-Fake: header", "", "OPENCODE_GO_API_KEY"),
    (f"{PRIVATE}🔑", "", "OPENCODE_GO_API_KEY"),
    (GO_KEY, f"https://foreign.example.test/{PRIVATE}", "OPENCODE_GO_MODEL"),
    (GO_KEY, f"foreign/{PRIVATE}", "OPENCODE_GO_MODEL"),
    (GO_KEY, f"opencode-go/foreign/{PRIVATE}", "OPENCODE_GO_MODEL"),
])
def test_bad_go_configuration_fails_before_transport(
    wire: Wire, settings: Settings, caplog: pytest.LogCaptureFixture, key: str, model: str, advice: str,
) -> None:
    invalid = replace(settings, opencode_go_api_key=key, opencode_go_model=model)

    assert isinstance(llm.build_client(invalid), llm.NullClient)
    assert advice in caplog.text and PRIVATE not in caplog.text and GENERIC_KEY not in caplog.text
    assert wire.connections == []


@pytest.mark.parametrize(("reply", "advice"), [
    (chat({"tool_calls": [{"function": {"arguments": '{"private":true}'}}]}, "tool_calls"), "text answer"),
    (chat({"reasoning_content": '{"private":true}', "content": f"<THINK>{PRIVATE}"}), "assistant text"),
    (chat({"content": {"value": PRIVATE}}), "assistant text"),
    (chat({"content": [{"type": "tool_result", "text": '{"private":true}'}]}), "assistant text"),
    (chat({"refusal": PRIVATE, "content": '{"private":true}'}), "refused"),
    (chat({"content": PRIVATE}), "usable JSON"),
    (response(200, PRIVATE.encode()), "valid chat-completions JSON"),
    (TimeoutError(PRIVATE), "LLM_TIMEOUT_S"),
    (response(503, PRIVATE.encode()), "HTTP 503"),
])
def test_unsuitable_completion_is_redacted_and_not_retried(
    wire: Wire, settings: Settings, caplog: pytest.LogCaptureFixture, reply: bytes | OSError, advice: str,
) -> None:
    wire.replies.append(reply)
    client = llm.build_client(settings)

    assert client.complete_json(PRIVATE, '{"ok": true}') is None

    assert client.available()
    sent, = wire.requests
    assert read_turn(sent)[0] == "kimi-k3"
    assert advice in caplog.text and PRIVATE not in caplog.text


def test_explicit_ai_cli_surfaces_quota_from_the_real_gateway(wire: Wire, settings: Settings) -> None:
    wire.replies.append(response(429, PRIVATE.encode()))

    with pytest.raises(ai_cli.QuotaError, match="HTTP 429") as caught:
        ai_cli.ask(PRIVATE, cli="opencode-go", web=False, settings=settings)

    assert PRIVATE not in str(caught.value)
    sent, = wire.requests
    assert read_turn(sent)[:2] == ("kimi-k3", PRIVATE)
