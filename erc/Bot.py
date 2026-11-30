import csv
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
# ১. কনফিগারেশন (Environment Variable ও ডিফল্ট)
# ==========================================
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or "8521822101:AAEloX22FLtCvP6Ij84zlWr4ZAIwui_C4pU"
).strip()
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

CURRENT_MODE = "all"  # "real" অথবা "all"
CURRENT_ROLE = "all"  # "all", "ceo", "founder", "marketing", "sales"
CURRENT_MIN_CONFIDENCE = 50

USER_PREFS = {}  # {chat_id: {"mode": "all", "role": "all"}}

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
# ৩. ইউজার প্রেফারেন্স ও টেলিগ্রাম API হেল্পার
# ==========================================
def get_user_pref(chat_id):
    if chat_id not in USER_PREFS:
        USER_PREFS[chat_id] = {
            "mode": CURRENT_MODE,
            "role": CURRENT_ROLE,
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
# ৪. ওয়েব স্ক্র্যাপিং ও লিড জেনারেশন লজিক
# ==========================================
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"(?:\+?\d[\d\s\-().]{7,}\d)")


def normalize_url(raw_input):
    raw_input = raw_input.strip()
    if not raw_input:
        return None
    if not raw_input.startswith(("http://", "https://")):
        raw_input = "https://" + raw_input
    parsed = urlparse(raw_input)
    if not parsed.netloc or "." not in parsed.netloc:
        return None
    return raw_input


def extract_domain(url):
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def is_junk_email(email):
    email_l = email.lower()
    junk_domains = (
        "example.com",
        "domain.com",
        "sentry.io",
        "wixpress.com",
        "email.com",
        "test.com",
    )
    if any(email_l.endswith("@" + d) for d in junk_domains):
        return True
    if email_l.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
        return True
    return False


def guess_company_name(soup, domain):
    if soup and soup.title and soup.title.string:
        title = soup.title.string.strip()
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


def scrape_website_leads(target_url, mode="all", role="all"):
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
                for k in ("contact", "about", "team", "leadership", "company")
            ):
                if full_url not in pages_to_scan and len(pages_to_scan) < 4:
                    pages_to_scan.append(full_url)

    found_emails = set()
    found_phones = set()

    for page_url in pages_to_scan:
        try:
            page_html = html if page_url == target_url else fetch_page(page_url, timeout=8)
        except Exception:
            continue

        for mailto in BeautifulSoup(page_html, "html.parser").find_all("a", href=True):
            if mailto["href"].lower().startswith("mailto:"):
                raw_mail = mailto["href"].split(":", 1)[1].split("?")[0].strip()
                if EMAIL_REGEX.fullmatch(raw_mail) and not is_junk_email(raw_mail):
                    found_emails.add(raw_mail.lower())

        for m in EMAIL_REGEX.findall(page_html):
            if not is_junk_email(m):
                found_emails.add(m.lower())

        text_only = BeautifulSoup(page_html, "html.parser").get_text(" ", strip=True)
        for p in PHONE_REGEX.findall(text_only):
            cleaned = p.strip()
            digits_only = re.sub(r"\D", "", cleaned)
            if 8 <= len(digits_only) <= 15:
                found_phones.add(cleaned)

    primary_phone = next(iter(sorted(found_phones)), "")

    # ১. ওয়েবসাইট থেকে পাওয়া আসল (Real) ইমেইলগুলো যোগ করা
    for em in sorted(found_emails):
        if em in seen_emails:
            continue
        seen_emails.add(em)

        prefix = em.split("@")[0].lower()
        inferred_role = "General / Contact"
        confidence = 85
        if any(w in prefix for w in ("ceo", "chief")):
            inferred_role = "CEO"
            confidence = 90
        elif any(w in prefix for w in ("founder", "co-founder", "cofounder", "owner")):
            inferred_role = "Founder"
            confidence = 90
        elif any(w in prefix for w in ("marketing", "mkt", "pr", "growth", "media")):
            inferred_role = "Marketing"
            confidence = 85
        elif any(w in prefix for w in ("sales", "biz", "business", "BD")):
            inferred_role = "Sales"
            confidence = 85

        if role != "all" and inferred_role.lower() != role.lower():
            continue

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

    # ২. Mode "all" হলে Role-based Pattern লিড যুক্ত করা
    if mode == "all":
        role_templates = {
            "ceo": [("CEO", "ceo", 60)],
            "founder": [("Founder", "founder", 60)],
            "marketing": [("Marketing", "marketing", 55)],
            "sales": [("Sales", "sales", 55)],
        }

        if role == "all":
            selected_templates = [
                ("CEO", "ceo", 60),
                ("Founder", "founder", 60),
                ("Marketing", "marketing", 55),
                ("Sales", "sales", 55),
            ]
        else:
            selected_templates = role_templates.get(role.lower(), [])

        for role_label, local_part, conf in selected_templates:
            pattern_email = f"{local_part}@{domain}"
            if pattern_email in seen_emails:
                continue
            if conf < CURRENT_MIN_CONFIDENCE:
                continue
            seen_emails.add(pattern_email)
            leads.append(
                {
                    "Company": company,
                    "Domain": domain,
                    "Role": role_label,
                    "Email": pattern_email,
                    "Phone": primary_phone,
                    "Source": "Pattern (Estimated)",
                    "Confidence": conf,
                }
            )

    return leads


