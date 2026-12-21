"""Optional LLM integrations for ranking jobs and grounding answers."""

import base64
import http.client
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import codex_cli, os_compat
from .stance import EMPLOYER_STANCE
from .models import (
    Answer,
    AnswerResolution,
    AnswerSource,
    JobPosting,
    LLMBackend,
    Profile,
    Settings,
)


logger = logging.getLogger(__name__)


def _snippet(text: str, limit: int = 300) -> str:
    return " ".join(text.split())[:limit]


# A subscription's window runs out mid-run: the CLI then exits 1 on every call
# with "You've hit your session limit · resets 3pm". One run spent 35 minutes
# and all 50 browser-agent tries on that reply, marking 53 good postings failed,
# so the first sighting is remembered and the rest of the run stops asking.
_OUT_OF_QUOTA = re.compile(
    r"session limit|usage limit|limit reached|rate.?limit|out of (?:credit|quota)", re.I)
# Browser diagnostics can contain an echoed prompt or page text. Match the
# start of the diagnostic, not quota words embedded in arbitrary output.
_BROWSER_QUOTA = re.compile(
    r"^(?:claude stopped: api_error \()?\s*(?:error:\s*)?(?:claude\s+)?"
    r"(?:you['’]ve hit your (?:(?:session|usage) )?limit\b"
    r"|(?:session|usage) limit reached\b|rate[ _-]limit\b"
    r"|out of (?:credits?|quota)\b|api error:\s*429\b)", re.I)
_out_of_quota = ""
_browser_quota = ""


def out_of_quota() -> str:
    """Why the model is out for the rest of this run, or "" while it answers."""
    return _out_of_quota


def browser_quota() -> str:
    """Why the browser's Claude agent is paused, independent of the text backend."""
    return _browser_quota


def note_out_of_quota(text: str, *, browser: bool = False) -> bool:
    """Record a provider limit in the corresponding memo (logged once)."""
    global _out_of_quota, _browser_quota
    if browser:
        if not text or not _BROWSER_QUOTA.match(text.lstrip()):
            return False
        if not _browser_quota:
            _browser_quota = "Claude browser agent session or usage limit reached"
            logger.warning("%s; pausing browser-agent work for this run.", _browser_quota)
        return True
    if not text or not _OUT_OF_QUOTA.search(text):
        return bool(_out_of_quota)
    if not _out_of_quota:
        _out_of_quota = _snippet(text, 160)
        logger.warning(
            "The model is out for now (%s). The rest of this run works from your saved "
            "answers and facts only, and anything that needs the model is left for later.",
            _out_of_quota)
    return True


