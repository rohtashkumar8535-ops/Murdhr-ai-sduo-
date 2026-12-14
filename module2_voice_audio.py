import asyncio
import base64
import html
import json
import os
import re
import subprocess
import wave

import edge_tts
import requests

SCRIPT_FILE = "output/script.json"
AUDIO_DIR = "output/audio"
MANIFEST_FILE = "output/audio_manifest.json"
FINAL_VOICE_FILE = "output/voice_raw.mp3"
BGM_FILE = "output/bgm.mp3"
FINAL_AUDIO_FILE = "output/final_audio.mp3"
PREVIEW_AUDIO_FILE = "output/preview_45s.mp3"
SRT_FILE = "output/subtitles.srt"
ASS_FILE = "output/subtitles.ass"

# Voice settings
TRY_GEMINI_TTS = True
GEMINI_TTS_MODEL = "gemini-3.8-flash-lite-tts"
GEMINI_VOICE_NAME = "Charon"
EDGE_VOICE_NAME = "hi-IN-MadhurNeural"
EDGE_RATE = "+3%"


def run_cmd(cmd: list) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{result.stderr[:400]}")
    return result.stdout.strip()


def get_audio_duration(file_path: str) -> float:
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path,
    ])
    return float(out)


def generate_gemini_tts_clip(text: str, out_mp3: str) -> bool:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return False

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_TTS_MODEL}:generateContent?key={api_key}"
    payload = {
        "contents": [{
            "parts": [{
                "text": f"Speak this in a clear, engaging Hindi/Hinglish YouTube documentary narrator tone:\n\n{text}"
            }]
        }],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE_NAME}
                }
            },
        },
    }

    try:
        resp = requests.post(url, json=payload, timeout=60)
        if resp.status_code != 200:
            print(f"[Gemini TTS Skip] HTTP {resp.status_code}: {resp.text[:160]}")
            return False

        data = resp.json()
        part = data["candidates"][0]["content"]["parts"][0]
        inline = part.get("inlineData", {})
        b64_audio = inline.get("data")
        if not b64_audio:
            return False

        raw_pcm = base64.b64decode(b64_audio)
        tmp_wav = out_mp3.replace(".mp3", ".wav")
        with wave.open(tmp_wav, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(raw_pcm)

        run_cmd(["ffmpeg", "-y", "-i", tmp_wav, "-c:a", "libmp3lame", "-b:a", "192k", out_mp3])
        os.remove(tmp_wav)
        return True
    except Exception as exc:
        print(f"[Gemini TTS Error] {exc}")
        return False


async def generate_edge_tts_clip(text: str, out_mp3: str) -> None:
    communicate = edge_tts.Communicate(text, voice=EDGE_VOICE_NAME, rate=EDGE_RATE)
    await communicate.save(out_mp3)


def format_srt_time(seconds: float) -> str:
    ms = int(round((seconds - int(seconds)) * 1000))
    total_sec = int(seconds)
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_ass_time(seconds: float) -> str:
    cs = int(round((seconds - int(seconds)) * 100))
    if cs >= 100:
        cs = 99
    total_sec = int(seconds)
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def split_caption_chunks(text: str, max_words: int = 7) -> list:
    words = re.findall(r"\S+", text.strip())
    chunks = []
    for i in range(0, len(words), max_words):
        chunks.append(" ".join(words[i:i + max_words]))
    return chunks or [text.strip()]


def build_subtitles(scene_entries: list) -> None:
    srt_lines = []
    ass_events = []
    idx = 1

    for entry in scene_entries:
        start = entry["start"]
        duration = entry["duration"]
        chunks = split_caption_chunks(entry["narration"], max_words=6)
        total_chars = sum(max(len(c), 1) for c in chunks)
        cursor = start

        for chunk in chunks:
            weight = max(len(chunk), 1) / total_chars
            chunk_dur = max(duration * weight, 0.4)
            end = min(cursor + chunk_dur, start + duration)

            srt_lines.append(f"{idx}\n{format_srt_time(cursor)} --> {format_srt_time(end)}\n{chunk}\n")
            safe_ass = chunk.replace("\\", "").replace("{", "(").replace("}", ")")
            ass_events.append(
                f"Dialogue: 0,{format_ass_time(cursor)},{format_ass_time(end)},Default,,0,0,0,,{safe_ass}"
            )
            cursor = end
            idx += 1

    with open(SRT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(srt_lines))

    ass_header = """[Script Info]
Title: YouTube Documentary Subtitles
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,58,&H00FFFFFF,&H0000FFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,3,3,1,2,120,120,75,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ASS_FILE, "w", encoding="utf-8") as f:
        f.write(ass_header + "\n".join(ass_events) + "\n")


def generate_copyright_free_bgm(duration_sec: float) -> None:
    # Subtle warm dark documentary ambient pad (100% copyright-free)
    expr = (
        "0.18*sin(2*PI*110*t) + 0.12*sin(2*PI*164.81*t) + "
        "0.08*sin(2*PI*220*t) + 0.05*sin(2*PI*261.63*t)*(0.5+0.5*sin(2*PI*0.12*t))"
    )
    fade_out_start = max(duration_sec - 3.0, 0.5)
    run_cmd([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"aevalsrc={expr}:s=44100:d={duration_sec:.2f}",
        "-af", f"lowpass=f=650,volume=0.14,afade=t=in:st=0:d=2.5,afade=t=out:st={fade_out_start:.2f}:d=3",
        "-c:a", "libmp3lame", "-b:a", "128k",
        BGM_FILE,
    ])


def mix_voice_and_bgm() -> None:
    run_cmd([
        "ffmpeg", "-y",
        "-i", FINAL_VOICE_FILE,
        "-i", BGM_FILE,
        "-filter_complex",
        "[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[v];[1:a]volume=0.35[b];[v][b]amix=inputs=2:duration=first:dropout_transition=2[out]",
        "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "192k",
        FINAL_AUDIO_FILE,
    ])
    run_cmd([
        "ffmpeg", "-y",
        "-i", FINAL_AUDIO_FILE,
        "-t", "45",
        "-c:a", "libmp3lame", "-b:a", "128k",
        PREVIEW_AUDIO_FILE,
    ])


def send_telegram_audio_preview(title: str, total_duration: float, scene_count: int, engine_used: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    mins = int(total_duration // 60)
    secs = int(total_duration % 60)
    caption = (
        f"🎙️ <b>Module 2 Audio Preview (First 45s)</b>\n"
        f"<b>Title:</b> {html.escape(title)}\n"
        f"<b>Full Length:</b> {mins}m {secs:02d}s ({scene_count} scenes)\n"
        f"<b>Voice Engine:</b> {html.escape(engine_used)}\n"
        f"<b>Subtitles + BGM:</b> Ready ✅"
    )
    url = f"https://api.telegram.org/bot{token}/sendAudio"
    with open(PREVIEW_AUDIO_FILE, "rb") as audio_fp:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML", "title": title[:60]},
            files={"audio": ("preview_45s.mp3", audio_fp, "audio/mpeg")},
            timeout=60,
        )
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram sendAudio error {resp.status_code}: {resp.text}")
    print("[Telegram OK] 45s Audio Preview sent!")


async def main_async():
    os.makedirs(AUDIO_DIR, exist_ok=True)
    with open(SCRIPT_FILE, "r", encoding="utf-8") as f:
        payload = json.load(f)

    script = payload["script"]
    scenes = script.get("scenes", [])
    if not scenes:
        raise RuntimeError("script.json me scenes nahi mile!")

    use_gemini = TRY_GEMINI_TTS
    engine_used = f"Gemini ({GEMINI_VOICE_NAME})" if use_gemini else f"Edge-TTS ({EDGE_VOICE_NAME})"
    scene_files = []

    # Try Gemini first; if any scene fails, regenerate cleanly with Edge-TTS so voice stays 100% consistent
    if use_gemini:
        all_ok = True
        for i, scene in enumerate(scenes, start=1):
            out_path = f"{AUDIO_DIR}/scene_{i:02d}.mp3"
            print(f"[Gemini TTS] Scene {i}/{len(scenes)}...")
            if not generate_gemini_tts_clip(scene["narration"], out_path):
                all_ok = False
                break
            scene_files.append(out_path)
        if not all_ok:
            print("[Fallback] Gemini TTS free limit/error — switching full video to Edge-TTS for consistent voice...")
            use_gemini = False
            scene_files = []

    if not use_gemini:
        engine_used = f"Edge-TTS ({EDGE_VOICE_NAME})"
        for i, scene in enumerate(scenes, start=1):
            out_path = f"{AUDIO_DIR}/scene_{i:02d}.mp3"
            print(f"[Edge-TTS] Scene {i}/{len(scenes)}...")
            await generate_edge_tts_clip(scene["narration"], out_path)
            scene_files.append(out_path)

    # Measure exact durations & build concat list
    concat_txt = f"{AUDIO_DIR}/concat.txt"
    manifest_scenes = []
    cursor = 0.0

    with open(concat_txt, "w", encoding="utf-8") as cf:
        for scene, path in zip(scenes, scene_files):
            dur = get_audio_duration(path)
            manifest_scenes.append({
                "scene_no": scene.get("scene_no"),
                "chapter": scene.get("chapter", ""),
                "narration": scene["narration"],
                "visual_prompt": scene.get("visual_prompt", ""),
                "sfx": scene.get("sfx", "none"),
                "audio_file": path,
                "start": round(cursor, 3),
                "duration": round(dur, 3),
            })
            cursor += dur
            cf.write(f"file '{os.path.abspath(path)}'\n")

    print("Combining voice scenes...")
    run_cmd([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", concat_txt, "-c:a", "libmp3lame", "-b:a", "192k", FINAL_VOICE_FILE,
    ])

    total_duration = get_audio_duration(FINAL_VOICE_FILE)
    print(f"Total audio duration: {total_duration:.1f}s")

    print("Generating subtitles (.srt + .ass)...")
    build_subtitles(manifest_scenes)

    print("Generating copyright-free BGM & mixing...")
    generate_copyright_free_bgm(total_duration)
    mix_voice_and_bgm()

    with open(MANIFEST_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "title": script["youtube_title"],
            "thumbnail_text": script["thumbnail_text"],
            "total_duration": round(total_duration, 3),
            "engine_used": engine_used,
            "final_audio": FINAL_AUDIO_FILE,
            "ass_file": ASS_FILE,
            "srt_file": SRT_FILE,
            "scenes": manifest_scenes,
        }, f, indent=2, ensure_ascii=False)

    send_telegram_audio_preview(script["youtube_title"], total_duration, len(manifest_scenes), engine_used)
    print("Module 2 Complete!")


if __name__ == "__main__":
    asyncio.run(main_async())
