"""X عبر Apify (أداة kaitoeasyapi لسحب التغريدات): بدون متصفح وبدون أي حساب X لصالح، فلا يوجد حساب يُوقف.
- نفس كلمات البحث في x_collector.js (SRCA.QS) — مصدر واحد للكلمات، تُقرأ من الملف نفسه.
- كل بحث = تشغيل مستقل بـ since_time (يرجع الجديد فقط)، وعدة تشغيلات بالتوازي (ثوانٍ لكل دورة).
- الدفع لكل تغريدة ترجع (~0.14$ لكل 1000 على الخطة المجانية، ولا رسوم تشغيل) ← حارس يوقفه قبل نفاد الرصيد الشهري.
- سياق الردود (ردًا على / أصل النقاش) يُجلب بالمعرّفات في تشغيل واحد.
- المفتاح: X_APIFY_TOKEN (حساب Apify خاص بالرصد) — لا يُستخدم APIFY_TOKEN لأنه مشترك مع مشاريع أخرى."""
import json, re, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..util import log, post, get

ACTOR = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"
API = "https://api.apify.com/v2"
WORKERS = 4          # تشغيلات متوازية
RUN_CHARGE_CAP = 0.012  # أقصى تكلفة للتشغيل الواحد (≈85 تغريدة) — حماية من بحث ينفجر
PARENT_CAP = 8       # أقصى تغريدات سياق (أصل الرد + أصل النقاش) تُجلب في الدورة


class SourceDown(Exception):
    pass


def _qs():
    """يقرأ كلمات البحث من x_collector.js حتى تبقى مصدرًا واحدًا."""
    js = (Path(__file__).parent / "x_collector.js").read_text(encoding="utf-8")
    neg = re.search(r"const NEG = '([^']*)'", js).group(1)
    block = js[js.index("S.QS = {"):js.index("};", js.index("S.QS = {"))]
    out = {}
    for m in re.finditer(r"^\s*([A-Z]):\s*'([^']*)'(\s*\+\s*NEG)?", block, re.M):
        out[m.group(1)] = m.group(2) + (neg if m.group(3) else "")
    if len(out) < 10:
        raise SourceDown("BAD_QUERIES")
    return out


QS = _qs()


def _h():
    return {"Authorization": "Bearer " + config.X_APIFY_TOKEN}


def usage():
    """(المصروف هذا الشهر، الحد) بالدولار — أو (None, None) لو تعذر."""
    try:
        r = get(API + "/users/me/limits", headers=_h(), retries=1, timeout=20)
        if r.status_code == 401:
            raise SourceDown("NO_KEY bad token")
        d = r.json().get("data", {})
        used = float((d.get("current") or {}).get("monthlyUsageUsd") or 0)
        cap = float((d.get("limits") or {}).get("maxMonthlyUsageUsd") or 5)
        return used, cap
    except SourceDown:
        raise
    except Exception as e:
        log.warning("X: تعذر قراءة رصيد Apify: %s", str(e)[:100])
        return None, None


def _run(body, timeout=150):
    r = post(f"{API}/acts/{ACTOR}/run-sync-get-dataset-items",
             params={"timeout": timeout - 20, "maxTotalChargeUsd": RUN_CHARGE_CAP},
             json=body, headers=_h(), retries=1, timeout=timeout)
    if r.status_code == 401:
        raise SourceDown("NO_KEY bad token")
    if r.status_code == 402:
        raise SourceDown("BUDGET رصيد Apify خلص")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"HTTP{r.status_code} {r.text[:100]}")
    d = r.json()
    if not isinstance(d, list):
        raise RuntimeError("BAD_RESPONSE")
    return [t for t in d if isinstance(t, dict) and t.get("type") == "tweet" and t.get("id")]


def _dt(s):
    try:
        return datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
    except Exception:
        return None


