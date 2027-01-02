"""Plugin hub catalog, adapters, and host-side operations."""

from omnigent.plugin_hub.adapters import (
    PluginAdapter,
    adapter_for_harness,
    execute_plugin_action,
    redact_diagnostics,
)
from omnigent.plugin_hub.catalog import (
    CATALOG,
    PluginCatalogItem,
    PluginPermission,
    catalog_item,
    catalog_items,
    normalize_plugin_harness,
    public_catalog_item,
)

__all__ = [
    "CATALOG",
    "PluginAdapter",
    "PluginCatalogItem",
    "PluginPermission",
    "adapter_for_harness",
    "catalog_item",
    "catalog_items",
    "execute_plugin_action",
    "normalize_plugin_harness",
    "public_catalog_item",
    "redact_diagnostics",
]
