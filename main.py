#!/usr/bin/env python3
"""
BongTrace Autonomous 20-Minute 1080p Bengali Documentary Pipeline.
Unpacks bengali-documentary-skill-v6.zip & BongTrace_Viral_SEO_v2.zip and runs
end-to-end: Telegram check -> Topic discovery -> Two-call Gemini SEO/Scenes +
2500-word Script -> Edge-TTS + align_timing.py -> 60+ Unique Visuals (Image Gen
/ Wikimedia fallback + Vintage Insert) -> Parallel splice_kinetic.py + sound_bed.py
+ mix_and_mux.sh -> Bengali Thumbnail -> YouTube Scheduled Upload -> Telegram Delivery.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.parse
import wave
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import cv2
import edge_tts
import imageio_ffmpeg
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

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

# ---------- CONFIGURATION & PATHS ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
YT_TOKEN = os.getenv("YT_TOKEN", "").strip()
YT_CLIENT_SECRET = os.getenv("YT_CLIENT_SECRET", "").strip()
MANUAL_TOPIC = os.getenv("MANUAL_TOPIC", "").strip()
BGM_PATH = os.getenv("BGM_PATH", "").strip()

VIDEO_WIDTH = 1920
VIDEO_HEIGHT = 1080
VIDEO_FPS = 30
SCENE_COUNT = int(os.getenv("SCENE_COUNT", "60"))
SCHEDULE_HOURS = float(os.getenv("SCHEDULE_HOURS", "2"))
TTS_VOICE = "bn-BD-PradeepNeural"

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
WORK_DIR = BASE_DIR / "build_output"
SKILLS_DIR = WORK_DIR / "_extracted_skills"
SCENES_DIR = WORK_DIR / "scenes"
STYLED_DIR = WORK_DIR / "styled_scenes"
CHAPTERS_DIR = WORK_DIR / "chapters"
AUDIO_DIR = WORK_DIR / "audio"
FONTS_DIR = WORK_DIR / "fonts"
USED_TOPICS_FILE = BASE_DIR / "used_topics.json"

for _d in (OUTPUT_DIR, WORK_DIR, SKILLS_DIR, SCENES_DIR, STYLED_DIR, CHAPTERS_DIR, AUDIO_DIR, FONTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


# ---------- 0. SKILL UNPACKING, FFMPEG & FONTS ----------
def extract_skills(search_dir: Path = BASE_DIR) -> Dict[str, Any]:
    """Extract all skill zip files and load key markdown instructions & script paths."""
    for zpath in sorted(search_dir.glob("*.zip")):
        if not zpath.is_file() or str(zpath.resolve()).startswith(str(WORK_DIR)):
            continue
        target = SKILLS_DIR / zpath.stem
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "r") as zf:
            zf.extractall(target)
        log.info("Extracted skill archive: %s -> %s", zpath.name, target)

    for sh_file in SKILLS_DIR.rglob("*.sh"):
        try:
            sh_file.chmod(sh_file.stat().st_mode | 0o111)
        except OSError:
            pass

    def _find(filename: str) -> Optional[Path]:
        for p in SKILLS_DIR.rglob(filename):
            if p.is_file():
                return p
        return None

    docs: Dict[str, str] = {}
    for md_name in ("SKILL.md", "style-guide.md", "engine-guide.md"):
        for p in SKILLS_DIR.rglob(md_name):
            rel = str(p.relative_to(SKILLS_DIR))
            docs[rel] = p.read_text(encoding="utf-8", errors="ignore")

    scripts = {
        "align_timing": _find("align_timing.py"),
        "make_storyboard_html": _find("make_storyboard_html.py"),
        "sound_bed": _find("sound_bed.py"),
        "splice_kinetic": _find("splice_kinetic.py"),
        "mix_and_mux": _find("mix_and_mux.sh"),
        "board_engine": _find("board_engine.py"),
        "vintage_engine": _find("vintage_engine.py"),
    }
    missing = [k for k, v in scripts.items() if v is None]
    if missing:
        log.warning("Some skill scripts were not found: %s", missing)
    return {"docs": docs, "scripts": scripts}


def setup_ffmpeg() -> Tuple[str, Optional[str]]:
    """Ensure ffmpeg and ffprobe are available on PATH."""
    sys_ffmpeg = shutil.which("ffmpeg")
    sys_ffprobe = shutil.which("ffprobe")
    if sys_ffmpeg and sys_ffprobe:
        log.info("Using system FFmpeg: %s | FFprobe: %s", sys_ffmpeg, sys_ffprobe)
        return sys_ffmpeg, sys_ffprobe

    ffmpeg_exe = sys_ffmpeg or imageio_ffmpeg.get_ffmpeg_exe()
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


def resolve_fonts() -> Dict[str, Optional[str]]:
    """Resolve serif, monospace, and Bengali bold fonts (downloading HindSiliguri/NotoSansBengali if needed)."""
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
        str(BASE_DIR / "fonts" / "HindSiliguri-Bold.ttf"),
        str(BASE_DIR / "fonts" / "NotoSansBengali-Bold.ttf"),
        str(FONTS_DIR / "HindSiliguri-Bold.ttf"),
        str(FONTS_DIR / "NotoSansBengali-Bold.ttf"),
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

    if not bengali:
        font_urls = [
            ("HindSiliguri-Bold.ttf", "https://github.com/google/fonts/raw/main/ofl/hindsiliguri/HindSiliguri-Bold.ttf"),
            ("NotoSansBengali-Bold.ttf", "https://github.com/google/fonts/raw/main/ofl/notosansbengali/NotoSansBengali%5Bwdth%2Cwght%5D.ttf"),
        ]
        for fname, url in font_urls:
            dest = FONTS_DIR / fname
            try:
                r = requests.get(url, timeout=25)
                if r.ok and len(r.content) > 20000:
                    dest.write_bytes(r.content)
                    bengali = str(dest)
                    log.info("Downloaded Bengali font: %s", dest)
                    break
            except Exception as exc:
                log.warning("Font download failed (%s): %s", fname, exc)

    log.info("Resolved fonts -> serif: %s | mono: %s | bengali: %s", serif, mono, bengali)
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
        self.chat_id = str(chat_id).strip()
        self.enabled = bool(token and self.chat_id)
        self.base = f"https://api.telegram.org/bot{token}" if token else ""

    def send(self, text: str) -> None:
        if not self.enabled:
            log.info("[TG] %s", text[:200])
            return
        for i in range(0, max(1, len(text)), 3900):
            chunk = text[i : i + 3900]
            for attempt in range(3):
                try:
                    r = requests.post(
                        f"{self.base}/sendMessage",
                        json={"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": False},
                        timeout=20,
                    )
                    if r.ok:
                        break
                except Exception as exc:
                    log.warning("TG send error (attempt %d): %s", attempt + 1, exc)
                    time.sleep(2)

    def send_photo(self, path: Path, caption: str = "") -> None:
        if not self.enabled or not path.is_file():
            return
        for attempt in range(3):
            try:
                with open(path, "rb") as fh:
                    r = requests.post(
                        f"{self.base}/sendPhoto",
                        data={"chat_id": self.chat_id, "caption": caption[:1000]},
                        files={"photo": fh},
                        timeout=45,
                    )
                if r.ok:
                    return
            except Exception as exc:
                log.warning("TG photo error (attempt %d): %s", attempt + 1, exc)
                time.sleep(2)

    def fetch_instruction(self) -> Optional[str]:
        if not self.enabled:
            return None
        try:
            r = requests.get(f"{self.base}/getUpdates", params={"limit": 50, "timeout": 5}, timeout=15)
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


# ---------- 2. TOPIC MEMORY & TRENDING RSS ----------
def load_used_topics() -> List[Dict[str, str]]:
    if not USED_TOPICS_FILE.is_file():
        return []
    try:
        raw = json.loads(USED_TOPICS_FILE.read_text(encoding="utf-8"))
        entries: List[Dict[str, str]] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    entries.append({"topic": item.strip(), "title": "", "slug": item.strip().lower()})
                elif isinstance(item, dict) and item.get("topic"):
                    entries.append(item)
        return entries
    except Exception as exc:
        log.warning("Could not parse used_topics.json: %s", exc)
        return []


def save_used_topic(topic: str, title: str, slug: str, yt_id: str = "") -> None:
    entries = load_used_topics()
    entries.append({
        "topic": topic,
        "title": title,
        "slug": slug,
        "youtube_id": yt_id,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    USED_TOPICS_FILE.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log.info("Updated used_topics.json (%d total entries)", len(entries))


def fetch_trending_headlines() -> List[str]:
    """Fetch fresh India/World/Bengal headlines from Google News RSS for Stage 1 inspiration."""
    feeds = [
        "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
        "https://news.google.com/rss/topics/CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx1YlY4U0FtVnVHZ0pKVGlnQVAB?hl=en-IN&gl=IN&ceid=IN:en",
    ]
    headlines: List[str] = []
    for url in feeds:
        try:
            r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            if not r.ok:
                continue
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:8]:
                t = (item.findtext("title") or "").strip()
                if t:
                    headlines.append(t)
        except Exception:
            continue
    return headlines[:12]


# ---------- 3. YOUTUBE AUTH & CHANNEL AUDIT ----------
def _parse_secret_json(raw: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    s = raw.strip()
    for candidate in (s,):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass
        try:
            decoded = base64.b64decode(candidate).decode("utf-8")
            return json.loads(decoded)
        except Exception:
            pass
    return None


def build_youtube_client():
    token_info = _parse_secret_json(YT_TOKEN)
    if not token_info:
        raise RuntimeError("YT_TOKEN secret is missing or not valid JSON/base64.")
    client_info = _parse_secret_json(YT_CLIENT_SECRET)
    if client_info:
        inner = client_info.get("installed") or client_info.get("web") or client_info
        if isinstance(inner, dict):
            token_info.setdefault("client_id", inner.get("client_id"))
            token_info.setdefault("client_secret", inner.get("client_secret"))
            token_info.setdefault("token_uri", inner.get("token_uri", "https://oauth2.googleapis.com/token"))

    creds = Credentials.from_authorized_user_info(token_info)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def fetch_recent_yt_titles(yt) -> List[str]:
    try:
        ch = yt.channels().list(part="contentDetails", mine=True).execute()
        items = ch.get("items", [])
        if not items:
            return []
        uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        vids = yt.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=8).execute()
        return [v["snippet"]["title"] for v in vids.get("items", []) if v.get("snippet", {}).get("title")]
    except Exception as exc:
        log.warning("Channel history check skipped: %s", exc)
        return []


# ---------- 4. GEMINI DISCOVERY & TWO-CALL CONTENT ENGINE ----------
def discover_gemini_models(client: genai.Client) -> Tuple[List[str], List[str]]:
    """Query client.models.list() to return ordered lists of active text and image models."""
    text_cands: List[str] = []
    img_cands: List[str] = []
    for m in client.models.list():
        name = (getattr(m, "name", "") or "").replace("models/", "")
        low = name.lower()
        actions = [
            str(a).lower()
            for a in (getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or [])
        ]
        if any(x in low for x in ("embedding", "aqa", "bison", "gecko", "veo", "lyria", "tts", "audio", "live")):
            continue
        if "imagen" in low or ("image" in low and ("gemini" in low or "nano-banana" in low)):
            img_cands.append(name)
        elif "gemini" in low and (not actions or any("generatecontent" in a for a in actions)):
            text_cands.append(name)

    text_prefs = [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
        "gemini-2.0-flash-001",
        "gemini-1.5-pro",
        "gemini-1.5-flash",
    ]
    ordered_text: List[str] = []
    for pref in text_prefs:
        for c in text_cands:
            if (c == pref or c.startswith(pref + "-")) and c not in ordered_text:
                ordered_text.append(c)
    for c in text_cands:
        if c not in ordered_text:
            ordered_text.append(c)

    if not ordered_text:
        raise RuntimeError("No active Gemini text model found via client.models.list().")

    img_prefs = [
        "imagen-3.0-generate-002",
        "imagen-3.0-generate-001",
        "imagen-4.0-fast-generate-001",
        "imagen-4.0-generate-001",
        "gemini-2.5-flash-image",
        "gemini-2.0-flash-exp-image-generation",
    ]
    ordered_img: List[str] = []
    for pref in img_prefs:
        for c in img_cands:
            if pref in c and c not in ordered_img:
                ordered_img.append(c)
    for c in img_cands:
        if c not in ordered_img:
            ordered_img.append(c)

    log.info("Active Gemini text models: %s", ordered_text[:5])
    log.info("Active Gemini image models: %s", ordered_img[:5] or ["none (Wikimedia fallback)"])
    return ordered_text, ordered_img


def parse_json_safe(raw: str) -> Dict[str, Any]:
    s = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", (raw or "").strip())
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if not m:
            raise
        return json.loads(m.group(0))


def sanitize_ascii_upper(text: Any, fallback: str = "INVESTIGATION", max_words: int = 8) -> str:
    """Keep kinetic overlay text clean printable ASCII uppercase (Caladea/DejaVuSansMono safe)."""
    s = str(text or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9\s\.\,\-\:\!\?\/\%\$\+']", " ", s)
    s = re.sub(r"\s+", " ", s).strip().upper()
    if not s:
        return fallback
    words = s.split()[:max_words]
    return " ".join(words)


def call_gemini_with_fallback(
    client: genai.Client, models: List[str], prompt: str, config: types.GenerateContentConfig
) -> str:
    last_err: Optional[Exception] = None
    for m in models:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(model=m, contents=prompt, config=config)
                txt = (resp.text or "").strip()
                if txt:
                    return txt
            except Exception as exc:
                last_err = exc
                log.warning("Gemini model %s failed (attempt %d): %s", m, attempt + 1, exc)
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"All Gemini text models failed: {last_err}")


def enforce_yt_metadata_limits(data: Dict[str, Any]) -> Dict[str, Any]:
    """Enforce YouTube's strict UTF-8 byte & char limits from BongTrace_Viral_SEO_v2."""
    title = re.sub(r"\s+", " ", str(data.get("title", "")).replace("#", "")).strip()
    if len(title) > 70:
        title = title[:67].rstrip(" |,-") + "..."
    data["title"] = title or "গোপন ইতিহাসের অজানা অধ্যায় | Secret Documentary"

    disclaimer = (
        "Disclaimer: This video is an original educational documentary intended for general and mature audiences (13+), "
        "not made for kids. Based on publicly available news reports, historical archives, and documented claims. "
        "Ongoing investigations are presented neutrally as allegations, and unproven mysteries are shared strictly as claims."
    )
    desc = str(data.get("seo_description", "")).strip()
    if "Disclaimer:" not in desc:
        desc = f"{desc}\n\n{disclaimer}"

    hashtags = [str(h).strip() for h in data.get("hashtags", []) if str(h).strip().startswith("#")]
    for req_tag in ("#BongTrace", "#BanglaDocumentary"):
        if req_tag not in hashtags:
            hashtags.insert(0, req_tag)
    hashtags = hashtags[:4]
    data["hashtags"] = hashtags

    # YouTube hard limit: 5000 UTF-8 bytes (Bengali chars take 3 bytes each)
    while len(desc.encode("utf-8")) > 4600:
        lines = desc.splitlines()
        if len(lines) > 4:
            # Trim from middle summary before disclaimer
            lines.pop(min(2, len(lines) - 3))
            desc = "\n".join(lines)
        else:
            desc = desc[:1200]
            break
    data["seo_description"] = desc

    raw_tags = [str(t).strip()[:28] for t in data.get("tags", []) if str(t).strip()]
    for must in ("BongTrace", "Bangla Documentary"):
        if must not in raw_tags:
            raw_tags.append(must)
    kept_tags: List[str] = []
    total_len = 0
    for t in raw_tags:
        add_len = len(t) + (1 if kept_tags else 0)
        if total_len + add_len < 460:
            kept_tags.append(t)
            total_len += add_len
        if len(kept_tags) >= 18:
            break
    data["tags"] = kept_tags
    return data


