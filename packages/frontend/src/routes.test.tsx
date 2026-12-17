import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { api } from "./api/client";
import { pipelineRunList } from "./api/pipelineRuns";
import { RoutesApp } from "./routes";

describe("routing", () => {
  it("renders the login page inside a router", () => {
    render(
      <MemoryRouter initialEntries={["/login"]}>
        <RoutesApp />
      </MemoryRouter>,
    );
    expect(screen.getAllByText(/github/i).length).toBeGreaterThan(0);
  });
});

describe("api paths", () => {
  it("does not double the /api prefix", async () => {
    let requested = "";
    const original = api.defaults.adapter;
    api.defaults.adapter = async (config) => {
      requested = `${config.baseURL}${config.url}`;
      return { data: [], status: 200, statusText: "OK", headers: {}, config };
    };
    try {
      await pipelineRunList("abc");
    } finally {
      api.defaults.adapter = original;
    }
    expect(requested).toBe("/api/workspaces/abc/pipeline-runs");
  });
});
