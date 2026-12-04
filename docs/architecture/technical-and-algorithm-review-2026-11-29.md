# Volo 第一性原理技术评审与核心算法深度审查报告（2026-11-29）

> **来源**：2026-11-29 基于本仓源码的静态深度审查（前端 `src/`、Rust `crates/` + `src-tauri` + `voloctl`、Sidecars `sidecars/` + `src-tauri/resources/ps-scripts/`、设计文档 `docs/` + `AGENTS.md`/`CLAUDE.md` + `.github/workflows/ci.yml`）。
> **定位**：与 `docs/architecture/remediation-backlog.md`（2026-11-24）互补；本文聚焦**全仓现状风险摸底**与**四大核心算法（镜头校正、绿幕抠像、视觉重建/结构光、曲面拟合与融合）的数学严谨性及行业 SOTA 对标**。
> **状态图例**：⬜ 未开始 · 🟡 进行中 · ✅ 完成 · ⛔ 等决策或等硬件。
> **入库提示**：本文件位于被 `.gitignore`（第 43 行）忽略的 `docs/` 下，如需纳入版本控制请执行 `git add -f docs/architecture/technical-and-algorithm-review-2026-11-29.md`。

---

## 一、总评（Executive Verdict）

### 1.1 系统与技术方向总评
**主航道方向正确，核心域原语扎实，但正处于“多工具拼装完成、系统边界与发布底座尚未收敛”的高风险过渡期。**

1. **第一性原理适配度高**：虚拟制作（ICVFX / LED Volume）的本质物理与工程约束是——**非域控（Workgroup）异构局域网**（macOS/Windows 控台 + Windows GPU 渲染集群）、**帧级硬件确定性**（1:1 像素输出、采集卡/追踪句柄独占、Shader/PSO 无卡顿预热）与**高昂的棚拍停机成本**。Volo 采用 **Tauri 2 + Rust 控台/CLI 核心 + 自定义 Token 前端（无重型 UI 库）+ 进程外 Python/C++ CV Sidecar**，并以统一 `Stage` 实体串联 `Calibrate → Output → Cache`（LAN-9），因果链条自洽。
2. **核心算法总体判定**：
   - **架构骨架合理**：箱体刚体 $\mathrm{SE}(3)$ 模型约束 BA、平面安全 PnP、张氏自标定纯滚转退化门控、场景线性 Clean-Plate-First 抠像思路均有清晰的物理直觉。
   - **算法与工程距商业 SOTA 仍有明显代差**：镜头标定缺 FIZ 变焦/对焦曲面 LUT 与 ST-Map、抠像受限于 1D 绿色 SDR 模型、结构光无互补帧/相移与多帧平均、曲面拟合与融合缺先验残差平滑和外点剔除。
   - **一批高危数学与跨边界 Bug 潜伏在代码里**（如 `fuse.rs` 未翻转 `row0` 导致多行墙错位 ~500 mm、`opentrackio.py` 切向畸变小 $F$ 倍与相机轴系偏转 90°、`solver.cpp` 协方差小 2 倍、`composite.wgsl` 缺 OETF 偏暗、`plate_ema.wgsl` 不可达分支覆写历史干净板、`cache-core` SQLite 缺 `busy_timeout` 与 Mode-B 凭据三套冲突 Alias 等），须优先止血。

### 1.2 核心算法全景对比表

| 核心算法模块 | 当前实现方案 | 是否最优方案 | 一句话核心判定 |
|---|---|---|---|
| **① 镜头校正与相机/追踪联合标定** | 5 参 OpenCV Brown-Conrady（`k1–k3, p1–p2`）+ Park-Martin Hand-Eye + Ceres 2.2 / SciPy BA + 离线摆拍网格扫描时延 | **骨架正确，距 ICVFX SOTA 缺关键维度** | 静态单焦段标定与可观测性门控扎实，但**无 FIZ 变焦/对焦 LUT 拟合、无 ST-Map/变形宽银幕、无滚动快门联合建模**；存在 OpenTrackIO 切向畸变差 $F$ 倍、相机坐标系 90° 错轴、Ceres 协方差小 2 倍等高危 Bug。 |
| **② 绿幕抠像（Keyer Lab v2）** | WebGPU 12 Pass：帧差 EMA + 3×3 YCoCg 联合双边 + 硬阈值 Pull-Push 干净板 + 1D 场景线性 Vlahos/IBK 比值 + 3×3 Soft/Core + 减法去溢色 | **非最优（仅达轻量原型级）** | 仅覆盖 **SDR Rec.709 绿色单一通道**，缺阴影 Matte、无蓝幕/ACEScg HDR、缺 Additive Keyer 与背景色溢色替换；存在**视口缺 OETF 偏暗、Plate EMA 失效、Core 破坏半透明玻璃、基准测试 Float32 误判边带**等缺陷。 |
| **③ 视觉重建（VP-QSP / 结构光 / BA）** | 24+8bit CRC-8（零纠错）单圆点码图 + 二值点阵稀疏结构光 + 箱体刚体 $\mathrm{SE}(3)$ 模型约束 BA | **BA 建模思路极佳，前端观测与约束偏弱** | “箱体刚体 $\mathrm{SE}(3)$ 约束 BA”极贴合 LED 墙；但 **VP-QSP 仅取中心单点且无纠错码**、**稀疏点结构光无相移且取单中点帧抗 PWM 扫描线差**、BA **冻结内参且无相邻箱体接缝约束**。 |
| **④ 曲面拟合、多源融合与 UV** | 格点 IMQ RBF（$\lambda=0$）+ 散点未中心化 Kåsa 柱面/平面 + 纯刚体 Umeyama 融合 + 均匀箱体索引 UV | **明显偏初级，且存在破坏性坐标 Bug** | RBF 缺先验残差与正则化导致弧墙“帐篷桩”坍塌；散点融合无外点剔除与非刚体残差吸收；不确定度零传播；`fuse.rs` 未翻转 `row0` 导致多行墙错位 ~500 mm。 |

