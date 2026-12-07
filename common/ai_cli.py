"""Ask the claude or kiro command line for a piece of writing, with web search on.

The morning pipeline uses this to write the day's study notes and the briefing
agents' files. The CLI only gets web tools; it answers on stdout and the pipeline
checks the text before writing any file, so a bad answer never lands on disk.

    PIPELINE_AI_CLI=both|claude|kiro   (default: both; the briefing agents then ask claude
                                        and kiro and merge the two answers, see team())

A text-only ask (web=False: onboarding, practice papers) can also go to the
OpenAI-compatible model of LLM_BACKEND=openai, when it is asked for by name or no CLI
is installed. It gets no web tools, so web research still needs claude or kiro.
    PIPELINE_AI_TIMEOUT_S=1800    (seconds one answer may take; web research can be slow)
"""

from contextlib import ExitStack
from dataclasses import replace
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import List, Optional

from . import codex_cli, os_compat

logger = logging.getLogger(__name__)

TIMEOUT_S = int(os.getenv("PIPELINE_AI_TIMEOUT_S") or 1800)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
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


def chosen_cli(wanted: Optional[str] = None, web: bool = True) -> str:
    """The assistant to use: the one asked for, else claude, else kiro-cli.

    With web=False the OpenAI-compatible model (LLM_BACKEND=openai) also counts: asked for
    as "openai", or when neither CLI is installed.
    """
    wanted = (wanted or os.getenv("PIPELINE_AI_CLI") or "").strip().lower()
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
        settings=None) -> str:
    """The assistant's answer as plain text; AIError when there is none or it failed.

    settings names the OpenAI-compatible model when the caller read .env itself; otherwise
    it is loaded from .env.
    """
    if cancel_event is None:
        cancel_event = shutdown_event
    if cancel_event is not None and cancel_event.is_set():
        raise AIError('AI preparation was cancelled')
    # Codex and the API model are explicit text-only choices, not research agents.
    chosen = cli if cli in ('codex', 'openai') and not web else chosen_cli(cli, web=web)
    if not chosen:
        if web:
            raise AIError("this step searches the web, which needs Claude Code (claude) or Kiro CLI (kiro-cli) "
                          "on PATH; the LLM_BACKEND=openai model has no web tools")
        raise AIError("no AI assistant: install Claude Code or Kiro CLI, or set LLM_BACKEND=openai and LLM_MODEL "
                      "(or PIPELINE_AI_CLI names a missing one)")
    logger.info("Asking %s (this can take a few minutes)...", chosen)
    if chosen == 'openai':
        return _ask_api(prompt, timeout_s, settings, cancel_event)
    with ExitStack() as resources:
        if chosen == 'codex':
            cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix='morrow-codex-'))
            cmd, env = codex_cli.command(), codex_cli.environment()
        else:
            cmd, env, cwd = command_for(chosen, prompt, web), None, None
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
            proc = spawn(os_compat.command(cmd), stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding='utf-8', cwd=cwd, env=env)
        except OSError as exc:
            raise AIError("%s could not be started: %s" % (chosen, exc)) from exc
        stdout, stderr = _wait_for_answer(proc, chosen, timeout_s, cancel_event)
    out = _ANSI.sub("", stdout or "").strip()
    if proc.returncode != 0 or not out:
        if chosen == 'codex':
            # CLI diagnostics can echo the prompt. Never log or propagate them.
            raise AIError('Codex returned no usable answer; check codex login status and usage.')
        from .llm import note_out_of_quota

        tail = (stderr or out or "no output")[-400:]
        if note_out_of_quota(stderr or out or ""):
            raise QuotaError("%s is out of quota: %s" % (chosen, tail))
        raise AIError("%s exited %d: %s" % (chosen, proc.returncode, tail))
    return out


def _ask_api(prompt, timeout_s, settings, cancel_event) -> str:
    from .config import load_settings
    from .llm import LLMRequestError, OpenAICompatibleClient

    settings = settings or load_settings()
    # LLM_TIMEOUT_S is set for a slow local model; never wait less than that.
    client = OpenAICompatibleClient(replace(settings, llm_timeout_s=max(timeout_s, settings.llm_timeout_s)))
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
