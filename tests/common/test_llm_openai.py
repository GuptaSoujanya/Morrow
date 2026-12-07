"""LLM_BACKEND=openai: what goes to an OpenAI-compatible server, and what happens when it will not answer."""
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from common import ai_cli, config, llm, model_check
from common.models import Settings


def chat(text):
    return 200, {"choices": [{"message": {"role": "assistant", "content": text}}]}, {}


def limited():
    return 429, {"error": {"message": "Rate limit reached for requests"}}, {"Retry-After": "0"}


class Server:
    """A chat-completions server on this computer that answers from a script; a callable entry answers
    from the request it is given."""

    def __init__(self):
        self.replies, self.requests = [], []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                reply = owner.replies.pop(0)
                status, reply, headers = reply(body) if callable(reply) else reply
                data = json.dumps(reply).encode()
                self.send_response(status)
                for name, value in {**headers, "Content-Type": "application/json", "Content-Length": len(data)}.items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/v1" % self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def client(self, key="", model="gemma4:12b-it-qat"):
        return llm.OpenAICompatibleClient(Settings(llm_backend="openai", llm_base_url=self.url + "/",
                                                   llm_model=model, llm_api_key=key))


@pytest.fixture
def server():
    running = Server()
    yield running
    running.http.shutdown()
    running.http.server_close()


def test_a_json_answer_goes_to_the_named_model_with_the_key_and_without_its_thinking(server):
    server.replies += [chat('<think>{"draft": 1}</think>Here it is: {"score": 82}'), chat('{"score": 40}')]
    assert server.client(key="sk-test").complete_json("Rank this job", '{"score": number}') == {"score": 82}
    assert server.client().complete_json("Rank this job", '{"score": number}') == {"score": 40}
    with_key, local = server.requests
    assert with_key["path"] == "/v1/chat/completions" and with_key["auth"] == "Bearer sk-test"
    assert local["auth"] is None  # Ollama and LM Studio take no key
    assert with_key["body"]["model"] == "gemma4:12b-it-qat"
    prompt = with_key["body"]["messages"][0]["content"]
    assert prompt.startswith("Rank this job") and '{"score": number}' in prompt


def test_a_screenshot_goes_along_until_the_model_refuses_images(server, tmp_path):
    shot = tmp_path / "page.png"
    shot.write_bytes(b"png")
    server.replies += [(400, {"error": {"message": "image input is not supported"}}, {}),
                       chat('{"action": "click"}'), chat('{"action": "stop"}')]
    client = server.client()
    assert client.complete_json_with_image("Which control?", "{}", shot) == {"action": "click"}
    assert client.complete_json_with_image("Which control?", "{}", shot) == {"action": "stop"}
    first, retried, later = (request["body"]["messages"][0]["content"] for request in server.requests)
    assert first[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"}}
    # The text-only retry is the same request, not a second try at parsing a reply.
    assert retried == first[0]["text"] and isinstance(later, str)


def test_a_rate_limit_is_waited_out_then_stops_only_this_client(server):
    server.replies += [limited(), chat('{"ok": true}')] + [limited()] * (llm.OpenAICompatibleClient.RETRIES + 1)
    llm.allow_quota_again()
    client = server.client()
    assert client.complete_json("one", "{}") == {"ok": True}
    assert client.complete_json("two", "{}") is None
    asked = len(server.requests)
    assert client.complete_json("three", "{}") is None and len(server.requests) == asked
    assert not client.available() and "rate limit" in client.stopped
    # The shared limit stops the Claude browser agent; this provider's own limit must not.
    assert llm.out_of_quota() == ""


def test_a_refused_key_or_a_server_that_is_not_running_stops_asking(server, monkeypatch):
    server.replies.append((401, {"error": {"message": "Invalid API key"}}, {}))
    refused = server.client(key="wrong")
    assert refused.complete_json("x", "{}") is None and "LLM_API_KEY" in refused.stopped
    assert refused.complete_json("x", "{}") is None and len(server.requests) == 1

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    waits = []
    monkeypatch.setattr(llm.time, "sleep", waits.append)
    down = llm.OpenAICompatibleClient(Settings(llm_backend="openai", llm_model="m",
                                               llm_base_url="http://127.0.0.1:%d/v1" % closed))
    assert down.complete_json("x", "{}") is None
    assert waits == [1.0, 2.0, 4.0] and "is the server running" in down.stopped


def test_the_backend_needs_a_model_and_reads_its_server_and_key_from_env(tmp_path, monkeypatch):
    assert isinstance(llm.build_client(Settings(llm_backend="openai")), llm.NullClient)
    assert isinstance(llm.build_client(Settings(llm_backend="openai", llm_model="m")), llm.OpenAICompatibleClient)
    env = tmp_path / ".env"
    env.write_text("LLM_BACKEND=openai\n")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    settings = config.load_settings(str(env))
    assert (settings.llm_base_url, settings.llm_api_key) == ("http://localhost:11434/v1", "sk-test")


def test_text_only_asks_use_the_model_but_web_research_still_needs_a_cli(server, monkeypatch):
    monkeypatch.setattr(ai_cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(ai_cli, "shutdown_event", None)
    monkeypatch.setenv("LLM_BACKEND", "openai")
    monkeypatch.setenv("LLM_MODEL", "gemma4:12b-it-qat")
    monkeypatch.delenv("PIPELINE_AI_CLI", raising=False)
    settings = server.client().settings
    assert ai_cli.chosen_cli(web=False) == "openai" and ai_cli.chosen_cli() == ""
    server.replies.append(chat("Three practice questions"))
    assert ai_cli.ask("Write practice questions", web=False, settings=settings) == "Three practice questions"
    with pytest.raises(ai_cli.AIError, match="searches the web"):
        ai_cli.ask("Today's tech news", settings=settings)
    server.replies += [limited()] * (llm.OpenAICompatibleClient.RETRIES + 1)
    with pytest.raises(ai_cli.QuotaError):
        ai_cli.ask("Read this resume", cli="openai", web=False, settings=settings)


def reader(window=None):
    """A model that answers from what it saw: all of the prompt, or only its last `window` characters,
    which is how Ollama cuts a prompt longer than its context window."""
    def answer(body):
        text = body["messages"][0]["content"]
        if '{"ok": true}' in text and "check code" not in text:
            return chat('{"ok": true}')
        found = re.search(r"MORROW-\d{6}", text if window is None else text[-window:])
        return chat('{"code": "%s"}' % (found.group(0) if found else "unknown"))
    return answer


def test_the_model_check_sends_a_request_as_long_as_a_ranking_call(server):
    server.replies += [reader(), reader()]
    said = []
    settings = server.client().settings
    assert model_check.check(settings, said.append)
    short, long = (len(request["body"]["messages"][0]["content"]) for request in server.requests)
    assert short < 200 and long >= model_check.ranking_request_chars(settings) > 20000
    assert said[-1].startswith("Ready") and any("minute(s) per board" in line for line in said)


def test_a_short_context_window_fails_the_check_with_what_to_change(server):
    server.replies += [reader(), reader(window=4096 * 4)]
    said = []
    assert not model_check.check(server.client().settings, said.append)
    assert "did not see the start" in said[-1] and "32K" in said[-1]
