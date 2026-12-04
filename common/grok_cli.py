"""Isolated Grok Build headless calls. Never run against a user's config or leader.

The 1.0.100 user guide (Authentication, Headless Mode, Config Reference)
documents auth.json separately from per-model API keys and executable hooks.
Copy only that opaque login into a private home; never parse or log it. A
refresh in the temporary copy is not written back to the user's login.
"""

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional


# Exact Mach-O verified with codesign --verify --strict against Apple's
# Developer ID chain, team 5Y6N3AJ54S (X.AI Corporation), id xai-grok-pager.
# That signed artifact reports grok 1.0.100 (a43f92cc35ed). Do not learn pins
# from the user's installation or probe an unknown candidate with --version.
_RELEASE = (192271936, 'e35c309dcda56476eb8866ed1e675e17b0d461a14d917734384ee368683ca68b')
_UNAVAILABLE = 'Requires the verified xAI Grok Build 1.0.100 release for macOS arm64; see GUIDE.md.'


def _verified_executable(snapshot: Optional[Path] = None) -> Optional[str]:
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        return None
    try:
        state = Path.home().resolve() / '.grok'
        link = state / 'bin/grok'
        binary = link.resolve(strict=True)
        if binary not in (link, state / 'downloads/grok-macos-aarch64') or not os.access(binary, os.X_OK):
            return None
        info = binary.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != _RELEASE[0]:
            return None
        if snapshot is not None:
            # Hash and launch the same private bytes, not a mutable install link.
            shutil.copyfile(binary, snapshot)
            binary = snapshot
        with binary.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != _RELEASE[1]:
                return None
        if snapshot is not None:
            snapshot.chmod(0o500)
        return str(binary)
    except (OSError, RuntimeError):  # Missing, unreadable or cyclic install link.
        return None


def executable() -> Optional[str]:
    """Check availability without executing Grok or accessing account state."""
    return _verified_executable()


def _check_policy() -> None:
    # An alternate HOME does not isolate system-enforced hooks or model keys.
    # Refuse managed hosts rather than trying to override their policies.
    paths = [Path("/etc/grok"), Path("/etc/claude-code/managed-settings.json")]
    if sys.platform == "darwin":
        import pwd

        managed = Path("/Library/Managed Preferences")
        paths += [Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
                  managed / "ai.x.grok.plist", managed / pwd.getpwuid(os.getuid()).pw_name / "ai.x.grok.plist"]
    elif not sys.platform.startswith("linux"):
        raise PermissionError("Unsupported Grok Build sandbox platform")
    for path in paths:
        if path.exists():
            raise PermissionError("Cannot isolate Grok Build from managed configuration")


@contextmanager
def invocation(prompt: str, *, model: str = '', web: bool = False) -> Iterator[tuple[list[str], str, dict[str, str]]]:
    """Yield Popen's argv, cwd and replacement env. Reap the process before exit."""
    _check_policy()
    # Do not accept TMPDIR pointing into a checkout with .envrc or hooks.
    with tempfile.TemporaryDirectory(prefix="morrow-grok-", dir="/tmp") as root:
        binary = _verified_executable(Path(root) / 'grok')
        if not binary:
            raise FileNotFoundError(_UNAVAILABLE)
        home = Path(root) / "home"
        state = home / ".grok"
        cwd = Path(root) / "work"
        state.mkdir(parents=True, mode=0o700)
        cwd.mkdir()
        auth = Path.home() / ".grok/auth.json"
        if auth.is_symlink() or not auth.is_file():
            raise PermissionError("Grok Build requires a local subscription login")
        login = state / "auth.json"
        login.touch(mode=0o600)
        shutil.copyfile(auth, login)
        with tempfile.NamedTemporaryFile(dir=state, mode="w", encoding="utf-8", delete=False) as request:
            request.write(prompt)
        env = {"HOME": str(home), "GROK_HOME": str(state), "TMPDIR": root, "PATH": "/usr/bin:/bin",
               "GROK_DISABLE_API_KEY_AUTH": "1", "GROK_MANAGED_CONFIG": "0", "GROK_MANAGED_MCPS_ENABLED": "0",
               "GROK_WORKFLOWS": "0", "DISABLE_TELEMETRY": "1", "GROK_TELEMETRY_TRACE_UPLOAD": "0"}
        # Empty/unknown --tools may leave the defaults enabled. Select known
        # tools, then subtract them for text. Denylist wins over allowlist.
        tools = "web_search,web_fetch"
        denied = "search_tool,use_tool,CallMcpTool,GetMcpTools,FetchMcpResource,ListMcpResources"
        cmd = [binary, "--prompt-file", request.name, "--verbatim", "--output-format", "plain",
               "--tools", tools, "--disallowed-tools", denied if web else denied + "," + tools,
               "--deny", "MCPTool", "--permission-mode", "dontAsk", "--sandbox", "minimal",
               "--no-auto-update", "--no-memory", "--no-plan", "--no-subagents"]
        if not web:
            cmd.append("--disable-web-search")
        if model:
            cmd.append("--model=" + model)
        yield cmd, str(cwd), env


def _setup(action: list[str]) -> int:
    if action == ['--check']:
        if executable():
            return 0
    elif action == ['--login']:
        with tempfile.TemporaryDirectory(prefix='morrow-grok-', dir='/tmp') as root:
            binary = _verified_executable(Path(root) / 'grok')
            if binary:
                # Interactive sign-in intentionally uses the user's real home.
                return subprocess.call([binary, '--no-auto-update', 'login'], cwd=root)
    else:
        return 2
    print(_UNAVAILABLE, file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(_setup(sys.argv[1:]))
