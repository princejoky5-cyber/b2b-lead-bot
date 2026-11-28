import csv
import os
import re
import tempfile
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ==========================================
# কনফিগারেশন (আপনার বট টোকেন সেট করা আছে)
# ==========================================
BOT_TOKEN = "8521822101:AAGUZC2kwfav1ALZxzsJmTsITfWUrGYJ1Ew"
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

CURRENT_MIN_CONFIDENCE = 50
CURRENT_TARGET_ROLE = "all"       # বিকল্প: all, ceo, founder, marketing, sales
CURRENT_SOURCE_MODE = "real_only" # বিকল্প: real_only (শুধু আসল স্ক্র্যাপ), all_sources (আসল + রোল প্যাটার্ন)

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

IGNORED_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".pdf",
)

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

# শুধুমাত্র তখনই ব্যবহার হবে যখন CURRENT_SOURCE_MODE == "all_sources"
OPTIONAL_ROLE_PROFILES = [
    ("ceo", "ceo", "CEO", "N/A", 70),
    ("founder", "founder", "Founder", "N/A", 70),
    ("marketing", "marketing", "Marketing Lead", "N/A", 65),
    ("sales", "sales", "Sales Lead", "N/A", 65),
]


def get_keyboard_markup() -> dict:
    """বর্তমান মোড, পদবী ও স্কোর অনুযায়ী কিবোর্ড রিটার্ন করে।"""
    mode_label = "শুধু আসল" if CURRENT_SOURCE_MODE == "real_only" else "আসল+রোল"
    role_label = CURRENT_TARGET_ROLE.upper()
    return {
        "keyboard": [
            [
                {"text": "🔎 ডোমেইন স্ক্যান করুন"},
                {"text": f"📌 সোর্স: {mode_label}"},
            ],
            [
                {"text": f"🎯 পদবী: {role_label}"},
                {"text": "🧹 পুরোনো বাটন ক্লিয়ার"},
            ],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def send_message(chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    """টেলিগ্রাম চ্যাটে টেক্সট মেসেজ পাঠায়।"""
    payload = {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": reply_markup if reply_markup is not None else get_keyboard_markup(),
    }
    try:
        requests.post(f"{TELEGRAM_API_BASE}/sendMessage", json=payload, timeout=20)
    except Exception as exc:
        print(f"মেসেজ পাঠাতে সমস্যা: {exc}")


def remove_and_reset_keyboard(chat_id: int) -> None:
    """পুরোনো কাস্টম কিবোর্ড মুছে নতুন B2B কিবোর্ড বসায়।"""
    try:
        requests.post(
            f"{TELEGRAM_API_BASE}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": "🔄 পুরোনো কিবোর্ড মুছে ফেলা হচ্ছে...",
                "reply_markup": {"remove_keyboard": True},
            },
            timeout=20,
        )
        send_message(
            chat_id,
            "✅ নতুন B2B লিড জেনারেশন কিবোর্ড সেট করা হয়েছে।",
            get_keyboard_markup(),
        )
    except Exception as exc:
        print(f"কিবোর্ড রিসেটে সমস্যা: {exc}")


def send_document(chat_id: int, file_path: str, caption: str = "") -> None:
    """টেলিগ্রাম চ্যাটে CSV বা TXT ফাইল পাঠায়।"""
    try:
        with open(file_path, "rb") as doc:
            requests.post(
                f"{TELEGRAM_API_BASE}/sendDocument",
                data={"chat_id": chat_id, "caption": caption},
                files={"document": doc},
                timeout=30,
            )
    except Exception as exc:
        print(f"ফাইল পাঠাতে সমস্যা: {exc}")
        send_message(chat_id, "ফাইলটি পাঠাতে গিয়ে সমস্যা হয়েছে।")


def check_mx_record(domain: str) -> tuple[bool, str]:
    """Google DNS-over-HTTPS দিয়ে ডোমেইনের MX রেকর্ড যাচাই করে।"""
    try:
        resp = requests.get(
            "https://dns.google/resolve",
            params={"name": domain, "type": "MX"},
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            answers = data.get("Answer") or []
            if len(answers) > 0:
                first_exchange = str(answers[0].get("data", "")).split()[-1].rstrip(".")
                return True, first_exchange or "MX Active"
    except Exception as exc:
        print(f"MX চেক ত্রুটি ({domain}): {exc}")
    return False, "No MX"


def normalize_target(target: str) -> tuple[str, str, str]:
    """ইনপুট থেকে Base URL, পরিচ্ছন্ন Domain এবং Company Name তৈরি করে।"""
    cleaned = target.strip().lower()
    cleaned = re.sub(r"^https?://", "", cleaned)
    cleaned = cleaned.split("/")[0].split("?")[0].strip()

    if "." not in cleaned:
        slug = re.sub(r"[^a-z0-9-]", "", cleaned) or "company"
        domain = f"{slug}.com"
    else:
        domain = cleaned.removeprefix("www.")

    company_root = domain.split(".")[0]
    company_name = re.sub(r"[-_]+", " ", company_root).strip().title() or "Company"
    base_url = f"https://{domain}"
    return base_url, domain, company_name


def guess_name_and_title_from_context(email: str, context_text: str) -> tuple[str, str]:
    """ইমেইলের আশেপাশের টেক্সট বা ইমেইল অংশ থেকে ব্যক্তির নাম ও পদবী অনুমান করে।"""
    local_part = email.split("@")[0].lower()
    ctx_lower = context_text.lower()

    title = "Business Contact"
    if "co-founder" in ctx_lower or "cofounder" in ctx_lower:
        title = "Co-Founder"
    elif "founder" in ctx_lower or local_part == "founder":
        title = "Founder"
    elif "ceo" in ctx_lower or local_part == "ceo":
        title = "CEO"
    elif "marketing" in ctx_lower or local_part in ("marketing", "growth", "pr", "press"):
        title = "Marketing Lead"
    elif "sales" in ctx_lower or local_part in ("sales", "business", "partners"):
        title = "Sales Lead"
    elif local_part in ("info", "contact", "hello", "support"):
        title = "General Contact"

    name = "N/A"
    if local_part not in {
        "info",
        "contact",
        "hello",
        "support",
        "sales",
        "marketing",
        "ceo",
        "founder",
        "admin",
        "hr",
        "press",
        "team",
    }:
        cleaned_local = re.sub(r"[._-]+", " ", local_part).strip()
        if re.fullmatch(r"[a-z]+(?:\s+[a-z]+){0,2}", cleaned_local) and len(cleaned_local) >= 2:
            name = cleaned_local.title()

    if name == "N/A":
        name_match = re.search(r"\b([A-Z][a-z]{1,15}\s+[A-Z][a-z]{1,15})\b", context_text)
        if name_match:
            candidate = name_match.group(1)
            blocked = {"Privacy Policy", "Terms Service", "Contact Us", "About Us", "Read More"}
            if candidate not in blocked:
                name = candidate

    return name, title


def detect_role_category(email: str, title: str = "") -> str:
    """ইমেইল ও টাইটেল অনুযায়ী পদবীর ক্যাটাগরি রিটার্ন করে।"""
    combined = f"{email.split('@')[0]} {title}".lower()
    if "ceo" in combined:
        return "ceo"
    if "founder" in combined:
        return "founder"
    if "marketing" in combined or "growth" in combined or "press" in combined:
        return "marketing"
    if "sales" in combined or "business" in combined or "partner" in combined:
        return "sales"
    return "general"


def extract_real_leads_from_html(html: str, company_name: str, domain: str) -> list[dict]:
    """HTML থেকে আসল ইমেইল, সম্ভাব্য ব্যক্তির নাম ও পদবী সংগ্রহ করে।"""
    results: dict[str, dict] = {}
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text(" ", strip=True)

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        if href.lower().startswith("mailto:"):
            email = href.split(":", 1)[1].split("?")[0].strip().lower()
            if EMAIL_REGEX.fullmatch(email) and not email.endswith(IGNORED_EXTENSIONS):
                parent_text = a_tag.parent.get_text(" ", strip=True) if a_tag.parent else ""
                link_text = a_tag.get_text(" ", strip=True)
                context = f"{link_text} {parent_text}".strip()
                name, title = guess_name_and_title_from_context(email, context)
                role_key = detect_role_category(email, title)
                score = 95 if email.endswith(f"@{domain}") else 85

                results[email] = {
                    "Company": company_name,
                    "Name": name,
                    "Title": title,
                    "Email": email,
                    "Status": f"Valid ({score}%)",
                    "Source": "Found on Website",
                    "Score": score,
                    "RoleKey": role_key,
                }

    for match in EMAIL_REGEX.findall(full_text):
        email = match.strip().lower()
        if email.endswith(IGNORED_EXTENSIONS) or email in results:
            continue

        idx = full_text.lower().find(email)
        start = max(0, idx - 80)
        end = min(len(full_text), idx + len(email) + 80)
        snippet = full_text[start:end]

        name, title = guess_name_and_title_from_context(email, snippet)
        role_key = detect_role_category(email, title)
        score = 90 if email.endswith(f"@{domain}") else 80

        results[email] = {
            "Company": company_name,
            "Name": name,
            "Title": title,
            "Email": email,
            "Status": f"Valid ({score}%)",
            "Source": "Found on Website",
            "Score": score,
            "RoleKey": role_key,
        }

    return list(results.values())


def collect_leads_for_target(target: str) -> tuple[list[dict], str]:
    """একটি ডোমেইনের MX যাচাই করে আসল স্ক্র্যাপ করা লিড (এবং প্রয়োজনে রোল লিড) সংগ্রহ করে।"""
    base_url, domain, company_name = normalize_target(target)
    mx_ok, mx_host = check_mx_record(domain)

    if not mx_ok:
        return [], f"⚠️ {domain}: সচল MX রেকর্ড পাওয়া যায়নি।"

    pages_to_scan = [base_url]
    leads_by_email: dict[str, dict] = {}

    try:
        resp = requests.get(base_url, headers=REQUEST_HEADERS, timeout=10)
        if resp.status_code == 200:
            for item in extract_real_leads_from_html(resp.text, company_name, domain):
                leads_by_email[item["Email"]] = item

            soup = BeautifulSoup(resp.text, "html.parser")
            for a_tag in soup.find_all("a", href=True):
                href_lower = a_tag["href"].lower()
                if any(
                    k in href_lower
                    for k in ("contact", "about", "team", "leadership", "company", "people")
                ):
                    full_url = urljoin(base_url, a_tag["href"])
                    if domain in urlparse(full_url).netloc and full_url not in pages_to_scan:
                        pages_to_scan.append(full_url)
                        if len(pages_to_scan) >= 5:
                            break
    except Exception:
        pass

    for sub_url in pages_to_scan[1:]:
        try:
            sub_resp = requests.get(sub_url, headers=REQUEST_HEADERS, timeout=8)
            if sub_resp.status_code == 200:
                for item in extract_real_leads_from_html(sub_resp.text, company_name, domain):
                    existing = leads_by_email.get(item["Email"])
                    if not existing or (
                        existing["Name"] == "N/A" and item["Name"] != "N/A"
                    ):
                        leads_by_email[item["Email"]] = item
        except Exception:
            continue

    if CURRENT_SOURCE_MODE == "all_sources":
        for prefix, role_key, role_title, contact_name, base_score in OPTIONAL_ROLE_PROFILES:
            candidate_email = f"{prefix}@{domain}"
            if candidate_email not in leads_by_email:
                leads_by_email[candidate_email] = {
                    "Company": company_name,
                    "Name": contact_name,
                    "Title": role_title,
                    "Email": candidate_email,
                    "Status": f"Pattern ({base_score}%)",
                    "Source": "Pattern / Estimated",
                    "Score": base_score,
                    "RoleKey": role_key,
                }

    filtered = []
    for item in leads_by_email.values():
        if CURRENT_SOURCE_MODE == "real_only" and item["Source"] != "Found on Website":
            continue
        if item["Score"] < CURRENT_MIN_CONFIDENCE:
            continue
        if CURRENT_TARGET_ROLE != "all" and item["RoleKey"] != CURRENT_TARGET_ROLE:
            continue
        filtered.append(item)

    filtered.sort(key=lambda x: x["Score"], reverse=True)

    if filtered:
        return (
            filtered,
            f"✅ {domain} ({mx_host}): {len(filtered)}টি লিড পাওয়া গেছে।",
        )
    return (
        [],
        f"ℹ️ {domain}: ওয়েবসাইটে সরাসরি পাবলিক ইমেইল পাওয়া যায়নি (সোর্স মোড: {CURRENT_SOURCE_MODE})।",
    )


def parse_targets(text: str) -> list[str]:
    """মেসেজ থেকে একাধিক ডোমেইন বা কোম্পানির নাম আলাদা করে।"""
    chunks = re.split(r"[\n,;]+", text.strip())
    targets, seen = [], set()
    for chunk in chunks:
        item = chunk.strip()
        if item and not item.startswith("/") and item.lower() not in seen:
            seen.add(item.lower())
            targets.append(item)
    return targets


def create_report_files(rows: list[dict]) -> tuple[str, str]:
    """CSV এবং TXT ফাইল তৈরি করে ফাইল পাথ রিটার্ন করে।"""
    tmp_dir = tempfile.gettempdir()
    csv_path = os.path.join(tmp_dir, "b2b_verified_leads.csv")
    txt_path = os.path.join(tmp_dir, "b2b_verified_emails.txt")

    fieldnames = ["Company", "Name", "Title", "Email", "Status", "Source"]
    with open(csv_path, mode="w", newline="", encoding="utf-8") as f_csv:
        writer = csv.DictWriter(f_csv, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row[k] for k in fieldnames})

    with open(txt_path, mode="w", encoding="utf-8") as f_txt:
        for row in rows:
            f_txt.write(f"{row['Email']}\n")

    return csv_path, txt_path


def handle_message(message: dict) -> None:
    """ইনকামিং টেলিগ্রাম মেসেজ প্রসেস করে।"""
    global CURRENT_MIN_CONFIDENCE, CURRENT_TARGET_ROLE, CURRENT_SOURCE_MODE

    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip()
    if not chat_id or not text:
        return

    if text.startswith(("/start", "/help")):
        send_message(
            chat_id,
            "🚀 B2B লিড জেনারেশন বট প্রস্তুত!\n\n"
            "ক্লায়েন্টের চাহিদা অনুযায়ী ওয়েবসাইট স্ক্র্যাপ করে আসল নাম ও ইমেইল বের করবে।\n\n"
            "কমান্ডসমূহ:\n"
            "• /mode real — শুধু ওয়েবসাইটে পাওয়া আসল নাম ও ইমেইল\n"
            "• /mode all — আসল ইমেইলের সাথে CEO/Founder/Marketing/Sales প্রোফাইল\n"
            "• /role ceo | founder | marketing | sales | all\n"
            "• /min 50 — সর্বনিম্ন স্কোর\n\n"
            f"বর্তমান সোর্স মোড: {CURRENT_SOURCE_MODE}\n"
            f"বর্তমান পদবী ফিল্টার: {CURRENT_TARGET_ROLE.upper()}",
            get_keyboard_markup(),
        )
        return

    if text == "🔎 ডোমেইন স্ক্যান করুন":
        send_message(
            chat_id,
            f"🌐 এক বা একাধিক ডোমেইন পাঠান (মোড: {CURRENT_SOURCE_MODE}, পদবী: {CURRENT_TARGET_ROLE.upper()})।",
            get_keyboard_markup(),
        )
        return

    if text.startswith("📌 সোর্স:"):
        send_message(
            chat_id,
            f"📌 বর্তমান সোর্স মোড: {CURRENT_SOURCE_MODE}\n\n"
            "• /mode real — শুধু ওয়েবসাইটে পাওয়া আসল নাম ও ইমেইল\n"
            "• /mode all — আসল + রোল প্যাটার্ন (CSV-তে আলাদা Source কলামে দেখানো হবে)",
            get_keyboard_markup(),
        )
        return

    if text.startswith("🎯 পদবী:"):
        send_message(
            chat_id,
            f"🎯 বর্তমান পদবী: {CURRENT_TARGET_ROLE.upper()}\n"
            "বদলাতে লিখুন: /role ceo, /role founder, /role marketing, /role sales অথবা /role all",
            get_keyboard_markup(),
        )
        return

    if text == "🧹 পুরোনো বাটন ক্লিয়ার":
        remove_and_reset_keyboard(chat_id)
        return

    if text.startswith("/mode"):
        parts = text.split()
        if len(parts) == 2 and parts[1].lower() in ("real", "all"):
            CURRENT_SOURCE_MODE = "real_only" if parts[1].lower() == "real" else "all_sources"
            send_message(
                chat_id,
                f"✅ সোর্স মোড '{CURRENT_SOURCE_MODE}' সেট করা হয়েছে।",
                get_keyboard_markup(),
            )
        else:
            send_message(chat_id, "ব্যবহার: /mode real অথবা /mode all", get_keyboard_markup())
        return

    if text.startswith("/role"):
        parts = text.split()
        valid_roles = {"all", "ceo", "founder", "marketing", "sales"}
        if len(parts) == 2 and parts[1].lower() in valid_roles:
            CURRENT_TARGET_ROLE = parts[1].lower()
            send_message(
                chat_id,
                f"✅ পদবী ফিল্টার '{CURRENT_TARGET_ROLE.upper()}' সেট করা হয়েছে।",
                get_keyboard_markup(),
            )
        else:
            send_message(
                chat_id,
                "ব্যবহার: /role ceo, /role founder, /role marketing, /role sales অথবা /role all",
                get_keyboard_markup(),
            )
        return

    if text.startswith("/min"):
        parts = text.split()
        if len(parts) == 2 and parts[1].isdigit() and 0 <= int(parts[1]) <= 100:
            CURRENT_MIN_CONFIDENCE = int(parts[1])
            send_message(
                chat_id,
                f"✅ সর্বনিম্ন স্কোর {CURRENT_MIN_CONFIDENCE}% সেট করা হয়েছে।",
                get_keyboard_markup(),
            )
        else:
            send_message(chat_id, "সঠিক নিয়ম: /min 50 অথবা /min 80", get_keyboard_markup())
        return

    targets = parse_targets(text)
    if not targets:
        send_message(chat_id, "দয়া করে একটি ডোমেইন বা কোম্পানির নাম পাঠান।", get_keyboard_markup())
        return

    send_message(
        chat_id,
        f"🔎 {len(targets)}টি ডোমেইন স্ক্র্যাপ ও যাচাই করা হচ্ছে...",
        get_keyboard_markup(),
    )

    all_leads = []
    seen_emails = set()
    logs = []

    for target in targets:
        leads, log_msg = collect_leads_for_target(target)
        logs.append(log_msg)
        for lead in leads:
            if lead["Email"] not in seen_emails:
                seen_emails.add(lead["Email"])
                all_leads.append(lead)

    log_summary = "\n".join(logs)
    if not all_leads:
        send_message(
            chat_id,
            f"{log_summary}\n\nবর্তমান মোড ও ফিল্টার অনুযায়ী কোনো লিড পাওয়া যায়নি।",
            get_keyboard_markup(),
        )
        return

    csv_path, txt_path = create_report_files(all_leads)
    try:
        send_document(
            chat_id,
            csv_path,
            caption=f"📊 B2B লিড রিপোর্ট ({len(all_leads)}টি) — মোড: {CURRENT_SOURCE_MODE}",
        )
        send_document(
            chat_id,
            txt_path,
            caption="📧 ইমেইল তালিকা — TXT",
        )
        send_message(chat_id, f"✅ কাজ সম্পন্ন!\n\n{log_summary}", get_keyboard_markup())
    finally:
        for path in (csv_path, txt_path):
            if os.path.exists(path):
                os.remove(path)


def run_bot() -> None:
    """বটটি সার্বক্ষণিক চালু রাখে।"""
    print("B2B Lead Generation Bot চালু হয়েছে...")
    offset = None
    while True:
        try:
            params = {"timeout": 25}
            if offset is not None:
                params["offset"] = offset
            resp = requests.get(
                f"{TELEGRAM_API_BASE}/getUpdates",
                params=params,
                timeout=35,
            )
            data = resp.json()
            for update in data.get("result") or []:
                offset = update["update_id"] + 1
                if "message" in update:
                    handle_message(update["message"])
        except Exception as exc:
            print(f"সংযোগ ত্রুটি: {exc}")
            time.sleep(3)


if __name__ == "__main__":
    run_bot()
