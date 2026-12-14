import os, json, zipfile, asyncio, requests, datetime, base64, subprocess, random
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageFont
import edge_tts

os.makedirs(".agents/skills", exist_ok=True)
os.makedirs("output/clips", exist_ok=True)

TG_TOKEN = os.environ["TELEGRAM_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]
TG_API = base64.b64decode("aHR0cHM6Ly9hcGkudGVsZWdyYW0ub3JnL2JvdA==").decode() + TG_TOKEN

def send_tg(text):
    try:
        requests.post(f"{TG_API}/sendMessage", data={"chat_id": TG_CHAT, "text": text[:4000]})
    except Exception as e:
        print("TG Error:", e)

def send_tg_photo(photo_path, caption):
    try:
        with open(photo_path, "rb") as img:
            requests.post(f"{TG_API}/sendPhoto", data={"chat_id": TG_CHAT, "caption": caption[:1000]}, files={"photo": img})
    except Exception as e:
        print("TG Photo Error:", e)

def get_tg_instructions():
    try:
        res = requests.get(f"{TG_API}/getUpdates").json()
        msgs = [m["message"]["text"] for m in res.get("result", []) if "message" in m and str(m["message"]["chat"]["id"]) == str(TG_CHAT) and "text" in m["message"]]
        return msgs[-5:] if msgs else []
    except:
        return []

user_notes = get_tg_instructions()
send_tg("🤖 বংট্রেস প্রো এজেন্ট কাজ শুরু করেছে!\n১. আপনার স্কিল ফাইল ও টেলিগ্রাম নির্দেশনা পড়া হচ্ছে...")

for f in os.listdir("."):
    if f.endswith(".zip"):
        with zipfile.ZipFile(f, "r") as z:
            z.extractall(".agents/skills")

skills_text = ""
for root, _, files in os.walk(".agents/skills"):
    for file in files:
        if file.endswith((".md", ".txt")):
            with open(os.path.join(root, file), "r", encoding="utf-8", errors="ignore") as fp:
                skills_text += f"\n--- {file} ---\n" + fp.read()

creds = Credentials.from_authorized_user_info(json.loads(os.environ["YT_TOKEN"]))
yt = build("youtube", "v3", credentials=creds)

# Check previous video performance for self-improvement
past_feedback = ""
try:
    ch = yt.channels().list(part="contentDetails", mine=True).execute()
    uploads_id = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    vids = yt.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=3).execute()
    past_titles = [v["snippet"]["title"] for v in vids.get("items", [])]
    past_feedback = f"Recent channel videos: {past_titles}. Improve hook, pacing, and CTR over these."
except Exception as e:
    past_feedback = "New channel launch: focus on ultra-high retention hook in first 30 seconds."

used_topics = json.load(open("used_topics.json")) if os.path.exists("used_topics.json") else []
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

prompt = f"""
You are a master Bengali documentary YouTube creator & video director. Strictly follow ALL rules in these skill files:
{skills_text[:15000]}

Channel Audit & Analytics Note: {past_feedback}
User Telegram Chat Guidance: {user_notes}
Already Used Topics (NEVER repeat or reverse): {used_topics}

Create a complete 20-minute Bengali documentary production plan. Return ONLY valid JSON with:
1. "topic": Brand new trending Bengali documentary topic.
2. "yt_title": High-CTR viral Bengali YouTube title.
3. "yt_desc": Full SEO-optimized Bengali YouTube description with chapters and tags.
4. "tags": List of 15 SEO tags.
5. "thumb_text": Short punchy 3-4 word Bengali text for thumbnail.
6. "thumb_prompt": Ultra-realistic dramatic thumbnail background image prompt (NO text in image).
7. "fb_post": Ready-to-copy Facebook video Title, engaging Bengali Description, and Hashtags.
8. "script": Full 20-minute Bengali documentary narration script (~2600 words, suspenseful storytelling).
9. "scene_prompts": List of 35 detailed cinematic visual prompts (covering the full 20-min timeline).
"""

res = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
raw_json = res.text.strip().removeprefix("```json").removesuffix("```").strip()
data = json.loads(raw_json)

