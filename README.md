# Lead-Gen + Outreach-Drafting Agent
# Solo cybersecurity audit seller ($99, async text-only)

## Project Structure
```
outreachagent/
├── Dockerfile          # Railway-compatible container definition
├── requirements.txt    # Python dependencies
└── main.py             # Main agent script
```

## Deployment on Railway

### 1. Prepare the project
Push this folder to a Git repo or upload to Railway's file connector.

### 2. Set environment variables in Railway dashboard
Go to **Project Settings → Variables** and add:

| Variable | Description | Example |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather | `123456789:AAHb...` |
| `TELEGRAM_CHAT_ID` | Your personal chat ID | `987654321` |
| `POLL_REDDIT` | Seconds between Reddit polls (default: 900 = 15 min) | `900` |
| `POLL_INDIEHACKERS` | Seconds between Indie Hackers polls (default: 1200 = 20 min) | `1200` |
| `POLL_PRODUCTHUNT` | Seconds between Product Hunt polls (default: 900 = 15 min) | `900` |
| `MIN_DELAY` | Minimum seconds between HTTP requests (default: 2.0) | `2.0` |
| `DB_PATH` | Path to SQLite state file (default: /app/state.db) | `/app/state.db` |
| `TELEGRAM_APPROVAL_TIMEOUT` | Max seconds to wait for user approval (default: 300) | `300` |

### 3. Railway will auto-build & run
- Build command: `docker build -t outreach-agent .`
- Run command: `python main.py` (defined in Dockerfile CMD)
- The container runs 24/7, polling sources on your configured intervals

## How It Works

### 1. Source Monitoring (every 15-30 min)
- **Reddit**: Playwright visits r/Supabase, r/vibecoding, r/lovable, r/SaaS, r/webdev, r/sideproject, r/indiehackers → reads new posts, checks title+body for security keywords (RLS, exposed key, hacked, vulnerability, leaked) or personal concern language
- **Indie Hackers**: Playwright scrapes /products?sort=newest → checks for security keywords + revenue signals (MRR, revenue, monthly, SaaS, launch)
- **Product Hunt**: Playwright checks today's launches → checks for security keywords + tech stack mentions (Supabase/Firebase/Lovable/Bolt)

### 2. Lead Qualification
A post is flagged as a lead only if:
- **Personal concern**: Post shows genuine worry about own app's security (phrases: "is my app secure", "my app's security", "worried about") — NOT general discussion
- **Revenue mention**: Fresh SaaS launch mentioning MRR/revenue on Indie Hackers/Product Hunt, or Reddit post with revenue + personal concern
- **Rejected**: 50+ comment threads (saturated), explicit "won't pay" statements, general discussion with no personal stake

### 3. Research Step
Before drafting, if a URL is found in the post body, the agent visits it and notes:
- Is it Supabase-based?
- Is it Firebase-based?
- Does it use Lovable/Bolt?
- Any mention of security concerns on the site

### 4. Reply Generation
Rules followed strictly:
- **Lead with help/insight first**, pitch second
- **Never use em dashes (—) or en dashes (–)** — replaced with periods or "and"/"but"
- **Match thread tone**: grammar, slang, casualness checked against comment length
- **The $99 offer**: "If you're interested, I offer a one-time $99 security check — I'll send a findings doc asynchronously, no calls, no scheduled meetings."
- **Never**: "let's hop on a call" or "book a time" — only written deliverable

### 5. Telegram Approval Flow
1. Agent drafts reply and sends to your Telegram chat
2. Message includes: platform, qualification reason, drafted reply, and commands
3. You reply with one of:
   - `send` — reply is logged as sent, agent moves on
   - `edit: <new text>` — reply is modified and resent for approval
   - `skip` — lead is marked as seen, agent moves on
4. If no response within `TELEGRAM_APPROVAL_TIMEOUT` (default 5 min), the lead is marked as seen and the agent continues

### 6. State Tracking
SQLite database at `/app/state.db` tracks:
- `seen_threads`: All posts already checked (avoids re-scraping)
- `replied_threads`: All posts that had replies sent (avoids duplicate outreach)

## Configuration Notes

- The agent runs as an infinite loop (`while True: ... await asyncio.sleep()`), keeping the VPS/container active 24/7
- Polling intervals are configurable (default: 15-20 min, which is polite and avoids hammering)
- Rate limiting is handled via delays and the natural pacing of the async loop
- If the Playwright selectors fail due to website changes, the agent logs errors and continues to the next cycle
- The Telegram bot only sends messages to your specified chat ID — no public posting occurs without your approval

## Requirements
- Python 3.12+
- Playwright browsers (installed automatically via `pip install` in Docker)
- Telegram bot token and chat ID
- Internet access from the VPS (no firewall blocking the target sites)