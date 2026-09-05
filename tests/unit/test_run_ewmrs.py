"""Startup preflight tests for the standalone EWMRS service."""

from pathlib import Path
from unittest.mock import patch

import run_ewmrs


def test_nws_zone_assets_are_required_when_nws_is_enabled():
    with patch("common.ingest.nws.geomapper.ensure_zone_assets") as ensure:
        run_ewmrs._require_nws_zone_assets(nws_enabled=True)

    ensure.assert_called_once_with()


def test_nws_zone_assets_are_not_required_when_nws_is_disabled():
    with patch("common.ingest.nws.geomapper.ensure_zone_assets") as ensure:
        run_ewmrs._require_nws_zone_assets(nws_enabled=False)

    ensure.assert_not_called()


def test_parser_resolves_environment_base_directory(monkeypatch, tmp_path):
    configured = tmp_path / "runtime"
    monkeypatch.setenv("EDGEWARN_BASE_DIR", str(configured))

    args = run_ewmrs._parse_args([])

    assert args.base_dir == str(configured.resolve())


def test_parser_cli_base_directory_wins_and_is_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EDGEWARN_BASE_DIR", str(tmp_path / "environment"))

    args = run_ewmrs._parse_args(["--base-dir", "cli-runtime"])

    assert args.base_dir == str((tmp_path / "cli-runtime").resolve())


def test_parser_resolves_yaml_base_directory(monkeypatch):
    monkeypatch.delenv("EDGEWARN_BASE_DIR", raising=False)
    monkeypatch.delenv("BASE_DIR", raising=False)

    args = run_ewmrs._parse_args([])

    assert args.base_dir == str((Path.home() / "EdgeWARN_input").resolve())
