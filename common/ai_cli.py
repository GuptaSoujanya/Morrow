"""Ask a selected command-line AI for a piece of writing, with optional web search.

The morning pipeline uses this to write the day's study notes and the briefing
agents' files. The CLI only gets web tools; it answers on stdout and the pipeline
checks the text before writing any file, so a bad answer never lands on disk.

    PIPELINE_AI_CLI=both|claude|kiro|grok (default: both; the briefing agents then ask claude
                                        and kiro and merge the two answers, see team())
    PIPELINE_AI_TIMEOUT_S=1800    (seconds one answer may take; web research can be slow)
"""

from contextlib import ExitStack
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import List, Optional

from . import codex_cli, grok_cli

logger = logging.getLogger(__name__)

TIMEOUT_S = int(os.getenv("PIPELINE_AI_TIMEOUT_S") or 1800)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Installed by the pipeline CLI so its worker threads share a stop request.
# Dashboard preparation supplies its own event instead.
shutdown_event = None


class AIError(RuntimeError):
    pass


class QuotaError(AIError):
    """The CLI stopped because the model's session or usage limit was hit; wait, do not retry per job."""


def requested_cli(wanted: Optional[str] = None) -> str:
    """Resolve flag over environment without substituting another installed provider."""
    return (wanted or os.getenv("PIPELINE_AI_CLI") or "both").strip().lower()


def chosen_cli(wanted: Optional[str] = None) -> str:
    """The CLI to use: the one asked for, else claude, else kiro-cli."""
    wanted = requested_cli(wanted)
    if wanted in ("grok", "grok-cli"):
        return "grok" if grok_cli.executable() else ""
    if wanted == "both":
        wanted = ""
    if wanted in ("kiro", "kiro-cli"):
        return "kiro" if shutil.which("kiro-cli") else ""
    if wanted == "claude" or not wanted:
        if shutil.which("claude"):
            return "claude"
        if not wanted and shutil.which("kiro-cli"):
            return "kiro"
    return ""


def team(wanted: Optional[str] = None) -> List[str]:
    """For 'both' use installed Claude and Kiro; otherwise use only the requested CLI."""
    wanted = requested_cli(wanted)
    if wanted == "both":
        return [cli for cli, binary in (("claude", "claude"), ("kiro", "kiro-cli")) if shutil.which(binary)]
    chosen = chosen_cli(wanted)
    return [chosen] if chosen else []


def command_for(cli: str, prompt: str, web: bool = True) -> List[str]:
    """The command line for one answer; web=False gives the CLI no tools at all."""
    if cli == "kiro":
        trust = "--trust-tools=web_search,web_fetch" if web else "--trust-tools="
        return ["kiro-cli", "chat", "--no-interactive", trust, prompt]
    if cli != "claude":
        raise AIError(f"{cli} does not support a standalone command line")
    # Web research only (or nothing): no shell, no file edits.
    tools = ["--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch", "WebFetch"] if web else ["--tools", ""]
    command = ["claude", "-p", prompt] + tools + [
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


def ask(prompt: str, cli: Optional[str] = None, timeout_s: int = TIMEOUT_S, web: bool = True, cancel_event=None) -> str:
    """The CLI's answer as plain text; AIError when there is no CLI or it failed."""
    if cancel_event is None:
        cancel_event = shutdown_event
    if cancel_event is not None and cancel_event.is_set():
        raise AIError('AI preparation was cancelled')
    # Codex is an explicit text-only choice for onboarding, not a research agent.
    chosen = 'codex' if cli == 'codex' and not web else chosen_cli(cli)
    if not chosen:
        raise AIError(f"No AI CLI available for selection: {requested_cli(cli)}")
    logger.info("Asking %s (this can take a few minutes)...", chosen)
    with ExitStack() as resources:
        if chosen == 'codex':
            cwd = resources.enter_context(tempfile.TemporaryDirectory(prefix='morrow-codex-'))
            # An anonymous stdin file keeps resume text off argv and allows cancellable waits.
            stream = resources.enter_context(tempfile.TemporaryFile(mode='w+', encoding='utf-8'))
            stream.write(prompt)
            stream.seek(0)
            cmd, stdin, env = codex_cli.command(), stream, codex_cli.environment()
        elif chosen == 'grok':
            try:
                cmd, cwd, env = resources.enter_context(grok_cli.invocation(
                    prompt, model=os.getenv('PIPELINE_AI_MODEL', ''), web=web))
            except OSError:
                raise AIError('Cannot prepare an isolated Grok invocation; check your local login and configuration.') from None
            stdin = subprocess.DEVNULL
        else:
            cmd, stdin, env, cwd = command_for(chosen, prompt, web), subprocess.DEVNULL, None, None
        try:
            proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, start_new_session=True, cwd=cwd, env=env)
        except OSError as exc:
            raise AIError("%s could not be started: %s" % (chosen, exc)) from exc
        stdout, stderr = _wait_for_answer(proc, chosen, timeout_s, cancel_event)
    out = _ANSI.sub("", stdout or "").strip()
    if proc.returncode != 0 or not out:
        if chosen == 'codex':
            # CLI diagnostics can echo the prompt. Never log or propagate them.
            raise AIError('Codex returned no usable answer; check codex login status and usage.')
        from .llm import note_out_of_quota

        if chosen == 'grok':
            from .llm import _OUT_OF_QUOTA

            # Diagnostics may echo the request. Record only the quota condition, never its text.
            if _OUT_OF_QUOTA.search((stderr or '') + '\n' + out):
                note_out_of_quota('Grok usage limit reached')
                raise QuotaError('Grok usage limit reached')
            raise AIError('Grok returned no usable answer; check your sign-in and usage.')
        tail = (stderr or out or "no output")[-400:]
        if note_out_of_quota(stderr or out or ""):
            raise QuotaError("%s is out of quota: %s" % (chosen, tail))
        raise AIError("%s exited %d: %s" % (chosen, proc.returncode, tail))
    return out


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
        os.killpg(proc.pid, signal.SIGKILL)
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
