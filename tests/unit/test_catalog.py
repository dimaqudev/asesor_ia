"""Catalog edits: only the changed fields move in assets.yaml, comments stay, and a failed rebuild undoes the edit."""
import shutil
from types import SimpleNamespace

import pytest
import yaml

from common.paths import CONFIG
from knowledge.catalog import CatalogError, edit_asset
from knowledge.ops import PROFILE_BANDS, InvalidClientData, profile_for

BUILT = SimpleNamespace(build_hash="h")


@pytest.fixture
def config(tmp_path):
    shutil.copy(CONFIG / "assets.yaml", tmp_path / "assets.yaml")
    return tmp_path


def read(config) -> tuple[str, dict]:
    text = (config / "assets.yaml").read_text(encoding="utf-8")
    return text, yaml.safe_load(text)["assets"]


def test_changes_only_the_requested_lines(config):
    before, assets = read(config)
    change = {"risk_level": 4, "risk_basis": 'Perfiles §5: "gran capitalización" # nota', "sector": "Tecnología"}
    assert edit_asset("NVDA", change, config_dir=config, rebuild=lambda: BUILT) is BUILT     # folded multi-line basis
    after, new = read(config)
    assert new == {**assets, "NVDA": {**assets["NVDA"], **change}}
    assert [x for x in after.split("\n") if x.startswith("#")] == [x for x in before.split("\n") if x.startswith("#")]


@pytest.mark.parametrize("ticker", ["AAPL", "NVDA", "IVV"])            # first, folded text, last of the file
def test_every_field_can_be_edited(config, ticker):
    for field, value in (("industry", "Otra"), ("risk_basis", "Nuevo sustento")):
        edit_asset(ticker, {field: value}, config_dir=config, rebuild=lambda: BUILT)
        assert read(config)[1][ticker][field] == value


def test_no_change_does_not_rebuild(config):
    assert edit_asset("NVDA", {"risk_level": 5}, config_dir=config, rebuild=lambda: pytest.fail("rebuilt")) is None


def test_inadmissible_changes_leave_the_file_alone(config):
    before = read(config)[0]
    for change in ({"sector": "Tecnologia"}, {"risk_level": 4}, {"treasury_etf": True}):
        with pytest.raises(CatalogError):
            edit_asset("NVDA", change, config_dir=config, rebuild=lambda: pytest.fail("rebuilt"))
    with pytest.raises(KeyError):
        edit_asset("TSLA", {"industry": "Autos"}, config_dir=config)
    assert read(config)[0] == before


def test_a_failed_rebuild_undoes_the_edit(config):
    before = read(config)[0]

    def fail():
        raise RuntimeError("knowledge.db is open")
    with pytest.raises(RuntimeError):
        edit_asset("NVDA", {"industry": "Chips"}, config_dir=config, rebuild=fail)
    assert read(config)[0] == before


def test_score_bands_are_those_of_the_policy():
    policy = (CONFIG.parent / "data" / "policies" / "politica_perfiles_riesgo.md").read_text(encoding="utf-8")
    for name, low, high in PROFILE_BANDS:
        assert f"| {low} a {high} puntos | {name.capitalize()} |" in policy
        assert profile_for(low) == profile_for(high) == name
        assert profile_for(high, no_loss_tolerance=True) == "conservador"
    for score in (9, 51):
        with pytest.raises(InvalidClientData):
            profile_for(score)