---

## 二、四大核心算法深度审查

### 2.1 镜头校正与相机/追踪联合标定（`sidecars/vpcal` / `sidecars/mesh-vba`）

> 注：Rust 层（`crates/mesh-app/src/lens_workspace.rs`、`src-tauri/src/commands/vpcal_runs.rs`）不含光学/几何求解器，仅做 VP-QSP 网格尺寸分配与 sidecar 编排。

#### 现行数学模型
- **投影与畸变**：全仓采用正向（U→D）5 参 OpenCV Brown-Conrady（`k1, k2, k3, p1, p2`），叠加相机 `+Z` 轴固定标量入瞳偏移 `z = Z_c - entrance_pupil_offset_mm`（`sidecars/vpcal/src/vpcal_solver/cost_functions.h:22-38`、`sidecars/vpcal/src/vpcal/core/projection.py:64-96`）。显式拒绝 `k4–k6`、变形宽银幕与鱼眼模型（`sidecars/vpcal/src/vpcal/core/validator.py:70-82`）。
- **初值与求解链路**：平面安全 4 点 AP3P RANSAC + IPPE/SQPnP + LM 精修（`sidecars/vpcal/src/vpcal/core/pnp.py:95-147`）→ Park & Martin (1994) 解耦闭式 Hand-Eye（`sidecars/vpcal/src/vpcal/core/handeye.py:100-213`）→ Ceres 2.2 AutoDiff LM（`sidecars/vpcal/src/vpcal_solver/solver.cpp:45-85`）或 SciPy 4 轮外层 IRLS（`sidecars/vpcal/src/vpcal/core/solver_scipy.py:268-314`）。
- **可观测性门控（工程亮点）**：`vpcal` 的 QLE 门控（`sidecars/vpcal/src/vpcal/qa/observability.py:49-257`）与 `mesh-vba` 的纯滚转张氏退化拒绝（`sidecars/mesh-vba/src/lmt_vba_sidecar/intrinsics_solve.py:14-34`，`_max_pairwise_view_axis_deg`）+ 4 轴防吸收核验 + 留出验证设计严谨。
- **时延标定**：离线摆拍 2 ms 网格扫描 + 3 点抛物线插值（`sidecars/vpcal/src/vpcal/core/delay.py:53-246`），通过减均值残差剔除静态空间偏差。

#### 与行业 SOTA（UE 5.5+ LensFile / OpenTrackIO / Stype / Mo-Sys / Kalibr）的差距
1. **FIZ 动态变焦/对焦标定缺失**：`sidecars/vpcal/src/vpcal/models/lens.py:33-58` 中的 `LensTable` 仅是 Schema 占位，运行时仅支持锁死单 FIZ 点（编码器变化 `>2` counts 即告警）。电影定焦也存在明显对焦呼吸与入瞳漂移，行业标配是 **2D Focus×Zoom 样条曲面拟合**直出 UE `LensFile`。
2. **无 ST-Map 与变形/超广角模型**：5 参 Brown-Conrady 无法覆盖变形宽银幕与高阶非对称畸变；逆投影 `projection.py:104-122` 用无收敛判断的 20 步固定点 Picard 迭代，大畸变边缘易发散或折叠（应换阻尼 Newton-Raphson 或直接导出 ST-Map）。
3. **C++ Ceres 后端与主链路割裂**：QLE、`diagnose_scale`、`robust_scale="auto"` 均未在 C++ 侧实现，`pipeline.py:518` 与 `solver.py:201` 强制退回 SciPy（有限差分 + 首轮无鲁棒权重的 4 轮外层 IRLS + 欧氏 `so(3)` 旋转先验，在 $90^\circ\text{–}180^\circ$ 安装角下先验各向异性失真）。
4. **无滚动快门与时空联合建模**：未建模电影机 8–16 ms 行读取时间 $t_r$，摆拍时延测试易受竖直 Marker 切变污染，且单向匀速摇镜会被均值减法抵消时延信号。

