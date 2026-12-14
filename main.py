```python
#!/usr/bin/env python3
"""
BongTrace Automated 20-Minute Bengali Documentary Pipeline for GitHub Actions (ubuntu-latest)
=============================================================================================
Automatically unzips BongTrace_Viral_SEO_v2.zip and bengali-documentary-skill-v6.zip
directly from the repository root and uses their bundled scripts/ folder:
  - align_timing.py, sound_bed.py, splice_kinetic.py, mix_and_mux.sh, make_storyboard_html.py

Required Environment Variables (GitHub Secrets):
  - TELEGRAM_TOKEN      : Telegram Bot API token
  - TELEGRAM_CHAT_ID    : Target Telegram chat/user ID
  - GEMINI_API_KEY      : Google Gemini API key (google-genai SDK)
  - YT_TOKEN            : YouTube OAuth2 token JSON (raw JSON, base64 JSON, or file path)

Optional Environment Variables:
  - MANUAL_TOPIC        : Fallback topic if no unread Telegram message is found
  - BGM_PATH            : Optional path to a custom instrumental BGM (.mp3/.wav/.mp4)
  - VIDEO_WIDTH         : Default 1280 (set 1920 for Full HD 1080p)
  - VIDEO_HEIGHT        : Default 720  (set 1080 for Full HD 1080p)
  - VIDEO_FPS           : Default 24   (set 30 for 30fps)
  - SCENE_COUNT         : Default 60   (60 unique visuals)
  - SCHEDULE_HOURS      : Default 2    (YouTube Private scheduled publish delay in hours)
"""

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

# =============================================================================
# LOGGING & CONFIGURATION
# =============================================================================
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
SKILLS_EXTRACT_DIR = WORK_DIR / "_extracted_skills"
SCENES_DIR = WORK_DIR / "scenes"
CLIPS_DIR = WORK_DIR / "clips"
AUDIO_DIR = WORK_DIR / "audio"
ARTIFACTS_DIR = WORK_DIR / "artifacts"

for _d in (WORK_DIR, SKILLS_EXTRACT_DIR, SCENES_DIR, CLIPS_DIR, AUDIO_DIR, ARTIFACTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


# =============================================================================
# AUTO-UNZIP SKILL ARCHIVES & FFMPEG / FFPROBE DISCOVERY
# =============================================================================
def auto_extract_skill_zips(search_dir: Path = BASE_DIR) -> List[Path]:
    """
    Automatically find and extract BongTrace_Viral_SEO_v2.zip and
    bengali-documentary-skill-v6.zip (or any skill .zip files in the repo)
    into WORK_DIR/_extracted_skills/ so no manual unzipping is required.
    """
    extracted_dirs: List[Path] = []
    zip_files = sorted(
        p for p in search_dir.glob("*.zip")
        if p.is_file() and not str(p.resolve()).startswith(str(WORK_DIR))
    )
    if not zip_files:
        log.info("No .zip skill archives found in %s; checking existing scripts/ folders.", search_dir)
        return extracted_dirs

    for zpath in zip_files:
        target_dir = SKILLS_EXTRACT_DIR / zpath.stem
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(zpath, "r") as zf:
                zf.extractall(target_dir)
            extracted_dirs.append(target_dir)
            log.info("Auto-extracted skill archive: %s -> %s", zpath.name, target_dir)
        except zipfile.BadZipFile as exc:
            log.warning("Skipping invalid zip archive %s: %s", zpath.name, exc)

    # Ensure extracted shell scripts have executable permissions
    for sh_file in SKILLS_EXTRACT_DIR.rglob("*.sh"):
        try:
            sh_file.chmod(sh_file.stat().st_mode | 0o111)
        except OSError:
            pass

    return extracted_dirs


def setup_ffmpeg_environment() -> Tuple[str, Optional[str]]:
    """Ensure imageio_ffmpeg's ffmpeg binary is on PATH for all subprocess & skill scripts."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    shim_dir = WORK_DIR / "_bin"
    shim_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg_link = shim_dir / "ffmpeg"
    if not ffmpeg_link.exists():
        try:
            ffmpeg_link.symlink_to(ffmpeg_exe)
        except OSError:
            shutil.copy2(ffmpeg_exe, ffmpeg_link)
            ffmpeg_link.chmod(0o755)

    os.environ["PATH"] = f"{shim_dir}:{os.environ.get('PATH', '')}"
    ffprobe_exe = shutil.which("ffprobe")
    log.info("FFmpeg binary: %s | FFprobe binary: %s", ffmpeg_exe, ffprobe_exe or "fallback-ffmpeg")
    return ffmpeg_exe, ffprobe_exe


def find_skill_script(filename: str) -> Optional[Path]:
    """Locate bundled bengali-documentary-skill-v6 scripts from auto-extracted zips or repo folders."""
    # 1. Check auto-extracted zip directories first
    if SKILLS_EXTRACT_DIR.exists():
        for p in SKILLS_EXTRACT_DIR.rglob(filename):
            if p.is_file():
                return p

    # 2. Check standard unzipped repo layouts
    candidates = [
        BASE_DIR / "scripts" / filename,
        BASE_DIR / "bengali-documentary" / "scripts" / filename,
        BASE_DIR / "skills" / "bengali-documentary" / "scripts" / filename,
        BASE_DIR / filename,
    ]
    for p in candidates:
        if p.is_file():
            return p

    for p in BASE_DIR.rglob(filename):
        if p.is_file() and not str(p.resolve()).startswith(str(ARTIFACTS_DIR)):
            return p
    return None


def find_font(candidates: List[str]) -> Optional[str]:
    """Return the first existing font path from candidates."""
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def resolve_fonts() -> Dict[str, Optional[str]]:
    """Find Serif, Mono, and Bengali TTF fonts on ubuntu-latest."""
    serif = find_font([
        "/usr/share/fonts/truetype/crosextra/Caladea-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSerifBold.ttf",
    ])
    mono = find_font([
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    ])
    bengali = find_font([
        str(BASE_DIR / "fonts" / "NotoSansBengali-Bold.ttf"),
        str(BASE_DIR / "fonts" / "HindSiliguri-Bold.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSerifBengali-Bold.ttf",
        "/usr/share/fonts/truetype/lohit-bengali/Lohit-Bengali.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
    ])
    if not bengali:
        try:
            out = subprocess.check_output(
                ["fc-list", ":lang=bn", "file"], text=True, stderr=subprocess.DEVNULL
            )
            for line in out.splitlines():
                fpath = line.split(":")[0].strip()
                if fpath.endswith((".ttf", ".otf")) and os.path.isfile(fpath):
                    bengali = fpath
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


# =============================================================================
# 1. TELEGRAM BOT INTEGRATION
# =============================================================================
class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)
        self.enabled = bool(token and chat_id)
        self.base_url = f"https://api.telegram.org/bot{token}" if token else ""

    def send_message(self, text: str, parse_mode: Optional[str] = None) -> None:
        if not self.enabled:
            log.info("[Telegram Disabled] %s", text[:160])
            return
        max_len = 4000
        chunks = [text[i : i + max_len] for i in range(0, len(text), max_len)] or [""]
        for chunk in chunks:
            payload: Dict[str, Any] = {
                "chat_id": self.chat_id,
                "text": chunk,
                "disable_web_page_preview": False,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            for attempt in range(3):
                try:
                    resp = requests.post(
                        f"{self.base_url}/sendMessage", json=payload, timeout=20
                    )
                    if resp.ok:
                        break
                    if parse_mode and resp.status_code == 400:
                        payload.pop("parse_mode", None)
                        continue
                    log.warning("Telegram sendMessage status %s: %s", resp.status_code, resp.text[:200])
                except Exception as exc:
                    log.warning("Telegram sendMessage attempt %d failed: %s", attempt + 1, exc)
                    time.sleep(2)

    def send_photo(self, photo_path: Path, caption: str = "") -> None:
        if not self.enabled or not photo_path.is_file():
            return
        safe_caption = caption[:1020]
        for attempt in range(3):
            try:
                with open(photo_path, "rb") as fh:
                    resp = requests.post(
                        f"{self.base_url}/sendPhoto",
                        data={"chat_id": self.chat_id, "caption": safe_caption},
                        files={"photo": fh},
                        timeout=45,
                    )
                if resp.ok:
                    return
                log.warning("Telegram sendPhoto status %s: %s", resp.status_code, resp.text[:200])
            except Exception as exc:
                log.warning("Telegram sendPhoto attempt %d failed: %s", attempt + 1, exc)
                time.sleep(2)

    def fetch_latest_instruction(self) -> Optional[str]:
        """Read the latest instruction from TELEGRAM_CHAT_ID and acknowledge offset."""
        if not self.enabled:
            return None
        try:
            resp = requests.get(
                f"{self.base_url}/getUpdates",
                params={"limit": 30, "timeout": 5},
                timeout=15,
            )
            if not resp.ok:
                log.warning("Telegram getUpdates failed: %s", resp.text[:200])
                return None
            updates = resp.json().get("result", [])
            if not updates:
                return None

            latest_text = None
            max_update_id = 0
            for upd in updates:
                uid = int(upd.get("update_id", 0))
                if uid > max_update_id:
                    max_update_id = uid
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat", {})
                if str(chat.get("id", "")) != self.chat_id:
                    continue
                txt = (msg.get("text") or msg.get("caption") or "").strip()
                if txt and not txt.startswith("/start"):
                    latest_text = txt

            if max_update_id > 0:
                try:
                    requests.get(
                        f"{self.base_url}/getUpdates",
                        params={"offset": max_update_id + 1, "limit": 1},
                        timeout=10,
                    )
                except Exception:
                    pass
            return latest_text
        except Exception as exc:
            log.warning("Telegram fetch_latest_instruction error: %s", exc)
            return None


# =============================================================================
# 2. GEMINI MODEL DISCOVERY & TWO-CALL CONTENT ENGINE
# =============================================================================
def discover_active_gemini_models(client: genai.Client) -> Tuple[str, Optional[str]]:
    """Query client.models.list() to dynamically pick active text and optional image models."""
    text_candidates: List[str] = []
    image_candidates: List[str] = []

    for m in client.models.list():
        raw_name = getattr(m, "name", "") or ""
        short_name = raw_name.replace("models/", "")
        actions = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
        actions_lower = [str(a).lower() for a in actions]
        low = short_name.lower()

        if any(skip in low for skip in ("embedding", "aqa", "bison", "gecko", "veo", "lyria", "tts", "audio")):
            continue

        if "imagen" in low or ("image" in low and "gemini" in low):
            image_candidates.append(short_name)
            continue

        if "gemini" in low:
            if not actions_lower or any("generatecontent" in a for a in actions_lower):
                text_candidates.append(short_name)

    priority = [
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
        "gemini-2.0-flash-001",
        "gemini-1.5-pro",
        "gemini-1.5-flash",
    ]
    selected_text = None
    for pref in priority:
        for cand in text_candidates:
            if cand == pref or cand.startswith(pref + "-"):
                selected_text = cand
                break
        if selected_text:
            break
    if not selected_text:
        if not text_candidates:
            raise RuntimeError("No active Gemini text generation model found via client.models.list().")
        selected_text = text_candidates[0]

    selected_image = None
    for pref in ("imagen-3.0-generate-002", "imagen-3.0-generate-001", "gemini-2.5-flash-image", "gemini-2.0-flash-exp-image-generation"):
        for cand in image_candidates:
            if pref in cand:
                selected_image = cand
                break
        if selected_image:
            break

    log.info("Selected Gemini text model: %s | image model: %s", selected_text, selected_image or "None (fallback enabled)")
    return selected_text, selected_image


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    """Safely parse JSON even if wrapped in markdown fences."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            raise
        return json.loads(match.group(0))


def generate_seo_and_scenes_json(
    client: genai.Client, model_name: str, topic: str, scene_count: int = 60
) -> Dict[str, Any]:
    """
    Call 1: Generate Viral SEO Metadata, Facebook Post, Thumbnail Text/Prompt,
    and 60 Unique Visual Scene Prompts in strict JSON following BongTrace_Viral_SEO_v2
    and bengali-documentary-skill-v6.
    """
    prompt = f"""You are the Lead Producer & YouTube SEO Architect for **BongTrace** (Bengali investigative, history, geopolitics & mystery documentaries for West Bengal & Bangladesh audiences, 13+ / Not Made for Kids).

USER TOPIC / INSTRUCTION:
{topic}

Follow these STRICT rules from BongTrace Viral SEO v2 & Bengali Documentary v6:
1. **title**: Max 70 characters, Bengali script hook + English/Banglish keyword (format: `Bengali script hook | English or Banglish keyword`), high CTR, honest, no all-caps, no hashtags.
2. **seo_description**: Natural Bengali script (keep under 1,350 characters so UTF-8 bytes stay well below YouTube's 5,000-byte limit).
   - First 150 chars: strong hook + main keyword.
   - 120-180 word documentary summary.
   - 6 curiosity-driven Bengali Chapters starting at `00:00` up to `19:30`.
   - Subscribe CTA for BongTrace.
   - Exact 13+ Disclaimer: `Disclaimer: This video is an original educational documentary intended for general and mature audiences (13+), not made for kids. Based on publicly available news reports, historical archives, and documented claims. Ongoing investigations are presented neutrally as allegations, and unproven mysteries are shared strictly as claims.`
   - End with 4 hashtags (`#BongTrace`, `#BanglaDocumentary`, + 2 topic-specific).