def _conv(t):
    """تغريدة Apify ← نفس الشكل المختصر اللي يرجعه x_collector.js (عشان باقي الكود ما يتغير)."""
    a = t.get("author") or {}
    q = t.get("quoted_tweet") or None
    qa = (q or {}).get("author") or {}
    d = _dt(t.get("createdAt") or "")
    media = ((t.get("extendedEntities") or {}).get("media") or [])
    return {
        "id": str(t["id"]), "sn": a.get("userName", ""), "nm": a.get("name", ""),
        "vt": a.get("verifiedType") or ("Blue" if a.get("isBlueVerified") else ""),
        "loc": a.get("location", "") or "", "fo": a.get("followers"),
        "t": d.isoformat().replace("+00:00", "Z") if d else None, "tx": t.get("text") or "",
        "rp": t.get("inReplyToUsername") or "", "rpId": str(t.get("inReplyToId") or ""),
        "conv": str(t.get("conversationId") or ""),
        "rt": bool(t.get("retweeted_tweet") or t.get("isRetweet")),
        "qt": ("@" + (qa.get("userName") or "") + ": " + (q.get("text") or "")) if q else "",
        "md": ",".join(m.get("type", "") for m in media if isinstance(m, dict)),
        "m": {"rep": t.get("replyCount"), "rt": t.get("retweetCount"), "like": t.get("likeCount"),
              "q": t.get("quoteCount"), "views": t.get("viewCount")},
    }


def _one(k, cut):
    raw = f"({QS[k]}) since_time:{cut}"  # الأقواس ضرورية: بدونها since_time يلحق آخر OR فقط ويرجع قديم (يُدفع عليه)
    cap = max(20, 20 * config.X_PAGES_CAP)
    last = None
    for attempt in range(2):
        try:
            tw = _run({"twitterContent": raw, "maxItems": cap, "queryType": "Latest"})
            return k, cut, [_conv(t) for t in tw], None, cap
        except SourceDown:
            raise
        except Exception as e:
            last = e
            time.sleep(3)
    return k, cut, [], f"{type(last).__name__}: {str(last)[:80]}", cap


def _known(ids):
    """المحفوظ سابقًا في قاعدة الرصد: {id: {sn, tx, conv}}."""
    from .. import store
    out = {}
    if not ids:
        return out
    try:
        for r in store.rows("id IN (%s)" % ",".join("?" * len(ids)), tuple("x:" + i for i in ids)):
            try:
                ex = json.loads(r.get("extra") or "{}")
            except Exception:
                ex = {}
            out[r["id"][2:]] = {"sn": r["author"], "tx": r["text"], "root_id": ex.get("root_id", "")}
    except Exception as e:
        log.info("X: تعذر قراءة الأصول المحفوظة: %s", str(e)[:80])
    return out


def _context(db):
    """يضيف لكل رد يخص الهيئة: «ردًا على» (pp) و«أصل النقاش» (pr). الأصول الجديدة تدخل الرصد كمنشورات عادية."""
    from ..classify import rules
    want = []
    for t in db.values():
        if not t.get("rpId"):
            continue
        ok, _ = rules.prefilter({"text": t.get("tx", ""), "quoted": t.get("qt", ""), "author": t.get("sn", "")})
        if not ok:
            continue
        for i in (t["rpId"], t.get("conv")):
            if i and i != t["id"] and i not in want:
                want.append(i)
    if not want:
        return
    have = {i: db[i] for i in want if i in db}
    known = _known([i for i in want if i not in have])
    fetch = [i for i in want if i not in have and i not in known][:PARENT_CAP]
    got = {}
    if fetch:
        try:
            for t in _run({"tweetIDs": fetch, "maxItems": max(20, len(fetch))}, timeout=120):
                c = _conv(t)
                c["qs"] = ["parent"]
                got[c["id"]] = c
        except SourceDown:
            raise
        except Exception as e:
            log.info("X: تعذر جلب سياق الردود: %s", str(e)[:100])
    look = {**{i: {"sn": v.get("sn", ""), "tx": v.get("tx", "")} for i, v in known.items()},
            **{i: {"sn": v.get("sn", ""), "tx": v.get("tx", "")} for i, v in {**got, **have}.items()}}
    for t in list(db.values()):
        p = look.get(t.get("rpId"))
        if p:
            t["pp"] = {"sn": p["sn"], "tx": (p["tx"] or "")[:500]}
        r = t.get("conv")
        if r and r != t["id"] and r != t.get("rpId") and look.get(r):
            t["pr"] = {"id": r, "sn": look[r]["sn"], "tx": (look[r]["tx"] or "")[:500]}
    for i, c in got.items():  # الأصول الجديدة (غير المحفوظة) تدخل الرصد
        if i not in db and c.get("t"):
            if c.get("conv") and c["conv"] != i and look.get(c["conv"]):
                c["pr"] = {"id": c["conv"], "sn": look[c["conv"]]["sn"], "tx": (look[c["conv"]]["tx"] or "")[:500]}
            db[i] = c


