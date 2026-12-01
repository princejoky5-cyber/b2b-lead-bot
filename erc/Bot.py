import csv
import html as html_lib
import os
import re
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ==========================================
# 1. Configuration (Environment Variables)
# ==========================================
BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

DEFAULT_MODE = "real"  # "real" (Strict Real Only)
DEFAULT_ROLE = "all"   # "all", "ceo", "founder", "marketing", "sales"
DEFAULT_MIN_CONFIDENCE = 75

USER_PREFS = {}  # {chat_id: {"mode": ..., "role": ...}}
HTTP_SESSION = requests.Session()

# ==========================================
# 2. Health Check Server & Keep-Alive Loop
# ==========================================
LAST_HEARTBEAT = time.time()


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"B2B Lead Generation Bot is active and running!")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        print(f"[HealthServer] Listening on port {port}")
    except Exception as e:
        print(f"[HealthServer] Warning: {e}")


def keep_alive_loop(interval_seconds=5):
    """Updates the background heartbeat timestamp every 5 seconds."""
    global LAST_HEARTBEAT
    while True:
        try:
            LAST_HEARTBEAT = time.time()
        except Exception as e:
            print(f"[KeepAlive] Error: {e}")
        time.sleep(interval_seconds)


# ==========================================
# 3. User Preferences & Telegram API Helpers
# ==========================================
def get_user_pref(chat_id):
    if chat_id not in USER_PREFS:
        USER_PREFS[chat_id] = {
            "mode": DEFAULT_MODE,
            "role": DEFAULT_ROLE,
        }
    return USER_PREFS[chat_id]


def send_message(chat_id, text, parse_mode=None):
    url = f"{TELEGRAM_API_BASE}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = HTTP_SESSION.post(url, json=payload, timeout=15)
        return resp.ok
    except Exception as e:
        print(f"[Telegram] send_message error: {e}")
        return False


def send_document(chat_id, file_path, caption=""):
    url = f"{TELEGRAM_API_BASE}/sendDocument"
    try:
        with open(file_path, "rb") as f:
            files = {"document": (os.path.basename(file_path), f, "text/csv")}
            data = {"chat_id": chat_id, "caption": caption[:1024]}
            resp = HTTP_SESSION.post(url, data=data, files=files, timeout=25)
            return resp.ok
    except Exception as e:
        print(f"[Telegram] send_document error: {e}")
        return False


# ==========================================
# 4. Input Parsing, Cleaning & Strict Lead Filtering
# ==========================================
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"(?:\+?\d[\d\s\-().]{7,}\d)")

BLOCKED_PREFIXES = (
    "noreply@",
    "no-reply@",
    "donotreply@",
    "do-not-reply@",
    "mailer-daemon@",
    "postmaster@",
    "abuse@",
    "privacy@",
    "security@",
    "webmaster@",
    "hostmaster@",
)

JUNK_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "sentry.io",
    "wixpress.com",
    "email.com",
    "test.com",
    "localhost",
    "qq.com",
    "163.com",
)


def parse_target_urls(raw_text):
    """Parses multiple websites/domains separated by newlines, commas, or spaces."""
    tokens = re.split(r"[\r\n,;]+", raw_text)
    urls = []
    seen = set()

    for token in tokens:
        part = token.strip()
        if not part:
            continue
        for sub in part.split():
            cleaned = sub.strip("<>\"'[]()")
            if not cleaned:
                continue
            if not cleaned.startswith(("http://", "https://")):
                cleaned = "https://" + cleaned
            parsed = urlparse(cleaned)
            host = (parsed.netloc or "").lower()
            if host.startswith("www."):
                host = host[4:]
            if not host or "." not in host or " " in host:
                continue
            normalized = f"{parsed.scheme}://{host}{parsed.path if parsed.path and parsed.path != '/' else ''}"
            if normalized not in seen:
                seen.add(normalized)
                urls.append(normalized)

    return urls


