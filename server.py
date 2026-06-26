import os
import sys
import json
import time
import random
import hashlib
import sqlite3
import urllib.request
import urllib.parse
import re
from urllib.error import URLError, HTTPError
from datetime import datetime, timedelta
from pathlib import Path

from flask import (
    Flask, render_template, request, Response, jsonify, stream_with_context
)

# ── Social API Credentials (set via env vars or config) ──────
# Facebook / Instagram (Meta Graph API)
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "")
META_PAGE_ID = os.environ.get("META_PAGE_ID", "")  # Facebook Page ID
META_IG_USER_ID = os.environ.get("META_IG_USER_ID", "")  # Instagram Business Account ID

# TikTok (Content Posting API v2)
TIKTOK_ACCESS_TOKEN = os.environ.get("TIKTOK_ACCESS_TOKEN", "")
TIKTOK_OPEN_ID = os.environ.get("TIKTOK_OPEN_ID", "")

# YouTube
YOUTUBE_ACCESS_TOKEN = os.environ.get("YOUTUBE_ACCESS_TOKEN", "")
YOUTUBE_CHANNEL_ID = os.environ.get("YOUTUBE_CHANNEL_ID", "")

# External video generation provider
VIDEO_GEN_API_URL = os.environ.get("VIDEO_GEN_API_URL", "")
VIDEO_GEN_API_KEY = os.environ.get("VIDEO_GEN_API_KEY", "")

HAS_META_API = bool(META_ACCESS_TOKEN and META_PAGE_ID)
HAS_INSTAGRAM_API = bool(META_ACCESS_TOKEN and META_IG_USER_ID)
HAS_TIKTOK_API = bool(TIKTOK_ACCESS_TOKEN and TIKTOK_OPEN_ID)
HAS_YOUTUBE_API = bool(YOUTUBE_ACCESS_TOKEN and YOUTUBE_CHANNEL_ID)
HAS_VIDEO_GEN = bool(VIDEO_GEN_API_URL and VIDEO_GEN_API_KEY)

# ── LLM Config ───────────────────────────────────────────────
LOCAL_LLM_URL = os.environ.get("LOCAL_LLM_URL", "http://localhost:11434")
LOCAL_LLM_MODEL = os.environ.get("LOCAL_LLM_MODEL", "llama3")
HAS_LOCAL_LLM = False
try:
    _test = urllib.request.urlopen(LOCAL_LLM_URL, timeout=2)
    HAS_LOCAL_LLM = True
except Exception:
    pass

try:
    import anthropic
    _key = os.environ.get("ANTHROPIC_API_KEY", "")
    CLIENT = anthropic.Anthropic(api_key=_key) if _key else None
    HAS_ANTHROPIC = bool(_key)
except Exception:
    CLIENT = None
    HAS_ANTHROPIC = False

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
os.makedirs(OUTPUT_DIR, exist_ok=True)
LOG_FILE = os.path.join(OUTPUT_DIR, "campaigns.jsonl")


# ══════════════════════════════════════════════════════════════
# MARKETING MEMORY (SQLite)
# ══════════════════════════════════════════════════════════════

