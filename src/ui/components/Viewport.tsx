/* 三维 / 二维视口外壳（画布「Volo 扩展 · 三维视口」，volo.css 的 volo-viewport*）：
   内容卡片里一块内凹区域，控制浮在四角，场景本身不放按钮。只提供外壳与浮层；场景（canvas / svg）由页面放进 children。 */
import type { CSSProperties, ReactNode } from "react";
import { cx } from "../cx";

export type ViewportAt = "tl" | "tr" | "bl" | "br" | "tc" | "bc";

export function Viewport({ children, flush, label, className, style }: { children: ReactNode; flush?: boolean; label?: string; className?: string; style?: CSSProperties }) {
  return (
    <div className={cx("volo-viewport", flush && "volo-viewport--flush", className)} style={style} role={label ? "group" : undefined} aria-label={label}>
      {children}
    </div>
  );
}

/** 铺满视口的 svg / canvas 容器类：给 <svg> / <canvas> 加 className={VIEWPORT_CANVAS}。 */
export const VIEWPORT_CANVAS = "volo-viewport__canvas";

/** 浮在角上的胶囊（模式分段、视角按钮）。col = 纵向排列（右上角的图标按钮）。 */
export function ViewportHud({ at, label, col, children }: { at: ViewportAt; label: string; col?: boolean; children: ReactNode }) {
  return (
    <div className={cx("volo-viewport__hud", col && "volo-viewport__hud--col")} data-at={at} role="toolbar" aria-label={label}>
      {children}
    </div>
  );
}

export const ViewportSep = () => <span className="volo-viewport__sep" />;

/** 左下读数：等宽、只读。 */
export function ViewportReadout({ at = "bl", children }: { at?: ViewportAt; children: ReactNode }) {
  return (
    <div className="volo-viewport__readout" data-at={at}>
      {children}
    </div>
  );
}

/** 右下图例：用 LegendKey 做每一项。 */
export function ViewportLegend({ at = "br", children }: { at?: ViewportAt; children: ReactNode }) {
  return (
    <div className="volo-viewport__legend" data-at={at}>
      {children}
    </div>
  );
}

/** 图例项：小方块（style 里写 borderColor / background / borderStyle，值取 token）+ 文字。 */
export function LegendKey({ swatch, children }: { swatch?: CSSProperties; children: ReactNode }) {
  return (
    <span className="volo-viewport__key">
      <i style={swatch} />
      {children}
    </span>
  );
}

/** 贴在场景对象上方的标签；x / y 为相对视口左上的像素位置（标签底边中点）。 */
export function ViewportLabel({ x, y, selected, children }: { x: number; y: number; selected?: boolean; children: ReactNode }) {
  return (
    <span className={cx("volo-viewport__label", selected && "is-selected")} style={{ left: x, top: y }}>
      {children}
    </span>
  );
}
