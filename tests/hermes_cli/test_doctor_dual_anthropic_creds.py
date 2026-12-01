"""Tests for dual Anthropic credential warnings in hermes_cli.doctor_config."""

from __future__ import annotations

from hermes_cli import doctor, doctor_config


def test_collect_dual_anthropic_credential_warning():
    assert doctor_config.collect_dual_anthropic_credential_warning({}) is None
    assert doctor_config.collect_dual_anthropic_credential_warning({"ANTHROPIC_API_KEY": "sk-ant-123"}) is None
    assert doctor_config.collect_dual_anthropic_credential_warning({"CLAUDE_CODE_OAUTH_TOKEN": "oauth-123"}) is None

    warning = doctor_config.collect_dual_anthropic_credential_warning({
        "ANTHROPIC_API_KEY": "sk-ant-123",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth-123",
    })
    assert warning is not None
    assert "CLAUDE_CODE_OAUTH_TOKEN" in warning[0]
    assert "ANTHROPIC_API_KEY" in warning[0]
    assert "agent/anthropic_credentials.py" in warning[1]

    token_warning = doctor_config.collect_dual_anthropic_credential_warning({
        "ANTHROPIC_API_KEY": "sk-ant-123",
        "ANTHROPIC_TOKEN": "tok-123",
    })
    assert token_warning is not None
    assert "ANTHROPIC_TOKEN" in token_warning[0]


def test_check_env_file_emits_non_blocking_warning(tmp_path, monkeypatch, capsys):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-test\nCLAUDE_CODE_OAUTH_TOKEN=oauth-test\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(doctor, "HERMES_HOME", hermes_home)
    monkeypatch.setattr(doctor, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)

    finding = doctor_config._check_env_file(False)
    output = capsys.readouterr().out
    assert "Both CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_API_KEY are set" in output
    assert finding.issues == []
    assert finding.manual_issues == []
