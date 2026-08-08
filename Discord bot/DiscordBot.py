import warnings
# Suppress Discord voice warnings before importing libraries
warnings.filterwarnings("ignore", message="PyNaCl is not installed")
warnings.filterwarnings("ignore", message="davey is not installed")

import discord
from discord.ext import commands
from discord.errors import HTTPException
import sqlite3
import requests
from requests.exceptions import RequestException
import json
import os
import re
import time
import signal
import sys
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import config
from auth import AuthManager
import logging
import asyncio
import psutil

# ==========================================
# 0. SETUP & CONFIGURATION
# ==========================================
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Define clean log format
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

# 1. Console Handler (prints to your screen)
console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

# 2. File Handler (saves to bot_activity.log on your disk)
file_handler = logging.FileHandler("bot_activity.log", encoding="utf-8")
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)

# Suppress noisy discord internal library warnings
logging.getLogger('discord').setLevel(logging.ERROR)
logging.getLogger('discord.client').setLevel(logging.ERROR)

CONFIG_FILE = "config.json"
DATABASE_FILE = "jobs.db"

def load_search_config():
    default_config = {"queries": {}}
    if not os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "w") as f:
            json.dump(default_config, f, indent=4)
        return default_config
    with open(CONFIG_FILE, "r") as f:
        try:
            data = json.load(f)
            if not isinstance(data, dict) or "queries" not in data:
                return default_config
            return data
        except:
            return default_config

def save_search_config(data):
    with open(CONFIG_FILE, "w") as f:
        json.dump(data, f, indent=4)

# ==========================================
# 1. DATABASE & CONCURRENCY SYSTEM
# ==========================================
def db_execute(query, params=()):
    connection = sqlite3.connect(DATABASE_FILE, timeout=30.0)
    try:
        cursor = connection.cursor()
        cursor.execute(query, params)
        connection.commit()
        return cursor.fetchall()
    finally:
        connection.close()