#### 实证高危数学 Bug
- [ ] **OpenTrackIO 切向畸变导出差 $F$ 倍（~35–50× 误差）**：`sidecars/vpcal/src/vpcal/io/export/opentrackio.py:83` 写出 `[d.p1 / f2, d.p2 / f2]`。按 OpenLensIO / UE `ConvertBrownConradyOTRKToOpenCV` 规范，物理毫米平面切向畸变单位为 $\text{mm}^{-1}$，应为 **$p_i / F$**（仅径向 $k_1$ 为 $1/F^2$）。`models/tracking.py:66-69` 对称乘 $F^2$ 且测试用 `p1=p2=0` 掩盖了该问题。
- [ ] **OpenTrackIO / nDisplay / tracker_offsets 相机坐标系 90° 错轴**：`vpcal` 内部 `T_S_from_C` 右侧为 **OpenCV 相机系（+X 右, +Y 下, +Z 前）**，但 `opentrackio.py:199-201`、`io/export/ndisplay.py:42-49,72-73` 与 `core/tracker_offsets.py:37-44,85` 对其施加舞台系相似变换 $M T M^{-1}$，导致外部 UE/OpenTrackIO 消费端姿态偏转 90°（`pan=-90°, roll=-90°`）。
- [ ] **Ceres 2.2 旋转协方差低估 2 倍**：`sidecars/vpcal/src/vpcal_solver/solver.cpp:56,122,134-136` 使用 `ceres::QuaternionManifold`（切空间为半角 $\theta/2$），转换角度时漏乘 `2.0`，输出 `rx_deg/ry_deg/rz_deg` 标准差只有真实值的一半。
- [ ] **`fixed_observation.py` Hessian 归一化与方差缩放错误 + 手性翻转错写**：
  - `sidecars/vpcal/src/vpcal/core/fixed_observation.py:928-935` 用 `JTJ / col_norm / col_norm[:, None]`（除以列范数乘积 $\propto s_i^2 s_j^2$ 反而破坏缩放），且 `cov = pinv(JTJ)` 漏乘 $s^2 = 2\cdot\text{cost}/\text{dof}$（0.15 px 噪声下标准差偏大 6.7×、3 px 下偏小 3×）；
  - `fixed_observation.py:417-421` 手性翻转写 `rvec = -rvec`（把 $R$ 变成 $R^T$，而非绕相机转 180°）。
- [ ] **`robust_loss_scale="auto"` 崩溃 & 细节缺陷**：`pipeline.py:865` 执行 `3.0 * "auto"` 触发 `TypeError`；`tracker_free.py:434,858-884` 对 `Y=const` 屏偷偷做 Y↔Z 重映射却拿未重映射点反投影；`handeye.py:80-96` 忽略 `entrance_pupil_offset_mm`，导致闭式手眼 Z 轴系统偏置 `-z_epd`；`qa/observability.py:77,166-229` 允许 `k2` 脱离 `k1` 存活且 `kappa_ok` 在 `None` 时默认放行。

---

### 2.2 绿幕抠像管线（`src/features/tools/keyer/`，WebGPU 12 WGSL）

#### 现行数学模型
- 7 阶段管线（`src/features/tools/keyer/engine.ts:550-612`，`docs/architecture/chroma-keyer-spec.md`）：
  1. **P1/P2 去噪**：无运动补偿帧差 IIR EMA（`denoise_temporal.wgsl:13-22`）+ 线性 YCoCg 色度 3×3 Cauchy 联合双边（`denoise_spatial.wgsl:12-32`）。
  2. **P0 动态干净板**：`d >= 0.5*dKey` 二值掩码（`plate_mask.wgsl:13-18`）→ 手工 10 级金字塔硬阈值 Pull-Push（`plate_fill.wgsl:9-16`）→ 半分辨率 EMA（`plate_ema.wgsl:7-16`）。
  3. **P3 Alpha 提取（`key.wgsl:15-33`）**：场景线性 Vlahos 1D 绿色差 $d(c)=c_g-\text{mix}(c_r,c_b,\beta)$ 与 Clean-Plate 比值 $\text{raw}=1-\text{clamp}(d(C)/d_{\text{ref}},0,1)$，再做 `blackClip/whiteClip/softness` 拉伸得 `soft`。
  4. **P4 Matte 后处理（`matte_post.wgsl:13-66`）**：3×3 中值排序网络 + `raw` 3×3 腐蚀 `hardClip` 核分支 + 1px 收缩/羽化 + TAA 邻域钳制。（`edge_pre.wgsl` 与 `edge_extend.wgsl` 在 v2 已废弃未绑定。）
  5. **P6 前景解混与去溢色（`despill.wgsl:13-32`）**：预乘减法 $F_{\text{pre}} = C - \min(1-a, C_g/B_g)\cdot B$ + `mix(R, B, bal)` 绿限幅 + 等灰中性亮度补偿 `s * lumaRestore * (1,1,1)`。

