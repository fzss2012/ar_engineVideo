"""只读重放 20261211 的 v1.1 样本。输出诊断统计，不修改采集包，不推断设备标定。"""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np


def summary(values):
    return dict(zip(("p50", "p90"), np.round(np.percentile(values, [50, 90]), 5).tolist()))


def clock_test(bundle, times, poses):
    with (bundle / "imu.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    gyro = [r for r in rows if r["sensor"] == "gyro"]
    ts = np.array([int(r["timestamp_ns"]) for r in gyro], dtype=np.int64)
    omega = np.array([[float(r[k]) for k in "xyz"] for r in gyro])
    gap = int(times[0]) - int(rows[0]["timestamp_ns"])
    # 相邻姿态夹角与短窗陀螺积分模长对照。保留两种时间假设共同覆盖的完整区间。
    R = poses[:, :3, :3]
    cosine = ((R[1:] * R[:-1]).sum(axis=(1, 2)) - 1) / 2
    angles = np.arccos(np.clip(cosine, -1, 1))
    use = (times[:-1] >= max(ts[0], ts[0] + gap)) & (times[1:] <= min(ts[-1], ts[-1] + gap))
    if not np.all(np.diff(ts) > 0) or use.sum() < 3:
        raise ValueError("Expected increasing gyro samples and overlapping windows")
    dt = np.diff(ts)[:, None] * 1e-9
    cumulative = np.vstack([np.zeros(3), np.cumsum((omega[:-1] + omega[1:]) * dt / 2, axis=0)])
    result = dict(imu_rows=len(rows), gyro_rows=len(gyro), start_gap_ns=gap, windows=int(use.sum()))
    for label, offset in (("raw", 0), ("gyro_plus_start_gap", gap)):
        integral = np.stack([np.interp(times - ts[0] - offset, ts - ts[0], col)
                             for col in cumulative.T], axis=1)
        estimate = np.linalg.norm(np.diff(integral, axis=0), axis=1)[use]
        result[label] = dict(pearson=round(float(np.corrcoef(angles[use], estimate)[0, 1]), 5),
                             abs_deg=summary(np.rad2deg(np.abs(angles[use] - estimate))))
    return result


def mutual_inliers(first, second):
    # 纯图像筛选，所有相机假设共用相同内点，不用 AR 位姿选择匹配。
    p, a = first
    q, b = second
    if a is None or b is None or min(len(a), len(b)) < 12:
        return None
    def matches(u, v):
        return {(m.queryIdx, m.trainIdx) for m, n in cv2.BFMatcher().knnMatch(u, v, k=2)
                if m.distance < 0.75 * n.distance}
    pairs = sorted(matches(a, b) & {(j, i) for i, j in matches(b, a)})
    if len(pairs) < 12:
        return None
    i, j = np.asarray(pairs).T
    x, y = p[i], q[j]
    F, mask = cv2.findFundamentalMat(x, y, cv2.FM_RANSAC, 1.5, 0.999, 4000)
    if F is None or mask is None or mask.sum() < 12:
        return None
    return x[mask.ravel() > 0], y[mask.ravel() > 0]


def camera(intr, k_ccw, gl_z, distortion):
    # 旧实拍仅 1080×1440 参考网格 → 1440×1080 JPEG，不推广到其它分辨率。
    fx, fy, cx, cy = (intr[k] for k in ("fx", "fy", "cx", "cy"))
    k1, k2, k3, p1, p2 = intr["distortion_coeffs"]
    if k_ccw == 90:
        fx, fy, cx, cy = fy, fx, cy, 1079 - cx
        p1, p2 = -p2, p1
    elif k_ccw == 270:
        fx, fy, cx, cy = fy, fx, 1439 - cy, cx
        p1, p2 = p2, -p1
    K = np.array([[fx, 0., cx], [0., fy, cy], [0., 0., 1.]])
    D = np.array([k1, k2, p1, p2, k3]) if distortion else None
    c, s = np.cos(np.deg2rad(gl_z)), np.sin(np.deg2rad(gl_z))
    B = np.array([[c, -s, 0.], [s, c, 0.], [0., 0., 1.]]) @ np.diag([1., -1., -1.])
    return K, D, B


def pair_error(points, pose0, pose1, K, D, B):
    # T10 = inv(T_world_from_cam1) @ T_world_from_cam0，F 只由 AR 与相机假设计算。
    a, b = pose0[:3, :3] @ B, pose1[:3, :3] @ B
    R = b.T @ a
    x, y, z = b.T @ (pose0[:3, 3] - pose1[:3, 3])
    skew = np.array([[0., -z, y], [z, 0., -x], [-y, x, 0.]])
    inv = np.linalg.inv(K)
    F = inv.T @ skew @ R @ inv

    def homogeneous(uv):
        if D is not None:
            uv = cv2.undistortPoints(uv[:, None, :], K, D, P=K).reshape(-1, 2)
        return np.column_stack((uv, np.ones(len(uv))))
    u, v = map(homogeneous, points)
    l1, l0 = u @ F.T, v @ F
    denom = (l1[:, :2] ** 2 + l0[:, :2] ** 2).sum(axis=1)
    return float(np.median(np.abs((v * l1).sum(axis=1)) / np.sqrt(np.maximum(denom, 1e-30))))


def review(bundle):
    cv2.setNumThreads(2)
    cv2.setRNGSeed(42)
    frame_bytes = (bundle / "frames.jsonl").read_bytes()
    frames = [json.loads(line) for line in frame_bytes.splitlines() if line.strip()]
    intr = frames[0]["intrinsics"]
    if (hashlib.sha256(frame_bytes).hexdigest()[:12] != "765240df0227" or len(frames) != 73
            or intr["reference_wh"] != [1080, 1440] or any(f["intrinsics"] != intr for f in frames)):
        raise ValueError("This diagnostic is only for the original capture_object_20261211_205638")
    poses = np.array([f["pose_c2w_gl"]["matrix_4x4"] for f in frames])
    times = np.array([f["timestamp_ns"] for f in frames], dtype=np.int64)
    baselines = np.linalg.norm(np.diff(poses[:, :3, 3], axis=0), axis=1)
    sift = cv2.SIFT_create(nfeatures=1600)
    hypotheses = {f"K{k}_GL{z}_{'brown' if d else 'pinhole'}": camera(intr, k, z, d)
                  for k, z, d in [(0, 0, False), (90, 0, False), (270, 0, False),
                                  (90, 90, False), (90, 180, False), (90, 270, False),
                                  (90, 0, True), (270, 0, True), (90, 270, True)]}
    errors = {name: [] for name in hypotheses}
    sharpness, luma, support = [], [], []
    previous = None
    for i, f in enumerate(frames):
        path = (bundle / f["image_path"]).resolve()
        if not path.is_relative_to(bundle.resolve()):
            raise ValueError("Image outside sample")
        gray = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_GRAYSCALE | cv2.IMREAD_IGNORE_ORIENTATION)
        if gray is None or gray.shape != (1080, 1440):
            raise ValueError(f"Unexpected JPEG at index {i}")
        roi = np.s_[270:810:2, 360:1080:2]
        sharpness.append(cv2.Laplacian(gray, cv2.CV_64F, ksize=1)[roi].var())
        luma.append(gray[roi].mean())
        kp, desc = sift.detectAndCompute(gray, None)
        current = np.array([pt.pt for pt in kp], dtype=np.float64), desc
        if previous is not None and baselines[i - 1] >= 0.01:
            points = mutual_inliers(previous, current)
            if points is not None:
                support.append(len(points[0]))
                for name, model in hypotheses.items():
                    errors[name].append(pair_error(points, poses[i - 1], poses[i], *model))
        previous = current
    if not support:
        raise ValueError("No usable matched pairs")
    return dict(opencv=cv2.__version__, numpy=np.__version__, frames=len(frames),
                step_ms=summary(np.diff(times) * 1e-6), baseline_mm=summary(baselines * 1000),
                sharpness=summary(sharpness), below_55=int((np.array(sharpness) < 55).sum()),
                luma_jump_over_5pct=int((np.abs(np.diff(luma)) > 0.05 * np.array(luma[:-1])).sum()),
                clock=clock_test(bundle, times, poses),
                pairs_at_least_1cm=int((baselines >= 0.01).sum()), matched_pairs=len(support),
                total_inliers=sum(support), inliers_per_pair=summary(support),
                median_sqrt_sampson_px_per_pair={name: summary(vals) for name, vals in errors.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    print(json.dumps(review(parser.parse_args().bundle), indent=2, allow_nan=False))
