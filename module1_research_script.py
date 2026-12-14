import html
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timezone

import feedparser
import requests
import trafilatura
from bs4 import BeautifulSoup

# --- CONFIG ---
NICHE = "Business, Tech, AI & Startup Case Studies (India + Global)"
LANGUAGE = "Hinglish (Conversational Hindi in Roman script, documentary tone)"
HISTORY_FILE = "data/history.json"
OUTPUT_DIR = "output"

RSS_FEEDS = [
    ("Economic Times Tech", "https://economictimes.indiatimes.com/tech/rssfeeds/13357270.cms"),
    ("Livemint Companies", "https://www.livemint.com/rss/companies"),
    ("TechCrunch", "https://techcrunch.com/feed/"),
    ("The Verge", "https://www.theverge.com/rss/index.xml"),
]

PREFERRED_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
]


def discover_fallback_models(api_key: str) -> list:
    try:
        r = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}",
            timeout=20,
        )
        if r.status_code != 200:
            return []
        models = []
        for m in r.json().get("models", []):
            name = m.get("name", "").replace("models/", "")
            methods = m.get("supportedGenerationMethods", [])
            if "generateContent" in methods and "flash" in name.lower() and "tts" not in name.lower() and "image" not in name.lower():
                if name not in PREFERRED_MODELS:
                    models.append(name)
        return models[:4]
    except Exception:
        return []


def extract_json_object(raw_text: str) -> dict:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def call_gemini(prompt: str, expect_json: bool = False) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY secret khali ya missing hai! GitHub Secrets check karo.")

    models_to_try = list(PREFERRED_MODELS)
    errors = []

    for attempt_round in range(2):
        if attempt_round == 1:
            models_to_try = discover_fallback_models(api_key)
            if not models_to_try:
                break

        for model in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.7},
            }
            if expect_json:
                payload["generationConfig"]["responseMimeType"] = "application/json"

            for retry in range(2):
                try:
                    resp = requests.post(url, json=payload, timeout=90)
                    if resp.status_code == 200:
                        data = resp.json()
                        text = data["candidates"][0]["content"]["parts"][0]["text"]
                        print(f"[Gemini OK] Model used: {model}")
                        return text.strip()
                    if resp.status_code == 429 and retry == 0:
                        print(f"[Gemini 429] {model} rate limit — 10s wait...")
                        time.sleep(10)
                        continue
                    err_msg = f"{model} -> HTTP {resp.status_code}: {resp.text[:220]}"
                    print(f"[Gemini Fail] {err_msg}")
                    errors.append(err_msg)
                    break
                except Exception as exc:
                    err_msg = f"{model} -> {exc}"
                    print(f"[Gemini Fail] {err_msg}")
                    errors.append(err_msg)
                    break

    raise RuntimeError("Sabhi Gemini models fail ho gaye:\n" + "\n".join(errors))


def load_history() -> list:
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_history(history: list) -> None:
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def scrape_article_text(url: str, max_chars: int = 2500) -> str:
    try:
        downloaded = trafilatura.fetch_url(url)
        if downloaded:
            extracted = trafilatura.extract(downloaded)
            if extracted and len(extracted) > 200:
                return extracted[:max_chars]
    except Exception:
        pass

    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        text = " ".join(p for p in paragraphs if len(p) > 40)
        return text[:max_chars]
    except Exception:
        return ""


def fetch_candidate_stories() -> list:
    stories = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_url)
            for entry in feed.entries[:8]:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()
                summary = BeautifulSoup(entry.get("summary", ""), "html.parser").get_text(" ", strip=True)
                if title and link:
                    stories.append({
                        "source": source_name,
                        "title": title,
                        "url": link,
                        "summary": summary[:350],
                    })
        except Exception as exc:
            print(f"[RSS Warning] {source_name}: {exc}")
    return stories


