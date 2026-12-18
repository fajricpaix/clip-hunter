#!/usr/bin/env python3
"""End-to-end test on a generated 12-minute fake stream. Needs only ffmpeg.

Planted: three real moments (loud audio + chat spike + exclamation) and two decoys
(a loud sound nobody reacts to; a chat burst of plain greetings in a quiet part).
The test passes if the three real moments rank first and the cut clip is valid 9:16.
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CLIP = os.path.join(HERE, "..", "skills", "clip-hunter", "scripts", "clip.py")
REAL = [200, 455, 640]
LOUD_DECOY = 330
CHAT_DECOY = 560
DURATION = 720


def sh(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def frame_diff(a, b, t, tb=None):
    """Mean luma difference (0-255) between clip a at second t and clip b at second tb (default t)."""
    tb = t if tb is None else tb
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", a, "-ss", str(tb), "-i", b, "-frames:v", "1",
                        "-filter_complex", "[0:v][1:v]blend=all_mode=difference,signalstats,metadata=print:file=-",
                        "-f", "null", "-"], capture_output=True, text=True, check=True)
    return float(next(l for l in r.stdout.splitlines() if "YAVG" in l).split("=")[1])


def chat_line(t, text):
    item = {"liveChatTextMessageRenderer": {"message": {"runs": [{"text": text}]}}}
    return json.dumps({"replayChatItemAction": {
        "videoOffsetTimeMsec": str(int(t * 1000)), "actions": [{"addChatItemAction": {"item": item}}]}})


def make_fixture(wd):
    video = os.path.join(wd, "stream.mp4")
    expr = "0.012*random(0)"
    for t in REAL:
        expr += f"+0.7*between(t,{t},{t + 5})*random(1)"
    expr += f"+0.5*between(t,{LOUD_DECOY},{LOUD_DECOY + 4})*random(2)"
    sh("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=640x360:r=10:d={DURATION}",
       "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=16000:d={DURATION}",
       "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", video)

    rng = random.Random(7)
    lines = []
    for t in range(DURATION):
        for _ in range(rng.choice([0, 1, 1, 2])):
            lines.append(chat_line(t + rng.random(), rng.choice(["hi", "nice", "ok", "gg", "hello chat"])))
    for t in REAL:
        for _ in range(90):
            lines.append(chat_line(t + 10 + rng.random() * 7, rng.choice(["KEKW", "LUL no way", "clip it", "💀"])))
    for _ in range(24):
        lines.append(chat_line(CHAT_DECOY + rng.random() * 7, "hello from discord"))
    chat = os.path.join(wd, "chat.json")
    with open(chat, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    events = []
    for t in REAL:
        words = ["no", "way", "did", "that", "just", "happen", "chat"]
        events.append({"tStartMs": (t - 2) * 1000, "dDurationMs": 7000,
                       "segs": [{"utf8": w, "tOffsetMs": i * 900} for i, w in enumerate(words)]})
    caps = os.path.join(wd, "stream.en.json3")
    with open(caps, "w", encoding="utf-8") as f:
        json.dump({"events": events}, f)
    return video, chat, caps


def main():
    wd = tempfile.mkdtemp(prefix="clip-hunter-e2e-")
    work = os.path.join(wd, "work")
    try:
        video, chat, caps = make_fixture(wd)
        py = sys.executable
        sh(py, CLIP, "fetch", video, "--dir", work)
        sh(py, CLIP, "scan", "--dir", work, "--chat", chat, "--captions", caps, "--top", "6")
        cands = json.load(open(os.path.join(work, "candidates.json"), encoding="utf-8"))
        top3 = sorted(c["peak"] for c in cands[:3])
        print("ranking:", [(c["id"], c["peak"], c["score"], c["confidence"]) for c in cands])
        for found, want in zip(top3, REAL):
            assert abs(found - want) <= 12, f"peak {found} is not near planted moment {want}"
        assert all(c["confidence"] == "high" for c in cands[:3]), "real moments should be high confidence"
        for c in cands[3:]:
            assert c["confidence"] != "high", f"decoy ranked high: {c}"

        sh(py, CLIP, "frames", "--dir", work, "--ids", "c01")
        assert os.path.getsize(os.path.join(work, "frames", "c01.jpg")) > 1000

        cut = json.loads(sh(py, CLIP, "cut", "--dir", work, "--id", "c01", "--hook", "test hook").stdout)
        assert (cut["width"], cut["height"]) == (1080, 1920), cut
        assert cut["subtitle_words"] > 0, "subtitles were not built"
        c = cands[0]
        assert abs(cut["duration"] - (c["end"] - c["start"])) < 0.5, "clip length differs from window (no speed change allowed)"

        voice = os.path.join(wd, "voice.wav")
        sh("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=f=300:d=4", voice)
        cut2 = json.loads(sh(py, CLIP, "cut", "--dir", work, "--id", "c02", "--layout", "split",
                             "--facecam", "0,0,0.3,0.3", "--commentary", voice).stdout)
        assert (cut2["width"], cut2["height"]) == (1080, 1920), cut2
        assert cut2["has_commentary"]
        assert os.path.getsize(os.path.join(work, "transcript.txt")) > 0
        cut3 = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461", "--name", "manual").stdout)
        assert abs(cut3["duration"] - 8) < 0.5 and cut3["subtitle_words"] > 0, cut3
        # captions: YouTube-style words whose end times run into the next phrase must never stack on screen
        sys.path.insert(0, os.path.dirname(CLIP))
        import clip as cliplib
        words = [{"w": f"w{i}", "s": i * 0.4, "e": i * 0.4 + 2.5} for i in range(30)]
        words += [{"w": ">>", "s": 12.1, "e": 12.2}]
        ass = cliplib.build_ass(words, 0.0, 15.0, None, "Arial")
        subs = []
        for line in ass.splitlines():
            if line.startswith("Dialogue: 0,"):
                _, a, b = line.split(",")[:3]
                to_s = lambda t: int(t.split(":")[0]) * 3600 + int(t.split(":")[1]) * 60 + float(t.split(":")[2])
                subs.append((to_s(a), to_s(b)))
        assert subs and all(subs[k][1] <= subs[k + 1][0] + 1e-6 for k in range(len(subs) - 1)), "captions overlap"
        # zoom at the peak: guard on the expression, then a real cut keeps size and length
        assert cliplib.zoom_expr(None, 10) is None
        assert cliplib.zoom_expr(0.1, 10) is None
        assert cliplib.zoom_expr(9.5, 10) is None
        assert cliplib.zoom_expr(5.0, 10) is not None
        zoomed = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461",
                               "--peak", "4", "--name", "zoomed").stdout)
        assert abs(zoomed["duration"] - 8) < 0.5 and (zoomed["width"], zoomed["height"]) == (1080, 1920), zoomed
        plain = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461", "--no-subs",
                              "--name", "plain").stdout)
        zoomed2 = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461", "--no-subs",
                                "--peak", "4", "--name", "zoomed2").stdout)
        assert frame_diff(plain["clip"], zoomed2["clip"], 1.0) < 0.5, "zoom must not start before the peak"
        assert frame_diff(plain["clip"], zoomed2["clip"], 4.1) > 2, "zoom did not show at the peak"
        # loop fade: guard on the numbers, then the last frame must land on the first frame
        assert cliplib.loop_fade_ok(0.5, 8)
        assert not any(cliplib.loop_fade_ok(f, d) for f, d in [(0.0, 8), (0.1, 8), (2.0, 20), (0.5, 1.5)])
        looped = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461", "--no-subs",
                               "--loop-fade", "0.5", "--name", "looped").stdout)
        assert abs(looped["duration"] - 8) < 0.5 and (looped["width"], looped["height"]) == (1080, 1920), looped
        assert frame_diff(plain["clip"], looped["clip"], 3.0) < 0.5, "loop fade must not touch the middle"
        assert frame_diff(plain["clip"], plain["clip"], 7.9, 0.0) > 2, "fixture frames must differ over time"
        assert frame_diff(looped["clip"], looped["clip"], 7.9, 0.0) < 1.0, "last frame does not land on the first"
        # everything the app sends at once: hook + captions + zoom + loop on one clip
        combo = json.loads(sh(py, CLIP, "cut", "--dir", work, "--start", "453", "--end", "461", "--hook", "combo",
                              "--cta", "sub", "--peak", "4", "--loop-fade", "0.5", "--name", "combo").stdout)
        assert abs(combo["duration"] - 8) < 0.5 and (combo["width"], combo["height"]) == (1080, 1920), combo
        print("PASS")
    finally:
        if "--keep" in sys.argv:
            print("kept:", wd)
        else:
            shutil.rmtree(wd, ignore_errors=True)


if __name__ == "__main__":
    main()
