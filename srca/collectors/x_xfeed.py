"""X الأساسي (من 25 ديس 2026): أداة jqzdev/apify-xfeedapi-scraper — كل البحوث كل نصف ساعة على خطة Apify المجانية.

- الأداة تأخذ بحثًا واحدًا لكل تشغيل، وخدمتها تنظّم الطلبات (قد ينتظر البحث دقيقة) ← ندمج البحوث المتشابهة (GROUPS)
  ونشغّلها واحدًا بعد الآخر ضمن وقت محدد (X_CYCLE_SEC). المهم أولًا، ثم الأقدم تغطيةً؛ وما لم يلحق يكمل الدورة القادمة من نقطته.
- السعر: 0.00005$ للتشغيل + 0.0003$ للتغريدة، والبحث الفارغ بلا رسوم نتائج. سقف كل دورة يُحسب من الرصيد والأيام الباقية.
- يتقدم مؤشر البحث فقط بعد تشغيل ناجح (الأداة تُفشل التشغيل صراحة عند الخطأ، فالصفر مع نجاح = لا جديد فعلًا)."""
import re, time

from .. import config
from ..util import log, parse_dt

ACTOR = "jqzdev~apify-xfeedapi-scraper"
START_USD, TWEET_USD = 0.00005, 0.0003
Q_MAX = 40       # أقصى تغريدات للبحث الواحد في الدورة
Q_MIN = 20       # صفحة كاملة: لا نبدأ بحثًا بأقل منها حتى لا يُقص
GIVE_UP = 2      # فشل بحثين متتاليين = الخدمة متوقفة الآن، لا نضيّع وقت الدورة

# البحوث المدمجة بترتيب الأهمية. أول FIRST مجموعات تُبحث كل دورة قبل غيرها.
GROUPS = ["OABCDE", "J", "I", "G", "T", "R", "H", "V", "K", "S", "N", "LMW", "PQ", "U"]
FIRST = 5


def groups(qs):
    """[(المفاتيح، نص البحث)] — أي بحث جديد يُضاف للقائمة ولا يوجد في GROUPS يُبحث لوحده تلقائيًا."""
    from .x_apify import NEG
    seen, out = set(), []
    for g in GROUPS + [k for k in qs if not any(k in x for x in GROUPS)]:
        ks = [k for k in g if k in qs]
        if not ks:
            continue
        neg = NEG if all(qs[k].endswith(NEG) for k in ks) else ""
        body = " OR ".join(qs[k][: len(qs[k]) - len(neg)] if neg else qs[k] for k in ks)
        out.append((ks, (f"({body}){neg}" if neg and len(ks) > 1 else body + neg)))
        seen |= set(ks)
    return out


def conv(it):
    """صف الأداة ← نفس الشكل المختصر المستخدم في بقية الكود."""
    r = it.get("raw") or {}
    a = r.get("author") or {}
    q = r.get("quoted_tweet") or {}
    qa = q.get("author") or {}
    d = parse_dt(it.get("created_at") or r.get("createdAt"))
    return {
        "id": str(it["id"]), "sn": it.get("author_user_name") or a.get("userName") or "",
        "nm": it.get("author_name") or a.get("name") or "",
        "vt": a.get("verifiedType") or ("Blue" if a.get("isBlueVerified") else ""),
        "loc": a.get("location") if isinstance(a.get("location"), str) else "", "fo": a.get("followers"),
        "t": d.isoformat().replace("+00:00", "Z") if d else None, "tx": it.get("text") or r.get("text") or "",
        "rp": r.get("inReplyToUsername") or "", "rpId": str(r.get("inReplyToId") or ""),
        "conv": str(r.get("conversationId") or ""), "rt": bool(r.get("isRetweet") or r.get("retweeted_tweet")),
        "qt": f"@{qa.get('userName') or qa.get('username') or ''}: {q.get('text') or ''}" if q else "",
        "md": ",".join(m.get("type", "") for m in (r.get("media") or []) if isinstance(m, dict)),
        "m": {"rep": it.get("reply_count"), "rt": it.get("retweet_count"), "like": it.get("like_count"),
              "q": it.get("quote_count"), "views": it.get("view_count")},
    }


def budget(used, cap, days):
    """سقف تغريدات الدورة: ثلاثة أضعاف النصيب العادل (الذروة مسموحة والهادئ يعوّضها). None = الرصيد لا يكفي."""
    if used is None:
        return 40
    left = cap - config.X_APIFY_MARGIN - used
    if left < 0.02:
        return None
    n = 3 * (left / (days * 48) - 14 * START_USD) / TWEET_USD
    return int(max(Q_MIN, min(n, 200, left / TWEET_USD)))


def sweep(qs, cur, max_items, run, only=None):
    """يمر على البحوث ← {db, done: {مفتاح: وقت البداية}, runs, fails, notes, err}. run = دالة التشغيل المشتركة."""
    t0, gs = time.time(), groups(qs)
    rank = {id(g): i for i, g in enumerate(gs)}
    lag = lambda g: min(cur[k] for k in g[0])
    # اسم الهيئة أول كل دورة، ثم الشكاوى والتجارب (الأقدم أولًا فلا يتأخر واحد مرتين متتاليتين)، ثم العام
    by_age = lambda part: sorted(part, key=lambda g: (lag(g), rank[id(g)]))
    order = gs[:1] + by_age(gs[1:FIRST]) + by_age(gs[FIRST:])
    if only:
        order = order[:only]
    db, done, caps, bad, runs, got, err, slow = {}, {}, [], 0, 0, 0, "", 0.0
    stop = ""
    for ks, q in order:
        if time.time() - t0 > config.X_CYCLE_SEC:
            stop = "TIME"
            break
        if got >= max_items:
            stop = "MAX"
            break
        since = lag((ks, q))
        n = Q_MAX if ks[0] == gs[0][0][0] else min(Q_MAX, max(Q_MIN, max_items - got))  # اسم الهيئة لا يُقص
        t1 = time.time()
        try:
            rows, _, started = run({"mode": "search_tweets", "query": f"({q}) since_time:{since}", "queryType": "Latest",
                                    "maxItems": n}, max(0.015, START_USD + (n + 20) * TWEET_USD), ACTOR, 240)
        except Exception as e:
            if type(e).__name__ == "SourceDown":
                raise
            err = f"{type(e).__name__}: {str(e)[:80]}"
            log.warning("X (xfeed): بحث %s تعثر: %s", "".join(ks), err)
            bad += 1
            if bad >= GIVE_UP:
                stop = "GIVEUP"
                break
            continue
        bad = 0
        runs += 1
        slow = max(slow, time.time() - t1)
        got += len(rows)
        if len(rows) >= n:
            caps.append(ks[0])
        for it in rows:
            t = conv(it)
            if not t["t"] or parse_dt(t["t"]).timestamp() < since - 300:
                continue  # أقدم من المطلوب
            o = db.setdefault(t["id"], t)
            o["qs"] = sorted(set(o.get("qs") or []) | set(ks))
        for k in ks:
            done[k] = started or t1
    notes = [x for x in (stop, "CAP:" + "".join(caps) if caps else "") if x]
    return {"db": db, "done": done, "runs": runs, "total": len(order), "notes": notes, "err": err,
            "sec": int(time.time() - t0), "slow": int(slow), "got": got}