#### 与广电/VFX SOTA（Ultimatte 12 / Nuke IBK+Additive / Keylight / Primatte / 混合神经 Matting）的差距
1. **1D 绿色标量模型物理天花板低**：$C=\alpha F+(1-\alpha)B \implies \text{raw}=\alpha(1-d(F)/d(B))$。金发/偏黄/淡绿前景（$d(F)>0$）本质性漏核（`case08_blonde` `coreLeak=0.055`、`case12_greenish` 高达 `0.306`）；偏红半透明边过早截断；不支持蓝幕/任意色键。
2. **缺失阴影 Matte 通道**：投在绿幕上的影子 $C=kB\ (k<1)$ 产生 $\text{raw}=1-k>0$，被误判为半透明黑前景而非阴影衰减通道。
3. **缺失 Additive Keyer 与背景色溢色替换**：当前中性灰补偿（且 Rec.709 亮度不守恒：扣除 $0.7152 s$ 却加回 $1.0\cdot\text{lumaRestore}\cdot s$）会把金发洗灰、边缘发暗；SOTA 做法是保留高频亮度细节的 Additive Keyer + 虚拟背景光色替换溢色 + Light-Wrap。
4. **硬编码 SDR Rec.709 常数无法直接进 UE ACEScg/HDR 管线**：`+0.05` 亮度下限、`sigma=0.08`、`clamp(...,0,1)` 在场景参考 HDR（$>1.0$）和 ACEScg 下全部失配。
5. **4:2:0/4:2:2 色度还原偏弱**：线性 YCoCg 中 `Co=R-B` 尺度为 `Cg` 的 2 倍（4× 距离权重失衡），且未在编码域做亮度引导色度超分（`case11_chroma420` 梯度误差最差 `0.0231`）。
6. **纯传统着色器难以解决同色系前景**：对“绿衣/重度溢色”物理不可分区域，行业前沿已转向 **物理色键底盘 + 轻量神经不确定带精修（RVM / MODNet / ViTMatte 思路）**。

#### 实证高危 Bug
- [ ] **视口缺 Linear→sRGB OETF（画面偏暗 $\gamma\approx 2.2$）**：`src/features/tools/keyer/gpu.ts:22-23` 配置非 sRGB Swapchain，`composite.wgsl:26-32` 直接输出场景线性值，与 `engine.ts:727-730` 的 `exportPng()` 不一致。
- [ ] **`plate_ema.wgsl:13` 不可达分支且覆写历史干净板**：`select(clamp(0.08 + relativeChange * 4.0, 0.08, 0.25), 1.0, relativeChange > 0.01)` 中 `0.25` 永远不可达，超过 `0.01`（低于普通噪点）即跳到 `1.0`；且未按 `platePyr[0].a` 门控观测有效性，演员经过时拿模糊修补值直接洗掉真实干净板。
- [ ] **`matte_post.wgsl` 破坏半透明物体 + 过时邻域引用**：
  - `matte_post.wgsl:16-18,53-54` 默认参数下只要 `rawMin > 0.136`，`hardClip` 就严格大于 `soft`，强行把 $\alpha=0.50$ 的玻璃抬高到 `0.667`、$\alpha=0.72$ 压成 `1.0` 不透明；
  - `matte_post.wgsl:31-33` 在 `despot/core/shrink` 之前算 `mn/mx/gaussian`，导致 `:60-61` 的 TAA 钳制反向拉掉 `core` 32.5%，`shrink < 0` 反而收缩 `core`；
  - `plate_fill.wgsl:14` 硬阈值 `fine.a > 0.05` 替代连续 Gortler 混合，放大边界前景污染。
- [ ] **基准指标 `Float32(1/255)` 比较 Bug 制造虚假 16×–55× 边带优势**：`src/features/tools/keyer/metrics.ts:49,64,78` 用 Float32 `gt` 对比 Float64 `1/255`（`f32(1/255) > f64(1/255)`），导致 Canvas2D 1-LSB 扰动把全帧 **76%** 像素算进 `edgeBand`（参考仅 1.07%），使 `baseline.json` 的 `edge` 误差失真稀释 16–55 倍（推翻 `chroma-keyer-spec.md:148` 结论）。

---

### 2.3 视觉 LED 重建：VP-QSP 码图、结构光与模型约束 BA（`sidecars/mesh-vba` / `sidecars/vpcal`）

#### 现行数学模型
- **VP-QSP 码图**（`mesh-vba/.../vpqsp_codec.py:32-201` / `vpcal/.../pattern.py:26-160`）：24-bit 结构化地址 + 8-bit CRC-8/AUTOSAR（**检错无纠错**，36 格闲置 4 bit）；全局 Otsu + `approxPolyDP` 找外框，**仅取中央单个高斯点加权质心**。
- **结构光**（`mesh-vba/.../sl_codec.py:1-51`、`sl_decode.py:1-678`）：时域普通二进制编码稀疏圆点阵 + 1 位偶校验；每个平台仅取**单个中点帧**解码。（`vpcal/.../graycode.py` 仅是角落 11 格帧索引同步标。）
- **模型约束 BA**（`mesh-vba/.../model_constrained_ba.py:19-303`）：每箱体建模为独立 6-DOF 刚体 $(R_j,t_j)\in\mathrm{SE}(3)$，未知数缩减为 $6(N_{\text{cab}}-1)$，解析稀疏雅可比 + 中心箱体规范固定 + IPPE 波前传递解凹凸镜像翻转（`reconstruct.py:2688-2903`）。