def generate_seo_and_scenes(
    client: genai.Client,
    text_models: List[str],
    topic_directive: Optional[str],
    used_entries: List[Dict[str, str]],
    recent_yt_titles: List[str],
    trending_headlines: List[str],
    skill_docs: Dict[str, str],
    count: int = SCENE_COUNT,
) -> Dict[str, Any]:
    """Call 1: Discover/lock topic + generate Viral SEO metadata + 60 unique scene prompts in strict JSON."""
    used_summary = [f"- {e.get('topic', '')} ({e.get('title', '')})" for e in used_entries[-40:]]
    used_block = "\n".join(used_summary) if used_summary else "None yet."
    headlines_block = "\n".join(f"- {h}" for h in trending_headlines) if trending_headlines else "Unavailable"
    yt_block = "\n".join(f"- {t}" for t in recent_yt_titles) if recent_yt_titles else "New channel"

    doc_skill_excerpt = ""
    seo_skill_excerpt = ""
    for k, v in skill_docs.items():
        if "bengali-documentary" in k and "SKILL" in k:
            doc_skill_excerpt = v[:3200]
        elif "viral-video-seo" in k and "SKILL" in k:
            seo_skill_excerpt = v[:3200]

    topic_instruction = (
        f"USER DIRECTIVE / REQUESTED TOPIC: {topic_directive}\n"
        "Build the documentary around this directive while ensuring it does not repeat an already covered angle."
        if topic_directive
        else (
            "NO MANUAL TOPIC GIVEN — AUTONOMOUS STAGE 1 DISCOVERY:\n"
            "Pick ONE fresh, high-CTR Bengali documentary topic rotating across: "
            "(A) Trending Geopolitics / Financial Scams / Major News, "
            "(B) Bengal & Indian History / RAW-IB Espionage Thrillers, or "
            "(C) Unsolved Aviation / Maritime / Himalayan / UFO Mysteries.\n"
            "Ensure it is COMPLETELY NEW — never repeat, reword, or reverse any topic in ALREADY USED TOPICS."
        )
    )

    prompt = f"""You are the Lead Producer & YouTube SEO Architect for **BongTrace** (Bengali investigative, history, geopolitics & mystery documentaries for West Bengal & Bangladesh audiences, 13+ / Not Made for Kids).

SKILL REFERENCES:
{doc_skill_excerpt}

{seo_skill_excerpt}

RECENT TRENDING HEADLINES:
{headlines_block}

RECENT CHANNEL VIDEOS:
{yt_block}

ALREADY USED TOPICS (STRICTLY NEVER REPEAT OR REVERSE):
{used_block}

{topic_instruction}

Output ONLY valid JSON (no markdown fences) with these exact keys:
1. "topic": Concise clear topic name in English + Bengali.
2. "topic_slug": Short lowercase hyphenated English slug (3-6 words).
3. "narrative_structure": Pick one ("Chronological Thriller", "Investigative Myth-Buster", "Geopolitical Chessboard", "Dual-Perspective Mystery").
4. "hook_style": Pick one ("Live Action Scene", "Shocking Contradiction", "Direct Personal Impact", "Leaked Clue").
5. "bgm_mood": Pick one ("thriller", "geopolitics", "mystery", "history").
6. "title": <=70 chars, format `Bengali script hook | English or Banglish keyword`, high CTR, no hashtags, no full caps.
7. "seo_description": Natural Bengali script (<=1250 chars total so UTF-8 bytes < 4500), hook in first 150 chars, 120-160 word summary, 6 Bengali Chapters from `00:00` to `19:30`, Subscribe CTA for BongTrace, exact 13+ Disclaimer (`Disclaimer: This video is an original educational documentary intended for general and mature audiences (13+), not made for kids. Based on publicly available news reports, historical archives, and documented claims. Ongoing investigations are presented neutrally as allegations, and unproven mysteries are shared strictly as claims.`), and 4 hashtags at end.
8. "tags": Array of 15 tags (<450 chars total, each <28 chars) covering English, Roman Banglish, Bengali script, plus `BongTrace`, `Bangla Documentary`.
9. "hashtags": Array of 4 hashtags (`#BongTrace`, `#BanglaDocumentary`, + 2 topic hashtags).
10. "pin_comment": One sharp Bengali opinion question to spark comments.
11. "facebook_post": Ready-to-copy Bengali Facebook post with Title line, engaging description, curiosity hook, `[YOUTUBE_LINK]` placeholder, and 4 hashtags.
12. "thumbnail_text_bn": 2-4 powerful Bengali words for thumbnail (adds emotion, does NOT repeat title).
13. "thumbnail_badge_en": 2-3 English/number words (e.g. `TOP SECRET`, `30 YEARS HIDDEN`).
14. "thumbnail_prompt": 16:9 high-CTR English visual prompt (max 3 visual elements, dramatic rim lighting, text-free, no watermark).
15. "style_bible": One concise visual style lock paragraph for the entire film.
16. "scenes": Array of EXACTLY {count} unique scenes covering the full 20-minute documentary arc.
    Each scene object MUST have:
    - "scene_id": 1..{count}
    - "visual_type": Must NEVER repeat twice in a row! Rotate across: `FULL_BLEED_CINEMATIC`, `MAP_FOCUS`, `ARCHIVAL_CLIPPING`, `EVIDENCE_CARD`, `QUOTE_SCENE`, `DATA_GRAPHIC`, `SILHOUETTE_DRAMA`, `SPLIT_SCREEN`
    - "image_prompt": Detailed 16:9 English scene prompt inheriting style_bible, text-free, no watermark, unique setting/subject per scene
    - "wikimedia_query": Concise 2-4 word English keyword query for archival/real photo lookup on Wikimedia Commons (e.g. "Kolkata colonial building", "Indian Ocean map", "radar screen military")
    - "scene_headline": Short 3-5 word English UPPERCASE label for dossier/newspaper cards
    - "camera_motion": Alternate across `zoom_in`, `zoom_out`, `pan_left`, `pan_right` (NEVER `none`)
    - "sfx": One of `whoosh`, `swipe`, `pop`, `ping`, `highlight`, `tick`, `thud`, `boom`, `glitch`, `riser`
    - "kinetic_overlay": Object with ASCII UPPERCASE English text:
      - "kind": one of `date_year`, `time_badge`, `location_bar`, `stat_pop`, `quote_badge`, `caption`, `callout`, `split_cta` (MUST be `split_cta` on scene {count})
      - "top": short label (used by date_year / time_badge)
      - "main": main short UPPERCASE text (max 5 words for caption)
      - "sub": optional sub-label
      - "speaker": speaker role for quote_badge
      - "highlight": single keyword in main to highlight amber (for caption)
      - "left": left option for split_cta (e.g. "OPTION A ?")
      - "right": right option for split_cta (e.g. "OPTION B ?")
"""

    raw = call_gemini_with_fallback(
        client,
        text_models,
        prompt,
        types.GenerateContentConfig(response_mime_type="application/json", temperature=0.75, max_output_tokens=24576),
    )
    data = parse_json_safe(raw)
    data = enforce_yt_metadata_limits(data)

    vtypes = [
        "FULL_BLEED_CINEMATIC",
        "MAP_FOCUS",
        "ARCHIVAL_CLIPPING",
        "EVIDENCE_CARD",
        "QUOTE_SCENE",
        "DATA_GRAPHIC",
        "SILHOUETTE_DRAMA",
        "SPLIT_SCREEN",
    ]
    motions = ["zoom_in", "pan_right", "zoom_out", "pan_left"]
    sfxs = ["whoosh", "swipe", "pop", "ping", "highlight", "tick", "thud"]
    valid_kinds = {"date_year", "time_badge", "location_bar", "stat_pop", "quote_badge", "caption", "callout", "split_cta"}

    scenes = data.get("scenes", [])
    if not isinstance(scenes, list):
        scenes = []

    if len(scenes) < count:
        base_len = max(1, len(scenes))
        for idx in range(len(scenes), count):
            ref = scenes[idx % base_len] if scenes else {}
            scenes.append({
                "scene_id": idx + 1,
                "visual_type": vtypes[idx % len(vtypes)],
                "image_prompt": f"{ref.get('image_prompt', data.get('topic', 'documentary'))}, distinct angle #{idx + 1}, dramatic lighting, text-free, no watermark",
                "wikimedia_query": ref.get("wikimedia_query", data.get("topic_slug", "history archive").replace("-", " ")),
                "scene_headline": f"DOSSIER EXHIBIT {idx + 1:02d}",
                "camera_motion": motions[idx % len(motions)],
                "sfx": sfxs[idx % len(sfxs)],
                "kinetic_overlay": {
                    "kind": "split_cta" if idx == count - 1 else "caption",
                    "main": f"EXHIBIT {idx + 1:02d} CLUE",
                    "left": "OPTION A ?",
                    "right": "OPTION B ?",
                    "sub": "COMMENT YOUR VERDICT",
                    "highlight": "CLUE",
                },
            })

    scenes = scenes[:count]
    for i, sc in enumerate(scenes):
        sc["scene_id"] = i + 1
        vt = sc.get("visual_type")
        if vt not in vtypes:
            vt = vtypes[i % len(vtypes)]
        if i > 0 and vt == scenes[i - 1].get("visual_type"):
            vt = vtypes[(vtypes.index(vt) + 1) % len(vtypes)]
        sc["visual_type"] = vt

        if sc.get("camera_motion") not in motions:
            sc["camera_motion"] = motions[i % len(motions)]
        if i > 0 and sc["camera_motion"] == scenes[i - 1].get("camera_motion"):
            sc["camera_motion"] = motions[(motions.index(sc["camera_motion"]) + 1) % len(motions)]

        sc["sfx"] = sc.get("sfx") if sc.get("sfx") in {"whoosh", "swipe", "pop", "ping", "highlight", "tick", "thud", "boom", "glitch", "riser"} else sfxs[i % len(sfxs)]
        sc["scene_headline"] = sanitize_ascii_upper(sc.get("scene_headline"), f"CASE FILE {i + 1:02d}", 6)
        sc["wikimedia_query"] = str(sc.get("wikimedia_query") or data.get("topic_slug", "archive").replace("-", " ")).strip()

        ko = sc.get("kinetic_overlay") if isinstance(sc.get("kinetic_overlay"), dict) else {}
        kind = ko.get("kind", "caption")
        if i == count - 1:
            kind = "split_cta"
        elif kind not in valid_kinds or kind == "split_cta":
            kind = "caption"

        sc["kinetic_overlay"] = {
            "kind": kind,
            "top": sanitize_ascii_upper(ko.get("top"), "ARCHIVE", 4),
            "main": sanitize_ascii_upper(ko.get("main"), f"SCENE {i + 1:02d}", 5 if kind == "caption" else 7),
            "sub": sanitize_ascii_upper(ko.get("sub"), "INVESTIGATION", 5),
            "speaker": sanitize_ascii_upper(ko.get("speaker"), "WITNESS", 4),
            "highlight": sanitize_ascii_upper(ko.get("highlight"), "", 1),
            "left": sanitize_ascii_upper(ko.get("left"), "OPTION A ?", 3),
            "right": sanitize_ascii_upper(ko.get("right"), "OPTION B ?", 3),
        }

    data["scenes"] = scenes
    return data


