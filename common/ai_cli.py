"""Writing providers for Daily Flow (Codex) and standalone CLI/API callers.

Web-enabled Codex jobs get native search, not shell or MCP tools. API model
requests and all web=False requests remain text-only.
"""

from contextlib import ExitStack
from dataclasses import replace
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Event
import time
from typing import List, Optional

from . import codex_cli, os_compat
from .models import LLMBackend, Settings

logger = logging.getLogger(__name__)

TIMEOUT_S = int(os.getenv("PIPELINE_AI_TIMEOUT_S") or 1800)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CLAUDE_LOGIN = re.compile(
    r"^(?:Error: )?(?:Not logged in|Login expired)[ ·.]+Please run /login\.?[ \t]*$", re.M | re.I,
)
_GO_WEB_ERROR = 'OpenCode Go is text-only; web research needs a research CLI (codex, claude or kiro-cli).'
# Installed by the pipeline CLI so its worker threads share a stop request.
# Dashboard preparation supplies its own event instead.
shutdown_event = None
# False keeps the CLI in the caller's process group, for a worker whose whole group the
# dashboard stops (froned-dashbord/learning_practice.py); True gives each answer its own.
OWN_PROCESS_GROUP = True


class AIError(RuntimeError):
    pass


class QuotaError(AIError):
    """The CLI stopped because the model's session or usage limit was hit; wait, do not retry per job."""


class ClaudeSignInError(AIError):
    def __init__(self) -> None:
        super().__init__("Claude Code is not signed in or its login expired. Run `claude auth login` "
                         "or interactive `/login` in the same runtime, then retry.")


def chosen_cli(wanted: Optional[str] = None, web: bool = True) -> str:
    """Report readiness from the process environment without loading workspace settings."""
    wanted = _requested_cli(wanted, web)
    if wanted == LLMBackend.OPENCODE_GO:
        return wanted if not web and _go_key_present() else ""
    return _available_cli(wanted, web)


def _requested_cli(wanted: str | None, web: bool, settings: Settings | None = None) -> str:
    explicit = (wanted or "").strip().lower()
    requested = (wanted or os.getenv("PIPELINE_AI_CLI") or "").strip().lower()
    if not web and (requested == LLMBackend.OPENCODE_GO or (not explicit and _configured_go(settings))):
        return "codex" if os.getenv("MORROW_DAILY_CODEX") == "1" else LLMBackend.OPENCODE_GO
    return requested


def _configured_go(settings: Settings | None) -> bool:
    backend = settings.llm_backend if settings is not None else os.getenv("LLM_BACKEND", "")
    return backend.strip().lower() == LLMBackend.OPENCODE_GO


def _go_key_present(settings: Settings | None = None) -> bool:
    key = settings.opencode_go_api_key if settings is not None else os.getenv("OPENCODE_GO_API_KEY", "")
    return bool(key.strip())


def _available_cli(wanted: str, web: bool) -> str:
    if wanted == "codex":
        return "codex" if shutil.which("codex") else ""
    if wanted == "both":
        wanted = ""
    if wanted == "openai":
        return "openai" if not web and _api_configured() else ""
    if wanted in ("kiro", "kiro-cli"):
        return "kiro" if shutil.which("kiro-cli") else ""
    if wanted == "claude" or not wanted:
        if shutil.which("claude"):
            return "claude"
        if not wanted and shutil.which("kiro-cli"):
            return "kiro"
    if not wanted and not web and _api_configured():
        return "openai"
    return ""


def _api_configured() -> bool:
    return os.getenv("LLM_BACKEND", "").strip().lower() == "openai" and bool(os.getenv("LLM_MODEL", "").strip())


def team(wanted: Optional[str] = None) -> List[str]:
    """The CLIs that research together: every installed one for 'both' (the default), else the one asked for."""
    wanted = (wanted or os.getenv("PIPELINE_AI_CLI") or "both").strip().lower()
    if wanted == "both":
        return [cli for cli, binary in (("claude", "claude"), ("kiro", "kiro-cli")) if shutil.which(binary)]
    chosen = chosen_cli(wanted)
    return [chosen] if chosen else []


