import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.app.publish import candidate, clean_name, publish
from desktop.app.repository import Repository
from shared.engine.download import digest


class PublishTests(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(clean_name(" .CoM1.作品. "), "_CoM1.作品")
        self.assertEqual(clean_name('片:<"段>*?'), "片___段___")
        self.assertEqual(clean_name(".."), "直存作品")
        self.assertLessEqual(len(str(candidate(Path("D:/作品"), "😀" * 300, ".mp4", 2)).encode("utf-16-le")) // 2, 240)

    @patch("desktop.app.publish.probe", return_value={"video": [{}], "audio": [], "durationMs": 1000})
    def test_publish_tweet_title_with_special_characters(self, _probe):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository(root / "test.sqlite")
            try:
                original = root / "source.mp4"
                original.write_bytes(b"fixture")
                title = '推文 #话题\n🙂 "作品"?'
                source = repo.submit([("url", "推特链接", "https://x.com/i/web/status/1")], {})["sourceIds"][0]
                job = repo.enqueue(source, "clip", "download_and_convert", {})
                attempt = repo.claim(job, "publishing")["attempt"]
                saved = publish(repo, job, attempt, original, root / "out", title, "ffprobe", digest(original))
                self.assertEqual(saved["name"], "推文 _话题_🙂 _作品__.mp4")
                self.assertEqual(Path(saved["path"]).read_bytes(), b"fixture")
                self.assertEqual(original.read_bytes(), b"fixture")
            finally:
                repo.close()

    @patch("desktop.app.publish.probe", return_value={"video": [{}], "audio": [], "durationMs": 1000})
    def test_collision_and_original(self, probe):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository(root / "test.sqlite")
            try:
                original = root / "原文件.mp4"
                original.write_bytes(b"first")
                output = root / "成品"
                output.mkdir()
                (output / "标题.mp4").write_bytes(b"keep")
                for number in (2, 3):
                    source = repo.submit([("local", "源", str(original))], {})["sourceIds"][0]
                    job = repo.enqueue(source, "clip", "convert_local", {})
                    row = repo.claim(job, "publishing")
                    asset = publish(repo, job, row["attempt"], original, output, "标题", "ffprobe", digest(original))
                    self.assertEqual(asset["name"], f"标题 ({number}).mp4")
                    self.assertEqual(Path(asset["path"]).read_bytes(), b"first")
                    self.assertEqual(repo.job(job)["state"], "completed")
                self.assertEqual(original.read_bytes(), b"first")
                self.assertEqual((output / "标题.mp4").read_bytes(), b"keep")
                self.assertEqual(len(repo.assets()), 2)
                self.assertEqual(probe.call_count, 2)
            finally:
                repo.close()