def extract_domain(url):
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def clean_email_candidate(raw_email):
    if not raw_email:
        return ""
    text = html_lib.unescape(str(raw_email))
    text = re.sub(r"\\u[0-9a-fA-F]{4}", "", text)
    text = re.sub(r"u003[eEaA]", "", text)
    text = re.sub(r"[\r\n\t\s]+", "", text).lower()
    text = text.strip("<>\"'`.,;:!?()[]{}/\\")

    if "@" not in text:
        return ""
    local_part, domain_part = text.split("@", 1)
    local_part = re.sub(r"^[^a-z0-9]+", "", local_part)
    domain_part = re.sub(r"[^a-z0-9.-]+$", "", domain_part)

    candidate = f"{local_part}@{domain_part}"
    if not EMAIL_REGEX.fullmatch(candidate):
        return ""
    return candidate


def is_valid_real_email(email, target_domain=""):
    if not email:
        return False
    if any(email.endswith("@" + d) for d in JUNK_DOMAINS):
        return False
    if email.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")):
        return False
    if email.startswith(BLOCKED_PREFIXES):
        return False
    if target_domain and not (email.endswith("@" + target_domain) or email.endswith("." + target_domain)):
        return False
    return True


def guess_company_name(soup, domain):
    if soup and soup.title and soup.title.string:
        title = re.sub(r"\s+", " ", soup.title.string).strip()
        for sep in ["|", "-", "–", "—", ":"]:
            if sep in title:
                part = title.split(sep)[0].strip()
                if 2 <= len(part) <= 60:
                    return part
        if 2 <= len(title) <= 60:
            return title
    base = domain.split(".")[0]
    return base.replace("-", " ").replace("_", " ").title()


def fetch_page(url, timeout=8):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    resp = HTTP_SESSION.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return resp.text


def infer_role_and_confidence(email):
    prefix = email.split("@")[0].lower()
    if any(w in prefix for w in ("ceo", "chief")):
        return "CEO", 92
    if any(w in prefix for w in ("founder", "co-founder", "cofounder", "owner")):
        return "Founder", 92
    if any(w in prefix for w in ("marketing", "mkt", "pr", "growth", "media")):
        return "Marketing", 88
    if any(w in prefix for w in ("sales", "biz", "business", "bd", "deal")):
        return "Sales", 88
    return "General / Contact", 85


def scrape_single_website(target_url, role="all"):
    leads = []
    seen_emails = set()

    html = fetch_page(target_url, timeout=8)
    soup = BeautifulSoup(html, "html.parser")
    domain = extract_domain(target_url)
    company = guess_company_name(soup, domain)

    pages_to_scan = [target_url]
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        full_url = urljoin(target_url, href)
        if extract_domain(full_url) == domain:
            if any(
                k in full_url.lower()
                for k in ("contact", "about", "team", "leadership", "company", "careers")
            ):
                if full_url not in pages_to_scan and len(pages_to_scan) < 4:
                    pages_to_scan.append(full_url)

    found_emails = set()
    found_phones = set()

    for page_url in pages_to_scan:
        try:
            page_html = html if page_url == target_url else fetch_page(page_url, timeout=5)
        except Exception:
            continue

        page_soup = BeautifulSoup(page_html, "html.parser")

        for mailto in page_soup.find_all("a", href=True):
            href_val = mailto["href"]
            if href_val.lower().startswith("mailto:"):
                raw_mail = href_val.split(":", 1)[1].split("?")[0].strip()
                cleaned = clean_email_candidate(raw_mail)
                if is_valid_real_email(cleaned, domain):
                    found_emails.add(cleaned)

        for m in EMAIL_REGEX.findall(page_html):
            cleaned = clean_email_candidate(m)
            if is_valid_real_email(cleaned, domain):
                found_emails.add(cleaned)

        text_only = page_soup.get_text(" ", strip=True)
        for m in EMAIL_REGEX.findall(text_only):
            cleaned = clean_email_candidate(m)
            if is_valid_real_email(cleaned, domain):
                found_emails.add(cleaned)

        for p in PHONE_REGEX.findall(text_only):
            cleaned_phone = re.sub(r"\s+", " ", p).strip()
            digits_only = re.sub(r"\D", "", cleaned_phone)
            if 8 <= len(digits_only) <= 15:
                found_phones.add(cleaned_phone)

    primary_phone = next(iter(sorted(found_phones)), "")

    for em in sorted(found_emails):
        if em in seen_emails:
            continue

        inferred_role, confidence = infer_role_and_confidence(em)
        if confidence < DEFAULT_MIN_CONFIDENCE:
            continue
        if role != "all" and inferred_role.lower() != role.lower():
            continue

        seen_emails.add(em)
        leads.append(
            {
                "Company": company,
                "Domain": domain,
                "Role": inferred_role,
                "Email": em,
                "Phone": primary_phone,
                "Source": "Real (Scraped)",
                "Confidence": confidence,
            }
        )

    return domain, leads


