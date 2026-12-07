# Use Morrow without a Claude subscription

Morrow's main AI is **Claude Code**. `setup.sh` and the dashboard choose it by default, and it gives
the best results. If you have Claude Code or Kiro CLI, you don't need this page.

This guide is for people who have neither. Morrow can then use a **free model** instead: one that
runs on your own computer with Ollama, or a free hosted plan such as Groq. A free model makes more
mistakes than Claude, and a few features still need Claude Code. Read what changes, pick one option,
and follow its steps.

## What works on a free model

| Works on a free model | Still needs Claude Code or Kiro CLI |
|---|---|
| Matching and ranking jobs | Finishing an application the form filler gets stuck on (the browser agent). Those applications are left for you to finish by hand. |
| Answering screening questions, and long answers such as "Why do you want to join us?" | Building and editing board profiles through the agent |
| Tailoring your resume to each job | Daily briefings, company research and the study course's lessons, because they search the web |
| Reading your resume during onboarding | LinkedIn article notes (posts can still be written, see step 7) |
| AI practice papers on the Learning page | |

## Pick an option

| | **A. Ollama** (recommended) | **B. Groq free plan** | **C. OpenRouter free models** |
|---|---|---|---|
| Cost | Free | Free | Free |
| Your resume and salary | Never leave your computer | Sent to Groq. Not used for training; kept up to 30 days for abuse checks unless you turn on Zero Data Retention | Sent to the provider that runs the model; you can tell OpenRouter to skip providers that train on it |
| Daily limit | None. Speed depends on your computer | About 1,000 requests and 200,000 tokens | 50 requests (1,000 after a one-time $10 credit purchase) |
| You need | 8 GB of memory or more, 4 to 20 GB of disk | A Groq account | An OpenRouter account |
| Good for | Daily use | Trying Morrow, small daily runs | Trying Morrow only |

Not recommended: **Gemini's free tier.** Google's pricing page says free-tier content is used to
improve its products, and every Morrow request carries your resume, salary and notice period.

The limits above are what each provider listed in December 2026; your account's own limits page is
the final word.

## Option A: Ollama on your own computer

### Step 1. Install Ollama

