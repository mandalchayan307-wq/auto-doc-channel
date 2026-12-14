```python
#!/usr/bin/env python3
# BongTrace Automated 20-Minute Bengali Documentary Pipeline for GitHub Actions (ubuntu-latest)
# Auto-unzips BongTrace_Viral_SEO_v2.zip & bengali-documentary-skill-v6.zip from repo root.

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import wave
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import edge_tts
import imageio_ffmpeg
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

from google import genai
from google.genai import types
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("BongTracePipeline")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
YT_TOKEN = os.getenv("YT_TOKEN", "").strip()
MANUAL_TOPIC = os.getenv("MANUAL_TOPIC", "").strip()
BGM_PATH = os.getenv("BGM_PATH", "").strip()

VIDEO_WIDTH = int(os.getenv("VIDEO_WIDTH", "1280"))
VIDEO_HEIGHT = int(os.getenv("VIDEO_HEIGHT", "720"))
VIDEO_FPS = int(os.getenv("VIDEO_FPS", "24"))
SCENE_COUNT = int(os.getenv("SCENE_COUNT", "60"))
SCHEDULE_HOURS = float(os.getenv("SCHEDULE_HOURS", "2"))
TTS_VOICE = "bn-BD-PradeepNeural"

BASE_DIR = Path(__file__).resolve().parent
WORK_DIR = Path(os.getenv("WORK_DIR", str(BASE_DIR / "build_output"))).resolve()
SKILLS_DIR = WORK_DIR / "_extracted_skills"
SCENES_DIR = WORK_DIR / "scenes"
CLIPS_DIR = WORK_DIR / "clips"
AUDIO_DIR = WORK_DIR / "audio"
ARTIFACTS_DIR = WORK_DIR / "artifacts"

for _d in (WORK_DIR, SKILLS_DIR, SCENES_DIR, CLIPS_DIR, AUDIO_DIR, ARTIFACTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


# ---------- 0. AUTO-UNZIP SKILLS, FFMPEG & FONTS ----------
def auto_extract_skill_zips(search_dir: Path = BASE_DIR) -> List[Path]:
    extracted: List[Path] = []
    for zpath in sorted(search_dir.glob("*.zip")):
        if not zpath.is_file() or str(zpath.resolve()).startswith(str(WORK_DIR)):
            continue
        target = SKILLS_DIR / zpath.stem
        target.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(zpath, "r") as zf:
                zf.extractall(target)
            extracted.append(target)
            log.info("Auto-extracted: %s -> %s", zpath.name, target)
        except zipfile.BadZipFile as exc:
            log.warning("Invalid zip %s: %s", zpath.name, exc)
    for sh_file in SKILLS_DIR.rglob("*.sh"):
        try:
            sh_file.chmod(sh_file.stat().st_mode | 0o111)
        except OSError:
            pass
    return extracted


def setup_ffmpeg() -> Tuple[str, Optional[str]]:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    shim_dir = WORK_DIR / "_bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    link = shim_dir / "ffmpeg"
    if not link.exists():
        try:
            link.symlink_to(ffmpeg_exe)
        except OSError:
            shutil.copy2(ffmpeg_exe, link)
            link.chmod(0o755)
    os.environ["PATH"] = f"{shim_dir}:{os.environ.get('PATH', '')}"
    ffprobe_exe = shutil.which("ffprobe")
    log.info("FFmpeg: %s | FFprobe: %s", ffmpeg_exe, ffprobe_exe or "fallback")
    return ffmpeg_exe, ffprobe_exe


def find_skill_script(filename: str) -> Optional[Path]:
    for root in (SKILLS_DIR, BASE_DIR / "scripts", BASE_DIR):
        if root.exists():
            for p in root.rglob(filename):
                if p.is_file() and not str(p.resolve()).startswith(str(ARTIFACTS_DIR)):
                    return p
    return None


def resolve_fonts() -> Dict[str, Optional[str]]:
    def _pick(paths: List[str]) -> Optional[str]:
        return next((p for p in paths if os.path.isfile(p)), None)

    serif = _pick([
        "/usr/share/fonts/truetype/crosextra/Caladea-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    ])
    mono = _pick([
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    ])
    bengali = _pick([
        str(BASE_DIR / "fonts" / "NotoSansBengali-Bold.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSerifBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
    ])
    if not bengali:
        try:
            out = subprocess.check_output(["fc-list", ":lang=bn", "file"], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                fp = line.split(":")[0].strip()
                if fp.endswith((".ttf", ".otf")) and os.path.isfile(fp):
                    bengali = fp
                    break
        except Exception:
            pass
    return {"serif": serif, "mono": mono, "bengali": bengali}


def load_font(path: Optional[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path and os.path.isfile(path):
        try:
            return ImageFont.truetype(path, int(size))
        except Exception:
            pass
    return ImageFont.load_default()


# ---------- 1. TELEGRAM BOT ----------
class TelegramBot:
    def __init__(self, token: str, chat_id: str):
        self.chat_id = str(chat_id)
        self.enabled = bool(token and chat_id)
        self.base = f"https://api.telegram.org/bot{token}" if token else ""

    def send(self, text: str) -> None:
        if not self.enabled:
            log.info("[TG] %s", text[:160])
            return
        for i in range(0, max(1, len(text)), 4000):
            chunk = text[i : i + 4000]
            for _ in range(3):
                try:
                    r = requests.post(f"{self.base}/sendMessage", json={"chat_id": self.chat_id, "text": chunk}, timeout=20)
                    if r.ok:
                        break
                except Exception as exc:
                    log.warning("TG send error: %s", exc)
                    time.sleep(2)

    def send_photo(self, path: Path, caption: str = "") -> None:
        if not self.enabled or not path.is_file():
            return
        for _ in range(3):
            try:
                with open(path, "rb") as fh:
                    r = requests.post(
                        f"{self.base}/sendPhoto",
                        data={"chat_id": self.chat_id, "caption": caption[:1020]},
                        files={"photo": fh},
                        timeout=45,
                    )
                if r.ok:
                    return
            except Exception as exc:
                log.warning("TG photo error: %s", exc)
                time.sleep(2)

    def fetch_instruction(self) -> Optional[str]:
        if not self.enabled:
            return None
        try:
            r = requests.get(f"{self.base}/getUpdates", params={"limit": 30, "timeout": 5}, timeout=15)
            if not r.ok:
                return None
            updates = r.json().get("result", [])
            latest, max_id = None, 0
            for upd in updates:
                uid = int(upd.get("update_id", 0))
                max_id = max(max_id, uid)
                msg = upd.get("message") or upd.get("channel_post") or {}
                if str(msg.get("chat", {}).get("id", "")) != self.chat_id:
                    continue
                txt = (msg.get("text") or msg.get("caption") or "").strip()
                if txt and not txt.startswith("/start"):
                    latest = txt
            if max_id > 0:
                requests.get(f"{self.base}/getUpdates", params={"offset": max_id + 1, "limit": 1}, timeout=10)
            return latest
        except Exception as exc:
            log.warning("TG fetch error: %s", exc)
            return None


# ---------- 2. GEMINI MODEL DISCOVERY & TWO-CALL CONTENT ----------
def discover_gemini_models(client: genai.Client) -> Tuple[str, Optional[str]]:
    text_cands: List[str] = []
    img_cands: List[str] = []
    for m in client.models.list():
        name = (getattr(m, "name", "") or "").replace("models/", "")
        low = name.lower()
        actions = [str(a).lower() for a in (getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or [])]
        if any(x in low for x in ("embedding", "aqa", "bison", "gecko", "veo", "lyria", "tts", "audio")):
            continue
        if "imagen" in low or ("image" in low and "gemini" in low):
            img_cands.append(name)
        elif "gemini" in low and (not actions or any("generatecontent" in a for a in actions)):
            text_cands.append(name)

    text_model = None
    for pref in ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-pro", "gemini-1.5-flash"):
        text_model = next((c for c in text_cands if c == pref or c.startswith(pref + "-")), None)
        if text_model:
            break
    if not text_model:
        if not text_cands:
            raise RuntimeError("No active Gemini text model found via client.models.list().")
        text_model = text_cands[0]

    img_model = None
    for pref in ("imagen-3.0-generate-002", "imagen-3.0-generate-001", "gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"):
        img_model = next((c for c in img_cands if pref in c), None)
        if img_model:
            break

    log.info("Active Gemini text: %s | image: %s", text_model, img_model or "fallback")
    return text_model, img_model


def parse_json_safe(raw: str) -> Dict[str, Any]:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if not m:
            raise
        return json.loads(m.group(0))


def generate_seo_and_scenes(client: genai.Client, model: str, topic: str, count: int = 60) -> Dict[str, Any]:
    prompt_lines = [
        "You are Lead Producer & YouTube SEO Architect for BongTrace (Bengali investigative, history, geopolitics & mystery documentaries for West Bengal & Bangladesh audiences, 13+ / Not Made for Kids).",
        f"TOPIC: {topic}",
        "Follow BongTrace Viral SEO v2 & Bengali Documentary v6 rules:",
        "1. title: <=70 chars, Bengali script hook | English or Banglish keyword, high CTR, no hashtags, no all-caps.",
        "2. seo_description: Natural Bengali script (<=1350 chars so UTF-8 bytes stay under YouTube 5000-byte limit), hook in first 150 chars, 120-180 word summary, 6 Bengali Chapters from 00:00 to 19:30, Subscribe CTA for BongTrace, exact 13+ disclaimer ('Disclaimer: This video is an original educational documentary intended for general and mature audiences (13+), not made for kids. Based on publicly available news reports, historical archives, and documented claims. Ongoing investigations are presented neutrally as allegations, and unproven mysteries are shared strictly as claims.'), and 4 hashtags (#BongTrace, #BanglaDocumentary, + 2 topic hashtags).",
        "3. tags: Array of 15 tags (<460 chars total, each <30 chars) covering English, Roman Banglish, Bengali script, BongTrace, Bangla Documentary.",
        "4. hashtags: Array of 4 hashtags.",
        "5. pin_comment: One sharp Bengali opinion question.",
        "6. facebook_post: Engaging Bengali Facebook post with hook, curiosity gap, [YOUTUBE_LINK] placeholder, and 4 hashtags.",
        "7. thumbnail_text_bn: 2-4 powerful Bengali words for thumbnail (adds emotion, does not repeat title).",
        "8. thumbnail_badge_en: 2-3 word English/number badge (e.g. TOP SECRET, 30 YEARS HIDDEN).",
        "9. thumbnail_prompt: 16:9 high-CTR English visual prompt (max 3 elements, dramatic rim lighting, text-free, no watermark).",
        f"10. style_bible: One cohesive visual style lock for all {count} scenes.",
        f"11. scenes: EXACTLY {count} unique scenes. Never repeat same visual_type twice in a row (FULL_BLEED_CINEMATIC, MAP_FOCUS, ARCHIVAL_CLIPPING, EVIDENCE_CARD, QUOTE_SCENE, DATA_GRAPHIC, SILHOUETTE_DRAMA, SPLIT_SCREEN). camera_motion alternates zoom_in, zoom_out, pan_left, pan_right (never none). kinetic_overlay uses English UPPERCASE text with kind in [date_year, time_badge, location_bar, stat_pop, quote_badge, caption, callout, split_cta] (use split_cta on final scene). sfx in [whoosh, swipe, pop, ping, highlight, tick, thud, boom, glitch, riser]. image_prompt is detailed 16:9 English, text-free, no watermark.",
        "Return ONLY valid JSON with keys: title, seo_description, tags, hashtags, pin_comment, facebook_post, thumbnail_text_bn, thumbnail_badge_en, thumbnail_prompt, style_bible, narrative_structure, scenes (list of {scene_id, visual_type, image_prompt, camera_motion, film_burn, sfx, kinetic_overlay: {kind, top, main, sub, speaker, highlight, left, right}}).",
    ]
    resp = client.models.generate_content(
        model=model,
        contents="\n".join(prompt_lines),
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.75, max_output_tokens=16384),
    )
    data = parse_json_safe(resp.text or "{}")
    scenes = data.get("scenes", [])
    motions = ["zoom_in", "pan_right", "zoom_out", "pan_left"]
    vtypes = ["FULL_BLEED_CINEMATIC", "MAP_FOCUS", "ARCHIVAL_CLIPPING", "EVIDENCE_CARD", "QUOTE_SCENE", "DATA_GRAPHIC", "SILHOUETTE_DRAMA", "SPLIT_SCREEN"]
    sfxs = ["whoosh", "swipe", "pop", "ping", "highlight", "tick", "thud"]

    if len(scenes) < count:
        base_len = max(1, len(scenes))
        for idx in range(len(scenes), count):
            ref = scenes[idx % base_len] if scenes else {}
            scenes.append({
                "scene_id": idx + 1,
                "visual_type": vtypes[idx % len(vtypes)],
                "image_prompt": f"{ref.get('image_prompt', topic)}, dramatic documentary angle #{idx + 1}, text-free, no watermark",
                "camera_motion": motions[idx % len(motions)],
                "film_burn": (idx % 10 == 0),
                "sfx": sfxs[idx % len(sfxs)],
                "kinetic_overlay": {
                    "kind": "split_cta" if idx == count - 1 else "caption",
                    "main": f"CHAPTER {idx // 10 + 1} CLUE",
                    "left": "FACT ?",
                    "right": "MYSTERY ?",
                    "sub": "COMMENT BELOW",
                },
            })
    scenes = scenes[:count]
    for i, sc in enumerate(scenes):
        sc["scene_id"] = i + 1
        if sc.get("camera_motion") not in motions:
            sc["camera_motion"] = motions[i % len(motions)]
        if i > 0 and sc.get("visual_type") == scenes[i - 1].get("visual_type"):
            sc["visual_type"] = vtypes[(i + 1) % len(vtypes)]
        sc["sfx"] = sc.get("sfx") or sfxs[i % len(sfxs)]
    data["scenes"] = scenes
    return data


def clean_script(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\(\d{1,2}:\d{2}[^\)]*\)", " ", text)
    text = re.sub(r"[#*_`~>]", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def generate_20min_script(client: genai.Client, model: str, topic: str, meta: Dict[str, Any]) -> str:
    beats = "; ".join(f"S{s['scene_id']}: {s.get('kinetic_overlay', {}).get('main', '')}" for s in meta.get("scenes", [])[::4])
    base_rules = "\n".join([
        "You are a master Bengali documentary scriptwriter for BongTrace (West Bengal & Bangladesh audiences).",
        "Write a gripping 20-MINUTE spoken Bengali voiceover script (~2,700 words total).",
        "RULES:",
        "1. ZERO intros, ZERO greetings (never say নমস্কার বন্ধুরা). Start at 0:00s with an instant hook.",
        "2. PURE spoken Bengali paragraphs only for Edge-TTS (bn-BD-PradeepNeural). ZERO timestamps, ZERO headings, ZERO markdown, ZERO brackets.",
        "3. MANDATORY TTS PRONUNCIATION: Write ALL years, dates, and numbers in spoken Bengali words (e.g. উনিশশো পঁয়তাল্লিশ, তেরো হাজার কোটি). Use full vowel verb endings (জানালো, বললো, হলো).",
        "4. Add curiosity loops every 40-50 seconds, 2-3 short witness micro-dialogues, lakh/crore units, neutral framing for unproven claims, and end with an Option A vs Option B comment question.",
        f"TOPIC: {topic}",
        f"TITLE: {meta.get('title', topic)}",
        f"KEY BEATS: {beats}",
    ])
    r1 = client.models.generate_content(
        model=model,
        contents=base_rules + "\n\nWrite PART 1 (~1,400 Bengali words) ending on a strong mid-video cliffhanger.",
        config=types.GenerateContentConfig(temperature=0.75, max_output_tokens=8192),
    )
    p1 = clean_script(r1.text or "")
    r2 = client.models.generate_content(
        model=model,
        contents=base_rules + "\n\nContinue seamlessly into PART 2 (~1,400 Bengali words) with NO repetition, building to the twist and final Option A vs Option B question.\nLAST PART OF PART 1:\n" + p1[-1200:],
        config=types.GenerateContentConfig(temperature=0.75, max_output_tokens=8192),
    )
    p2 = clean_script(r2.text or "")
    full = (p1 + "\n\n" + p2).strip()
    log.info("Generated Bengali script: %d words", len(full.split()))
    return full


