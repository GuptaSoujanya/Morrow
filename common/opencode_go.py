"""Text completions against the OpenCode Go subscription gateway only."""

import http.client
import json
import logging
import re
import ssl
from contextlib import closing
from threading import Lock
from typing import Final
from uuid import uuid4

from .llm import LLMClient, LLMRequestError, _extract_json
from .models import Settings

logger = logging.getLogger(__name__)

_HOST: Final = "opencode.ai"
_PATH: Final = "/inference/go/openai/v1/chat/completions"
_DEFAULT_MODEL: Final = "kimi-k3"
_MAX_REPLY_BYTES: Final = 4 * 1024 * 1024
_MODEL_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_BEARER_TOKEN: Final = re.compile(r"[A-Za-z0-9._~+/\-]+=*")
_THINKING: Final = re.compile(r"<think>.*?(?:</think>|\Z)", re.S | re.I)


class OpenCodeGoClient(LLMClient):
    """One POST per independent text turn; permanent failures stop this client only."""

    label = "OpenCode Go"
    allows_page_decisions = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = Lock()
        self._stopped: tuple[str, int | None, bool] | None = None
        self._key = settings.opencode_go_api_key
        self._model = (settings.opencode_go_model.strip() or _DEFAULT_MODEL).removeprefix("opencode-go/")
        if not self._key.strip():
            self._stop(LLMRequestError("Set OPENCODE_GO_API_KEY to your Go subscription key."))
        elif not _BEARER_TOKEN.fullmatch(self._key):
            self._stop(LLMRequestError("OPENCODE_GO_API_KEY is not a valid bearer token; copy only the key."))
        elif not _MODEL_ID.fullmatch(self._model):
            self._stop(LLMRequestError("Set OPENCODE_GO_MODEL to a bare Go model ID or opencode-go/<id>."))
        elif settings.llm_timeout_s <= 0:
            self._stop(LLMRequestError("Set LLM_TIMEOUT_S to a positive number of seconds."))

    def available(self) -> bool:
        return self._stopped is None

    def complete_text(self, prompt: str) -> str:
        """Return assistant text, or raise a redacted LLMRequestError."""
        # Ranking can share a client across workers. Check the stop before each POST.
        with self._lock:
            if self._stopped is not None:
                raise LLMRequestError(*self._stopped)
            return self._chat(prompt)

    def complete_json(self, prompt: str, schema_hint: str) -> dict[str, object] | None:
        request = f"{prompt}\n\nRequired JSON shape:\n{schema_hint}\n\nReply with one valid JSON object only."
        try:
            parsed = _extract_json(self.complete_text(request))
        except LLMRequestError as error:
            if self.available():
                logger.warning("%s: %s", self.label, error)
            return None
        except RecursionError:
            parsed = None
        if parsed is None:
            logger.warning("%s did not return a usable JSON object.", self.label)
        return parsed

    def _stop(self, error: LLMRequestError) -> LLMRequestError:
        # Store data, not the exception/traceback, which can retain the request.
        self._stopped = (str(error), error.status, error.quota)
        logger.warning("%s: %s No further requests on this client.", self.label, error)
        return error

    def _http_error(self, status: int) -> LLMRequestError:
        match status:
            case 402 | 429:
                return self._stop(LLMRequestError(
                    f"HTTP {status}: Go usage or payment limit reached; check subscription usage before retrying.",
                    status, quota=True,
                ))
            case 401 | 403:
                advice = "Go rejected authorization; check OPENCODE_GO_API_KEY and your subscription."
            case 400 | 404 | 422:
                advice = "Go rejected the model or request; check OPENCODE_GO_MODEL."
            case 408:
                return LLMRequestError("HTTP 408: Go timed out handling the request.", status)
            case 413:
                return LLMRequestError("HTTP 413: Go rejected the request size; shorten the prompt.", status)
            case _ if 300 <= status < 400:
                advice = "Go returned a redirect; the pinned endpoint was not changed."
            case _ if 400 <= status < 500:
                advice = "Go refused the request; check your subscription and OPENCODE_GO_MODEL."
            case _:
                return LLMRequestError(f"HTTP {status}: no completion; check OpenCode Go service status.", status)
        return self._stop(LLMRequestError(f"HTTP {status}: {advice}", status))

    def _chat(self, prompt: str) -> str:
        body = json.dumps({"model": self._model, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            "User-Agent": "Morrow/1.0",
            "x-opencode-session": uuid4().hex,
        }
        # Direct, certificate-verified HTTPS: no proxy env, redirects, or automatic retries.
        try:
            with closing(http.client.HTTPSConnection(_HOST, timeout=self.settings.llm_timeout_s)) as conn:
                conn.request("POST", _PATH, body=body, headers=headers)
                with conn.getresponse() as response:
                    if response.status != 200:
                        raise self._http_error(response.status)
                    raw = response.read(_MAX_REPLY_BYTES + 1)
                    if len(raw) > _MAX_REPLY_BYTES:
                        raise LLMRequestError("Go returned an oversized completion.")
                    if response.length:
                        raise LLMRequestError("Go returned an incomplete HTTP response; check the connection.")
        except TimeoutError:
            raise LLMRequestError("Go request timed out; check the connection or increase LLM_TIMEOUT_S.") from None
        except ssl.SSLCertVerificationError:
            raise self._stop(LLMRequestError("Go TLS verification failed; check your system trust and clock.")) from None
        except OverflowError:
            raise self._stop(LLMRequestError("LLM_TIMEOUT_S is too large; choose a smaller timeout.")) from None
        except (OSError, http.client.HTTPException):
            raise LLMRequestError("Go HTTPS request failed; check the connection or service status.") from None
        return _answer_text(raw)


def _answer_text(raw: bytes) -> str:
    try:
        reply = json.loads(raw)
    except (ValueError, RecursionError):
        raise LLMRequestError("Go did not return valid chat-completions JSON.") from None

    match reply:
        case {"error": error} if error is not None:
            raise LLMRequestError("Go reported a completion error; check the Go service and OPENCODE_GO_MODEL.")
        case {"choices": [{"message": dict() as message} as choice, *_]}:
            if message.get("refusal") or choice.get("finish_reason") == "content_filter":
                raise LLMRequestError("Go refused this prompt; review the request before trying again.")
            if choice.get("finish_reason") not in (None, "stop"):
                raise LLMRequestError("Go did not finish with a text answer; check the prompt and OPENCODE_GO_MODEL.")
            if message.get("role", "assistant") == "assistant":
                match message.get("content"):
                    case str() as text:
                        pass
                    case list() as parts:
                        text = "".join(
                            part["text"] for part in parts
                            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
                        )
                    case _:
                        text = ""
                answer = _THINKING.sub("", text).strip()
                if answer:
                    return answer
    raise LLMRequestError("Go returned no assistant text; check the prompt and OPENCODE_GO_MODEL.")
