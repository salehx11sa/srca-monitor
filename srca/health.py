"""منبّه الأعطال: يقرأ نتيجة كل دورة، وإذا تعطل جزء «بصمت» يرسل لصالح رسالة واحدة بصوت، ورسالة هادئة لما يرجع.
بلا تكرار: كل عطل = رسالة عند بدايته + رسالة عند رجوعه فقط. الرسائل لصالح وحده (لا تروح للزملاء).

ما يغطيه (إضافة على Healthchecks اللي ينبّه إذا وقف التابلت كله):
  - X يشتغل ناقص: حد الطلبات (429)، أو تجاوز الوقت، أو على البديل، أو متوقف، أو أداة Apify ترفض الطلبات (THROTTLED).
  - X يرد بلا أي تغريدة لساعات (غير طبيعي).
  - الجدول ما يتحدث.
  - الملخص اليومي (إشارة «النظام شغّال» اليومية) فات موعده لأي سبب ← يُرسل في أول دورة بعده.
"""
from collections import Counter

from . import notify, store
from .util import now, iso, parse_dt, RIYADH

# X يُجمع كل نصف ساعة (xfeedapi)؛ الدورات التي لا يُحكم عليها (skip) لا تُحسب هنا. على الاحتياط المحاولات كل ساعتين ونصف
WINDOW = 3            # آخر 3 محاولات جمع
X_BAD_MIN = 2         # محاولتان ناقصتان من آخر 3 = عطل
X_EMPTY_MIN = 12      # 12 محاولة متتالية (6 ساعات) بلا أي تغريدة = عطل
X_OK_BACK = 3         # 3 محاولات سليمة متتالية = رجع
SHEET_BAD_MIN = 3     # 3 دورات متتالية والجدول ما يتحدث = عطل
SHEET_OK_BACK = 3     # 3 دورات متتالية سليمة = رجع
BAD = ("429", "time", "fallback", "down", "throttled", "reserve")

WHY = {
    "429": "جزء من بحوث X ما اكتمل هالدورة، فممكن يتأخر عليك شي أو يفوتك.",
    "time": "جمع X صار ياخذ وقت أطول من المسموح، فجزء من التغريدات ما ينجمع.",
    "fallback": "جمع X عن طريق Apify ما يشتغل (غالبًا خلص الرصيد الشهري أو المفتاح فيه مشكلة)، والرصد ماشي على بحث بديل أضعف بكثير.",
    "down": "X متوقف تمامًا هو والبحث البديل.",
    "empty": "X ما جاب ولا تغريدة من 6 ساعات، وهذا غير طبيعي.",
    "reserve": "أداة X الأساسية واقفة، والاحتياط شغّال بدالها. يعني X صار ينفحص كل ساعتين ونص بدل كل نص ساعة.",
    "throttled": "أداة Apify لسحب التغريدات صارت ترفض أغلب طلبات الحساب المجاني، فـX يتأخر أو يفوتك منه شي.",
}
TODO = {
    "429": "غالبًا يرجع لحاله خلال ساعات.",
    "time": "غالبًا ضغط مؤقت ويرجع لحاله.",
    "fallback": "شيك على رصيد حساب Apify الخاص بالرصد (يتجدد كل شهر) أو مفتاح X_APIFY_TOKEN.",
    "down": "شيك على رصيد حساب Apify الخاص بالرصد ومفتاح X_APIFY_TOKEN، وعلى مفتاح بحث الويب.",
    "empty": "ممكن أداة Apify لسحب التغريدات فيها مشكلة.",
    "reserve": "ما يضيع شي، بس يتأخر.",
    "throttled": "البحوث المرفوضة تكمل من نقطتها لما تقبل الأداة، فما يضيع شي إلا لو طال الرفض أكثر من يوم.",
}
SHORT = {"429": "حد الطلبات", "time": "تجاوز الوقت", "fallback": "على البديل", "down": "متوقف", "empty": "بلا نتائج",
         "throttled": "مرفوض من الأداة", "reserve": "على الأداة الاحتياطية", "ok": "سليم"}


def _t(s):
    """وقت مفهوم: «5:35 ص» لليوم، و«أمس 11:20 م» أو «24/10 11:20 م» لما قبله."""
    d = parse_dt(s) if isinstance(s, str) else s
    if not d:
        return ""
    d = d.astimezone(RIYADH)
    h = d.hour % 12 or 12
    out = f"{h}:{d.minute:02d} {'ص' if d.hour < 12 else 'م'}"
    days = (now().astimezone(RIYADH).date() - d.date()).days
    return out if days == 0 else f"أمس {out}" if days == 1 else f"{d:%d/%m} {out}"


