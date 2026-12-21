"""Set the chosen local AI provider without replacing credentials or saved inputs.

claude, kiro and codex are CLIs on PATH; codex is text-only. openai is any OpenAI-compatible model server (Ollama,
LM Studio, OpenAI, Groq, OpenRouter, ...); on a terminal its LLM_BASE_URL, LLM_MODEL and
LLM_API_KEY are asked for, and blank answers keep settings that apply to that provider.
"""
import argparse
import getpass
import os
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
GO_KEYS = ('OPENCODE_GO_API_KEY', 'OPENCODE_GO_MODEL')
PROVIDERS = ('claude', 'kiro', 'codex', 'openai', 'opencode-go')


def configure(root, provider, api=None):
    """Write the provider to .env, retaining blank inputs for that provider."""
    from common.onboard import GO_BACKEND, discard_model_on_go_switch, quote_go_value
    if provider not in PROVIDERS:
        raise ValueError('Choose a provider: ' + ', '.join(PROVIDERS))
    backend = provider if provider in ('openai', GO_BACKEND) else provider + '-cli'
    keys = GO_KEYS if provider == GO_BACKEND else API_KEYS
    api = {key: value for key, value in (api or {}).items() if key in keys and value}
    text_only = provider in ('codex', GO_BACKEND)
    target = Path(root) / '.env'
    if target.is_symlink():
        raise ValueError('The settings file must be a regular file, not a symbolic link.')
    with locked_file(target):
        from dotenv import dotenv_values
        current = dotenv_values(target) if target.exists() else {}
        previous = current.get('LLM_BACKEND')
        initial = '# Local Morrow settings; do not commit.\nDRY_RUN=true\nANSWER_MODE=auto\n'
        if provider == GO_BACKEND:
            from common.go_credentials import write_setup_settings
            updates = {'LLM_BACKEND': backend, **{key: quote_go_value(value) for key, value in api.items()}}
            if discard_model_on_go_switch(previous, backend):
                updates['LLM_MODEL'] = None
            original = target.read_bytes().decode('utf-8') if target.exists() else initial
            write_setup_settings(target, original, updates)
            return
        replaced = {'LLM_BACKEND', *api}
        if not text_only:
            replaced.add('PIPELINE_AI_CLI')
        if discard_model_on_go_switch(previous, backend) or (
            previous != backend and (provider == 'codex' or previous in ('codex-cli', 'openai'))
        ):
            # A model override belongs to the previous backend, unless explicitly replaced below.
            replaced.add('LLM_MODEL')
        original = target.read_text() if target.exists() else initial
        key_pattern = '|'.join(sorted(replaced))
        lines = [line for line in original.splitlines()
                 if not re.match(r"^\s*(?:export\s+)?('?)(?:" + key_pattern + r")\1\s*=", line)]
        if not text_only:
            binary = chrome_binary()
            if binary and not current.get('CHROME_BINARY'):
                lines.append("CHROME_BINARY='" + binary.replace("'", "\\'") + "'")
            driver = shutil.which('chromedriver')
            if driver and not current.get('CHROMEDRIVER'):
                lines.append("CHROMEDRIVER='" + driver.replace("'", "\\'") + "'")
        lines.append('LLM_BACKEND=' + backend)
        if provider in ('claude', 'kiro'):
            lines.append('PIPELINE_AI_CLI=' + provider)
        for key, value in api.items():
            quoted = "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"
            lines.append(key + '=' + quoted)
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


def go_key_configured(root: Path) -> bool:
    key = 'OPENCODE_GO_API_KEY'
    if key in os.environ or not (root / '.env').is_file():
        return bool(os.environ.get(key, '').strip())
    from dotenv import dotenv_values
    return bool((dotenv_values(root / '.env').get(key) or '').strip())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('provider', choices=PROVIDERS)
    parser.add_argument('--no-prompt', action='store_true')
    parser.add_argument('--check', action='store_true', help='Only check Go key presence, never contact the provider')
    args = parser.parse_args()
    prompt = sys.stdin.isatty() and not args.no_prompt
    api = None
    if args.check and args.provider != 'opencode-go':
        parser.error('--check is only available for opencode-go')
    if args.provider == 'opencode-go':
        try:
            configured = go_key_configured(ROOT)
        except ImportError:
            sys.exit('Cannot inspect .env before python-dotenv is installed. Set OPENCODE_GO_API_KEY in the environment or retry after setup.')
        if args.check:
            if not configured:
                sys.exit('Missing: OPENCODE_GO_API_KEY. At https://opencode.ai/console select the subscribed '
                         'workspace, then open Account > Personal API keys.')
            print('Configured: OpenCode Go key present (not verified; no API request).')
            sys.exit(0)
        from common.onboard import Prompter, go_inputs
        api = go_inputs(Prompter(yes=not prompt), configured)
    elif args.provider == 'openai' and prompt:
        api = ask_api(ROOT)
    configure(ROOT, args.provider, api)