def create_csv_report(leads, domain):
    fd, path = tempfile.mkstemp(prefix=f"leads_{domain}_", suffix=".csv")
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
            "🤖 B2B Lead Generation Bot চালু আছে!\n\n"
            "যেকোনো ওয়েবসাইট বা ডোমেইন পাঠান (যেমন: example.com অথবা https://example.com) "
            "— বট স্ক্র্যাপ করে CSV রিপোর্ট পাঠাবে।\n\n"
            "কমান্ডসমূহ:\n"
            "• /mode real — শুধু ওয়েবসাইট থেকে পাওয়া আসল লিড\n"
            "• /mode all — আসল লিড + Role Pattern লিড\n"
            "• /role all — সব পদবী (CEO, Founder, Marketing, Sales)\n"
            "• /role ceo — শুধু CEO\n"
            "• /role founder — শুধু Founder\n"
            "• /role marketing — শুধু Marketing\n"
            "• /role sales — শুধু Sales\n"
            "• /status — বর্তমান সেটিংস ও লাইভ স্ট্যাটাস দেখুন"
        )
        send_message(chat_id, help_text)
        return

    if text.startswith("/status"):
        uptime_sec = int(time.time() - LAST_HEARTBEAT)
        status_text = (
            "📊 বর্তমান স্ট্যাটাস:\n"
            f"• Mode: {pref['mode']}\n"
            f"• Role Filter: {pref['role']}\n"
            f"• Keep-Alive Loop: সচল (প্রতি ৫ সেকেন্ড, last beat: {uptime_sec}s ago)"
        )
        send_message(chat_id, status_text)
        return

    if text.startswith("/mode"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in ("real", "all"):
            send_message(chat_id, "ব্যবহার: /mode real অথবা /mode all")
            return
        new_mode = parts[1].strip().lower()
        pref["mode"] = new_mode
        send_message(chat_id, f"✅ Mode আপডেট হয়েছে: {new_mode}")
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

    target_url = normalize_url(text)
    if not target_url:
        send_message(
            chat_id,
            "⚠️ অনুগ্রহ করে একটি সঠিক ওয়েবসাইট বা ডোমেইন দিন (যেমন: stripe.com) অথবা /help লিখুন।",
        )
        return

    domain = extract_domain(target_url)
    send_message(
        chat_id,
        f"🔎 {domain} স্ক্যান করা হচ্ছে...\nMode: {pref['mode']} | Role: {pref['role']}",
    )

    csv_path = None
    try:
        leads = scrape_website_leads(target_url, mode=pref["mode"], role=pref["role"])
        if not leads:
            send_message(
                chat_id,
                f"❌ {domain} থেকে বর্তমান ফিল্টার ({pref['mode']}/{pref['role']}) অনুযায়ী কোনো লিড পাওয়া যায়নি।",
            )
            return

        csv_path = create_csv_report(leads, domain)
        summary_lines = [
            f"✅ সম্পন্ন হয়েছে: {domain}",
            f"মোট লিড: {len(leads)} | Mode: {pref['mode']} | Role: {pref['role']}\n",
        ]
        for item in leads[:8]:
            summary_lines.append(
                f"• {item['Role']} — {item['Email']} [{item['Source']}]"
            )
        if len(leads) > 8:
            summary_lines.append(f"...এবং বাকি {len(leads) - 8}টি লিড CSV ফাইলে আছে।")

        send_message(chat_id, "\n".join(summary_lines))
        send_document(chat_id, csv_path, caption=f"Leads report for {domain}")
    except requests.RequestException as e:
        send_message(chat_id, f"❌ ওয়েবসাইট অ্যাক্সেস করতে সমস্যা হয়েছে: {e}")
    except Exception as e:
        print(f"[ScrapeError] {e}")
        send_message(chat_id, f"❌ প্রসেস করার সময় একটি সমস্যা হয়েছে: {e}")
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
    if not BOT_TOKEN or BOT_TOKEN.startswith("REPLACE_"):
        print("❌ BOT_TOKEN সেট করা নেই। Environment Variable-এ BOT_TOKEN দিন।")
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
