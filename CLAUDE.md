# CLAUDE.md

Volo —— LanX 出品的虚拟制作桌面工具（**Tauri 2 + React**，UI 按 Doop 设计稿 1:1 自定义 CSS 移植）。本仓是单一 monorepo，设计文档与代码同仓。



## 设计系统：Doop 设计 + 1:1 自定义实现

- **UI 流程**（2026-12-03 起）：在 Claude Code 里通过 **Doop MCP**（`mcp__doop__*`）在 Doop 画布上设计 / 迭代 → 设计稿确认后，本仓用**全自定义 CSS 1:1 移植**实现，不接 `@react-spectrum/s2` 组件库。不再使用 Claude Design。
- **Doop 画布**：「Volo UI 重设计（LAN-36）」，id `_5-lWEzBEx`（本机 Doop 服务，`/c/_5-lWEzBEx`）。动手前先 `get_guide("doop-instructions")` + `get_canvas`，读画布规则 doc `volo-runyard`；屏幕一律用画布组件（`<doop-use>`）拼，缺的可复用件先建组件再用，值只取画布 token。旧 Claude Design 画布 https://claude.ai/artifact/YRCjkya2Hn3Mu2K4KsoygV 的全部页面已于 2026-12-03 迁入 Doop（暗色为主，概览另有亮色版），按 Linear 校准的明暗 token 还原；每页结构固定为 `Surface` + `AppShell`（nav/tabs/card/status 插槽）+ `Sidebar`/`ObjectTab` 实例，旧画布不再作为依据。原型起点「概览 · Stage 就绪」，播放地址 `/c/_5-lWEzBEx/proto`。
- **全部模块都走这条路**，不只 Cache 页——Cache 页是这套做法最早落地的范例，不是例外。RS2 只作**视觉参考**（间距/字阶/状态色这类设计直觉可以借鉴），代码里不实际引入其组件；需要参考时查 repo 自带 **S2 MCP server**：`../../person/design/react-spectrum/packages/dev/mcp/s2`。
- 暗 / 亮双主题：代码里走 `data-theme` attribute + CSS 变量机制（不是 RS2 的 `colorScheme` Provider），Doop 里对应 token 主题（默认暗色，`<html data-doop-theme="light">` 为浅色）；中文 fallback 思源黑体；状态三通道（色 + 图标 + 文字）。
- **design system 基准**：Runyard（`ry-` 类前缀，`data-theme` + `data-ry-density`），源自 Claude artifact「Linear」https://claude.ai/artifact/E8kZ3vwPMmDc9EjiSa3Kuh 。仓库里 `src/ui/tokens.json` 是它的拷贝，`pnpm tokens` 生成 `src/ui/tokens.css`（不手改）。Doop 画布的 token 名与 `src/ui/tokens.css` 完全一致（不加 `--color-` 前缀），改 token 时两边同步。
- **「1:1」= 渲染结果与设计稿一致**，不是照搬设计稿源码；Doop frame 拆成 `ui/` 组件（对应画布组件，见各组件的 `code` 字段）+ 页面组件 + 本页 `*.module.css` 后移植。



## 来源工具移植状态

- Cache 页（原 `../ue-cache-manager`）与 Calibrate 网格段（原 `../led-mesh-toolkit`）**已迁移完成**，代码以本仓为准。
- **vpcal 认准本仓 `sidecars/vpcal`**（App 实际 spawn 的活副本，命令面更全）；`../calibration/vpcal` 是滞后的上游源，勿以它判断功能。
- tracksim：`sidecars/tracksim` + 后端 spawn 桥已进仓，**Tools 页 UI 尚未接**。
- **Color** 页不移植任何来源：`../color/OpenVPCal`（Netflix 开源）仅作方法 / 流程参考，功能后续自研。



## 约定

- 执行任务时一旦发现会触及 UI 视觉或布局，**先停下来提醒用户**，并询问：是否先在 Doop 画布上把这部分设计出来（或更新已有 frame），确认后再移植到代码？用户确认前不要直接改代码里的 UI；可继续推进非 UI 部分（业务逻辑 / Rust / 接线等）。
- 业务逻辑放服务层 / Rust crates，`src-tauri` 只做 transport 翻译；新功能从设计阶段就考虑 CLI 暴露（沿用 LMT 的 CLI 底座契约，见 `../led-mesh-toolkit/CLAUDE.md`）。
- 视觉/主题规范见上「设计系统」节；补充：颜色/间距一律取设计稿 token 值（不自造）；CJK 排版 mono 仅用于标识符、行高放宽。
- **所有 UI 设计必须在 Doop 画布上完成**（Claude Code + Doop MCP 设计 / 迭代 → 用户确认），本仓只做确认后的 1:1 移植，禁止跳过设计稿直接在代码里改 UI 视觉或布局。




## 机器拓扑 / DDC 凭据