def clean_script(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\(\d{1,2}:\d{2}[^\)]*\)", " ", text)
    text = re.sub(r"[#*_`~>]", "", text)
    text = re.sub(r"^(?:Part|PART|অধ্যায়|পর্ব)\s*\d+[:.\-\s]*", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def generate_20min_script(
    client: genai.Client, text_models: List[str], meta: Dict[str, Any]
) -> str:
    """Call 2: Generate ~2,600-word natural Bengali narration script separately so JSON never truncates."""
    scenes = meta.get("scenes", [])
    beats_p1 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[:20:2])
    beats_p2 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[20:40:2])
    beats_p3 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[40::2])

    base_rules = "\n".join([
        "You are a master Bengali documentary scriptwriter for BongTrace (West Bengal & Bangladesh audiences).",
        "Write PURE spoken Bengali narration paragraphs for Edge-TTS (`bn-BD-PradeepNeural`).",
        "STRICT RULES:",
        "1. ZERO intros, ZERO greetings (NEVER say নমস্কার বন্ধুরা or হ্যালো দর্শক). Start immediately at 0:00s with an intense hook.",
        "2. ZERO timestamps, ZERO headings, ZERO markdown, ZERO brackets, ZERO bullet points.",
        "3. MANDATORY TTS PRONUNCIATION: Write ALL years, dates, and numbers in spoken Bengali words (e.g. উনিশশো একাত্তর, আঠারোই অগাস্ট, তেরো হাজার কোটি টাকা). Use full colloquial vowel verb endings (জানালো, বললো, হলো, করেছিলো).",
        "4. Keep everyday tech/geopolitics English words naturally where Bengali viewers expect them (radar, mission, satellite, cyber, file, report).",
        "5. Weave curiosity loops every 40-50 seconds, 2-3 short witness/character micro-dialogues, lakh/crore units, and strict neutrality on unproven claims ('অভিযোগ আছে' / 'দাবি করা হয়').",
        f"TOPIC: {meta.get('topic')}",
        f"TITLE: {meta.get('title')}",
        f"NARRATIVE STRUCTURE: {meta.get('narrative_structure')} | HOOK STYLE: {meta.get('hook_style')}",
    ])

    cfg = types.GenerateContentConfig(temperature=0.75, max_output_tokens=8192)

    p1 = clean_script(call_gemini_with_fallback(
        client, text_models,
        base_rules + f"\nKEY BEATS PART 1: {beats_p1}\n\nWrite PART 1 (~950 Bengali words): Instant 0:00s hook -> background stakes -> early clues -> end on a sharp curiosity hook.",
        cfg,
    ))
    p2 = clean_script(call_gemini_with_fallback(
        client, text_models,
        base_rules + f"\nKEY BEATS PART 2: {beats_p2}\n\nContinue seamlessly into PART 2 (~950 Bengali words) with NO repetition: deep investigation, leaked evidence, witness micro-dialogue, escalating tension -> mid-video cliffhanger.\nPREVIOUS ENDING:\n{p1[-900:]}",
        cfg,
    ))
    p3 = clean_script(call_gemini_with_fallback(
        client, text_models,
        base_rules + f"\nKEY BEATS PART 3: {beats_p3}\n\nContinue seamlessly into PART 3 (~900 Bengali words) with NO repetition: major turning point, climax reveal, final implications, ending with a sharp Option A vs Option B debate question inviting viewers to comment.\nPREVIOUS ENDING:\n{p2[-900:]}",
        cfg,
    ))

    full = f"{p1}\n\n{p2}\n\n{p3}".strip()
    log.info("Generated Bengali documentary script: %d words", len(full.split()))
    return full


