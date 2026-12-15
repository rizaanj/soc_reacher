#!/usr/bin/env python3
"""Lead-gen + outreach-drafting agent for cybersecurity audit seller.

Monitors Reddit, Indie Hackers, and Product Hunt for security-relevant
posts, qualifies leads, drafts personalized outreach replies, and sends
them via Telegram for operator approval.
"""

import asyncio
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("outreach-agent")
log_info = logger.info
log_error = logger.error

DEBUG_HTML_CHARS = int(os.getenv("DEBUG_HTML_CHARS", "3000"))


async def debug_page(page, label: str, response=None, selectors: Optional[List[str]] = None):
    """Debug: log requested/final URL, HTTP status, title, selector match counts and an HTML snippet."""
    try:
        status = response.status if response is not None else "n/a"
        title = await page.title()
        html = await page.content()
        log_info(f"[DEBUG {label}] final_url={page.url} status={status} title={title!r} html_len={len(html)}")
        for sel in selectors or []:
            try:
                n = await page.eval_on_selector_all(sel, "els => els.length")
            except Exception as e:
                n = f"error: {e}"
            log_info(f"[DEBUG {label}] selector {sel!r} matches={n}")
        snippet = re.sub(r"\s+", " ", html[:DEBUG_HTML_CHARS])
        log_info(f"[DEBUG {label}] html[:{DEBUG_HTML_CHARS}]={snippet}")
        body = await page.evaluate("document.body ? document.body.innerText.slice(0, 1000) : ''")
        log_info(f"[DEBUG {label}] body_text[:1000]={re.sub(chr(10)+'+', ' | ', body)}")
    except Exception as e:
        log_error(f"[DEBUG {label}] failed to dump page: {e}")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")  # Your personal chat ID

# Polling intervals (seconds)
POLL_REDDIT = int(os.getenv("POLL_REDDIT", "900"))   # 15 min
POLL_INDIEHACKERS = int(os.getenv("POLL_INDIEHACKERS", "1200"))  # 20 min
POLL_PRODUCTHUNT = int(os.getenv("POLL_PRODUCTHUNT", "900"))  # 15 min

# Telegram approval timeout (seconds) - max time to wait for user response
TELEGRAM_APPROVAL_TIMEOUT = int(os.getenv("TELEGRAM_APPROVAL_TIMEOUT", "300"))

# Rate limiting
MIN_DELAY_BETWEEN_REQUESTS = float(os.getenv("MIN_DELAY", "2.0"))

# ---------------------------------------------------------------------------
# SQLite state store (threads already seen / replied to)
# ---------------------------------------------------------------------------

DB_PATH = os.getenv("DB_PATH", "/app/state.db")


def init_db() -> sqlite3.Connection:
    """Initialize SQLite database for tracking seen/replied threads."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_threads (
            platform TEXT NOT NULL,
            post_id TEXT NOT NULL,
            url TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            PRIMARY KEY (platform, post_id)
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS replied_threads (
            platform TEXT NOT NULL,
            post_id TEXT NOT NULL,
            url TEXT NOT NULL,
            reply_text_sent TEXT,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (platform, post_id)
        )
        """
    )
    conn.commit()
    return conn


def is_seen(conn: sqlite3.Connection, platform: str, post_id: str) -> bool:
    c = conn.cursor()
    c.execute(
        "SELECT 1 FROM seen_threads WHERE platform=? AND post_id=?",
        (platform, post_id),
    )
    return c.fetchone() is not None


def mark_seen(conn: sqlite3.Connection, platform: str, post_id: str, url: str):
    c = conn.cursor()
    now = datetime.utcnow().isoformat()
    c.execute(
        "INSERT OR REPLACE INTO seen_threads (platform, post_id, url, last_seen_at) VALUES (?, ?, ?, ?)",
        (platform, post_id, url, now),
    )
    conn.commit()


def is_replied(conn: sqlite3.Connection, platform: str, post_id: str) -> bool:
    c = conn.cursor()
    c.execute(
        "SELECT 1 FROM replied_threads WHERE platform=? AND post_id=?",
        (platform, post_id),
    )
    return c.fetchone() is not None


