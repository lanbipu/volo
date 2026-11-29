// Dynamic plate EMA：覆盖率 + 逐像素有效掩码门控冻结 + 平滑变化自适应更新；候选/history 均为半分辨率 RGBA16F。
// HLSL/Unreal 移植：coverageTex 最粗级为 1x1；maskTex 为半分辨率实测有效掩码；history.a=0 表示未初始化。
@group(0) @binding(0) var samp: sampler;
@group(0) @binding(1) var candidateTex: texture_2d<f32>;
@group(0) @binding(2) var historyTex: texture_2d<f32>;
@group(0) @binding(3) var coverageTex: texture_2d<f32>;
@group(0) @binding(4) var maskTex: texture_2d<f32>;
@fragment fn fs(@location(0) uv: vec2f) -> @location(0) vec4f {
  let candidate = textureSampleLevel(candidateTex, samp, uv, 0.0).rgb;
  let historySample = textureSampleLevel(historyTex, samp, uv, 0.0);
  let history = historySample.rgb;
  let initialized = historySample.a >= 0.5;
  let coverage = textureSampleLevel(coverageTex, samp, vec2f(0.5), 0.0).a;
  let valid = textureSampleLevel(maskTex, samp, uv, 0.0).a;
  let relativeChange = distance(candidate, history) / (dot(abs(candidate), vec3f(0.3333)) + 0.05);
  // 连续自适应速率：0.01..0.08 平滑过渡到快速跟随，兼顾镜头平移响应与低噪平滑（无死分支跳变）。
  let baseRate = clamp(0.08 + relativeChange * 4.0, 0.08, 0.25);
  let movingRate = mix(baseRate, 1.0, smoothstep(0.01, 0.08, relativeChange));
  // 仅当全图绿幕覆盖足够（>=0.08）时才允许初始化或更新；前景遮挡区（valid < 0.5）保留历史真值。
  let hasCoverage = coverage >= 0.08;
  let canUpdate = hasCoverage && valid >= 0.5;
  let rate = select(select(0.0, 1.0, hasCoverage), select(0.0, movingRate, canUpdate), initialized);
  let outInit = select(select(0.0, 1.0, hasCoverage), 1.0, initialized);
  return vec4f(mix(history, candidate, rate), outInit);
}
