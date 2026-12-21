"""Keep the Go credential out of editable dotenv responses and backups."""

from collections.abc import Iterator, Mapping
from io import StringIO
from pathlib import Path
from typing import Final

from dotenv.parser import Binding, parse_stream

from . import os_compat
from .shared_files import atomic_write_text

KEY: Final = 'OPENCODE_GO_API_KEY'
MASK: Final = '[saved Go key]'


def _bindings(text: str) -> Iterator[Binding]:
    for binding in parse_stream(StringIO(text)):
        if binding.error and KEY in binding.original.string:
            raise ValueError('Correct the OpenCode Go key assignment in the local settings file.')
        yield binding


def masked(text: str) -> str:
    """Redact every Go key assignment while leaving other settings intact."""
    return ''.join(_line(b, MASK if b.value else '') if b.key == KEY else b.original.string
                   for b in _bindings(text))


def write_setup_settings(path: Path, original: str, updates: Mapping[str, str | None]) -> None:
    """Apply Go setup's serialized values under the caller's lock; None removes a setting."""
    pending = dict(updates)
    parts = []
    for binding in _bindings(original):
        raw = binding.original.string
        key = binding.key
        if key is not None and key in updates:
            # Leading blank lines belong to the layout, not to the assignment.
            prefix = raw[:len(raw) - len(raw.lstrip())]
            value = pending.pop(key, None)
            ending = raw[len(raw.rstrip('\r\n')):]
            raw = prefix if value is None else f'{prefix}{key}={value}{ending}'
        parts.append(raw)
    text = ''.join(parts)
    if text and not text.endswith(('\n', '\r')):
        text += '\n'
    text += ''.join(f'{key}={value}\n' for key, value in pending.items() if value is not None)
    if path.exists():
        os_compat.chmod(path, 0o600)
    atomic_write_text(path, text, newline='')


def _line(binding: Binding, value: str) -> str:
    raw = binding.original.string
    return raw[:len(raw) - len(raw.lstrip())] + KEY + '=' + value + ('\n' if raw.endswith('\n') else '')


def restore(text: str, original: str) -> str:
    """Replace mask placeholders with the matching saved assignments."""
    saved = [b for b in _bindings(original) if b.key == KEY]
    result = []
    index = 0
    for b in _bindings(text):
        raw = b.original.string
        if b.key == KEY:
            if b.value == MASK:
                if index >= len(saved) or not saved[index].value:
                    raise ValueError('Reload settings before editing the saved OpenCode Go key.')
                raw = saved[index].original.string.rstrip('\r\n') + ('\n' if raw.endswith('\n') else '')
            index += 1
        result.append(raw)
    return ''.join(result)
