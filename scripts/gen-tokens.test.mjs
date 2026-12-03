import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { generate } from "./gen-tokens.mjs";

const ROOT = new URL("..", import.meta.url).pathname;

describe("gen-tokens", () => {
  it("与基线 tokens.expected.css 逐字节一致（基线随 Doop 画布 token 同步更新）", () => {
    const tokens = JSON.parse(readFileSync(`${ROOT}src/ui/tokens.json`, "utf8"));
    const expected = readFileSync(`${ROOT}scripts/frontend/tokens.expected.css`, "utf8");
    expect(generate(tokens)).toBe(expected);
  });
});
