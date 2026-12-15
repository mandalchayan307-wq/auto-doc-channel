#!/usr/bin/env python3
"""
BongTrace Autonomous Documentary Engine (Pro v7).
- Live Trending Topics via Google Search Grounding + Telegram Instructions + used_topics.json
- Pro Human-Like Bengali Narration via Gemini Audio TTS (voice: Charon) -- NO edge-tts
- Direct execution of bengali-documentary-skill-v6 scripts:
  board_engine.py, vintage_engine.py, align_timing.py, make_storyboard_html.py,
  splice_kinetic.py, sound_bed.py, mix_and_mux.sh
- Google Flow Pro video generation via Playwright + rotating FLOW_COOKIES_1/2/3
- High-CTR Bengali Thumbnail (HindSiliguri-Bold.ttf)
- Strict "BongTrace" channel check before YouTube scheduled upload
- --test mode for fast 2-minute Telegram verification preview
"""

from __future__ import annotations

import argparse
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
import wave
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import cv2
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
log = logging.getLogger("BongTracePro")

# ---------- CONFIGURATION ----------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
YT_TOKEN = os.getenv("YT_TOKEN", "").strip()
YT_CLIENT_SECRET = os.getenv("YT_CLIENT_SECRET", "").strip()
MANUAL_TOPIC = os.getenv("MANUAL_TOPIC", "").strip()
BGM_PATH = os.getenv("BGM_PATH", "").strip()

FLOW_COOKIES_RAW = [
    os.getenv("FLOW_COOKIES_1", "").strip(),
    os.getenv("FLOW_COOKIES_2", "").strip(),
    os.getenv("FLOW_COOKIES_3", "").strip(),
]

VIDEO_WIDTH = 1920
VIDEO_HEIGHT = 1080
VIDEO_FPS = 30
SCHEDULE_HOURS = float(os.getenv("SCHEDULE_HOURS", "2"))
CHARON_VOICE = "Charon"

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
WORK_DIR = BASE_DIR / "build_output"
SKILLS_DIR = WORK_DIR / "_extracted_skills"
SCENES_DIR = WORK_DIR / "scenes"
STYLED_DIR = WORK_DIR / "styled_scenes"
FLOW_DIR = WORK_DIR / "flow_clips"
BOARD_DIR = WORK_DIR / "board_chunks"
CHAPTERS_DIR = WORK_DIR / "chapters"
AUDIO_DIR = WORK_DIR / "audio"
FONTS_DIR = WORK_DIR / "fonts"
USED_TOPICS_FILE = BASE_DIR / "used_topics.json"

for _d in (
    OUTPUT_DIR, WORK_DIR, SKILLS_DIR, SCENES_DIR, STYLED_DIR,
    FLOW_DIR, BOARD_DIR, CHAPTERS_DIR, AUDIO_DIR, FONTS_DIR,
):
    _d.mkdir(parents=True, exist_ok=True)


# ---------- 0. SKILL EXTRACTION, FFMPEG & FONTS ----------
def extract_skills(search_dir: Path = BASE_DIR) -> Dict[str, Any]:
    for zpath in sorted(search_dir.glob("*.zip")):
        if not zpath.is_file() or str(zpath.resolve()).startswith(str(WORK_DIR)):
            continue
        target = SKILLS_DIR / zpath.stem
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "r") as zf:
            zf.extractall(target)
        log.info("Extracted skill zip: %s -> %s", zpath.name, target)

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
            docs[str(p.relative_to(SKILLS_DIR))] = p.read_text(encoding="utf-8", errors="ignore")

    scripts = {
        "board_engine": _find("board_engine.py"),
        "vintage_engine": _find("vintage_engine.py"),
        "align_timing": _find("align_timing.py"),
        "make_storyboard_html": _find("make_storyboard_html.py"),
        "sound_bed": _find("sound_bed.py"),
        "splice_kinetic": _find("splice_kinetic.py"),
        "mix_and_mux": _find("mix_and_mux.sh"),
    }
    missing = [k for k, v in scripts.items() if v is None]
    if missing:
        raise RuntimeError(f"Required skill scripts missing from zip: {missing}")
    return {"docs": docs, "scripts": scripts}


def setup_ffmpeg() -> Tuple[str, Optional[str]]:
    sys_ffmpeg = shutil.which("ffmpeg")
    sys_ffprobe = shutil.which("ffprobe")
    if sys_ffmpeg and sys_ffprobe:
        log.info("System FFmpeg: %s | FFprobe: %s", sys_ffmpeg, sys_ffprobe)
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
    return ffmpeg_exe, shutil.which("ffprobe")


def resolve_fonts() -> Dict[str, Optional[str]]:
    """Prioritize HindSiliguri-Bold.ttf for viral thumbnails, plus Caladea-Bold and DejaVuSansMono-Bold."""
    def _pick(paths: List[str]) -> Optional[str]:
        return next((p for p in paths if os.path.isfile(p)), None)

    serif = _pick([
        "/usr/share/fonts/truetype/crosextra/Caladea-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    ])
    mono = _pick([
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    ])

    hind_candidates = [
        str(BASE_DIR / "fonts" / "HindSiliguri-Bold.ttf"),
        str(FONTS_DIR / "HindSiliguri-Bold.ttf"),
        "/usr/share/fonts/truetype/hind/HindSiliguri-Bold.ttf",
    ]
    bengali = _pick(hind_candidates)
    if not bengali:
        dest = FONTS_DIR / "HindSiliguri-Bold.ttf"
        for url in (
            "https://github.com/google/fonts/raw/main/ofl/hindsiliguri/HindSiliguri-Bold.ttf",
            "https://raw.githubusercontent.com/itfoundry/hind-siliguri/master/build/HindSiliguri-Bold.ttf",
        ):
            try:
                r = requests.get(url, timeout=25)
                if r.ok and len(r.content) > 30000:
                    dest.write_bytes(r.content)
                    bengali = str(dest)
                    log.info("Downloaded HindSiliguri-Bold.ttf -> %s", dest)
                    break
            except Exception as exc:
                log.warning("HindSiliguri download attempt failed: %s", exc)

    if not bengali:
        bengali = _pick([
            str(BASE_DIR / "fonts" / "NotoSansBengali-Bold.ttf"),
            "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerifBengali-Bold.ttf",
        ])

    log.info("Fonts -> serif: %s | mono: %s | bengali: %s", serif, mono, bengali)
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
            log.info("[TG] %s", text[:220])
            return
        for i in range(0, max(1, len(text)), 3900):
            chunk = text[i : i + 3900]
            for attempt in range(3):
                try:
                    r = requests.post(
                        f"{self.base}/sendMessage",
                        json={"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": False},
                        timeout=25,
                    )
                    if r.ok:
                        break
                except Exception as exc:
                    log.warning("TG send error (%d): %s", attempt + 1, exc)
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
                        timeout=60,
                    )
                if r.ok:
                    return
            except Exception as exc:
                log.warning("TG photo error (%d): %s", attempt + 1, exc)
                time.sleep(2)

    def send_video(self, path: Path, caption: str = "") -> bool:
        if not self.enabled or not path.is_file():
            return False
        for attempt in range(3):
            try:
                with open(path, "rb") as fh:
                    r = requests.post(
                        f"{self.base}/sendVideo",
                        data={"chat_id": self.chat_id, "caption": caption[:1000], "supports_streaming": "true"},
                        files={"video": fh},
                        timeout=240,
                    )
                if r.ok:
                    return True
                log.warning("TG sendVideo status %s: %s", r.status_code, r.text[:300])
            except Exception as exc:
                log.warning("TG video error (%d): %s", attempt + 1, exc)
                time.sleep(3)
        return False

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


# ---------- 2. TOPIC MEMORY & REFERENCE FETCH ----------
def load_used_topics() -> List[Dict[str, str]]:
    if not USED_TOPICS_FILE.is_file():
        return []
    try:
        raw = json.loads(USED_TOPICS_FILE.read_text(encoding="utf-8"))
        out: List[Dict[str, str]] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append({"topic": item.strip(), "title": "", "slug": item.strip().lower()})
                elif isinstance(item, dict) and item.get("topic"):
                    out.append(item)
        return out
    except Exception:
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


def fetch_url_context_if_any(directive: Optional[str]) -> str:
    if not directive:
        return ""
    urls = re.findall(r"https?://\S+", directive)
    if not urls:
        return ""
    snippets: List[str] = []
    for u in urls[:2]:
        try:
            r = requests.get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            if r.ok:
                clean = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.DOTALL | re.IGNORECASE)
                clean = re.sub(r"<[^>]+>", " ", clean)
                clean = re.sub(r"\s+", " ", clean).strip()
                snippets.append(f"SOURCE ({u}): {clean[:3000]}")
        except Exception:
            pass
    return "\n".join(snippets)