#### 与行业 SOTA（AprilTag 3 / 互补格雷码+相移 / OmniCal / 自标定因子图 BA）的差距
1. **VP-QSP 密度低、零容错且大倾角偏心**：放弃 4 角点只取 1 圆点导致几何约束减至 1/4（P3.9 等 128×128 粗间距箱体难达 4 marker/箱体下限）；大倾角下透视缩短导致圆点质心偏心（SOTA 采用 Heikkilä 椭圆偏心校正或 X-junction 鞍点）；闲置 4 bit + 8 bit CRC 改 **BCH(36, 24)** 即可零面积成本获得 1–2 bit 自动纠错；`mesh-vba` 仅用全局 Otsu 且 `reconstruct.py:1314,1631` 未接线已写好的正反帧差分 `inverted_image_paths`。
2. **稀疏点结构光抗扫描线与环境光偏弱**：行业标杆采用**互补格雷码 + 3/4 步正弦相移**（像素级 <0.05 px 稠密 UV、免疫环境光、窄带抑制 LED 摩尔纹）；当前单中点帧无平台多帧平均/中值，非 Genlock 拍摄时 LED PWM 扫描线易致整行点丢失或比特翻转，且 8-bit sRGB 未线性化。
3. **BA 缺少软内参联合精修与箱体接缝连续性因子**：冻结张氏内参易产生“碗效应”；箱体间无共享角点软/硬约束导致弱观测边缘箱体开裂或穿模；`mesh-vba/observability.py:24-202` 仅查组合图连通性（无视差角与 FIM 条件数校验）。

#### 实证 Bug
- [ ] **`vpcal` 45° 滚转角排序漂移（FIX-24）**：`mesh-vba/.../vpqsp_detect.py:67-89` 已修复极角排序，但 `vpcal/.../detector.py:68-76` 仍留旧 `argmin` 缺陷。
- [ ] **`vpcal` `mpc >= 10` 标定图重叠粘连**：`vpcal/core/simulator.py:418-430` 对 `mpc > 1` 硬编码 `0.55 * min(cab_size) / 2`，`4×4` 以上网格相邻白框直接重叠融合。
- [ ] **半像素系统偏移**：`mesh-vba/.../vpqsp_layout.py:209-210` 与 `sl_geometry.py:20-21` 漏加 `+0.5` 像素中心偏置（P2.6–P3.9 上系统偏移 ~1–2 mm）。
- [ ] **结构光 10-bit 阈值硬编码 & 丢弃权重**：`sl_decode.py:219-220` 帧差阈值硬编码 `> 64` 未按位深缩放；`sl_reconstruct.py:248` 丢弃了 `pt.sigma_px` 与 `confidence`。

---

### 2.4 LED 网格曲面拟合、全站仪多源融合与 UV（`crates/mesh-core` / `mesh-app` / `mesh-adapter-total-station`）

#### 现行数学模型
- **格点插值**：整数索引 `(col, row)` 空间上 $\varepsilon=1.5$、$\lambda=0$（无平滑）的 IMQ RBF + 全局仿射平面尾项（`crates/mesh-core/src/reconstruct/radial_basis.rs:41-291`），稠密 LU 求解。
- **散点曲面拟合**：RANSAC（硬阈 50 mm）+ PCA 平面或**强制竖直 `+Z` 轴**的代数 Kåsa 圆拟合（`crates/mesh-core/src/reconstruct/surface_fit/fit.rs:46-221`）+ 1D 圆均值锁相（`register.rs:18-46`）+ 理想图元重采样（丢弃 50 mm 内所有真实物理形变）。
- **多源融合**：`crates/mesh-core/src/fuse.rs:53-151` 仅为**无权重、无外点剔除**的全局 Umeyama/Kabsch 刚体对齐。
- **不确定度与 UV**：`uncertainty.rs` 在重建期零传播；`uv.rs:12-35` 为均匀箱体索引 UV；`crates/mesh-app/src/ndisplay.rs:616-627` 仅输出 `"type": "simple"` 平面策略且 `outputRemap` 关闭，未导出 `mesh`/MPCDI。

#### 与行业 SOTA 的差距
1. **IMQ RBF 弧墙坍塌**：$\varepsilon=1.5$ 在 3 箱体处核值即衰减至 0.217，锚点间剧烈回落到全局平面尾项形成“帐篷桩”并拉平圆弧，且无视 `ShapePrior` 圆滑掉 L/U 折角。**最优替代**：在物理 `(u_m, v_m)` 上对**先验残差**做**方差加权平滑薄板样条（Smoothing TPS）** $(A+\lambda W^{-1})$，用 Rippa $O(1)$ LOO 自动定 $\lambda$，折角屏沿折缝分片 $C^0$ 耦合。
2. **散点拟合应升级为几何最优 + 残差场**：坐标中心化 + **Taubin/Pratt 初值 + 几何 LM + 任意 3D 圆柱轴**；用**最大角间隙切口**支持 $>180^\circ$ 环幕、**最小外接旋转矩形**支持旋转天幕/斜墙；弧墙改弦角 $2\arcsin(\frac{w}{2R})$；叠加二阶段平滑 TPS 残差场保留真实 5–30 mm 物理形变。
3. **多源融合应升级为两阶段信息加权 + 非刚体残差融合**：RANSAC/Huber-Kabsch + 秩-2 共线门控 → 协方差加权 $\mathrm{SE}(3)$ + TPS/拉普拉斯残差吸收（或把全站仪点作为 3D GCP 注入 BA），并在 `fuse.rs` 传播 $\mathfrak{se}(3)$ 对齐参数协方差。
4. **UV 焊接与 nDisplay**：`weld.rs` 需改为 UV 感知焊接（或解耦 OBJ `f v/vt`），`run_export` 支持 `screen_mapping.json` 非均匀像素区，并将重建网格/MPCDI 接通 `ndisplay.rs`。

