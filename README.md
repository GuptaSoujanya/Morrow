# Morrow

Morrow runs your job search and interview prep on your computer. Match jobs to your resume, apply across job boards and company sites, and see which applications still need an answer from you.

**[Quick start](#quick-start)** · [AI providers](#ai-providers) · [Full guide](GUIDE.md)

[![Launchpad shows applications sent by channel, jobs above the match threshold, and screening questions waiting for an answer.](.github/assets/launchpad.jpg)](.github/assets/launchpad.jpg)

<p>
  <a href=".github/assets/insights-charts.jpg"><img src=".github/assets/insights-charts.jpg" width="405" alt="Insights: daily confirmed submissions by channel, the job funnel, and outcomes for each attempt."></a>
  <a href=".github/assets/learning.jpg"><img src=".github/assets/learning.jpg" width="405" alt="Learning: the next lesson on hash sets and frequency maps, its practice questions, and today's progress."></a>
</p>

*Launchpad, Insights and Learning, shown with fictional candidate data. Select a screenshot to enlarge it.*

- **Apply** — Rank openings on Naukri, Hirist, Instahyre, Cutshort and Wellfound. Tailor a LaTeX resume by bringing relevant skills and experience forward.
- **Review** — See confirmed submissions separately from skipped or uncertain attempts. Fill in missing facts in the Action inbox so later runs can reuse your answers.
- **Study** — Pick up the next lesson in the 90-day interview course, or practice a data structures and algorithms problem with a worked example.

## Quick start

On **macOS or Linux**, clone Morrow and run the installer. It fetches the public dashboard for you:

```bash
git clone https://github.com/GuptaSoujanya/Morrow.git
cd Morrow
bash setup.sh
```

Setup opens `http://127.0.0.1:8100/#/onboarding`. Upload your resume, check the details Morrow extracts, then connect a job board. The local beta needs no Morrow account. Your chosen AI provider can receive resume text and job details, including during a dry run.

**Try a preview first:** `venv/bin/python -m naukri_bot --dry-run` ranks jobs without submitting. Use live automation only where the site permits it; [platform restrictions](GUIDE.md#known-limits) apply.

### On Windows

<details>
<summary>Manual setup for Windows 10/11 (PowerShell)</summary>

Install Python 3.12, Node.js 22.19+, Git, Chrome, Poppler (`pdftotext` on `PATH`) and Claude Code. There is no native Windows installer. From PowerShell:

```powershell
git clone https://github.com/GuptaSoujanya/Morrow.git
cd Morrow
git submodule update --init -- froned-dashbord
py -3.12 -m venv venv
venv\Scripts\python -m pip install --require-hashes -r requirements.lock
npm --prefix froned-dashbord ci
claude auth login
venv\Scripts\python scripts\setup_defaults.py claude
setx PYTHONUTF8 1
scripts\morrow.cmd install
scripts\morrow.cmd start
```

Open the onboarding address above. Use `venv\Scripts\python` for the dry run. Native Windows has not been verified end to end; see [known limits](GUIDE.md#known-limits), including the disabled DSA code runner.

</details>

## AI providers

**Daily Flow** (`python3 -m pipeline`) uses Codex CLI for research and text tasks such as ranking jobs and drafting screening answers. Research uses Codex's built-in web search in a read-only session. Make sure `codex` is on `PATH` and run `codex login` as the user and in the environment that runs the flow. Containers don't inherit your host's Codex login.

`--cli codex` is the default. Older Daily Flow commands with `--cli both`, `--cli claude` or `--cli kiro` still work, but all select Codex. Daily Flow doesn't fall back to Claude. Browser takeover and code autofix are separate from these research and text tasks and are still being migrated.

| Provider | Standalone commands (outside Daily Flow) |
| --- | --- |
| <img src=".github/assets/claude.svg" width="20" alt=""> **Claude Code** | Default for text and web research. Required for the browser agent that finishes stuck forms and reviews profiles. |
| <img src=".github/assets/kiro.svg" width="20" alt=""> **Kiro CLI** | Text, study notes and web research. No browser-agent support. |
| <img src=".github/assets/codex.svg" width="20" alt=""> **Codex CLI** | Read resumes, rank jobs and draft screening answers. |
| **[OpenCode Go subscription](GUIDE.md#opencode-go-subscription)** | Use a personal API key from your Go workspace to tailor resumes and rank jobs. Hosted text only; no CLI login, web research or browser agent. |
| <img src=".github/assets/endpoint.svg" width="20" alt=""> **OpenAI-compatible endpoints** | Rank jobs, draft answers and tailor resumes with Ollama, LM Studio or a host such as Groq. No browser agent or web research. |

*The server icon denotes API compatibility, not a particular provider.*

[Provider settings and Anthropic API support](GUIDE.md#llm-backend) · [Local and hosted model setup](FREE_MODEL.md)

## Documentation

[Command reference](GUIDE.md#command-reference) · [Settings](.env.example) · [Troubleshooting](GUIDE.md#troubleshooting) · [Dashboard](https://github.com/GuptaSoujanya/Morrow-frontend) · [Account API](https://github.com/GuptaSoujanya/Morrow-api) · [Submodule maintenance](.github/SUBMODULES.md)

[Star or watch on GitHub](https://github.com/GuptaSoujanya/Morrow) · [Releases](https://github.com/GuptaSoujanya/Morrow/releases) · [Forks](https://github.com/GuptaSoujanya/Morrow/forks) · [Contributing](CONTRIBUTING.md)

Built by Soujanya Gupta at [SoujanyaLab](https://www.soujanyalab.in/) · [MIT license](LICENSE)