def fetch_trending_rss() -> List[str]:
    feeds = [
        "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
        "https://news.google.com/rss?hl=bn&gl=IN&ceid=IN:bn",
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
    return headlines[:18]


# ---------- 3. YOUTUBE AUTH & STRICT BONGTRACE CHANNEL GUARD ----------
def _parse_secret_json(raw: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    s = raw.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        try:
            return json.loads(base64.b64decode(s).decode("utf-8"))
        except Exception:
            return None


def inspect_youtube_channel() -> Tuple[Optional[Any], str, List[str]]:
    """Build YouTube client and return (yt_client, channel_title, recent_titles)."""
    if not YT_TOKEN:
        return None, "", []
    token_info = _parse_secret_json(YT_TOKEN)
    if not token_info:
        log.warning("YT_TOKEN is not valid JSON/base64.")
        return None, "", []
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
    yt = build("youtube", "v3", credentials=creds)

    ch = yt.channels().list(part="snippet,contentDetails", mine=True).execute()
    items = ch.get("items", [])
    if not items:
        return yt, "", []
    channel_title = (items[0].get("snippet", {}).get("title") or "").strip()
    recent_titles: List[str] = []
    try:
        uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        vids = yt.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=8).execute()
        recent_titles = [v["snippet"]["title"] for v in vids.get("items", []) if v.get("snippet", {}).get("title")]
    except Exception:
        pass
    log.info("Authenticated YouTube channel title: '%s'", channel_title)
    return yt, channel_title, recent_titles


# ---------- 4. GEMINI MODEL DISCOVERY (TEXT, AUDIO/CHARON, IMAGE) ----------
def discover_gemini_models(client: genai.Client) -> Tuple[List[str], List[str], List[str]]:
    text_cands, tts_cands, img_cands = [], [], []
    for m in client.models.list():
        name = (getattr(m, "name", "") or "").replace("models/", "")
        low = name.lower()
        actions = [
            str(a).lower()
            for a in (getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or [])
        ]
        if any(x in low for x in ("embedding", "aqa", "bison", "gecko", "veo", "lyria", "live")):
            continue
        if "tts" in low:
            tts_cands.append(name)
        elif "imagen" in low or ("image" in low and ("gemini" in low or "nano-banana" in low)):
            img_cands.append(name)
        elif "gemini" in low and (not actions or any("generatecontent" in a for a in actions)):
            text_cands.append(name)

    def _order(cands: List[str], prefs: List[str]) -> List[str]:
        ordered: List[str] = []
        for pref in prefs:
            for c in cands:
                if (c == pref or c.startswith(pref + "-")) and c not in ordered:
                    ordered.append(c)
        for c in cands:
            if c not in ordered:
                ordered.append(c)
        return ordered

    ordered_text = _order(
        text_cands,
        [
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-2.0-flash",
        ],
    )
    ordered_tts = _order(tts_cands, ["gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"])
    for fallback_tts in ("gemini-2.5-flash-preview-tts", "gemini-2.5-pro-preview-tts"):
        if fallback_tts not in ordered_tts:
            ordered_tts.append(fallback_tts)
    ordered_img = _order(img_cands, ["imagen-3.0-generate-002", "imagen-4.0-fast-generate-001", "gemini-2.5-flash-image"])

    if not ordered_text:
        raise RuntimeError("No active Gemini text models found via client.models.list().")
    log.info("Gemini text models: %s", ordered_text[:5])
    log.info("Gemini TTS (Charon) models: %s", ordered_tts[:4])
    log.info("Gemini image models: %s", ordered_img[:4] or ["none"])
    return ordered_text, ordered_tts, ordered_img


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
    s = str(text or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9\s\.\,\-\:\!\?\/\%\$\+']", " ", s)
    s = re.sub(r"\s+", " ", s).strip().upper()
    if not s:
        return fallback
    return " ".join(s.split()[:max_words])


def call_gemini_with_fallback(
    client: genai.Client, models: List[str], prompt: str, config: types.GenerateContentConfig
) -> str:
    last_err: Optional[Exception] = None
    dead_models: List[str] = []
    succeeded_model: Optional[str] = None
    try:
        for m in list(models):
            try:
                resp = client.models.generate_content(model=m, contents=prompt, config=config)
                txt = (resp.text or "").strip()
                if txt:
                    succeeded_model = m
                    return txt
            except Exception as exc:
                last_err = exc
                err_s = str(exc)
                log.warning("Gemini model %s failed: %s", m, err_s[:220])
                if "404" in err_s or "NOT_FOUND" in err_s:
                    dead_models.append(m)
        # Second pass only across non-404 models if first pass failed
        for m in list(models):
            if m in dead_models:
                continue
            time.sleep(3)
            try:
                resp = client.models.generate_content(model=m, contents=prompt, config=config)
                txt = (resp.text or "").strip()
                if txt:
                    succeeded_model = m
                    return txt
            except Exception as exc:
                last_err = exc
                log.warning("Gemini model %s retry failed: %s", m, str(exc)[:220])
        raise RuntimeError(f"All Gemini text models failed: {last_err}")
    finally:
        for dm in dead_models:
            if dm in models and len(models) > 1:
                models.remove(dm)
        if succeeded_model and succeeded_model in models:
            models.remove(succeeded_model)
            models.insert(0, succeeded_model)


# ---------- 5. REAL-TIME TRENDING DISCOVERY (GOOGLE SEARCH GROUNDING) ----------
def research_trending_topic(
    client: genai.Client,
    text_models: List[str],
    directive: Optional[str],
    url_context: str,
    used_entries: List[Dict[str, str]],
    recent_yt_titles: List[str],
    rss_headlines: List[str],
) -> str:
    """Use Google Search grounding + live RSS to pick/verify a fresh trending documentary topic."""
    used_list = "\n".join(f"- {e.get('topic', '')} | {e.get('title', '')}" for e in used_entries[-40:]) or "None"
    yt_list = "\n".join(f"- {t}" for t in recent_yt_titles) or "None"
    rss_list = "\n".join(f"- {h}" for h in rss_headlines) or "Unavailable"
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if directive:
        prompt = (
            f"Today is {today_str}. Research and verify real facts, dates, locations, key people, and dramatic turning points "
            f"for this BongTrace Bengali documentary directive:\n{directive}\n\n"
            f"{url_context}\n\n"
            "Return a dense, verified factual research dossier (dates, numbers, key locations, controversies, and why Bengali viewers will care right now)."
        )
    else:
        prompt = (
            f"Today is {today_str}. Use Google Search to check what mysteries, unsolved crimes, geopolitical crises, cyber scams, "
            f"aviation/maritime incidents, or viral stories are trending RIGHT NOW in India, Bangladesh, and global YouTube documentaries.\n\n"
            f"LIVE RSS HEADLINES:\n{rss_list}\n\n"
            f"RECENT CHANNEL VIDEOS (avoid overlap):\n{yt_list}\n\n"
            f"ALREADY COVERED TOPICS (STRICTLY FORBIDDEN — NEVER REPEAT OR REVERSE):\n{used_list}\n\n"
            "RULES:\n"
            "1. Pick ONE ultra-high-curiosity, timely trending mystery, unsolved case, geopolitical flashpoint, or real-life viral documentary topic.\n"
            "2. NEVER pick generic textbook topics (such as Netaji, Tagore, Titanic, Bermuda Triangle) unless there is major breaking news about it TODAY.\n"
            "3. Output a detailed verified research dossier with: Chosen Topic, Why Trending Today, Exact Verified Timeline/Dates/Places/Numbers, Main Contradiction/Twist, and 3-5 Source Citations."
        )

    # Try with Google Search grounding tool first
    for m in text_models[:3]:
        try:
            resp = client.models.generate_content(
                model=m,
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.6,
                    max_output_tokens=4096,
                ),
            )
            if resp and (resp.text or "").strip():
                log.info("Topic research grounded via Google Search (%s)", m)
                return resp.text.strip()
        except Exception as exc:
            log.warning("Google Search grounding on %s skipped (%s); trying plain text.", m, exc)

    return call_gemini_with_fallback(
        client, text_models, prompt, types.GenerateContentConfig(temperature=0.7, max_output_tokens=4096)
    )


def enforce_yt_metadata_limits(data: Dict[str, Any]) -> Dict[str, Any]:
    title = re.sub(r"\s+", " ", str(data.get("title", "")).replace("#", "")).strip()
    if len(title) > 70:
        title = title[:67].rstrip(" |,-") + "..."
    data["title"] = title or "গোপন রহস্যের আসল সত্য | Viral Bangla Documentary"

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
    data["hashtags"] = hashtags[:4]

    while len(desc.encode("utf-8")) > 4600:
        lines = desc.splitlines()
        if len(lines) > 4:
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
    research_dossier: str,
    skill_docs: Dict[str, str],
    scene_count: int,
    is_test: bool,
) -> Dict[str, Any]:
    doc_skill = next((v[:3000] for k, v in skill_docs.items() if "bengali-documentary" in k and "SKILL" in k), "")
    seo_skill = next((v[:3000] for k, v in skill_docs.items() if "viral-video-seo" in k and "SKILL" in k), "")
    dur_label = "2-minute preview" if is_test else "20-minute full documentary"

    prompt = f"""You are the Lead Producer & YouTube SEO Architect for **BongTrace** (Bengali investigative, geopolitics & mystery documentaries for West Bengal & Bangladesh audiences, 13+ / Not Made for Kids).

VERIFIED RESEARCH DOSSIER:
{research_dossier}

SKILL GUIDELINES:
{doc_skill}
{seo_skill}

Return ONLY valid JSON (no markdown fences) for this {dur_label} with these exact keys:
1. "topic": Clear English + Bengali topic title.
2. "topic_slug": Short lowercase hyphenated English slug (3-6 words).
3. "narrative_structure": One of ("Chronological Thriller", "Investigative Myth-Buster", "Geopolitical Chessboard", "Dual-Perspective Mystery").
4. "hook_style": One of ("Live Action Scene", "Shocking Contradiction", "Direct Personal Impact", "Leaked Clue").
5. "bgm_mood": One of ("thriller", "geopolitics", "mystery", "history").
6. "title": <=70 chars, format `Bengali script hook | English or Banglish keyword`, high CTR, no hashtags, no full caps.
7. "seo_description": Natural Bengali script (<=1250 chars so UTF-8 bytes < 4500), hook in first 150 chars, summary, {"3" if is_test else "6"} Bengali Chapters starting at `00:00`, Subscribe CTA for BongTrace, exact 13+ Disclaimer, and 4 hashtags.
8. "tags": Array of 15 tags (<450 chars total, each <28 chars) covering English, Roman Banglish, Bengali script, plus `BongTrace`, `Bangla Documentary`.
9. "hashtags": Array of 4 hashtags (`#BongTrace`, `#BanglaDocumentary`, + 2 topic hashtags).
10. "pin_comment": One sharp Bengali opinion question.
11. "facebook_post": Ready-to-copy Bengali Facebook post with Title, curiosity hook, `[YOUTUBE_LINK]` placeholder, and 4 hashtags.
12. "thumbnail_text_bn": 2-4 punchy Bengali words for thumbnail (max curiosity/shock, NEVER repeats the title verbatim).
13. "thumbnail_badge_en": 2-3 English/number words (e.g. `TOP SECRET`, `CASE UNSOLVED`).
14. "thumbnail_prompt": Dramatic 16:9 high-contrast English visual prompt (max 3 elements, rim lighting, dark background, text-free).
15. "style_bible": Concise visual style lock paragraph for the entire film.
16. "board_meta": Object for `board_engine.py` & `vintage_engine.py` (strictly ASCII UPPERCASE):
    - "map_query": 2-4 word English map search query for Wikimedia (e.g. "Bay of Bengal map", "Eastern Europe map")
    - "year_top": short date/month e.g. "14 DECEMBER"
    - "year_main": 4-digit year or short code e.g. "2026"
    - "thesis_top": short claim e.g. "NOT AN ACCIDENT."
    - "thesis_main": 2-3 word twist e.g. "A COVER UP"
    - "end_title": 2-4 word end card e.g. "THE SILENT FILE"
    - "end_sub": 2-4 word subtitle e.g. "UNSOLVED MYSTERY"
    - "stamp_text": 1 word stamp e.g. "CLASSIFIED" or "DISPUTED"
    - "vintage_location": 2-3 word location & date for vintage silent-film map e.g. "KOLKATA · 1998"
    - "vintage_intertitle": 3 short lines (array of 3 strings) for vintage silent-film intertitle card
17. "scenes": Array of EXACTLY {scene_count} unique scenes covering the documentary arc.
    Each scene MUST have:
    - "scene_id": 1..{scene_count}
    - "visual_type": Rotate without repeating consecutively across: `FLOW_CINEMATIC`, `BOARD_EVIDENCE`, `FULL_BLEED_CINEMATIC`, `BOARD_MAP`, `ARCHIVAL_CLIPPING`, `SILHOUETTE_DRAMA`, `BOARD_DOSSIER`, `SPLIT_SCREEN`
    - "image_prompt": Detailed 16:9 English cinematic prompt inheriting style_bible, text-free, no watermark
    - "flow_prompt": Rich cinematic motion video prompt (camera movement + atmospheric action, text-free) suitable for Google Flow Veo
    - "wikimedia_query": Concise 2-4 word English Wikimedia Commons search phrase
    - "scene_headline": Short 3-5 word English UPPERCASE headline
    - "camera_motion": Alternate `zoom_in`, `zoom_out`, `pan_left`, `pan_right`
    - "sfx": One of `whoosh`, `swipe`, `pop`, `ping`, `highlight`, `tick`, `thud`, `boom`, `glitch`, `riser`
    - "kinetic_overlay": ASCII UPPERCASE object with `kind` in (`date_year`, `time_badge`, `location_bar`, `stat_pop`, `quote_badge`, `caption`, `callout`, `split_cta`), `top`, `main`, `sub`, `speaker`, `highlight`, `left`, `right` (scene {scene_count} MUST be `split_cta`).
"""

    raw = call_gemini_with_fallback(
        client,
        text_models,
        prompt,
        types.GenerateContentConfig(response_mime_type="application/json", temperature=0.72, max_output_tokens=24576),
    )
    data = enforce_yt_metadata_limits(parse_json_safe(raw))

    vtypes = [
        "FLOW_CINEMATIC",
        "BOARD_EVIDENCE",
        "FULL_BLEED_CINEMATIC",
        "BOARD_MAP",
        "ARCHIVAL_CLIPPING",
        "SILHOUETTE_DRAMA",
        "BOARD_DOSSIER",
        "SPLIT_SCREEN",
    ]
    motions = ["zoom_in", "pan_right", "zoom_out", "pan_left"]
    sfxs = ["whoosh", "swipe", "pop", "ping", "highlight", "tick", "thud"]
    valid_kinds = {"date_year", "time_badge", "location_bar", "stat_pop", "quote_badge", "caption", "callout", "split_cta"}

    scenes = data.get("scenes", [])
    if not isinstance(scenes, list):
        scenes = []
    if len(scenes) < scene_count:
        base_len = max(1, len(scenes))
        for idx in range(len(scenes), scene_count):
            ref = scenes[idx % base_len] if scenes else {}
            scenes.append({
                "scene_id": idx + 1,
                "visual_type": vtypes[idx % len(vtypes)],
                "image_prompt": f"{ref.get('image_prompt', data.get('topic', 'documentary'))}, angle {idx + 1}, text-free",
                "flow_prompt": f"Cinematic slow tracking shot, dramatic documentary lighting, {data.get('topic_slug', 'mystery')}, text-free",
                "wikimedia_query": ref.get("wikimedia_query", "documentary archive"),
                "scene_headline": f"CASE EXHIBIT {idx + 1:02d}",
                "camera_motion": motions[idx % len(motions)],
                "sfx": sfxs[idx % len(sfxs)],
                "kinetic_overlay": {"kind": "split_cta" if idx == scene_count - 1 else "caption", "main": f"CLUE {idx + 1:02d}"},
            })

    scenes = scenes[:scene_count]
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
        sc["sfx"] = sc.get("sfx") if sc.get("sfx") in {"whoosh", "swipe", "pop", "ping", "highlight", "tick", "thud", "boom", "glitch", "riser"} else sfxs[i % len(sfxs)]
        sc["scene_headline"] = sanitize_ascii_upper(sc.get("scene_headline"), f"FILE {i + 1:02d}", 6)
        sc["wikimedia_query"] = str(sc.get("wikimedia_query") or "archive history").strip()
        sc["flow_prompt"] = str(sc.get("flow_prompt") or sc.get("image_prompt") or "cinematic documentary shot").strip()
        ko = sc.get("kinetic_overlay") if isinstance(sc.get("kinetic_overlay"), dict) else {}
        kind = "split_cta" if i == scene_count - 1 else ko.get("kind", "caption")
        if kind not in valid_kinds or (kind == "split_cta" and i != scene_count - 1):
            kind = "caption"
        sc["kinetic_overlay"] = {
            "kind": kind,
            "top": sanitize_ascii_upper(ko.get("top"), "ARCHIVE", 4),
            "main": sanitize_ascii_upper(ko.get("main"), f"EXHIBIT {i + 1:02d}", 5 if kind == "caption" else 7),
            "sub": sanitize_ascii_upper(ko.get("sub"), "VERIFIED RECORD", 5),
            "speaker": sanitize_ascii_upper(ko.get("speaker"), "WITNESS", 4),
            "highlight": sanitize_ascii_upper(ko.get("highlight"), "", 1),
            "left": sanitize_ascii_upper(ko.get("left"), "OPTION A ?", 3),
            "right": sanitize_ascii_upper(ko.get("right"), "OPTION B ?", 3),
        }
    data["scenes"] = scenes

    bm = data.get("board_meta") if isinstance(data.get("board_meta"), dict) else {}
    inter_raw = bm.get("vintage_intertitle") if isinstance(bm.get("vintage_intertitle"), list) else []
    inter = [sanitize_ascii_upper(x, "THE TURNING POINT", 6) for x in inter_raw[:3]]
    while len(inter) < 3:
        inter.append(["A SUDDEN SHIFT.", "THE ARCHIVAL TRAIL", "VANISHES IN SHADOWS."][len(inter)])
    data["board_meta"] = {
        "map_query": str(bm.get("map_query") or "South Asia map").strip(),
        "year_top": sanitize_ascii_upper(bm.get("year_top"), "BREAKING ARCHIVE", 3),
        "year_main": sanitize_ascii_upper(bm.get("year_main"), "2026", 2),
        "thesis_top": sanitize_ascii_upper(bm.get("thesis_top"), "NOT JUST A RUMOR.", 5),
        "thesis_main": sanitize_ascii_upper(bm.get("thesis_main"), "A HIDDEN TRAIL", 4),
        "end_title": sanitize_ascii_upper(bm.get("end_title"), "THE UNSOLVED FILE", 4),
        "end_sub": sanitize_ascii_upper(bm.get("end_sub"), "BONGTRACE ARCHIVE", 4),
        "stamp_text": sanitize_ascii_upper(bm.get("stamp_text"), "CLASSIFIED", 2),
        "vintage_location": sanitize_ascii_upper(bm.get("vintage_location"), "INVESTIGATION SITE", 4),
        "vintage_intertitle": inter,
    }
    return data


