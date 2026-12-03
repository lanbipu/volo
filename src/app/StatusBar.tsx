/* 底部状态栏（设计：Doop AppShell 的 status 插槽）：右侧「上次巡检 HH:MM:SS」+「历史」。
   巡检时间取集群最近一次健康检查；还没巡检过就只留「历史」。「历史」打开任务列表（运行记录）。 */
import { parseTs, useMachines } from "@/features/cache";
import { Icon, IconButton } from "@/ui";
import { useNav } from "@/lib/nav";

function hms(ts: string | null): string | null {
  const d = ts ? parseTs(ts) : null;
  if (!d) return null;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export function StatusBar() {
  const { healthAt } = useMachines();
  const go = useNav((s) => s.go);
  const at = hms(healthAt);
  return (
    <div className="ry-statusbar" data-tauri-drag-region>
      <span className="ry-windowbar__spacer" data-tauri-drag-region />
      {at && (
        <span className="ry-statusbar__item">
          <Icon name="refresh" size="sm" />
          <span>上次巡检 {at}</span>
        </span>
      )}
      <IconButton tone="nav" icon="history" label="历史" onClick={() => go("tasks")} />
    </div>
  );
}
