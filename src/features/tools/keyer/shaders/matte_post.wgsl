// Matte v2：soft/core 双分支、可选 despot、固定 1px taps、motion-adaptive feather、TAA 邻域钳制。
// HLSL/Unreal 移植：rg16f matteRaw 的 r=soft/g=raw；9-tap 中值网络避免动态数组导致 Metal GPR 溢出。
struct Params {
  keyColor: vec3f, balance: f32, blackClip: f32, whiteClip: f32, softness: f32, shrink: f32,
  feather: f32, despillStrength: f32, despillBalance: f32, lumaRestore: f32,
  denoise: f32, matteStab: f32, plateMode: f32, viewMode: f32, wipe: f32, _p0: f32, _p1: f32, _p2: f32,
};
@group(0) @binding(0) var samp: sampler;
@group(0) @binding(1) var matteRaw: texture_2d<f32>;
@group(0) @binding(2) var matteHist: texture_2d<f32>;
@group(0) @binding(3) var dnTex: texture_2d<f32>;
@group(0) @binding(4) var<uniform> P: Params;
fn mn2(a: ptr<function, f32>, b: ptr<function, f32>) {
  let lo = min(*a, *b); let hi = max(*a, *b); *a = lo; *b = hi;
}
fn hardClip(raw: f32) -> f32 {
  return clamp((raw - max(P.blackClip * 2.0, 0.03)) / max(0.72 - P.blackClip * 2.0, 1e-4), 0.0, 1.0);
}
struct FsOut { @location(0) m: vec4f, @location(1) hist: vec4f };
@fragment fn fs(@location(0) uv: vec2f) -> FsOut {
  let px = 1.0 / vec2f(textureDimensions(matteRaw));
  // Single 9-tap fetch of matteRaw.rg (r=soft, g=raw) — cuts texture fetches from 19 to 9.
  let s0 = textureSampleLevel(matteRaw, samp, uv + vec2f(-1.0, -1.0) * px, 0.0).rg;
  let s1 = textureSampleLevel(matteRaw, samp, uv + vec2f( 0.0, -1.0) * px, 0.0).rg;
  let s2 = textureSampleLevel(matteRaw, samp, uv + vec2f( 1.0, -1.0) * px, 0.0).rg;
  let s3 = textureSampleLevel(matteRaw, samp, uv + vec2f(-1.0,  0.0) * px, 0.0).rg;
  let s4 = textureSampleLevel(matteRaw, samp, uv, 0.0).rg;
  let s5 = textureSampleLevel(matteRaw, samp, uv + vec2f( 1.0,  0.0) * px, 0.0).rg;
  let s6 = textureSampleLevel(matteRaw, samp, uv + vec2f(-1.0,  1.0) * px, 0.0).rg;
  let s7 = textureSampleLevel(matteRaw, samp, uv + vec2f( 0.0,  1.0) * px, 0.0).rg;
  let s8 = textureSampleLevel(matteRaw, samp, uv + vec2f( 1.0,  1.0) * px, 0.0).rg;
  var v0 = s0.r; var v1 = s1.r; var v2 = s2.r;
  var v3 = s3.r; var v4 = s4.r; var v5 = s5.r;
  var v6 = s6.r; var v7 = s7.r; var v8 = s8.r;
  let mn = min(min(min(min(v0, v1), min(v2, v3)), min(min(v4, v5), min(v6, v7))), v8);
  let mx = max(max(max(max(v0, v1), max(v2, v3)), max(max(v4, v5), max(v6, v7))), v8);
  let gaussian = (v0 + 2.0*v1 + v2 + 2.0*v3 + 4.0*v4 + 2.0*v5 + v6 + 2.0*v7 + v8) / 16.0;
  mn2(&v1, &v2); mn2(&v4, &v5); mn2(&v7, &v8);
  mn2(&v0, &v1); mn2(&v3, &v4); mn2(&v6, &v7);
  mn2(&v1, &v2); mn2(&v4, &v5); mn2(&v7, &v8);
  mn2(&v0, &v3); mn2(&v5, &v8); mn2(&v4, &v7);
  mn2(&v3, &v6); mn2(&v1, &v4); mn2(&v2, &v5);
  mn2(&v4, &v7); mn2(&v4, &v2); mn2(&v6, &v4); mn2(&v4, &v2);
  let soft = mix(s4.r, v4, clamp(P._p0, 0.0, 1.0));
  let motion = textureSampleLevel(dnTex, samp, uv, 0.0).a;
  let rawMin = min(min(min(min(s4.g, s3.g), min(s5.g, s1.g)), min(min(s7.g, s0.g), min(s2.g, s6.g))), s8.g);
  let core = hardClip(rawMin) * (1.0 - motion);
  var a = max(soft, core);
  // Protect core-filled interiors from shrink > 0 punching holes while still
  // eroding soft/boundary pixels; dilate (shrink < 0) and TAA upper bound
  // include center `a` so core-filled steady-state pixels are a fixed point.
  let erodeTarget = max(mn, core);
  let mxEff = max(mx, a);
  a = select(a, mix(a, erodeTarget, clamp(P.shrink, 0.0, 3.0) / 3.0), P.shrink > 0.0);
  a = select(a, mix(a, mxEff, clamp(-P.shrink, 0.0, 3.0) / 3.0), P.shrink < 0.0);
  let feather = clamp(P.feather + motion * 0.75, 0.0, 1.5);
  a = mix(a, gaussian, feather * 0.5);
  let hist = textureSampleLevel(matteHist, samp, uv, 0.0).r;
  let histClamped = clamp(hist, mn, mxEff);
  a = mix(a, histClamped, P.matteStab * 0.65 * (1.0 - motion));
  var out: FsOut;
  out.m = vec4f(clamp(a, 0.0, 1.0), 0.0, 0.0, 1.0);
  out.hist = out.m;
  return out;
}
