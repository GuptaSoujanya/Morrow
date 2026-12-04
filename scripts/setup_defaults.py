"""Set the chosen local AI provider without replacing credentials or saved inputs."""
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from common.shared_files import atomic_write_text, locked_file
from common.connections import chrome_binary


def configure(root, provider):
    if provider not in ('claude', 'kiro', 'grok'):
        raise ValueError('Choose claude, kiro or grok.')
    target = Path(root) / '.env'
    if target.is_symlink():
        raise ValueError('The settings file must be a regular file, not a symbolic link.')
    with locked_file(target):
        original = target.read_text() if target.exists() else '# Local Morrow settings; do not commit.\nDRY_RUN=true\nANSWER_MODE=auto\n'
        from dotenv import dotenv_values
        current = dotenv_values(target) if target.exists() else {}
        replace_keys = ['LLM_BACKEND', 'PIPELINE_AI_CLI']
        legacy_roles = {'LINKEDIN_WRITER': 'claude', 'LINKEDIN_RESEARCH': 'claude',
                        'LINKEDIN_CRITIC': 'kiro', 'LINKEDIN_IMAGE': 'claude'}
        if provider == 'grok' and all(current.get(k) == v for k, v in legacy_roles.items()):
            replace_keys.extend(legacy_roles)
        assigned = re.compile(r'^\s*(?:export\s+)?(?:' + '|'.join(replace_keys) + r')\s*=')
        lines = [line for line in original.splitlines() if not assigned.match(line)]
        binary = chrome_binary()
        if binary and not current.get('CHROME_BINARY'):
            lines.append("CHROME_BINARY='" + binary.replace("'", "\\'") + "'")
        driver = shutil.which('chromedriver')
        if driver and not current.get('CHROMEDRIVER'):
            lines.append("CHROMEDRIVER='" + driver.replace("'", "\\'") + "'")
        lines.extend(['LLM_BACKEND=' + provider + '-cli', 'PIPELINE_AI_CLI=' + provider])
        atomic_write_text(target, '\n'.join(lines) + '\n')
        target.chmod(0o600)


if __name__ == '__main__':
    configure(ROOT, sys.argv[1])
