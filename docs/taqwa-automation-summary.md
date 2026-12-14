# তাকওয়া মশলা বাজার — সম্পূর্ণ অটোমেশন সিস্টেম ও কানেকশন সামারি

> [!NOTE]
> এই ডকুমেন্টে আজ পর্যন্ত তৈরি ও সংযুক্ত করা প্রতিটি অংশ কোনটির সাথে কীভাবে যুক্ত এবং কোনটার পর কোনটা কাজ করে তা সহজভাবে তুলে ধরা হয়েছে।

## ১. কোনটার সাথে কোনটা কীভাবে কানেক্ট করা হয়েছে (Architecture Flow)

```mermaid
flowchart LR
    FB["Facebook Page & Messenger (তাকওয়া মশলা বাজার)"] -->|"Webhook POST + HMAC বা ১০ সেকেন্ড পোলার"| CF["Cloudflare HTTPS Tunnel"]
    CF --> API["FastAPI Server (uvicorn :8000)"]
    API -->|"Deduplication"| DB[("SQLite DB (taqwa_masala.db)\n১৫টি টেবিল ও ৬ SKU")]
    DB --> EW["Event Worker\n(Messenger + Comment AI)"]
    EW -->|"প্রি-লঞ্চ প্রাইস ও অর্ডার টুল"| AI["Gemini 3.5 Flash Lite"]
    EW -->|"মেসেজ / কমেন্ট / Private Reply"| FB
    EW -->|"অর্ডার ও হ্যান্ডঅফ অ্যালার্ট"| TG["Telegram Bot (@Taqwa_busines_bot)"]
    TG -->|"/approvepost, /mode, /status"| EW
    SW["Scheduled Worker\n(সকাল ৭টা ও সন্ধ্যা ৭টা)"] -->|"রিয়েলিস্টিক ছবি"| LIB["media/library/ (৩টি প্রোডাক্ট ছবি)"]
    SW -->|"হিউম্যানাইজড ও ভিন্ন লেখা"| AI
    SW -->|"অটো-পাবলিশ"| FB
```

## ২. ধাপে ধাপে কী কাজ, কীভাবে ও কেন করা হয়েছে

| ক্রম | কাজ / মডিউল | কোনটার সাথে কানেক্টেড | কী সুবিধা পাচ্ছেন |
| :--- | :--- | :--- | :--- |
| **১** | **ডাটাবেস ও ক্যাটালগ** | SQLAlchemy ২ + Alembic + SQLite (`taqwa_masala.db`) | ৬টি পণ্য (`OIL-1L`, `OIL-2L`, `OIL-5L`, `OIL-WHL`, `TUR-250`, `CHL-250`), অর্ডার, ক্রেতা ও মেসেজ লগ সংরক্ষিত থাকে। |
| **২** | **স্থায়ী Meta পেজ টোকেন** | Graph API (`/oauth/access_token` + `/me/accounts`) → `.env` | `expires=0` স্থায়ী টোকেনে `pages_messaging`, `pages_manage_posts`, `pages_read_engagement`, `pages_manage_engagement`, `pages_manage_metadata` সহ ৯টি পারমিশন সক্রিয়। |
| **৩** | **ওয়েব সার্ভার ও টানেল** | Cloudflare Quick Tunnel → FastAPI `/webhook` | Meta থেকে আসা রিকোয়েস্ট HMAC SHA-256 দিয়ে যাচাই করে ডাটাবেসে জমা রাখে। |
| **৪** | **প্রি-লঞ্চ মেসেঞ্জার AI** | `event_worker.py` + `gemini_agent.py` + `prelaunch_rules.txt` | বট বলে না যে এখনই রেডি স্টক আছে—বরং আসন্ন লঞ্চের কথা জানিয়ে চাইলে অগ্রিম ছাড়াই প্রি-অর্ডার নেয়। |
| **৫** | **স্মার্ট কমেন্ট ও Private Reply** | `comment_to_dm.py` + `GeminiCommentReplyGenerator` + ১০ সেকেন্ড পোলার | ক্রেতা কমেন্টে যা জানতে চান ঠিক তারই উত্তর পাবলিক কমেন্টে ও ইনবক্সে পাঠায় (`feed` ওয়েববুক ড্রপ হলেও পোলার ধরে ফেলে)। |
| **৬** | **দৈনিক ৭টা-৭টা অটো-পোস্ট** | `scheduled_worker.py` + `auto_post.py` + `media/library/` | সকাল ৭:০০ ও সন্ধ্যা ৭:০০ টায় রিয়েলিস্টিক ছবি ও আগের পোস্টের চেয়ে ভিন্ন মানুষের মতো বাংলা লেখা দিয়ে পেজে স্বয়ংক্রিয়ভাবে পোস্ট করে। |
| **৭** | **টেলিগ্রাম কন্ট্রোল সেন্টার** | `@Taqwa_busines_bot` + `notification_service.py` | যেকোনো অর্ডার/প্রি-অর্ডারের সাথে সাথে অ্যালার্ট দেয় এবং `/approvepost`, `/unapprovepost`, `/mode live`, `/mode preorder`, `/status`, `/orders`, `/draftpost` কমান্ডে চলে। |

## ৩. স্লাইড-ভিত্তিক সারসংক্ষেপ (উপস্থাপনার জন্য)

1. **স্লাইড ১ — মূল পরিচিতি:** তাকওয়া মশলা বাজারের সম্পূর্ণ পাইথন ও এআই অটোমেশন সিস্টেম (Antigravity ছাড়াই `./scripts/start_live.sh` দিয়ে স্বাধীনভাবে চলবে; ২৮টি টেস্ট পাস)।
2. **স্লাইড ২ — স্থায়ী মেটা কানেকশন:** `expires=0` পেজ টোকেন ও `feed, messages, messaging_postbacks` সাবস্ক্রিপশন।
3. **স্লাইড ৩ — মেসেঞ্জার ও কমেন্ট AI:** প্রি-লঞ্চ নিয়ম মেনে কথা বলা, প্রি-অর্ডার নেওয়া এবং ১০ সেকেন্ডের কমেন্ট পোলার দিয়ে প্রশ্ন অনুযায়ী উত্তর দেওয়া।
4. **স্লাইড ৪ — দৈনিক অটো-পোস্ট (৭ AM ও ৭ PM):** রিয়েলিস্টিক ছবির সাথে মিলিয়ে হিউম্যানাইজড বাংলা লেখা (আজ সন্ধ্যায় কাঠের ঘানির ছবি `122328060182244671` লাইভ হয়েছে)।
5. **স্লাইড ৫ — টেলিগ্রাম বট কন্ট্রোল:** অর্ডার নোটিফিকেশন ও মোবাইল কমান্ড (`/approvepost` থেকে `/unapprovepost` পর্যন্ত)।
6. **স্লাইড ৬ — এন্ড-টু-এন্ড ডেটা প্রবাহ:** ফেসবুক থেকে টানেল → FastAPI → SQLite → ওয়ার্কার → Gemini → ফেসবুক + টেলিগ্রাম।
7. **স্লাইড ৭ — পরবর্তী ৩টি বাকি কাজ:** Meta App Review & Publish (সব সাধারণ ক্রেতার জন্য), Google Sheets লাইভ সিঙ্ক, ও ঐচ্ছিক WhatsApp Cloud API / স্থায়ী হোস্টিং।
