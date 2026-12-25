"""الإعدادات: كل ما يتغير مكانه هنا أو في ملف .env — لا مفاتيح داخل الكود."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env():
    p = Path(os.environ.get("SRCA_ENV", ROOT / ".env"))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
E = lambda k, d="": os.environ.get(k, d).strip()

DATA_DIR = Path(E("SRCA_DATA", str(ROOT / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "srca.db"
TZ = "Asia/Riyadh"
RUNNER = E("SRCA_RUNNER", "server")  # server | backup

# --- المفاتيح (كلها اختيارية؛ ما لا يوجد يُتجاوز ببديله) ---
X_AUTH_TOKEN = E("X_AUTH_TOKEN")
X_CT0 = E("X_CT0")
X_AUTH_TOKEN_2 = E("X_AUTH_TOKEN_2")          # حساب X الاحتياطي (لاحقًا)
# 2026-11-28: حساب الرصد في X أُوقف (البحث الآلي يخالف قواعد X) ← X صار عبر Apify بحساب خاص بالرصد بدون أي حساب X.
X_APIFY_TOKEN = E("X_APIFY_TOKEN")            # مفتاح Apify الخاص برصد X (لا يُخلط مع APIFY_TOKEN المشترك)
X_APIFY_MARGIN = float(E("X_APIFY_MARGIN", "0.4"))  # يوقف X قبل نفاد رصيد Apify الشهري بهذا المقدار ($)
# 2026-12-25: الأداة صارت memo23 (kaitoeasyapi أُغلقت). المجاني: 10 تشغيلات/يوم و100 تغريدة/تشغيل ← كل البحوث كل ساعتين ونصف
# 2026-12-25 (م): الأساسي صار xfeedapi كل نصف ساعة، وmemo23 احتياط نائم بهذه الحدود
X_XFEED = E("X_XFEED", "1") == "1"              # 0 = الرجوع لـ memo23 وحدها
X_CYCLE_SEC = int(E("X_CYCLE_SEC", "540"))      # أقصى وقت لبدء بحوث جديدة في الدورة (ثانية)
X_RUN_EVERY_MIN = int(E("X_RUN_EVERY_MIN", "150"))  # memo23: بعد كم دقيقة تأخير تستلم، وأقل فاصل بين تشغيلاتها
X_RUNS_DAY = int(E("X_RUNS_DAY", "10"))         # أقصى تشغيلات في اليوم (حد المجاني)
X_RUN_TWEETS = int(E("X_RUN_TWEETS", "100"))    # أقصى تغريدات للتشغيل (حد المجاني؛ والسقف الفعلي ينزل حسب الرصيد)
X_QUERY_TWEETS = int(E("X_QUERY_TWEETS", "40"))  # أقصى تغريدات لكل بحث، حتى لا يأكل بحث واحد التشغيل
X_APIFY_CONTEXT = E("X_APIFY_CONTEXT", "0") == "1"  # جلب أصل الردود غير المحفوظ (مدفوع ويستهلك تشغيلًا) — مقفل
X_USE_BROWSER = E("X_USE_BROWSER", "0") == "1"      # الطريقة القديمة بحساب X — مقفلة حتى لا يُوقف حساب ثاني
TIKTOK_COOKIES = E("TIKTOK_COOKIES")          # لم يعد مستخدمًا (تيك توك صار عبر Apify)
APIFY_TOKEN = E("APIFY_TOKEN")
TAVILY_KEY = E("TAVILY_API_KEY")               # بحث الويب (بديل X وتيك توك + المنتديات) — مجاني 1000/شهر                # تيك توك عبر Apify (الخطة المجانية 5$ شهريًا)
GEMINI_KEY = E("GEMINI_API_KEY")
GEMINI_MODELS = [m for m in E("GEMINI_MODELS", "gemini-flash-latest,gemini-3.8-flash,gemini-3.5-flash,gemini-flash-lite-latest").split(",") if m]
GROQ_KEY = E("GROQ_API_KEY")
GROQ_MODELS = [m for m in E("GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b").split(",") if m]
PUSHOVER_TOKEN = E("PUSHOVER_TOKEN")
PUSHOVER_USER = E("PUSHOVER_USER")
# زملاء يستلمون التنبيهات والتقارير (رسائل «حالة الرصد» التقنية تبقى لصالح فقط). مفاتيح مفصولة بفاصلة.
PUSHOVER_TEAM = [k.strip() for k in E("PUSHOVER_TEAM", "up1e5gjskxawb8m8ru4xox6xmoo3gn").split(",") if k.strip()]
TELEGRAM_BOT = E("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT = E("TELEGRAM_CHAT_ID")
SHEET_URL = E("SHEET_WEBAPP_URL")             # رابط Apps Script (الجدول + البريد + اللوحة)
SHEET_SECRET = E("SHEET_SECRET")
HEALTHCHECK_URL = E("HEALTHCHECK_URL")        # https://hc-ping.com/<uuid>
YOUTUBE_KEY = E("YOUTUBE_API_KEY")            # اختياري؛ بدونه نقرأ صفحة البحث
PLACES_KEY = E("GOOGLE_PLACES_KEY")           # اختياري؛ خرائط قوقل

INTERVAL_MIN = int(E("SRCA_INTERVAL_MIN", "30"))
X_PAGES_CAP = int(E("X_PAGES_CAP", "2"))

# --- المصادر المفعّلة في هذه المرحلة ---
SOURCES = [s for s in E("SRCA_SOURCES", "x,tiktok,news,youtube,telegram,apps,reddit,web,maps").split(",") if s]

# --- كلمات البحث العامة للمصادر غير X ---
CORE_TERMS = ['"الهلال الأحمر السعودي"', '"هيئة الهلال الأحمر"', '"Saudi Red Crescent"']
EXPERIENCE_TERMS = ['الإسعاف السعودية تجربتي', 'شكرا الهلال الأحمر', 'الهلال الأحمر تأخر الإسعاف']
# تيك توك: بالشكل اللي يكتبه الناس (بدون همزة)؛ كل الكلمات كل دورة، والرقم = عدد أحدث الفيديوهات لكل كلمة
TIKTOK_COUNTS = {"الهلال الاحمر السعودي": 2, "الهلال الاحمر": 3, "اسعاف الهلال الاحمر": 2, "مسعف الهلال الاحمر": 2}
TIKTOK_TERMS = list(TIKTOK_COUNTS)
# بحث إضافي في تيك توك عبر Tavily مرتين في اليوم (يلقط اللي فات Apify + كلمات إضافية بدون تكلفة Apify)
TIKTOK_WEB_TERMS = ["الهلال الاحمر السعودي", "هيئة الهلال الاحمر", "تطوع الهلال الاحمر", "اسعاف الهلال الاحمر"]
# 2026-10-24: أداة Apify لتيك توك صارت تقفل الحساب المجاني بعد 20 تشغيل بالشهر، والبدائل مقفلة أو غالية على المجاني
# ← تيك توك صار عبر بحث الويب كل 6 ساعات (بدون تكلفة). لإرجاع Apify (لو اشتراك مدفوع): TIKTOK_USE_APIFY=1
TIKTOK_USE_APIFY = E("TIKTOK_USE_APIFY", "0") == "1"
TIKTOK_WEB_EVERY_H = 6

# قنوات تيليجرام عامة (إخبارية) تُفحص بحثًا عن ذكر الهيئة — أضف ما تشاء
TELEGRAM_CHANNELS = [c for c in E("TELEGRAM_CHANNELS", "SaudiNews50,SPA_News,News_Ejazah,mediasrca,awamir_11,wadhefadotcom").split(",") if c]

# تطبيقات الهيئة في المتاجر
PLAY_APPS = [a for a in E("PLAY_APPS", "sahab.srca.firstresponder,com.srca.myservices").split(",") if a]

# مراكز للخرائط (تُستخدم فقط إذا وُجد مفتاح Places)
MAPS_QUERIES = ["الهلال الأحمر السعودي مركز إسعاف الرياض", "الهلال الأحمر السعودي جدة", "الهلال الأحمر السعودي الدمام"]

OFFICIAL_ACCOUNTS = ["mediasrca", "spokesman_srca", "MutaahebSA"]
