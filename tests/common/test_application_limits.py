import importlib
import os
from pathlib import Path
from typing import Optional

import dotenv
import pytest


@pytest.fixture(scope="module", autouse=True)
def _isolate_workspace_imports() -> None:
    # common.paths loads the checkout's .env on first import. Prime that
    # import without dotenv, then let load_settings read the test file normally.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
        importlib.import_module("common.paths")


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(os, "environ", {
        "MORROW_USER_DIR": str(tmp_path / "user"),
        "MORROW_DATABASE_DIR": str(tmp_path / "database"),
    })
    return tmp_path / "limits.env"


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ("", (50, 10, 5)),
        ("TARGET_APPLICATIONS=\nPLATFORM_LIMIT='  '\nEXTERNAL_APPLY_LIMIT=", (50, 10, 5)),
        ("TARGET_APPLICATIONS='  ALL '\nPLATFORM_LIMIT=aLl\nEXTERNAL_APPLY_LIMIT=all", (None, None, None)),
        ("TARGET_APPLICATIONS=0\nPLATFORM_LIMIT=0\nEXTERNAL_APPLY_LIMIT=0", (0, 0, 0)),
        ("TARGET_APPLICATIONS=2\nPLATFORM_LIMIT=3\nEXTERNAL_APPLY_LIMIT=1", (2, 3, 1)),
        ("TARGET_APPLICATIONS=unlimited\nPLATFORM_LIMIT=none\nEXTERNAL_APPLY_LIMIT=alll", (50, 10, 5)),
    ],
    ids=["absent", "blank", "all", "zero", "finite", "malformed"],
)
def test_manual_limits_from_env(
    env_file: Path,
    contents: str,
    expected: tuple[Optional[int], Optional[int], Optional[int]],
) -> None:
    from common.config import load_settings

    env_file.write_text(contents + "\nDAILY_QUOTA=0\nMAX_PER_COMPANY=0\n", encoding="utf-8")

    settings = load_settings(str(env_file))

    assert (settings.target_applications, settings.platform_limit, settings.external_apply_limit) == expected
    assert settings.daily_quota == settings.max_per_company == 0


@pytest.mark.parametrize("key", ["TARGET_APPLICATIONS", "PLATFORM_LIMIT", "EXTERNAL_APPLY_LIMIT"])
def test_negative_manual_limit_is_rejected(env_file: Path, key: str) -> None:
    from common.config import load_settings

    env_file.write_text(f"{key}=-1\n", encoding="utf-8")

    with pytest.raises(ValueError, match=key):
        load_settings(str(env_file))


@pytest.mark.parametrize(
    ("env_target", "args", "expected"),
    [("all", [], None), ("all", ["--limit", "0"], 0), ("-1", ["--limit", "3"], 3)],
    ids=["inherit", "zero-override", "finite-override"],
)
def test_naukri_cli_resolves_only_explicit_limit_overrides(
    env_file: Path, env_target: str, args: list[str], expected: Optional[int]
) -> None:
    from common.config import load_settings
    from naukri_bot.cli import build_overrides, parse_args

    env_file.write_text(f"TARGET_APPLICATIONS={env_target}\n", encoding="utf-8")

    settings = load_settings(str(env_file), build_overrides(parse_args(args)))

    assert settings.target_applications == expected