def clean_script(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\(\d{1,2}:\d{2}[^\)]*\)", " ", text)
    text = re.sub(r"[#*_`~>]", "", text)
    text = re.sub(r"^(?:Part|PART|অধ্যায়|পর্ব)\s*\d+[:.\-\s]*", "", text, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def generate_bengali_script(
    client: genai.Client, text_models: List[str], meta: Dict[str, Any], research: str, is_test: bool
) -> str:
    scenes = meta["scenes"]
    base_rules = "\n".join([
        "You are an elite Bengali documentary narrator & scriptwriter for BongTrace (West Bengal & Bangladesh audiences).",
        "Write PURE spoken Bengali paragraphs for a deep, dramatic, human-like Bengali voiceover (Gemini Charon).",
        "STRICT RULES:",
        "1. ZERO intros, ZERO greetings (NEVER say নমস্কার বন্ধুরা). Open at 0:00s with an intense scene or contradiction.",
        "2. ZERO timestamps, ZERO headings, ZERO markdown, ZERO brackets.",
        "3. Write ALL years, dates, and numbers in spoken Bengali words (e.g. উনিশশো আটানব্বই, বারো হাজার কোটি টাকা) and use full colloquial vowel verbs (জানালো, বললো, হলো, করেছিলো).",
        "4. Include dramatic pauses via short punchy sentences and ellipses (...), 1-2 short witness/dialogue quotes, and neutral framing for unproven claims ('অভিযোগ আছে' / 'দাবি করা হয়').",
        f"TOPIC: {meta['topic']}",
        f"TITLE: {meta['title']}",
        f"KEY FACTS:\n{research[:2500]}",
    ])
    cfg = types.GenerateContentConfig(temperature=0.75, max_output_tokens=8192)

    if is_test:
        beats = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes)
        script = clean_script(call_gemini_with_fallback(
            client, text_models,
            base_rules + f"\nBEATS: {beats}\n\nWrite a gripping 2-MINUTE (~330 Bengali words) documentary preview script: instant hook -> core mystery & evidence -> dramatic twist -> sharp Option A vs Option B comment question.",
            cfg,
        ))
        log.info("Generated 2-min test Bengali script: %d words", len(script.split()))
        return script

    n = len(scenes)
    b1 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[: n // 3 : 2])
    b2 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[n // 3 : 2 * n // 3 : 2])
    b3 = "; ".join(f"S{s['scene_id']}:{s['kinetic_overlay']['main']}" for s in scenes[2 * n // 3 :: 2])

    p1 = clean_script(call_gemini_with_fallback(
        client, text_models, base_rules + f"\nBEATS PART 1: {b1}\n\nWrite PART 1 (~950 Bengali words): instant 0:00s hook -> stakes -> early clues -> curiosity cliffhanger.", cfg
    ))
    p2 = clean_script(call_gemini_with_fallback(
        client, text_models, base_rules + f"\nBEATS PART 2: {b2}\n\nContinue PART 2 (~950 Bengali words) seamlessly with NO repetition: deep investigation, leaked evidence, witness micro-dialogues.\nPREVIOUS END:\n{p1[-800:]}", cfg
    ))
    p3 = clean_script(call_gemini_with_fallback(
        client, text_models, base_rules + f"\nBEATS PART 3: {b3}\n\nContinue PART 3 (~900 Bengali words) seamlessly with NO repetition: turning point, climax reveal, Option A vs Option B closing debate.\nPREVIOUS END:\n{p2[-800:]}", cfg
    ))
    full = f"{p1}\n\n{p2}\n\n{p3}".strip()
    log.info("Generated 20-min Bengali script: %d words", len(full.split()))
    return full


# ---------- 6. PRO HUMAN-LIKE GEMINI CHARON VOICE (NO EDGE-TTS) ----------
def split_tts_chunks(text: str, max_chars: int = 950) -> List[str]:
    sents = re.split(r"(?<=[।?!\n])\s+", text.strip())
    chunks, cur = [], ""
    for s in sents:
        s = s.strip()
        if not s:
            continue
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = s
    if cur:
        chunks.append(cur)
    return chunks


def _extract_audio_bytes_and_rate(resp: Any) -> Tuple[Optional[bytes], int]:
    for cand in getattr(resp, "candidates", []) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                raw = inline.data
                if isinstance(raw, str):
                    raw = base64.b64decode(raw)
                mime = str(getattr(inline, "mime_type", "") or "")
                m = re.search(r"rate=(\d+)", mime)
                rate = int(m.group(1)) if m else 24000
                return raw, rate
    return None, 24000


def synthesize_charon_voice(
    client: genai.Client, tts_models: List[str], script: str, ffmpeg_exe: str
) -> Path:
    """Synthesize deep, serious Bengali documentary narration using Gemini Charon voice."""
    for old in AUDIO_DIR.glob("charon_*.*"):
        old.unlink(missing_ok=True)

    chunks = split_tts_chunks(script, max_chars=950)
    wav_files: List[Path] = []

    for idx, ch in enumerate(chunks):
        raw_wav = AUDIO_DIR / f"charon_raw_{idx:03d}.wav"
        norm_wav = AUDIO_DIR / f"charon_{idx:03d}.wav"
        prompt = (
            "Read the following Bengali documentary narration aloud in a deep, serious, emotional, "
            "investigative narrator voice with natural human pacing and dramatic pauses:\n\n"
            f"{ch}"
        )

        success = False
        last_err: Optional[Exception] = None
        for model in tts_models:
            for attempt in range(3):
                try:
                    resp = client.models.generate_content(
                        model=model,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_modalities=["AUDIO"],
                            speech_config=types.SpeechConfig(
                                voice_config=types.VoiceConfig(
                                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=CHARON_VOICE)
                                )
                            ),
                        ),
                    )
                    audio_bytes, rate = _extract_audio_bytes_and_rate(resp)
                    if audio_bytes and len(audio_bytes) > 2000:
                        if audio_bytes[:4] == b"RIFF":
                            raw_wav.write_bytes(audio_bytes)
                        else:
                            with wave.open(str(raw_wav), "wb") as wf:
                                wf.setnchannels(1)
                                wf.setsampwidth(2)
                                wf.setframerate(rate)
                                wf.writeframes(audio_bytes)
                        subprocess.run(
                            [ffmpeg_exe, "-y", "-loglevel", "error", "-i", str(raw_wav), "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(norm_wav)],
                            check=True,
                        )
                        if norm_wav.is_file() and norm_wav.stat().st_size > 2000:
                            success = True
                            break
                except Exception as exc:
                    last_err = exc
                    err_s = str(exc)
                    log.warning("Charon TTS (%s, chunk %d/%d, attempt %d) failed: %s", model, idx + 1, len(chunks), attempt + 1, err_s[:260])
                    if "404" in err_s or "NOT_FOUND" in err_s or "400" in err_s or "INVALID_ARGUMENT" in err_s:
                        break
                    if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s:
                        time.sleep(15 * (attempt + 1))
                    else:
                        time.sleep(3 * (attempt + 1))
            if success:
                break

        if not success:
            raise RuntimeError(f"Gemini Charon TTS failed on chunk {idx + 1}/{len(chunks)}: {last_err}")
        wav_files.append(norm_wav)
        if idx < len(chunks) - 1:
            time.sleep(1.5)

    lst = AUDIO_DIR / "vo_list.txt"
    lst.write_text("\n".join(f"file '{f.as_posix()}'" for f in wav_files) + "\n", encoding="utf-8")
    out_wav = AUDIO_DIR / "voiceover_raw.wav"
    subprocess.run(
        [ffmpeg_exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(out_wav)],
        check=True,
    )
    log.info("Gemini Charon voiceover synthesized (%d chunks) -> %s", len(wav_files), out_wav)
    return out_wav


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
    raw_wav: Path, script: str, align_script: Path, ffmpeg_exe: str, ffprobe_exe: Optional[str]
) -> Tuple[Path, Dict[str, Any]]:
    clean_wav = AUDIO_DIR / "voice_clean.wav"
    timing_json = WORK_DIR / "timing.json"
    sentences_file = WORK_DIR / "sentences.txt"
    sents = [s.strip() for s in re.split(r"(?<=[।?!])\s+", script.replace("\n", " ")) if s.strip()]
    sentences_file.write_text("|".join(sents[:120]), encoding="utf-8")

    subprocess.run(
        [sys.executable, str(align_script), str(raw_wav), str(sentences_file), "--trim-silence", str(clean_wav), "--json", str(timing_json)],
        check=True,
    )
    timing = json.loads(timing_json.read_text(encoding="utf-8"))
    timing["duration"] = round(measure_duration(clean_wav, ffmpeg_exe, ffprobe_exe), 3)
    return clean_wav, timing


# ---------- 7. GOOGLE FLOW PRO VIA PLAYWRIGHT (ROTATING 3 ACCOUNTS) ----------
def parse_flow_cookies(raw: str) -> List[Dict[str, Any]]:
    if not raw:
        return []
    s = raw.strip()
    parsed = None
    for candidate in (s,):
        try:
            parsed = json.loads(candidate)
            break
        except json.JSONDecodeError:
            try:
                parsed = json.loads(base64.b64decode(candidate).decode("utf-8"))
                break
            except Exception:
                pass

    cookies: List[Dict[str, Any]] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("cookies"), list):
        parsed = parsed["cookies"]

    if isinstance(parsed, list):
        for c in parsed:
            if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
                continue
            item: Dict[str, Any] = {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": str(c.get("domain") or ".google.com"),
                "path": str(c.get("path") or "/"),
            }
            if c.get("expirationDate"):
                item["expires"] = float(c["expirationDate"])
            elif c.get("expires") and float(c["expires"]) > 0:
                item["expires"] = float(c["expires"])
            if "httpOnly" in c:
                item["httpOnly"] = bool(c["httpOnly"])
            if "secure" in c:
                item["secure"] = bool(c["secure"])
            ss = str(c.get("sameSite") or "").lower()
            if ss in ("lax",):
                item["sameSite"] = "Lax"
            elif ss in ("strict",):
                item["sameSite"] = "Strict"
            elif ss in ("none", "no_restriction"):
                item["sameSite"] = "None"
                item["secure"] = True
            cookies.append(item)
        return cookies

    # Netscape cookies.txt fallback
    if "\t" in s:
        for line in s.splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies.append({
                    "domain": parts[0],
                    "path": parts[2],
                    "secure": parts[3].upper() == "TRUE",
                    "expires": float(parts[4]) if parts[4].isdigit() and int(parts[4]) > 0 else -1,
                    "name": parts[5],
                    "value": parts[6],
                })
        return cookies

    # Raw Cookie header fallback
    for pair in s.split(";"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            for dom in (".google.com", ".labs.google"):
                cookies.append({"name": k.strip(), "value": v.strip(), "domain": dom, "path": "/"})
    return cookies


def generate_flow_clips_playwright(
    flow_requests: List[Tuple[int, str]], ffmpeg_exe: str, max_total_sec: float = 210.0
) -> Dict[int, Path]:
    """Rotate across FLOW_COOKIES_1/2/3 via Playwright to generate real Google Flow video clips."""
    accounts = [(i + 1, parse_flow_cookies(raw)) for i, raw in enumerate(FLOW_COOKIES_RAW) if raw]
    accounts = [(idx, ck) for idx, ck in accounts if ck]
    if not accounts or not flow_requests:
        log.info("No usable FLOW_COOKIES accounts or Flow requests; skipping Playwright Flow generation.")
        return {}

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        log.warning("Playwright unavailable (%s); skipping Flow generation.", exc)
        return {}

    results: Dict[int, Path] = {}
    bad_accounts: Set[int] = set()
    acc_cursor = 0
    flow_start_time = time.time()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        try:
            for scene_idx, prompt in flow_requests:
                if time.time() - flow_start_time > max_total_sec:
                    log.info("Flow time budget (%.0fs) reached; proceeding with skill visuals.", max_total_sec)
                    break
                if len(bad_accounts) >= len(accounts):
                    log.info("All Google Flow cookie accounts exhausted/unauthenticated; continuing with skill visuals.")
                    break

                clip_out = FLOW_DIR / f"flow_{scene_idx:03d}.mp4"
                if clip_out.is_file() and clip_out.stat().st_size > 20000:
                    results[scene_idx] = clip_out
                    continue

                generated = False
                for _ in range(len(accounts)):
                    if time.time() - flow_start_time > max_total_sec:
                        break
                    acc_id, cookies = accounts[acc_cursor % len(accounts)]
                    acc_cursor += 1
                    if acc_id in bad_accounts:
                        continue

                    context = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    )
                    captured_urls: List[str] = []
                    try:
                        context.add_cookies(cookies)
                        page = context.new_page()

                        def _on_response(resp):
                            ct = (resp.headers.get("content-type") or "").lower()
                            if "video/mp4" in ct or ".mp4" in resp.url.lower():
                                captured_urls.append(resp.url)

                        page.on("response", _on_response)
                        page.goto("https://labs.google/fx/tools/flow", wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(4000)

                        if "accounts.google.com" in page.url or "flow.google.com/about" in page.url:
                            log.warning("FLOW_COOKIES_%d not signed in (url=%s); marking inactive.", acc_id, page.url)
                            bad_accounts.add(acc_id)
                            continue

                        for btn_txt in ("I agree", "Continue", "Got it", "Accept", "New project"):
                            try:
                                loc = page.get_by_role("button", name=re.compile(btn_txt, re.I)).first
                                if loc.is_visible(timeout=1200):
                                    loc.click()
                                    page.wait_for_timeout(1500)
                            except Exception:
                                pass

                        for mode_txt in ("Video", "Text to Video", "Create video"):
                            try:
                                mloc = page.locator(f"button:has-text('{mode_txt}'), [role='tab']:has-text('{mode_txt}')").first
                                if mloc.is_visible(timeout=800):
                                    mloc.click()
                                    page.wait_for_timeout(800)
                                    break
                            except Exception:
                                pass

                        prompt_box = page.locator("textarea, div[contenteditable='true'], [role='textbox']").first
                        if not prompt_box.is_visible(timeout=7000):
                            log.warning("FLOW_COOKIES_%d could not locate Flow prompt box (url=%s).", acc_id, page.url)
                            bad_accounts.add(acc_id)
                            continue

                        existing_srcs = set(
                            page.eval_on_selector_all("video", "els => els.map(e => e.currentSrc || e.src).filter(Boolean)")
                        )
                        prompt_box.click()
                        prompt_box.fill(prompt[:420])
                        page.wait_for_timeout(600)

                        submitted = False
                        for sel in (
                            "button[aria-label*='Generate' i]",
                            "button[aria-label*='Create' i]",
                            "button[aria-label*='Send' i]",
                            "button:has-text('Generate')",
                            "button:has-text('arrow_forward')",
                            "button[type='submit']",
                        ):
                            try:
                                btn = page.locator(sel).first
                                if btn.is_visible(timeout=900) and btn.is_enabled():
                                    btn.click()
                                    submitted = True
                                    break
                            except Exception:
                                pass
                        if not submitted:
                            prompt_box.press("Enter")

                        log.info("Submitted Flow clip request for scene %d via FLOW_COOKIES_%d...", scene_idx + 1, acc_id)

                        video_bytes: Optional[bytes] = None
                        deadline = min(time.time() + 90, flow_start_time + max_total_sec)
                        while time.time() < deadline:
                            page.wait_for_timeout(4000)
                            if captured_urls:
                                r = context.request.get(captured_urls[-1], timeout=25000)
                                if r.ok and len(r.body()) > 50000:
                                    video_bytes = r.body()
                                    break
                            cur_srcs = page.eval_on_selector_all(
                                "video", "els => els.map(e => e.currentSrc || e.src).filter(Boolean)"
                            )
                            new_srcs = [u for u in cur_srcs if u not in existing_srcs]
                            if new_srcs:
                                src_u = new_srcs[-1]
                                if src_u.startswith("blob:"):
                                    arr = page.evaluate(
                                        "async (u) => { const r = await fetch(u); const b = await r.arrayBuffer(); return Array.from(new Uint8Array(b)); }",
                                        src_u,
                                    )
                                    if arr and len(arr) > 50000:
                                        video_bytes = bytes(arr)
                                        break
                                elif src_u.startswith("http"):
                                    r = context.request.get(src_u, timeout=25000)
                                    if r.ok and len(r.body()) > 50000:
                                        video_bytes = r.body()
                                        break

                        if video_bytes:
                            raw_flow = FLOW_DIR / f"raw_flow_{scene_idx:03d}.mp4"
                            raw_flow.write_bytes(video_bytes)
                            subprocess.run(
                                [
                                    ffmpeg_exe, "-y", "-loglevel", "error", "-stream_loop", "-1", "-i", str(raw_flow),
                                    "-t", "16", "-vf", f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps={VIDEO_FPS}",
                                    "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                                    str(clip_out),
                                ],
                                check=True,
                            )
                            results[scene_idx] = clip_out
                            generated = True
                            log.info("Captured Google Flow clip for scene %d -> %s", scene_idx + 1, clip_out.name)
                            break
                        else:
                            log.warning("Flow generation timed out on FLOW_COOKIES_%d for scene %d.", acc_id, scene_idx + 1)
                    except Exception as exc:
                        log.warning("Playwright Flow error (FLOW_COOKIES_%d, scene %d): %s", acc_id, scene_idx + 1, exc)
                    finally:
                        context.close()

                if not generated:
                    log.info("Flow clip unavailable for scene %d; will use skill visual/board fallback.", scene_idx + 1)
        finally:
            browser.close()

    return results


# ---------- 8. UNIQUE VISUAL FETCHING (GEMINI IMAGE + WIKIMEDIA FALLBACK) ----------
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
            "India historical archive", "Kolkata architecture night", "Indian Navy vessel",
            "Himalaya mountain fog", "Bay of Bengal satellite", "radar station military",
            "vintage newspaper printing", "diplomatic summit", "cargo port aerial",
            "parliament building", "courthouse archive", "server room dark",
            "railway bridge mist", "ocean submarine", "border fence night", "cartography antique map",
        ]
        self.wiki_cursor = 0

    def _fit_1080p(self, im: Image.Image) -> Image.Image:
        im = im.convert("RGB")
        tw, th = VIDEO_WIDTH, VIDEO_HEIGHT
        src_ratio = im.width / max(1, im.height)
        tgt_ratio = tw / th
        if src_ratio > tgt_ratio:
            nh, nw = th, int(round(th * src_ratio))
        else:
            nw, nh = tw, int(round(tw / src_ratio))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        left, top = (nw - tw) // 2, (nh - th) // 2
        return im.crop((left, top, left + tw, top + th))

    def _is_unique(self, raw: bytes) -> bool:
        h = hashlib.sha256(raw).hexdigest()
        if h in self.used_hashes:
            return False
        self.used_hashes.add(h)
        return True

    def _try_gemini_image(self, prompt: str) -> Optional[Image.Image]:
        if self.img_gen_exhausted:
            return None
        full = f"{self.style_bible}. {prompt}. 16:9 widescreen cinematic documentary still, NO text, NO watermark."
        for model in self.img_models[:2]:
            try:
                if "imagen" in model.lower():
                    res = self.client.models.generate_images(
                        model=model,
                        prompt=full[:1200],
                        config=types.GenerateImagesConfig(number_of_images=1, aspect_ratio="16:9"),
                    )
                    imgs = getattr(res, "generated_images", None) or []
                    if imgs and getattr(imgs[0], "image", None):
                        raw = imgs[0].image.image_bytes
                        if raw and self._is_unique(raw):
                            self.consecutive_gen_failures = 0
                            return self._fit_1080p(Image.open(io.BytesIO(raw)))
                else:
                    res = self.client.models.generate_content(
                        model=model,
                        contents=full[:1200],
                        config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
                    )
                    for cand in getattr(res, "candidates", []) or []:
                        for part in getattr(cand.content, "parts", []) or []:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                raw = base64.b64decode(inline.data) if isinstance(inline.data, str) else inline.data
                                if raw and self._is_unique(raw):
                                    self.consecutive_gen_failures = 0
                                    return self._fit_1080p(Image.open(io.BytesIO(raw)))
            except Exception as exc:
                log.warning("Gemini image (%s) failed: %s", model, exc)
        self.consecutive_gen_failures += 1
        if self.consecutive_gen_failures >= 2:
            log.info("Gemini image quota unavailable; using Wikimedia Commons archival visuals.")
            self.img_gen_exhausted = True
        return None

    def _query_wikimedia(self, query: str) -> Optional[Image.Image]:
        queries = [query]
        while len(queries) < 4:
            queries.append(self.wiki_backup_terms[self.wiki_cursor % len(self.wiki_backup_terms)])
            self.wiki_cursor += 1
        headers = {"User-Agent": "BongTraceDocumentaryBot/2.0"}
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
                for pg in (r.json().get("query", {}) or {}).get("pages", {}).values():
                    infos = pg.get("imageinfo") or []
                    if not infos:
                        continue
                    info = infos[0]
                    if info.get("mime") not in ("image/jpeg", "image/png", "image/webp"):
                        continue
                    if int(info.get("width", 0)) < 700 or int(info.get("height", 0)) < 400:
                        continue
                    url = info.get("thumburl") or info.get("url")
                    if not url or url in self.used_urls:
                        continue
                    self.used_urls.add(url)
                    ir = requests.get(url, headers=headers, timeout=15)
                    if ir.ok and len(ir.content) > 15000 and self._is_unique(ir.content):
                        return self._fit_1080p(Image.open(io.BytesIO(ir.content)))
            except Exception:
                continue
        return None

    def _procedural_fallback(self, idx: int) -> Image.Image:
        rng = np.random.default_rng(2000 + idx)
        arr = np.zeros((VIDEO_HEIGHT, VIDEO_WIDTH, 3), dtype=np.uint8)
        arr[:, :] = (16, 24, 30)
        yy, xx = np.ogrid[:VIDEO_HEIGHT, :VIDEO_WIDTH]
        cx, cy = 480 + (idx * 173) % 960, 260 + (idx * 127) % 540
        glow = np.exp(-(((xx - cx) / 500.0) ** 2 + ((yy - cy) / 340.0) ** 2))
        arr = np.clip(arr + glow[..., None] * np.array([70, 35, 30]), 0, 255).astype(np.uint8)
        im = Image.fromarray(arr)
        d = ImageDraw.Draw(im)
        for x in range(0, VIDEO_WIDTH, 120):
            d.line([(x, 0), (x, VIDEO_HEIGHT)], fill=(34, 42, 50), width=1)
        pts = [(x, 540 + int(160 * math.sin(x / 90.0 + idx) + rng.integers(-20, 20))) for x in range(100, VIDEO_WIDTH - 100, 45)]
        d.line(pts, fill=(208, 49, 45), width=4)
        return im

    def fetch_unique_image(self, idx: int, prompt: str, wiki_query: str, out_path: Path) -> Path:
        if out_path.is_file() and out_path.stat().st_size > 10000:
            return out_path
        im = self._try_gemini_image(prompt) or self._query_wikimedia(wiki_query) or self._procedural_fallback(idx)
        im.save(out_path, quality=92)
        return out_path


# ---------- 9. DIRECT SKILL ENGINE RUNNERS (board_engine.py & vintage_engine.py) ----------
def run_board_engine_chapters(
    board_script: Path,
    meta: Dict[str, Any],
    map_img: Path,
    card_imgs: List[Path],
    duration: float,
    covered_windows: List[Tuple[float, float]],
    chapter_frame_ranges: List[Tuple[int, int]],
) -> List[Path]:
    """Configure and execute the extracted scripts/board_engine.py across parallel chapters."""
    bm = meta["board_meta"]
    scenes = meta["scenes"]
    board_cfg = {
        "board_script": str(board_script),
        "map_img": str(map_img),
        "card_imgs": [str(p) for p in card_imgs],
        "duration": duration,
        "covered_windows": covered_windows,
        "board_meta": bm,
        "headlines": [sc["scene_headline"] for sc in scenes],
        "overlays": [sc["kinetic_overlay"] for sc in scenes],
    }
    cfg_path = WORK_DIR / "board_job_cfg.json"
    cfg_path.write_text(json.dumps(board_cfg, indent=2), encoding="utf-8")

    runner_path = WORK_DIR / "run_board_worker.py"
    runner_code = '''
import json, math, sys
from pathlib import Path
import cv2, numpy as np
from PIL import Image, ImageDraw

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
start_f, end_f = int(sys.argv[2]), int(sys.argv[3])
out_mp4 = sys.argv[4]

sys.path.insert(0, str(Path(cfg["board_script"]).parent))
import board_engine as be

be.DUR = float(cfg["duration"])
be.COVERED_WINDOWS = [tuple(w) for w in cfg["covered_windows"]]
be.IMG = {"map": cfg["map_img"]}
for idx, p in enumerate(cfg["card_imgs"]):
    be.IMG[f"c{idx}"] = p

def custom_build_bg():
    bg = np.zeros((be.WH, be.WW, 3), np.float32) + np.array([42, 40, 22], np.float32)
    n = cv2.resize(be.rng.random((be.WH // 40, be.WW // 40)).astype(np.float32), (be.WW, be.WH), interpolation=cv2.INTER_CUBIC)
    bg += (n[..., None] - 0.5) * 14
    m_raw = cv2.imread(be.IMG["map"], cv2.IMREAD_GRAYSCALE)
    if m_raw is None:
        m_raw = np.full((528, 684), 120, dtype=np.uint8)
    m = m_raw.astype(np.float32) / 255.0
    m = cv2.resize(m, (684 * 3, 528 * 3), interpolation=cv2.INTER_CUBIC)
    m = cv2.GaussianBlur(m, (0, 0), 1.2)
    dark, light = np.array([40, 38, 20]), np.array([150, 150, 112])
    tint = dark + (light - dark) * m[..., None]
    x0, y0 = 1500, 1000
    fy = np.minimum(np.arange(m.shape[0]), np.arange(m.shape[0])[::-1]) / 320.0
    fx = np.minimum(np.arange(m.shape[1]), np.arange(m.shape[1])[::-1]) / 320.0
    f = np.clip(np.minimum(fy[:, None], fx[None, :]), 0, 1)[..., None] * 0.8
    reg = bg[y0 : y0 + m.shape[0], x0 : x0 + m.shape[1]]
    bg[y0 : y0 + m.shape[0], x0 : x0 + m.shape[1]] = reg * (1 - f) + tint * f
    for g in range(0, be.WW, 250):
        bg[:, g : g + 2] += 6
    for g in range(0, be.WH, 250):
        bg[g : g + 2, :] += 6
    return np.clip(bg, 0, 255).astype(np.uint8)

be.build_bg = custom_build_bg

slots = [
    (950, 760, -3, 820), (2050, 560, 4, 520), (2750, 620, -4, 500),
    (3650, 820, 3, 620), (4250, 1550, -3, 760), (3950, 2450, 2, 640),
    (4300, 3150, -5, 680), (3450, 3450, 3, 700), (2500, 3450, -2, 640),
    (1200, 3150, 4, 620), (880, 2050, -3, 680), (1950, 2250, 2, 600),
]

be.CARDS = []
be.TAGS = []
be.LINES = []
be.ELLS = []
be.ROUTE = [be.MAP(180, 320), be.MAP(290, 270), be.MAP(410, 340), be.MAP(510, 260)]

dur = be.DUR
headlines = cfg["headlines"]
n_cards = min(len(cfg["card_imgs"]), len(slots))
card_objs = []
paper_cd, paper_meta = None, None

def custom_build():
    global paper_cd, paper_meta
    for i in range(n_cards):
        cx, cy, rot, ww = slots[i]
        t_app = max(0.2, dur * (i / max(1, n_cards)) - 2.0)
        if i % 4 == 2:
            hl = headlines[i % len(headlines)]
            lines = [(cfg["board_meta"]["year_main"], 30), ("", 16), (f"> {hl[:20]}", 26), ("  VERIFIED FILE", 24), ("", 16), ("> CROSS CHECK", 26)]
            p_img, p_meta = be.make_paper_tracked(lines, 560, 520)
            be.add(p_img, cx, cy, rot, t_app)
            cd = be.CARDS[-1]
            paper_cd, paper_meta = cd, p_meta
            u_a, u_b = be.text_underline_world(cd, p_meta, 2)
            be.LINES.append((u_a, u_b, t_app + 0.8, 0.7, "string"))
            c_pt, rx, ry = be.text_circle_world(cd, p_meta, 5)
            be.ELLS.append((c_pt, rx, ry, t_app + 1.4, 0.5))
        else:
            be.add(be.make_card(cfg["card_imgs"][i], ww), cx, cy, rot, t_app)
            cd = be.CARDS[-1]
        card_objs.append(cd)
        anchor = be.card_anchor(cd, 0.0, -0.45)
        be.TAGS.append((anchor, headlines[i % len(headlines)][:26], t_app + 0.4, (-160 if cx > 2500 else 40, -60)))
        if i > 0:
            prev_anchor = be.card_anchor(card_objs[i - 1], 0.44, 0.0)
            be.LINES.append((prev_anchor, anchor, t_app + 0.5, 0.8, "string"))
    be.ELLS.append((be.MAP(340, 280), 180, 120, dur * 0.25, 0.6))
    return be.make_stamp(cfg["board_meta"]["stamp_text"])

be.build = custom_build

# Continuous camera keyframes alternating move + slow drift
K = [(0.0, slots[0][0], slots[0][1], 0.95, -1.5)]
for i in range(n_cards):
    cx, cy, _, _ = slots[i]
    t0 = dur * (i / max(1, n_cards))
    t1 = dur * ((i + 0.85) / max(1, n_cards))
    z0 = 1.05 if i % 2 == 0 else 0.78
    z1 = z0 + 0.16
    r0 = -1.5 if i % 2 == 0 else 1.5
    if i > 0:
        K.append((round(t0, 2), cx, cy, z0, r0))
    K.append((round(t1, 2), cx + 35, cy + 25, z1, r0 * 0.7))
K.append((dur, 2650, 2050, 0.45, 0.0))
be.K = K

bm = cfg["board_meta"]
def custom_screen_overlays(img, t):
    out = img.astype(np.float32)
    t_yr0, t_yr1 = min(4.0, dur * 0.04), min(6.6, dur * 0.08)
    if t_yr0 < t < t_yr1:
        a = be.ss((t - t_yr0) / 0.25) * (1 - be.ss((t - (t_yr1 - 0.3)) / 0.3))
        out *= 1 - 0.45 * a
        pil = Image.fromarray(cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil, "RGBA")
        al = int(255 * a)
        be.text_center(d, 340, bm["year_top"], be.font(be.MONO, 44), (220, 220, 210, al))
        be.text_center(d, 420, bm["year_main"], be.font(be.SERIF, 185), (240, 236, 225, al))
        return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)

    th0, th1 = dur * 0.48, dur * 0.48 + 3.4
    if th0 < t < th1:
        a = be.ss((t - th0) / 0.25) * (1 - be.ss((t - (th1 - 0.3)) / 0.3))
        out *= 1 - 0.90 * a
        pil = Image.fromarray(cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil, "RGBA")
        al = int(255 * a)
        f1 = be.font(be.MONO, 48)
        s1 = bm["thesis_top"]
        w1 = f1.getbbox(s1)[2]
        x1 = (be.W - w1) / 2
        d.text((x1, 395), s1, font=f1, fill=(220, 220, 212, al))
        if t > th0 + 0.8:
            u = be.ease((t - (th0 + 0.8)) / 0.25)
            d.line([(x1 - 10, 428), (x1 - 10 + (w1 + 20) * u, 428)], fill=be.RED + (al,), width=6)
        if t > th0 + 1.1:
            f2 = be.font(be.SERIF, 130)
            s2 = bm["thesis_main"]
            w2 = f2.getbbox(s2)[2]
            d.text(((be.W - w2) / 2, 495), s2, font=f2, fill=(242, 238, 228, al))
        return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)

    if t > dur - 3.2:
        a = be.ss((t - (dur - 3.1)) / 0.45)
        fade = 1 - be.ss((t - (dur - 0.6)) / 0.6)
        out *= 1 - 0.88 * a
        pil = Image.fromarray(cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil, "RGBA")
        be.text_center(d, 415, bm["end_title"], be.font(be.SERIF, 118), be.RED + (int(255 * a),))
        be.text_center(d, 585, bm["end_sub"], be.font(be.MONO, 40), (220, 220, 212, int(255 * a)))
        o = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
        if dur - 3.0 < t < dur - 2.3:
            for _ in range(6):
                y = int(be.rng.integers(380, 640))
                hh = int(be.rng.integers(8, 28))
                sh = int(be.rng.integers(-55, 55))
                o[y : y + hh] = np.roll(o[y : y + hh], sh, axis=1)
        return (o * fade).astype(np.uint8)

    return np.clip(out, 0, 255).astype(np.uint8)

be.screen_overlays = custom_screen_overlays
be.render(range(start_f, end_f), out_mp4)
'''
    runner_path.write_text(runner_code, encoding="utf-8")

    tasks: List[Tuple[int, int, int, Path]] = []
    out_paths: List[Path] = []
    for ci, (f0, f1) in enumerate(chapter_frame_ranges):
        ch_mp4 = BOARD_DIR / f"board_chap_{ci:02d}.mp4"
        tasks.append((ci, f0, f1, ch_mp4))
        out_paths.append(ch_mp4)

    def _run_one(t_info: Tuple[int, int, int, Path]) -> None:
        _, f0, f1, out_p = t_info
        subprocess.run([sys.executable, str(runner_path), str(cfg_path), str(f0), str(f1), str(out_p)], check=True)

    max_workers = min(4, max(1, os.cpu_count() or 2))
    log.info("Running extracted board_engine.py across %d chapters (%d workers)...", len(tasks), max_workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(_run_one, tasks))
    return out_paths


def run_vintage_engine_insert(
    vintage_script: Path, meta: Dict[str, Any], dur: float, out_mp4: Path
) -> Path:
    """Configure and execute the extracted scripts/vintage_engine.py for the climax silent-film insert."""
    bm = meta["board_meta"]
    cfg_path = WORK_DIR / "vintage_job_cfg.json"
    cfg_path.write_text(
        json.dumps({
            "vintage_script": str(vintage_script),
            "duration": dur,
            "location": bm["vintage_location"],
            "intertitle": bm["vintage_intertitle"],
            "out_mp4": str(out_mp4),
        }),
        encoding="utf-8",
    )
    runner = WORK_DIR / "run_vintage_worker.py"
    runner.write_text('''
import json, math, subprocess, sys
from pathlib import Path
from PIL import Image, ImageDraw
import cv2

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
sys.path.insert(0, str(Path(cfg["vintage_script"]).parent))
import vintage_engine as ve

dur = float(cfg["duration"])
ve.T0 = 0.0
ve.T1 = dur
ve.S2 = min(2.4, dur * 0.33)
s3 = min(ve.S2 + 2.4, dur * 0.68)
loc = cfg["location"]
lines = cfg["intertitle"]

def custom_map(t):
    im = Image.new("RGB", (ve.W, ve.H), ve.PAPER)
    d = ImageDraw.Draw(im)
    for y in range(0, ve.H, 60):
        d.line([(0, y), (ve.W, y)], fill=(214, 195, 158), width=1)
    river = [(x, 760 + 18 * math.sin(x / 140.0)) for x in range(-20, ve.W + 40, 40)]
    d.line(river, fill=ve.MID, width=70)
    ve.wline(d, [(x, y - 36) for x, y in river], t, 1, ve.DARK, 3)
    ve.wline(d, [(x, y + 36) for x, y in river], t, 2, ve.DARK, 3)
    for x0 in range(80, ve.W, 300):
        for y0 in (180, 380):
            if 860 < x0 + 130 < 1010:
                continue
            ve.wpoly(d, [(x0, y0), (x0 + 220, y0), (x0 + 220, y0 + 150), (x0, y0 + 150)], t, x0 + y0, (205, 184, 146), ve.DARK, 3)
    ve.wline(d, [(0, ve.QUAY_Y), (ve.W, ve.QUAY_Y)], t, 10, ve.INK, 34)
    d.line([(0, ve.QUAY_Y), (ve.W, ve.QUAY_Y)], fill=ve.PAPER, width=24)
    ve.wline(d, [(930, ve.QUAY_Y), (930, 120)], t, 20, ve.INK, 30)
    d.line([(930, ve.QUAY_Y - 14), (930, 120)], fill=ve.PAPER, width=20)
    d.text((70, 60), loc, font=ve.F(ve.SERIF, 54), fill=ve.INK)
    u = ve.ease(t / max(0.5, ve.S2 * 0.7))
    pts = ve.PATH
    segs = [math.dist(pts[i], pts[i + 1]) for i in range(3)]
    L = u * sum(segs)
    pos = pts[0]
    trail = [pts[0]]
    for i, s in enumerate(segs):
        if L <= s:
            a, b = pts[i], pts[i + 1]
            pos = (a[0] + (b[0] - a[0]) * L / s, a[1] + (b[1] - a[1]) * L / s)
            trail.append(pos)
            break
        L -= s
        trail.append(pts[i + 1])
        pos = pts[i + 1]
    for i in range(len(trail) - 1):
        a, b = trail[i], trail[i + 1]
        n = int(math.dist(a, b) // 22)
        for k in range(0, n, 2):
            p, q = k / max(n, 1), (k + 1) / max(n, 1)
            d.line([(a[0] + (b[0] - a[0]) * p, a[1] + (b[1] - a[1]) * p), (a[0] + (b[0] - a[0]) * q, a[1] + (b[1] - a[1]) * q)], fill=ve.RED, width=7)
    d.rounded_rectangle([pos[0] - 26, pos[1] - 17, pos[0] + 26, pos[1] + 17], 8, fill=ve.INK)
    if t > ve.S2 * 0.55:
        u2 = ve.cl((t - ve.S2 * 0.55) / 0.35)
        cpts = [(960 + 120 * math.cos(-1.6 + 2 * math.pi * 1.05 * i / 60) + ve.J(t, i, 2), 540 + 95 * math.sin(-1.6 + 2 * math.pi * 1.05 * i / 60) + ve.J(t, i + 9, 2)) for i in range(int(60 * u2) + 2)]
        d.line(cpts, fill=ve.RED, width=7)
    return im

def custom_intertitle(t):
    im = Image.new("RGB", (ve.W, ve.H), (18, 14, 10))
    d = ImageDraw.Draw(im)
    d.rectangle([180, 140, ve.W - 180, ve.H - 140], outline=(200, 180, 140), width=4)
    d.rectangle([200, 160, ve.W - 200, ve.H - 160], outline=(200, 180, 140), width=1)
    for x, y in ((200, 160), (ve.W - 200, 160), (200, ve.H - 160), (ve.W - 200, ve.H - 160)):
        d.ellipse([x - 12, y - 12, x + 12, y + 12], fill=ve.RED)
    for s, y, sz in ((lines[0], 330, 82), (lines[1], 500, 64), (lines[2], 600, 64)):
        ff = ve.F(ve.SERIF, sz)
        w = ff.getbbox(s)[2]
        d.text(((ve.W - w) / 2, y), s, font=ff, fill=(232, 218, 190))
    d.line([(ve.W / 2 - 160, 460), (ve.W / 2 + 160, 460)], fill=ve.RED, width=4)
    return im

total_f = max(60, int(round(dur * ve.FPS)))
p = subprocess.Popen(
    ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
     "-s", f"{ve.W}x{ve.H}", "-r", str(ve.FPS), "-i", "-", "-c:v", "libx264",
     "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", cfg["out_mp4"]],
    stdin=subprocess.PIPE,
)
full_r = math.hypot(ve.W / 2, ve.H / 2)
for fi in range(total_f):
    t = fi / ve.FPS
    tq = math.floor(t * 12) / 12.0
    if t < ve.S2:
        img = custom_map(tq)
    elif t < s3:
        img = ve.street(ve.S2 + (tq - ve.S2))
    else:
        img = custom_intertitle(tq)
    out = ve.film(img, t, fi)
    def iris(o, r):
        m = ((ve.xx - ve.W / 2) ** 2 + (ve.yy - ve.H / 2) ** 2 <= r * r).astype("float32")[..., None]
        m = cv2.GaussianBlur(m, (0, 0), 6)[..., None] if m.ndim == 3 else m
        return (o * m).astype("uint8")
    if t < 0.55:
        out = iris(out, full_r * ve.ease(t / 0.55))
    elif ve.S2 - 0.25 < t < ve.S2:
        out = iris(out, full_r * (1 - ve.ease((t - (ve.S2 - 0.25)) / 0.25)))
    elif ve.S2 <= t < ve.S2 + 0.3:
        out = iris(out, full_r * ve.ease((t - ve.S2) / 0.3))
    elif t > dur - 0.45:
        out = iris(out, full_r * (1 - ve.ease((t - (dur - 0.45)) / 0.45)))
    p.stdin.write(cv2.cvtColor(out, cv2.COLOR_RGB2BGR).tobytes())
p.stdin.close()
p.wait()
if p.returncode != 0:
    raise RuntimeError("vintage_engine render failed")
''', encoding="utf-8")
    subprocess.run([sys.executable, str(runner), str(cfg_path)], check=True)
    log.info("Rendered vintage_engine.py insert -> %s", out_mp4)
    return out_mp4


# ---------- 10. STYLING SCENES, BGM, SPLICE_KINETIC, SOUND_BED, MIX_AND_MUX ----------
def style_full_bleed_scene(raw_img: Path, scene: Dict[str, Any], fonts: Dict[str, Optional[str]], out_path: Path) -> Path:
    src = Image.open(raw_img).convert("RGB").resize((VIDEO_WIDTH, VIDEO_HEIGHT), Image.Resampling.LANCZOS)
    vtype = scene["visual_type"]
    headline = scene["scene_headline"]
    RED = (208, 49, 45)

    if vtype == "ARCHIVAL_CLIPPING":
        paper = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT), (228, 218, 196))
        pd = ImageDraw.Draw(paper)
        for gy in range(40, VIDEO_HEIGHT, 44):
            pd.line([(80, gy), (VIDEO_WIDTH - 80, gy)], fill=(208, 198, 176), width=2)
        pd.text((130, 86), "THE BENGAL CHRONICLE  |  ARCHIVAL EDITION", font=load_font(fonts["serif"], 54), fill=(36, 32, 28))
        pd.rectangle([120, 210, 1460, 280], fill=(245, 212, 45))
        pd.text((140, 220), headline, font=load_font(fonts["mono"], 40), fill=(24, 20, 18))
        paper.paste(src.convert("L").convert("RGB").resize((1120, 630), Image.Resampling.LANCZOS), (140, 320))
        pd.rectangle([1355, 510, 1720, 610], outline=RED, width=6)
        pd.text((1385, 536), "CLASSIFIED", font=load_font(fonts["serif"], 46), fill=RED)
        out = paper
    elif vtype == "SILHOUETTE_DRAMA":
        dark = ImageEnhance.Contrast(ImageEnhance.Brightness(src).enhance(0.55)).enhance(1.38)
        arr = np.asarray(dark, dtype=np.float32)
        yy, xx = np.ogrid[:VIDEO_HEIGHT, :VIDEO_WIDTH]
        vig = 1.0 - 0.55 * np.clip(((xx - VIDEO_WIDTH / 2) / (VIDEO_WIDTH * 0.55)) ** 2 + ((yy - VIDEO_HEIGHT / 2) / (VIDEO_HEIGHT * 0.55)) ** 2, 0, 1)
        out = Image.fromarray(np.clip(arr * vig[..., None], 0, 255).astype(np.uint8))
    elif vtype == "SPLIT_SCREEN":
        lc = Image.blend(src.crop((0, 0, VIDEO_WIDTH // 2, VIDEO_HEIGHT)), Image.new("RGB", (VIDEO_WIDTH // 2, VIDEO_HEIGHT), (130, 24, 24)), 0.30)
        rc = Image.blend(src.crop((VIDEO_WIDTH // 2, 0, VIDEO_WIDTH, VIDEO_HEIGHT)), Image.new("RGB", (VIDEO_WIDTH // 2, VIDEO_HEIGHT), (20, 60, 75)), 0.20)
        out = Image.new("RGB", (VIDEO_WIDTH, VIDEO_HEIGHT))
        out.paste(lc, (0, 0))
        out.paste(rc, (VIDEO_WIDTH // 2, 0))
        ImageDraw.Draw(out).line([(VIDEO_WIDTH // 2, 0), (VIDEO_WIDTH // 2, VIDEO_HEIGHT)], fill=(234, 227, 210), width=8)
    else:
        out = ImageEnhance.Contrast(src).enhance(1.12)
    out.save(out_path, quality=92)
    return out_path


def synthesize_story_bgm(mood: str, out_wav: Path, length_sec: float = 90.0) -> Path:
    SR = 48000
    N = int(SR * length_sec)
    t = np.arange(N, dtype=np.float32) / SR
    chords = {
        "thriller": [(55.0, 0.9), (65.41, 0.55), (82.41, 0.45), (110.0, 0.30), (164.81, 0.16)],
        "geopolitics": [(48.99, 0.9), (73.42, 0.55), (97.99, 0.45), (146.83, 0.28), (196.0, 0.14)],
        "mystery": [(51.91, 0.9), (61.74, 0.55), (77.78, 0.45), (116.54, 0.30), (155.56, 0.16)],
        "history": [(58.27, 0.9), (87.31, 0.55), (116.54, 0.45), (146.83, 0.32), (220.0, 0.16)],
    }.get(mood, [(55.0, 0.9), (65.41, 0.55), (82.41, 0.45), (110.0, 0.30)])

    pl, pr = np.zeros(N, dtype=np.float32), np.zeros(N, dtype=np.float32)
    for i, (f, amp) in enumerate(chords):
        vib = np.sin(2 * np.pi * (0.06 + 0.015 * i) * t) * 1.4
        pl += amp * np.sin(2 * np.pi * f * t + vib)
        pr += amp * np.sin(2 * np.pi * (f * 1.002) * t + vib + 0.6)

    swell = 0.65 + 0.35 * np.sin(2 * np.pi * t / 18.0) ** 2
    pulse = 0.80 + 0.20 * (np.sin(2 * np.pi * (2.0 if mood in ("thriller", "geopolitics") else 1.33) * t) ** 4)
    stereo = np.stack([pl * swell * pulse, pr * swell * pulse], axis=1)
    stereo = stereo / (np.abs(stereo).max() + 1e-9) * 0.28
    fade = int(3.0 * SR)
    stereo[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
    stereo[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)[:, None]

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes((np.clip(stereo, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    return out_wav


def render_with_skill_pipeline(
    meta: Dict[str, Any],
    duration: float,
    timing: Dict[str, Any],
    raw_images: List[Path],
    map_img: Path,
    flow_clips: Dict[int, Path],
    scripts: Dict[str, Optional[Path]],
    fonts: Dict[str, Optional[str]],
    ffmpeg_exe: str,
    is_test: bool,
) -> Path:
    scenes = meta["scenes"]
    n_scenes = len(scenes)
    total_frames = int(round(duration * VIDEO_FPS))
    exact_dur = total_frames / VIDEO_FPS

    phrases = timing.get("phrases", [])
    pause_starts = [float(p["start"]) for p in phrases if p.get("start", 0) > 1.0]
    cuts = [0.0]
    for i in range(1, n_scenes):
        ideal = exact_dur * i / n_scenes
        if pause_starts:
            near = min(pause_starts, key=lambda x: abs(x - ideal))
            if abs(near - ideal) < 3.0 and near > cuts[-1] + 3.0:
                ideal = near
        cuts.append(round(ideal, 3))
    cuts.append(exact_dur)

    vintage_idx = int(n_scenes * 0.72)
    vintage_dur = max(5.5, cuts[vintage_idx + 1] - cuts[vintage_idx])
    vintage_mp4 = run_vintage_engine_insert(
        scripts["vintage_engine"], meta, vintage_dur, WORK_DIR / "vintage.mp4"
    )

    inserts: List[List[Any]] = []
    covered_windows: List[Tuple[float, float]] = []
    overlays: List[Dict[str, Any]] = []
    storyboard: List[Dict[str, Any]] = []
    cues: Dict[str, Any] = {
        "duration": exact_dur,
        "pop": [], "whoosh": [], "swipe": [], "tick": [], "ping": [],
        "highlight": [], "glitch": [], "thud": [], "boom": [],
        "riser": [], "silence_drops": [], "tension": [], "film": [],
    }

    for i, sc in enumerate(scenes):
        t0, t1 = cuts[i], cuts[i + 1]
        vt = sc["visual_type"]
        sfx = sc["sfx"]
        if sfx in cues and isinstance(cues[sfx], list):
            if sfx == "riser":
                cues["riser"].append([max(0.0, t0 - 1.4), 1.4])
            else:
                cues[sfx].append(round(t0, 2))
        else:
            cues["whoosh"].append(round(t0, 2))

        is_board_beat = vt.startswith("BOARD_") and i != vintage_idx and i not in flow_clips and i < n_scenes - 1
        if i == vintage_idx:
            inserts.append([t0, t1, str(vintage_mp4), False, "none"])
            covered_windows.append((t0, t1))
            cues["film"].append([round(t0, 2), round(t1, 2)])
            used_type = "VINTAGE_2D_INSERT"
        elif i in flow_clips:
            inserts.append([t0, t1, str(flow_clips[i]), True, sc["camera_motion"]])
            covered_windows.append((t0, t1))
            used_type = "FLOW_PRO_VIDEO"
        elif not is_board_beat and i < n_scenes - 1:
            styled_p = STYLED_DIR / f"styled_{i:03d}.jpg"
            style_full_bleed_scene(raw_images[i], sc, fonts, styled_p)
            inserts.append([t0, t1, str(styled_p), (i % 4 == 2), sc["camera_motion"]])
            covered_windows.append((t0, t1))
            used_type = vt
        else:
            # Uncovered -> board_engine.py animated evidence board + red strings + finale!
            used_type = "BOARD_ENGINE_3D"

        if i == int(n_scenes * 0.65):
            cues["riser"].append([max(0.0, t0 - 1.5), 1.5])
            cues["silence_drops"].append([max(0.0, t0 - 0.9), round(t0, 2)])
            cues["boom"].append(round(t0, 2))
            cues["tension"].append(round(t0, 2))

        ko = dict(sc["kinetic_overlay"])
        if i == n_scenes - 1:
            ov_t0 = max(t0 + 0.2, t1 - 5.0)
            ov_t1 = max(ov_t0 + 1.8, t1 - 2.8) if (t1 - t0) > 6.0 else t1 - 0.5
            cues["glitch"].append(round(max(t0, t1 - 3.1), 2))
        else:
            ov_t0 = round(t0 + 0.35, 2)
            ov_t1 = round(min(t1 - 0.25, ov_t0 + 3.2), 2)
        if ov_t1 > ov_t0 + 0.4:
            ko["t0"] = ov_t0
            ko["t1"] = ov_t1
            overlays.append(ko)
            cues["pop"].append(ov_t0)

        cur_t = ov_t1 + 1.1
        while cur_t + 2.4 < t1 - 0.5 and i < n_scenes - 1:
            overlays.append({
                "kind": "caption",
                "main": sc["scene_headline"],
                "highlight": sc["scene_headline"].split()[0] if sc["scene_headline"] else "",
                "t0": round(cur_t, 2),
                "t1": round(min(t1 - 0.2, cur_t + 2.6), 2),
            })
            cues["tick"].append(round(cur_t, 2))
            cur_t += 4.0

        storyboard.append({
            "idx": sc["scene_id"],
            "t0": t0,
            "t1": t1,
            "type": used_type,
            "text": ko.get("main", ""),
            "line": sc.get("image_prompt", "")[:140],
            "camera": sc["camera_motion"],
            "sfx": sfx,
        })

    sb_json = WORK_DIR / "storyboard.json"
    sb_json.write_text(json.dumps(storyboard, ensure_ascii=False, indent=2), encoding="utf-8")
    subprocess.run([sys.executable, str(scripts["make_storyboard_html"]), str(sb_json), str(OUTPUT_DIR / "storyboard.html")], check=True)

    cues_json = WORK_DIR / "cues.json"
    cues_json.write_text(json.dumps(cues, indent=2), encoding="utf-8")

    bgm_file = Path(BGM_PATH) if (BGM_PATH and os.path.isfile(BGM_PATH)) else synthesize_story_bgm(
        meta.get("bgm_mood", "thriller"), AUDIO_DIR / "bgm.wav"
    )
    bed_wav = AUDIO_DIR / "bed.wav"
    subprocess.run([sys.executable, str(scripts["sound_bed"]), str(cues_json), str(bed_wav), "--bgm", str(bgm_file)], check=True)

    # Frame-accurate chapter ranges shared between board_engine.py and splice_kinetic.py
    num_chapters = 3 if is_test else 10
    scenes_per_chap = max(2, math.ceil(n_scenes / num_chapters))
    chap_meta: List[Tuple[int, int, float, float]] = []
    for start_idx in range(0, n_scenes, scenes_per_chap):
        end_idx = min(n_scenes, start_idx + scenes_per_chap)
        c_t0, c_t1 = cuts[start_idx], cuts[end_idx]
        f0, f1 = int(round(c_t0 * VIDEO_FPS)), int(round(c_t1 * VIDEO_FPS))
        if f1 > f0:
            chap_meta.append((f0, f1, c_t0, (f1 - f0) / VIDEO_FPS))

    board_chaps = run_board_engine_chapters(
        scripts["board_engine"],
        meta,
        map_img,
        raw_images[: min(12, len(raw_images))],
        exact_dur,
        covered_windows,
        [(f0, f1) for f0, f1, _, _ in chap_meta],
    )

    splice_tasks: List[Tuple[Path, Path]] = []
    chap_outputs: List[Path] = []
    for ci, ((_, _, c_t0, c_dur), b_chap) in enumerate(zip(chap_meta, board_chaps)):
        c_t1 = c_t0 + c_dur
        c_ins = []
        for ins in inserts:
            if ins[1] > c_t0 and ins[0] < c_t1:
                c_ins.append([round(max(0.0, ins[0] - c_t0), 4), round(min(c_dur, ins[1] - c_t0), 4), ins[2], ins[3], ins[4]])
        c_ovs = []
        for ov in overlays:
            if ov["t1"] > c_t0 and ov["t0"] < c_t1:
                oc = dict(ov)
                oc["t0"] = round(max(0.0, ov["t0"] - c_t0), 4)
                oc["t1"] = round(min(c_dur, ov["t1"] - c_t0), 4)
                if oc["t1"] > oc["t0"] + 0.1:
                    c_ovs.append(oc)

        chap_mp4 = CHAPTERS_DIR / f"chap_{ci:02d}.mp4"
        chap_cfg = CHAPTERS_DIR / f"chap_{ci:02d}.json"
        chap_cfg.write_text(
            json.dumps({
                "duration": c_dur,
                "board_video": str(b_chap),
                "inserts": c_ins,
                "kinetic_overlays": c_ovs,
                "out_video": str(chap_mp4),
            }),
            encoding="utf-8",
        )
        splice_tasks.append((scripts["splice_kinetic"], chap_cfg))
        chap_outputs.append(chap_mp4)

    def _run_splice(t_arg: Tuple[Path, Path]) -> None:
        subprocess.run([sys.executable, str(t_arg[0]), str(t_arg[1])], check=True)

    max_workers = min(4, max(1, os.cpu_count() or 2))
    log.info("Splicing %d 1080p chapters via splice_kinetic.py (%d workers)...", len(splice_tasks), max_workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        list(pool.map(_run_splice, splice_tasks))

    chap_list = CHAPTERS_DIR / "chapters.txt"
    chap_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in chap_outputs) + "\n", encoding="utf-8")
    video_silent = WORK_DIR / "video_silent.mp4"
    subprocess.run(
        [ffmpeg_exe, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(chap_list), "-c", "copy", str(video_silent)],
        check=True,
    )

    final_mp4 = OUTPUT_DIR / "final_documentary.mp4"
    voice_clean = AUDIO_DIR / "voice_clean.wav"
    subprocess.run(["bash", str(scripts["mix_and_mux"]), str(video_silent), str(voice_clean), str(bed_wav), str(final_mp4)], check=True)
    return final_mp4


# ---------- 11. VIRAL HIGH-CTR BENGALI THUMBNAIL (HindSiliguri-Bold.ttf) ----------
def create_viral_thumbnail(
    fetcher: VisualFetcher, meta: Dict[str, Any], fonts: Dict[str, Optional[str]], out_jpg: Path
) -> Path:
    bg_path = WORK_DIR / "thumb_bg.jpg"
    fetcher.fetch_unique_image(
        999,
        meta.get("thumbnail_prompt", meta["topic"]),
        meta.get("topic_slug", "mystery").replace("-", " "),
        bg_path,
    )
    base = Image.open(bg_path).convert("RGB").resize((1280, 720), Image.Resampling.LANCZOS)
    base = ImageEnhance.Contrast(base).enhance(1.32)
    base = ImageEnhance.Color(base).enhance(1.15)

    # Dark moody vignette + dramatic crimson left/bottom rim glow
    arr = np.asarray(base, dtype=np.float32)
    yy, xx = np.ogrid[:720, :1280]
    vig = 1.0 - 0.52 * np.clip(((xx - 720) / 760.0) ** 2 + ((yy - 330) / 460.0) ** 2, 0, 1)
    arr *= vig[..., None]
    red_glow = np.exp(-(((xx - 260) / 420.0) ** 2 + ((yy - 560) / 300.0) ** 2))
    arr += red_glow[..., None] * np.array([75, 10, 12], dtype=np.float32)
    im = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).convert("RGBA")

    # Deep bottom gradient scrim for maximum Bengali text contrast
    scrim = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    for y in range(280, 720):
        alpha = int(242 * ((y - 280) / 440.0) ** 1.15)
        sd.line([(0, y), (1280, y)], fill=(6, 7, 10, alpha))
    im = Image.alpha_composite(im, scrim)

    # Red investigative circle highlight on right focal area
    ring_layer = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_layer)
    rd.ellipse([780, 120, 1090, 430], outline=(235, 36, 36, 235), width=9)
    rd.line([(680, 275), (775, 275)], fill=(235, 36, 36, 240), width=10)
    im = Image.alpha_composite(im, ring_layer)

    # Glowing red English badge
    badge = sanitize_ascii_upper(meta.get("thumbnail_badge_en"), "TOP SECRET", 4)
    f_badge = load_font(fonts["mono"] or fonts["serif"], 36)
    bw = f_badge.getbbox(badge)[2]
    glow_layer = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    gd.rounded_rectangle([46, 40, 46 + bw + 48, 108], radius=8, fill=(220, 35, 35, 220))
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(10))
    im = Image.alpha_composite(im, glow_layer)

    d = ImageDraw.Draw(im)
    d.rounded_rectangle([48, 42, 48 + bw + 44, 104], radius=6, fill=(208, 32, 32, 255), outline=(255, 215, 0, 220), width=3)
    d.text((70, 54), badge, font=f_badge, fill=(255, 255, 255, 255))

    # Huge Bengali Headline (HindSiliguri-Bold.ttf) with glowing accent + thick black stroke
    bn_text = str(meta.get("thumbnail_text_bn", "আসল সত্য কী?")).strip()
    words = bn_text.split()
    if len(words) >= 3:
        mid = len(words) // 2
        lines_bn = [" ".join(words[:mid]), " ".join(words[mid:])]
    else:
        lines_bn = [bn_text]

    f_size = 108 if len(lines_bn) == 1 else 88
    f_bn = load_font(fonts["bengali"], f_size)
    while f_size > 58 and max(f_bn.getbbox(ln)[2] for ln in lines_bn) > 1160:
        f_size -= 6
        f_bn = load_font(fonts["bengali"], f_size)

    txt_glow = Image.new("RGBA", (1280, 720), (0, 0, 0, 0))
    tgd = ImageDraw.Draw(txt_glow)
    y_start = 548 if len(lines_bn) == 1 else 452
    line_step = int(f_size * 1.18)
    for li, ln in enumerate(lines_bn):
        tw = f_bn.getbbox(ln)[2]
        tx = max(48, (1280 - tw) // 2)
        ty = y_start + li * line_step
        glow_col = (255, 190, 0, 175) if li == 0 else (235, 45, 45, 175)
        tgd.text((tx, ty), ln, font=f_bn, fill=glow_col)
    txt_glow = txt_glow.filter(ImageFilter.GaussianBlur(14))
    im = Image.alpha_composite(im, txt_glow)

    d = ImageDraw.Draw(im)
    for li, ln in enumerate(lines_bn):
        tw = f_bn.getbbox(ln)[2]
        tx = max(48, (1280 - tw) // 2)
        ty = y_start + li * line_step
        fill_col = (255, 218, 0, 255) if li == 0 else (255, 255, 255, 255)
        d.text((tx, ty), ln, font=f_bn, fill=fill_col, stroke_width=8, stroke_fill=(0, 0, 0, 255))

    im.convert("RGB").save(out_jpg, quality=95)
    log.info("Generated viral high-CTR thumbnail -> %s", out_jpg)
    return out_jpg


# ---------- 12. YOUTUBE UPLOAD (STRICTLY BONGTRACE CHANNEL ONLY) ----------
def upload_to_youtube_if_bongtrace(
    yt, channel_title: str, video_path: Path, thumb_path: Path, meta: Dict[str, Any], is_test: bool
) -> Tuple[str, str, str]:
    if is_test:
        return "", "Skipped (--test 2-min preview mode)", "Test Preview Only"
    if yt is None:
        return "", "Skipped (YT_TOKEN not configured)", "Not Scheduled"
    if channel_title.strip().lower() != "bongtrace":
        msg = f"Skipped (authenticated channel is '{channel_title}', expected 'BongTrace')"
        log.warning("SAFETY GUARD: %s", msg)
        return "", msg, "Not Scheduled"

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
    log.info("Uploaded to BongTrace channel: %s (publishAt %s)", yt_url, publish_utc)
    try:
        yt.thumbnails().set(videoId=vid_id, media_body=MediaFileUpload(str(thumb_path))).execute()
    except Exception as exc:
        log.warning("YouTube thumbnail upload warning: %s", exc)
    return vid_id, yt_url, publish_ist


# ---------- MAIN ----------
def main() -> None:
    parser = argparse.ArgumentParser(description="BongTrace Pro Autonomous Documentary Pipeline")
    parser.add_argument("--test", action="store_true", help="Generate a 2-minute verification preview and send to Telegram")
    args = parser.parse_args()
    is_test = args.test or os.getenv("TEST_MODE", "").strip().lower() == "true"

    tg = TelegramBot(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)
    try:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is missing.")

        ffmpeg_exe, ffprobe_exe = setup_ffmpeg()
        skills = extract_skills()
        fonts = resolve_fonts()

        tg_instruction = tg.fetch_instruction()
        directive = MANUAL_TOPIC or tg_instruction
        mode_tag = "🧪 TEST PREVIEW (2-Min)" if is_test else "🎬 FULL PRODUCTION (20-Min)"

        tg.send(
            f"{mode_tag} — BongTrace Pro Pipeline শুরু হয়েছে!\n"
            f"📌 নির্দেশনা: {directive if directive else 'Google Search Grounded Trending Discovery'}"
        )

        client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(api_version="v1beta", timeout=45_000),
        )
        tts_client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(api_version="v1beta", timeout=240_000),
        )
        text_models, tts_models, img_models = discover_gemini_models(client)
        used_entries = load_used_topics()
        rss_headlines = fetch_trending_rss()
        url_context = fetch_url_context_if_any(directive)

        yt, channel_title, recent_yt_titles = inspect_youtube_channel()
        if yt is not None and channel_title.strip().lower() != "bongtrace":
            tg.send(f"⚠️ YouTube Channel Guard: Authenticated channel is '{channel_title}' (not 'BongTrace'). YouTube upload will be safely skipped.")

        research_dossier = research_trending_topic(
            client, text_models, directive, url_context, used_entries, recent_yt_titles, rss_headlines
        )
        scene_count = 12 if is_test else 60
        meta = generate_seo_and_scenes(
            client, text_models, research_dossier, skills["docs"], scene_count, is_test
        )
        (OUTPUT_DIR / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        tg.send(
            f"✅ রিসার্চ ও স্টোরিবোর্ড তৈরি হয়েছে:\n"
            f"🎯 টপিক: {meta['topic']}\n"
            f"📺 টাইটেল: {meta['title']}\n"
            f"🎙️ Gemini 'Charon' বাংলা ভয়েসওভার ও Google Flow ক্লিপ তৈরি হচ্ছে..."
        )

        script = generate_bengali_script(client, text_models, meta, research_dossier, is_test)
        raw_wav = synthesize_charon_voice(tts_client, tts_models, script, ffmpeg_exe)
        _, timing = run_align_timing(raw_wav, script, skills["scripts"]["align_timing"], ffmpeg_exe, ffprobe_exe)
        duration = timing["duration"]
        mins, secs = divmod(int(duration), 60)

        # Fetch unique archival/AI images + map for board_engine.py
        fetcher = VisualFetcher(client, img_models, meta.get("style_bible", "Cinematic investigative documentary"))
        map_img = SCENES_DIR / "board_map.jpg"
        fetcher.fetch_unique_image(
            900,
            f"Detailed dark cartographic map of {meta['board_meta']['map_query']}, clean archive map, no text",
            meta["board_meta"]["map_query"],
            map_img,
        )

        raw_images: List[Path] = []
        flow_candidates: List[Tuple[int, str]] = []
        flow_target = 3 if is_test else 8
        for idx, sc in enumerate(meta["scenes"]):
            raw_p = SCENES_DIR / f"raw_{idx:03d}.jpg"
            fetcher.fetch_unique_image(idx, sc["image_prompt"], sc["wikimedia_query"], raw_p)
            raw_images.append(raw_p)
            if sc["visual_type"] in ("FLOW_CINEMATIC", "FULL_BLEED_CINEMATIC", "SILHOUETTE_DRAMA") and len(flow_candidates) < flow_target:
                flow_candidates.append((idx, sc["flow_prompt"]))

        flow_clips = generate_flow_clips_playwright(
            flow_candidates, ffmpeg_exe, max_total_sec=(210.0 if is_test else 600.0)
        )
        tg.send(
            f"🎙️ Charon ভয়েসওভার সম্পন্ন ({mins}:{secs:02d}) | Flow ক্লিপ: {len(flow_clips)}টি।\n"
            f"🎞️ board_engine.py + vintage_engine.py + splice_kinetic.py রেন্ডার শুরু হয়েছে..."
        )

        final_mp4 = render_with_skill_pipeline(
            meta, duration, timing, raw_images, map_img, flow_clips, skills["scripts"], fonts, ffmpeg_exe, is_test
        )
        if not final_mp4.is_file() or final_mp4.stat().st_size < 100000:
            raise RuntimeError("Rendered output/final_documentary.mp4 is missing or empty.")

        thumb_jpg = create_viral_thumbnail(fetcher, meta, fonts, OUTPUT_DIR / "thumbnail.jpg")

        yt_id, yt_url, publish_ist = upload_to_youtube_if_bongtrace(
            yt, channel_title, final_mp4, thumb_jpg, meta, is_test
        )
        if not is_test:
            save_used_topic(meta["topic"], meta["title"], meta.get("topic_slug", ""), yt_id)

        repo = os.getenv("GITHUB_REPOSITORY", "")
        run_id = os.getenv("GITHUB_RUN_ID", "")
        artifact_url = (
            f"https://github.com/{repo}/actions/runs/{run_id}" if repo and run_id else f"https://github.com/{repo}/actions"
        )

        tg.send_photo(
            thumb_jpg,
            f"🎉 BongTrace {'2-Min Test Preview' if is_test else 'Documentary'} Ready!\n\n"
            f"📺 Title: {meta['title']}\n"
            f"⏱️ Duration: {mins}:{secs:02d} (Voice: Gemini Charon)\n"
            f"🔗 YouTube Status ({publish_ist}): {yt_url}\n"
            f"📦 GitHub Actions Artifact:\n{artifact_url}",
        )

        if is_test:
            # Ensure video fits under Telegram Bot API 50 MB limit
            send_vid = final_mp4
            if final_mp4.stat().st_size > 46 * 1024 * 1024:
                tg_preview = WORK_DIR / "tg_preview.mp4"
                subprocess.run(
                    [
                        ffmpeg_exe, "-y", "-loglevel", "error", "-i", str(final_mp4),
                        "-vf", "scale=1280:720", "-c:v", "libx264", "-preset", "veryfast", "-crf", "27",
                        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(tg_preview),
                    ],
                    check=True,
                )
                send_vid = tg_preview
            tg.send_video(send_vid, f"🎬 2-Min Quality Verification Preview\n{meta['title']}")

        fb_text = str(meta.get("facebook_post", "")).replace("[YOUTUBE_LINK]", yt_url).replace("[YOUR LINK]", yt_url)
        tags_csv = ", ".join(meta.get("tags", []))
        hashtags_str = " ".join(meta.get("hashtags", []))
        tg.send(
            f"📋 Copy-Paste SEO & Facebook Package:\n\n"
            f"🏷️ Title:\n{meta['title']}\n\n"
            f"📝 Description:\n{meta['seo_description']}\n\n"
            f"🔖 Tags:\n{tags_csv}\n\n"
            f"📘 Facebook Post:\n{fb_text}\n\n"
            f"#️⃣ Hashtags: {hashtags_str}\n\n"
            f"📌 Pin Comment: {meta.get('pin_comment', '')}"
        )
        log.info("Pipeline completed cleanly.")

    except Exception:
        tb = traceback.format_exc()
        log.error("Pipeline failed:\n%s", tb)
        repo = os.getenv("GITHUB_REPOSITORY", "")
        run_id = os.getenv("GITHUB_RUN_ID", "")
        run_url = f"https://github.com/{repo}/actions/runs/{run_id}" if repo and run_id else ""
        tg.send(f"⚠️ BongTrace Pro Error:\n{tb[-3200:]}\n\nLogs: {run_url}")
        sys.exit(1)


if __name__ == "__main__":
    main()