def expand_script_if_short(
    client: genai.Client, text_models: List[str], meta: Dict[str, Any], script: str
) -> str:
    """If synthesized voice is under 16 minutes, generate an investigative epilogue/deep-dive section."""
    prompt = (
        f"You are continuing the Bengali documentary '{meta.get('title')}'.\n"
        "Write an additional ~650-word gripping investigative deep-dive & aftermath segment in pure spoken Bengali paragraphs "
        "(zero greetings, zero markdown, numbers in Bengali words, full vowel verbs like জানালো/বললো/হলো), "
        "connecting seamlessly before the final Option A vs Option B closing question.\n"
        f"CONTEXT TAIL:\n{script[-1000:]}"
    )
    extra = clean_script(call_gemini_with_fallback(
        client, text_models, prompt, types.GenerateContentConfig(temperature=0.75, max_output_tokens=4096)
    ))
    paragraphs = script.rsplit("\n\n", 1)
    if len(paragraphs) == 2:
        return f"{paragraphs[0]}\n\n{extra}\n\n{paragraphs[1]}".strip()
    return f"{script}\n\n{extra}".strip()


# ---------- 5. EDGE-TTS, FFPROBE & ALIGN_TIMING ----------
def split_chunks(text: str, max_chars: int = 2200) -> List[str]:
    sents = re.split(r"(?<=[।?!\n])\s+", text.strip())
    out, cur = [], ""
    for s in sents:
        s = s.strip()
        if not s:
            continue
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                out.append(cur)
            cur = s
    if cur:
        out.append(cur)
    return out


async def synthesize_voice(script: str, ffmpeg_exe: str) -> Path:
    for old in AUDIO_DIR.glob("vo_*.mp3"):
        old.unlink(missing_ok=True)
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
        [
            ffmpeg_exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
            "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(raw_wav),
        ],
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
    if not m:
        raise RuntimeError(f"Could not measure duration for {audio_path}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def run_align_timing(
    raw_wav: Path, script: str, align_script: Optional[Path], ffmpeg_exe: str, ffprobe_exe: Optional[str]
) -> Tuple[Path, Dict[str, Any]]:
    clean_wav = AUDIO_DIR / "voice_clean.wav"
    timing_json = WORK_DIR / "timing.json"
    sentences_file = WORK_DIR / "sentences.txt"
    sents = [s.strip() for s in re.split(r"(?<=[।?!])\s+", script.replace("\n", " ")) if s.strip()]
    sentences_file.write_text("|".join(sents[:120]), encoding="utf-8")

    if align_script and align_script.is_file():
        cmd = [
            sys.executable, str(align_script), str(raw_wav), str(sentences_file),
            "--trim-silence", str(clean_wav), "--json", str(timing_json),
        ]
        subprocess.run(cmd, check=True)
        timing = json.loads(timing_json.read_text(encoding="utf-8"))
        # Re-verify exact clean_wav duration with ffprobe
        timing["duration"] = round(measure_duration(clean_wav, ffmpeg_exe, ffprobe_exe), 3)
        return clean_wav, timing

    shutil.copy2(raw_wav, clean_wav)
    dur = round(measure_duration(clean_wav, ffmpeg_exe, ffprobe_exe), 3)
    return clean_wav, {"duration": dur, "phrases": [], "sentence_starts": [], "words": []}


# ---------- 6. UNIQUE VISUAL ACQUISITION (GEMINI IMAGE + WIKIMEDIA FALLBACK) ----------
class VisualFetcher:
    def __init__(self, client: genai.Client, img_models: List[str], style_bible: str):
        self.client = client
        self.img_models = img_models
        self.style_bible = style_bible
        self.used_urls: Set[str] = set()
        self.used_hashes: Set[str] = set()
        self.img_gen_exhausted = len(img_models) == 0
        self.consecutive_gen_failures = 0
        self.wiki_backup_terms = [
            "India historical archive", "Kolkata architecture", "Indian Navy ship",
            "Himalaya mountain mist", "Bay of Bengal satellite", "radar station military",
            "vintage newspaper press", "diplomatic summit hall", "night city skyline",
            "cargo port aerial", "parliament building", "courthouse interior",
            "cybersecurity server room", "railway bridge fog", "submarine ocean",
            "border fence night", "vintage map cartography", "secret dossier folder",
        ]
        self.wiki_cursor = 0

    def _fit_1080p(self, im: Image.Image) -> Image.Image:
        im = im.convert("RGB")
        tw, th = VIDEO_WIDTH, VIDEO_HEIGHT
        src_ratio = im.width / max(1, im.height)
        tgt_ratio = tw / th
        if src_ratio > tgt_ratio:
            nh = th
            nw = int(round(th * src_ratio))
        else:
            nw = tw
            nh = int(round(tw / src_ratio))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        left = (nw - tw) // 2
        top = (nh - th) // 2
        return im.crop((left, top, left + tw, top + th))

    def _is_unique_image(self, raw_bytes: bytes) -> bool:
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest in self.used_hashes:
            return False
        self.used_hashes.add(digest)
        return True

    def _try_gemini_image(self, prompt: str) -> Optional[Image.Image]:
        if self.img_gen_exhausted:
            return None
        full_prompt = f"{self.style_bible}. {prompt}. 16:9 widescreen cinematic documentary frame, NO text, NO watermark."
        for model in self.img_models[:2]:
            try:
                if "imagen" in model.lower():
                    res = self.client.models.generate_images(
                        model=model,
                        prompt=full_prompt[:1400],
                        config=types.GenerateImagesConfig(number_of_images=1, aspect_ratio="16:9"),
                    )
                    imgs = getattr(res, "generated_images", None) or []
                    if imgs and getattr(imgs[0], "image", None):
                        raw = imgs[0].image.image_bytes
                        if raw and self._is_unique_image(raw):
                            self.consecutive_gen_failures = 0
                            return self._fit_1080p(Image.open(io.BytesIO(raw)))
                else:
                    res = self.client.models.generate_content(
                        model=model,
                        contents=full_prompt[:1400],
                        config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
                    )
                    for cand in getattr(res, "candidates", []) or []:
                        for part in getattr(cand.content, "parts", []) or []:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                raw = inline.data
                                if isinstance(raw, str):
                                    raw = base64.b64decode(raw)
                                if self._is_unique_image(raw):
                                    self.consecutive_gen_failures = 0
                                    return self._fit_1080p(Image.open(io.BytesIO(raw)))
            except Exception as exc:
                log.warning("Gemini image model %s failed: %s", model, exc)
        self.consecutive_gen_failures += 1
        if self.consecutive_gen_failures >= 3:
            log.info("Switching remaining visual slots to Wikimedia Commons + procedural fallback to avoid quota stalls.")
            self.img_gen_exhausted = True
        return None

    def _query_wikimedia(self, query: str) -> Optional[Image.Image]:
        queries = [query]
        while len(queries) < 4:
            queries.append(self.wiki_backup_terms[self.wiki_cursor % len(self.wiki_backup_terms)])
            self.wiki_cursor += 1

        headers = {"User-Agent": "BongTraceDocumentaryBot/1.0 (educational pipeline)"}
        for q in queries:
            try:
                r = requests.get(
                    "https://commons.wikimedia.org/w/api.php",
                    params={
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": f"{q} filetype:bitmap",
                        "gsrnamespace": 6,
                        "gsrlimit": 12,
                        "prop": "imageinfo",
                        "iiprop": "url|mime|size",
                        "iiurlwidth": 1920,
                        "format": "json",
                    },
                    headers=headers,
                    timeout=12,
                )
                if not r.ok:
                    continue
                pages = list((r.json().get("query", {}) or {}).get("pages", {}).values())
                for pg in pages:
                    infos = pg.get("imageinfo") or []
                    if not infos:
                        continue
                    info = infos[0]
                    mime = info.get("mime", "")
                    if mime not in ("image/jpeg", "image/png", "image/webp"):
                        continue
                    if int(info.get("width", 0)) < 700 or int(info.get("height", 0)) < 400:
                        continue
                    url = info.get("thumburl") or info.get("url")
                    if not url or url in self.used_urls:
                        continue
                    self.used_urls.add(url)
                    img_resp = requests.get(url, headers=headers, timeout=15)
                    if img_resp.ok and len(img_resp.content) > 15000 and self._is_unique_image(img_resp.content):
                        im = Image.open(io.BytesIO(img_resp.content))
                        return self._fit_1080p(im)
            except Exception:
                continue
        return None

    def _procedural_scene(self, idx: int, headline: str) -> Image.Image:
        """Guaranteed unique procedural documentary graphic if all external sources fail."""
        rng = np.random.default_rng(1000 + idx)
        palettes = [(18, 28, 38), (28, 22, 20), (14, 24, 22), (24, 18, 32)]
        base = palettes[idx % len(palettes)]
        arr = np.zeros((VIDEO_HEIGHT, VIDEO_WIDTH, 3), dtype=np.uint8)
        arr[:, :] = base
        # Subtle atmospheric gradient & grid
        yy, xx = np.ogrid[:VIDEO_HEIGHT, :VIDEO_WIDTH]
        cx = int(400 + (idx * 197) % 1120)
        cy = int(250 + (idx * 131) % 580)
        glow = np.exp(-(((xx - cx) / 520.0) ** 2 + ((yy - cy) / 360.0) ** 2))
        arr = np.clip(arr + (glow[..., None] * np.array([65, 45, 35])), 0, 255).astype(np.uint8)
        im = Image.fromarray(arr)
        d = ImageDraw.Draw(im)
        for g in range(0, VIDEO_WIDTH, 120):
            d.line([(g, 0), (g, VIDEO_HEIGHT)], fill=(38, 46, 56), width=1)
        for g in range(0, VIDEO_HEIGHT, 120):
            d.line([(0, g), (VIDEO_WIDTH, g)], fill=(38, 46, 56), width=1)
        # Abstract radar / data waveform unique per idx
        pts = []
        for x in range(120, VIDEO_WIDTH - 120, 40):
            y = 540 + int(180 * math.sin(x / 95.0 + idx * 0.7) * math.cos(x / 210.0 - idx * 0.3) + rng.integers(-25, 25))
            pts.append((x, y))
        d.line(pts, fill=(208, 49, 45), width=4)
        d.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], outline=(242, 165, 65), width=4)
        return im

    def fetch_unique_image(self, idx: int, prompt: str, wiki_query: str, headline: str, out_path: Path) -> Path:
        if out_path.is_file() and out_path.stat().st_size > 10000:
            return out_path
        im = self._try_gemini_image(prompt)
        if im is None:
            im = self._query_wikimedia(wiki_query)
        if im is None:
            im = self._procedural_scene(idx, headline)
        im.save(out_path, quality=92)
        return out_path