def command_for(cli: str, prompt: str, web: bool = True) -> List[str]:
    """The command line for one answer; web=False gives the CLI no tools at all.

    Kiro takes the prompt as an argument; claude reads it on stdin (see ask).
    """
    if cli == "codex":
        return codex_cli.command(web=web)
    if cli == "kiro":
        trust = "--trust-tools=web_search,web_fetch" if web else "--trust-tools="
        return ["kiro-cli", "chat", "--no-interactive", trust, prompt]
    # Web research only (or nothing): no shell, no file edits.
    tools = ["--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch", "WebFetch"] if web else ["--tools", ""]
    command = ["claude", "-p"] + tools + [
        "--permission-mode", "dontAsk",
        # None of the user's MCP servers: they are slow to start and can outlive the answer.
        "--strict-mcp-config",
        "--output-format", "text",
        "--no-session-persistence",
    ]
    model = os.getenv("PIPELINE_AI_MODEL", "")
    if model:
        command += ["--model", model]
    return command


def ask(prompt: str, cli: Optional[str] = None, timeout_s: int = TIMEOUT_S, web: bool = True, cancel_event=None,
        settings: Optional[Settings] = None) -> str:
    """The assistant's answer as plain text; AIError when there is none or it failed.

    Pass settings to use API configuration loaded by the caller rather than from .env.
    """
    if cancel_event is None:
        cancel_event = shutdown_event
    if cancel_event is not None and cancel_event.is_set():
        raise AIError('AI preparation was cancelled')
    requested = _requested_cli(cli, web, settings)
    if requested == LLMBackend.OPENCODE_GO:
        if web:
            raise AIError(_GO_WEB_ERROR)
        chosen = requested
    elif not web and (cli or "").strip().lower() == LLMBackend.OPENAI:
        chosen = LLMBackend.OPENAI
    elif settings is not None and requested != _requested_cli(cli, web):
        chosen = _available_cli(requested, web)
    else:
        chosen = chosen_cli(cli, web=web)
    if not chosen:
        if requested == 'codex':
            raise AIError('Codex CLI (codex) was not found on PATH.')
        if web:
            if _configured_go(settings):
                raise AIError(_GO_WEB_ERROR)
            raise AIError("this step searches the web, which needs a research CLI (codex, claude or kiro-cli) "
                          "on PATH; the LLM_BACKEND=openai model has no web tools")
        raise AIError("no AI assistant: install Claude Code or Kiro CLI, or set LLM_BACKEND=openai and LLM_MODEL "
                      "(or PIPELINE_AI_CLI names a missing one)")
    logger.info("Asking %s (this can take a few minutes)...", chosen)
    if chosen in (LLMBackend.OPENAI, LLMBackend.OPENCODE_GO):
        return _ask_api(prompt, timeout_s, settings, cancel_event, chosen)
    with ExitStack() as resources:
        answer_file = None
        cmd = command_for(chosen, prompt, web)
        if chosen == 'codex':
            cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix='morrow-codex-'))
            env = codex_cli.environment()
            if web:
                answer_file = Path(cwd) / codex_cli.RESEARCH_ANSWER
        else:
            env, cwd = None, None
        if chosen == 'kiro':
            stdin = subprocess.DEVNULL
        else:
            # An anonymous stdin file keeps the prompt, resume text included, off argv (Windows
            # allows 32,767 characters of command line, Linux 128 KiB per argument) and allows
            # cancellable waits.
            stdin = resources.enter_context(tempfile.TemporaryFile(mode='w+', encoding='utf-8'))
            stdin.write(prompt)
            stdin.seek(0)
        try:
            spawn = os_compat.popen_group if OWN_PROCESS_GROUP else subprocess.Popen
            proc = spawn(os_compat.command(cmd), stdin=stdin, stderr=subprocess.PIPE,
                         stdout=subprocess.DEVNULL if answer_file else subprocess.PIPE,
                         text=True, encoding='utf-8', cwd=cwd, env=env)
        except OSError as exc:
            raise AIError("%s could not be started: %s" % (chosen, exc)) from exc
        stdout, stderr = _wait_for_answer(proc, chosen, timeout_s, cancel_event)
        if answer_file is not None and proc.returncode == 0:
            # Do not accept a search transcript or diagnostic as study material.
            try:
                stdout = answer_file.read_text(encoding='utf-8')
            except (OSError, UnicodeError):
                raise AIError('Codex did not produce a readable final answer.') from None
    out = _ANSI.sub("", stdout or "").strip()
    failed = proc.returncode != 0 or not out
    if chosen == "claude" and (
        _CLAUDE_LOGIN.fullmatch(out)
        or (failed and (_CLAUDE_LOGIN.search(out) or _CLAUDE_LOGIN.search(_ANSI.sub("", stderr or "").strip())))
    ):
        raise ClaudeSignInError()
    if failed:
        if chosen == 'codex':
            # CLI diagnostics can echo the prompt. Never log or propagate them.
            if proc.returncode and re.search(r'^ERROR: [^\n]*(?:usage limit|rate[_ -]?limit|out of quota)',
                                             stderr or '', re.I | re.M):
                raise QuotaError('Codex usage limit reached.')
            raise AIError('Codex returned no usable answer; check codex login status and usage.')
        from .llm import note_out_of_quota

        tail = (stderr or out or "no output")[-400:]
        if note_out_of_quota(stderr or out or ""):
            raise QuotaError("%s is out of quota: %s" % (chosen, tail))
        raise AIError("%s exited %d: %s" % (chosen, proc.returncode, tail))
    return out


