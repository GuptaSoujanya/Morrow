"""Set the chosen local AI provider without replacing credentials or saved inputs.

claude, kiro and codex are CLIs on PATH; codex is text-only. openai is any OpenAI-compatible model server (Ollama,
LM Studio, OpenAI, Groq, OpenRouter, ...); on a terminal its LLM_BASE_URL, LLM_MODEL and
LLM_API_KEY are asked for, and blank answers keep settings that apply to that provider.
"""
import getpass
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from common.shared_files import atomic_write_text, locked_file
from common import os_compat
from common.connections import chrome_binary

API_KEYS = ('LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY')


def configure(root, provider, api=None):
    """Write the provider to .env; api maps any of API_KEYS to a new value."""
    if provider not in ('claude', 'kiro', 'codex', 'openai'):
        raise ValueError('Choose claude, kiro, codex or openai.')
    backend = provider if provider == 'openai' else provider + '-cli'
    api = {key: value for key, value in (api or {}).items() if key in API_KEYS and value}
    target = Path(root) / '.env'
    if target.is_symlink():
        raise ValueError('The settings file must be a regular file, not a symbolic link.')
    with locked_file(target):
        from dotenv import dotenv_values
        current = dotenv_values(target) if target.exists() else {}
        previous = current.get('LLM_BACKEND')
        replaced = {'LLM_BACKEND', *api}
        if provider != 'codex':
            replaced.add('PIPELINE_AI_CLI')
        if previous != backend and (provider == 'codex' or previous in ('codex-cli', 'openai')):
            # A model override belongs to the previous backend, unless explicitly replaced below.
            replaced.add('LLM_MODEL')
        original = target.read_text() if target.exists() else '# Local Morrow settings; do not commit.\nDRY_RUN=true\nANSWER_MODE=auto\n'
        key_pattern = '|'.join(sorted(replaced))
        lines = [line for line in original.splitlines()
                 if not re.match(r"^\s*(?:export\s+)?('?)(?:" + key_pattern + r")\1\s*=", line)]
        if provider != 'codex':
            binary = chrome_binary()
            if binary and not current.get('CHROME_BINARY'):
                lines.append("CHROME_BINARY='" + binary.replace("'", "\\'") + "'")
            driver = shutil.which('chromedriver')
            if driver and not current.get('CHROMEDRIVER'):
                lines.append("CHROMEDRIVER='" + driver.replace("'", "\\'") + "'")
        lines.append('LLM_BACKEND=' + backend)
        if provider in ('claude', 'kiro'):
            lines.append('PIPELINE_AI_CLI=' + provider)
        # Single-quoted dotenv values do not expand $VARIABLE or run shell text.
        lines.extend(key + "='" + value.replace('\\', '\\\\').replace("'", "\\'") + "'" for key, value in api.items())
        atomic_write_text(target, '\n'.join(lines) + '\n')
        os_compat.chmod(target, 0o600)


def ask_api(root):
    """LLM_BASE_URL, LLM_MODEL and LLM_API_KEY from the terminal."""
    from dotenv import dotenv_values
    env = Path(root) / '.env'
    current = dotenv_values(env) if env.exists() else {}
    print('Your model server: Ollama http://localhost:11434/v1, LM Studio http://localhost:1234/v1, '
          'Groq https://api.groq.com/openai/v1, OpenRouter https://openrouter.ai/api/v1; empty for OpenAI.')
    answers = {}
    for key, question in (('LLM_BASE_URL', 'Server address'), ('LLM_MODEL', 'Model name, e.g. gemma4:12b-it-qat')):
        saved = current.get(key) if key != 'LLM_MODEL' or current.get('LLM_BACKEND') != 'codex-cli' else None
        shown = ' [%s]' % saved if saved else ''
        answers[key] = input('%s%s: ' % (question, shown)).strip()
    answers['LLM_API_KEY'] = getpass.getpass('API key (blank for Ollama or LM Studio, or to keep it): ').strip()
    return answers


if __name__ == '__main__':
    chosen = sys.argv[1]
    configure(ROOT, chosen, ask_api(ROOT) if chosen == 'openai' and sys.stdin.isatty() else None)
