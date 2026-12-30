import { it, expect } from "vitest";
import { pluginCommands } from "./pluginCommands";

it("only builds commands supported by the chosen CLI", () => {
  expect(pluginCommands("codex", "editor", "tools", false, false)).toEqual([
    { action: "install", command: "codex plugin add editor@tools" },
  ]);
  expect(pluginCommands("hermes", "editor", "", true, true).map((x) => x.action)).toEqual([
    "disable",
    "update",
    "remove",
  ]);
  expect(pluginCommands("antigravity", "editor", "", true, false).map((x) => x.action)).toEqual([
    "enable",
    "remove",
  ]);
});
it("rejects flags, paths and shell metacharacters from host catalogs", () => {
  for (const bad of ["--all", "../data", "a;echo", "a b", "$HOME", "a\nb"]) {
    expect(pluginCommands("claude", bad, "tools", false, false)).toEqual([]);
    expect(pluginCommands("claude", "editor", bad, false, false)).toEqual([]);
  }
});