3. **tags**: Array of 15 tags (total combined comma-separated length < 460 chars, each < 30 chars) covering English, Roman Banglish, Bengali script, plus `BongTrace` and `Bangla Documentary`.
4. **hashtags**: Array of 4 hashtags (`#BongTrace`, `#BanglaDocumentary`, + 2 topic-specific).
5. **pin_comment**: One sharp Bengali opinion question to drive comments.
6. **facebook_post**: Engaging ready-to-publish Bengali Facebook post with hook, curiosity gap, bullet teaser, call-to-action with `[YOUTUBE_LINK]` placeholder, and 4 hashtags.
7. **thumbnail_text_bn**: 2 to 4 powerful Bengali words for the thumbnail overlay (adds emotion/curiosity, does NOT repeat the title).
8. **thumbnail_badge_en**: Short 2-3 word English/number badge (e.g. `TOP SECRET`, `30 YEARS HIDDEN`, `REAL OR FAKE?`).
9. **thumbnail_prompt**: High-CTR 16:9 English visual prompt (max 3 visual elements, dramatic rim lighting, split-screen contrast or investigative clue, clean composition, text-free, no watermarks).
10. **style_bible**: One concise paragraph locking a single cohesive visual style (color palette, lighting, documentary aesthetic) so all {scene_count} scenes feel like one film.
11. **scenes**: EXACTLY {scene_count} unique scenes covering a 20-minute documentary arc (Act 1 Hook -> Act 2 Investigation -> Act 3 Evidence & Twists -> Act 4 Climax & Option A vs Option B Debate).
    - NEVER repeat the same `visual_type` twice in a row. Choose from: `FULL_BLEED_CINEMATIC`, `MAP_FOCUS`, `ARCHIVAL_CLIPPING`, `EVIDENCE_CARD`, `QUOTE_SCENE`, `DATA_GRAPHIC`, `SILHOUETTE_DRAMA`, `SPLIT_SCREEN`.
    - `camera_motion` MUST alternate across `zoom_in`, `zoom_out`, `pan_left`, `pan_right` (NEVER `none`).
    - `kinetic_overlay`: English UPPERCASE text only (for clean DejaVuSansMono/Caladea rendering). `kind` must be one of: `date_year`, `time_badge`, `location_bar`, `stat_pop`, `quote_badge`, `caption`, `callout`, `split_cta` (use `split_cta` on scene {scene_count}!).
    - `sfx`: One of `whoosh`, `swipe`, `pop`, `ping`, `highlight`, `tick`, `thud`, `boom`, `glitch`, `riser` (zero silent transitions).
    - `image_prompt`: Det
