from naukri_bot.cli import build_overrides, parse_args


def test_explicit_grok_backend_overrides_settings_but_default_does_not():
    assert 'llm_backend' not in build_overrides(parse_args([]))
    assert build_overrides(parse_args(['--llm-backend', 'grok-cli']))['llm_backend'] == 'grok-cli'
