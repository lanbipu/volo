use nalgebra::{Matrix3, Vector2, Vector3};

/// inlier 判定阈值（米）。与 geometric_naming 的 50mm 同量级。
pub const INLIER_THRESH_M: f64 = 0.050;
const RANSAC_ITERS: usize = 2000;

/// 确定性线性同余伪随机（避免引入 rand 依赖；固定种子 → 测试可复现）。
pub(crate) struct Lcg(u64);
impl Lcg {
    pub(crate) fn new(seed: u64) -> Self {
        Lcg(seed.max(1))
    }
    pub(crate) fn next_usize(&mut self, bound: usize) -> usize {
        self.0 = self
            .0
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        ((self.0 >> 33) as usize) % bound.max(1)
    }
}

pub struct PlaneFit {
    pub normal: Vector3<f64>,
    pub centroid: Vector3<f64>,
    pub inliers: Vec<usize>,
    pub outliers: Vec<usize>,
}

pub(crate) fn pick3(rng: &mut Lcg, n: usize) -> Option<(usize, usize, usize)> {
    if n < 3 {
        return None;
    }
    let a = rng.next_usize(n);
    let mut b = rng.next_usize(n);
    while b == a {
        b = rng.next_usize(n);
    }
    let mut c = rng.next_usize(n);
    while c == a || c == b {
        c = rng.next_usize(n);
    }
    Some((a, b, c))
}

/// RANSAC 平面拟合：取 3 点定候选平面，统计 inlier，取最优后用 PCA 精修法向。
pub fn fit_plane(pts: &[Vector3<f64>]) -> Option<PlaneFit> {
    if pts.len() < 3 {
        return None;
    }
    let mut rng = Lcg::new(0x5EED);
    let mut best: Vec<usize> = vec![];
    for _ in 0..RANSAC_ITERS {
        let Some((a, b, c)) = pick3(&mut rng, pts.len()) else {
            break;
        };
        let n = (pts[b] - pts[a]).cross(&(pts[c] - pts[a]));
        if n.norm() < 1e-9 {
            continue;
        }
        let n = n.normalize();
        let d = n.dot(&pts[a]);
        let inliers: Vec<usize> = (0..pts.len())
            .filter(|&i| (n.dot(&pts[i]) - d).abs() < INLIER_THRESH_M)
            .collect();
        if inliers.len() > best.len() {
            best = inliers;
        }
    }
    if best.len() < 3 {
        return None;
    }
    let mut centroid =
        best.iter().map(|&i| pts[i]).sum::<Vector3<f64>>() / best.len() as f64;
    let mut normal = pca_smallest_axis(pts, &best, centroid);
    // One-step IRLS: re-classify inliers/outliers against the PCA-refined plane
    // and refit once, guarded against collapsing RANSAC consensus.
    let inliers: Vec<usize> = (0..pts.len())
        .filter(|&i| normal.dot(&(pts[i] - centroid)).abs() < INLIER_THRESH_M)
        .collect();
    let final_inliers = if inliers.len() >= (best.len() / 2).max(3) {
        centroid = inliers.iter().map(|&i| pts[i]).sum::<Vector3<f64>>() / inliers.len() as f64;
        normal = pca_smallest_axis(pts, &inliers, centroid);
        inliers
    } else {
        best
    };
    let inlier_set: std::collections::HashSet<usize> = final_inliers.iter().copied().collect();
    let outliers = (0..pts.len()).filter(|i| !inlier_set.contains(i)).collect();
    Some(PlaneFit {
        normal,
        centroid,
        inliers: final_inliers,
        outliers,
    })
}

/// 协方差矩阵最小特征向量 = 平面法向。
// 假设 inlier>=3 且非全共线；共线时协方差秩为 1、最小特征向量不稳定，但 RANSAC 候选阶段已用叉积滤掉共线三点。
fn pca_smallest_axis(
    pts: &[Vector3<f64>],
    idx: &[usize],
    centroid: Vector3<f64>,
) -> Vector3<f64> {
    let mut cov = Matrix3::zeros();
    for &i in idx {
        let d = pts[i] - centroid;
        cov += d * d.transpose();
    }
    let eig = cov.symmetric_eigen();
    let mut min_k = 0;
    for k in 1..3 {
        if eig.eigenvalues[k] < eig.eigenvalues[min_k] {
            min_k = k;
        }
    }
    eig.eigenvectors.column(min_k).normalize().into()
}

