"""Exercise the installed worker and FFmpeg without accessing network or user data."""
import json
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from desktop.app.config import DATA, FFMPEG, FFPROBE
from desktop.app.publish import publish
from desktop.app.repository import Repository, uid
from desktop.app.worker_host import NO_WINDOW, WorkerHost
from shared.engine.download import digest
from shared.engine.probe import probe


def fixtures(folder):
    def make(name, args):
        path = folder / name
        subprocess.run([str(FFMPEG), "-nostdin", "-v", "error", "-n", *args, str(path)],
                       capture_output=True, check=True, timeout=60, creationflags=NO_WINDOW)
        return path

    picture = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25"]
    sound = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    second = ["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000"]
    common = ["-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2"]
    horizontal = make("horizontal.mp4", picture + sound + common)
    rotated = make("rotated.mp4", ["-display_rotation", "90", "-i", str(horizontal), "-map", "0", "-c", "copy"])
    silent = make("silent.gif", ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12", "-t", "2", "-an"])
    dual = make("dual.mkv", picture + sound + second + ["-map", "0:v", "-map", "1:a", "-map", "2:a"] + common)
    return horizontal, rotated, silent, dual


def media(folder, report):
    work = folder / "work"
    work.mkdir()
    horizontal, rotated, silent, dual = fixtures(folder)
    horizontal_info = probe(horizontal, str(FFPROBE))
    rotated_info = probe(rotated, str(FFPROBE))
    silent_info = probe(silent, str(FFPROBE))
    dual_info = probe(dual, str(FFPROBE))
    if (horizontal_info["video"][0]["codec"] != "h264" or horizontal_info["audio"][0]["codec"] != "aac"
            or rotated_info["video"][0]["rotation"] not in (90, 270)
            or silent_info["audio"] or len(dual_info["audio"]) != 2):
        raise ValueError("fixture")
    cases = [
        ("mp4_hd", horizontal, 1, "h264", "aac", {}),
        ("mp4_chat", rotated, 2, "h264", "aac", {}),
        ("audio_mp3", dual, 1, None, "mp3", {"audioIndex": dual_info["audio"][1]["index"]}),
        ("audio_m4a", dual, 1, None, "aac", {"audioIndex": dual_info["audio"][1]["index"]}),
        ("gif_clip", silent, 1, "gif", None, {"advanced": {"durationMs": 1000, "gifWidth": 160}}),
        ("source_copy", dual, 1, "h264", "aac", {"audioIndex": dual_info["audio"][1]["index"]}),
    ]
    repo = Repository(folder / "test.sqlite3")
    host = WorkerHost()
    try:
        for name, source, channels, expected_video, expected_audio, extra in cases:
            result_row = {"preset": name, "status": "failed"}
            report["media"].append(result_row)
            before = digest(source)
            source_id = repo.submit([("local", "合成样本", str(source))], {})["sourceIds"][0]
            job = repo.enqueue(source_id, name, "convert_local", {"presetId": name})
            attempt = repo.claim(job, "converting")["attempt"]
            payload = {"operation": "convert_local", "input": str(source), "presetId": name,
                       "workDir": str(work), "ffmpeg": str(FFMPEG), "ffprobe": str(FFPROBE), **extra}
            timeout = threading.Event()
            deadline = threading.Timer(75, timeout.set)
            deadline.start()
            try:
                kind, event = host.run(job, attempt, payload, lambda *_: None, lambda: None, timeout)
            finally:
                deadline.cancel()
            if kind != "done" or event["state"] != "completed":
                result_row["error"] = event.get("code", "NO_RESULT")
                continue
            result = event["result"]
            asset = publish(repo, job, attempt, result["path"], folder / "published", name, FFPROBE, result["sha256"])
            info = probe(asset["path"], str(FFPROBE))
            video = info["video"][0] if info["video"] else {}
            audio = info["audio"][0] if info["audio"] else {}
            valid = (video.get("codec") == expected_video and audio.get("codec") == expected_audio
                     and len(info["video"]) == int(expected_video is not None)
                     and len(info["audio"]) == int(expected_audio is not None)
                     and info["durationMs"] > 0 and Path(asset["path"]).stat().st_size > 0
                     and digest(source) == before and digest(asset["path"]) == asset["sha256"])
            if name == "mp4_chat":
                valid &= video["height"] > video["width"] and video["rotation"] == 0
            if name == "gif_clip":
                valid &= video["width"] == 160 and abs(info["durationMs"] - 1000) <= 250
            result_row.update(status="passed" if valid else "failed", durationMs=info["durationMs"],
                              video=video.get("codec"), audio=audio.get("codec"), strategy=result["strategy"],
                              width=video.get("width"), height=video.get("height"), sizeBytes=asset["sizeBytes"])
    finally:
        repo.close()


def main():
    when = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    evidence = DATA / "evidence" / (when + "-" + uid()[:8])
    evidence.mkdir(parents=True)
    report = {"network": "disabled", "tests": {}, "media": []}
    try:
        for area in ("shared", "desktop"):
            suite = unittest.defaultTestLoader.discover(area + "/tests", pattern="test_*.py")
            result = unittest.TextTestRunner(verbosity=1).run(suite)
            report["tests"][area] = {"ran": result.testsRun, "failures": len(result.failures),
                                     "errors": len(result.errors), "skipped": len(result.skipped)}
        media(evidence, report)
    except (Exception, KeyboardInterrupt) as exc:
        report["errorType"] = type(exc).__name__
    passed = (not report.get("errorType") and len(report["tests"]) == 2
              and all(not (r["failures"] or r["errors"] or r["skipped"]) for r in report["tests"].values())
              and len(report["media"]) == 6 and all(r["status"] == "passed" for r in report["media"]))
    report["status"] = "passed" if passed else "failed"
    (evidence / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("验收报告", evidence / "report.json")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