#### 实证破坏性 Bug（最高优先）
- [ ] **多行墙视觉顶点垂直错位 ~500 mm**：`mesh-vba/.../nominal.py:10-22` 明确规定 `row=0` 为**顶行**，但 `crates/mesh-app/src/fuse.rs:36-53` 直接拼 `row0 + dr + 1` 未做 `rows - 1 - row0` 翻转，导致任意 `rows >= 2` 墙把顶行箱体上沿与次行下沿平均在一起，破坏 `register_visual_run` 与 `run_fuse`。
- [ ] **视觉不确定度单位错 1000 倍且丢弃协方差**：`crates/mesh-app/src/visual.rs:1629,1645` 将米值 `0.005` 写入毫米单位的 `Uncertainty::Isotropic`（变成 5 µm），并丢弃 `covariance_mm2`。
- [ ] **弧长当弦长校验误杀所有 $>114.6^\circ$ 弧墙**：`crates/mesh-adapter-total-station/src/project.rs:52-56` 检查 `*radius_mm * 2.0 < total_width_mm`，拒绝跨角超过 $2\text{ rad}$ 的环幕。
- [ ] **未中心化 Kåsa 病态 & 全站仪参考系被忽略**：`surface_fit/fit.rs:200-212` 在千米级原始坐标上直接建法方程（$\kappa\propto(X_0/R)^4$）；`mesh-adapter-total-station/src/builder.rs:49-66` 忽略配置里的 3 点坐标名，导致 L 形/自定义屏旋转失配；`mesh-core/src/fuse.rs:53-120` 缺少秩-2 共线校验。

---

## 三、全仓四层系统与工程短板摸底

### 3.1 第一性原理架构评估矩阵

| 架构决策 | 合理性判定 | 核心依据 |
|---|---|---|
| Tauri 2 + Rust 核 + React 定制 Token CSS（无 Spectrum） | **合理** | 同时承载 3D 视口、WebGPU、集群表格、1:1 无边框 `PatternPlayer` 与底层 SSH/SQLite；去 Spectrum 后消灭历史 623 处 `!important`（`package.json:15-45`、`src/ui/tokens.json`、`src/windows/PatternPlayer.tsx`）。 |
| 统一 `Stage` 实体串联 `Calibrate → Output → Cache`（LAN-9） | **高度合理** | 贴合棚拍物理因果链，以稳定 `stage_id` + 机器 `uid` 替代易变 hostname/IP（`src-tauri/src/commands/stages.rs`、`src/features/led/model/output.ts:127-136`）。 |
| Workgroup SSH + stdin-JSON PS1 + `confirmed`/`dry_run` | **合理** | 匹配非域控渲染集群拓扑，`ApprovedImagePaths` 与 CLI 确认框保证现场安全可审计（`crates/cache-core/src/core/ssh.rs:538-550`、`src/ui/components/Confirm.tsx:34-63`）。 |
| CV / Ceres 求解放入独立 Sidecar（`vpcal`/`mesh-vba`） | **方向合理，双份实现过重** | 进程隔离防 C++/驱动崩主控台，但 `mesh-vba`（11,538 行）与 `vpcal` 双套视觉代码已出现 `FIX-24` 等 Bug 漂移。 |
| `tracksim` 走 Python PyInstaller `--onefile` | **偏重 / 可下沉 Rust** | FreeD/OpenTrackIO 是纯位打包 + 定时 UDP/串口，Python `--onefile` 带来 ~1s 冷启、`time.sleep` 漂移与僵尸回收复杂度（`sidecars/tracksim/src/tracksim/simulator.py:104`、`infra/clock.py:14-17`）。 |
| 扩展 `Keyer Lab` 与自研 `Color` 模块 | **需严格控速 / 延后优先** | 真机 LED 墙 + 追踪硬件 E2E 闭环（`P0-4`）未完成前分散精力风险极高。 |

### 3.2 四层核心工程风险摘要
1. **前端层（`src/`，158 文件 / 30,770 行）**：
   - 零 `ErrorBoundary`（`AppShell.tsx:107`、Three.js、WebGPU 任一异常即整窗白屏）；
   - `ar.ts:327`、`tracksim.ts:163`、`camera.ts:224,282` 先 `spawnSidecarStreaming` 后注册 `listenSidecarStream`，而 `sidecar_stream.rs` 无事件缓冲导致快退挂起；`src/main.tsx:10-13` 重载仅清理 `vpcal` 漏 `tracksim`；
   - `eslint.config.js:57` 豁免 `src/api/**` 残留 6 个僵尸文件（`uiConfig.ts:55` 仍 `Object.assign(window, ...)`）与 12 处 `any`；全前端仅 2 个测试文件（`persist.test.ts`、`gen-tokens.test.mjs`）；1,919 行 `src/api/types.ts` 纯手工同步后端 227 个 command。
