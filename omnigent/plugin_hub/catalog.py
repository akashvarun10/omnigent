"""Static plugin catalog shared by the server and host adapters.

Catalog entries are stable identities only. They carry no secrets: credentials are
host references (``env:`` / ``keychain:``) resolved on the host at install and
probe time.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

HARNESS_ALIASES = {
    "agy": "antigravity",
    "antigravity-native": "antigravity",
    "claude-native": "claude",
    "claude-sdk": "claude",
    "codex-native": "codex",
    "hermes-native": "hermes",
    "pi-native": "pi",
}
SUPPORTED_RUNTIME_HARNESSES = frozenset({"claude", "pi"})
KNOWN_RUNTIME_HARNESSES = frozenset({"claude", "codex", "antigravity", "hermes", "pi"})


@dataclass(frozen=True)
class PluginPermission:
    """One user-visible capability requested by a plugin."""

    id: str
    label: str
    description: str


@dataclass(frozen=True)
class PluginCatalogItem:
    """Definition of one installable plugin."""

    id: str
    name: str
    version: str
    source: str
    marketplace: str
    description: str
    supported_harnesses: tuple[str, ...]
    auth_method: str
    auth_refs: tuple[str, ...]
    auth_scopes: tuple[str, ...]
    permissions: tuple[PluginPermission, ...]
    required_binaries: tuple[str, ...]
    required_binary_by_harness: dict[str, tuple[str, ...]]
    bundled_dir: str | None = None

    def bundle_path(self) -> Path | None:
        if self.bundled_dir is None:
            return None
        return Path(__file__).resolve().parent / self.bundled_dir

    def supports(self, harness: str) -> bool:
        return harness in self.supported_harnesses

    def binaries_for(self, harness: str) -> tuple[str, ...]:
        return self.required_binary_by_harness.get(harness, ())


CATALOG: tuple[PluginCatalogItem, ...] = (
    PluginCatalogItem(
        id="review-toolkit",
        name="review-toolkit",
        version="1.0.0",
        source="bundled:review-toolkit@1.0.0",
        marketplace="omnigent",
        description="Adds a structured review checklist skill and command.",
        supported_harnesses=("claude", "pi"),
        auth_method="host_reference",
        auth_refs=("keychain:review-toolkit-token",),
        auth_scopes=("review:read",),
        permissions=(
            PluginPermission(
                id="workspace-read",
                label="Read workspace files",
                description="Inspect project files selected for review.",
            ),
            PluginPermission(
                id="review-service",
                label="Use the configured review service",
                description="Resolve the review token from a host reference at runtime.",
            ),
        ),
        required_binaries=("claude", "pi"),
        required_binary_by_harness={"claude": ("claude",), "pi": ("pi",)},
        bundled_dir="bundled/review-toolkit",
    ),
)


def normalize_plugin_harness(harness: str | None) -> str | None:
    """Map harness spellings to the plugin runtime id."""
    if harness is None:
        return None
    value = harness.strip().lower()
    if not value:
        return None
    return HARNESS_ALIASES.get(value, value)


def catalog_items() -> tuple[PluginCatalogItem, ...]:
    return CATALOG


def catalog_item(plugin_id: str) -> PluginCatalogItem | None:
    return next((item for item in CATALOG if item.id == plugin_id), None)


def public_catalog_item(
    item: PluginCatalogItem, *, harness: str | None = None
) -> dict[str, object]:
    """Serialize a catalog item for API/UI use without filesystem details."""
    row: dict[str, object] = {
        "id": item.id,
        "name": item.name,
        "version": item.version,
        "source": item.source,
        "marketplace": item.marketplace,
        "description": item.description,
        "supported_harnesses": list(item.supported_harnesses),
        "auth": {
            "method": item.auth_method,
            "refs": list(item.auth_refs),
            "scopes": list(item.auth_scopes),
        },
        "permissions": [asdict(permission) for permission in item.permissions],
        "required_binaries": list(
            item.binaries_for(harness) if harness is not None else item.required_binaries
        ),
        "required_binaries_by_harness": {
            key: list(value) for key, value in item.required_binary_by_harness.items()
        },
    }
    if harness is not None:
        row["compatible"] = item.supports(harness)
    return row