def mark_replied(conn: sqlite3.Connection, platform: str, post_id: str,
                 url: str, reply_text: Optional[str] = None):
    c = conn.cursor()
    now = datetime.utcnow().isoformat()
    c.execute(
        "INSERT OR REPLACE INTO replied_threads (platform, post_id, url, reply_text_sent, sent_at) VALUES (?, ?, ?, ?, ?)",
        (platform, post_id, url, reply_text, now),
    )
    conn.commit()

# ---------------------------------------------------------------------------
# Tone / grammar helpers
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Normalize whitespace, strip em dashes / en dashes."""
    text = text.replace("\u2014", " ").replace("\u2013", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def check_body_text(title: str, body: str) -> str:
    """Lowercased combined text for keyword matching."""
    return (title + " " + body).lower()


async def _safe_text(page, selector: str, default: str) -> str:
    """Inner text of the first match, or default when nothing matches."""
    try:
        el = await page.query_selector(selector)
        if el is None:
            return default
        return (await el.inner_text()).strip() or default
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Reddit scraper (Playwright-based, reads full comment context)
# ---------------------------------------------------------------------------


class RedditScraper:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.target_subs = [
            "r/Supabase", "r/vibecoding", "r/lovable", "r/SaaS",
            "r/webdev", "r/sideproject", "r/indiehackers",
        ]
        self.security_keywords = [
            "RLS", "security", "exposed key", "anon key", "is my app secure",
            "hacked", "vulnerability", "leaked",
        ]

    async def scrape(self) -> List[Dict[str, Any]]:
        results = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            for subreddit in self.target_subs:
                try:
                    page_results = await self._scrape_subreddit(context, subreddit)
                    results.extend(page_results)
                except Exception as e:
                    log_error(f"Error scraping r/{subreddit}: {e}")
            await browser.close()
        return results

    async def _scrape_subreddit(self, context, subreddit: str) -> List[Dict[str, Any]]:
        """Scrape a subreddit and extract security-relevant posts."""
        subreddit = subreddit.removeprefix("r/")
        url = f"https://www.reddit.com/r/{subreddit}/new/"
        results: List[Dict[str, Any]] = []
        page = await context.new_page()
        log_info(f"[DEBUG reddit] GET {url}")
        response = await page.goto(url, wait_until="networkidle")
        await debug_page(page, f"reddit r/{subreddit}", response, ["a[data-event-action='view post']", "a[href*='/comments/']", "shreddit-post"])

        # Scroll to load more posts
        for _ in range(4):
            await page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
            await asyncio.sleep(1.5)

        # Extract post links
        post_links = await page.eval_on_selector_all(
            "a[data-event-action='view post']",
            "els => els.map(e => e.getAttribute('href'))",
        )

        log_info(f"[DEBUG reddit] r/{subreddit}: {len(post_links)} post links extracted, sample={post_links[:3]}")
        seen_urls_in_this_run = set()
        for link in post_links:
            if not link:
                continue
            if link.startswith("https://www.reddit.com/comments/"):
                full_url = link
            elif link.startswith("/comments/"):
                full_url = f"https://www.reddit.com{link}"
            else:
                continue

            m = re.search(r"/comments/([a-zA-Z0-9_-]+)", full_url)
            if not m:
                continue
            post_id = m.group(1)
            if post_id in seen_urls_in_this_run:
                continue
            seen_urls_in_this_run.add(post_id)

            if is_seen(self.conn, "reddit", post_id):
                continue

            # Visit the post page
            try:
                log_info(f"[DEBUG reddit] GET {full_url}")
                post_resp = await page.goto(full_url, wait_until="networkidle")
                await debug_page(page, f"reddit post {post_id}", post_resp, ["h1", ".PostTitle-title", ".RichTextJSONWrapper"])

                # Scroll to load comments
                for _ in range(5):
                    await page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                    await asyncio.sleep(1)

                # Extract title
                title = await _safe_text(page, "h1._eYtD2XCVGHZRB6EkRAOxX, .PostTitle-title", "")

                # Extract author
                author = await _safe_text(page, "._1pwFCtXGpU6JgJT9KTa3SA, .AuthorNames-link", "unknown")

                # Extract score
                score = await _safe_text(page, "._1lRlLjZ3PxZd98gNJ_5c1O, .Score__score", "0")

                # Extract comment count
                comment_count_raw = await _safe_text(page, "._1OsuX38p6q4POkH56UOZR9, .CommentFooter__comment-count", "0")
                comment_count = int(re.search(r"(\d+)", comment_count_raw).group(1)) if re.search(r"(\d+)", comment_count_raw) else 0

                # Skip if 50+ comments (saturated)
                if comment_count >= 50:
                    mark_seen(self.conn, "reddit", post_id, full_url)
                    continue

                # Extract selftext/body
                body = await _safe_text(page, ".sc-jj8f3w-0.hrcyXn, .RichTextJSONWrapper", "")

                # Check security keywords in title + body
                check = check_body_text(title, body)
                has_security_kw = any(kw.lower() in check for kw in self.security_keywords)

                # Personal concern language
                personal_lang = any(phrase in check for phrase in [
                    "is my app secure", "my app's security",
                    "worried about my", "my startup's security",
                ])

                if not has_security_kw and not personal_lang:
                    mark_seen(self.conn, "reddit", post_id, full_url)
                    continue

                # Extract first few comments for context
                comments_preview = []
                comment_elements = await page.query_selector_all(
                    ".comment .richtext, .comment .markdown"
                )
                for ce in comment_elements[:5]:
                    try:
                        text = await ce.inner_text()
                        if text.strip():
                            comments_preview.append(normalize_text(text))
                    except Exception:
                        pass

                results.append({
                    "platform": "reddit",
                    "post_id": post_id,
                    "url": full_url,
                    "title": normalize_text(title),
                    "author": normalize_text(author),
                    "score": normalize_text(score),
                    "comment_count": comment_count,
                    "body": normalize_text(body),
                    "comments_preview": comments_preview,
                    "subreddit": subreddit,
                })

                mark_seen(self.conn, "reddit", post_id, full_url)

            except Exception as e:
                log_error(f"Error processing Reddit post {post_id}: {e}")

        await page.close()
        return results

# ---------------------------------------------------------------------------
# Indie Hackers scraper
# ---------------------------------------------------------------------------


class IndieHackersScraper:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.security_keywords = [
            "security", "vulnerability", "hacked", "leaked",
            "RLS", "anon key",
        ]

    async def scrape(self) -> List[Dict[str, Any]]:
        results = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            try:
                page = await context.new_page()
                log_info("[DEBUG indiehackers] GET https://www.indiehackers.com/products?sort=newest")
                ih_resp = await page.goto("https://www.indiehackers.com/products?sort=newest", wait_until="networkidle")
                await debug_page(page, "indiehackers", ih_resp, [".ProductList-item", ".product-card", "h3"])

                for _ in range(6):
                    await page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                    await asyncio.sleep(2)

                products = await page.eval_on_selector_all(
                    ".ProductList-item, .product-card",
                    "els => els.map(e => {"
                    "  const h = e.querySelector('h3');"
                    "  const desc = e.querySelector('.ProductDescription') || e.querySelector('.description');"
                    "  const price = e.querySelector('.Price') || e.querySelector('.price');"
                    "  const tagEls = e.querySelectorAll('.tag');"
                    "  return {"
                    "    title: h ? h.innerText.trim() : '',"
                    "    desc: desc ? desc.innerText.trim() : '',"
                    "    price: price ? price.innerText.trim() : '',"
                    "    tags: tagEls ? [].slice.call(tagEls).map(t => t.innerText.trim()) : []"
                    "  };"
                    "})",
                )

                log_info(f"[DEBUG indiehackers] {len(products)} products extracted, sample={products[:2]}")
                await page.close()

                for prod in products:
                    try:
                        title = prod.get("title", "") or ""
                        desc = prod.get("desc", "") or ""
                        check = (title + " " + desc).lower()

                        has_security = any(kw.lower() in check for kw in self.security_keywords)
                        has_revenue = any(word in check for word in [
                            "mrr", "revenue", "monthly", "saas", "launch",
                            "funded", "investment"
                        ])

                        if not has_security and not has_revenue:
                            continue

                        results.append({
                            "platform": "indiehackers",
                            "title": title,
                            "desc": desc,
                            "has_security": has_security,
                            "has_revenue": has_revenue,
                        })
                    except Exception as e:
                        log_error(f"Error processing Indie Hackers product: {e}")
            except Exception as e:
                log_error(f"Error scraping Indie Hackers: {e}")
            await browser.close()
        return results

# ---------------------------------------------------------------------------
# Product Hunt scraper
# ---------------------------------------------------------------------------


class ProductHuntScraper:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.security_keywords = [
            "security", "vulnerability", "hacked", "leaked",
            "RLS", "anon key",
        ]

    async def scrape(self) -> List[Dict[str, Any]]:
        results = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            try:
                page = await context.new_page()
                log_info("[DEBUG producthunt] GET https://www.producthunt.com/")
                ph_resp = await page.goto("https://www.producthunt.com/", wait_until="networkidle")
                await debug_page(page, "producthunt", ph_resp, [".Post", ".post-card", "h3"])

                await page.evaluate("window.scrollBy(0, document.body.scrollHeight * 2)")
                await asyncio.sleep(2)

                posts = await page.eval_on_selector_all(
                    ".Post, .post-card",
                    "els => els.map(e => {"
                    "  const title = e.querySelector('h3') || e.querySelector('.PostTitle');"
                    "  const tagline = e.querySelector('.tagline') || e.querySelector('.summary');"
                    "  const comments = e.querySelector('.comments') || e.querySelector('.comment-count');"
                    "  return {"
                    "    title: title ? title.innerText.trim() : '',"
                    "    tagline: tagline ? tagline.innerText.trim() : '',"
                    "    comments_text: comments ? comments.innerText.trim() : '0'"
                    "  };"
                    "})",
                )

                log_info(f"[DEBUG producthunt] {len(posts)} posts extracted, sample={posts[:2]}")
                await page.close()

                for post in posts:
                    try:
                        title = post.get("title", "") or ""
                        tagline = post.get("tagline", "") or ""
                        comments_text = post.get("comments_text", "0")
                        comments_count = int(re.search(r"(\d+)", comments_text).group(1)) if re.search(r"(\d+)", comments_text) else 0

                        check = (title + " " + tagline).lower()

                        has_security = any(kw.lower() in check for kw in self.security_keywords)
                        has_stack = any(s in check for s in ["supabase", "firebase", "lovable", "bolt"])

                        if not has_security and not has_stack:
                            continue

                        results.append({
                            "platform": "producthunt",
                            "title": title,
                            "tagline": tagline,
                            "comments_count": comments_count,
                            "has_security": has_security,
                            "has_stack_mention": has_stack,
                        })
                    except Exception as e:
                        log_error(f"Error processing Product Hunt post: {e}")
            except Exception as e:
                log_error(f"Error scraping Product Hunt: {e}")
            await browser.close()
        return results

# ---------------------------------------------------------------------------
# Research step: visit linked app/product URL
# ---------------------------------------------------------------------------


async def research_product(url: str) -> Dict[str, Any]:
    """Visit a product URL and extract tech stack signals."""
    signals = {
        "supabase_based": False,
        "firebase_based": False,
        "lovable_bolt": False,
        "tech_stack": [],
        "has_security_concern": False,
    }
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context()
            page = await context.new_page()
            await page.goto(url, wait_until="networkidle")
            await asyncio.sleep(3)
            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            text = soup.get_text(" ").lower()

            if "supabase" in text:
                signals["supabase_based"] = True
                signals["tech_stack"].append("Supabase")
            if "firebase" in text or "firebas" in text:
                signals["firebase_based"] = True
                signals["tech_stack"].append("Firebase")
            if any(w in text for w in ["lovable", "bolt.new"]):
                signals["lovable_bolt"] = True
                signals["tech_stack"].append("Lovable/Bolt")
            if any(kw in text for kw in ["security", "vulnerability", "hack", "leak"]):
                signals["has_security_concern"] = True
            await page.close()
            await browser.close()
    except Exception as e:
        log_error(f"Error researching {url}: {e}")
    return signals

# ---------------------------------------------------------------------------
# Lead qualification
# ---------------------------------------------------------------------------


def qualify_lead(post: Dict[str, Any]) -> Tuple[bool, str]:
    """Qualify a post as a lead.

    Returns (is_qualified, reason).
    """
    platform = post.get("platform", "")
    title = post.get("title", "")
    body = post.get("body", "")
    comment_count = post.get("comment_count", 0)

    check = check_body_text(title, body)

    # Reject: 50+ comments (saturated)
    if comment_count >= 50:
        return False, "Thread saturated (50+ comments)"

    # Reject: explicitly says they won't pay
    if any(phrase in check for phrase in ["won't pay", "don't pay", "free only", "no budget"]):
        return False, "Explicitly says they won't pay"

    # Check: genuine personal concern about own app's security
    personal_concern_phrases = [
        "is my app secure", "my app's security",
        "worried about", "my startup's security",
    ]
    has_personal_concern = any(phrase in check for phrase in personal_concern_phrases)

    # Check: fresh revenue-mentioning SaaS launch
    revenue_phrases = ["mrr", "revenue", "monthly", "saas", "launch", "funded"]
    has_revenue_mention = any(word in check for word in revenue_phrases)

    if has_personal_concern:
        if "my app" in check or "my startup" in check:
            return True, "Genuine personal security concern about own app"

    if has_revenue_mention:
        if platform in ("indiehackers", "producthunt"):
            if platform == "indiehackers":
                return True, "Fresh revenue-mentioning SaaS launch (Indie Hackers)"
            elif platform == "producthunt" and post.get("has_stack_mention", False):
                return True, "Fresh Product Hunt launch with stack mention + revenue"
            else:
                return True, "Revenue-mentioning SaaS launch on Product Hunt"
        elif platform == "reddit":
            if has_personal_concern:
                return True, "Reddit post with revenue mention + personal security concern"

    return False, "Does not meet qualification criteria"

# ---------------------------------------------------------------------------
# Reply generation
# ---------------------------------------------------------------------------


def generate_reply(post: Dict[str, Any], research: Dict[str, Any]) -> Optional[str]:
    """Draft a personalized outreach reply.

    Rules:
    - Lead with genuine help/insight first, pitch second
    - Never use em dashes or en dashes
    - Offer: one-time $99 security check, async via text, no calls
    - Match thread tone/grammar/slang
    - Natural length for the community
    """
    platform = post.get("platform", "")
    title = post.get("title", "")
    author = post.get("author", "there")
    comment_count = post.get("comment_count", 0)
    body = post.get("body", "")

    # Determine target sentence count based on comment volume
    if comment_count > 30:
        target_sentences = 3
    elif comment_count > 10:
        target_sentences = 4
    else:
        target_sentences = 5

    # Tech stack signals from research
    tech_parts = []
    if research.get("supabase_based"):
        tech_parts.append("Supabase")
    if research.get("firebase_based"):
        tech_parts.append("Firebase")
    if research.get("lovable_bolt"):
        tech_parts.append("Lovable/Bolt")

    # Build insights (lead with help/insight)
    insights = []

    if tech_parts:
        insights.append(
            f"I noticed your product uses {', '.join(tech_parts)} — that stack has specific security considerations."
        )

    # Security-specific signals
    if "RLS" in check_body_text(title, body) or "row level security" in check_body_text(title, body):
        insights.append(
            "Row Level Security (RLS) policies are often the first gap I see in Supabase-backed apps."
        )
    if "exposed key" in check_body_text(title, body) or "anon key" in check_body_text(title, body):
        insights.append(
            "I've seen exposed anon keys lead to unauthorized data access — worth tightening down."
        )

    if not insights:
        insights.append(
            "I'd be happy to take a look at your app's security setup."
        )

    # Platform-appropriate opener
    openers = {
        "reddit": f"Hey {author},",
        "indiehackers": f"Hey {author},",
        "producthunt": f"Congrats on the launch, {author},",
    }
    opener = openers.get(platform, "Hey,")

    # Draft the reply
    parts = [opener]

    # Add insights
    for insight in insights:
        parts.append(insight)

    # The $99 security check offer — always as written deliverable only
    offer = (
        "If you're interested, I offer a one-time $99 security check — "
        "I'll send a findings doc asynchronously, no calls, no scheduled meetings."
    )
    parts.append(offer)

    # Closing — match community tone
    if comment_count > 30:
        closer = " Looking forward to hearing your thoughts!"
    elif comment_count > 10:
        closer = " Let me know if that's useful!"
    else:
        closer = " Cheers!"

    parts.append(closer)

    reply = " ".join(parts)

    # Final dash check
    reply = reply.replace("\u2014", " ").replace("\u2013", " ")

    # Ensure reasonable sentence count
    sentences = [s for s in reply.split(".") if s.strip()]
    if len(sentences) < target_sentences:
        padding = " I'm happy to discuss further if you have questions."
        reply = reply.rstrip(".") + padding

    return reply.strip()

# ---------------------------------------------------------------------------
# Telegram control (raw API, no python-telegram-bot framework complexity)
# ---------------------------------------------------------------------------


class TelegramControl:
    def __init__(self, token: str, chat_id: str, conn: sqlite3.Connection):
        self.token = token
        self.chat_id = chat_id
        self.conn = conn
        self.pending_lead: Optional[Dict] = None
        self.pending_reply: Optional[str] = None
        self.approval_message_id: Optional[int] = None

    def send_message(self, text: str) -> Optional[int]:
        """Send a message via Telegram Bot API. Returns message_id or None."""
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                params={"chat_id": self.chat_id, "text": text},
                timeout=10,
            )
            data = resp.json()
            if data.get("ok"):
                msg_id = data["result"]["message_id"]
                log_info(f"Telegram message sent (msg_id={msg_id})")
                return msg_id
            else:
                log_error(f"Telegram API error: {data}")
        except Exception as e:
            log_error(f"Failed to send Telegram message: {e}")
        return None

    def send_approval_message(self, lead: Dict, reply_text: str) -> None:
        """Send a lead draft to Telegram for approval."""
        self.pending_lead = lead
        self.pending_reply = reply_text

        platform = lead.get("platform", "?")
        reason = lead.get("qualification_reason", "?")
        msg = (
            "🆕 *New Lead*\n"
            f"*Platform:* {platform}\n"
            f"*Reason:* {reason}\n"
            f"\n"
            f"*Drafted Reply:*\n"
            f"> {reply_text}\n"
            f"\n"
            f"Reply with:\n"
            f"`send` — approve and send this reply\n"
            f"`edit: <new text>` — modify the reply and resend\n"
            f"`skip` — discard this lead"
        )
        sent = self.send_message(msg)
        if sent:
            self.approval_message_id = sent

    def process_approval_response(self, user_text: str) -> str:
        """Process the user's Telegram response to an approval message.

        Returns a status string.
        """
        text = user_text.strip()

        if text == "send":
            if self.pending_lead and self.pending_reply:
                platform = self.pending_lead.get("platform", "")
                post_id = self.pending_lead.get("post_id", "")
                url = self.pending_lead.get("url", "")
                mark_replied(self.conn, platform, post_id, url, self.pending_reply)
                self.pending_lead = None
                self.pending_reply = None
                self.approval_message_id = None
                return "sent"
            return "no_lead"

        elif text.startswith("edit:"):
            new_text = text[5:].strip()
            if new_text:
                self.pending_reply = new_text
                self.send_approval_message(self.pending_lead, new_text)
                return "edited"
            return "edit empty"

        elif text == "skip":
            if self.pending_lead:
                post_id = self.pending_lead.get("post_id", "")
                url = self.pending_lead.get("url", "")
                platform = self.pending_lead.get("platform", "reddit")
                mark_seen(self.conn, platform, post_id, url)
            self.pending_lead = None
            self.pending_reply = None
            self.approval_message_id = None
            return "skipped"

        else:
            return "unrecognized"

    async def wait_for_approval(self, max_wait_seconds: int = TELEGRAM_APPROVAL_TIMEOUT) -> Optional[str]:
        """Poll Telegram for user's approval response.

        Returns the status from process_approval_response, or None if timeout.
        """
        start = time.time()
        last_update_id = 0

        # We need to get the current update_id offset
        # First, get updates since the beginning (or since our last message)
        # Use getUpdates with offset based on our message

        while time.time() - start < max_wait_seconds:
            try:
                resp = requests.get(
                    f"https://api.telegram.org/bot{self.token}/getUpdates",
                    params={"offset": last_update_id + 1, "timeout": 30},
                    timeout=35,
                )
                data = resp.json()
                if data.get("ok") and data.get("result"):
                    for update in data["result"]:
                        last_update_id = update["update_id"]
                        if update["message"]["chat"]["id"] == int(self.chat_id):
                            user_text = update["message"].get("text", "")
                            return self.process_approval_response(user_text)
                # No update this cycle, loop
            except Exception as e:
                log_error(f"Error polling Telegram updates: {e}")

            await asyncio.sleep(5)  # wait 5 seconds between polls

        log_info(f"Telegram approval timeout after {max_wait_seconds}s")
        self.pending_lead = None
        self.pending_reply = None
        self.approval_message_id = None
        return None

# ---------------------------------------------------------------------------
# Main agent loop
# ---------------------------------------------------------------------------


async def main():
    """Main entry point for the outreach agent."""
    # Initialize SQLite
    conn = init_db()

    # Validate env vars
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log_error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID env vars")
        return

    log_info("Outreach agent starting...")

    # Initialize Telegram control
    telegram = TelegramControl(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, conn)

    # Scrapers
    reddit_scraper = RedditScraper(conn)
    ih_scraper = IndieHackersScraper(conn)
    ph_scraper = ProductHuntScraper(conn)

    # Main polling loop
    while True:
        try:
            # Phase 1: Scrape all sources
            log_info("Polling sources...")
            reddit_posts = await reddit_scraper.scrape()
            log_info(f"Found {len(reddit_posts)} Reddit posts")

            ih_products = await ih_scraper.scrape()
            log_info(f"Found {len(ih_products)} Indie Hackers products")

            ph_posts = await ph_scraper.scrape()
            log_info(f"Found {len(ph_posts)} Product Hunt posts")

            # Phase 2: Process each post
            all_new_posts = reddit_posts + ih_products + ph_posts

            for post in all_new_posts:
                platform = post.get("platform", "")

                # Qualify the lead
                qualified, reason = qualify_lead(post)
                if not qualified:
                    mark_seen(conn, platform, post.get("post_id", ""), post.get("url", ""))
                    log_info(f"Rejected lead: {reason}")
                    continue

                # Check if already replied
                post_id = post.get("post_id", "")
                if is_replied(conn, platform, post_id):
                    log_info(f"Already replied to this post, skipping.")
                    continue

                # Research step: try to visit any linked product URL
                research = {}
                if platform == "reddit" and post.get("body"):
                    urls = re.findall(
                        r"http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\(\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+",
                        post["body"],
                    )
                    if urls:
                        research = await research_product(urls[0])
                        log_info(f"Researched product URL: {urls[0]}")

                # Generate reply
                reply_text = generate_reply(post, research)

                # Send to Telegram for approval
                telegram.send_approval_message(post, reply_text)

                # Wait for user approval (with timeout)
                result = telegram.wait_for_approval()

                if result == "sent":
                    log_info("User approved the reply.")
                    # Mark as sent in state
                    post_id = post.get("post_id", "")
                    mark_replied(conn, platform, post_id, post.get("url", ""), reply_text)
                elif result == "skipped":
                    log_info("User skipped this lead.")
                    # Already marked as seen in process_approval_response
                elif result == "edited":
                    # The edited version was already sent; user confirmed edit
                    # Mark the edited reply as replied
                    post_id = post.get("post_id", "")
                    mark_replied(conn, platform, post_id, post.get("url", ""), telegram.pending_reply)
                elif result is None:
                    log_info("Approval timeout - moving on.")
                    # Mark as seen so we don't keep polling this lead
                    mark_seen(conn, platform, post_id, post.get("url", ""))

        except Exception as e:
            log_error(f"Error in main loop: {e}", exc_info=True)

        # Wait before next poll cycle
        poll_interval = max(POLL_REDDIT, POLL_INDIEHACKERS, POLL_PRODUCTHUNT)
        log_info(f"Sleeping for {poll_interval} seconds...")
        await asyncio.sleep(poll_interval)


if __name__ == "__main__":
    asyncio.run(main())