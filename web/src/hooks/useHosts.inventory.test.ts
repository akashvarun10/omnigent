import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  disconnectHost,
  fetchHostDiagnostics,
  preflightHostHandoff,
  reconnectHostSession,
  revokeHost,
} from "./useHosts";

const fetchMock = vi.fn();

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Error",
    json: async () => body,
    clone: () => response(body, status),
  } as unknown as Response;
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("host inventory API", () => {
  it("addresses encoded diagnostics and control routes", async () => {
    fetchMock
      .mockResolvedValueOnce(response({ host_id: "host/1", checks: [] }))
      .mockResolvedValueOnce(response({ host_id: "host/1", status: "offline", impact: {} }))
      .mockResolvedValueOnce(response({ host_id: "host/1", treated: true, impact: {} }));

    await expect(fetchHostDiagnostics("host/1")).resolves.toMatchObject({ host_id: "host/1" });
    await expect(disconnectHost("host/1")).resolves.toMatchObject({ status: "offline" });
    await expect(revokeHost("host/1")).resolves.toMatchObject({ treated: true });

    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method ?? "GET"])).toEqual([
      ["/v1/hosts/host%2F1/diagnostics", "GET"],
      ["/v1/hosts/host%2F1/disconnect", "POST"],
      ["/v1/hosts/host%2F1/revoke", "POST"],
    ]);
  });

  it("posts reconnect and handoff preflight payloads without launching a runner", async () => {
    fetchMock
      .mockResolvedValueOnce(response({ created_runner: false, runner_status: "alive" }))
      .mockResolvedValueOnce(response({ mode: "move", allowed: true, checks: [] }));

    await expect(reconnectHostSession("host/1", "conv/1")).resolves.toMatchObject({
      created_runner: false,
    });
    await expect(
      preflightHostHandoff("host/2", { session_id: "conv/1", workspace: "/work/app" }),
    ).resolves.toMatchObject({ mode: "move" });

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/v1/hosts/host%2F1/sessions/conv%2F1/reconnect");
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/v1/hosts/host%2F2/handoff-preflight");
    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({
      session_id: "conv/1",
      workspace: "/work/app",
    });
  });

  it("surfaces server errors as ApiError", async () => {
    fetchMock.mockResolvedValueOnce(response({ detail: "session is bound to another host" }, 409));
    await expect(reconnectHostSession("host/1", "conv/1")).rejects.toMatchObject({
      status: 409,
      message: "session is bound to another host",
    });
  });
});
