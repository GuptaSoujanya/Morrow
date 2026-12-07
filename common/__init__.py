"""Code every bot shares: settings, browser, LLM, ledger, answers, resume, daily report."""

from . import os_compat

# The dashboard asks a Windows run to stop with Ctrl+Break (os_compat.killpg); let it
# raise KeyboardInterrupt there, as SIGINT does on macOS and Linux.
os_compat.interrupt_on_break()