def collect(cut_unix, keys=None, use_pending=True):
    """يرجع (قائمة التغريدات بالشكل المختصر، الحالة). keys=None ← كل البحوث."""
    if not config.X_APIFY_TOKEN:
        raise SourceDown("NO_KEY")
    from .. import store
    used, cap = usage()
    if used is not None and used >= cap - config.X_APIFY_MARGIN:
        raise SourceDown(f"BUDGET رصيد Apify للرصد {used:.2f}$ من {cap:.0f}$")
    order = [k for k in (keys or QS) if k in QS] or list(QS)[:1]
    full = not keys and use_pending
    pend = {}
    if full:
        try:
            floor = int(time.time()) - 24 * 3600
            pend = {k: max(int(v), floor) for k, v in (store.kv_get("x_pending") or {}).items()
                    if k in QS and isinstance(v, (int, float))}
        except Exception:
            pend = {}
    t0 = time.time()
    with ThreadPoolExecutor(WORKERS) as ex:
        res = list(ex.map(lambda k: _one(k, min(pend.get(k, cut_unix), cut_unix)), order))
    db, qlog, failed = {}, [], {}
    for k, cut, tw, err, capn in res:
        if err:
            qlog.append({"k": k, "status": "ERR", "err": err})
            failed[k] = cut
            continue
        got = 0
        for t in tw:
            d = t.get("t")
            if not d or datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp() < cut:
                continue
            if t["id"] not in db:
                t["qs"] = [k]
                db[t["id"]] = t
                got += 1
            elif k not in db[t["id"]]["qs"]:
                db[t["id"]]["qs"].append(k)
        qlog.append({"k": k, "got": got, "status": "CAP" if len(tw) >= capn else "end"})
    if full:
        try:
            store.kv_set("x_pending", failed)  # الفاشل يُكمَّل أول الدورة الجاية من نقطته
        except Exception as e:
            log.info("X: تعذر حفظ البحوث المؤجلة: %s", str(e)[:80])
    if db:
        try:
            _context(db)
        except SourceDown:
            raise
        except Exception as e:
            log.warning("X: تعذر جلب سياق الردود: %s", str(e)[:120])
    bad = len(failed)
    status = "DONE" if not bad else "PARTIAL"
    if bad > len(order) / 2:
        status = "FAILED_QUERIES"
    if bad:
        log.warning("X: بحوث فشلت: %s", "، ".join(f"{q['k']}: {q.get('err')}" for q in qlog if q.get("status") == "ERR"))
    caps = [q["k"] for q in qlog if q.get("status") == "CAP"]
    if caps:
        log.info("X: بحوث وصلت السقف (ممكن فاتها شي): %s", ",".join(caps))
    try:
        u2, c2 = usage()
        if u2 is not None:
            store.kv_set("x_apify_usage", {"used": round(u2, 3), "cap": c2})
    except Exception:
        u2, c2 = used, cap
    log.info("X (Apify): %s تغريدة من %s بحث في %.0f ث", len(db), len(order), time.time() - t0)
    return list(db.values()), {"status": status, "queries": qlog, "done": len(order) - bad, "total": len(order),
                               "rl": f"apify {u2:.2f}/{c2:.0f}$" if u2 is not None else None,
                               "account": "apify"}
