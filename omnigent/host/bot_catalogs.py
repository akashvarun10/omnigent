"""Read native model choices on the selected launch host without changing provider settings."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


def agy_models() -> dict[str, str]:
    from omnigent.harnesses.antigravity_native.launch import agy_binary_path

    output = subprocess.run(
        [agy_binary_path(), "models"],
        check=True,
        timeout=10,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout
    models = {}
    for line in output.splitlines():
        key, sep, label = line.partition("\t")
        if sep and key and not any(char.isspace() for char in key):
            models[key] = label.strip() or key
    return models


def hermes_models() -> dict[str, str]:
    # The native bridge seeds each isolated home from the same user configuration.
    from omnigent.harnesses.hermes_native.bridge import _load_user_hermes_config
    from omnigent.harnesses.hermes_native.main import resolve_hermes_executable

    resolve_hermes_executable()
    model = _load_user_hermes_config().get("model")
    config = model if isinstance(model, dict) else {"default": model}
    default = config.get("default")
    choices = [default]
    provider = config.get("provider")
    if isinstance(provider, str) and provider:
        try:
            cache = json.loads(
                (Path.home() / ".hermes" / "provider_models_cache.json").read_text()
            )
            row = cache.get(provider) if isinstance(cache, dict) else None
            if isinstance(row, dict) and isinstance(row.get("models"), list):
                choices.extend(row["models"])
        except (OSError, ValueError):
            pass  # Missing or partially written cache: keep the configured default.
    return {
        key: key
        for key in choices
        if isinstance(key, str) and key.strip() and not key.startswith("-")
    }
