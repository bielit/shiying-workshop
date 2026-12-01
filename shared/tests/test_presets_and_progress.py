import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from shared.engine.errors import MediaError, describe
from shared.engine.presets import build, execute
from shared.engine.probe import parse
from shared.engine.progress import Progress


class Presets(unittest.TestCase):
    def setUp(self):
        self.info = parse({"format":{"duration":"12","format_name":"mp4"},"streams":[
            {"index":0,"codec_type":"video","disposition":{"attached_pic":1}},
            {"index":2,"codec_type":"video","codec_name":"h264","profile":"High","level":41,"width":1920,
             "height":1080,"sample_aspect_ratio":"1:1","avg_frame_rate":"30000/1001","pix_fmt":"yuv420p",
             "field_order":"progressive","color_transfer":"bt709"},
            {"index":3,"codec_type":"audio","codec_name":"aac","profile":"LC","sample_rate":"48000","channels":2}]})
        self.v,self.a = self.info["video"][0],self.info["audio"][0]

    def plan(self,p="mp4_hd",advanced=None,**kwargs):
        return build(p,"input.mp4",self.info,".",advanced,**kwargs)

    def test_hd_and_audio(self):
        self.assertEqual(self.plan()["strategy"],"极速封装")
        self.assertEqual(self.plan("audio_m4a")["strategy"],"极速封装")
        self.a["profile"]="HE-AAC"
        self.assertEqual(self.plan()["strategy"],"仅转换音轨")
        m4a = self.plan("audio_m4a")["commands"][0]
        self.assertIn("192k",m4a)
        self.assertIn("ipod",m4a)
        self.assertIn("0:2",self.plan()["commands"][0])
        self.assertNotIn("0:0",self.plan()["commands"][0])

    def test_1080p60_without_color_or_field_tags_copies_both_tracks(self):
        self.v.update(fps=60, level=42, field="", transfer="")
        plan = self.plan()
        command = plan["commands"][0]
        self.assertEqual(plan["strategy"], "极速封装")
        self.assertEqual(command[command.index("-c") + 1], "copy")
        self.assertNotIn("-level:v", command)

    def test_hd_reencode_uses_safe_level(self):
        self.v.update(fps=60, level=42, codec="hevc")
        command = self.plan()["commands"][0]
        self.assertEqual(command[command.index("-level:v") + 1], "4.2")
        self.v["fps"] = 0
        command = self.plan()["commands"][0]
        self.assertNotIn("-level:v", command)
        self.assertNotIn("fps=60", command[command.index("-vf") + 1])

    def test_ffmpeg_failure_retains_redacted_stderr(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            plan = build("mp4_hd", "in.mp4", self.info, tmp)
            process = MagicMock()
            process.stdout = io.BytesIO()
            process.stderr = io.BytesIO(b"Error writing trailer: No space left on device\n"
                                        b"Authorization: Bearer private-token\n"
                                        b"https://video.example/track?token=private-query")
            process.returncode = process.poll.return_value = 1
            with patch("shared.engine.presets.subprocess.Popen", return_value=process):
                with self.assertRaises(MediaError) as caught:
                    execute(plan)
        summary = describe(caught.exception, "convert")["debug"]["rawSummary"]
        self.assertIn("Error writing trailer: No space left on device", summary)
        self.assertIn("video.example", summary)
        self.assertNotIn("private-", summary)

    def test_presets(self):
        for p,needle in [("mp4_hd","copy"),("mp4_chat","1400k"),("audio_mp3","320k"),
                         ("audio_m4a","ipod"),("gif_clip","gif"),("source_copy","copy")]:
            cmd = self.plan(p)["commands"][-1]
            self.assertIn(needle,cmd)
            self.assertIn("-n",cmd)
            self.assertNotIn("-shortest",cmd)
            self.assertIn("file,pipe",cmd)
        self.v["codec"]="hevc"
        self.assertIn("matroska",self.plan("source_copy")["commands"][0])
        self.assertEqual(self.plan()["strategy"],"兼容重编码")
        self.assertIn("copy",self.plan()["commands"][0])

    def test_rotation_fields_and_clip(self):
        self.v.update(rotation=90,field="tt",fps=60)
        plan = self.plan("mp4_chat",{"startMs":2000,"endMs":15000,"videoKbps":1600},
                         audio_path="separate.wav",audio_info=self.info)
        cmd = plan["commands"][0]
        self.assertEqual((plan["width"],plan["height"],plan["durationMs"]),(720,1280,10000))
        self.assertEqual(cmd.count("-ss"),2)
        self.assertEqual(cmd.count("-t"),2)
        self.assertIn("1:3",cmd)
        self.assertIn("3200k",cmd)
        self.assertIn("bwdif=mode=send_frame,scale=720:1280:flags=lanczos,setsar=1,format=yuv420p,fps=30",cmd)
        self.assertNotIn("copy",cmd)

    def test_gif_and_silence(self):
        self.info["audio"]=[]
        self.assertIn("-an",self.plan()["commands"][0])
        for p in ("audio_mp3","audio_m4a"):
            with self.assertRaisesRegex(MediaError,"没有音轨"):
                self.plan(p)
        first,second = self.plan("gif_clip")["commands"]
        self.assertEqual(first[first.index("-t")+1],"5.000")
        self.assertIn(first[-1],second)
        self.assertIn("palettegen=stats_mode=diff",first[first.index("-vf")+1])
        self.assertIn("paletteuse=dither=sierra2_4a",second[second.index("-filter_complex")+1])
        self.assertIn("[0:2]",second[second.index("-filter_complex")+1])

    def test_invalid_options(self):
        for p,args in [("source_copy",{"fps":20}),("gif_clip",{"durationMs":99}),
                       ("gif_clip",{"fps":31}),("mp4_hd",{"endMs":12,"durationMs":12}),
                       ("mp4_chat",{"startMs":13000}),("audio_mp3",{"videoKbps":800})]:
            with self.assertRaises(MediaError):
                self.plan(p,args)

    def test_progress(self):
        for index,expected in [(0,25),(1,75)]:
            parser = Progress(10000,index,2)
            parser.feed("out_time_us=5000000")
            self.assertEqual(parser.feed("progress=continue")["percent"],expected)
            self.assertEqual(parser.feed("progress=end")["percent"],50 if index==0 else 99)
        parser = Progress(None)
        parser.feed("out_time=00:01:02.125")
        self.assertEqual(parser.feed("progress=continue"),{"processedMs":62125,"percent":None,"stage":"convert"})

    def test_executor_with_stubs(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            plan = build("mp4_hd","in.mp4",self.info,tmp)
            Path(plan["output"]).write_bytes(b"test media")
            process = MagicMock()
            process.stdout,process.stderr = io.BytesIO(b"progress=end\n"),io.BytesIO()
            process.returncode = process.poll.return_value = 0
            with patch("shared.engine.presets.subprocess.Popen",return_value=process),patch(
                    "shared.engine.presets.probe",return_value=self.info):
                self.assertEqual(execute(plan)["sizeBytes"],10)
                self.v["width"]=100
                with self.assertRaisesRegex(MediaError,"不完整"):
                    process.stdout,process.stderr = io.BytesIO(b"progress=end\n"),io.BytesIO()
                    execute(plan)

