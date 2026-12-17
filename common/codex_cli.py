"""Sandboxed Codex jobs. Callers supply the prompt on stdin in a private cwd."""
import os

RESEARCH_ANSWER = 'answer.txt'


def command(model: str = '', *, web: bool = False) -> list[str]:
    cmd = ['codex', 'exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check',
           '--sandbox', 'read-only', '-c', 'mcp_servers={}', '-c',
           'web_search="live"' if web else 'web_search="disabled"']
    if web:
        cmd.extend(['--output-last-message', RESEARCH_ANSWER])
    for feature in ('shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks', 'multi_agent',
                    'browser_use', 'computer_use', 'view_image'):
        cmd.extend(['--disable', feature])
    if model:
        cmd.extend(['--model', model])
    return [*cmd, '-']


def environment() -> dict[str, str]:
    # The second line is Windows: without SYSTEMROOT a process has no network, codex keeps its
    # login under USERPROFILE, and its npm .cmd script needs COMSPEC and PATHEXT to find node.
    return {key: os.environ[key] for key in ('PATH', 'HOME', 'CODEX_HOME', 'TMPDIR', 'LANG', 'LC_ALL',
                                             'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY', 'SSL_CERT_FILE',
                                             'SYSTEMROOT', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP',
                                             'COMSPEC', 'PATHEXT')
            if key in os.environ}
