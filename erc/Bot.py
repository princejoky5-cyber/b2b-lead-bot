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
# ১. কনফিগারেশন (Environment Variable)
# ==========================================
BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

DEFAULT_MODE = "real"  # "real" অথবা "all"
DEFAULT_ROLE = "all"  # "all", "ceo", "founder", "marketing", "sales"
DEFAULT_MIN_CONFIDENCE = 75
WEEK_SECONDS = 7 * 24 * 60 * 60

USER_PREFS = {}  # {chat_id: {"mode": ..., "role": ..., "history": [{"ts": ..., "domain": ..., "leads": ...}]}}

# ==========================================
# ২. Render Web Service Health Check ও ৫ সেকেন্ড Keep-Alive
# ==========================================
LAST_HEARTBEAT = time.time()


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"B2B Lead Generation Bot is running!")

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
    """প্রতি ৫ সেকেন্ড পর পর ব্যাকগ্রাউন্ড হার্টবিট আপডেট রাখে"""
    global LAST_HEARTBEAT
    while True:
        try:
            LAST_HEARTBEAT = time.time()
        except Exception as e:
            print(f"[KeepAlive] Error: {e}")
        time.sleep(interval_seconds)


# ==========================================
# ৩. ইউজার প্রেফারেন্স, সাপ্তাহিক হিস্ট্রি ও টেলিগ্রাম API হেল্পার
# ==========================================
def get_user_pref(chat_id):
    if chat_id not in USER_PREFS:
        USER_PREFS[chat_id] = {
            "mode": DEFAULT_MODE,
            "role": DEFAULT_ROLE,
            "history": [],
        }
    return USER_PREFS[chat_id]


def prune_and_get_weekly_entries(pref):
    cutoff = time.time() - WEEK_SECONDS
    pref["history"] = [item for item in pref.get("history", []) if item.get("ts", 0) >= cutoff]
    return pref["history"]


def record_weekly_scan(pref, domain, lead_count):
    prune_and_get_weekly_entries(pref)
    pref["history"].append(
        {
            "ts": time.time(),
            "domain": domain,
            "leads": lead_count,
        }
    )


def send_message(chat_id, text, parse_mode=None):
    url = f"{TELEGRAM_API_BASE}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = requests.post(url, json=payload, timeout=20)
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
            resp = requests.post(url, data=data, files=files, timeout=30)
            return resp.ok
    except Exception as e:
        print(f"[Telegram] send_document error: {e}")
        return False


# ==========================================
# ৪. ইনপুট পার্সিং, ক্লিনিং ও স্ট্রিক্ট লিড ফিল্টার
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
    """একসাথে একাধিক লাইন, কমা বা স্পেসে দেওয়া ওয়েবসাইট/ডোমেইনগুলো আলাদা করে"""
    tokens = re.split(r"[\r\n,;]+", raw_text)
    urls = []
    seen = set()

    for token in tokens:
        part = token.strip()
        if not part:
            continue
        # এক লাইনে একাধিক ডোমেইন থাকলে স্পেস দিয়েও আলাদা করা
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

    # প্রিফিক্সে লেগে থাকা অদ্ভুত শব্দ বা চিহ্ন আলাদা করা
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