def fetch_extra_sources_for_topic(search_query: str, exclude_url: str) -> list:
    encoded = urllib.parse.quote(search_query)
    gnews_url = f"https://news.google.com/rss/search?q={encoded}&hl=en-IN&gl=IN&ceid=IN:en"
    feed = feedparser.parse(gnews_url)
    extra = []
    seen_sources = set()

    for entry in feed.entries[:10]:
        link = entry.get("link", "").strip()
        title = entry.get("title", "").strip()
        source = entry.get("source", {}).get("title", "News Source") if hasattr(entry, "source") else "News Source"
        if not link or link == exclude_url or source in seen_sources:
            continue
        seen_sources.add(source)
        text = scrape_article_text(link, max_chars=1800)
        if not text:
            text = BeautifulSoup(entry.get("summary", ""), "html.parser").get_text(" ", strip=True)
        extra.append({
            "source": source,
            "title": title,
            "url": link,
            "facts_excerpt": text[:1800],
        })
        if len(extra) >= 3:
            break
    return extra


def run_research_agent(history: list) -> dict:
    stories = fetch_candidate_stories()
    if not stories:
        raise RuntimeError("Koi RSS news story nahi mili.")

    past_topics = [h.get("topic", "") for h in history[-30:]]
    numbered = "\n".join(
        f"{i}. [{s['source']}] {s['title']} — {s['summary']}"
        for i, s in enumerate(stories[:24])
    )

    pick_prompt = f"""
You are a senior YouTube strategist for a high-retention Hindi/Hinglish documentary channel in the niche: {NICHE}.
From the live news stories below, pick the SINGLE best topic that can get high CTR and lakhs of views in India as a 6-7 minute deep-dive case study.

NEVER repeat any of these past topics:
{json.dumps(past_topics, ensure_ascii=False)}

Candidate stories:
{numbered}

Return ONLY valid JSON with these exact keys:
{{
  "story_index": 0,
  "topic": "clear topic title",
  "search_query": "3-5 word clean search query to find more articles on this exact story",
  "viral_angle": "sharp documentary angle / mystery / business lesson"
}}
"""
    pick_raw = call_gemini(pick_prompt, expect_json=True)
    pick = extract_json_object(pick_raw)
    idx = int(pick.get("story_index", 0))
    chosen = stories[idx] if 0 <= idx < len(stories) else stories[0]

    primary_text = scrape_article_text(chosen["url"], max_chars=2800) or chosen["summary"]
    sources = [{
        "source": chosen["source"],
        "title": chosen["title"],
        "url": chosen["url"],
        "facts_excerpt": primary_text,
    }]

    extra_sources = fetch_extra_sources_for_topic(pick["search_query"], chosen["url"])
    sources.extend(extra_sources)

    return {
        "date_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "topic": pick["topic"],
        "viral_angle": pick["viral_angle"],
        "sources": sources,
    }


def run_script_agent(research: dict) -> dict:
    sources_blob = "\n\n".join(
        f"SOURCE {i+1}: {s['source']} | {s['title']}\nURL: {s['url']}\nCONTENT: {s['facts_excerpt']}"
        for i, s in enumerate(research["sources"])
    )

    script_prompt = f"""
You are an elite Hinglish YouTube Documentary Scriptwriter (Think School / Nitish Rajput / MagnatesMedia style).
Write a high-retention 6-7 minute video script (STRICTLY 900 to 1050 words of spoken narration) based ONLY on the verified research sources below.

TOPIC: {research['topic']}
ANGLE: {research['viral_angle']}
LANGUAGE: {LANGUAGE}

STRICT RULES:
1. 0:00-0:15 HOOK: Start with a shocking fact, tension, or mystery. NEVER say "Hello dosto", "Aaj hum baat karenge", or "Welcome back".
2. RETENTION: Include curiosity loops every 60-90 seconds so viewers watch till the end.
3. ORIGINALITY: Give sharp business/tech analysis and your own perspective. NO copy-paste, NO invented numbers or fake quotes. Every fact must come from the sources.
4. VISUAL CUES: Split the script into 14-18 short scenes. Each scene must have spoken Hinglish narration plus a specific visual prompt in English for stock footage / AI image and an sfx cue (whoosh, boom, click, none).

VERIFIED SOURCES:
{sources_blob}

Return ONLY valid JSON with these exact keys:
{{
  "youtube_title": "High-CTR Hinglish/English title under 68 chars",
  "thumbnail_text": "2-4 punchy words for thumbnail",
  "hook_15s": "exact opening 15-second hook",
  "summary_points": ["point 1", "point 2", "point 3"],
  "scenes": [
    {{
      "scene_no": 1,
      "chapter": "short chapter name",
      "narration": "spoken Hinglish text for this scene",
      "visual_prompt": "exact visual description in English for stock clip or AI image",
      "sfx": "whoosh"
    }}
  ],
  "cta_outro": "short engaging question for comments"
}}
"""
    raw = call_gemini(script_prompt, expect_json=True)
    script_data = extract_json_object(raw)

    full_narration = " ".join(s.get("narration", "") for s in script_data.get("scenes", []))
    word_count = len(re.findall(r"\w+", full_narration))
    script_data["word_count"] = word_count
    script_data["sources"] = [{"source": s["source"], "url": s["url"]} for s in research["sources"]]
    return script_data