def x_state(src):
    """حالة X في هذه الدورة: ok | empty | 429 | time | fallback | down — أو None (لا يُحكم عليها)."""
    if not src:
        return None
    how = src.get("how") or ""
    if how.startswith("skip"):
        return None
    if how.startswith("fallback"):
        return "fallback"
    if how.startswith(("down", "nokey")):
        return "down"
    if not how.startswith("primary"):
        return None
    if "DONE_RESERVE" in how:
        return "reserve"
    if "THROTTLED" in how:
        return "throttled"
    if "PARTIAL_429" in how:
        return "429"
    if "PARTIAL_TIME" in how:
        return "time"
    return "ok" if (src.get("n") or 0) > 0 else "empty"


def _send(title, msg, loud):
    # بصوت عادي (أولوية 0) عند العطل، وهادئ عند الرجوع — ولصالح وحده
    notify.send(title, msg, notify.NORMAL if loud else notify.QUIET, team=False)


def check(detail, sheet_ok=None):
    """يُستدعى بعد كل دورة للتابلت. يرجع قائمة بما أُرسل (للسجل والاختبار)."""
    st = store.kv_get("health") or {}
    sent = []
    t_now = iso(now())

    # ---- X ----
    s = x_state((detail.get("sources") or {}).get("x"))
    if s:
        hist = (st.get("x_hist") or []) + [[t_now, s]]
        hist = hist[-12:]
        st["x_hist"] = hist
        last = [h[1] for h in hist[-WINDOW:]]
        alert = st.get("x_alert")
        if not alert:
            bad = [h for h in hist[-WINDOW:] if h[1] in BAD]
            empty_run = len(hist) >= X_EMPTY_MIN and all(h[1] == "empty" for h in hist[-X_EMPTY_MIN:])
            if len(bad) >= X_BAD_MIN or empty_run:
                why = "empty" if empty_run else Counter(h[1] for h in bad).most_common(1)[0][0]
                since = (hist[-X_EMPTY_MIN][0] if empty_run else bad[0][0])
                _send("⚠️ عطل في الرصد",
                      f"{WHY[why]}\nبدأ تقريبًا الساعة {_t(since)}.\n{TODO[why]} وبيوصلك تنبيه أول ما يرجع طبيعي.", True)
                st["x_alert"] = {"why": why, "since": since, "at": t_now}
                sent.append("x_alert:" + why)
        elif len(last) >= X_OK_BACK and all(x == "ok" for x in last[-X_OK_BACK:]):
            back = hist[-X_OK_BACK][0]
            _send("✅ رجع الرصد طبيعي",
                  f"X رجع يجمع كامل من الساعة {_t(back)} (كان {SHORT.get(alert.get('why'), 'ناقص')} "
                  f"من {_t(alert.get('since'))}).", False)
            st["x_alert"] = None
            sent.append("x_back")

    # ---- الجدول ----
    if sheet_ok is not None:
        if sheet_ok:
            st["sheet_bad"], st["sheet_since"] = 0, None
            st["sheet_ok_n"] = (st.get("sheet_ok_n") or 0) + 1
            if st.get("sheet_alert") and st["sheet_ok_n"] >= SHEET_OK_BACK:
                _send("✅ رجع الرصد طبيعي", "الجدول واللوحة رجعوا يتحدثون.", False)
                sent.append("sheet_back")
                st["sheet_alert"] = False
        else:
            st["sheet_ok_n"] = 0
            st["sheet_bad"] = (st.get("sheet_bad") or 0) + 1
            st["sheet_since"] = st.get("sheet_since") or t_now
            if st["sheet_bad"] >= SHEET_BAD_MIN and not st.get("sheet_alert"):
                _send("⚠️ عطل في الرصد",
                      f"الجدول ما يتحدث من الساعة {_t(st['sheet_since'])}.\n"
                      "الرصد والتنبيهات شغّالة عادي، بس الجدول واللوحة متأخرة.\n"
                      "لو جاتك بعدها رسالة «استلم الرصد الاحتياطي» فسببها الجدول، والتابلت شغّال.",
                      True)
                st["sheet_alert"] = True
                sent.append("sheet_alert")

    store.kv_set("health", st)
    return sent


def note():
    """سطر قصير للملخص اليومي إذا فيه عطل قائم (فارغ إذا كل شي سليم)."""
    st = store.kv_get("health") or {}
    out = []
    a = st.get("x_alert")
    if a:
        out.append(f"X {SHORT.get(a.get('why'), 'ناقص')} من {_t(a.get('since'))}")
    if st.get("sheet_alert"):
        out.append(f"الجدول ما يتحدث من {_t(st.get('sheet_since'))}")
    return ("⚠️ " + "، ".join(out)) if out else ""