pub struct CylinderFit {
    pub axis: Vector3<f64>,
    pub center_xy: Vector2<f64>,
    pub radius_m: f64,
    pub inliers: Vec<usize>,
    pub outliers: Vec<usize>,
}

/// 第一版：固定竖直轴，把点投到水平面跑 RANSAC 圆拟合（Kåsa 代数法精修）。
///
/// FIX-12 ③ 文档化限制：轴向硬编码 +Z（竖直）、inlier 带固定
/// [`INLIER_THRESH_M`]（50mm）。倾斜安装的弧屏会让半径/圆心系统性偏置——
/// 调用方必须用 [`cylinder_tilt_deg`] 做倾斜检测并拒绝（surface_fit/mod.rs
/// 已接）。轴自由化（全 3D 圆柱拟合）留待真实需求出现再做。
pub fn fit_cylinder(pts: &[Vector3<f64>]) -> Option<CylinderFit> {
    if pts.len() < 3 {
        return None;
    }
    let xy: Vec<Vector2<f64>> = pts.iter().map(|p| Vector2::new(p.x, p.y)).collect();
    let mut rng = Lcg::new(0xC0FFEE);
    let mut best: Vec<usize> = vec![];
    for _ in 0..RANSAC_ITERS {
        let Some((a, b, c)) = pick3(&mut rng, xy.len()) else {
            break;
        };
        let Some((cc, r)) = circle_from_3(xy[a], xy[b], xy[c]) else {
            continue;
        };
        let inliers: Vec<usize> = (0..xy.len())
            .filter(|&i| ((xy[i] - cc).norm() - r).abs() < INLIER_THRESH_M)
            .collect();
        if inliers.len() > best.len() {
            best = inliers;
        }
    }
    if best.len() < 3 {
        return None;
    }
    let (mut center_xy, mut radius_m) = kasa_circle(&xy, &best)?;
    // One-step IRLS: re-classify inliers/outliers against the refined circle and
    // refit once, guarded against collapsing consensus on noisy short arcs.
    let refined_inliers: Vec<usize> = (0..xy.len())
        .filter(|&i| {
            pts[i].x.is_finite()
                && pts[i].y.is_finite()
                && pts[i].z.is_finite()
                && ((xy[i] - center_xy).norm() - radius_m).abs() < INLIER_THRESH_M
        })
        .collect();
    let final_inliers = if refined_inliers.len() >= (best.len() / 2).max(3) {
        if let Some((c2, r2)) = kasa_circle(&xy, &refined_inliers) {
            center_xy = c2;
            radius_m = r2;
            refined_inliers
        } else {
            best
        }
    } else {
        best
    };
    let inlier_set: std::collections::HashSet<usize> = final_inliers.iter().copied().collect();
    let outliers = (0..pts.len()).filter(|i| !inlier_set.contains(i)).collect();
    Some(CylinderFit {
        axis: Vector3::new(0.0, 0.0, 1.0),
        center_xy,
        radius_m,
        inliers: final_inliers,
        outliers,
    })
}

/// FIX-12 ③: 竖直轴假设的倾斜检测。把 inlier 按 z 分上下两半，各自
/// Kåsa 拟圆比较圆心：真实轴倾斜 α 时两半圆心沿倾斜方向错开 ≈ α·Δz̄。
/// 若 >=50% 点集中在同一底行导致中位数切分使下半为空，先尝试反转等号
/// (`<= z_med` / `> z_med`)，仍不足再回退到中位高度 `(z_min + z_max) / 2` 分层。
pub fn cylinder_tilt_deg(pts: &[Vector3<f64>], fit: &CylinderFit) -> Option<f64> {
    let finite_inliers: Vec<usize> = fit
        .inliers
        .iter()
        .copied()
        .filter(|&i| pts[i].x.is_finite() && pts[i].y.is_finite() && pts[i].z.is_finite())
        .collect();
    if finite_inliers.len() < 6 {
        return None;
    }
    let mut zs: Vec<f64> = finite_inliers.iter().map(|&i| pts[i].z).collect();
    zs.sort_by(|a, b| a.total_cmp(b));
    let z_med = zs[zs.len() / 2];
    let xy: Vec<Vector2<f64>> = pts.iter().map(|p| Vector2::new(p.x, p.y)).collect();
    let mut low: Vec<usize> = finite_inliers.iter().copied().filter(|&i| pts[i].z < z_med).collect();
    let mut high: Vec<usize> = finite_inliers.iter().copied().filter(|&i| pts[i].z >= z_med).collect();
    if low.len() < 3 || high.len() < 3 {
        let low_le: Vec<usize> = finite_inliers.iter().copied().filter(|&i| pts[i].z <= z_med).collect();
        let high_gt: Vec<usize> = finite_inliers.iter().copied().filter(|&i| pts[i].z > z_med).collect();
        if low_le.len() >= 3 && high_gt.len() >= 3 {
            low = low_le;
            high = high_gt;
        } else {
            let z_mid = 0.5 * (zs[0] + zs[zs.len() - 1]);
            low = finite_inliers.iter().copied().filter(|&i| pts[i].z <= z_mid).collect();
            high = finite_inliers.iter().copied().filter(|&i| pts[i].z > z_mid).collect();
            if low.len() < 3 || high.len() < 3 {
                return None;
            }
        }
    }
    let (c_low, _) = kasa_circle(&xy, &low)?;
    let (c_high, _) = kasa_circle(&xy, &high)?;
    let z_low = low.iter().map(|&i| pts[i].z).sum::<f64>() / low.len() as f64;
    let z_high = high.iter().map(|&i| pts[i].z).sum::<f64>() / high.len() as f64;
    let dz = (z_high - z_low).abs();
    if !dz.is_finite() || dz < 0.2 {
        return None;
    }
    let dc = (c_high - c_low).norm();
    if !dc.is_finite() {
        return None;
    }
    Some((dc / dz).atan().to_degrees())
}