- **lanPC**（192.168.10.20，DDC 共享服务器，Mode B）/ **RazerPC**（192.168.10.173，客户端，交互用户 lanbp）/ NAS 与 DDC 无关。两机是 workgroup，本地账户互不信任——整套凭据注入机制因此存在。
- DDC 凭据机制（三路注入、Mode A/B 同服务器互斥、svc 账户生命周期）改动前先向用户确认，不要凭猜测改凭据逻辑；真机取证一键跑 `scripts/diag-ddc-creds.sh`。
- Bootstrap（USB 包）只建立 SSH 管理能力，不含凭据注入。



## 代码结构

前端结构（LAN-20，方案见 `docs/architecture/frontend-structure.md`，已用 `git add -f` 入库）：

- `src/{app,ui,features,lib,windows,api}`：`app/` 外壳 + 页面表、`ui/` design system 组件（无业务）、`features/<域>/{model,ui}`（Zustand store + TanStack Query + 页面）、`lib/` 通用工具与 Tauri 事件桥。规则由 `pnpm lint` 强制：不写 `@ts-nocheck` / `window.*` 全局；`invoke` / `listen` 只在 `api/`（及 `lib/events.ts`）；跨 feature 只 import 对方 `index`；页面样式只用 `*.module.css`，禁 `!important` 与字面色值；**新 handoff 不再叠皮肤层**。
- `windows/` 是独立窗口（如上屏 pattern player，`#/pattern-player`）；`api/` 是类型化 Tauri 命令封装，经别名 `@/api` 引用。
- 旧壳 `src/volo/` 已删除（LAN-35），`pnpm lint` 禁止重建。

Rust `crates/`（cache-core、mesh-* 等）+ `src-tauri`（约 210 个 Tauri command，见 `lib.rs` invoke_handler）、Python/C++ sidecar 在 `sidecars/`。

## 开发 / 构建（实测）

- 前端验证：`pnpm exec tsc --noEmit` + `pnpm lint` + `pnpm test` + `pnpm exec vite build`；后端快验：`cargo check --manifest-path src-tauri/Cargo.toml`。
- 跑原生 App：`pnpm tauri dev`（devUrl :1420）。在 `.claude/worktrees/*` 里 target/ 是空的会从头编 → 把 `CARGO_TARGET_DIR` 指到主仓的 `target/`（如 `CARGO_TARGET_DIR=<主仓路径>/target`）复用热缓存，增量编译数秒。
- `tauri dev` 后台 detached 启动时**不会**自动重编 Rust 改动 → 改了 `src-tauri` 要手动重启，跑 `./scripts/restart-dev.sh`（kill 旧进程 + 重新后台启动，日志写到仓库根目录 `volo-dev.log`，已 gitignore）。



## Razer 部署测试

- 一键同步并拉起：Mac 上 `./scripts/sync-razer-dev.sh`（bundle → scp → Razer `git reset --hard` → `schtasks /run /tn VoloDev`）。只同步不重启加 `--no-restart`；同步非 main 传 ref（如 `HEAD`）。前端/vpcal Python 改动即时生效；Rust 改动需重启（脚本默认会重启）；vpcal C++ 用 `C:\vpdeploy\build.cmd` 重编。细节以脚本源码为准。



## 运行时 UI 验证

- UI 改动必须在**原生 app** 里实测（浏览器/claude-in-chrome 被 `isTauri()` 拦在 gate 外）。
- **首选 Computer Use**：`scripts/ui-probe/dev-app.sh [--build]` 把开发版二进制套成 `~/Applications/Volo Dev.app`（bundle id `com.lanbipu.volo.dev`，前端照常走 :1420 热更新），再 `request_access` 它，用 app_* 工具后台点击 / 键入 / 截图，不抢屏幕。坑见脚本头注释（后台不认 cmd+a、`--` 会被换成破折号）。
- 退路：CGEvent 合成点击 + 置顶键入（`scripts/ui-probe/*.swift`；System Events `click at` 对 WKWebView 无效，后台 `postToPid` 已证伪），截图用 `screencapture -l <CGWindowID>`。



## Tauri v2 接线 / 窗口（最易踩）

- invoke 参数 key：Rust snake_case 函数参数 → JS **camelCase**（`machine_id`→`machineId`）；struct 入参（request/input/cred/plan）整体一个 key、内部字段保持 snake_case。
- 返回 DTO 字段 = **snake_case**（crates 全 `#[derive(Serialize)]` 无 rename_all）；例外看各自 `#[serde(rename)]`（如 `ProjectDir.Path` 是 PascalCase）/ enum `rename_all`。前端封装见 `src/api/commands.ts`。
- 无边框窗口拖动用 `data-tauri-drag-region` 属性（不是 `-webkit-app-region`），需在 `src-tauri/capabilities/default.json` 开 `core:window:allow-start-dragging`（+ close/minimize/toggle-maximize）。
- 禁界面文字选中用 `-webkit-user-select`（macOS WKWebView 不认裸 `user-select`）。