def create_csv_report(leads, label="batch"):
    safe_label = re.sub(r"[^a-zA-Z0-9._-]+", "_", label)[:40]
    fd, path = tempfile.mkstemp(prefix=f"leads_{safe_label}_", suffix=".csv")
    os.close(fd)
    fieldnames = [
        "Company",
        "Domain",
        "Role",
        "Email",
        "Phone",
        "Source",
        "Confidence",
    ]
    with open(path, "w", newline="", encoding="utf-8-sig") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        for row in leads:
            writer.writerow(row)
    return path


# ==========================================
# 5. Telegram Command & Message Handler
# ==========================================
def handle_update(update):
    message = update.get("message") or update.get("edited_message")
    if not message:
        return

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return

    pref = get_user_pref(chat_id)

    if text.startswith("/start") or text.startswith("/help"):
        help_text = (
            "🤖 B2B Lead Generation Bot (Strict Real Leads) is active!\n\n"
            "Send one or multiple websites/domains (separated by newlines, commas, or spaces) — "
            "the bot will scan them and generate a CSV report of verified real leads.\n\n"
            "Available Commands:\n"
            "• /mode real — Filter strictly for real scraped leads (Default)\n"
            "• /role all | /role ceo | /role founder | /role marketing | /role sales\n"
            "• /status — View current settings and service heartbeat"
        )
        send_message(chat_id, help_text)
        return

    if text.startswith("/status"):
        uptime_sec = int(time.time() - LAST_HEARTBEAT)
        status_text = (
            "📊 Current Status:\n"
            f"• Filter Mode: {pref['mode']} (Strict Real Only)\n"
            f"• Role Filter: {pref['role']}\n"
            f"• Keep-Alive Loop: Active (5s interval, last beat: {uptime_sec}s ago)"
        )
        send_message(chat_id, status_text)
        return

    if text.startswith("/mode"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in ("real", "all"):
            send_message(chat_id, "Usage: /mode real (Strict real leads only)")
            return
        pref["mode"] = "real"
        send_message(chat_id, "✅ Mode updated: real (Strict real leads only)")
        return

    if text.startswith("/role"):
        parts = text.split(maxsplit=1)
        valid_roles = ("all", "ceo", "founder", "marketing", "sales")
        if len(parts) < 2 or parts[1].strip().lower() not in valid_roles:
            send_message(
                chat_id,
                "Usage: /role all | /role ceo | /role founder | /role marketing | /role sales",
            )
            return
        new_role = parts[1].strip().lower()
        pref["role"] = new_role
        send_message(chat_id, f"✅ Role filter updated: {new_role}")
        return

    target_urls = parse_target_urls(text)
    if not target_urls:
        send_message(
            chat_id,
            "⚠️ Please enter one or more valid websites/domains (e.g., stripe.com) or type /help.",
        )
        return

    send_message(
        chat_id,
        f"🔎 Scanning {len(target_urls)} website(s)/domain(s)...\n"
        f"Mode: real (Strict) | Role: {pref['role']}",
    )

    all_leads = []
    scanned_domains = []
    failed_domains = []

    for idx, target_url in enumerate(target_urls, start=1):
        domain = extract_domain(target_url)
        try:
            _, site_leads = scrape_single_website(target_url, role=pref["role"])
            scanned_domains.append(domain)
            all_leads.extend(site_leads)
        except requests.RequestException as e:
            failed_domains.append(f"{domain} ({e})")
        except Exception as e:
            print(f"[ScrapeError:{domain}] {e}")
            failed_domains.append(f"{domain} (Error)")

        if idx < len(target_urls):
            time.sleep(0.5)

    if not all_leads:
        msg = (
            f"❌ Scanned {len(target_urls)} domain(s), but no real leads matched "
            f"your current filter (real/{pref['role']})."
        )
        if failed_domains:
            msg += "\n\nCould not access:\n• " + "\n• ".join(failed_domains[:5])
        send_message(chat_id, msg)
        return

    csv_path = None
    try:
        label = scanned_domains[0] if len(scanned_domains) == 1 else f"batch_{len(scanned_domains)}_sites"
        csv_path = create_csv_report(all_leads, label=label)

        summary_lines = [
            f"✅ Completed! Scanned domains: {len(scanned_domains)}/{len(target_urls)}",
            f"Total Real Leads Found: {len(all_leads)} | Role: {pref['role']}\n",
        ]
        for item in all_leads[:10]:
            summary_lines.append(
                f"• [{item['Domain']}] {item['Role']} — {item['Email']} [{item['Source']}]"
            )
        if len(all_leads) > 10:
            summary_lines.append(f"...and {len(all_leads) - 10} more leads included in the CSV file.")
        if failed_domains:
            summary_lines.append("\n⚠️ Skipped domains: " + ", ".join(failed_domains[:5]))

        send_message(chat_id, "\n".join(summary_lines))
        caption_domain = scanned_domains[0] if len(scanned_domains) == 1 else f"{len(scanned_domains)} domains"
        send_document(chat_id, csv_path, caption=f"Real leads report for {caption_domain}")
    finally:
        if csv_path and os.path.exists(csv_path):
            try:
                os.remove(csv_path)
            except Exception:
                pass


# ==========================================
# 6. Main Loop (Crash-Proof Polling + 5s Heartbeat)
# ==========================================
def run_bot():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN is missing. Please set BOT_TOKEN in your environment variables.")
        return

    start_health_server()
    keeper_thread = threading.Thread(target=keep_alive_loop, args=(5,), daemon=True)
    keeper_thread.start()

    print("B2B Lead Generation Bot is running...")
    offset = None

    while True:
        try:
            params = {"timeout": 20}
            if offset is not None:
                params["offset"] = offset

            resp = HTTP_SESSION.get(
                f"{TELEGRAM_API_BASE}/getUpdates", params=params, timeout=28
            )
            if not resp.ok:
                print(f"[Polling] HTTP {resp.status_code}: {resp.text[:200]}")
                time.sleep(3)
                continue

            data = resp.json()
            if not data.get("ok"):
                print(f"[Polling] Telegram API not ok: {data}")
                time.sleep(3)
                continue

            for update in data.get("result", []):
                update_id = update.get("update_id")
                if update_id is not None:
                    offset = update_id + 1
                try:
                    handle_update(update)
                except Exception as handler_err:
                    print(f"[HandlerError] {handler_err}")

        except requests.exceptions.RequestException as net_err:
            print(f"[NetworkError] {net_err}")
            time.sleep(3)
        except Exception as loop_err:
            print(f"[LoopError] {loop_err}")
            time.sleep(3)


if __name__ == "__main__":
    run_bot()
