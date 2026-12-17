from pathlib import Path
import sys

import pytest

from common import ai_cli
from pipeline import learning, run


def test_default_research_publishes_only_final_message_with_native_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / 'codex'
    binary.write_text(f'''#!{sys.executable}
import os, sys
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.read()
assert args[0] == 'exec' and args[-1] == '-'
assert args[args.index('--sandbox') + 1] == 'read-only'
assert '--dangerously-bypass-approvals-and-sandbox' not in args
assert '--ignore-user-config' in args and 'mcp_servers={{}}' in args
assert 'web_search="live"' in args and 'web_search="disabled"' not in args
assert '--disable' in args and 'shell_tool' in args and 'unified_exec' in args
assert 'Built a Python service' in prompt and 'Private Candidate' not in str(args)
assert not Path('resume.txt').exists() and 'NAUKRI_PASSWORD' not in os.environ
Path(args[args.index('--output-last-message') + 1]).write_text('# Languages\\n\\n## Interview questions\\n')
print('stdout transcript')
print('private diagnostics', file=sys.stderr)
''', encoding='utf-8')
    binary.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('PIPELINE_AI_CLI', 'both')
    monkeypatch.setenv('NAUKRI_PASSWORD', 'synthetic')
    monkeypatch.setattr(ai_cli, 'shutdown_event', None)
    resume = tmp_path / 'resume.txt'
    resume.write_text('Private Candidate\nBuilt a Python service.', encoding='utf-8')
    root = tmp_path / 'notes'

    ask = learning.researchers(run.parse_args([]).cli)['codex']
    [note] = learning.fill_resume_learning(ask, root=root, resume_path=resume)

    assert note.read_text(encoding='utf-8') == '# Languages\n\n## Interview questions\n'