2. **Rust / `src-tauri` / `voloctl`（325 文件 / 110,728 行，1,848 测试）**：
   - **P0 并发与凭据**：`crates/cache-core/src/data/connection.rs:12-17` 开 WAL **未设 `PRAGMA busy_timeout`**，且 `cache-core` 生产代码含 **138 处**（全仓 Rust 生产代码 **160 处**）`.lock().unwrap()`；Mode-B SMB 共享凭据在 `shares.rs:162`、`domain_share.rs:174`、`deploy_workflow.rs:141` 使用 **3 套互不兼容 Alias**；`secrets.rs:89-103` 无文件锁非原子写且密钥明文紧邻 `.bin`；
   - **P0 同步命令阻塞**：`src-tauri/src/` 存在 **118 个**同步 `#[tauri::command]`（含 `mesh_visual.rs:189-423` 经 `mesh-app/src/visual.rs:49-58` `block_on_future` 阻塞 12 个视觉管线命令、`sidecars.rs:207`、`vpcal_runs.rs:708,886`）；
   - **P1 边界侵蚀与安全**：`zen.rs`（3,449 行）、`pso.rs`（1,293 行）、`vpcal_runs.rs`（1,203 行）、`output.rs`（1,060 行）、`mesh_export.rs`（972 行）、`shares.rs`（785 行）、`capture_profiles.rs`（452 行）业务滞留 `src-tauri`，产生 **4 套隔离数据目录**（`com.lanbipu.uecm` / `lmt` / `volo` / `%LOCALAPPDATA%\UECM`）与 `voloctl` 大量缺口（`stages` 0/8、`vpcal_runs` 0/13、`capture_profiles` 0/5 等）；`tauri.conf.json:27` 设 `"csp": null`。
3. **Sidecars 与桥接层（`sidecars/` ~38.7k 行 + `ps-scripts/` 78 文件 / 9,242 行）**：
   - **P0 打包链路断裂**：`mesh-adapter-visual-ba/src/locate.rs:94-106` 漏查 macOS `../Resources/sidecar-vendor`；`vpcal/build_exe.sh` 漏打 `_vpcal_solver*.so` 与 `cyndilib`；`tracksim` 缺失 `build_exe.ps1` 且 `build_exe.sh` 漏打 `blender_extract.py`；`src-tauri/build.rs:11-13` 默认建空 `sidecar-vendor` 且 CI 从未执行 `build_exe.*` 与 `tauri build`；
   - **P0 进程树孤儿**：`capture_profiles.rs:66-74` 在非 Windows 上不杀进程树、`sidecar_stream.rs:316` 缺 `taskkill /T`、`src-tauri/src/lib.rs` 未挂 `RunEvent::Exit`、`tracksim/cli/main.py:305-388` 忽略 stdin EOF，`capture_profiles.rs:255,349` 用宿主 PID 命名临时探针文件致并发覆写，`mesh-adapter-visual-ba/src/sidecar.rs:158` Windows 缺 `CREATE_NO_WINDOW`。
4. **文档与工程治理**：
   - `AGENTS.md:41` 与 `package.json:11` / `CLAUDE.md:59` 矛盾；`AGENTS.md`/`CLAUDE.md`/`README.md` 仍称 `tracksim` UI 未接；未入库的 `docs/design/DESIGN.md`（橙色顶栏）与现行 Runyard 设计系统（靛蓝侧边栏）冲突；CI 仅跑 Ubuntu 24.04，缺 Windows/macOS 原生打包、`ps-scripts` 测试与 UI E2E；`VoloOutput` 强绑定预编译 Win64 UE 5.8 二进制；`scripts/verify-goal.sh:78-85` 已失效。

---

## 四、高杠杆新增功能建议

| 建议功能 | 高杠杆业务与工程价值 | 适用前提 | 成本与风险权衡 |
|---|---|---|---|
| **1. `voloctl stage check` 一键开拍前体检与脱敏诊断包** | 收敛 `Overview`、`health_check`、`pso_config_preflight`、`output_status` 与 `vpcal` 探针为单条 CLI + GUI 一键体检，排障从小时级压到分钟级。 | `src-tauri` 业务下沉至 `mesh-app`/`cache-core`；Mode-B 凭据 Alias 统一。 | **低-中成本**；诊断包必须严格脱敏 `SecretStore`、SSH 私钥与机器密码。 |
| **2. 离线 Stage 数字孪生与 `sim2real` 回归流水线** | 串联 `tracksim` + `vpcal synthetic` + `PatternPlayer` + `golden-ue58-two-node.ndisplay`，无真机即可在 CI 跑通“投图→采集→BA→nDisplay”全链路回归。 | 修 `FIX-24`、`sidecar_stream` 竞态并沉淀 2–3 组真值离线标定数据集。 | **中成本**；不可替代真机 LED 莫尔纹、PWM 与 Genlock 物理实测。 |
| **3. Render Cluster 配置漂移巡检（Node Fingerprint Diff）** | 基于 `machine_uid` 与 `autoPatrol` 自动比对同 Stage 节点 GPU 驱动、Windows DPI 缩放（须 100%）、UE/Plugin 版本、SMB 与时钟偏差，拦截单机掉队。 | 修 SQLite `busy_timeout` 与 `ssh.rs` 非阻塞化。 | **低-中成本**；须区分不可变基线与动态指标防止告警噪音。 |
| **4. 基于 `schemars` 的 Rust → TS / CLI 契约单源生成** | 复用仓库已引入的 `schemars::JsonSchema` 替换手写 1,919 行 `src/api/types.ts`，根治 227 个 IPC 契约静默漂移。 | 统一 `VoloError` 与强类型 DTO（消除裸 `serde_json::Value`）。 | **低成本高回报**；需兼容 `ProjectDir.Path` 等历史序列化例外。 |
| **5. `VoloOutput` 跨 UE 版本解耦与节点自检适配** | 摆脱预编译 Win64 UE 5.8 `.dll` 绑定，改为“插件源码随包校验/按需编译 + 纯 nDisplay JSON/OSC 降级通道”，提升跨影棚交付存活率。 | 明确影棚 VS Toolchain 边界，保留纯配置保底路径。 | **中-高成本**；纯配置降级牺牲部分动态序列能力，但远胜链路不可用。 |