used_topics.append(data["topic"])
json.dump(used_topics, open("used_topics.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)

send_tg(f"📝 টপিক চূড়ান্ত হয়েছে: {data['topic']}\n২. বাংলা ভয়েসওভার, ব্যাকগ্রাউন্ড মিউজিক ও ভিজ্যুয়াল তৈরি হচ্ছে...")

async def make_voice():
    communicate = edge_tts.Communicate(data["script"], "bn-BD-PradeepNeural", rate="-4%")
    await communicate.save("output/voice.mp3")

asyncio.run(make_voice())

# Generate Copyright-Free Ambient Documentary Music & SFX via FFmpeg synthesis
subprocess.run([
    "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=65:duration=1250",
    "-af", "lowpass=f=180,volume=0.06,aecho=0.8:0.88:60:0.4", "output/bgm.mp3"
], check=False)

# Generate Cinematic Visuals via Gemini Image API & apply Ken Burns Motion
visual_files = []
for idx, v_prompt in enumerate(data["scene_prompts"][:25]):
    img_path = f"output/clips/img_{idx:02d}.png"
    clip_path = f"output/clips/clip_{idx:02d}.mp4"
    try:
        img_res = client.models.generate_images(
            model="imagen-3.0-generate-002",
            prompt=f"Cinematic 4k documentary still, dramatic lighting, moody atmosphere, no text: {v_prompt}",
            config=dict(number_of_images=1, aspect_ratio="16:9")
        )
        for generated_image in img_res.generated_images:
            generated_image.image.save(img_path)
    except Exception:
        Image.new("RGB", (1920, 1080), (15, 20, 30)).save(img_path)

    zoom_dir = "zoom+0.001" if idx % 2 == 0 else "if(eq(on,1),1.15,zoom-0.001)"
    subprocess.run([
        "ffmpeg", "-y", "-loop", "1", "-i", img_path,
        "-vf", f"scale=1920:1080,zoompan=z='{zoom_dir}':d=300:s=1920x1080:fps=25,fade=t=in:st=0:d=0.5,fade=t=out:st=11.5:d=0.5",
        "-t", "12", "-c:v", "libx264", "-pix_fmt", "yuv420p", clip_path
    ], check=False)
    if os.path.exists(clip_path):
        visual_files.append(clip_path)

with open("output/concat.txt", "w") as cf:
    for _ in range(4):
        for vf in visual_files:
            cf.write(f"file '{os.path.abspath(vf)}'\n")

subprocess.run([
    "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "output/concat.txt",
    "-i", "output/voice.mp3", "-i", "output/bgm.mp3",
    "-filter_complex", "[1:a][2:a]amix=inputs=2:duration=first:dropout_transition=3[aout]",
    "-map", "0:v", "-map", "[aout]", "-c:v", "libx264", "-preset", "fast", "-crf", "22",
    "-c:a", "aac", "-b:a", "192k", "-shortest", "output/final_documentary.mp4"
], check=False)

# Generate Bengali Thumbnail
thumb_bg = "output/thumb_bg.png"
thumb_final = "output/thumbnail.jpg"
try:
    t_res = client.models.generate_images(
        model="imagen-3.0-generate-002",
        prompt=f"YouTube documentary thumbnail background, high contrast, dramatic lighting, NO TEXT: {data['thumb_prompt']}",
        config=dict(number_of_images=1, aspect_ratio="16:9")
    )
    t_res.generated_images[0].image.save(thumb_bg)
except Exception:
    Image.new("RGB", (1280, 720), (25, 10, 10)).save(thumb_bg)

im = Image.open(thumb_bg).resize((1280, 720))
draw = ImageDraw.Draw(im)
font_path = "/usr/share/fonts/truetype/hind-siliguri/HindSiliguri-Bold.ttf"
font = ImageFont.truetype(font_path, 85) if os.path.exists(font_path) else ImageFont.load_default()
draw.rectangle([(40, 520), (1240, 680)], fill=(0, 0, 0, 200))
draw.text((70, 550), data["thumb_text"], font=font, fill=(255, 220, 0))
im.save(thumb_final, quality=95)

# Schedule YouTube Upload 2 Hours Later (for HD Processing)
publish_at = (datetime.datetime.utcnow() + datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
yt_url = "Not uploaded (check logs)"
if os.path.exists("output/final_documentary.mp4"):
    body = {
        "snippet": {
            "title": data["yt_title"][:98],
            "description": data["yt_desc"],
            "tags": data.get("tags", []),
            "categoryId": "27"
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_at,
            "selfDeclaredMadeForKids": False
        }
    }
    media = MediaFileUpload("output/final_documentary.mp4", chunksize=-1, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = req.execute()
    vid_id = resp["id"]
    yt_url = f"https://youtu.be{vid_id}"
    yt.thumbnails().set(videoId=vid_id, media_body=MediaFileUpload(thumb_final)).execute()

send_tg_photo(thumb_final, f"🎉 ভিডিও তৈরি ও YouTube-এ সিডিউল সম্পন্ন!\n\n📺 YouTube লিংক (২ ঘণ্টা পর পাবলিশ হবে): {yt_url}\n💾 ডাউনলোড ফাইল (GitHub Actions Artifact): https://github.com{os.environ.get('GITHUB_REPOSITORY')}/actions")
send_tg(f"📘 Facebook-এ আপলোডের জন্য রেডি পোস্ট (কপি করুন):\n\n{data['fb_post']}")