def allow_quota_again(*, browser_only: bool = False) -> None:
    """Forget both limits, or only the browser limit at a browser run boundary."""
    global _out_of_quota, _browser_quota
    _browser_quota = ""
    if not browser_only:
        _out_of_quota = ""


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the first balanced JSON object from mixed model output."""
    start = text.find("{")
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue

        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                candidate = text[start : index + 1]
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


class LLMClient:
    """Small interface shared by optional LLM backends."""

    def available(self) -> bool:
        return False

    def complete_json(
        self, prompt: str, schema_hint: str
    ) -> Optional[Dict[str, Any]]:
        return None


class ClaudeCLIClient(LLMClient):
    executable = "claude"
    label = "Claude CLI"
    # The request goes on stdin, not argv: Windows allows 32,767 characters of command line.
    prompt_on_stdin = True

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or Settings()

    def _command(self, request: str, image: Optional[Path]) -> List[str]:
        # Read is the only tool it may use, and only inside the screenshot's folder.
        tool_args: List[str] = []
        if image is not None:
            tool_args = ["--allowedTools=Read", "--add-dir=%s" % image.parent]
        if self.settings.llm_model:
            tool_args += ["--model", self.settings.llm_model]
        return ["claude", "-p"] + tool_args

    def available(self) -> bool:
        """Report whether the claude executable can be found.

        A run once reported the CLI present at startup and missing six minutes
        later in the same process, which silently downgraded ranking to lexical
        scoring. The cause was never identified, so this records what the lookup
        actually saw rather than leaving the next occurrence equally opaque.
        """
        found = shutil.which(self.executable)
        if found is None:
            logger.warning(
                "%s executable not found; PATH=%s",
                self.executable,
                os.environ.get("PATH", "<unset>"),
            )
            return False
        return True

    def complete_json(
        self, prompt: str, schema_hint: str
    ) -> Optional[Dict[str, Any]]:
        return self._complete(prompt, schema_hint, None)

    def complete_json_with_image(
        self, prompt: str, schema_hint: str, image: Path
    ) -> Optional[Dict[str, Any]]:
        """complete_json, with a screenshot the CLI opens through its Read tool."""
        image = Path(image).resolve()
        prompt = (
            "First use the Read tool to look at the image %s: it is a screenshot "
            "of the page described below.\n\n%s"
        ) % (image, prompt)
        return self._complete(prompt, schema_hint, image)

    def _complete(
        self, prompt: str, schema_hint: str, image: Optional[Path]
    ) -> Optional[Dict[str, Any]]:
        full_prompt = (
            "%s\n\nRequired JSON shape:\n%s\n\n"
            "Reply with ONE valid JSON object and nothing else."
        ) % (prompt, schema_hint)
        extra: Dict[str, Any] = {}
        if image is not None:
            extra["cwd"] = str(image.parent)
        if out_of_quota():
            return None
        for attempt in range(2):
            request = full_prompt
            if attempt:
                request += "\nYour prior reply could not be parsed. Reply with JSON only."
            # Without a closed stdin the CLI waits 3 seconds for piped input on every call.
            given = {"input": request} if self.prompt_on_stdin else {"stdin": subprocess.DEVNULL}
            try:
                completed = subprocess.run(
                    os_compat.command(self._command(request, image)),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=self.settings.llm_timeout_s,
                    **given,
                    **extra,
                )
            except subprocess.TimeoutExpired as error:
                output = error.stdout or error.stderr or ""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                logger.warning(
                    "%s timed out; output=%r", self.label, _snippet(output)
                )
                return None
            except OSError as error:
                logger.warning("%s could not be run: %s", self.label, error)
                return None

            combined = completed.stdout or completed.stderr or ""
            if completed.returncode != 0:
                parsed = _extract_json(completed.stdout or "")
                if parsed is not None:
                    # Kiro has answered in full and then exited 1 on a chore of its own; the reply stands.
                    logger.warning(
                        "%s exited with code %s after a complete JSON reply; using the reply.",
                        self.label,
                        completed.returncode,
                    )
                    return parsed
                if note_out_of_quota(combined):
                    return None
                logger.warning(
                    "%s exited with code %s; output=%r",
                    self.label,
                    completed.returncode,
                    _snippet(combined),
                )
                return None

            parsed = _extract_json(completed.stdout)
            if parsed is not None:
                return parsed
            logger.warning(
                "%s returned unparseable JSON (attempt %d); output=%r",
                self.label,
                attempt + 1,
                _snippet(completed.stdout),
            )
        return None


class KiroCLIClient(ClaudeCLIClient):
    executable = "kiro-cli"
    label = "Kiro CLI"
    prompt_on_stdin = False

    def _command(self, request: str, image: Optional[Path]) -> List[str]:
        # No tools for text-only calls; only file reading when a screenshot is attached.
        trust = "--trust-tools=fs_read" if image is not None else "--trust-tools="
        command = ["kiro-cli", "chat", "--no-interactive", trust]
        if self.settings.llm_model:
            command += ["--model", self.settings.llm_model]
        return command + [request]


class CodexCLIClient(LLMClient):
    """Use an existing Codex login for text completions, not as a browser agent."""

    _TIMEOUT_LIMIT = 2

    def __init__(self, settings: Settings):
        self.settings = settings
        self.quota_exhausted = False
        self._timeouts = 0
        self._state_lock = Lock()

    def available(self) -> bool:
        return shutil.which("codex") is not None

    def complete_json(self, prompt: str, schema_hint: str) -> Optional[Dict[str, Any]]:
        with self._state_lock:
            if self.quota_exhausted or self._timeouts >= self._TIMEOUT_LIMIT:
                return None
        request = f"{prompt}\n\nRequired JSON shape:\n{schema_hint}\nReply with one JSON object only."
        # Keep resume text off argv, and the checkout (including .env) out of the working directory.
        try:
            with tempfile.TemporaryDirectory(prefix="morrow-codex-") as cwd:
                result = subprocess.run(os_compat.command(codex_cli.command(self.settings.llm_model)), input=request,
                                        text=True, encoding="utf-8",
                                        capture_output=True, cwd=cwd, env=codex_cli.environment(),
                                        timeout=self.settings.llm_timeout_s)
        except subprocess.TimeoutExpired as error:
            with self._state_lock:
                self._timeouts += 1
                limit_reached = self._timeouts == self._TIMEOUT_LIMIT
            logger.warning("Codex CLI did not complete (%s)", type(error).__name__)
            if limit_reached:
                logger.warning("Codex CLI timeout limit reached; skipping further calls on this client")
            return None
        except OSError as error:
            logger.warning("Codex CLI did not complete (%s)", type(error).__name__)
            return None
        if result.returncode:
            # stderr can echo the whole input. Never log it or treat it as an answer.
            for line in result.stderr.splitlines():
                if line.startswith("ERROR:") and _OUT_OF_QUOTA.search(line):
                    with self._state_lock:
                        self.quota_exhausted = True
                    logger.warning("Codex CLI usage limit reached; skipping further calls on this client")
                    return None
            logger.warning("Codex CLI exited with code %s; check `codex login status` and CLI version",
                           result.returncode)
            return None
        try:
            reply = json.loads(result.stdout)
        except json.JSONDecodeError:
            reply = None
        if not isinstance(reply, dict):
            logger.warning("Codex CLI did not return a JSON object")
            return None
        return reply


class LLMRequestError(RuntimeError):
    """A chat request the server did not answer; quota is True when its usage limit stopped it."""

    def __init__(self, message: str, status: Optional[int] = None, quota: bool = False):
        super().__init__(message)
        self.status = status
        self.quota = quota


_THINKING = re.compile(r"<think>.*?</think>", re.S)


class OpenAICompatibleClient(LLMClient):
    """Any server speaking the OpenAI chat-completions API (LLM_BACKEND=openai).

    Ollama and LM Studio on this computer need no key; OpenAI, Groq, OpenRouter, Gemini and
    others take LLM_API_KEY. Standard library only, so it runs wherever Morrow does. Like the
    Codex client it keeps its own stop: a provider that runs out never stops the Claude
    browser agent. Nothing it logs contains the prompt.
    """

    label = "OpenAI-compatible API"
    DEFAULT_BASE_URL = "https://api.openai.com/v1"
    # A rate limit (429) or a server error (5xx) is asked again this many times, waiting
    # what Retry-After says, at most MAX_WAIT_S; free tiers limit requests per minute.
    RETRIES = 3
    MAX_WAIT_S = 30.0

    def __init__(self, settings: Settings):
        self.settings = settings
        self.stopped = ""  # why this run asks the server nothing more, "" while it answers
        self.vision = True  # False once the model has refused a screenshot

    def available(self) -> bool:
        if not self.settings.llm_model:
            logger.warning("LLM_BACKEND=openai needs LLM_MODEL: the model name your server knows "
                           "(for example gemma4:12b on Ollama)")
            return False
        return not self.stopped

    def complete_text(self, prompt: str) -> str:
        """The model's reply as text; LLMRequestError when there is none."""
        return self._chat(prompt)

    def complete_json(self, prompt: str, schema_hint: str) -> Optional[Dict[str, Any]]:
        return self._complete(prompt, schema_hint, None)

    def complete_json_with_image(self, prompt: str, schema_hint: str, image: Path) -> Optional[Dict[str, Any]]:
        """complete_json with the screenshot attached; page text only for a model without vision."""
        return self._complete(prompt, schema_hint, Path(image) if self.vision else None)

    def _complete(self, prompt: str, schema_hint: str, image: Optional[Path]) -> Optional[Dict[str, Any]]:
        request = ("%s\n\nRequired JSON shape:\n%s\n\n"
                   "Reply with ONE valid JSON object and nothing else.") % (prompt, schema_hint)
        for attempt in range(2):
            text = request + ("\nYour prior reply could not be parsed. Reply with JSON only." if attempt else "")
            try:
                output = self._look(text, image if self.vision else None)
            except LLMRequestError as error:
                logger.warning("%s: %s", self.label, error)
                return None
            parsed = _extract_json(output)
            if parsed is not None:
                return parsed
            logger.warning("%s returned unparseable JSON (attempt %d); output=%r",
                           self.label, attempt + 1, _snippet(output))
        return None

    def _look(self, text: str, image: Optional[Path]) -> str:
        """text with the screenshot attached; text alone once the model has refused one."""
        if image is None:
            return self._chat(text)
        kind = {".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}.get(image.suffix.lower(), "png")
        picture = "data:image/%s;base64,%s" % (kind, base64.b64encode(image.read_bytes()).decode("ascii"))
        try:
            return self._chat([{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": picture}}])
        except LLMRequestError as error:
            if error.status != 400:
                raise
        logger.warning("%s: %s did not take a screenshot; sending the page text only", self.label, self.settings.llm_model)
        self.vision = False
        return self._chat(text)

    def _stop(self, message: str, status: Optional[int] = None, quota: bool = False) -> LLMRequestError:
        self.stopped = message
        logger.warning("%s: %s. The rest of this run does not ask it again.", self.label, message)
        return LLMRequestError(message, status, quota)

    def _chat(self, content: Any) -> str:
        if self.stopped:
            raise LLMRequestError(self.stopped)
        url = (self.settings.llm_base_url or self.DEFAULT_BASE_URL).rstrip("/") + "/chat/completions"
        body = json.dumps({"model": self.settings.llm_model,
                           "messages": [{"role": "user", "content": content}]}).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "Morrow"}
        if self.settings.llm_api_key:
            headers["Authorization"] = "Bearer " + self.settings.llm_api_key
        slow = "no answer within %ds; raise LLM_TIMEOUT_S for a slower model" % self.settings.llm_timeout_s
        attempt = 0
        while True:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.settings.llm_timeout_s) as response:
                    return _reply_text(json.loads(response.read().decode("utf-8")))
            except urllib.error.HTTPError as error:
                status, detail = error.code, _error_detail(error)
                if status in (401, 403):
                    raise self._stop("the server refused the key (HTTP %d: %s); check LLM_API_KEY" % (status, detail), status)
                if status == 404:
                    raise self._stop("HTTP 404 (%s); check LLM_BASE_URL and LLM_MODEL" % detail, status)
                if status != 429 and status < 500:
                    raise LLMRequestError("HTTP %d: %s" % (status, detail), status) from None
                if attempt == self.RETRIES:
                    if status == 429:
                        raise self._stop("rate limit or usage limit reached (%s)" % detail, status, quota=True)
                    raise LLMRequestError("HTTP %d: %s" % (status, detail), status) from None
                wait = _retry_after(error.headers.get("Retry-After"), 2.0 ** attempt)
            except TimeoutError:
                raise LLMRequestError(slow) from None
            except ValueError as error:
                raise LLMRequestError("the reply was not chat-completions JSON (%s)" % type(error).__name__) from None
            except (OSError, http.client.HTTPException) as error:  # URLError included: refused, reset, cut short
                reason = getattr(error, "reason", error)
                if isinstance(reason, TimeoutError):
                    raise LLMRequestError(slow) from None
                if attempt == self.RETRIES:
                    raise self._stop("cannot reach %s (%s); is the server running?" % (url, reason))
                wait = 2.0 ** attempt
            time.sleep(min(wait, self.MAX_WAIT_S))
            attempt += 1


def _reply_text(reply: Any) -> str:
    try:
        content = reply["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LLMRequestError("the reply had no message") from None
    if isinstance(content, list):  # some servers answer in parts
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    # A reasoning model may write its thinking into the answer.
    return _THINKING.sub("", str(content)).strip()


def _error_detail(error: urllib.error.HTTPError) -> str:
    try:
        raw = error.read().decode("utf-8", errors="replace")
    except OSError:
        return error.reason or "no detail"
    try:
        found = json.loads(raw).get("error")
        raw = found.get("message", raw) if isinstance(found, dict) else str(found or raw)
    except (ValueError, AttributeError):
        pass
    return _snippet(raw, 200) or "no detail"


def _retry_after(value: Optional[str], default: float) -> float:
    try:
        return max(0.0, float(value)) if value is not None else default
    except ValueError:  # an HTTP date
        return default


class AnthropicClient(LLMClient):
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or Settings()

    def available(self) -> bool:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return False
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    def complete_json(
        self, prompt: str, schema_hint: str
    ) -> Optional[Dict[str, Any]]:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        try:
            import anthropic
        except ImportError:
            logger.warning("Anthropic package is not installed")
            return None

        model = self.settings.llm_model or "claude-haiku-4-5-20251001"
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        base_prompt = (
            "%s\n\nRequired JSON shape:\n%s\n\n"
            "Reply with ONE valid JSON object and nothing else."
        ) % (prompt, schema_hint)
        for attempt in range(2):
            request = base_prompt
            if attempt:
                request += "\nYour prior reply could not be parsed. Reply with JSON only."
            try:
                response = client.messages.create(
                    model=model,
                    max_tokens=2048,
                    messages=[{"role": "user", "content": request}],
                    timeout=self.settings.llm_timeout_s,
                )
            except (anthropic.APIError, OSError) as error:
                logger.warning("Anthropic request failed: %s", error)
                return None

            text_parts = [
                block.text
                for block in response.content
                if getattr(block, "type", "") == "text"
            ]
            output = "\n".join(text_parts)
            parsed = _extract_json(output)
            if parsed is not None:
                return parsed
            logger.warning(
                "Anthropic returned unparseable JSON (attempt %d); output=%r",
                attempt + 1,
                _snippet(output),
            )
        return None


class NullClient(LLMClient):
    def available(self) -> bool:
        return False

    def complete_json(
        self, prompt: str, schema_hint: str
    ) -> Optional[Dict[str, Any]]:
        return None


def build_client(settings: Settings) -> LLMClient:
    if os.environ.get("MORROW_DAILY_CODEX") == "1" and settings.llm_backend != LLMBackend.CODEX_CLI:
        settings = replace(settings, llm_backend=LLMBackend.CODEX_CLI, llm_model="")
    if settings.llm_backend == LLMBackend.NONE:
        return NullClient()

    if settings.llm_backend == LLMBackend.CODEX_CLI:
        codex_client = CodexCLIClient(settings)
        if codex_client.available():
            return codex_client
        logger.warning("Requested Codex CLI backend is unavailable; install `codex` on PATH")
        return NullClient()

    if settings.llm_backend == LLMBackend.OPENAI:
        openai_client = OpenAICompatibleClient(settings)
        if openai_client.available():
            return openai_client
        return NullClient()

    if settings.llm_backend == LLMBackend.OPENCODE_GO:
        from .opencode_go import OpenCodeGoClient

        go_client = OpenCodeGoClient(settings)
        return go_client if go_client.available() else NullClient()

    if settings.llm_backend == LLMBackend.ANTHROPIC:
        anthropic_client = AnthropicClient(settings)
        if anthropic_client.available():
            return anthropic_client
        logger.warning(
            "Requested Anthropic backend is unavailable; falling back to NullClient"
        )
        return NullClient()

    if settings.llm_backend == LLMBackend.CLAUDE_CLI:
        cli_client = ClaudeCLIClient(settings)
        if cli_client.available():
            return cli_client
        logger.warning(
            "Requested Claude CLI backend is unavailable; falling back to NullClient"
        )
        return NullClient()

    if settings.llm_backend == LLMBackend.KIRO_CLI:
        kiro_client = KiroCLIClient(settings)
        if kiro_client.available():
            return kiro_client
        logger.warning(
            "Requested Kiro CLI backend is unavailable; falling back to NullClient"
        )
        return NullClient()

    logger.warning(
        "Unknown LLM backend %r; falling back to NullClient", settings.llm_backend
    )
    return NullClient()


def complete_checked(
    client: LLMClient,
    prompt: str,
    schema_hint: str,
    check: Callable[[Dict[str, Any]], List[str]],
    tries: int = 2,
) -> Optional[Dict[str, Any]]:
    """complete_json, asked again with the exact problems when check refuses the reply.

    The validate-then-reask loop of instructor (567-labs/instructor, MIT). A reply
    in the wrong shape -- an option paraphrased, grounding naming no fact, a job
    left out of a batch -- used to be dropped with no second chance, which skipped
    the question or the job. check returns what is wrong with a reply, nothing
    when it is usable. The last reply is returned either way, so the caller's own
    checks still decide; this only buys the model one more look.
    """
    request = prompt
    response = None  # type: Optional[Dict[str, Any]]
    for attempt in range(max(1, tries)):
        response = client.complete_json(request, schema_hint)
        if response is None:
            return None
        problems = check(response)
        if not problems:
            return response
        logger.info("Reply refused (attempt %d): %s", attempt + 1, "; ".join(problems))
        request = (
            "%s\n\nYour previous reply was refused. Correct it, based on these "
            "errors: %s.\nPrevious reply: %s"
        ) % (prompt, "; ".join(problems), json.dumps(response, ensure_ascii=True)[:2000])
    return response


def _confidence_problem(response: Dict[str, Any]) -> List[str]:
    try:
        if math.isfinite(float(response.get("confidence"))):
            return []
    except (TypeError, ValueError):
        pass
    return ["confidence must be a number from 0 to 1"]


def _answer_problems(
    response: Dict[str, Any], fact_keys: List[str], options: List[str]
) -> List[str]:
    """What makes a resolve_answer reply unusable. Abstaining is a usable reply."""
    if response.get("can_answer") is not True:
        return []
    problems = []  # type: List[str]
    answer = response.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        problems.append("answer is empty")
    elif options and _normalise_space(answer) not in {_normalise_space(o) for o in options}:
        problems.append("answer must copy one of these options exactly: %s"
                        % json.dumps(options, ensure_ascii=True))
    grounded = response.get("grounded_in")
    if not isinstance(grounded, str) or not _grounding_matches(grounded, fact_keys):
        problems.append("grounded_in must name one of these fact keys: %s" % ", ".join(fact_keys))
    return problems + _confidence_problem(response)


def _selection_problems(
    response: Dict[str, Any], fact_keys: List[str], options: List[str]
) -> List[str]:
    raw = response.get("selected")
    if not isinstance(raw, list):
        return ["selected must be a list of options"]
    if not raw:
        return []
    problems = []  # type: List[str]
    known = {_normalise_space(option) for option in options}
    stray = [item for item in raw if not isinstance(item, str) or _normalise_space(item) not in known]
    if stray:
        problems.append("%s are not options; copy options exactly from: %s"
                        % (json.dumps(stray, ensure_ascii=True), json.dumps(options, ensure_ascii=True)))
    grounded = response.get("grounded_in")
    if not isinstance(grounded, str) or not _grounding_matches(grounded, fact_keys):
        problems.append("grounded_in must name one of these fact keys: %s" % ", ".join(fact_keys))
    return problems


def _batch_problems(response: Dict[str, Any], job_ids: List[str]) -> List[str]:
    entries = response.get("jobs")
    if not isinstance(entries, list):
        return ["jobs must be a list with one entry per job"]
    scored = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            if math.isfinite(float(entry.get("score"))):
                scored.add(entry.get("job_id"))
        except (TypeError, ValueError):
            pass
    missing = [job_id for job_id in job_ids if job_id not in scored]
    if missing:
        return ["these job_ids have no entry with a numeric score: %s" % ", ".join(missing)]
    return []


def score_jobs(
    client: LLMClient, profile: Profile, jobs: List[JobPosting]
) -> Dict[str, Dict[str, Any]]:
    if not client.available():
        return {}

    candidate = {
        "titles": profile.titles,
        "skills": profile.skills,
        "total_experience_years": profile.total_experience_years,
        "preferred_locations": profile.preferred_locations,
        "open_to_any_location": not profile.preferred_locations,
        "work_authorization": profile.work_authorization,
        "resume_excerpt": profile.resume_text[:2500],
    }
    results: Dict[str, Dict[str, Any]] = {}
    schema = (
        '{"jobs": [{"job_id": "...", "score": 0, '
        '"verdict": "strong|possible|weak", "reasons": ["..."], "gaps": ["..."]}]}'
    )
    # score_jobs takes no settings; the client carries them.
    client_settings = getattr(client, "settings", None)
    batch_size = max(1, getattr(client_settings, "llm_rank_batch_size", 20))
    workers = max(1, getattr(client_settings, "llm_rank_workers", 1))
    batches = [jobs[start : start + batch_size] for start in range(0, len(jobs), batch_size)]
    candidate_json = json.dumps(candidate, ensure_ascii=True)
    if workers == 1 or len(batches) < 2:
        scored = [_score_batch(client, candidate_json, batch, schema) for batch in batches]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
            scored = list(
                pool.map(lambda batch: _score_batch(client, candidate_json, batch, schema), batches)
            )
    for batch_results in scored:
        results.update(batch_results)
    return results


def _score_batch(
    client: LLMClient, candidate_json: str, batch: List[JobPosting], schema: str
) -> Dict[str, Dict[str, Any]]:
    results: Dict[str, Dict[str, Any]] = {}
    allowed_ids = {job.job_id for job in batch}
    candidate = json.loads(candidate_json)
    skills = candidate.get("skills") or []
    years = candidate.get("total_experience_years")
    candidate_years = (
        "a roughly %g-year candidate" % float(years) if isinstance(years, (int, float)) else "this candidate"
    )
    payload = [
        {
            "job_id": job.job_id,
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "experience": job.experience,
            "salary": job.salary,
            # Requirements usually sit past the opening pitch; 400 characters missed them.
            "description": job.description[:900],
            "tags": job.tags,
        }
        for job in batch
    ]
    prompt = (
        "Score each job from 0 to 100 for this candidate. Penalise experience "
        "mismatch (a job wanting clearly more years than %s has), "
        "wrong domain, and non-preferred locations unless "
        "open_to_any_location is true, in which case ignore which city it is in. "
        "Score 0 for a job the candidate could not legally take: one in a country "
        "where work_authorization does not let them work, or that says it needs "
        "visa sponsorship or citizenship they do not have. Reward LLM, "
        "AI, ML, agent, evaluation, and RAG roles. Return one entry per job.\n"
        "gaps: up to 3 things the job explicitly requires that the candidate's "
        "facts and resume do not show, each a short noun phrase such as "
        "\"Kubernetes\" or \"5+ years of Java\". Never list something the "
        "candidate has; empty when nothing is missing.\n"
        "Candidate: %s\nJobs: %s"
    ) % (candidate_years, candidate_json, json.dumps(payload, ensure_ascii=True))
    response = complete_checked(client, prompt, schema, lambda r: _batch_problems(r, sorted(allowed_ids)))
    if response is None:
        return results
    entries = response.get("jobs")
    if not isinstance(entries, list):
        return results
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        job_id = entry.get("job_id")
        if not isinstance(job_id, str) or job_id not in allowed_ids:
            continue
        try:
            score = float(entry.get("score"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        verdict = entry.get("verdict")
        if verdict not in ("strong", "possible", "weak"):
            verdict = "weak"
        reasons_value = entry.get("reasons")
        reasons = (
            [reason for reason in reasons_value if isinstance(reason, str)]
            if isinstance(reasons_value, list)
            else []
        )
        results[job_id] = {
            "score": max(0.0, min(100.0, score)),
            "verdict": verdict,
            "reasons": reasons,
            "gaps": real_gaps(entry.get("gaps"), skills),
        }
    return results


def _skill_key(text: str) -> str:
    # "APIs" and "API", "Node.js" and "nodejs": case, punctuation and a plural s do not make two skills.
    words = re.findall(r"[a-z0-9+#]+", text.casefold())
    return " ".join(word[:-1] if len(word) > 3 and word.endswith("s") else word for word in words)


def real_gaps(raw: Any, skills: List[str]) -> List[str]:
    """The model's gaps, minus any that name a skill the candidate lists.

    From Dossier's gap report (AienTech/dossier): the model proposes, code decides,
    so a skill on the profile is never reported missing however the model words it.
    """
    if not isinstance(raw, list):
        return []
    held = [key for key in (_skill_key(skill) for skill in skills) if key]
    gaps = []  # type: List[str]
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        gap = " ".join(item.split())[:80]
        key = " %s " % _skill_key(gap)
        if any(" %s " % skill in key for skill in held) or gap in gaps:
            continue
        gaps.append(gap)
    return gaps[:3]


def _normalise_space(value: str) -> str:
    return " ".join(value.split()).casefold()


def _grounding_matches(grounded_in: str, fact_keys: List[str]) -> bool:
    normalised_grounding = "".join(
        character for character in grounded_in.casefold() if character.isalnum()
    )
    return any(
        "".join(character for character in key.casefold() if character.isalnum())
        in normalised_grounding
        for key in fact_keys
    )


def _abstain(question: str, reason: str) -> AnswerResolution:
    logger.info("Abstaining from question %r: %s", question, reason)
    return AnswerResolution.abstain(reason)


def _trim_to_boundary(text: str, limit: int) -> str:
    """Cut to at most `limit` characters without ending mid-word.

    A hard slice produced "...engineering dynamic prompt templates with gr",
    which a person then read. Prefer the last sentence end, then the last word
    break, so what is submitted at least finishes a thought.
    """
    if len(text) <= limit:
        return text
    window = text[:limit]
    for terminator in (". ", "! ", "? ", ".\n", ".", "!", "?"):
        cut = window.rfind(terminator)
        if cut >= limit // 2:
            return window[: cut + len(terminator.rstrip())].rstrip()
    cut = window.rfind(" ")
    if cut >= limit // 2:
        return window[:cut].rstrip()
    return window.rstrip()


def resolve_selection(
    client: LLMClient,
    profile: Profile,
    question: str,
    options: List[str],
) -> Tuple[Optional[List[str]], str]:
    """Choose every option that applies, for a select-all-that-apply question.

    Returns (selected options, reason). The selections are returned exactly as
    rendered, so the caller can match them back to controls. A single-answer
    resolution cannot serve here: the checkbox handler used to resolve one
    answer and tick one box, which makes a genuine multi-select unanswerable.
    """
    if not client.available():
        return None, "llm_unavailable"
    if not options:
        return None, "no_options_rendered"

    facts = profile.known_facts()
    if profile.resume_text:
        facts["resume"] = profile.resume_text[:6000]
    prompt = (
        "This question allows more than one answer. Choose EVERY supplied option "
        "that is true for this candidate, using ONLY the supplied facts. Copy "
        "each chosen option exactly as given. Choose none if the facts do not "
        "support any. Never infer and never estimate.\nInput: %s"
    ) % json.dumps(
        {"facts": facts, "question": question, "options": options},
        ensure_ascii=True,
    )
    schema = '{"selected": ["..."], "grounded_in": "", "confidence": 0.0}'
    response = complete_checked(client, prompt, schema, lambda r: _selection_problems(r, list(facts.keys()), options))
    if response is None:
        return None, "llm_no_response"

    raw = response.get("selected")
    if not isinstance(raw, list):
        return None, "llm_no_selection"

    lookup = {_normalise_space(option).casefold(): option for option in options}
    chosen: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        matched = lookup.get(_normalise_space(item).casefold())
        if matched is not None and matched not in chosen:
            chosen.append(matched)
    if not chosen:
        return None, "llm_selected_nothing" if raw == [] else "llm_selection_not_in_options"

    grounded = response.get("grounded_in")
    if not isinstance(grounded, str) or not grounded.strip():
        return None, "ungrounded"
    if not _grounding_matches(grounded, list(facts.keys())):
        return None, "grounding_not_verifiable"
    return chosen, ""


_LOCATION_NOT_STATED = "not stated in this posting"


def resolve_answer(
    client: LLMClient,
    profile: Profile,
    question: str,
    options: Optional[List[str]] = None,
    prior: Optional[Dict[str, str]] = None,
    job_context: Optional[Dict[str, str]] = None,
    rejected: Optional[Dict[str, str]] = None,
) -> AnswerResolution:
    if not client.available():
        return _abstain(question, "llm_unavailable")

    facts = profile.known_facts()
    if profile.resume_text:
        facts["resume"] = profile.resume_text[:6000]
    # The posting's own details, under job_* keys so grounding still verifies
    # against a named fact. "Will you attend the walk-in?" names no city, so a
    # candidate who attends walk-ins only in Delhi-NCR cannot answer it from the
    # profile alone and abstained -- three applications lost in one run. The
    # walk-in is at the employer's location, so the posting resolves it.
    if job_context is not None:
        for key, value in job_context.items():
            if value:
                facts["job_%s" % key] = value
        # Say so when the posting has no location, rather than leaving the key
        # out. A question that names no city and a profile that answers by city
        # leaves the model with nothing to ground on, and it abstains -- which
        # skips the job. Stated as a value, "not stated" is something a fact can
        # answer about. Prose in the profile telling the model never to assume a
        # location did not work: it dragged the in-region answers to No too.
        facts.setdefault("job_location", _LOCATION_NOT_STATED)
    # A list of blank strings is not a list of choices. handle_radio builds
    # options from label text, and when the labels have not painted it produces
    # ['', ''] -- truthy, so an earlier guard let it through, the model was
    # handed two blank options and answered in prose, and nothing matched.
    usable_options = [o for o in (options or []) if o and o.strip()]
    request: Dict[str, Any] = {"facts": facts, "question": question}
    if usable_options:
        request["options"] = usable_options
    if prior:
        request["prior_answers"] = prior
    if rejected:
        request["site_rejected"] = rejected
    prompt = (
        "Answer ONLY from the supplied facts. If the facts do not contain what "
        "is needed, you MUST abstain. Never estimate, never infer, never use a "
        "typical or common value. grounded_in must name the exact supplied fact "
        "key supporting the answer. For options, copy one option exactly.\n"
        # Without this the model treats the posting's city as the candidate's.
        "Any fact whose key starts with job_ describes the JOB, not the "
        "candidate. Use those only to decide which place or role a question "
        "refers to when the question itself does not say -- for instance an "
        "interview or walk-in with no city named is at job_location. Never "
        "treat job_ facts as statements about the candidate, and never answer "
        "a question about the candidate from them alone. job_requirements, when "
        "present, lists what this posting asks for: use it to choose which true "
        "fact to lead with and which of the posting's words to use for it.\n"
        + EMPLOYER_STANCE + "\n"
        "prior_answers, when present, are this form's earlier questions and "
        "the answers already typed: use them only to tell what a follow-up such "
        "as \"If yes, which city?\" refers to, and still ground the answer in a fact.\n"
        # From beatwad/LinkedIn-AI-Job-Applier-Ultimate: the site's own error says
        # what shape it wants ("Enter a whole number between 0 and 30").
        "site_rejected, when present, is the answer the site refused and its "
        "error message: give the same fact in the shape the error asks for, "
        "such as a bare whole number, or abstain if no fact fits.\n"
        # These answers go into a chat box, not a cover letter. A yes/no question
        # answered in 192 characters was rejected outright: the drawer closed
        # without submitting and the application was lost. Four of thirty-eight
        # attempts failed this way in one run, all of them long answers, while
        # every short answer went through.
        "Keep the answer under 90 characters, and make it a complete sentence "
        "or a bare value -- never a fragment. Naukri's chat box rejects longer "
        "answers: the drawer closes without submitting and the application is "
        "lost, which was verified by sending the same answer long and short to "
        "the same job. A yes or no question gets \"Yes\" or \"No\". A question "
        "asking for a value gets just the value. Even a question inviting "
        "several lines must be answered within the limit, so pick the single "
        "most useful sentence rather than starting a longer answer that will "
        "be cut off.\nInput: %s"
    ) % json.dumps(request, ensure_ascii=True)
    schema = (
        '{"can_answer": false, "answer": "", "grounded_in": "", '
        '"confidence": 0.0}'
    )
    response = complete_checked(client, prompt, schema, lambda r: _answer_problems(r, list(facts.keys()), usable_options))
    if response is None:
        return _abstain(question, "llm_no_response")

    if response.get("can_answer") is not True:
        stated_reason = response.get("answer") or response.get("grounded_in")
        # One line: the reason is written into answers.txt, where a line break could start a fake Q:/A:.
        reason = " ".join(stated_reason.split()) if isinstance(stated_reason, str) else "llm_abstained"
        return _abstain(question, reason or "llm_abstained")

    answer_value = response.get("answer")
    grounded_value = response.get("grounded_in")
    if not isinstance(answer_value, str) or not answer_value.strip():
        return _abstain(question, "empty_answer")
    if not isinstance(grounded_value, str) or not grounded_value.strip():
        return _abstain(question, "ungrounded")
    if not _grounding_matches(grounded_value, list(facts.keys())):
        return _abstain(question, "grounding_not_verifiable")

    try:
        confidence = float(response.get("confidence"))
    except (TypeError, ValueError):
        return _abstain(question, "invalid_confidence")
    if not math.isfinite(confidence) or confidence < 0.6:
        return _abstain(question, "low_confidence")
    confidence = min(confidence, 1.0)

    answer_text = answer_value.strip()
    # `options` empty rather than None means the page offered choices and none
    # could be scraped. Matching against nothing rejected every answer, so the
    # walk-in and salutation questions abstained with a fact sitting right there.
    if usable_options:
        option_lookup = {
            _normalise_space(option).casefold(): option
            for option in usable_options
        }
        matched_option = option_lookup.get(_normalise_space(answer_text).casefold())
        if matched_option is None:
            return _abstain(question, "llm_answer_not_in_options")
        answer_text = matched_option

    limit = getattr(
        getattr(client, "settings", None), "max_answer_chars", 1200
    )
    if len(answer_text) > limit:
        answer_text = _trim_to_boundary(answer_text, limit)
        logger.warning(
            "Trimmed an overlong answer to %d characters for question %r",
            len(answer_text),
            question,
        )

    return AnswerResolution.resolved(
        Answer(
            text=answer_text,
            grounded_in=grounded_value.strip(),
            source=AnswerSource.LLM,
            confidence=confidence,
        )
    )


JUDGED_MAX_CHARS = 90

_JUDGE_PROMPT = (
    "A job application asks the candidate a screening question that their stated "
    "facts do not answer directly. Decide whether ONE of these honest inferences "
    "answers it. If none does, set can_answer to false: a skipped question costs "
    "one job, a wrong answer is a false statement made in their name.\n"
    "1. A skill, tool, framework, language or domain that appears nowhere in their "
    "facts: they have no recorded experience with it. Answer 0 for years (or the "
    "option meaning none, 0 or less than a year) and No for 'have you worked "
    "with it'.\n"
    "2. A skill their resume shows them using: the years are the time of the role "
    "or project where they used it, never more than their total experience. Quote "
    "that resume line.\n"
    "3. A follow-up whose premise their facts make false, such as 'If yes, share "
    "your employee code' when their facts say they never worked there: answer N/A, "
    "or the option meaning not applicable.\n"
    "4. A choice list without their stated value: pick the range that contains their "
    "number, or Other, None of these or Not applicable when nothing else fits.\n"
    "5. A question their facts already answer in other words (a city they list, a "
    "work mode or shift they accept or declined): give that answer and quote "
    "the fact.\n"
    "When more than one inference is true, prefer the one that fits THE JOB below "
    "best (its city among their preferred locations, the posting's own name for a "
    "skill their resume shows), as the candidate would.\n"
    "Never answer about gender, religion, caste, race, disability, criminal "
    "history, visa, sponsorship, citizenship or the legal right to work in a "
    "country. Never write a motivation or essay answer. Never invent a number, "
    "date, name, percentage or year that is not written in their facts.\n"
    "evidence: copy a phrase word for word from their facts (or from the job, when "
    "the answer rests on it) unless the answer is 0, None, No, N/A or Other. "
    "reason: one short sentence a person can check, for example 'CrewAI is not "
    "named in their resume, profile or answers'. depends_on_posting: true when the "
    "answer rests on this job's details (its city, its company) rather than on "
    "them alone.\n"
    "Keep answer under 90 characters: a bare value, Yes or No, or one short "
    "sentence. With options, copy one option exactly.\n\n"
    "THE CANDIDATE'S FACTS\n%s\n\nTHE JOB\n%s\n\nINPUT\n%s"
)
_JUDGE_SCHEMA = (
    '{"can_answer": false, "answer": "", "evidence": "", "reason": "", '
    '"depends_on_posting": false}'
)
_NOTHING_CLAIMED = re.compile(
    r"^\s*(zero|none|no|nil|n/?a|not applicable|others?|none of (the|these)( above)?"
    r"|fresher|no experience|less than (1|one|a) year)\b",
    re.I,
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def claims_nothing(answer: str) -> bool:
    """0 years, No, N/A, Other: an answer that asserts no experience or fact of theirs."""
    if _NOTHING_CLAIMED.match(answer):
        return True
    numbers = [float(n) for n in _NUMBER.findall(answer)]
    return bool(numbers) and min(numbers) == 0


def _quoted(evidence: str, text: str) -> bool:
    def norm(value: str) -> str:
        for curly, plain in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"')):
            value = value.replace(curly, plain)
        return " ".join(value.casefold().split())

    quote = norm(evidence).strip(" .\"'")
    return len(quote) >= 12 and quote in norm(text)


def judge_answer(
    client: LLMClient,
    question: str,
    candidate_text: str,
    options: Optional[List[str]] = None,
    job_context: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """A second look at a question the strict pass abstained on.

    Returns {"answer", "reason", "evidence", "depends_on_posting"}, or None when
    no listed inference applies, the claim is not quoted from the facts, or a
    number in a typed answer is not written in them.
    """
    if not client.available():
        return None
    usable_options = [o for o in (options or []) if o and o.strip()]
    job_text = "\n".join("%s: %s" % (k, v) for k, v in (job_context or {}).items() if v)
    request: Dict[str, Any] = {"question": question}
    if usable_options:
        request["options"] = usable_options
    prompt = _JUDGE_PROMPT % (
        candidate_text[:12000],
        job_text or "not given",
        json.dumps(request, ensure_ascii=True),
    )
    response = client.complete_json(prompt, _JUDGE_SCHEMA)
    if response is None:
        logger.info("No judgement for %r: the model did not answer", question)
        return None
    if response.get("can_answer") is not True:
        logger.info("No judgement for %r: %s", question, response.get("reason") or "none applies")
        return None

    answer, reason, evidence = (
        response.get(key) if isinstance(response.get(key), str) else ""
        for key in ("answer", "reason", "evidence")
    )
    answer, reason, evidence = answer.strip(), reason.strip(), evidence.strip()
    refusal = ""
    if not answer or not reason:
        refusal = "no answer or no reason given"
    elif usable_options:
        lookup = {_normalise_space(option): option for option in usable_options}
        matched = lookup.get(_normalise_space(answer))
        if matched is None:
            refusal = "%r is not one of the options" % answer
        answer = matched or answer
    elif len(answer) > JUDGED_MAX_CHARS:
        refusal = "the answer runs past %d characters" % JUDGED_MAX_CHARS
    else:
        stated = set(_NUMBER.findall(candidate_text))
        invented = [n for n in _NUMBER.findall(answer) if float(n) != 0 and n not in stated]
        if invented:
            refusal = "%s is not written in their facts" % ", ".join(invented)
    if not refusal and not claims_nothing(answer):
        if not _quoted(evidence, candidate_text + "\n" + job_text):
            refusal = "the evidence %r is not a quote from their facts" % evidence
    if refusal:
        logger.info("Refused the judged answer %r to %r: %s", answer, question, refusal)
        return None
    return {
        "answer": answer,
        "reason": reason,
        "evidence": evidence,
        "depends_on_posting": response.get("depends_on_posting") is True,
    }


__all__ = [
    "AnthropicClient",
    "ClaudeCLIClient",
    "KiroCLIClient",
    "LLMClient",
    "NullClient",
    "build_client",
    "claims_nothing",
    "complete_checked",
    "judge_answer",
    "resolve_answer",
    "score_jobs",
]
