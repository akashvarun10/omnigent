from pathlib import Path
from subprocess import CompletedProcess

import pytest

from omnigent.host.bot_catalogs import agy_models, hermes_models


def test_hermes_uses_only_active_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.hermes_native.main.resolve_hermes_executable", lambda: "hermes"
    )
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: {provider: local, default: first}")
    assert list(hermes_models()) == ["first"]
    (home / "provider_models_cache.json").write_text(
        '{"local":{"models":["first","second"]},"other":{"models":["third"]}}'
    )
    assert list(hermes_models()) == ["first", "second"]


def test_agy_ignores_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.agy_binary_path", lambda: "agy"
    )
    monkeypatch.setattr(
        "subprocess.run",
        lambda *args, **kwargs: CompletedProcess([], 0, "Fetching...\nx\tModel X\n"),
    )
    assert agy_models() == {"x": "Model X"}