def _ask_api(prompt: str, timeout_s: int, settings: Optional[Settings], cancel_event: Optional[Event],
             backend: str) -> str:
    from .config import load_settings
    from .llm import LLMRequestError, OpenAICompatibleClient

    settings = settings or load_settings()
    # LLM_TIMEOUT_S is set for a slow local model; never wait less than that.
    settings = replace(settings, llm_timeout_s=max(timeout_s, settings.llm_timeout_s))
    if backend == LLMBackend.OPENCODE_GO:
        if not _go_key_present(settings):
            raise AIError('OpenCode Go needs OPENCODE_GO_API_KEY; set it to your OpenCode Go subscription key.')
        from .opencode_go import OpenCodeGoClient

        client = OpenCodeGoClient(replace(settings, llm_backend=backend))
    else:
        client = OpenAICompatibleClient(settings)
        if not client.available():
            raise AIError("LLM_BACKEND=openai needs LLM_MODEL in .env")
    try:
        answer = client.complete_text(prompt)
    except LLMRequestError as exc:
        raise (QuotaError if exc.quota else AIError)("%s: %s" % (client.label, exc)) from None
    # An HTTP request cannot be interrupted; a stop that came meanwhile still wins.
    if cancel_event is not None and cancel_event.is_set():
        raise AIError('AI preparation was cancelled')
    if not answer:
        raise AIError("%s returned an empty answer" % client.label)
    return answer


def _wait_for_answer(proc, chosen, timeout_s, cancel_event):
    try:
        if cancel_event is None:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        else:
            deadline = time.monotonic() + timeout_s
            while True:
                if cancel_event.is_set():
                    _kill_group(proc)
                    raise AIError('AI preparation was cancelled')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout_s)
                try:
                    stdout, stderr = proc.communicate(timeout=min(1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise AIError("%s ran past %d seconds" % (chosen, timeout_s))
    return stdout, stderr


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os_compat.killpg(proc, os_compat.SIGKILL)
    except OSError:
        proc.kill()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        logger.warning("The AI CLI's output pipes stayed open after it was killed.")


def markdown_from(answer: str, first_heading: str = "#") -> str:
    """The answer from its first markdown heading on, without a wrapping ``` fence."""
    text = answer.strip()
    fenced = re.match(r"^```(?:markdown|md)?\n(.*)\n```$", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start = re.search(r"^%s" % re.escape(first_heading), text, re.M)
    return (text[start.start():] if start else text).strip() + "\n"