# ---------- 7. EVIDENCE-BOARD / ARCHIVAL / VINTAGE STYLING ----------
def style_scene_frame(
    raw_img_path: Path,
    scene: Dict[str, Any],
    fonts: Dict[str, Optional[str]],
    out_path: Path,
) -> Path:
    """Transform each raw 1080p image into a distinct visual_type frame per bengali-documentary style-guide."""
    vtype = scene["visual_type"]
    headline = scene["scene_headline"]
    src = Image.open(raw_img_path).convert("RGB").resize((VIDEO_WIDTH, VIDEO_HEIGHT), Image.Resampling.LANCZOS)
    f_mono = load_font(fonts["mono"], 34)
    f_serif = load_font(fonts["serif"], 54)
    RED = (208, 49, 45)

    if vtype == "FULL_BLEED_CINEMATIC":
        out = ImageEnhance.Contrast(src).enhance(1.12)
        out = ImageEnhance.Color(out).enhance(1.06)

    elif vtype == "SILHOUETTE_DRAMA":
        dark = ImageEnhance.Brightness(src).enhance(0.58)
        dark = ImageEnhance.Contrast(dark).enhance(1.38)
        arr = np.asarray(dark, dtype=np.float32)
        yy, xx = np.ogrid[:VIDEO_HEIGHT, :VIDEO_WIDTH]
        vig = 1.0 - 0.55 * np.clip(((xx - VIDEO_WIDTH / 2) / (VIDEO_WIDTH * 0.55)) ** 2 + ((yy - VIDEO_HEIGHT / 2) / (VIDEO_HEIGHT * 0.55)) ** 2, 0, 1)
        out = Image.fromarray(np.clip(arr * vig[..., None], 0, 255).astype(np.uint8))

    elif vtype == "MAP_FOCUS":
        # Dark teal evidence board + tinted map inset + red target pin
        board = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT), (22, 40, 42))
        bd = ImageDraw.Draw(board)
        for gx in range(0, VIDEO_WIDTH, 160):
            bd.line([(gx, 0), (gx, VIDEO_HEIGHT)], fill=(30, 52, 54), width=2)
        for gy in range(0, VIDEO_HEIGHT, 160):
            bd.line([(0, gy), (VIDEO_WIDTH, gy)], fill=(30, 52, 54), width=2)
        gray = src.convert("L").convert("RGB").resize((1560, 860), Image.Resampling.LANCZOS)
        tinted = Image.blend(gray, Image.new("RGB", gray.size, (112, 150, 150)), 0.35)
        board.paste(tinted, (180, 110))
        bd.rectangle([180, 110, 1740, 970], outline=(234, 227, 210), width=6)
        px, py = 620 + (scene["scene_id"] * 97) % 680, 320 + (scene["scene_id"] * 61) % 380
        bd.ellipse([px - 58, py - 58, px + 58, py + 58], outline=RED, width=6)
        bd.ellipse([px - 12, py - 12, px + 12, py + 12], fill=RED)
        bd.rectangle([px + 30, py - 24, px + 460, py + 24], fill=(14, 16, 20))
        bd.text((px + 45, py - 16), headline[:22], font=load_font(fonts["mono"], 26), fill=(242, 238, 226))
        out = board

    elif vtype == "ARCHIVAL_CLIPPING":
        # Cream newspaper press board + made-up masthead + yellow highlighter sweep
        paper = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT), (228, 218, 196))
        pd = ImageDraw.Draw(paper)
        for gy in range(40, VIDEO_HEIGHT, 44):
            pd.line([(80, gy), (VIDEO_WIDTH - 80, gy)], fill=(208, 198, 176), width=2)
        pd.line([(120, 170), (VIDEO_WIDTH - 120, 170)], fill=(40, 36, 32), width=6)
        pd.line([(120, 182), (VIDEO_WIDTH - 120, 182)], fill=(40, 36, 32), width=2)
        pd.text((130, 86), "THE BENGAL CHRONICLE  |  ARCHIVAL EDITION", font=f_serif, fill=(36, 32, 28))
        # Highlighted headline bar in #f5d42d
        pd.rectangle([120, 210, 1460, 280], fill=(245, 212, 45))
        pd.text((140, 220), headline, font=load_font(fonts["mono"], 40), fill=(24, 20, 18))
        inset = src.convert("L").convert("RGB").resize((1120, 630), Image.Resampling.LANCZOS)
        paper.paste(inset, (140, 320))
        pd.rectangle([140, 320, 1260, 950], outline=(40, 36, 32), width=5)
        # Side dossier notes & stamp
        pd.rectangle([1320, 320, 1780, 950], fill=(238, 230, 210), outline=(180, 168, 145), width=3)
        pd.text((1355, 360), f"FILE #{scene['scene_id']:03d}", font=f_mono, fill=RED)
        pd.text((1355, 425), "STATUS: VERIFIED", font=load_font(fonts["mono"], 26), fill=(40, 36, 32))
        pd.rectangle([1355, 510, 1720, 610], outline=RED, width=6)
        pd.text((1385, 536), "CLASSIFIED", font=load_font(fonts["serif"], 46), fill=RED)
        out = paper

    elif vtype == "EVIDENCE_CARD":
        board = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT), (26, 30, 36))
        bd = ImageDraw.Draw(board)
        for gx in range(0, VIDEO_WIDTH, 180):
            bd.line([(gx, 0), (gx, VIDEO_HEIGHT)], fill=(36, 42, 50), width=1)
        for gy in range(0, VIDEO_HEIGHT, 180):
            bd.line([(0, gy), (VIDEO_WIDTH, gy)], fill=(36, 42, 50), width=1)
        card = src.resize((1160, 652), Image.Resampling.LANCZOS)
        paper_w, paper_h = 1220, 760
        polaroid = Image.new("RGB", (paper_w, paper_h), (234, 227, 210))
        polaroid.paste(card, (30, 30))
        pdraw = ImageDraw.Draw(polaroid)
        pdraw.text((38, 700), f"EXHIBIT {scene['scene_id']:02d}  //  {headline}", font=load_font(fonts["mono"], 30), fill=(35, 32, 30))
        rot_pol = polaroid.convert("RGBA").rotate(-2.5 if scene["scene_id"] % 2 else 2.5, expand=True, resample=Image.Resampling.BICUBIC)
        board_rgba = board.convert("RGBA")
        px = (VIDEO_WIDTH - rot_pol.width) // 2
        py = (VIDEO_HEIGHT - rot_pol.height) // 2
        board_rgba.alpha_composite(rot_pol, (px, py))
        bd2 = ImageDraw.Draw(board_rgba)
        bd2.ellipse([VIDEO_WIDTH // 2 - 14, py + 12, VIDEO_WIDTH // 2 + 14, py + 40], fill=RED + (255,))
        bd2.line([(160, 140), (VIDEO_WIDTH // 2, py + 26), (1760, 180)], fill=RED + (210,), width=4)
        out = board_rgba.convert("RGB")

    elif vtype == "DATA_GRAPHIC":
        bg = ImageEnhance.Brightness(src).enhance(0.32)
        bd = ImageDraw.Draw(bg)
        for gx in range(0, VIDEO_WIDTH, 120):
            bd.line([(gx, 0), (gx, VIDEO_HEIGHT)], fill=(32, 42, 56), width=1)
        bd.rectangle([140, 130, 1780, 920], outline=(60, 75, 95), width=3)
        bd.text((190, 170), f"DATA BRIEF  //  {headline}", font=load_font(fonts["mono"], 36), fill=(242, 165, 65))
        rng = np.random.default_rng(scene["scene_id"] * 17)
        for b in range(7):
            bx = 240 + b * 205
            bh = int(rng.integers(180, 520))
            col = RED if b == 5 else (70, 130, 160)
            bd.rectangle([bx, 820 - bh, bx + 130, 820], fill=col)
        out = bg

    elif vtype == "SPLIT_SCREEN":
        left_crop = src.crop((0, 0, VIDEO_WIDTH // 2, VIDEO_HEIGHT))
        right_crop = src.crop((VIDEO_WIDTH // 2, 0, VIDEO_WIDTH, VIDEO_HEIGHT))
        left_tint = Image.blend(left_crop, Image.new("RGB", left_crop.size, (130, 24, 24)), 0.32)
        right_tint = Image.blend(ImageEnhance.Contrast(right_crop).enhance(1.15), Image.new("RGB", right_crop.size, (20, 60, 75)), 0.18)
        canvas = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT))
        canvas.paste(left_tint, (0, 0))
        canvas.paste(right_tint, (VIDEO_WIDTH // 2, 0))
        cd = ImageDraw.Draw(canvas)
        cd.line([(VIDEO_WIDTH // 2, 0), (VIDEO_WIDTH // 2, VIDEO_HEIGHT)], fill=(234, 227, 210), width=8)
        out = canvas

    else:  # QUOTE_SCENE
        dark = ImageEnhance.Brightness(src).enhance(0.42)
        qd = ImageDraw.Draw(dark)
        qd.rectangle([160, 220, 1760, 820], outline=(234, 227, 210), width=4)
        qd.rectangle([160, 220, 182, 820], fill=RED)
        qd.text((230, 280), "RECORDED TESTIMONY", font=f_mono, fill=(242, 165, 65))
        qd.text((230, 380), headline, font=f_serif, fill=(245, 240, 230))
        out = dark

    out.save(out_path, quality=92)
    return out_path


def render_vintage_insert(
    raw_img_path: Path, headline: str, dur: float, fonts: Dict[str, Optional[str]], out_mp4: Path
) -> Path:
    """Render a vintage 2D silent-film insert (sepia, boiling ink, scratches, gate weave, iris wipe) per vintage_engine.py."""
    total_frames = max(60, int(round(dur * VIDEO_FPS)))
    base_rgb = Image.open(raw_img_path).convert("RGB").resize((VIDEO_WIDTH, VIDEO_HEIGHT), Image.Resampling.LANCZOS)
    arr0 = np.asarray(base_rgb, dtype=np.float32)
    g = arr0.mean(axis=2, keepdims=True)
    sep = np.clip(np.concatenate([g * 1.07, g * 0.95, g * 0.78], axis=2), 0, 255).astype(np.uint8)
    sep_pil = Image.fromarray(sep)

    yy, xx = np.ogrid[:VIDEO_HEIGHT, :VIDEO_WIDTH]
    vig = (1.0 - 0.62 * np.clip(((xx - VIDEO_WIDTH / 2) / (VIDEO_WIDTH * 0.58)) ** 2 + ((yy - VIDEO_HEIGHT / 2) / (VIDEO_HEIGHT * 0.58)) ** 2, 0, 1))[..., None].astype(np.float32)
    full_r = math.hypot(VIDEO_WIDTH / 2, VIDEO_HEIGHT / 2)
    f_serif = load_font(fonts["serif"], 76)

    proc = subprocess.Popen(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{VIDEO_WIDTH}x{VIDEO_HEIGHT}", "-r", str(VIDEO_FPS), "-i", "-",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out_mp4),
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    intertitle_start = int(total_frames * 0.72)

    for fi in range(total_frames):
        t = fi / VIDEO_FPS
        r = np.random.default_rng(fi + 11)
        if fi >= intertitle_start:
            im = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT), (18, 14, 10))
            d = ImageDraw.Draw(im)
            d.rectangle([180, 140, VIDEO_WIDTH - 180, VIDEO_HEIGHT - 140], outline=(200, 180, 140), width=4)
            d.rectangle([200, 160, VIDEO_WIDTH - 200, VIDEO_HEIGHT - 160], outline=(200, 180, 140), width=1)
            for cx, cy in ((200, 160), (VIDEO_WIDTH - 200, 160), (200, VIDEO_HEIGHT - 160), (VIDEO_WIDTH - 200, VIDEO_HEIGHT - 160)):
                d.ellipse([cx - 12, cy - 12, cx + 12, cy + 12], fill=(178, 40, 32))
            w = f_serif.getbbox(headline)[2]
            d.text(((VIDEO_WIDTH - w) / 2, 460), headline, font=f_serif, fill=(232, 218, 190))
            d.line([(VIDEO_WIDTH / 2 - 160, 575), (VIDEO_WIDTH / 2 + 160, 575)], fill=(178, 40, 32), width=4)
            fr = np.asarray(im, dtype=np.float32)
        else:
            fr = np.asarray(sep_pil, dtype=np.float32)

        fr *= 0.93 + 0.07 * r.random()
        fr = fr * vig + r.normal(0, 12, (VIDEO_HEIGHT, VIDEO_WIDTH, 1))
        out = np.clip(fr, 0, 255).astype(np.uint8)
        for _ in range(int(r.integers(0, 3))):
            sx = int(r.integers(0, VIDEO_WIDTH))
            cv2.line(out, (sx, 0), (sx + int(r.integers(-18, 18)), VIDEO_HEIGHT), (235, 225, 200), 1)
        for _ in range(int(r.integers(2, 7))):
            cv2.circle(out, (int(r.integers(0, VIDEO_WIDTH)), int(r.integers(0, VIDEO_HEIGHT))), int(r.integers(1, 4)), (25, 18, 12), -1)

        M = np.float32([[1, 0, r.normal(0, 1.4)], [0, 1, r.normal(0, 1.8)]])
        out = cv2.warpAffine(out, M, (VIDEO_WIDTH, VIDEO_HEIGHT), borderMode=cv2.BORDER_REFLECT)

        if t < 0.6:
            rad = full_r * (t / 0.6)
            mask = (((xx - VIDEO_WIDTH / 2) ** 2 + (yy - VIDEO_HEIGHT / 2) ** 2) <= rad * rad).astype(np.float32)[..., None]
            out = (out * mask).astype(np.uint8)
        elif t > dur - 0.5:
            rad = full_r * max(0.0, (dur - t) / 0.5)
            mask = (((xx - VIDEO_WIDTH / 2) ** 2 + (yy - VIDEO_HEIGHT / 2) ** 2) <= rad * rad).astype(np.float32)[..., None]
            out = (out * mask).astype(np.uint8)

        proc.stdin.write(cv2.cvtColor(out, cv2.COLOR_RGB2BGR).tobytes())

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Vintage insert rendering failed")
    return out_mp4


def generate_board_loop(out_mp4: Path, duration: float = 12.0) -> Path:
    """Create a subtle dark-teal evidence-board fallback clip for splice_kinetic.py."""
    if out_mp4.is_file():
        return out_mp4
    rng = np.random.default_rng(42)
    bg = np.zeros((VIDEO_HEIGHT, VIDEO_WIDTH, 3), dtype=np.float32) + np.array([22, 34, 36], dtype=np.float32)
    noise = cv2.resize(rng.random((VIDEO_HEIGHT // 20, VIDEO_WIDTH // 20)).astype(np.float32), (VIDEO_WIDTH, VIDEO_HEIGHT))
    bg += (noise[..., None] - 0.5) * 12
    for g in range(0, VIDEO_WIDTH, 160):
        bg[:, g : g + 2] += 8
    for g in range(0, VIDEO_HEIGHT, 160):
        bg[g : g + 2, :] += 8
    img = np.clip(bg, 0, 255).astype(np.uint8)
    png_path = WORK_DIR / "board_bg.png"
    cv2.imwrite(str(png_path), img)
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", str(png_path),
            "-t", f"{duration:.2f}", "-r", str(VIDEO_FPS), "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", str(out_mp4),
        ],
        check=True,
    )
    return out_mp4


# ---------- 8. STORY-MATCHED BGM SYNTHESIS & TIMELINE PLANNING ----------
def synthesize_story_bgm(mood: str, out_wav: Path, length_sec: float = 90.0) -> Path:
    """Synthesize a clean 90s stereo documentary music bed tailored to story mood for sound_bed.py --bgm."""
    SR = 48000
    N = int(SR * length_sec)
    t = np.arange(N, dtype=np.float32) / SR

    mood_chords = {
        "thriller": [(55.0, 0.9), (65.41, 0.55), (82.41, 0.45), (110.0, 0.30), (164.81, 0.16)],
        "geopolitics": [(48.99, 0.9), (73.42, 0.55), (97.99, 0.45), (146.83, 0.28), (196.0, 0.14)],
        "mystery": [(51.91, 0.9), (61.74, 0.55), (77.78, 0.45), (116.54, 0.30), (155.56, 0.16)],
        "history": [(58.27, 0.9), (87.31, 0.55), (116.54, 0.45), (146.83, 0.32), (220.0, 0.16)],
    }
    freqs = mood_chords.get(mood, mood_chords["thriller"])

    pad_l = np.zeros(N, dtype=np.float32)
    pad_r = np.zeros(N, dtype=np.float32)
    for idx, (f, amp) in enumerate(freqs):
        vibrato = np.sin(2 * np.pi * (0.06 + 0.015 * idx) * t) * 1.4
        pad_l += amp * np.sin(2 * np.pi * f * t + vibrato)
        pad_r += amp * np.sin(2 * np.pi * (f * 1.002) * t + vibrato + 0.6)

    swell = 0.65 + 0.35 * np.sin(2 * np.pi * t / 18.0) ** 2
    pulse_hz = 2.0 if mood in ("thriller", "geopolitics") else 1.333
    pulse = 0.80 + 0.20 * (np.sin(2 * np.pi * pulse_hz * t) ** 4)
    stereo = np.stack([pad_l * swell * pulse, pad_r * swell * pulse], axis=1)
    stereo /= np.abs(stereo).max() + 1e-9
    stereo *= 0.28

    # Smooth loop ends so sound_bed.py crossfades seamlessly
    fade = int(3.0 * SR)
    stereo[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
    stereo[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)[:, None]

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((np.clip(stereo, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    log.info("Synthesized story BGM (%s): %s", mood, out_wav)
    return out_wav


def _run_splice_chapter(task: Tuple[Path, Path]) -> Path:
    splice_script, cfg_path = task
    subprocess.run([sys.executable, str(splice_script), str(cfg_path)], check=True)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    return Path(cfg["out_video"])


def build_and_render_video(
    meta: Dict[str, Any],
    duration: float,
    timing: Dict[str, Any],
    styled_assets: List[Path],
    vintage_idx: int,
    vintage_mp4: Path,
    board_mp4: Path,
    scripts: Dict[str, Optional[Path]],
    ffmpeg_exe: str,
) -> Path:
    """Build storyboard.json, cues.json, sound_bed, and parallel 1080p chapters via splice_kinetic.py."""
    scenes = meta["scenes"]
    n_scenes = len(scenes)
    total_frames = int(round(duration * VIDEO_FPS))
    exact_dur = total_frames / VIDEO_FPS

    # Snap scene cut times near speech phrase pauses where natural
    phrases = timing.get("phrases", [])
    pause_ends = [float(p["start"]) for p in phrases if p.get("start", 0) > 1.0]
    cuts = [0.0]
    for i in range(1, n_scenes):
        ideal = exact_dur * i / n_scenes
        if pause_ends:
            nearest = min(pause_ends, key=lambda x: abs(x - ideal))
            if abs(nearest - ideal) < 3.0 and nearest > cuts[-1] + 4.0:
                ideal = nearest
        cuts.append(round(ideal, 3))
    cuts.append(exact_dur)

    # Build inserts, kinetic overlays (every <=4s), storyboard.json, and SFX cues
    inserts: List[List[Any]] = []
    overlays: List[Dict[str, Any]] = []
    storyboard: List[Dict[str, Any]] = []
    cues: Dict[str, Any] = {
        "duration": exact_dur,
        "pop": [],
        "whoosh": [],
        "swipe": [],
        "tick": [],
        "ping": [],
        "highlight": [],
        "glitch": [],
        "thud": [],
        "boom": [],
        "riser": [],
        "silence_drops": [],
        "tension": [],
        "film": [],
    }

    for i, sc in enumerate(scenes):
        t0, t1 = cuts[i], cuts[i + 1]
        asset_path = str(vintage_mp4 if i == vintage_idx else styled_assets[i])
        do_burn = (i % 4 == 2) and (i != vintage_idx)
        inserts.append([t0, t1, asset_path, do_burn, sc["camera_motion"]])

        sfx = sc.get("sfx", "whoosh")
        if sfx in cues and isinstance(cues[sfx], list):
            if sfx == "riser":
                cues["riser"].append([max(0.0, t0 - 1.5), 1.5])
            else:
                cues[sfx].append(round(t0, 2))
        else:
            cues["whoosh"].append(round(t0, 2))

        if i == vintage_idx:
            cues["film"].append([round(t0, 2), round(t1, 2)])
        if i == int(n_scenes * 0.72):
            cues["riser"].append([max(0.0, t0 - 1.6), 1.6])
            cues["silence_drops"].append([max(0.0, t0 - 0.9), round(t0, 2)])
            cues["boom"].append(round(t0, 2))
            cues["tension"].append(round(t0, 2))

        ko = dict(sc["kinetic_overlay"])
        if i == n_scenes - 1:
            ov_t0 = max(t0 + 0.3, t1 - 5.2)
            ov_t1 = max(ov_t0 + 2.0, t1 - 0.4)
            cues["glitch"].append(round(max(t0, t1 - 1.4), 2))
        else:
            ov_t0 = round(t0 + 0.35, 2)
            ov_t1 = round(min(t1 - 0.25, ov_t0 + 3.4), 2)
        if ov_t1 > ov_t0 + 0.4:
            ko["t0"] = ov_t0
            ko["t1"] = ov_t1
            overlays.append(ko)
            cues["pop"].append(ov_t0)

        # Add intermediate micro-beat captions every ~4.0s within long scenes (satisfies <=4s hold rule)
        cur_t = ov_t1 + 1.2
        sub_idx = 0
        while cur_t + 2.6 < t1 - 0.5 and i < n_scenes - 1:
            sub_idx += 1
            overlays.append({
                "kind": "caption",
                "main": sc["scene_headline"],
                "highlight": sc["scene_headline"].split()[0] if sc["scene_headline"] else "",
                "t0": round(cur_t, 2),
                "t1": round(min(t1 - 0.25, cur_t + 2.8), 2),
            })
            cues["tick"].append(round(cur_t, 2))
            cur_t += 4.2

        storyboard.append({
            "idx": sc["scene_id"],
            "t0": t0,
            "t1": t1,
            "type": "VINTAGE_INSERT" if i == vintage_idx else sc["visual_type"],
            "text": ko.get("main", ""),
            "line": sc.get("image_prompt", "")[:140],
            "camera": sc["camera_motion"],
            "sfx": sfx,
        })

    sb_json = WORK_DIR / "storyboard.json"
    sb_json.write_text(json.dumps(storyboard, ensure_ascii=False, indent=2), encoding="utf-8")
    if scripts.get("make_storyboard_html"):
        subprocess.run(
            [sys.executable, str(scripts["make_storyboard_html"]), str(sb_json), str(OUTPUT_DIR / "storyboard.html")],
            check=True,
        )

    cues_json = WORK_DIR / "cues.json"
    cues_json.write_text(json.dumps(cues, indent=2), encoding="utf-8")

    # Audio sound bed via sound_bed.py
    bgm_file = Path(BGM_PATH) if (BGM_PATH and os.path.isfile(BGM_PATH)) else synthesize_story_bgm(
        meta.get("bgm_mood", "thriller"), AUDIO_DIR / "bgm.wav"
    )
    bed_wav = AUDIO_DIR / "bed.wav"
    if scripts.get("sound_bed"):
        subprocess.run(
            [sys.executable, str(scripts["sound_bed"]), str(cues_json), str(bed_wav), "--bgm", str(bgm_file)],
            check=True,
        )
    else:
        shutil.copy2(bgm_file, bed_wav)

    # Render 1080p chapters in parallel using splice_kinetic.py (6 scenes per chapter = 10 chapters)
    splice_script = scripts.get("splice_kinetic")
    if not splice_script:
        raise RuntimeError("splice_kinetic.py not found in extracted skills")

    scenes_per_chap = max(4, math.ceil(n_scenes / 10))
    chapter_tasks: List[Tuple[Path, Path]] = []
    chap_outputs: List[Path] = []

    for ci, start_idx in enumerate(range(0, n_scenes, scenes_per_chap)):
        end_idx = min(n_scenes, start_idx + scenes_per_chap)
        c_t0 = cuts[start_idx]
        c_t1 = cuts[end_idx]
        # Exact frame-aligned duration for clean concatenation
        f0 = int(round(c_t0 * VIDEO_FPS))
        f1 = int(round(c_t1 * VIDEO_FPS))
        c_dur = (f1 - f0) / VIDEO_FPS
        if c_dur <= 0:
            continue

        c_inserts = []
        for ins in inserts[start_idx:end_idx]:
            c_inserts.append([round(ins[0] - c_t0, 4), round(ins[1] - c_t0, 4), ins[2], ins[3], ins[4]])

        c_overlays = []
        for ov in overlays:
            if ov["t1"] > c_t0 and ov["t0"] < c_t1:
                ov_copy = dict(ov)
                ov_copy["t0"] = round(max(0.0, ov["t0"] - c_t0), 4)
                ov_copy["t1"] = round(min(c_dur, ov["t1"] - c_t0), 4)
                if ov_copy["t1"] > ov_copy["t0"] + 0.1:
                    c_overlays.append(ov_copy)

        chap_mp4 = CHAPTERS_DIR / f"chap_{ci:02d}.mp4"
        chap_cfg = CHAPTERS_DIR / f"chap_{ci:02d}.json"
        chap_cfg.write_text(
            json.dumps({
                "duration": c_dur,
                "board_video": str(board_mp4),
                "inserts": c_inserts,
                "kinetic_overlays": c_overlays,
                "out_video": str(chap_mp4),
            }),
            encoding="utf-8",
        )
        chapter_tasks.append((splice_script, chap_cfg))
        chap_outputs.append(chap_mp4)

    max_workers = min(4, max(1, os.cpu_count() or 2))
    log.info("Rendering %d 1080p chapters across %d parallel workers...", len(chapter_tasks), max_workers)
    with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(_run_splice_chapter, chapter_tasks))

    chap_list = CHAPTERS_DIR / "chapters.txt"
    chap_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in chap_outputs) + "\n", encoding="utf-8")
    video_silent = WORK_DIR / "video_silent.mp4"
    subprocess.run(
        [ffmpeg_exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(chap_list), "-c", "copy", str(video_silent)],
        check=True,
    )

    final_mp4 = OUTPUT_DIR / "final_documentary.mp4"
    voice_clean = AUDIO_DIR / "voice_clean.wav"
    mix_script = scripts.get("mix_and_mux")
    if mix_script and mix_script.is_file():
        subprocess.run(["bash", str(mix_script), str(video_silent), str(voice_clean), str(bed_wav), str(final_mp4)], check=True)
    else:
        subprocess.run(
            [
                ffmpeg_exe, "-y", "-loglevel", "error", "-i", str(video_silent), "-i", str(voice_clean), "-i", str(bed_wav),
                "-filter_complex", "[1:a]aresample=48000,asplit=2[v1][v2];[2:a]aformat=channel_layouts=mono[b];[b][v1]sidechaincompress=threshold=0.05:ratio=6:attack=20:release=300[bd];[bd][v2]amix=inputs=2:normalize=0,loudnorm=I=-14:TP=-1.5[a]",
                "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final_mp4),
            ],
            check=True,
        )
    return final_mp4


# ---------- 9. BENGALI THUMBNAIL ----------
def create_thumbnail(
    fetcher: VisualFetcher, meta: Dict[str, Any], fonts: Dict[str, Optional[str]], out_jpg: Path
) -> Path:
    bg_path = WORK_DIR / "thumb_bg.jpg"
    fetcher.fetch_unique_image(
        999,
        meta.get("thumbnail_prompt", meta.get("topic", "dramatic documentary")),
        meta.get("topic_slug", "history mystery").replace("-", " "),
        meta.get("thumbnail_badge_en", "SECRET"),
        bg_path,
    )
    im = Image.open(bg_path).convert("RGBA").resize((1280, 720), Image.Resampling.LANCZOS)

    # Smooth bottom gradient scrim for crisp Bengali text readability
    scrim = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    for y in range(320, 720):
        alpha = int(235 * ((y - 320) / 400.0) ** 1.2)
        sd.line([(0, y), (1280, y)], fill=(8, 10, 14, alpha))
    im = Image.alpha_composite(im, scrim)
    d = ImageDraw.Draw(im)

    # Top-left red English badge
    badge = sanitize_ascii_upper(meta.get("thumbnail_badge_en"), "TOP SECRET", 4)
    f_badge = load_font(fonts["mono"] or fonts["serif"], 34)
    bw = f_badge.getbbox(badge)[2]
    d.rectangle([48, 42, 48 + bw + 44, 104], fill=(208, 49, 45, 250))
    d.text((70, 54), badge, font=f_badge, fill=(255, 255, 255, 255))

    # Crisp Bengali main text
    bn_text = str(meta.get("thumbnail_text_bn", "আসল সত্য কী?")).strip()
    f_bn = load_font(fonts["bengali"], 94)
    # Shrink font slightly if text is wide
    for sz in (94, 80, 68):
        f_bn = load_font(fonts["bengali"], sz)
        if f_bn.getbbox(bn_text)[2] <= 1160:
            break
    tw = f_bn.getbbox(bn_text)[2]
    tx = max(48, (1280 - tw) // 2)
    ty = 555

    # Thick dark outline + bright yellow fill
    for ox in range(-5, 6, 2):
        for oy in range(-5, 6, 2):
            d.text((tx + ox, ty + oy), bn_text, font=f_bn, fill=(0, 0, 0, 240))
    d.text((tx, ty), bn_text, font=f_bn, fill=(255, 215, 0, 255))

    im.convert("RGB").save(out_jpg, quality=95)
    log.info("Saved Bengali thumbnail: %s", out_jpg)
    return out_jpg


# ---------- 10. YOUTUBE UPLOAD & TELEGRAM DELIVERY ----------
def upload_to_youtube(
    yt, video_path: Path, thumb_path: Path, meta: Dict[str, Any]
) -> Tuple[str, str, str]:
    publish_dt = datetime.now(timezone.utc) + timedelta(hours=SCHEDULE_HOURS)
    publish_utc = publish_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    publish_ist = (publish_dt + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p IST")

    body = {
        "snippet": {
            "title": meta["title"][:98],
            "description": meta["seo_description"],
            "tags": meta.get("tags", []),
            "categoryId": "27",
            "defaultLanguage": "bn",
            "defaultAudioLanguage": "bn",
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_utc,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(video_path), chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            log.info("YouTube upload progress: %.1f%%", status.progress() * 100.0)

    vid_id = resp["id"]
    yt_url = f"https://youtu.be/{vid_id}"
    log.info("YouTube upload complete: %s (scheduled %s)", yt_url, publish_utc)

    try:
        yt.thumbnails().set(videoId=vid_id, media_body=MediaFileUpload(str(thumb_path))).execute()
        log.info("YouTube custom thumbnail uploaded for %s", vid_id)
    except Exception as exc:
        log.warning("Thumbnail upload warning: %s", exc)

    return vid_id, yt_url, publish_ist


# ---------- MAIN PIPELINE ----------
def main() -> None:
    tg = TelegramBot(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)
    try:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is missing.")

        ffmpeg_exe, ffprobe_exe = setup_ffmpeg()
        skills = extract_skills()
        fonts = resolve_fonts()

        tg_instruction = tg.fetch_instruction()
        directive = MANUAL_TOPIC or tg_instruction

        tg.send(
            "🎬 BongTrace Auto Documentary Pipeline শুরু হয়েছে!\n"
            f"📌 নির্দেশনা: {directive if directive else 'Auto Trending Discovery (used_topics.json চেক করা হচ্ছে)'}"
        )

        client = genai.Client(api_key=GEMINI_API_KEY)
        text_models, img_models = discover_gemini_models(client)
        used_entries = load_used_topics()
        headlines = fetch_trending_headlines()

        yt = None
        recent_yt_titles: List[str] = []
        if YT_TOKEN:
            yt = build_youtube_client()
            recent_yt_titles = fetch_recent_yt_titles(yt)

        meta = generate_seo_and_scenes(
            client, text_models, directive, used_entries, recent_yt_titles, headlines, skills["docs"], SCENE_COUNT
        )
        (OUTPUT_DIR / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        tg.send(
            f"✅ টপিক ও ৬০-সিন ব্লুপ্রিন্ট তৈরি হয়েছে:\n"
            f"🎯 টপিক: {meta['topic']}\n"
            f"📺 টাইটেল: {meta['title']}\n"
            f"🗣️ ~২৬০০ শব্দের বাংলা স্ক্রিপ্ট ও ভয়েসওভার তৈরি হচ্ছে..."
        )

        script = generate_20min_script(client, text_models, meta)
        raw_wav = asyncio.run(synthesize_voice(script, ffmpeg_exe))
        voice_clean, timing = run_align_timing(raw_wav, script, skills["scripts"].get("align_timing"), ffmpeg_exe, ffprobe_exe)

        if timing["duration"] < 960.0:
            log.info("Duration %.1fs < 960s; expanding script for ~20 min target...", timing["duration"])
            script = expand_script_if_short(client, text_models, meta, script)
            raw_wav = asyncio.run(synthesize_voice(script, ffmpeg_exe))
            voice_clean, timing = run_align_timing(raw_wav, script, skills["scripts"].get("align_timing"), ffmpeg_exe, ffprobe_exe)

        duration = timing["duration"]
        mins, secs = divmod(int(duration), 60)
        tg.send(f"🎙️ বাংলা ভয়েসওভার সম্পন্ন ({mins} মিনিট {secs:02d} সেকেন্ড)।\n🎨 ৬০+ ইউনিক 1080p ভিজ্যুয়াল ও কাইনেটিক ভিডিও রেন্ডার হচ্ছে...")

        fetcher = VisualFetcher(client, img_models, meta.get("style_bible", "Cinematic investigative documentary"))
        styled_assets: List[Path] = []
        for idx, sc in enumerate(meta["scenes"]):
            raw_p = SCENES_DIR / f"raw_{idx:03d}.jpg"
            styled_p = STYLED_DIR / f"styled_{idx:03d}.jpg"
            fetcher.fetch_unique_image(idx, sc["image_prompt"], sc["wikimedia_query"], sc["scene_headline"], raw_p)
            style_scene_frame(raw_p, sc, fonts, styled_p)
            styled_assets.append(styled_p)

        vintage_idx = int(len(meta["scenes"]) * 0.72)
        vintage_dur = max(6.0, duration / len(meta["scenes"]))
        vintage_mp4 = render_vintage_insert(
            SCENES_DIR / f"raw_{vintage_idx:03d}.jpg",
            meta["scenes"][vintage_idx]["scene_headline"],
            vintage_dur,
            fonts,
            WORK_DIR / "vintage_insert.mp4",
        )
        board_mp4 = generate_board_loop(WORK_DIR / "board_bg.mp4")

        final_mp4 = build_and_render_video(
            meta, duration, timing, styled_assets, vintage_idx, vintage_mp4, board_mp4, skills["scripts"], ffmpeg_exe
        )
        if not final_mp4.is_file() or final_mp4.stat().st_size < 100000:
            raise RuntimeError("Rendered final_documentary.mp4 is missing or empty.")

        thumb_jpg = create_thumbnail(fetcher, meta, fonts, OUTPUT_DIR / "thumbnail.jpg")

        yt_id, yt_url, publish_ist = "", "YT_TOKEN missing", "Not scheduled"
        if yt is not None:
            tg.send("📤 YouTube-এ 1080p ভিডিও ও থাম্বনেইল আপলোড হচ্ছে (২ ঘণ্টা পরের জন্য শিডিউল)...")
            yt_id, yt_url, publish_ist = upload_to_youtube(yt, final_mp4, thumb_jpg, meta)

        save_used_topic(meta["topic"], meta["title"], meta.get("topic_slug", ""), yt_id)

        repo = os.getenv("GITHUB_REPOSITORY", "")
        run_id = os.getenv("GITHUB_RUN_ID", "")
        artifact_url = (
            f"https://github.com/{repo}/actions/runs/{run_id}"
            if repo and run_id
            else f"https://github.com/{repo}/actions"
        )

        tg.send_photo(
            thumb_jpg,
            f"🎉 BongTrace ডকুমেন্টারি তৈরি ও শিডিউল সম্পন্ন!\n\n"
            f"📺 Title: {meta['title']}\n"
            f"⏱️ Duration: {mins}:{secs:02d}\n"
            f"🔗 YouTube (Private -> Live at {publish_ist}):\n{yt_url}\n\n"
            f"📦 Artifact Download (Facebook Upload-এর জন্য):\n{artifact_url}",
        )

        fb_text = str(meta.get("facebook_post", "")).replace("[YOUTUBE_LINK]", yt_url).replace("[YOUR LINK]", yt_url)
        hashtags_str = " ".join(meta.get("hashtags", []))
        if hashtags_str and hashtags_str not in fb_text:
            fb_text = f"{fb_text}\n\n{hashtags_str}"

        tg.send(
            f"📘 Facebook-এ কপি-পেস্ট করার জন্য রেডি পোস্ট:\n\n"
            f"Title: {meta['title']}\n\n"
            f"{fb_text}\n\n"
            f"📌 YouTube Pin Comment:\n{meta.get('pin_comment', '')}"
        )
        log.info("Pipeline completed cleanly.")

    except Exception:
        tb = traceback.format_exc()
        log.error("Pipeline failed:\n%s", tb)
        repo = os.getenv("GITHUB_REPOSITORY", "")
        run_id = os.getenv("GITHUB_RUN_ID", "")
        run_url = f"https://github.com/{repo}/actions/runs/{run_id}" if repo and run_id else ""
        tg.send(f"⚠️ BongTrace Pipeline Error:\n{tb[-3200:]}\n\nLogs: {run_url}")
        sys.exit(1)


if __name__ == "__main__":
    main()
