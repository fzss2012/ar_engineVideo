"""Exercise the production writer and independently decode every committed file."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from PIL import Image

VALIDATE = Path(__file__).resolve().parents[2] / "scripts" / "validate_capture.py"
FAILURES = ("empty", "decode", "timestamp", "format", "mixed", "size", "jpeg", "rename", "journal", "manifest", "cancel")


def check(executable: Path, options: list[str], validate: bool) -> None:
    fault = options[options.index("--fault") + 1] if "--fault" in options else "none"
    orbit = "--orbit" in options
    detail = "--detail" in options
    result = subprocess.run(
        [str(executable), "--base-dir", str(executable.parent / "bundles"), *options],
        capture_output=True, text=True, timeout=30,
    )
    print(result.stdout, end="", flush=True)
    if result.returncode:
        raise RuntimeError(f"{options}: {result.stderr}")
    bundle = Path(next(line.split("=", 1)[1] for line in result.stdout.splitlines() if line.startswith("BUNDLE_PATH=")))
    manifest = json.loads((bundle / "manifest.json").read_text())
    rows = [json.loads(line) for line in (bundle / "frames.jsonl").read_text().splitlines()]
    n = len(rows)
    assert [r["frame_id"] for r in rows] == list(range(n))
    assert manifest["capture_profile"] == "single_source_v2" and not manifest["training_ready"]
    assert not manifest["point_cloud"]["present"] and not (bundle / "dense_points.ply").exists()
    depth_by_path = {row["depth_path"]: row for row in rows if row["depth_path"]}
    for row in depth_by_path.values():
        depth_intrinsics = row["depth_intrinsics"]
        assert depth_intrinsics["alignment_verified"] is False
        assert isinstance(depth_intrinsics["uniform_scale"], bool)
        if "--depth-square" in options:
            assert depth_intrinsics["uniform_scale"] is False
        else:
            assert depth_intrinsics["uniform_scale"] is True
    assert manifest["quality_summary"]["grade"] == ("A" if orbit or detail else "C")
    assert manifest["quality_summary"]["coverage_ready"] is (orbit or detail)
    assert not manifest["capture_config"]["clock_aligned"]
    assert manifest["capture_config"]["clock_offset_ns"] is None
    assert not any(p.is_file() for p in bundle.rglob("*.tmp"))
    # If *all* attempts at publishing the manifest fail, the initial recording
    # record must remain intact. HasFailed and LastError are tested in C++.
    if fault == "manifest":
        assert manifest["status"] == "recording" and n == 3
    else:
        assert manifest["status"] == ("completed" if fault == "none" else "aborted")
        assert bool(manifest["error"]) == (fault != "none")
        stats = manifest["capture_stats"]
        assert manifest["num_frames"] == n == stats["frames"]
        assert stats["frames_enqueued"] == n + stats["writer_discarded"]
        assert stats["capture_fps"] == (4 if n > 1 else 0)
        assert stats["sharpness_pass_rate"] == (1 if n else 0)
        coverage = manifest["quality_summary"]["coverage"]
        if orbit or detail:
            assert coverage["cells_hit"] == 36 and coverage["layer_masks"] == [4095, 4095, 4095]
        else:
            assert coverage["cells_hit"] == n and coverage["layer_masks"] == [(1 << n) - 1, 0, 0]
        if detail:
            assert manifest["schema_version"] == "gsplat_arengine_capture_v1.3"
            assert manifest["max_total_frames"] == 184
            phases = {p["phase"]: p for p in manifest["capture_phases"]}
            assert set(phases) == {"overall", "detail"}
            assert phases["overall"]["frames"] == 72 and phases["detail"]["frames"] == 48
            assert phases["overall"]["anchor"]["method"] == "aim_rays"
            assert phases["detail"]["anchor"]["reference_azimuth_deg"] is not None
            assert phases["detail"]["coverage"]["cells_hit"] == 16
            assert phases["detail"]["coverage"]["layer_masks"] == [255, 255]
            assert phases["detail"]["ready"] is True
            assert phases["detail"]["capture_stats"]["quality_candidates"] == 48
            assert rows[0].get("capture_phase") is None
            assert rows[72]["capture_phase"] == "detail" and rows[72]["phase_frame_id"] == 0
            assert rows[119]["phase_frame_id"] == 47
        else:
            assert manifest["schema_version"] == "gsplat_arengine_capture_v1.2"
            assert "capture_phases" not in manifest
        if rows:
            assert abs(stats["mean_luma_avg"] - sum(r["quality"]["mean_luma"] for r in rows) / n) < 0.001
    for folder, key in (("images", "image_path"), ("depth", "depth_path"), ("confidence", "confidence_path")):
        folder_rows = {bundle / row[key]: row for row in rows if row[key]}
        expected = set(folder_rows)
        assert expected == {f for f in (bundle / folder).iterdir() if f.is_file()}, folder
        for path in expected:
            with Image.open(path) as image:
                image.load()
                if folder == "images":
                    assert image.size == (1440, 1080)
                    red, green, blue = image.getpixel((16, 16))
                    assert red > green > blue, "YUV colour channel mismatch"
                else:
                    assert image.size == tuple(folder_rows[path]["depth_wh"])
                    assert image.getpixel((0, 0)) == (500 if folder == "depth" else 255)
    if fault == "none":
        assert n == (120 if detail else (72 if orbit else 3)) and not stats["writer_discarded"]
        assert stats["quality_candidates"] == n + 1 and stats["blur_rejects"] == 1
        assert abs(stats["candidate_sharpness_pass_rate"] - n / (n + 1)) <= 6e-7
        assert manifest["imu_spec"]["present"] == ("--imu" in options)
        assert stats["depth_frames"] == (3 if any(f in options for f in ("--depth", "--depth-square")) else 0)
        if validate:
            command = [sys.executable, "-B", str(VALIDATE), str(bundle), "--strict-v1-2"]
            subprocess.run(command, check=True)
            if orbit or detail:
                subprocess.run([*command, "--capture-quality"], check=True)
    elif validate:
        rejected = subprocess.run([sys.executable, "-B", str(VALIDATE), str(bundle), "--strict-v1-2"],
                                  capture_output=True, text=True)
        assert rejected.returncode != 0 and "Traceback" not in rejected.stderr, "expected a clean strict rejection"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("--suite", action="store_true")
    parser.add_argument("--skip-validate", action="store_true")
    args, options = parser.parse_known_args()
    cases = [options]
    if args.suite:
        cases = [
            [], ["--nv21", "--depth", "--imu", "--pose-rotation", "270"], ["--depth-square"],
            ["--free", "--depth-probe-fail"], ["--photo"], ["--orbit"],
            ["--detail"],
            *[["--fault", fault] for fault in FAILURES],
        ]
    for case in cases:
        print("CASE", *case, flush=True)
        check(args.executable, case, not args.skip_validate)
    print(f"PASS {len(cases)} writer case(s)")


if __name__ == "__main__":
    main()
