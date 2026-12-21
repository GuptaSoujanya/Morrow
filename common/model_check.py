"""Check that the model in .env answers the way Morrow needs.

    python3 -m common.model_check        (venv\\Scripts\\python -m common.model_check on Windows)

For LLM_BACKEND=openai (see FREE_MODEL.md) it sends two made-up requests, never personal
data: a short one, then one as long as a job-ranking call at LLM_RANK_BATCH_SIZE. The long
one fails when the model's context window is shorter than that (Ollama's default on most
laptops) or a free tier takes fewer tokens per request; otherwise ranking would quietly work
from half a prompt. Other backends get the short request only.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import logging
import math
import os
import random
import time
from typing import Callable
from urllib.parse import urlsplit

from . import llm
from .models import JobPosting, LLMBackend, Profile, Settings

_FILLER = ("The team builds reliable data services in Python and SQL, reviews every change "
           "and ships small improvements each week for customers across India. ")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_SHORT_JSON = '{"ok": true}'
_SHORT_PROMPT = 'Reply with this JSON object and nothing else: ' + _SHORT_JSON


def _text(chars: int) -> str:
    return (_FILLER * (chars // len(_FILLER) + 1))[:chars]


def ranking_request_chars(settings: Settings) -> int:
    """The length of one job-ranking request at LLM_RANK_BATCH_SIZE, built by the ranking code itself."""
    sizes = []

    class Recorder(llm.LLMClient):
        def __init__(self) -> None:
            self.settings = replace(settings, llm_rank_workers=1)

        def available(self) -> bool:
            return True

        def complete_json(self, prompt, schema_hint):
            sizes.append(len(prompt) + len(schema_hint))
            return None

    # As long as a real profile and real postings get: the resume and each description are cut there.
    profile = Profile(full_name="Model Check", titles=["Backend Engineer", "Data Engineer", "ML Engineer"],
                      skills=["Skill %d" % number for number in range(40)], total_experience_years=5,
                      preferred_locations=["Bengaluru", "Pune"], resume_text=_text(2500))
    jobs = [JobPosting(job_id="job-%d" % number, url="https://jobs.example/%d" % number,
                       title="Senior Backend Engineer", company="Example Labs", location="Bengaluru",
                       experience="3-6 Yrs", salary="Not disclosed", description=_text(900),
                       tags=["Python", "SQL", "AWS", "Kafka", "Docker"])
            for number in range(max(1, settings.llm_rank_batch_size))]
    llm.score_jobs(Recorder(), profile, jobs)
    return max(sizes)


def _advice(error: llm.LLMRequestError, settings: Settings) -> str:
    text = str(error).lower()
    if "cannot reach" in text:
        return ("Start the model server (open the Ollama app, or run `ollama serve`), and check that "
                "LLM_BASE_URL ends in /v1.")
    if error.status in (401, 403):
        return "Check LLM_API_KEY: copy the key again from the provider's website."
    if error.status == 404:
        return ("Check that LLM_MODEL is spelled the way the server lists it (`ollama list` for Ollama) "
                "and that LLM_BASE_URL ends in /v1.")
    if error.status == 413:
        return ("The request is larger than this provider's free plan takes. Set LLM_RANK_BATCH_SIZE=5 "
                "and check again.")
    if error.quota:
        return "The provider's free limit is used up for now; it resets after a minute or a day."
    if "no answer within" in text:
        return ("The model took longer than LLM_TIMEOUT_S=%d seconds. Set LLM_TIMEOUT_S=300 for a model "
                "on a laptop." % settings.llm_timeout_s)
    if error.status == 400 and ("context" in text or "too long" in text or "length" in text):
        return _SHORT_CONTEXT
    return "See 'When something goes wrong' in FREE_MODEL.md."


_SHORT_CONTEXT = ("The model's context window is shorter than one ranking call. On Ollama set the context "
                  "length to 32K or more (FREE_MODEL.md, step 2); elsewhere set a smaller LLM_RANK_BATCH_SIZE.")


def _check_cli(settings: Settings, say: Callable[[str], None]) -> bool:
    client = llm.build_client(settings)
    if not client.available():
        say("LLM_BACKEND=%s is not ready: its command is not on PATH, or its API key is missing."
            % settings.llm_backend)
        return False
    started = time.monotonic()
    reply = client.complete_json(_SHORT_PROMPT, _SHORT_JSON)
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        say("LLM_BACKEND=%s did not answer. Check its sign-in and usage." % settings.llm_backend
            + (" It is also given LLM_MODEL=%s: leave LLM_MODEL empty unless it names one of this backend's "
               "models." % settings.llm_model if settings.llm_model else ""))
        return False
    say("LLM_BACKEND=%s answered in %.1f s." % (settings.llm_backend, time.monotonic() - started))
    return True


def _check_go(settings: Settings, say: Callable[[str], None]) -> bool:
    if os.getenv("MORROW_DAILY_CODEX") == "1":
        say("OpenCode Go is not used in Daily Flow; run this check outside Daily Flow.")
        return False
    if not settings.opencode_go_api_key.strip():
        say("OpenCode Go needs OPENCODE_GO_API_KEY; set it to your OpenCode Go subscription key.")
        return False

    from .opencode_go import OpenCodeGoClient

    model_advice = "Set OPENCODE_GO_MODEL to a supported Go model or leave it empty to use the default."
    client = OpenCodeGoClient(settings)
    started = time.monotonic()
    try:
        reply = llm._extract_json(client.complete_text(_SHORT_PROMPT))
    except llm.LLMRequestError as error:
        if error.status in (401, 403):
            advice = "Check OPENCODE_GO_API_KEY and confirm your OpenCode Go subscription is active."
        elif error.quota:
            advice = "Check your OpenCode Go usage limits and retry when they reset."
        else:
            advice = f"Check the OpenCode Go service and try again. {model_advice}"
        say(f"OpenCode Go check failed: {error}\n{advice}")
        return False
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        say(f"OpenCode Go did not return the requested JSON. {model_advice}")
        return False
    say("OpenCode Go answered in %.1f s." % (time.monotonic() - started))
    return True


def check(settings: Settings, say: Callable[[str], None] = print) -> bool:
    """True when the model answered; say() gets each step and, on a failure, what to change."""
    if settings.llm_backend == LLMBackend.NONE:
        say("LLM_BACKEND=none: Morrow uses no model, so there is nothing to check.")
        return True
    if settings.llm_backend == LLMBackend.OPENCODE_GO:
        return _check_go(settings, say)
    if settings.llm_backend != LLMBackend.OPENAI:
        return _check_cli(settings, say)
    if not settings.llm_model:
        say("LLM_MODEL is empty. Set it to the model's name, for example gemma4:12b-it-qat "
            "(FREE_MODEL.md, step 4).")
        return False
    client = llm.OpenAICompatibleClient(settings)
    base_url = settings.llm_base_url or client.DEFAULT_BASE_URL
    say("Checking %s at %s" % (settings.llm_model, base_url))

    say("1/2 A short request (the first one also loads the model) ...")
    started = time.monotonic()
    try:
        reply = llm._extract_json(client.complete_text(_SHORT_PROMPT))
    except llm.LLMRequestError as error:
        say("    Failed: %s\n    %s" % (error, _advice(error, settings)))
        return False
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        say("    The model answered, but not with the JSON Morrow asks for. Try a larger model (FREE_MODEL.md, step 3).")
        return False
    say("    OK in %.1f s" % (time.monotonic() - started))

    batch = max(1, settings.llm_rank_batch_size)
    chars = ranking_request_chars(settings)
    code = "MORROW-%06d" % random.randrange(10 ** 6)
    question = ("Remember this check code: %s\n\nEverything between the two lines of dashes is filler; "
                "ignore it.\n-----\n%s\n-----\nWhat was the check code at the very start of this message? "
                'Reply with this JSON object and nothing else: {"code": "<the code>"}')
    prompt = question % (code, _text(max(0, chars - len(question % (code, "")))))
    say("2/2 A request as long as one ranking call (%d jobs, about %s tokens); on a laptop this can take "
        "a few minutes ..." % (batch, format(chars // 4, ",")))
    started = time.monotonic()
    try:
        reply = llm._extract_json(client.complete_text(prompt))
    except llm.LLMRequestError as error:
        say("    Failed: %s\n    %s" % (error, _advice(error, settings)))
        return False
    seconds = time.monotonic() - started
    if not isinstance(reply, dict) or str(reply.get("code", "")).strip() != code:
        # A server with a short window drops the start of the prompt, where the code is.
        say("    The model did not see the start of the request. %s" % _SHORT_CONTEXT)
        return False
    say("    OK in %.0f s" % seconds)

    calls = math.ceil(settings.llm_rank_top_n / batch)
    say("Ranking LLM_RANK_TOP_N=%d jobs takes about %d minute(s) per board at this speed."
        % (settings.llm_rank_top_n, max(1, round(calls * seconds / 60))))
    if urlsplit(base_url).hostname in _LOCAL_HOSTS and settings.llm_rank_workers > 1:
        say("Tip: LLM_RANK_WORKERS is %d. Requests running side by side share this computer's chip and each "
            "takes longer; set LLM_RANK_WORKERS=1 so none runs past LLM_TIMEOUT_S." % settings.llm_rank_workers)
    say("Ready. Next: a practice run (FREE_MODEL.md, step 6).")
    return True


def main(argv=None) -> int:
    from .config import load_settings

    parser = argparse.ArgumentParser(prog="python3 -m common.model_check",
                                     description="Check that the model in .env answers the way Morrow needs.")
    parser.add_argument("--env", default=None, help="path to the .env file")
    args = parser.parse_args(argv)
    # Each step says what went wrong; the client's own warnings would only repeat it.
    logging.basicConfig(level=logging.ERROR)
    return 0 if check(load_settings(args.env)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
