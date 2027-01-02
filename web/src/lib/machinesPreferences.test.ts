import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  readMachinesLayout,
  resetMachinesPreferencesForTests,
  withHostWorkspacePreference,
  writeMachinesLayout,
} from "./machinesPreferences";

beforeEach(() => {
  localStorage.clear();
  resetMachinesPreferencesForTests();
});
afterEach(() => {
  localStorage.clear();
});

describe("machinesPreferences", () => {
  it("returns the default device layout when nothing is stored", () => {
    expect(readMachinesLayout()).toEqual({
      search: "",
      collapsedGroups: [],
      selectedHostId: null,
      workspacesByHost: {},
    });
  });

  it("round-trips search, collapsed groups, selection and per-host workspaces", () => {
    writeMachinesLayout({
      search: "vps",
      collapsedGroups: ["cloud"],
      selectedHostId: "host_a",
      workspacesByHost: { host_a: "/work/app" },
    });
    expect(readMachinesLayout()).toEqual({
      search: "vps",
      collapsedGroups: ["cloud"],
      selectedHostId: "host_a",
      workspacesByHost: { host_a: "/work/app" },
    });
  });

  it("updates one host's workspace without dropping the others", () => {
    let state = readMachinesLayout();
    state = withHostWorkspacePreference(state, "host_a", "/work/a");
    state = withHostWorkspacePreference(state, "host_b", " /work/b ");
    state = withHostWorkspacePreference(state, "host_a", "");
    expect(state.workspacesByHost).toEqual({ host_b: "/work/b" });
  });

  it("never throws with corrupt or inaccessible storage", () => {
    localStorage.setItem('omnigent:machines-layout:v1:["local","local"]', "not json");
    expect(readMachinesLayout().search).toBe("");
    const setItem = Storage.prototype.setItem;
    Storage.prototype.setItem = () => {
      throw new Error("quota");
    };
    try {
      expect(() => writeMachinesLayout(readMachinesLayout())).not.toThrow();
    } finally {
      Storage.prototype.setItem = setItem;
    }
  });
});
