import { describe, expect, it } from "vitest";
import { useNav } from "@/lib/nav";
import { useStageSel } from "./stage";

describe("切换 Stage", () => {
  it("关掉 Stage 页的对象页签，保留集群页的", () => {
    useStageSel.getState().setPath("/stages/a");
    const nav = useNav.getState();
    nav.openObject("camera", { id: "cam:a", label: "A 机" });
    nav.openObject("screens", { id: "screen:main", label: "主墙" });
    nav.openObject("machines", { id: "machine:1", label: "render-01" });

    useStageSel.getState().setPath("/stages/a");
    expect(useNav.getState().tabs.camera).toHaveLength(1);

    useStageSel.getState().setPath("/stages/b");
    const s = useNav.getState();
    expect(s.tabs.camera).toBeUndefined();
    expect(s.tabs.screens).toBeUndefined();
    expect(s.active.camera ?? null).toBeNull();
    expect(s.tabs.machines).toEqual([{ id: "machine:1", label: "render-01" }]);
    expect(s.active.machines).toBe("machine:1");
  });
});