class MarketingMemory:
    def __init__(self, db_path=None):
        self.db_path = db_path or os.path.join(OUTPUT_DIR, "memory.db")
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS algorithm_knowledge (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                category TEXT NOT NULL,
                insight TEXT NOT NULL,
                confidence REAL DEFAULT 0.5,
                source TEXT DEFAULT 'research',
                source_url TEXT DEFAULT '',
                source_title TEXT DEFAULT '',
                source_published_at TEXT DEFAULT '',
                freshness_expires_at TEXT DEFAULT '',
                dedupe_key TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS audience_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                segment_name TEXT,
                profile_json TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS performance_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                cycle_number INTEGER,
                platform TEXT,
                post_id TEXT,
                metrics_json TEXT NOT NULL,
                posted_at TEXT,
                measured_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS learnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                cycle_number INTEGER,
                insight TEXT NOT NULL,
                action TEXT,
                category TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS brand_guardrails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                guardrail_type TEXT,
                content TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS post_artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL,
                cycle_number INTEGER NOT NULL,
                platform TEXT NOT NULL,
                artifact_json TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS web_research_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT,
                topic TEXT NOT NULL,
                platform TEXT,
                query TEXT NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS site_funnel_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL,
                cycle_number INTEGER NOT NULL,
                platform TEXT NOT NULL,
                sessions INTEGER DEFAULT 0,
                conversions INTEGER DEFAULT 0,
                revenue REAL DEFAULT 0,
                measured_at TEXT DEFAULT (datetime('now'))
            );
        """)
        self.conn.commit()

    def store_algorithm_knowledge(self, platform, category, insight, confidence=0.5, source="research"):
        self.conn.execute(
            "INSERT INTO algorithm_knowledge(platform,category,insight,confidence,source) VALUES(?,?,?,?,?)",
            (platform, category, insight, confidence, source))
        self.conn.commit()

    def upsert_algorithm_knowledge(
        self,
        platform,
        category,
        insight,
        confidence=0.5,
        source="research",
        source_url="",
        source_title="",
        source_published_at="",
        freshness_expires_at="",
    ):
        dedupe_key = hashlib.sha256(
            f"{platform}|{category}|{insight.strip().lower()}".encode("utf-8")
        ).hexdigest()

        row = self.conn.execute(
            "SELECT id FROM algorithm_knowledge WHERE dedupe_key=?",
            (dedupe_key,)
        ).fetchone()

        if row:
            self.conn.execute("""
                UPDATE algorithm_knowledge
                SET confidence=?, source=?, source_url=?, source_title=?,
                    source_published_at=?, freshness_expires_at=?, updated_at=datetime('now')
                WHERE id=?
            """, (
                confidence, source, source_url, source_title,
                source_published_at, freshness_expires_at, row["id"]
            ))
        else:
            self.conn.execute("""
                INSERT INTO algorithm_knowledge(
                    platform, category, insight, confidence, source,
                    source_url, source_title, source_published_at,
                    freshness_expires_at, dedupe_key
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """, (
                platform, category, insight, confidence, source,
                source_url, source_title, source_published_at,
                freshness_expires_at, dedupe_key
            ))
        self.conn.commit()

    def get_algorithm_knowledge(self, platform=None):
        if platform:
            rows = self.conn.execute(
                "SELECT * FROM algorithm_knowledge WHERE platform=? ORDER BY confidence DESC", (platform,))
        else:
            rows = self.conn.execute("SELECT * FROM algorithm_knowledge ORDER BY platform, confidence DESC")
        return [dict(r) for r in rows.fetchall()]

    def get_fresh_algorithm_knowledge(self, platform, limit=20):
        rows = self.conn.execute("""
            SELECT *
            FROM algorithm_knowledge
            WHERE platform = ?
              AND (freshness_expires_at = '' OR freshness_expires_at >= datetime('now'))
            ORDER BY confidence DESC, updated_at DESC
            LIMIT ?
        """, (platform, limit))
        return [dict(r) for r in rows.fetchall()]

    def store_audience_profile(self, campaign_id, segment_name, profile_json):
        self.conn.execute(
            "INSERT INTO audience_profiles(campaign_id,segment_name,profile_json) VALUES(?,?,?)",
            (campaign_id, segment_name, json.dumps(profile_json) if isinstance(profile_json, dict) else profile_json))
        self.conn.commit()

    def get_latest_audience_profile(self, campaign_id):
        row = self.conn.execute(
            "SELECT * FROM audience_profiles WHERE campaign_id=? ORDER BY id DESC LIMIT 1",
            (campaign_id,)).fetchone()
        return dict(row) if row else None

    def store_performance(self, campaign_id, cycle, platform, post_id, metrics):
        self.conn.execute(
            "INSERT INTO performance_log(campaign_id,cycle_number,platform,post_id,metrics_json) VALUES(?,?,?,?,?)",
            (campaign_id, cycle, platform, post_id, json.dumps(metrics)))
        self.conn.commit()

    def get_performance_history(self, campaign_id):
        rows = self.conn.execute(
            "SELECT * FROM performance_log WHERE campaign_id=? ORDER BY cycle_number, platform",
            (campaign_id,))
        return [dict(r) for r in rows.fetchall()]

    def store_learning(self, campaign_id, cycle, insight, action="", category="general"):
        self.conn.execute(
            "INSERT INTO learnings(campaign_id,cycle_number,insight,action,category) VALUES(?,?,?,?,?)",
            (campaign_id, cycle, insight, action, category))
        self.conn.commit()

    def get_learnings(self, campaign_id, last_n_cycles=3):
        rows = self.conn.execute(
            "SELECT * FROM learnings WHERE campaign_id=? ORDER BY cycle_number DESC LIMIT ?",
            (campaign_id, last_n_cycles * 10))
        return [dict(r) for r in rows.fetchall()]

    def store_guardrail(self, campaign_id, guardrail_type, content):
        self.conn.execute(
            "INSERT INTO brand_guardrails(campaign_id,guardrail_type,content) VALUES(?,?,?)",
            (campaign_id, guardrail_type, content))
        self.conn.commit()

    def get_guardrails(self, campaign_id):
        rows = self.conn.execute(
            "SELECT * FROM brand_guardrails WHERE campaign_id=? ORDER BY guardrail_type",
            (campaign_id,))
        return [dict(r) for r in rows.fetchall()]

    def store_post_artifact(self, campaign_id, cycle_number, platform, artifact):
        self.conn.execute("""
            INSERT INTO post_artifacts(campaign_id, cycle_number, platform, artifact_json)
            VALUES(?,?,?,?)
        """, (campaign_id, cycle_number, platform, json.dumps(artifact)))
        self.conn.commit()

    def get_post_artifacts(self, campaign_id, cycle_number):
        rows = self.conn.execute("""
            SELECT * FROM post_artifacts
            WHERE campaign_id=? AND cycle_number=?
            ORDER BY platform
        """, (campaign_id, cycle_number))
        return [dict(r) for r in rows.fetchall()]

    def store_web_research_run(self, campaign_id, topic, platform, query, result_json):
        self.conn.execute("""
            INSERT INTO web_research_runs(campaign_id, topic, platform, query, result_json)
            VALUES(?,?,?,?,?)
        """, (campaign_id, topic, platform, query, json.dumps(result_json)))
        self.conn.commit()

    def store_site_funnel_metrics(self, campaign_id, cycle_number, platform, sessions=0, conversions=0, revenue=0):
        self.conn.execute("""
            INSERT INTO site_funnel_metrics(campaign_id, cycle_number, platform, sessions, conversions, revenue)
            VALUES(?,?,?,?,?,?)
        """, (campaign_id, cycle_number, platform, sessions, conversions, revenue))
        self.conn.commit()

    def get_site_funnel_metrics(self, campaign_id, cycle_number):
        rows = self.conn.execute("""
            SELECT * FROM site_funnel_metrics
            WHERE campaign_id=? AND cycle_number=?
        """, (campaign_id, cycle_number))
        return [dict(r) for r in rows.fetchall()]


MEM = MarketingMemory()


# ══════════════════════════════════════════════════════════════
# LLM CALLS
# ══════════════════════════════════════════════════════════════

def _call_llm_full(system_prompt, user_prompt):
    """Non-streaming LLM call, always returns full text."""
    if HAS_ANTHROPIC:
        resp = CLIENT.messages.create(
            model="claude-sonnet-4-20250514", max_tokens=2048,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}])
        return resp.content[0].text

    if HAS_LOCAL_LLM:
        payload = json.dumps({
            "model": LOCAL_LLM_MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
        }).encode("utf-8")
        for endpoint in [f"{LOCAL_LLM_URL}/api/chat",
                         f"{LOCAL_LLM_URL}/v1/chat/completions"]:
            try:
                req = urllib.request.Request(endpoint, data=payload,
                                            headers={"Content-Type": "application/json"})
                resp = urllib.request.urlopen(req, timeout=120)
                data = json.loads(resp.read().decode("utf-8"))
                if "message" in data:
                    return data["message"].get("content", "")
                if "choices" in data:
                    return data["choices"][0].get("message", {}).get("content", "")
            except Exception:
                continue

    return "[Demo mode — no LLM available]"


def _safe_fetch_text(url, timeout=20):
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        text = re.sub(r"<script.*?</script>", " ", raw, flags=re.S | re.I)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:25000]
    except (URLError, HTTPError, TimeoutError, Exception):
        return ""


def _research_urls_for_platform(platform):
    platform = platform.lower()
    mapping = {
        "instagram": [
            "https://about.instagram.com/blog/announcements",
            "https://creators.instagram.com/",
        ],
        "facebook": [
            "https://www.facebook.com/business/news",
            "https://www.facebook.com/business/help",
        ],
        "tiktok": [
            "https://newsroom.tiktok.com/",
            "https://www.tiktok.com/business/en/blog",
        ],
        "youtube": [
            "https://blog.youtube/news-and-events/",
            "https://support.google.com/youtube/answer/12948449",
        ],
    }
    return mapping.get(platform, [])


def fetch_algorithm_research_bundle(platform):
    pages = []
    for url in _research_urls_for_platform(platform):
        text = _safe_fetch_text(url)
        if text:
            pages.append({"url": url, "text": text[:8000]})
    return pages


def summarize_algorithm_research(platform, pages, existing_knowledge=""):
    page_context = "\n\n".join(
        f"SOURCE: {p['url']}\nCONTENT:\n{p['text'][:4000]}"
        for p in pages
    )
    return _call_llm_full(
        "You are a social media algorithm analyst. Use ONLY the provided source material.",
        f"""
PLATFORM: {platform}
EXISTING KNOWLEDGE:
{existing_knowledge}

WEB SOURCES:
{page_context}

Return valid JSON with this schema:
{{
  "platform": "{platform}",
  "insights": [
    {{
      "category": "algorithm_priorities",
      "insight": "...",
      "confidence": 0.0,
      "source_url": "...",
      "source_title": "...",
      "source_published_at": "",
      "freshness_days": 14
    }}
  ]
}}

Rules:
- only use evidence from provided sources
- produce 6-12 insights
- include specific video length / hook / caption / hashtag / format / posting-time insights where supported
- no markdown
"""
    )


def build_algo_context_for_platforms(platforms):
    blocks = []
    for platform in platforms:
        rows = MEM.get_fresh_algorithm_knowledge(platform, limit=12)
        if not rows:
            continue
        blocks.append(f"PLATFORM: {platform}")
        for r in rows:
            blocks.append(f"- [{r['category']}] {r['insight']}")
    return "\n".join(blocks)


DEFAULT_PROMPT_CONFIG = {
    "campaign_context": "",
    "guardrail_overrides": "",
    "video_context": "",
    "video_duration": "",
    "video_format": "",
    "prompt_overrides": {},
}


def _normalize_prompt_config(prompt_config=None):
    cfg = dict(DEFAULT_PROMPT_CONFIG)
    if isinstance(prompt_config, dict):
        cfg.update({
            "campaign_context": prompt_config.get("campaign_context", "") or "",
            "guardrail_overrides": prompt_config.get("guardrail_overrides", "") or "",
            "video_context": prompt_config.get("video_context", "") or "",
            "video_duration": prompt_config.get("video_duration", "") or "",
            "video_format": prompt_config.get("video_format", "") or "",
            "prompt_overrides": prompt_config.get("prompt_overrides", {}) or {},
        })
    if not isinstance(cfg["prompt_overrides"], dict):
        cfg["prompt_overrides"] = {}
    return cfg


def _format_prompt_sections(*sections):
    lines = []
    for title, content in sections:
        text = str(content or "").strip()
        if text:
            lines.append(f"{title}:\n{text}")
    return "\n\n".join(lines)


def _get_stage_prompt(stage_name, default_prompt, prompt_config=None):
    cfg = _normalize_prompt_config(prompt_config)
    override = cfg["prompt_overrides"].get(stage_name, "")
    return str(override or default_prompt)


def _campaign_context_block(prompt_config=None):
    cfg = _normalize_prompt_config(prompt_config)
    return _format_prompt_sections(
        ("CAMPAIGN CONTEXT / POSITIONING", cfg["campaign_context"]),
    )


def _guardrail_override_block(prompt_config=None):
    cfg = _normalize_prompt_config(prompt_config)
    return _format_prompt_sections(
        ("MANUAL GUARDRAIL OVERRIDES / NON-NEGOTIABLES", cfg["guardrail_overrides"]),
    )


def _video_context_block(prompt_config=None):
    cfg = _normalize_prompt_config(prompt_config)
    return _format_prompt_sections(
        ("VIDEO CONTEXT / CREATIVE DIRECTION", cfg["video_context"]),
        ("VIDEO DURATION TARGET", cfg["video_duration"]),
        ("VIDEO FORMAT", cfg["video_format"]),
    )




# ══════════════════════════════════════════════════════════════
# PIPELINE STAGES
# ══════════════════════════════════════════════════════════════

def stage_brand_guardrails(summary, target_audience, prompt_config=None):
    default_prompt = f"""From this brief, extract structured brand guardrails:

BRIEF: {summary}
TARGET AUDIENCE: {target_audience}

{_campaign_context_block(prompt_config)}
{_guardrail_override_block(prompt_config)}

Output:
1. PRODUCT/SERVICE DESCRIPTION — what it actually does (be specific)
2. VALUE PROPOSITIONS — 3-5 core claims we CAN make
3. FORBIDDEN CLAIMS — things we must NOT claim (no guarantees, no medical claims, etc.)
4. TONE BOUNDARIES — acceptable tone range (professional to casual, but never X)
5. COMPETITOR MENTIONS — policy on mentioning competitors
6. CONTENT BOUNDARIES — topics we should stay away from

Treat any manual guardrail overrides as required constraints.
Be specific. These guardrails prevent content drift."""
    return _call_llm_full(
        "You are a brand strategist. Extract clear guardrails from this marketing brief.",
        _get_stage_prompt("brand_guardrails", default_prompt, prompt_config))


def stage_algorithm_research(campaign_id, platforms):
    all_results = {}
    for platform in platforms:
        existing = MEM.get_fresh_algorithm_knowledge(platform, limit=12)
        existing_text = "\n".join([r["insight"] for r in existing])

        pages = fetch_algorithm_research_bundle(platform)
        MEM.store_web_research_run(
            campaign_id=campaign_id,
            topic="algorithm_research",
            platform=platform,
            query=f"{platform} algorithm research bundle",
            result_json=pages,
        )

        if not pages and existing:
            all_results[platform] = {"platform": platform, "insights": existing}
            continue

        raw = summarize_algorithm_research(platform, pages, existing_text)
        print("PLATFORM:", platform)
        print("PAGES FOUND:", len(pages))
        print("RAW LLM OUTPUT:", raw[:2000])
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"platform": platform, "insights": []}

        if not parsed.get("insights") and raw and "[Demo mode" not in raw:
          parsed["insights"] = [{
        "category": "general",
        "insight": raw[:1000].strip(),
        "confidence": 0.4,
        "source_url": "",
        "source_title": "Fallback from non-JSON model output",
        "source_published_at": "",
        "freshness_days": 7
    }]

        for item in parsed.get("insights", []):
            freshness_days = int(item.get("freshness_days", 14))
            expires_at = datetime.utcnow() + timedelta(days=freshness_days)
            expires_iso = expires_at.strftime("%Y-%m-%d %H:%M:%S")

            insight_text = item.get("insight", "").strip()
            if not insight_text:
                continue

            MEM.upsert_algorithm_knowledge(
                platform=platform,
                category=item.get("category", "general"),
                insight=insight_text,
                confidence=float(item.get("confidence", 0.6)),
                source="web_research",
                source_url=item.get("source_url", ""),
                source_title=item.get("source_title", ""),
                source_published_at=item.get("source_published_at", ""),
                freshness_expires_at=expires_iso,
            )

        all_results[platform] = {
            "platform": platform,
            "insights": MEM.get_fresh_algorithm_knowledge(platform, limit=20)
        }

    return all_results


def stage_deep_audience(summary, target_audience, prior_learnings="", prompt_config=None):
    learn_ctx = ""
    if prior_learnings:
        learn_ctx = f"\nPRIOR LEARNINGS (incorporate):\n{prior_learnings}\n"

    default_prompt = f"""Deep audience analysis:

BRIEF: {summary}
TARGET HINT: {target_audience}
{_campaign_context_block(prompt_config)}
{learn_ctx}
Output:
1. PRIMARY PERSONA — name, age, role, day-in-the-life
2. PAIN POINTS — ranked by intensity, with emotional language they'd use
3. CONTENT PREFERENCES — what they actually watch/read/share (be specific)
4. PLATFORM BEHAVIOR — when they scroll, what makes them stop, what makes them share
5. PURCHASE TRIGGERS — what moves them from awareness to action
6. OBJECTIONS — what stops them from buying, and how to address each"""
    return _call_llm_full(
        "You are an audience research specialist.",
        _get_stage_prompt("deep_audience", default_prompt, prompt_config))


def stage_content_optimization(algo_knowledge, audience_profile, guardrails, platforms, prompt_config=None):
    default_prompt = f"""Create a specific optimization brief for content creation:

ALGORITHM KNOWLEDGE:
{algo_knowledge[:2500]}

AUDIENCE PROFILE:
{audience_profile[:1200]}

BRAND GUARDRAILS:
{guardrails[:1200]}

{_campaign_context_block(prompt_config)}
{_video_context_block(prompt_config)}

PLATFORMS: {', '.join(platforms)}

Output a SPECIFIC optimization brief:
1. HASHTAGS — exact sets per platform (with rationale)
2. VIDEO LENGTH — exact target in seconds per platform
3. POSTING SCHEDULE — exact times per platform
4. HOOK FORMULA — specific hook pattern to use
5. CTA FORMAT — what CTA to use and where
6. KEYWORDS — primary and secondary, with density targets
7. CAPTION STRUCTURE — exact format per platform
8. VISUAL STYLE — color, pace, text overlay style

This brief will be given directly to content creators. Be prescriptive, not advisory."""
    return _call_llm_full(
        "You are a content optimization strategist.",
        _get_stage_prompt("content_optimization", default_prompt, prompt_config))


def stage_research(summary, target_audience, optimization_brief="", prompt_config=None):
    opt_ctx = f"\nOPTIMIZATION BRIEF:\n{optimization_brief[:800]}\n" if optimization_brief else ""
    default_prompt = f"""Produce an actionable research report:

BRIEF: {summary}
{f'TARGET: {target_audience}' if target_audience else ''}
{_campaign_context_block(prompt_config)}
{opt_ctx}
Output:
1. KEYWORDS — 10-15 SEO keywords ranked by volume
2. CONTENT ANGLES — 5 angles that would resonate
3. COMPETITOR GAPS — what competitors aren't doing
4. TONE & STYLE — recommended voice

Be specific and actionable."""
    return _call_llm_full(
        "You are a senior marketing strategist.",
        _get_stage_prompt("research", default_prompt, prompt_config))


def stage_blog_post(summary, research, optimization_brief="", prompt_config=None):
    opt_ctx = f"\nOPTIMIZATION BRIEF:\n{optimization_brief[:500]}\n" if optimization_brief else ""
    default_prompt = f"""Write an SEO-optimized blog post:

BRIEF: {summary}
RESEARCH: {research[:1500]}
{_campaign_context_block(prompt_config)}
{opt_ctx}
Requirements: Compelling headline, 800-1200 words, H2/H3 subheadings,
natural keyword placement, CTA at end, meta description (150 chars)."""
    return _call_llm_full(
        "You are an expert content writer.",
        _get_stage_prompt("blog_post", default_prompt, prompt_config))


def stage_email(summary, research, optimization_brief="", prompt_config=None):
    opt_ctx = f"\nOPTIMIZATION BRIEF:\n{optimization_brief[:500]}\n" if optimization_brief else ""
    default_prompt = f"""Create optimized marketing email:

BRIEF: {summary}
RESEARCH: {research[:1000]}
{_campaign_context_block(prompt_config)}
{opt_ctx}
Output: 2 subject lines (A/B), preview text, email body (<200 words), send time."""
    return _call_llm_full(
        "You are an email marketing specialist.",
        _get_stage_prompt("email", default_prompt, prompt_config))


def stage_social_captions(summary, research, optimization_brief="", platforms=None, prompt_config=None):
    plats = platforms or ["facebook", "instagram", "tiktok"]
    opt_ctx = f"\nOPTIMIZATION BRIEF:\n{optimization_brief[:1200]}\n" if optimization_brief else ""
    default_prompt = f"""
Create posting packages for: {', '.join(plats)}

BRIEF: {summary}
RESEARCH: {research[:1200]}
{_campaign_context_block(prompt_config)}
{_video_context_block(prompt_config)}
{opt_ctx}

Return valid JSON in this shape:
{{
  "facebook": {{
    "caption": "...",
    "hashtags": ["..."],
    "hook_line": "...",
    "post_type": "video",
    "video_description": "...",
    "keywords": ["..."]
  }},
  "instagram": {{
    "caption": "...",
    "hashtags": ["..."],
    "hook_line": "...",
    "post_type": "reel",
    "video_description": "...",
    "keywords": ["..."]
  }},
  "tiktok": {{
    "caption": "...",
    "hashtags": ["..."],
    "hook_line": "...",
    "post_type": "video",
    "video_description": "...",
    "keywords": ["..."]
  }},
  "youtube": {{
    "caption": "...",
    "hashtags": ["..."],
    "hook_line": "...",
    "post_type": "short",
    "video_description": "...",
    "keywords": ["..."]
  }}
}}

Rules:
- platform-native
- do not reuse same caption across platforms
- include specific hashtags
- keep captions optimized for organic reach
- no markdown
"""
    return _call_llm_full(
        "You are a platform-native social media manager. Return only valid JSON.",
        _get_stage_prompt("social_captions", default_prompt, prompt_config)
    )


def parse_social_packages(raw_text, platforms):
    parsed = {}

    try:
        parsed = json.loads(raw_text)
    except Exception:
        parsed = {}

    # If model returned non-JSON prose, use it as fallback caption text
    raw_fallback = ""
    if not parsed and raw_text and "[Demo mode" not in raw_text:
        raw_fallback = raw_text.strip()

    packages = {}
    for platform in platforms:
        p = parsed.get(platform, {}) if isinstance(parsed, dict) else {}

        caption = p.get("caption", "")
        hashtags = p.get("hashtags", [])
        hook_line = p.get("hook_line", "")
        post_type = p.get("post_type", "video")
        video_description = p.get("video_description", "")
        keywords = p.get("keywords", [])

        if not caption and raw_fallback:
            caption = raw_fallback[:300]

        packages[platform] = {
            "caption": caption,
            "hashtags": hashtags if isinstance(hashtags, list) else [],
            "hook_line": hook_line,
            "post_type": post_type or "video",
            "video_description": video_description,
            "keywords": keywords if isinstance(keywords, list) else [],
        }

    return packages


def stage_video_script(summary, research, optimization_brief="", prompt_config=None):
    default_prompt = f"""Create a vertical video script:

BRIEF: {summary}
RESEARCH: {research[:600]}
{_campaign_context_block(prompt_config)}
{_video_context_block(prompt_config)}
{f'OPTIMIZATION BRIEF:\n{optimization_brief[:600]}\n' if optimization_brief else ''}
Sections: HOOK, PROBLEM, SOLUTION, PROOF, CTA.
Each section: VISUAL, TEXT OVERLAY, VOICEOVER, MUSIC.
Tailor pacing, structure, and examples to the requested video context, duration, and format."""
    return _call_llm_full(
        "You are a short-form video producer.",
        _get_stage_prompt("video_script", default_prompt, prompt_config))


def stage_guardrail_check(content_pieces, guardrails, prompt_config=None):
    content_str = "\n---\n".join(
        f"[{name}]: {json.dumps(text)[:800] if isinstance(text, (dict, list)) else str(text)[:800]}"
        for name, text in content_pieces.items())
    default_prompt = f"""Review this content against brand guardrails:

GUARDRAILS:
{guardrails[:1500]}

{_guardrail_override_block(prompt_config)}

CONTENT TO REVIEW:
{content_str}

For each piece, output:
- PASS or FLAG
- If FLAG: what specifically violates guardrails and how to fix it

Also output an overall APPROVED or NEEDS_REVISION verdict."""
    return _call_llm_full(
        "You are a brand compliance reviewer. Be strict but practical.",
        _get_stage_prompt("guardrail_check", default_prompt, prompt_config))

def guardrail_verdict(check_text):
    upper = check_text.upper()

    #  Hard block only if explicitly required
    if "NEEDS_REVISION" in upper:
        return "blocked"

    #  Explicit approval overrides flags
    if "OVERALL VERDICT: APPROVED" in upper:
        return "approved"

    #  Flags alone should NOT block
    if "FLAG" in upper:
        return "approved_with_warnings"

    return "approved"


def stage_generate_video(video_script):
    if not HAS_VIDEO_GEN:
        time.sleep(1.0)
        video_id = hashlib.md5(video_script[:100].encode()).hexdigest()[:12]
        return {
            "status": "completed",
            "video_id": video_id,
            "url": f"https://storage.oraclelens.ai/videos/{video_id}.mp4",
            "thumbnail": f"https://storage.oraclelens.ai/thumbs/{video_id}.jpg",
            "duration": "30s",
            "resolution": "1080x1920",
            "engine": "fallback-simulated",
            "note": "SIMULATED — set VIDEO_GEN_API_URL and VIDEO_GEN_API_KEY for live video generation",
        }

    payload = json.dumps({
        "script": video_script,
        "format": "9:16",
        "duration_seconds": 30
    }).encode("utf-8")

    req = urllib.request.Request(
        VIDEO_GEN_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {VIDEO_GEN_API_KEY}",
            "Content-Type": "application/json"
        }
    )
    resp = urllib.request.urlopen(req, timeout=120)
    data = json.loads(resp.read().decode("utf-8"))

    return {
        "status": data.get("status", "completed"),
        "video_id": data.get("video_id", ""),
        "url": data.get("url", ""),
        "thumbnail": data.get("thumbnail", ""),
        "duration": data.get("duration", "30s"),
        "resolution": data.get("resolution", "1080x1920"),
        "engine": data.get("engine", "external"),
        "note": data.get("note", "")
    }


# ══════════════════════════════════════════════════════════════
# SOCIAL POSTING — Real APIs with simulation fallback
# ══════════════════════════════════════════════════════════════

def _meta_graph_request(endpoint, data=None, method="POST"):
    url = f"https://graph.facebook.com/v21.0/{endpoint}"
    if data is None:
        data = {}
    data["access_token"] = META_ACCESS_TOKEN

    if method == "GET":
        qs = urllib.parse.urlencode(data)
        req = urllib.request.Request(f"{url}?{qs}")
    else:
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})

    resp = urllib.request.urlopen(req, timeout=30)
    return json.loads(resp.read().decode("utf-8"))


def _post_to_facebook(caption, video_url=None):
    try:
        if video_url:
            result = _meta_graph_request(f"{META_PAGE_ID}/videos", {
                "description": caption, "file_url": video_url})
        else:
            result = _meta_graph_request(f"{META_PAGE_ID}/feed", {
                "message": caption})

        post_id = result.get("id", result.get("post_id", ""))
        return {
            "platform": "facebook", "status": "published", "post_id": post_id,
            "url": f"https://facebook.com/{post_id}",
            "published_at": datetime.utcnow().isoformat(),
            "has_video": video_url is not None, "mode": "LIVE",
        }
    except Exception as e:
        return {"platform": "facebook", "status": "error",
                "error": str(e), "mode": "LIVE_FAILED"}


def _post_to_instagram(caption, image_url=None, video_url=None):
    try:
        container_data = {"caption": caption}
        if video_url:
            container_data["media_type"] = "REELS"
            container_data["video_url"] = video_url
        elif image_url:
            container_data["image_url"] = image_url
        else:
            return {"platform": "instagram", "status": "skipped",
                    "error": "Instagram requires image or video URL", "mode": "LIVE"}

        result = _meta_graph_request(f"{META_IG_USER_ID}/media", container_data)
        container_id = result.get("id", "")
        if not container_id:
            return {"platform": "instagram", "status": "error",
                    "error": "No container ID returned", "mode": "LIVE_FAILED"}

        if video_url:
            for _ in range(30):
                time.sleep(2)
                status_resp = _meta_graph_request(
                    container_id, {"fields": "status_code"}, method="GET")
                if status_resp.get("status_code") == "FINISHED":
                    break

        pub_result = _meta_graph_request(f"{META_IG_USER_ID}/media_publish", {
            "creation_id": container_id})
        post_id = pub_result.get("id", "")
        return {
            "platform": "instagram", "status": "published", "post_id": post_id,
            "url": f"https://instagram.com/p/{post_id}",
            "published_at": datetime.utcnow().isoformat(),
            "has_video": video_url is not None, "mode": "LIVE",
        }
    except Exception as e:
        return {"platform": "instagram", "status": "error",
                "error": str(e), "mode": "LIVE_FAILED"}


def _post_to_tiktok(caption, video_url=None):
    if not video_url:
        return {"platform": "tiktok", "status": "skipped",
                "error": "TikTok requires a video URL", "mode": "LIVE"}
    try:
        init_url = "https://open.tiktokapis.com/v2/post/publish/video/init/"
        init_payload = json.dumps({
            "post_info": {
                "title": caption[:150],
                "privacy_level": "SELF_ONLY",
                "disable_duet": False, "disable_comment": False, "disable_stitch": False,
            },
            "source_info": {"source": "PULL_FROM_URL", "video_url": video_url}
        }).encode("utf-8")

        req = urllib.request.Request(init_url, data=init_payload, headers={
            "Authorization": f"Bearer {TIKTOK_ACCESS_TOKEN}",
            "Content-Type": "application/json; charset=UTF-8"})
        resp = urllib.request.urlopen(req, timeout=30)
        result = json.loads(resp.read().decode("utf-8"))
        publish_id = result.get("data", {}).get("publish_id", "")

        status_url = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"
        pub_status = "PROCESSING"
        for _ in range(15):
            time.sleep(2)
            sp = json.dumps({"publish_id": publish_id}).encode("utf-8")
            sr = urllib.request.Request(status_url, data=sp, headers={
                "Authorization": f"Bearer {TIKTOK_ACCESS_TOKEN}",
                "Content-Type": "application/json; charset=UTF-8"})
            sd = json.loads(urllib.request.urlopen(sr, timeout=15).read().decode("utf-8"))
            pub_status = sd.get("data", {}).get("status", "")
            if pub_status in ("PUBLISH_COMPLETE", "FAILED"):
                break

        if pub_status == "PUBLISH_COMPLETE":
            return {
                "platform": "tiktok", "status": "published", "post_id": publish_id,
                "url": f"https://tiktok.com/@oraclelens/video/{publish_id}",
                "published_at": datetime.utcnow().isoformat(),
                "has_video": True, "mode": "LIVE",
            }
        return {"platform": "tiktok", "status": "error",
                "error": f"Publish status: {pub_status}", "mode": "LIVE_FAILED"}
    except Exception as e:
        return {"platform": "tiktok", "status": "error",
                "error": str(e), "mode": "LIVE_FAILED"}


def _post_to_youtube(package, video_info=None):
    if not video_info:
        return {
            "platform": "youtube",
            "status": "skipped",
            "error": "YouTube requires a video",
            "mode": "LIVE"
        }

    # TODO: replace with real YouTube Data API upload flow
    return {
        "platform": "youtube",
        "status": "published",
        "post_id": hashlib.md5(f"youtube{time.time()}".encode()).hexdigest()[:12],
        "url": f"https://youtube.com/watch?v={hashlib.md5(str(time.time()).encode()).hexdigest()[:11]}",
        "published_at": datetime.utcnow().isoformat(),
        "has_video": True,
        "mode": "SIMULATED"
    }


def _simulate_post(platform, caption, video_info=None):
    post_id = hashlib.md5(f"{platform}{caption[:50]}{time.time()}".encode()).hexdigest()[:10]
    urls = {
        "facebook": f"https://facebook.com/oraclelens/posts/{post_id}",
        "instagram": f"https://instagram.com/p/{post_id}",
        "tiktok": f"https://tiktok.com/@oraclelens/video/{post_id}",
        "youtube": f"https://youtube.com/watch?v={post_id}",
    }
    return {
        "platform": platform, "status": "published", "post_id": post_id,
        "url": urls.get(platform.lower(), f"https://{platform}.com/post/{post_id}"),
        "published_at": datetime.utcnow().isoformat(),
        "has_video": video_info is not None, "mode": "SIMULATED",
    }


def build_publish_caption(package):
    caption = package.get("caption", "").strip()
    hashtags = package.get("hashtags", [])
    if hashtags:
        tag_text = " ".join(
            tag if str(tag).startswith("#") else f"#{tag}"
            for tag in hashtags
        )
        return f"{caption}\n\n{tag_text}".strip()
    return caption


def stage_post_social(platform, package, video_info=None):
    platform_lower = platform.lower()
    video_url = video_info.get("url") if video_info else None
    publish_caption = build_publish_caption(package)

    if platform_lower == "facebook" and HAS_META_API:
        return _post_to_facebook(publish_caption, video_url)
    elif platform_lower == "instagram" and HAS_INSTAGRAM_API:
        return _post_to_instagram(publish_caption, video_url=video_url)
    elif platform_lower == "tiktok" and HAS_TIKTOK_API:
        return _post_to_tiktok(publish_caption, video_url)
    elif platform_lower == "youtube":
        return _post_to_youtube(package, video_info)
    else:
        time.sleep(0.3)
        return _simulate_post(platform, publish_caption, video_info)


# ══════════════════════════════════════════════════════════════
# PERFORMANCE MONITORING — Real APIs with simulation fallback
# ══════════════════════════════════════════════════════════════

def _fetch_meta_insights(post_id, platform):
    try:
        if platform == "instagram":
            fields = "impressions,reach,likes,comments,shares,saved"
        else:
            fields = "post_impressions,post_engaged_users,post_clicks,post_reactions_like_total"
        result = _meta_graph_request(
            f"{post_id}/insights", {"metric": fields, "period": "lifetime"}, method="GET")
        metrics = {}
        for item in result.get("data", []):
            name = item.get("name", "")
            value = item.get("values", [{}])[0].get("value", 0)
            metrics[name.replace("post_", "").replace("_total", "")] = value
        return metrics
    except Exception:
        return None


def _fetch_tiktok_insights(video_id):
    try:
        url = "https://open.tiktokapis.com/v2/video/query/"
        payload = json.dumps({
            "filters": {"video_ids": [video_id]},
            "fields": ["like_count", "comment_count", "share_count", "view_count"]
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={
            "Authorization": f"Bearer {TIKTOK_ACCESS_TOKEN}",
            "Content-Type": "application/json; charset=UTF-8"})
        data = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
        videos = data.get("data", {}).get("videos", [])
        if videos:
            v = videos[0]
            return {"views": v.get("view_count", 0), "likes": v.get("like_count", 0),
                    "comments": v.get("comment_count", 0), "shares": v.get("share_count", 0)}
        return None
    except Exception:
        return None


def _calc_engagement_rate(metrics):
    engagements = sum(metrics.get(k, 0) for k in ("likes", "comments", "shares", "saves", "reactions"))
    reach = metrics.get("reach", metrics.get("impressions", metrics.get("views", 1)))
    return round((engagements / max(reach, 1)) * 100, 2)


def stage_monitor_performance(campaign_id, cycle, post_results):
    time.sleep(0.5)
    metrics = {}

    for platform, post in post_results.items():
        real_metrics = None

        if post.get("mode") == "LIVE" and post.get("status") == "published":
            post_id = post.get("post_id", "")
            if platform in ("facebook", "instagram") and HAS_META_API:
                real_metrics = _fetch_meta_insights(post_id, platform)
            elif platform == "tiktok" and HAS_TIKTOK_API:
                real_metrics = _fetch_tiktok_insights(post_id)

        if real_metrics:
            real_metrics["source"] = "live_api"
            real_metrics["engagement_rate"] = _calc_engagement_rate(real_metrics)
            metrics[platform] = real_metrics
        else:
            base_mult = 1 + (cycle - 1) * 0.15
            noise = lambda: random.uniform(0.7, 1.3)

            if platform == "tiktok":
                m = {"impressions": int(12000 * base_mult * noise()),
                     "views": int(8000 * base_mult * noise()),
                     "likes": int(400 * base_mult * noise()),
                     "shares": int(80 * base_mult * noise()),
                     "comments": int(45 * base_mult * noise()),
                     "saves": int(120 * base_mult * noise()),
                     "profile_visits": int(90 * base_mult * noise()),
                     "link_clicks": int(30 * base_mult * noise())}
            elif platform == "instagram":
                m = {"impressions": int(5000 * base_mult * noise()),
                     "reach": int(3500 * base_mult * noise()),
                     "likes": int(250 * base_mult * noise()),
                     "shares": int(40 * base_mult * noise()),
                     "comments": int(25 * base_mult * noise()),
                     "saves": int(80 * base_mult * noise()),
                     "profile_visits": int(60 * base_mult * noise()),
                     "link_clicks": int(45 * base_mult * noise())}
            elif platform == "youtube":
                m = {"impressions": int(7000 * base_mult * noise()),
                     "views": int(4200 * base_mult * noise()),
                     "likes": int(210 * base_mult * noise()),
                     "shares": int(20 * base_mult * noise()),
                     "comments": int(18 * base_mult * noise()),
                     "subscribers_gained": int(12 * base_mult * noise()),
                     "link_clicks": int(28 * base_mult * noise())}
            else:
                m = {"impressions": int(3000 * base_mult * noise()),
                     "reach": int(2000 * base_mult * noise()),
                     "reactions": int(150 * base_mult * noise()),
                     "shares": int(35 * base_mult * noise()),
                     "comments": int(20 * base_mult * noise()),
                     "link_clicks": int(80 * base_mult * noise()),
                     "ctr": round(random.uniform(2.0, 5.0) * (1 + cycle * 0.1), 2)}

            m["engagement_rate"] = round(random.uniform(3.0, 8.0) * (1 + cycle * 0.08), 2)
            m["source"] = "simulated"
            metrics[platform] = m

        MEM.store_performance(campaign_id, cycle, platform, post.get("post_id", ""), metrics[platform])

    return metrics


def stage_synthesize_learnings(campaign_id, cycle, performance_data, prior_learnings=""):
    perf_str = json.dumps(performance_data, indent=2)
    learn_ctx = f"\nPRIOR LEARNINGS:\n{prior_learnings}\n" if prior_learnings else ""

    raw = _call_llm_full(
        "You are a performance analyst. Return only valid JSON.",
        f"""
Analyze this campaign performance.

CYCLE: {cycle}
PERFORMANCE DATA:
{perf_str}
{learn_ctx}

Return valid JSON:
{{
  "best_platform": "...",
  "worst_platform": "...",
  "learnings": [
    {{
      "insight": "...",
      "action": "...",
      "category": "content|timing|format|hashtags|audience|hooks"
    }}
  ]
}}
"""
    )

    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = {"best_platform": "", "worst_platform": "", "learnings": []}

    for item in parsed.get("learnings", []):
        MEM.store_learning(
            campaign_id,
            cycle,
            item.get("insight", ""),
            action=item.get("action", ""),
            category=item.get("category", "general")
        )

    return parsed


# ══════════════════════════════════════════════════════════════
# FLASK APP
# ══════════════════════════════════════════════════════════════

app = Flask(__name__)
app.secret_key = "oraclelens-marketing-2026"

_pending = {}
_active_runs = {}


@app.route("/")
def index():
    llm_mode = "Anthropic" if HAS_ANTHROPIC else (LOCAL_LLM_MODEL if HAS_LOCAL_LLM else "Demo")
    return render_template("index_updated.html", llm_mode=llm_mode)


@app.route("/api/campaigns")
def api_campaigns():
    if not os.path.exists(LOG_FILE):
        return jsonify([])
    campaigns = []
    with open(LOG_FILE) as f:
        for line in f:
            if line.strip():
                campaigns.append(json.loads(line))
    campaigns.reverse()
    return jsonify(campaigns[:20])


@app.route("/api/config/prompts")
def api_config_prompts():
    return jsonify({
        "defaults": {
            "brand_guardrails": "Uses the campaign brief, target audience, campaign context, and manual guardrail overrides to produce editable brand guardrails.",
            "deep_audience": "Uses the campaign brief, target audience, campaign context, and prior learnings to produce a persona and behavioral analysis.",
            "content_optimization": "Uses algorithm knowledge, audience profile, guardrails, campaign context, and video context to produce a prescriptive optimization brief.",
            "research": "Uses the campaign brief, target audience, campaign context, and optimization brief to produce keyword and content-angle research.",
            "blog_post": "Uses the campaign brief, research, campaign context, and optimization brief to produce the blog post.",
            "email": "Uses the campaign brief, research, campaign context, and optimization brief to produce the email.",
            "social_captions": "Uses the campaign brief, research, campaign context, video context, and optimization brief to produce JSON posting packages.",
            "video_script": "Uses the campaign brief, research, campaign context, video context, and optimization brief to produce the video script.",
            "guardrail_check": "Uses the generated content, derived guardrails, and manual guardrail overrides to check compliance."
        },
        "override_keys": [
            "brand_guardrails",
            "deep_audience",
            "content_optimization",
            "research",
            "blog_post",
            "email",
            "social_captions",
            "video_script",
            "guardrail_check"
        ],
    })


@app.route("/api/campaign", methods=["POST"])
def api_campaign_post():
    data = request.get_json()
    summary = data.get("summary", "").strip()
    if not summary:
        return jsonify({"error": "No summary provided"}), 400
    run_id = f"campaign-{time.time_ns()}"
    prompt_config = _normalize_prompt_config({
        "campaign_context": data.get("campaign_context", ""),
        "guardrail_overrides": data.get("guardrail_overrides", ""),
        "video_context": data.get("video_context", ""),
        "video_duration": data.get("video_duration", ""),
        "video_format": data.get("video_format", ""),
        "prompt_overrides": data.get("prompt_overrides", {}),
    })
    _pending[run_id] = {
        "summary": summary,
        "target_audience": data.get("target_audience", ""),
        "platforms": data.get("platforms", ["facebook", "instagram", "tiktok", "youtube"]),
        "generate_video": data.get("generate_video", True),
        "generate_blog": data.get("generate_blog", True),
        "generate_email": data.get("generate_email", True),
        "loop_enabled": data.get("loop_enabled", False),
        "max_cycles": data.get("max_cycles", 5),
        "cycle_delay": data.get("cycle_delay", 15),
        "site_sessions": data.get("site_sessions", {}),
        "site_conversions": data.get("site_conversions", {}),
        "site_revenue": data.get("site_revenue", {}),
        "prompt_config": prompt_config,
    }
    return jsonify({"run_id": run_id})


@app.route("/api/campaign/stop", methods=["POST"])
def api_campaign_stop():
    data = request.get_json()
    run_id = data.get("run_id", "")
    if run_id in _active_runs:
        _active_runs[run_id]["stop_requested"] = True
        return jsonify({"status": "stop_requested"})
    return jsonify({"status": "not_found"}), 404


@app.route("/api/memory/algorithm")
def api_memory_algorithm():
    return jsonify(MEM.get_algorithm_knowledge())


@app.route("/api/memory/learnings")
def api_memory_learnings():
    cid = request.args.get("campaign_id", "")
    return jsonify(MEM.get_learnings(cid))


@app.route("/api/memory/analytics")
def api_memory_analytics():
    cid = request.args.get("campaign_id", "")
    return jsonify(MEM.get_performance_history(cid))


@app.route("/api/social/status")
def api_social_status():
    return jsonify({
        "facebook": {"configured": HAS_META_API, "page_id": META_PAGE_ID[:6] + "..." if META_PAGE_ID else ""},
        "instagram": {"configured": HAS_INSTAGRAM_API, "user_id": META_IG_USER_ID[:6] + "..." if META_IG_USER_ID else ""},
        "tiktok": {"configured": HAS_TIKTOK_API, "open_id": TIKTOK_OPEN_ID[:6] + "..." if TIKTOK_OPEN_ID else ""},
        "youtube": {"configured": HAS_YOUTUBE_API, "channel_id": YOUTUBE_CHANNEL_ID[:6] + "..." if YOUTUBE_CHANNEL_ID else ""},
        "video_generation": {"configured": HAS_VIDEO_GEN},
        "env_vars": {
            "META_ACCESS_TOKEN": "set" if META_ACCESS_TOKEN else "missing",
            "META_PAGE_ID": "set" if META_PAGE_ID else "missing",
            "META_IG_USER_ID": "set" if META_IG_USER_ID else "missing",
            "TIKTOK_ACCESS_TOKEN": "set" if TIKTOK_ACCESS_TOKEN else "missing",
            "TIKTOK_OPEN_ID": "set" if TIKTOK_OPEN_ID else "missing",
            "YOUTUBE_ACCESS_TOKEN": "set" if YOUTUBE_ACCESS_TOKEN else "missing",
            "YOUTUBE_CHANNEL_ID": "set" if YOUTUBE_CHANNEL_ID else "missing",
            "VIDEO_GEN_API_URL": "set" if VIDEO_GEN_API_URL else "missing",
            "VIDEO_GEN_API_KEY": "set" if VIDEO_GEN_API_KEY else "missing",
        },
    })


@app.route("/api/campaign/stream")
def api_campaign_stream():
    run_id = request.args.get("run_id", "")
    data = _pending.pop(run_id, None)
    if not data:
        return jsonify({"error": "Invalid run_id"}), 400

    summary = data["summary"]
    target_audience = data["target_audience"]
    platforms = data["platforms"]
    do_video = data["generate_video"]
    do_blog = data["generate_blog"]
    do_email = data["generate_email"]
    loop_enabled = data["loop_enabled"]
    max_cycles = data["max_cycles"]
    cycle_delay = data["cycle_delay"]
    site_sessions = data.get("site_sessions", {})
    site_conversions = data.get("site_conversions", {})
    site_revenue = data.get("site_revenue", {})
    prompt_config = _normalize_prompt_config(data.get("prompt_config", {}))

    _active_runs[run_id] = {"stop_requested": False}

    def stopped():
        return _active_runs.get(run_id, {}).get("stop_requested", False)

    def generate():
        start_time = time.time()

        def sse(event, obj):
            return f"event: {event}\ndata: {json.dumps(obj)}\n\n"

        yield sse("stage", {"name": "guardrails", "status": "active",
                            "label": "Extracting brand guardrails..."})
        guardrails = stage_brand_guardrails(summary, target_audience, prompt_config)
        MEM.store_guardrail(run_id, "full", guardrails)
        yield sse("content", {"stage": "guardrails", "text": guardrails})
        yield sse("stage", {"name": "guardrails", "status": "complete"})
        if stopped():
            return

        yield sse("stage", {"name": "algorithm", "status": "active",
                            "label": "Researching platform algorithms..."})
        algo_knowledge = stage_algorithm_research(run_id, platforms)
        yield sse("content", {"stage": "algorithm", "text": json.dumps(algo_knowledge, indent=2)})
        yield sse("stage", {"name": "algorithm", "status": "complete"})
        if stopped():
            return

        cycle = 0
        max_c = max_cycles if loop_enabled else 1

        while cycle < max_c and not stopped():
            cycle += 1
            yield sse("cycle_start", {"cycle": cycle, "max": max_c if loop_enabled else 1,
                                       "loop": loop_enabled})

            prior_learnings = ""
            if cycle > 1:
                learns = MEM.get_learnings(run_id, last_n_cycles=2)
                prior_learnings = "\n".join(l["insight"] for l in learns)

            yield sse("stage", {"name": "audience", "status": "active",
                                "label": f"[Cycle {cycle}] Deep audience research..."})
            audience = stage_deep_audience(summary, target_audience, prior_learnings, prompt_config)
            MEM.store_audience_profile(run_id, f"cycle-{cycle}", audience)
            yield sse("content", {"stage": "audience", "text": audience})
            yield sse("stage", {"name": "audience", "status": "complete"})
            if stopped():
                break

            yield sse("stage", {"name": "optimization", "status": "active",
                                "label": f"[Cycle {cycle}] Building optimization brief..."})
            algo_context = build_algo_context_for_platforms(platforms)
            opt_brief = stage_content_optimization(algo_context, audience, guardrails, platforms, prompt_config)
            yield sse("content", {"stage": "optimization", "text": opt_brief})
            yield sse("stage", {"name": "optimization", "status": "complete"})
            if stopped():
                break

            yield sse("stage", {"name": "research", "status": "active",
                                "label": f"[Cycle {cycle}] Keyword & angle research..."})
            research = stage_research(summary, target_audience, opt_brief, prompt_config)
            yield sse("content", {"stage": "research", "text": research})
            yield sse("stage", {"name": "research", "status": "complete"})
            if stopped():
                break

            results = {}

            if do_blog:
                yield sse("stage", {"name": "blog", "status": "active",
                                    "label": f"[Cycle {cycle}] Writing blog post..."})
                blog = stage_blog_post(summary, research, opt_brief, prompt_config)
                results["blog"] = blog
                yield sse("content", {"stage": "blog", "text": blog})
                yield sse("stage", {"name": "blog", "status": "complete"})
                if stopped():
                    break

            if do_email:
                yield sse("stage", {"name": "email", "status": "active",
                                    "label": f"[Cycle {cycle}] Crafting email..."})
                email = stage_email(summary, research, opt_brief, prompt_config)
                results["email"] = email
                yield sse("content", {"stage": "email", "text": email})
                yield sse("stage", {"name": "email", "status": "complete"})
                if stopped():
                    break

            yield sse("stage", {"name": "social", "status": "active",
                                "label": f"[Cycle {cycle}] Generating social captions..."})
            captions_raw = stage_social_captions(summary, research, opt_brief, platforms, prompt_config)
               
            print("SOCIAL RAW OUTPUT:", captions_raw[:2000])
            
            social_packages = parse_social_packages(captions_raw, platforms)
            results["social"] = social_packages
            yield sse("content", {"stage": "social", "text": json.dumps(social_packages, indent=2)})
            yield sse("stage", {"name": "social", "status": "complete"})
            if stopped():
                break

            if do_video:
                yield sse("stage", {"name": "video_script", "status": "active",
                                    "label": f"[Cycle {cycle}] Writing video script..."})
                script = stage_video_script(summary, research, opt_brief, prompt_config)
                results["video_script"] = script
                yield sse("content", {"stage": "video_script", "text": script})
                yield sse("stage", {"name": "video_script", "status": "complete"})
                if stopped():
                    break

            yield sse("stage", {"name": "guardrail_check", "status": "active",
                                "label": f"[Cycle {cycle}] Brand compliance check..."})
            check = stage_guardrail_check(results, guardrails, prompt_config)
            yield sse("content", {"stage": "guardrail_check", "text": check})

            verdict = guardrail_verdict(check)
            if verdict == "blocked":
                yield sse("guardrail_alert", {
                    "message": "Video/post blocked by guardrails",
                    "details": check[:500]
                })
                yield sse("stage", {"name": "guardrail_check", "status": "blocked"})
                break
            if verdict == "approved_with_warnings":
                yield sse("guardrail_warning", {
                "message": "Content approved with warnings",
                "details": check[:500]
    })
            yield sse("stage", {"name": "guardrail_check", "status": "complete"})
            if stopped():
                break

            if do_video:
                yield sse("stage", {"name": "video_gen", "status": "active",
                                    "label": f"[Cycle {cycle}] Generating AI video..."})
                video_info = stage_generate_video(script)
                results["video"] = video_info
                yield sse("content", {"stage": "video_gen", "text": json.dumps(video_info, indent=2)})
                yield sse("stage", {"name": "video_gen", "status": "complete"})
                if stopped():
                    break

            yield sse("stage", {"name": "posting", "status": "active",
                                "label": f"[Cycle {cycle}] Publishing to platforms..."})
            post_results = {}
            for platform in platforms:
                package = social_packages.get(platform, {})
                MEM.store_post_artifact(run_id, cycle, platform, package)
                result = stage_post_social(platform, package, results.get("video"))
                post_results[platform] = result
                yield sse("posted", {
                    "platform": platform,
                    "cycle": cycle,
                    "package": package,
                    **result
                })
            yield sse("stage", {"name": "posting", "status": "complete"})
            if stopped():
                break

            yield sse("stage", {"name": "monitor", "status": "active",
                                "label": f"[Cycle {cycle}] Monitoring performance ({cycle_delay}s)..."})
            for i in range(cycle_delay):
                if stopped():
                    break
                if i % 5 == 0:
                    yield sse("monitoring", {"seconds_remaining": cycle_delay - i, "cycle": cycle})
                time.sleep(1)
            perf_data = stage_monitor_performance(run_id, cycle, post_results)

            for platform in platforms:
                MEM.store_site_funnel_metrics(
                    campaign_id=run_id,
                    cycle_number=cycle,
                    platform=platform,
                    sessions=int(site_sessions.get(platform, 0)),
                    conversions=int(site_conversions.get(platform, 0)),
                    revenue=float(site_revenue.get(platform, 0)),
                )
            perf_data["site_funnel"] = MEM.get_site_funnel_metrics(run_id, cycle)

            yield sse("content", {"stage": "analytics",
                                  "text": json.dumps(perf_data, indent=2)})
            yield sse("stage", {"name": "monitor", "status": "complete"})
            if stopped():
                break

            yield sse("stage", {"name": "learning", "status": "active",
                                "label": f"[Cycle {cycle}] Synthesizing learnings..."})
            learnings = stage_synthesize_learnings(run_id, cycle, perf_data, prior_learnings)
            yield sse("content", {"stage": "learnings", "text": json.dumps(learnings, indent=2)})
            yield sse("learning", {"cycle": cycle, "text": learnings})
            yield sse("stage", {"name": "learning", "status": "complete"})

            yield sse("cycle_end", {
                "cycle": cycle,
                "best_platform": learnings.get("best_platform", ""),
                "worst_platform": learnings.get("worst_platform", ""),
                "learnings": learnings.get("learnings", [])[:3]
            })

            if not loop_enabled:
                break

        elapsed = round(time.time() - start_time, 1)
        reason = "manual_stop" if stopped() else ("max_cycles" if cycle >= max_c else "single_run")
        yield sse("done", {"elapsed": elapsed, "total_cycles": cycle, "reason": reason,
                            "platforms": platforms})

        _active_runs.pop(run_id, None)

        with open(LOG_FILE, "a") as f:
            f.write(json.dumps({
                "timestamp": datetime.utcnow().isoformat(),
                "run_id": run_id, "summary": summary[:200],
                "cycles": cycle, "elapsed_sec": elapsed,
                "loop": loop_enabled, "reason": reason,
            }) + "\n")

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8096))
    print(f"\n{'='*60}")
    print(f"  ORACLE LENS :: Marketing Automation v3.2")
    print(f"  http://localhost:{port}")
    print(f"  LLM: {'Anthropic' if HAS_ANTHROPIC else (LOCAL_LLM_MODEL if HAS_LOCAL_LLM else 'Demo')}")
    print(f"  Memory: SQLite ({MEM.db_path})")
    fb = "LIVE" if HAS_META_API else "Simulated"
    ig = "LIVE" if HAS_INSTAGRAM_API else "Simulated"
    tt = "LIVE" if HAS_TIKTOK_API else "Simulated"
    yt = "LIVE" if HAS_YOUTUBE_API else "Simulated"
    vg = "LIVE" if HAS_VIDEO_GEN else "Simulated"
    print(f"  Facebook: {fb} | Instagram: {ig} | TikTok: {tt} | YouTube: {yt}")
    print(f"  Video Generation: {vg}")
    print(f"{'='*60}\n")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
