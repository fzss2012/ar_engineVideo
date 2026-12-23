"""用项目既有的单帧夹具检查严格校验的边界。仅在临时目录生成测试包。"""
import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="ar_engineVideo 项目根目录")
    scripts = parser.parse_args().project.resolve() / "scripts"
    sys.path.insert(0, str(scripts))
    from test_validate_capture import make_bundle, write_frames, write_json

    cases = ("control", "jpeg_header_only", "png_header_only", "empty_fields", "bad_last_row",
             "no_translation", "duplicate_observation", "summary_conflict", "depth_plus_1s", "aborted")
    for case in cases:
        with TemporaryDirectory(prefix="ar_bundle_check_") as temp:
            bundle = make_bundle(Path(temp), with_depth=case in ("png_header_only", "depth_plus_1s"))
            mp, fp = bundle / "manifest.json", bundle / "frames.jsonl"
            manifest = json.loads(mp.read_text(encoding="utf-8"))
            frame = json.loads(fp.read_text(encoding="utf-8"))
            rows = [frame]
            if case == "jpeg_header_only":
                path = bundle / frame["image_path"]
                path.write_bytes(path.read_bytes()[:180])
            elif case == "png_header_only":
                path = bundle / frame["depth_path"]
                path.write_bytes(path.read_bytes()[:33])
            elif case == "empty_fields":
                for field in ("intrinsics", "tracking", "pose", "quality", "motion_quality"):
                    frame[field] = {}
            elif case == "bad_last_row":
                frame["pose_c2w_gl"]["matrix_4x4"][3] = [0, 0, 0, 0]
            elif case == "no_translation":
                del frame["pose_c2w_gl"]["t_xyz"]
            elif case == "duplicate_observation":
                rows.append(copy.deepcopy(frame))
                rows[-1]["frame_id"] = 1
                manifest["num_frames"] = manifest["capture_stats"]["frames"] = 2
            elif case == "summary_conflict":
                manifest["capture_stats"].update(tracking_pauses=4, sharpness_pass_rate=0.0)
                manifest["quality_summary"]["coverage"]["azimuth_deg"] = 0.0
            elif case == "depth_plus_1s":
                frame["depth_timestamp_ns"] = frame["timestamp_ns"] + 1_000_000_000
            elif case == "aborted":
                manifest["status"] = "aborted"
            write_json(mp, manifest)
            write_frames(fp, rows)
            run = subprocess.run([sys.executable, "-B", str(scripts / "validate_capture.py"),
                                  str(bundle), "--strict-v1-2"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
            print(f"{case:24} exit={run.returncode}  warnings={run.stdout.count('WARN ')}")
            if run.stderr:
                print(run.stderr, file=sys.stderr)
            if case == "control" and run.returncode:
                raise RuntimeError("Control rejected, update the fixture before interpreting the probes")
    # 本程序报告逐例退出码，用于审查。是否满足入训条件应由独立的质量验收决定。


if __name__ == "__main__":
    main()