# ---------- 3. EDGE-TTS, FFPROBE & ALIGN_TIMING ----------
def split_chunks(text: str, max_chars: int = 2400) -> List[str]:
    sents = re.split(r"(?<=[।?!\n])\s+", text.strip())
    out, cur = [], ""
    for s in sents:
        if not s.strip():
            continue
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                out.append(cur)
            cur = s.strip()
    if cur:
        out.append(cur)
    return out


async def synthesize_voice(script: str, ffmpeg_exe: str) -> Path:
    chunks = split_chunks(script)
    files: List[Path] = []
    for idx, ch in enumerate(chunks):
        mp3 = AUDIO_DIR / f"vo_{idx:03d}.mp3"
        for attempt in range(4):
            try:
                await edge_tts.Communicate(ch, voice=TTS_VOICE).save(str(mp3))
                if mp3.is_file() and mp3.stat().st_size > 1000:
                    break
            except Exception as exc:
                log.warning("TTS retry %d for chunk %d: %s", attempt + 1, idx, exc)
                await asyncio.sleep(2 * (attempt + 1))
        if not mp3.is_file() or mp3.stat().st_size <= 1000:
            raise RuntimeError(f"edge-tts failed on chunk {idx}")
        files.append(mp3)

    lst = AUDIO_DIR / "vo_list.txt"
    lst.write_text("\n".join(f"file '{f.as_posix()}'" for f in files) + "\n", encoding="utf-8")
    raw_wav = AUDIO_DIR / "voiceover_raw.wav"
    subprocess.run(
        [ffmpeg_exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(raw_wav)],
        check=True,
    )
    return raw_wav


def measure_duration(audio_path: Path, ffmpeg_exe: str, ffprobe_exe: Optional[str]) -> float:
    if ffprobe_exe:
        out = subprocess.check_output(
            [ffprobe_exe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
            text=True,
        ).strip()
        return float(out)
    res = subprocess.run([ffmpeg_exe, "-i", str(audio_path), "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr)
    