- **macOS and Windows:** download it from [ollama.com/download](https://ollama.com/download) and open
  it. It then runs in the menu bar (macOS) or the system tray (Windows).
- **Linux:** `curl -fsSL https://ollama.com/install.sh | sh`

### Step 2. Give it a longer context length

On a computer with less than 24 GB of graphics memory, which includes most laptops, Ollama reads only
about 4,000 tokens of each request. One of Morrow's job-ranking requests is about 7,000. Raise the
context length to 32K:

- **macOS and Windows:** open Ollama's **Settings** and move the context length slider to 32K or more.
- **Linux:** run `sudo systemctl edit ollama.service`, add these two lines, save, and restart Ollama:

  ```ini
  [Service]
  Environment="OLLAMA_CONTEXT_LENGTH=32768"
  ```

  ```bash
  sudo systemctl daemon-reload
  sudo systemctl restart ollama
  ```

Skipping this is the most common mistake. The check in step 5 catches it.

### Step 3. Download a model

Choose by your computer's memory (RAM). Morrow also opens Chrome windows while it works, so leave
room for them.

| Memory | Model | Download |
|---|---|---|
| 8 GB | `qwen3.5:4b` | about 3 to 4 GB |
| 16 GB | `gemma4:12b-it-qat` | 7.2 GB |
| 32 GB or more | `gemma4:26b` | 16 to 19 GB |

In Terminal (macOS, Linux) or PowerShell (Windows):

```bash
ollama pull gemma4:12b-it-qat
```

All three can read screenshots, which Morrow uses on company career sites. `ollama list` shows the
exact name to use in the next step.

### Step 4. Tell Morrow to use it

Choose one way:

- **While installing (macOS, Linux):** `bash setup.sh --provider openai`. It asks three questions:
  the server address is `http://localhost:11434/v1`, the model name is the one you downloaded, and for
  the API key just press Enter (Ollama needs none). It then runs the check from step 5.
- **Windows:** after the [On Windows](README.md#on-windows) install steps, run this in the Morrow
  folder instead of the `setup_defaults.py claude` line. It asks the same three questions:

  ```powershell
  venv\Scripts\python scripts\setup_defaults.py openai
  ```

- **In the dashboard:** in onboarding, choose **Another model** as the AI assistant. Then open
  **My profile & files**, edit the settings file, and set the four lines shown under *By hand*.
- **By hand:** open `.env` in the Morrow folder in any text editor and set:

  ```
  LLM_BACKEND=openai
  LLM_BASE_URL=http://localhost:11434/v1
  LLM_MODEL=gemma4:12b-it-qat
  LLM_API_KEY=
  ```

Whichever way you chose, also add these lines to `.env`. They suit a model running on a laptop:

```
LLM_TIMEOUT_S=300
LLM_RANK_WORKERS=1
LLM_RANK_TOP_N=150
BROWSER_AGENT=false
```

- `LLM_TIMEOUT_S` is how many seconds Morrow waits for one answer. The default of 90 is too short for
  a laptop.
- `LLM_RANK_WORKERS=1` sends one ranking request at a time. Side by side they share the same chip and
  only wait in line.
- `LLM_RANK_TOP_N` is how many jobs per board the model ranks. New setups use 400, which is slow on a
  laptop; the check in step 5 tells you how long your setting takes.
- `BROWSER_AGENT=false` stops Morrow from starting the browser agent, which needs Claude Code. On a
  new setup, dashboard onboarding already writes it when Claude Code is not installed.

### Step 5. Check that it works

From the Morrow folder:

```bash
venv/bin/python -m common.model_check
```

On Windows: `venv\Scripts\python -m common.model_check`. In the dashboard: **Preferences**, then the
**Connections & maintenance** tab, then **Check AI model**; the result appears in the Activity panel.

It sends two made-up requests, never your personal details: a short one, then one as long as a
job-ranking request. A working setup looks like this:

```
Checking gemma4:12b-it-qat at http://localhost:11434/v1
1/2 A short request (the first one also loads the model) ...
    OK in 8.4 s
2/2 A request as long as one ranking call (20 jobs, about 6,696 tokens); on a laptop this can take a few minutes ...
    OK in 41 s
Ranking LLM_RANK_TOP_N=150 jobs takes about 5 minute(s) per board at this speed.
Ready. Next: a practice run (FREE_MODEL.md, step 6).
```

The times depend on your computer. If a step fails, the check says what to change; the table under
[When something goes wrong](#when-something-goes-wrong) explains each message.

### Step 6. Do a practice run first

1. **See which jobs it picks, without applying:**

   ```bash
   venv/bin/python -m naukri_bot --dry-run
   ```

   It searches, ranks and reports, and never clicks Apply. Read the ranked list it prints: do the top
   jobs fit you?

2. **See how it answers screening questions:**

   ```bash
   venv/bin/python -m naukri_bot --answer-mode propose --limit 5
   ```

   When a question needs the model, Morrow logs the answer it would give and skips that job instead of
   sending it. Jobs it can finish from your saved answers alone are still applied to, so keep
   `--limit` small.

On Windows, use `venv\Scripts\python` in both commands. In the dashboard, open **Apply on Naukri**
from Bot Crew and turn on **Dry run** for the first; for the second, turn it off and set **Answer mode**
to *propose* under **Advanced matching options** (runs started from the Bot Crew cards themselves
always apply for real). When the answers look right, keep `ANSWER_MODE=auto` in `.env`, the default.

### Step 7 (optional). LinkedIn posts

To write LinkedIn posts with your free model, add:

```
LINKEDIN_WRITER=backend
LINKEDIN_RESEARCH=none
LINKEDIN_CRITIC=none
LINKEDIN_IMAGE=card
```

## Option B: Groq free plan

1. Create an account at [console.groq.com](https://console.groq.com) and make an API key on its
   **API Keys** page.
2. Recommended: under **Settings**, then **Data Controls**, turn on **Zero Data Retention**, so Groq
   keeps nothing you send.
3. Put these in `.env`. Or answer `bash setup.sh --provider openai` with the server address, model
   and key below, then add the other lines:

   ```
   LLM_BACKEND=openai
   LLM_BASE_URL=https://api.groq.com/openai/v1
   LLM_MODEL=openai/gpt-oss-120b
   LLM_API_KEY=your-groq-key
   LLM_RANK_BATCH_SIZE=5
   LLM_RANK_WORKERS=1
   LLM_RANK_TOP_N=60
   BROWSER_AGENT=false
   ```

   Groq's free plan takes about 8,000 tokens a minute and 200,000 a day for this model. A ranking
   request with the default 20 jobs is about 6,700 tokens; with 5 jobs it is about 2,400, which leaves
   room for screening answers. This model reads text only, so on company career sites Morrow sends it
   the page's text instead of a screenshot.
4. Follow steps 5 and 6 of Option A.

## Option C: OpenRouter free models

1. Create an account at [openrouter.ai](https://openrouter.ai) and an API key.
2. In **Settings**, then **Privacy**, keep providers that may train on your data turned off for free
   models.
3. Put these in `.env`:

   ```
   LLM_BACKEND=openai
   LLM_BASE_URL=https://openrouter.ai/api/v1
   LLM_MODEL=openrouter/free
   LLM_API_KEY=your-openrouter-key
   LLM_RANK_BATCH_SIZE=10
   LLM_RANK_WORKERS=1
   LLM_RANK_TOP_N=40
   BROWSER_AGENT=false
   ```

   `openrouter/free` picks a free model for each request, so quality varies between requests. To stay
   on one, choose a model whose name ends in `:free` on [openrouter.ai/models](https://openrouter.ai/models)
   and use that name as `LLM_MODEL`.
4. Follow steps 5 and 6 of Option A.

## When something goes wrong

| The check or a run says | What to do |
|---|---|
| `cannot reach ... is the server running?` | Open the Ollama app, or run `ollama serve`. `LLM_BASE_URL` must end in `/v1`. |
| `The model did not see the start of the request` | The context length is too short: do step 2. While the model is loaded, `ollama ps` shows its context length. |
| `HTTP 404` | Spell `LLM_MODEL` exactly as `ollama list` (or the provider's model page) shows it, and check that `LLM_BASE_URL` ends in `/v1`. |
| `the server refused the key` | Copy `LLM_API_KEY` again from the provider's website. |
| `The model took longer than LLM_TIMEOUT_S` | Set `LLM_TIMEOUT_S=300`, or use the next smaller model in step 3. |
| `larger than this provider's free plan takes` or `HTTP 413` | Set `LLM_RANK_BATCH_SIZE=5` and check again. |
| `rate limit or usage limit reached` | The free limit is used up; it resets after a minute or a day. For the rest of that run Morrow stops asking this model and works from your saved answers. |
| `not with the JSON Morrow asks for` | The model is too small. Use the next larger one in step 3. |
| `this step searches the web, which needs Claude Code ...` | Expected: that feature needs Claude Code or Kiro CLI. |
| `the claude command is not on PATH` in a run's log | Set `BROWSER_AGENT=false`. |

## Going back to Claude Code

When you get Claude Code, run `bash setup.sh --provider claude` (on Windows:
`venv\Scripts\python scripts\setup_defaults.py claude`), or choose **Claude Code** in onboarding.
Morrow then clears `LLM_MODEL`, because it named your free model, and keeps `LLM_BASE_URL` and
`LLM_API_KEY` in case you switch back. Set `BROWSER_AGENT=true` so the agent can finish stuck
applications again, and remove the `LLM_TIMEOUT_S` and `LLM_RANK_*` lines you added.