def run_quick_qa(script_data: dict) -> dict:
    qa_prompt = f"""
You are a strict YouTube Quality Manager. Score this script out of 10 on:
1. Hook strength (no boring intro)
2. Fact-grounding & originality (no generic AI fluff)
3. Retention pacing & word count (target 900-1050 words; actual: {script_data['word_count']})
4. YouTube monetization safety (original commentary, no policy issues)

TITLE: {script_data['youtube_title']}
HOOK: {script_data['hook_15s']}
WORD COUNT: {script_data['word_count']}
SOURCES COUNT: {len(script_data['sources'])}
SCENES SAMPLE: {json.dumps(script_data['scenes'][:4], ensure_ascii=False)}

Return ONLY valid JSON:
{{
  "score": 8,
  "passed": true,
  "feedback": "1-2 crisp Hinglish sentences"
}}
"""
    raw = call_gemini(qa_prompt, expect_json=True)
    return extract_json_object(raw)


def send_telegram_report(research: dict, script_data: dict, qa: dict) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN ya TELEGRAM_CHAT_ID secret missing hai!")

    sources_text = "\n".join(
        f"• {html.escape(s['source'])}: {html.escape(s['url'])}"
        for s in script_data["sources"][:4]
    )

    msg = (
        f"🎬 <b>Module 1 Test Report (Research + Script)</b>\n\n"
        f"<b>Title:</b> {html.escape(script_data['youtube_title'])}\n"
        f"<b>Thumbnail Text:</b> {html.escape(script_data['thumbnail_text'])}\n"
        f"<b>Words:</b> {script_data['word_count']} words ({len(script_data['scenes'])} scenes)\n"
        f"<b>QA Score:</b> {qa['score']}/10 ({'PASS ✅' if qa.get('passed') else 'NEEDS WORK ⚠️'})\n"
        f"<b>QA Note:</b> {html.escape(qa.get('feedback', ''))}\n\n"
        f"<b>15s Hook Preview:</b>\n<i>{html.escape(script_data['hook_15s'])}</i>\n\n"
        f"<b>Sources ({len(script_data['sources'])}):</b>\n{sources_text}"
    )

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram error {resp.status_code}: {resp.text}")
    print("[Telegram OK] Report sent!")


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    history = load_history()

    print("1/3 Research Agent chal raha hai...")
    research = run_research_agent(history)
    with open(f"{OUTPUT_DIR}/research.json", "w", encoding="utf-8") as f:
        json.dump(research, f, indent=2, ensure_ascii=False)

    print("2/3 Documentary Script Agent chal raha hai...")
    script_data = run_script_agent(research)
    qa = run_quick_qa(script_data)

    if not qa.get("passed", False):
        print(f"QA Score {qa.get('score')}/10 — Auto-retrying script...")
        script_data = run_script_agent(research)
        qa = run_quick_qa(script_data)

    with open(f"{OUTPUT_DIR}/script.json", "w", encoding="utf-8") as f:
        json.dump({"script": script_data, "qa": qa}, f, indent=2, ensure_ascii=False)

    history.append({
        "date": research["date_utc"],
        "topic": research["topic"],
        "title": script_data["youtube_title"],
    })
    save_history(history)

    print("3/3 Telegram par report bhej rahe hain...")
    send_telegram_report(research, script_data, qa)
    print("Module 1 Complete!")


if __name__ == "__main__":
    main()