STREAK_BAD = 3       # 3 دورات سيئة متتالية (ساعة ونص) = عطل يستاهل رسالة
STREAK_OK = 3        # 3 دورات سليمة متتالية = رجع فعلًا (مو تذبذب)


def streak(key, bad, level="", init_alert=""):
    """عدّاد عطل متتالٍ ضد التذبذب. تعثّر دورة أو دورتين ما يرسل شي.
    يرجع (حدث، وقت البداية): "alert" أول ما يكمل العطل 3 دورات متتالية، "worse" إذا صار down بعد تنبيه fallback،
    "back" بعد 3 دورات سليمة متتالية بعد تنبيه، وإلا None.
    init_alert: حالة قديمة معروفة (مثل مصدر على البديل من قبل التحديث) حتى لا تُرسل رسالة جديدة عن عطل قديم."""
    allst = store.kv_get("streaks") or {}
    s = allst.get(key)
    if s is None:
        s = {"bad": STREAK_BAD if init_alert else 0, "ok": 0, "alert": init_alert or "", "since": None}
    ev, since, t = None, s.get("since"), iso(now())
    if bad:
        s["ok"] = 0
        s["bad"] = (s.get("bad") or 0) + 1
        s["since"] = since = s.get("since") or t
        if not s["alert"] and s["bad"] >= STREAK_BAD:
            s["alert"], ev = level or "bad", "alert"
        elif s["alert"] and level == "down" and s["alert"] != "down":
            s["alert"], ev = "down", "worse"
    else:
        s["bad"] = 0
        s["ok"] = (s.get("ok") or 0) + 1
        if s["alert"] and s["ok"] >= STREAK_OK:
            ev, s["alert"], s["since"] = "back", "", None
        elif not s["alert"]:
            s["since"] = None
    allst[key] = s
    store.kv_set("streaks", allst)
    return ev, since


def summary(detail, status, sheet_ok=None):
    """ملخص الدورة بسطر واحد يُرسل مع نبضة Healthchecks — يظهر في سجل الفحص هناك (تشخيص بدون التابلت)."""
    names = {"x": "X", "tiktok": "تيك توك", "news": "الأخبار", "youtube": "يوتيوب", "telegram": "تيليجرام",
             "apps": "التطبيقات", "reddit": "ريديت", "web": "المنتديات", "maps": "الخرائط"}
    parts = []
    for k, v in (detail.get("sources") or {}).items():
        how = (v.get("how") or "")[:260]  # يشمل نص الخطأ لو المصدر على البديل (تشخيص عن بعد)
        parts.append(f"{names.get(k, k)}: {how} n={v.get('n', 0)}")
    tail = (f"الحالة {status} | جديد {detail.get('new', 0)} | مرشح {detail.get('candidates', 0)} | "
            f"مرتبط {detail.get('relevant', 0)} | تنبيهات مهمة {detail.get('urgent', 0)} اعتيادي {detail.get('grouped', 0)}"
            f" | التصنيف {','.join(detail.get('classifier') or []) or '-'}")
    if detail.get("deferred"):
        tail += f" | مؤجل {detail['deferred']}"
    if detail.get("ai_err"):
        tail += " | سبب تعذر الذكاء: " + str(detail["ai_err"])[:400]
    if sheet_ok is not None:
        tail += " | الجدول " + ("✔" if sheet_ok else "✖")
    n = note()
    return ("\n".join(parts) + "\n" + tail + (("\n" + n) if n else ""))[:9000]


def daily_guard():
    """الملخص اليومي = إشارتك اليومية أن النظام شغّال. إذا فات موعده (8:00) لأي سبب، يُرسل في أول دورة بعد 8:15.
    يرجع True إذا أرسل الآن."""
    t = now().astimezone(RIYADH)
    today = t.strftime("%Y-%m-%d")
    last = store.kv_get("daily_sent")
    if last is None:  # أول تشغيل بهذه النسخة: بعد 8:00 نعتبر ملخص اليوم وصل (لا نكرره)، وقبلها ننتظره
        from datetime import timedelta
        store.kv_set("daily_sent", today if t.hour >= 8 else (t - timedelta(days=1)).strftime("%Y-%m-%d"))
        return False
    if last == today or (t.hour, t.minute) < (8, 15):
        return False
    from . import reports
    reports.report("daily")
    store.kv_set("daily_sent", today)
    return True
