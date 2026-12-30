const commands: Record<string, Record<string, string>> = {
  claude: {
    install: "claude plugin install",
    enable: "claude plugin enable",
    disable: "claude plugin disable",
    update: "claude plugin update",
    remove: "claude plugin uninstall",
  },
  codex: { install: "codex plugin add", remove: "codex plugin remove" },
  antigravity: {
    install: "agy plugin install",
    enable: "agy plugin enable",
    disable: "agy plugin disable",
    remove: "agy plugin uninstall",
  },
  hermes: {
    install: "hermes plugins install",
    enable: "hermes plugins enable",
    disable: "hermes plugins disable",
    update: "hermes plugins update",
    remove: "hermes plugins remove",
  },
};

// Host inventories are untrusted. Only bare CLI identifiers can become arguments.
export function pluginCommands(
  runtime: string,
  name: string,
  market: string,
  installed: boolean,
  enabled: boolean,
) {
  const safe = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  if (!safe.test(name) || (market && !safe.test(market)) || !Object.hasOwn(commands, runtime))
    return [];
  if (runtime === "codex" && !market) return [];
  const id = market ? name + "@" + market : name;
  return Object.entries(commands[runtime])
    .filter(([action]) =>
      installed
        ? action !== "install" && action !== (enabled ? "enable" : "disable")
        : action === "install",
    )
    .map(([action, cmd]) => ({ action, command: cmd + " " + id }));
}