def fetch_page(url, timeout=12):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }
    resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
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

    html = fetch_page(target_url)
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
                if full_url not in pages_to_scan and len(pages_to_scan) < 5:
                    pages_to_scan.append(full_url)

    found_emails = set()
    found_phones = set()

    for page_url in pages_to_scan:
        try:
            page_html = html if page_url == target_url else fetch_page(page_url, timeout=8)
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
# ৫. টেলিগ্রাম কমান্ড ও মেসেজ হ্যান্ডলার
# ==========================================
def format_weekly_summary(pref):
    entries = prune_and_get_weekly_entries(pref)
    total_projects = len(entries)
    total_real_leads = sum(item.get("leads", 0) for item in entries)
    recent_domains = list(dict.fromkeys(item.get("domain", "") for item in reversed(entries)))[:8]

    lines = [
        "📅 গত ৭ দিনের (সাপ্তাহিক) প্রজেক্ট রিপোর্ট:",
        f"• মোট স্ক্যান করা প্রজেক্ট/ডোমেইন: {total_projects}",
        f"• মোট আসল লিড সংগৃহীত: {total_real_leads}",
    ]
    if recent_domains:
        lines.append("• সাম্প্রতিক প্রজেক্টসমূহ: " + ", ".join(recent_domains))
    return "\n".join(lines)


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
            "🤖 B2B Lead Generation Bot (Strict Real Leads) চালু আছে!\n\n"
            "একটি অথবা একসাথে নিচে নিচে অনেকগুলো ওয়েবসাইট/ডোমেইন পাঠান — "
            "বট সবগুলো স্ক্যান করে শুধু আসল (Real) লিডের CSV রিপোর্ট পাঠাবে।\n\n"
            "কমান্ডসমূহ:\n"
            "• /week — গত ৭ দিনের প্রজেক্ট ও লিড সামারি দেখুন\n"
            "• /resetweek — সাপ্তাহিক প্রজেক্ট কাউন্টার রিসেট করুন\n"
            "• /mode real — শুধু আসল (Real) লিড ফিল্টার (ডিফল্ট)\n"
            "• /role all | /role ceo | /role founder | /role marketing | /role sales\n"
            "• /status — বর্তমান সেটিংস ও সাপ্তাহিক স্ট্যাটাস দেখুন"
        )
        send_message(chat_id, help_text)
        return

    if text.startswith("/week"):
        send_message(chat_id, format_weekly_summary(pref))
        return

    if text.startswith("/resetweek"):
        pref["history"] = []
        send_message(chat_id, "✅ সাপ্তাহিক প্রজেক্ট হিস্ট্রি রিসেট করা হয়েছে।")
        return

    if text.startswith("/status"):
        uptime_sec = int(time.time() - LAST_HEARTBEAT)
        entries = prune_and_get_weekly_entries(pref)
        total_real_leads = sum(item.get("leads", 0) for item in entries)
        status_text = (
            "📊 বর্তমান স্ট্যাটাস:\n"
            f"• Filter Mode: {pref['mode']} (Strict Real Only)\n"
            f"• Role Filter: {pref['role']}\n"
            f"• এই সপ্তাহের প্রজেক্ট: {len(entries)}টি (মোট আসল লিড: {total_real_leads})\n"
            f"• Keep-Alive Loop: সচল (প্রতি ৫ সেকেন্ড, last beat: {uptime_sec}s ago)"
        )
        send_message(chat_id, status_text)
        return

    if text.startswith("/mode"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in ("real", "all"):
            send_message(chat_id, "ব্যবহার: /mode real (শুধু আসল লিড)")
            return
        new_mode = parts[1].strip().lower()
        if new_mode == "all":
            pref["mode"] = "real"
            send_message(
                chat_id,
                "⚠️ Strict Real-Only নীতি অনুযায়ী অনুমানভিত্তিক লিড বন্ধ রাখা হয়েছে। Mode: real",
            )
        else:
            pref["mode"] = "real"
            send_message(chat_id, "✅ Mode আপডেট হয়েছে: real (শুধু আসল লিড)")
        return

    if text.startswith("/role"):
        parts = text.split(maxsplit=1)
        valid_roles = ("all", "ceo", "founder", "marketing", "sales")
        if len(parts) < 2 or parts[1].strip().lower() not in valid_roles:
            send_message(
                chat_id,
                "ব্যবহার: /role all | /role ceo | /role founder | /role marketing | /role sales",
            )
            return
        new_role = parts[1].strip().lower()
        pref["role"] = new_role
        send_message(chat_id, f"✅ Role ফিল্টার আপডেট হয়েছে: {new_role}")
        return

    target_urls = parse_target_urls(text)
    if not target_urls:
        send_message(
            chat_id,
            "⚠️ অনুগ্রহ করে একটি বা একাধিক সঠিক ওয়েবসাইট/ডোমেইন দিন (যেমন: stripe.com) অথবা /help লিখুন।",
        )
        return

    send_message(
        chat_id,
        f"🔎 {len(target_urls)}টি প্রজেক্ট/ডোমেইন স্ক্যান করা হচ্ছে...\n"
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
            record_weekly_scan(pref, domain, len(site_leads))
        except requests.RequestException as e:
            failed_domains.append(f"{domain} ({e})")
        except Exception as e:
            print(f"[ScrapeError:{domain}] {e}")
            failed_domains.append(f"{domain} (ত্রুটি)")

        if idx < len(target_urls):
            time.sleep(1)

    if not all_leads:
        msg = (
            f"❌ {len(target_urls)}টি ডোমেইন স্ক্যান করে বর্তমান ফিল্টার (real/{pref['role']}) "
            f"অনুযায়ী কোনো আসল লিড পাওয়া যায়নি।"
        )
        if failed_domains:
            msg += "\n\nঅ্যাক্সেস করা যায়নি:\n• " + "\n• ".join(failed_domains[:5])
        send_message(chat_id, msg)
        return

    csv_path = None
    try:
        label = scanned_domains[0] if len(scanned_domains) == 1 else f"batch_{len(scanned_domains)}_sites"
        csv_path = create_csv_report(all_leads, label=label)

        summary_lines = [
            f"✅ সম্পন্ন হয়েছে! স্ক্যানকৃত ডোমেইন: {len(scanned_domains)}/{len(target_urls)}",
            f"মোট আসল (Real) লিড: {len(all_leads)} | Role: {pref['role']}\n",
        ]
        for item in all_leads[:10]:
            summary_lines.append(
                f"• [{item['Domain']}] {item['Role']} — {item['Email']} [{item['Source']}]"
            )
        if len(all_leads) > 10:
            summary_lines.append(f"...এবং বাকি {len(all_leads) - 10}টি লিড CSV ফাইলে আছে।")
        if failed_domains:
            summary_lines.append("\n⚠️ স্কিপ করা ডোমেইন: " + ", ".join(failed_domains[:5]))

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
# ৬. মূল লুপ (ক্র্যাশ-প্রুফ Polling + ৫s Loop)
# ==========================================
def run_bot():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN সেট করা নেই। Render Environment Variable-এ BOT_TOKEN দিন।")
        return

    start_health_server()
    keeper_thread = threading.Thread(target=keep_alive_loop, args=(5,), daemon=True)
    keeper_thread.start()

    print("B2B Lead Generation Bot চালু হয়েছে...")
    offset = None

    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset

            resp = requests.get(
                f"{TELEGRAM_API_BASE}/getUpdates", params=params, timeout=35
            )
            if not resp.ok:
                print(f"[Polling] HTTP {resp.status_code}: {resp.text[:200]}")
                time.sleep(5)
                continue

            data = resp.json()
            if not data.get("ok"):
                print(f"[Polling] Telegram API not ok: {data}")
                time.sleep(5)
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
            time.sleep(5)
        except Exception as loop_err:
            print(f"[LoopError] {loop_err}")
            time.sleep(5)


if __name__ == "__main__":
    run_bot()