---

## 五、统一整改优先级路线图

### P0：立即止血（影响真机正确性与发布稳定性）
- [ ] **数学与坐标正确性修复**
  - 修复 `crates/mesh-app/src/fuse.rs:50-53` `row0` 顶底翻转、`crates/mesh-app/src/visual.rs:1629` 1000× 单位 Bug、`crates/mesh-adapter-total-station/src/project.rs:52-56` 弧长校验、`surface_fit/fit.rs:200-212` Kåsa 坐标中心化。
  - 修复 `sidecars/vpcal/src/vpcal/io/export/opentrackio.py:83` 切向畸变 `/ F`、`:199-201` 及 `ndisplay.py:72-73` OpenCV 相机轴系转换、`vpcal_solver/solver.cpp:134-136` 协方差 `* 2.0`、`fixed_observation.py:417-421,928-935` 手性翻转与 Hessian/方差缩放、`pipeline.py:865` `"auto"` 崩溃。
  - 修复 `sl_decode.py:219-220` 10-bit 阈值、`vpqsp_layout.py:209-210` 半像素偏置、`vpcal/core/simulator.py:418-430` `mpc>=10` 重叠及 `vpcal/core/detector.py:68-76` 同步 `FIX-24`。
  - 修复 Keyer `composite.wgsl` 缺 OETF、`plate_ema.wgsl:13`、`matte_post.wgsl` 过时邻域与玻璃破坏、`metrics.ts:49` Float32 比较 Bug（避免基准误导）。
- [ ] **数据并发、流式竞态与发布底座加固**
  - `cache-core/src/data/connection.rs` 加 `PRAGMA busy_timeout = 5000;`；统一 Mode-B SecretStore Alias；`secrets.rs` 加文件锁与原子写。
  - `mesh_visual.rs:189-423`、`sidecars.rs:207` 等阻塞同步命令转 `async` + `spawn_blocking`；修复 `sidecarStream.ts` 先启动后监听竞态；补 `AppShell`/`Viewport`/`Keyer` `ErrorBoundary` 与 `main.tsx` 的 `tracksim` 清理。
  - PyInstaller 由 `--onefile` 迁 `--onedir`，补齐 `locate.rs` macOS 资源路径、`CREATE_NO_WINDOW`、全平台进程组回收 + `RunEvent::Exit`、`tracksim` stdin-EOF、`vpcal/build_exe.sh` 与 `tracksim/build_exe.ps1`，CI 接入 Windows + macOS 打包冒烟。

### P1：高 ROI 算法升级与架构收敛（1–2 个迭代）
- [ ] **镜头与标定升级**：落地 2D Focus×Zoom 样条 LUT + ST-Map 导出；将 QLE 与鲁棒损失收口到 C++ Ceres；时延估计补滚动快门行时间项。
- [ ] **视觉重建与曲面升级**：结构光升级为互补格雷码 + 相移（或先补平台多帧中值 + 黑帧差分）；VP-QSP 升级 BCH(36,24) + 4 角点/椭圆偏心校正；BA 加入软内参联合精修与相邻箱体接缝连续性约束；曲面拟合改先验残差加权平滑 TPS + Taubin/LM 任意轴柱面；全站仪融合改 RANSAC/Huber + 协方差加权 $\mathrm{SE}(3)$ + TPS 残差场。
- [ ] **架构与治理收口**：抽空 `src-tauri` 业务逻辑至 `mesh-app`/`cache-core`；统一 4 套数据目录、`VoloError` 与 `voloctl` 契约；撤销 `eslint.config.js:57` 对 `src/api/**` 豁免并补前端模型单测；配置明确 Tauri CSP；同步 `AGENTS.md`/`CLAUDE.md`/`remediation-backlog.md`/`scripts/verify-goal.sh`。

### 战略取舍（范围控制）
- ⛔ **完成真实 LED 墙 + 追踪硬件 + DeckLink E2E 闭环（`P0-4`）之前**，冻结 `Keyer Lab` 深度算法扩建与 `Color` 新模块启动；未来若确需产品化实时抠像，应直接转向 **ACEScg 3D 色域键 + 阴影通道 + Additive Keyer（或传统色键 + 轻量神经不确定带 Matting 混合架构）**，而非在 SDR 1D Vlahos 管线上继续修修补补。