def init_db():
    connection = sqlite3.connect(DATABASE_FILE, timeout=30.0)
    try:
        cursor = connection.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, 
                title TEXT, 
                description TEXT, 
                budget TEXT, 
                posted_time TEXT, 
                job_url TEXT,
                is_posted INTEGER
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS posted_jobs (
                job_id TEXT,
                channel_id INTEGER,
                PRIMARY KEY (job_id, channel_id)
            )
        ''')
        try:
            cursor.execute("ALTER TABLE jobs ADD COLUMN first_seen TIMESTAMP")
        except sqlite3.OperationalError:
            pass 
        connection.commit()
    finally:
        connection.close()

def cleanup_old_jobs():
    try:
        connection = sqlite3.connect(DATABASE_FILE, timeout=30.0)
        try:
            cursor = connection.cursor()
            cursor.execute("DELETE FROM jobs WHERE first_seen < datetime('now', '-30 days')")
            cursor.execute("DELETE FROM posted_jobs WHERE job_id NOT IN (SELECT id FROM jobs)")
            connection.commit()
            logger.info("[SYSTEM] Completed database cleanup successfully.")
        finally:
            connection.close()
    except Exception as e:
        logger.error(f"[SYSTEM] Failed to cleanup DB: {e}")

def check_memory_usage():
    process = psutil.Process(os.getpid())
    memory_mb = process.memory_info().rss / 1024 / 1024
    logger.info(f"[SYSTEM] Current memory usage: {memory_mb:.2f} MB")
    if memory_mb > 500:
        logger.warning("High memory usage detected (over 500 MB)!")

# Initialize the database structure cleanly
init_db()

auth_manager = AuthManager()

# ==========================================
# 2. DISCORD BOT SETUP
# ==========================================
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

TOKEN = "MTQ5OTc0MTI4NDg3NTYzMjY2MQ.GeQsp1.WzKg69PRKi-28oXg8TAt00to4C_dNeIRxIdygA"

async def post_job_safely(channel, title, preview_text, thread_text):
    try:
        msg = await channel.send(preview_text)
        
        thread = await msg.create_thread(name=f"Job: {title[:80]}", auto_archive_duration=60)
        
        # High-speed chunk posting without mandatory sleep
        for i in range(0, len(thread_text), 1900):
            await thread.send(thread_text[i:i+1900])
            
        return True
    except HTTPException as e:
        if e.status == 429:
            retry_after = e.response.headers.get('Retry-After', 5)
            logger.warning(f"[DISCORD] Rate limited. Waiting {retry_after} seconds...")
            await asyncio.sleep(float(retry_after))
            return await post_job_safely(channel, title, preview_text, thread_text) 
        else:
            logger.error(f"[DISCORD] Error posting to Discord: {e}")
            return False

# ==========================================
# 3. CONCURRENT SCRAPER MANAGEMENT
# ==========================================
active_scraper_tasks = {}

def sync_scraper_tasks():
    cfg = load_search_config()
    
    # Start background tasks for new queries
    for label, data in cfg["queries"].items():
        if label not in active_scraper_tasks:
            logger.info(f"[SYSTEM] Starting parallel category scraper for: '{label}'")
            task = bot.loop.create_task(run_single_category_scraper(label, data))
            active_scraper_tasks[label] = task
            
    # Stop background tasks for removed queries
    removed_labels = []
    for label in active_scraper_tasks:
        if label not in cfg["queries"]:
            logger.info(f"[SYSTEM] Cancelling parallel category scraper for: '{label}'")
            active_scraper_tasks[label].cancel()
            removed_labels.append(label)
            
    for label in removed_labels:
        del active_scraper_tasks[label]

# ==========================================
# 4. COMMANDS
# ==========================================
@bot.command()
@commands.has_permissions(manage_channels=True)
async def find(ctx, label: str):
    label = label.lower()
    cfg = load_search_config()
    
    if label in cfg["queries"]:
        await ctx.send(f"🔍 Already tracking **{label}**. Searching for new jobs...")
        return
        
    guild = ctx.guild
    channel_name = f"jobs-{label.replace(' ', '-')}"
    
    existing_channel = discord.utils.get(guild.text_channels, name=channel_name)
    
    if existing_channel:
        new_channel = existing_channel
        if label == "all":
            await ctx.send(f"✅ Resuming search in {new_channel.mention}. Searching **ALL** latest jobs...")
        else:
            await ctx.send(f"✅ Resuming search in {new_channel.mention}. Searching **{label}** jobs...")
    else:
        new_channel = await guild.create_text_channel(name=channel_name)
        if label == "all":
            await ctx.send(f"✅ Created {new_channel.mention}. Searching **ALL** latest jobs...")
        else:
            await ctx.send(f"✅ Created {new_channel.mention}. Searching **{label}** jobs...")
            
    # Auto-generate search query dict without 'url'
    cfg["queries"][label] = {
        "query": label,
        "channel_id": new_channel.id
    }
    save_search_config(cfg)
    sync_scraper_tasks()

@bot.command()
@commands.has_permissions(manage_channels=True)
async def stop(ctx, label: str):
    label = label.lower()
    cfg = load_search_config()
    if label not in cfg["queries"]:
        await ctx.send(f"❓ No tracking found for label: **{label}**")
        return
    
    del cfg["queries"][label]
    save_search_config(cfg)
    sync_scraper_tasks()
    
    logger.info(f"[COMMAND] Stopped tracking '{label}' (Channel was not deleted)")
    await ctx.send(f"🛑 Stopped searching for **{label}** jobs! (The channel has been kept)")

# ==========================================
# 5. API & SCRAPING LOGIC
# ==========================================
def fetch_jobs_with_retry(session, url, headers, json_payload, max_retries=3):
    for attempt in range(max_retries):
        try:
            response = session.post(url, headers=headers, json=json_payload, timeout=30)
            response.raise_for_status() 
            return response
        except RequestException as e:
            logger.warning(f"[NETWORK] Attempt {attempt + 1} failed: {e}")
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt) 
            else:
                logger.error("[NETWORK] Max retries reached. Skipping this cycle.")
                return None

def fetch_full_job_details(session, headers, ciphertext):
    # Direct GraphQL Query: 100% bypasses Cloudflare blocking and slow HTML timeouts (takes under 0.2s)
    # Aligns perfectly with the schema tested in schema_test.py
    url_api = "https://www.upwork.com/api/graphql/v1?alias=jobDetails"
    query = {
        "query": """
        query jobDetails($ciphertext: String!) {
            job(ciphertext: $ciphertext) {
                description
                tier
                type
                engagementDuration
                proposalsTier
                clientActivity {
                    lastClientActivity
                    totalInterviewing
                    totalInvitedToInterview
                    totalUnansweredInvites
                    interviewersTotal
                    invitationsSentTotal
                    invitationsUnansweredTotal
                    lastBuyerActivity
                }
                client {
                    location { country city }
                    totalSpent
                    paymentVerificationStatus
                    jobsPosted
                    hireRate
                    memberSince
                    totalHires
                    activeContractCount
                    totalHours
                    totalHoursBilled
                }
            }
        }
        """,
        "variables": {"ciphertext": ciphertext}
    }
    try:
        res = fetch_jobs_with_retry(session, url_api, headers, query, max_retries=2)
        if res and res.status_code == 200:
            data = res.json()
            if "data" in data and "job" in data["data"] and data["data"]["job"]:
                return {"job": data["data"]["job"]}
    except Exception as e:
        logger.error(f"[API ERROR] Failed to fetch GraphQL jobDetail: {e}")
    return {}

# ==========================================
# 6. CONCURRENT SCAPING LOOP FOR SINGLE CATEGORY
# ==========================================
async def run_single_category_scraper(label, data):
    while True:
        try:
            cfg = load_search_config()
            if label not in cfg["queries"]:
                break
                
            query_data = cfg["queries"][label]
            if isinstance(query_data, dict):
                channel_id = query_data.get("channel_id")
                search_term = query_data.get("query", label)
            else:
                channel_id = query_data
                search_term = label
                
            channel = bot.get_channel(channel_id)
            if not channel:
                await asyncio.sleep(20)
                continue

            check_memory_usage()

            if auth_manager.should_refresh():
                await asyncio.to_thread(auth_manager.refresh_tokens)
                
            session = requests.Session()
            session.cookies.update(auth_manager.cookies)
            headers = config.HEADERS.copy()
            headers['user-agent'] = auth_manager.user_agent
            if auth_manager.auth_token:
                headers['authorization'] = f"Bearer {auth_manager.auth_token}"

            strict_label = "" if label == "all" else f'"{search_term}"'
            logger.info(f"[SCRAPER] [{label.upper()}] Fetching latest jobs...")
            
            SEARCH_QUERY = {
                "query": """
                query VisitorJobSearch($requestVariables: VisitorJobSearchV1Request!) {
                  search { universalSearchNuxt { visitorJobSearchV1(request: $requestVariables) {
                    results { id title description
                      jobTile { 
                        job { 
                          id ciphertext: cipherText 
                          fixedPriceAmount { amount } 
                          hourlyBudgetMax hourlyBudgetMin 
                        } 
                      }
                    }
                  } } }
                }
                """,
                "variables": {"requestVariables": {"userQuery": strict_label, "sort": "recency", "paging": {"offset": 0, "count": 50}}}
            }

            resp = await asyncio.to_thread(
                fetch_jobs_with_retry, 
                session, 
                "https://www.upwork.com/api/graphql/v1?alias=visitorJobSearch", 
                headers, 
                SEARCH_QUERY
            )
            
            if resp and resp.status_code == 200:
                data = resp.json()
                results = data.get('data', {}).get('search', {}).get('universalSearchNuxt', {}).get('visitorJobSearchV1', {}).get('results', [])
                
                logger.info(f"[SCRAPER] [{label.upper()}] Upwork returned {len(results)} jobs.")
                
                matched_count = 0
                posted_this_round = 0
                for job in results:
                    if label not in active_scraper_tasks:
                        break
                        
                    if label != "all":
                        title_text = job.get('title', '').lower()
                        keyword = search_term.lower()
                        if keyword not in title_text:
                            continue 
                    
                    matched_count += 1
                    ji = job.get('jobTile', {}).get('job', {})
                    if not ji: continue
                    
                    job_id = job['id']
                    job_url = f"https://www.upwork.com/jobs/{ji['ciphertext']}"
                    
                    # Thread-safe database check
                    posted_row = db_execute(
                        "SELECT 1 FROM posted_jobs WHERE job_id = ? AND channel_id = ?", 
                        (job_id, channel_id)
                    )

                    if posted_row:
                        continue
                        
                    # Speed Limit: Max 5 new posts per loop cycle to prevent locking other tasks
                    if posted_this_round >= 5:
                        continue
                        
                    job_exists = db_execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,))
                    if not job_exists:
                        try:
                            db_execute(
                                "INSERT INTO jobs (id, title, description, job_url, is_posted, first_seen) VALUES (?, ?, ?, ?, 0, ?)",
                                (job_id, job['title'], job.get('description', ''), job_url, datetime.now().isoformat())
                            )
                        except sqlite3.IntegrityError:
                            pass
                    
                    # Fetching full details using our direct-GraphQL API 
                    full_details = await asyncio.to_thread(fetch_full_job_details, session, headers, ji['ciphertext'])
                    
                    job_data = full_details.get('job', {}) or {}
                    final_desc = job_data.get('description') or job.get('description', 'No description provided.')
                    preview_desc = final_desc[:250] + "..." if len(final_desc) > 250 else final_desc
                    
                    level = job_data.get('tier', 'Not specified')
                    proposals = job_data.get('proposalsTier', 'Less than 5')
                    
                    # Parsing Client Activity details
                    activity = job_data.get('clientActivity', {}) or {}
                    interviewing = activity.get('totalInterviewing') or activity.get('interviewersTotal') or '0'
                    invites_sent = activity.get('totalInvitedToInterview') or activity.get('invitationsSentTotal') or '0'
                    unanswered_invites = activity.get('totalUnansweredInvites') or activity.get('invitationsUnansweredTotal') or '0'
                    
                    # Parsing Client profile details
                    client_data = job_data.get('client', {}) or {}
                    payment = "Verified" if client_data.get('paymentVerificationStatus') == "VERIFIED" else "Unverified"
                    country = client_data.get('location', {}).get('country', 'Unknown')
                    city = client_data.get('location', {}).get('city', '')
                    
                    location_str = f"{country}, {city}" if city else country
                    
                    raw_spent = client_data.get('totalSpent', 0)
                    try:
                        spent_val = float(raw_spent)
                        if spent_val >= 1000000:
                            spent_formatted = f"${spent_val/1000000:.1f}M"
                        elif spent_val >= 1000:
                            spent_formatted = f"${spent_val/1000:.0f}K"
                        else:
                            spent_formatted = f"${spent_val:.0f}"
                    except Exception:
                        spent_formatted = f"${raw_spent}"

                    member_since = client_data.get('memberSince', 'N/A')
                    if member_since and member_since != 'N/A':
                        try:
                            dt = datetime.fromisoformat(member_since.replace('Z', '+00:00'))
                            member_since = dt.strftime("%b %d, %Y")
                        except Exception:
                            pass
                            
                    jobs_posted = client_data.get('jobsPosted', '0')
                    hire_rate = client_data.get('hireRate', '0')
                    total_hires = client_data.get('totalHires', '0')
                    active_hires = client_data.get('activeContractCount', '0')
                    raw_hours = client_data.get('totalHours', '0')
                    
                    try:
                        hours_val = float(raw_hours)
                        hours_formatted = f"{hours_val:,.0f}" if hours_val >= 1000 else f"{hours_val:.0f}"
                    except Exception:
                        hours_formatted = str(raw_hours)

                    extended_budget = job_data.get('extendedBudgetInfo', {}) or {}
                    h_min = extended_budget.get('hourlyBudgetMin')
                    h_max = extended_budget.get('hourlyBudgetMax')
                    
                    budget = "N/A"
                    if ji.get('fixedPriceAmount'): 
                        budget = f"${ji['fixedPriceAmount']['amount']} Fixed"
                    elif h_min is not None or h_max is not None:
                        if h_min is not None and h_max is not None:
                            budget = f"${h_min:.2f} - ${h_max:.2f} /hr"
                        elif h_max is not None:
                            budget = f"Up to ${h_max:.2f} /hr"
                        else:
                            budget = f"From ${h_min:.2f} /hr"
                    elif ji.get('hourlyBudgetMax'): 
                        budget = f"${ji.get('hourlyBudgetMin',0)}-${ji['hourlyBudgetMax']} /hr"

                    detected_time = datetime.now().strftime("%H:%M")
                    
                    preview_message = (
                        f"**Title:** {job['title']}\n"
                        f"**Posted:** Just now\n"
                        f"**Budget/Rate:** {budget}\n"
                        f"**Level:** {level}\n"
                        f"**Time:** {detected_time}\n"
                        f"**Proposals:** {proposals}\n"
                        f"**Client Info:** {payment}, {country}, {spent_formatted} spent\n"
                        f"\n{preview_desc}\n\n"
                        f"[Apply Here]({job_url})"
                    )
                    
                    thread_message = (
                        f"**Full Job Description**:\n"
                        f"{final_desc}\n\n"
                        f"**Activity on this job**:\n"
                        f"- Proposals: {proposals}\n"
                        f"- Interviewing: {interviewing}\n"
                        f"- Invites sent: {invites_sent}\n"
                        f"- Unanswered invites: {unanswered_invites}\n\n"
                        f"**About the client**:\n"
                        f"- Member since: {member_since}\n"
                        f"- Location: {location_str}\n"
                        f"- Jobs Posted: {jobs_posted}\n"
                        f"- Hire Rate: {hire_rate}%\n"
                        f"- Total Spent: {spent_formatted} spent\n"
                        f"- Hires: {total_hires} hires, {active_hires} active\n"
                        f"- Hours: {hours_formatted} hours\n\n"
                        f"**Job Details**:\n"
                        f"- Title: {job['title']}\n"
                        f"- Budget/Rate: {budget}\n"
                        f"- Experience Level: {level}\n"
                        f"- Time: {detected_time}\n\n"
                        f"**Title:** {job['title']}\n"
                        f"**Posted:** Just now\n"
                        f"**Budget/Rate:** {budget}\n"
                        f"**Time:** {detected_time}\n"
                        f"**Client Info:** {payment}, {country}, {spent_formatted} spent\n\n"
                        f"[Apply on Upwork]({job_url})"
                    )
                    
                    success = await post_job_safely(channel, job['title'], preview_message, thread_message)
                    
                    if success:
                        db_execute(
                            "INSERT OR IGNORE INTO posted_jobs (job_id, channel_id) VALUES (?, ?)", 
                            (job_id, channel_id)
                        )
                        posted_this_round += 1
                        logger.info(f"[POSTED] [{label.upper()}] Posted: {job['title']}")
                
                logger.info(f"[SCRAPER] [{label.upper()}] Finished round. Matched {matched_count} | Skipped {len(results) - matched_count}")
            
            elif resp is None:
                logger.warning(f"[SYSTEM] [{label.upper()}] Cloudflare block detected.")
                auth_manager.token_timestamp = None 
                
        except asyncio.CancelledError:
            logger.info(f"[SYSTEM] Scraper task for '{label}' cancelled successfully.")
            break
        except Exception as e:
            logger.error(f"[LOOP ERROR] [{label.upper()}]: {e}")

        # Sleep interval changed to 30 seconds for lightning-fast scraping
        await asyncio.sleep(30)

# ==========================================
# 7. STARTUP & EVENTS
# ==========================================
@bot.event
async def on_ready():
    logger.info(f"[SYSTEM] Bot logged in as {bot.user}")
    load_search_config()
    cleanup_old_jobs() 
    
    logger.info("[SYSTEM] Launching background thread for authentication...")
    await asyncio.to_thread(auth_manager.refresh_tokens)
    
    logger.info("[SYSTEM] Synchronizing scraper tasks...")
    sync_scraper_tasks()

# ==========================================
# 8. GRACEFUL SHUTDOWN SIGNAL HANDLING
# ==========================================
def signal_handler(sig, frame):
    logger.info("[SYSTEM] Shutdown signal received. Closing bot connections gracefully...")
    try:
        loop = bot.loop
        if loop.is_running():
            loop.create_task(bot.close())
        else:
            asyncio.run(bot.close())
    except Exception:
        pass
    sys.exit(0)

# Register interrupt signals
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

bot.run(TOKEN)