/// 三点定圆（外接圆），先平移至局部坐标原点以消除大坐标相消误差。共线返回 None。
fn circle_from_3(a: Vector2<f64>, b: Vector2<f64>, c: Vector2<f64>) -> Option<(Vector2<f64>, f64)> {
    let bp = b - a;
    let cp = c - a;
    let d = 2.0 * (bp.x * cp.y - bp.y * cp.x);
    if d.abs() < 1e-12 {
        return None;
    }
    let b2 = bp.norm_squared();
    let c2 = cp.norm_squared();
    let ux = (b2 * cp.y - c2 * bp.y) / d;
    let uy = (c2 * bp.x - b2 * cp.x) / d;
    let rel = Vector2::new(ux, uy);
    let r = rel.norm();
    if !r.is_finite() {
        return None;
    }
    Some((a + rel, r))
}

/// 质心中心化 Kåsa 代数最小二乘圆拟合：解 D x' + E y' + F = -(x'²+y'²)。
/// 先减去 2D 质心以消除千米级全站仪坐标导致的法方程病态（κ ∝ (X0/R)^4）。
fn kasa_circle(xy: &[Vector2<f64>], idx: &[usize]) -> Option<(Vector2<f64>, f64)> {
    if idx.len() < 3 {
        return None;
    }
    let n = idx.len() as f64;
    let mean = idx.iter().map(|&i| xy[i]).sum::<Vector2<f64>>() / n;
    let (mut sx, mut sy, mut sxx, mut syy, mut sxy) = (0.0, 0.0, 0.0, 0.0, 0.0);
    let (mut sxz, mut syz, mut sz) = (0.0, 0.0, 0.0);
    for &i in idx {
        let x = xy[i].x - mean.x;
        let y = xy[i].y - mean.y;
        let z = -(x * x + y * y);
        sx += x; sy += y; sxx += x * x; syy += y * y; sxy += x * y;
        sxz += x * z; syz += y * z; sz += z;
    }
    // Reject near-collinear 2D projections before LU solve (nalgebra LU only
    // catches exact 0 pivots, so ~1e-15 noise on collinear points produces 1e12 m centers).
    let det2 = sxx * syy - sxy * sxy;
    let tr = sxx + syy;
    if !det2.is_finite() || !tr.is_finite() || tr <= 1e-12 || det2 <= 1e-12 * tr * tr {
        return None;
    }
    let m = Matrix3::new(sxx, sxy, sx, sxy, syy, sy, sx, sy, n);
    let rhs = Vector3::new(sxz, syz, sz);
    let sol = m.lu().solve(&rhs)?;
    let (dd, ee, ff) = (sol[0], sol[1], sol[2]);
    let cx = -dd / 2.0;
    let cy = -ee / 2.0;
    let r2 = cx * cx + cy * cy - ff;
    if !r2.is_finite() || r2 <= 1e-12 {
        return None;
    }
    let r = r2.sqrt();
    let center_x = cx + mean.x;
    let center_y = cy + mean.y;
    if !r.is_finite() || !center_x.is_finite() || !center_y.is_finite() {
        return None;
    }
    Some((Vector2::new(center_x, center_y), r))
}

#[cfg(test)]
mod tests {
    use super::*;
    use nalgebra::Vector3;

    fn cylinder_arc_with_outliers() -> Vec<Vector3<f64>> {
        let mut v = vec![];
        let r = 9.5_f64;
        let (cx, cy) = (1.0_f64, 0.5_f64);
        for k in 0..40 {
            let t = -80.0_f64.to_radians() + (160.0_f64.to_radians()) * (k as f64 / 39.0);
            for &z in &[2.0_f64, 4.0_f64] {
                v.push(Vector3::new(cx + r * t.cos(), cy + r * t.sin(), z));
            }
        }
        v.push(Vector3::new(cx + 0.2, cy, 3.0));
        v.push(Vector3::new(cx + 20.0, cy, 3.0));
        v
    }

    #[test]
    fn fit_cylinder_recovers_radius_and_drops_outliers() {
        let pts = cylinder_arc_with_outliers();
        let fit = fit_cylinder(&pts).expect("should fit");
        assert!((fit.radius_m - 9.5).abs() < 0.05, "radius={}", fit.radius_m);
        assert_eq!(fit.outliers.len(), 2);
        assert!(fit.axis.z.abs() > 0.99);
    }

    fn plane_grid_with_outliers() -> Vec<Vector3<f64>> {
        let mut v = vec![];
        for i in 0..5 {
            for j in 0..5 {
                v.push(Vector3::new(i as f64 * 0.5, j as f64 * 0.5, 2.0));
            }
        }
        v.push(Vector3::new(1.0, 1.0, 3.0));
        v.push(Vector3::new(0.5, 0.5, 0.5));
        v.push(Vector3::new(2.0, 0.0, 5.0));
        v
    }

    #[test]
    fn fit_plane_recovers_normal_and_drops_outliers() {
        let pts = plane_grid_with_outliers();
        let fit = fit_plane(&pts).expect("should fit");
        assert!(fit.normal.z.abs() > 0.99, "normal={:?}", fit.normal);
        assert_eq!(fit.inliers.len(), 25);
        assert_eq!(fit.outliers.len(), 3);
    }

    #[test]
    fn fit_cylinder_accurate_under_kilometer_total_station_offset() {
        // Survey coordinates shifted by (+10000m, +20000m) — uncentered Kåsa
        // normal equations suffer κ ∝ (X0/R)^4 catastrophic cancellation.
        let offset = Vector3::new(10_000.0, 20_000.0, 500.0);
        let pts: Vec<Vector3<f64>> = cylinder_arc_with_outliers()
            .into_iter()
            .map(|p| p + offset)
            .collect();
        let fit = fit_cylinder(&pts).expect("should fit shifted cylinder");
        assert!(
            (fit.radius_m - 9.5).abs() < 1e-3,
            "shifted radius={} expected 9.5",
            fit.radius_m
        );
        assert!(
            (fit.center_xy - Vector2::new(10_001.0, 20_000.5)).norm() < 1e-3,
            "shifted center={:?}",
            fit.center_xy
        );
        assert_eq!(fit.outliers.len(), 2);
    }

    #[test]
    fn cylinder_tilt_handles_bottom_heavy_z_distribution() {
        // 60% of points sit at the exact bottom z=1.0, 40% at z=4.0 with a 3° tilt.
        // Previously `pts[i].z < z_med` left `low` empty and returned None.
        let r = 8.0_f64;
        let tilt_rad = 3.0_f64.to_radians();
        let mut pts = Vec::new();
        for k in 0..12 {
            let t = -50.0_f64.to_radians() + 100.0_f64.to_radians() * (k as f64 / 11.0);
            pts.push(Vector3::new(r * t.cos(), r * t.sin(), 1.0));
        }
        for k in 0..8 {
            let t = -50.0_f64.to_radians() + 100.0_f64.to_radians() * (k as f64 / 7.0);
            let dz = 3.0;
            pts.push(Vector3::new(
                r * t.cos() + dz * tilt_rad.tan(),
                r * t.sin(),
                1.0 + dz,
            ));
        }
        let fit = CylinderFit {
            axis: Vector3::new(0.0, 0.0, 1.0),
            center_xy: Vector2::zeros(),
            radius_m: r,
            inliers: (0..pts.len()).collect(),
            outliers: vec![],
        };
        let deg = cylinder_tilt_deg(&pts, &fit).expect("must detect tilt with bottom-heavy z");
        assert!((deg - 3.0).abs() < 0.2, "got tilt={deg}°");
    }
}
