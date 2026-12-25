"""X عبر Apify: بدون متصفح وبدون أي حساب X لصالح، فلا يوجد حساب يُوقف.

الأساسي: x_xfeed.py (كل البحوث كل نصف ساعة). الاحتياط: memo23/x-twitter-search-scraper هنا، ينام ما دام الأساسي يغطي،
ويشتغل لحاله لأي بحث تأخرت تغطيته ساعتين ونصف (X_RUN_EVERY_MIN).
- مؤشر واحد مشترك لكل بحث (x_cursor = آخر وقت غُطّي فيه) ← التبديل بين الأداتين بلا فجوة ولا تكرار (حد أقصى 24 ساعة).
- حدود memo23 المجانية: 10 تشغيلات في اليوم (تتجدد 00:00 UTC) و100 تغريدة للتشغيل. 0.005$ للتشغيل + 0.0004$ للتغريدة.
- سجل memo23 يذكر كل بحث وعدد نتائجه: يتقدم مؤشر ما اكتمل فقط. صفر بسبب ضيق الوقت أو السقف لا يُعد اكتمالًا.
- سياق الردود من المحفوظ فقط إلا إذا X_APIFY_CONTEXT=1.
- المفتاح: X_APIFY_TOKEN (حساب Apify خاص بالهلال)."""
import json, re, time
from datetime import datetime
from pathlib import Path

from .. import config
from ..util import RIYADH, log, parse_dt, post, get

ACTOR = "memo23~x-twitter-search-scraper"
API = "https://api.apify.com/v2"
START_USD, TWEET_USD = 0.005, 0.0004  # رسوم التشغيل، وسعر التغريدة
MIN_TWEETS = 20      # أقل سقف مفيد للتشغيل (صفحة واحدة)
PARENT_CAP = 8       # أقصى تغريدات سياق (أصل الرد + أصل النقاش) تُجلب إذا فُعّل X_APIFY_CONTEXT
FLOOR_H = 24         # أقصى رجوع للخلف لأي بحث (ساعات)
OVERLAP = 120        # ثوانٍ تداخل عند تقديم المؤشر (تغريدات تتأخر فهرستها)


class SourceDown(Exception):
    pass


def _qs():
    """يقرأ كلمات البحث من x_collector.js حتى تبقى مصدرًا واحدًا."""
    js = (Path(__file__).parent / "x_collector.js").read_text(encoding="utf-8")
    global NEG
    neg = NEG = re.search(r"const NEG = '([^']*)'", js).group(1)
    block = js[js.index("S.QS = {"):js.index("};", js.index("S.QS = {"))]
    out = {}
    for m in re.finditer(r"^\s*([A-Z]):\s*'([^']*)'(\s*\+\s*NEG)?", block, re.M):
        out[m.group(1)] = m.group(2) + (neg if m.group(3) else "")
    if len(out) < 10:
        raise SourceDown("BAD_QUERIES")
    return out


NEG = ""
QS = _qs()


def _h():
    return {"Authorization": "Bearer " + config.X_APIFY_TOKEN}


def usage():
    """(المصروف هذا الشهر، الحد بالدولار، الأيام الباقية على التجديد) — أو (None, None, None) لو تعذر."""
    try:
        r = get(API + "/users/me/limits", headers=_h(), retries=1, timeout=20)
        if r.status_code == 401:
            raise SourceDown("NO_KEY bad token")
        d = r.json().get("data", {})
        used = float((d.get("current") or {}).get("monthlyUsageUsd") or 0)
        cap = float((d.get("limits") or {}).get("maxMonthlyUsageUsd") or 5)
        end = _ts((d.get("monthlyUsageCycle") or {}).get("endAt"))
        days = max(0.1, (end - time.time()) / 86400) if end else 30.0
        return used, cap, days
    except SourceDown:
        raise
    except Exception as e:
        log.warning("X: تعذر قراءة رصيد Apify: %s", str(e)[:100])
        return None, None, None


def _budget(used, cap, days):
    """سقف تغريدات هذا التشغيل: ضعف النصيب العادل من الرصيد الباقي (يسمح بالذروة، ويصحح نفسه بعدها)."""
    if used is None:
        return min(40, config.X_RUN_TWEETS)
    left = cap - config.X_APIFY_MARGIN - used
    if left < START_USD + MIN_TWEETS * TWEET_USD:
        raise SourceDown(f"BUDGET رصيد Apify للرصد {used:.2f}$ من {cap:.0f}$")
    runs = max(1.0, days * min(config.X_RUNS_DAY, 1440 / config.X_RUN_EVERY_MIN))
    n = int((min(left, 2 * left / runs) - START_USD) / TWEET_USD)
    return max(MIN_TWEETS, min(config.X_RUN_TWEETS, n))


def _get_log(run_id):
    try:
        r = get(f"{API}/logs/{run_id}", headers=_h(), retries=1, timeout=20)
        return r.text if r.status_code == 200 else ""
    except Exception:
        return ""


_nq = lambda q: re.sub(r'[\\"\s]+', " ", q or "").strip()  # توحيد نص البحث للمقارنة (علامات التنصيص والهروب)
_LOG_Q = re.compile(r"\[SEARCH\] (.*?) \[(?:Latest|Top|Media)\]: (\d+) tweet")


def _parse_log(txt, terms, max_items):
    """ملخص السجل: أي بحث اكتمل فعلًا وكم رجّع، وهل رُفض التشغيل (الحد اليومي)."""
    done, total, dead, seen = {}, 0, False, 0
    want = {_nq(t): i for i, t in enumerate(terms)}
    for ln in (txt or "").splitlines():
        if "[deadline]" in ln and "stopping" in ln:
            dead = True  # أي بحث يُذكر بعدها لم يكتمل (حتى لو كُتب له صفر)
        m = _LOG_Q.search(ln)
        if not m:
            continue
        n = int(m.group(2))
        seen += 1
        total += n
        i = want.get(_nq(m.group(1)))
        if i is not None and not dead and total < max_items:
            done[i] = n
    lim = re.search(r"\[LIMITS\][^\n]*?run (\d+) of (\d+)", txt or "")
    return {"log": bool(txt), "done": done, "dead": dead, "full": total >= max_items,
            "throttled": bool(txt) and not seen and "[LIMITS]" in txt,
            "runs": f"{lim.group(1)}/{lim.group(2)}" if lim else ""}


def _run(body, cap_usd, actor=ACTOR, secs=300):
    """تشغيل واحد للأداة ← (الصفوف، نص السجل، وقت البداية)."""
    # بلا إعادة محاولة عند الإطلاق: طلب مكرر = تشغيل ثانٍ محسوب من العشرة
    r = post(f"{API}/acts/{actor}/runs", params={"waitForFinish": 60, "maxTotalChargeUsd": round(cap_usd, 4), "timeout": secs},
             json=body, headers=_h(), retries=0, timeout=90)
    if r.status_code == 401:
        raise SourceDown("NO_KEY bad token")
    if r.status_code == 402:
        raise SourceDown("BUDGET رصيد Apify خلص")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"HTTP{r.status_code} {r.text[:100]}")
    run = (r.json() or {}).get("data") or {}
    rid, t_end = run.get("id"), time.time() + secs + 30
    while run.get("status") in ("READY", "RUNNING") and time.time() < t_end:
        r = get(f"{API}/actor-runs/{rid}", params={"waitForFinish": 60}, headers=_h(), retries=1, timeout=90)
        run = (r.json() or {}).get("data") or run
    memo = actor == ACTOR
    if run.get("status") not in (("SUCCEEDED", "TIMED-OUT") if memo else ("SUCCEEDED",)):
        raise RuntimeError(f"RUN_{run.get('status')} {run.get('statusMessage') or ''}"[:110])
    r = get(f"{API}/datasets/{run.get('defaultDatasetId')}/items", params={"clean": 1, "format": "json"},
            headers=_h(), retries=1, timeout=40)
    d = r.json() if r.status_code == 200 else None
    if not isinstance(d, list):
        raise RuntimeError("BAD_RESPONSE")
    if memo:
        tw = [t for t in d if isinstance(t, dict) and t.get("type") in ("tweet", "reply") and t.get("tweetId")]
    else:
        tw = [t for t in d if isinstance(t, dict) and t.get("item_type") == "tweet" and t.get("id")]
    if d and not tw:
        raise RuntimeError("BAD_FIELDS")  # تغيّر شكل المخرجات: عطل صريح بدل صفر صامت
    return tw, _get_log(rid) if memo else "", _ts(run.get("startedAt"))


def _conv(t):
    """صف الأداة ← نفس الشكل المختصر اللي يرجعه x_collector.js (عشان باقي الكود ما يتغير)."""
    d = parse_dt(t.get("createdAt"))
    tx = t.get("text") or ""
    rid = str(t.get("inReplyToTweetId") or "")
    at = re.match(r"\s*@(\w+)", tx) if rid else None  # الأداة لا ترجع اسم صاحب الأصل؛ يُؤخذ من أول إشارة في الرد
    qt = t.get("quotedText") or ""
    return {
        "id": str(t["tweetId"]), "sn": t.get("authorHandle") or "", "nm": t.get("authorName") or "",
        "vt": "Blue" if t.get("authorVerified") else "", "loc": t.get("authorLocation") or "", "fo": t.get("authorFollowers"),
        "t": d.isoformat().replace("+00:00", "Z") if d else None, "tx": tx,
        "rp": at.group(1) if at else "", "rpId": rid, "conv": str(t.get("conversationId") or ""),
        "rt": bool(t.get("isRetweet")),
        "qt": f"@{_name(t.get('quotedAuthor'))}: {qt}" if qt or t.get("isQuote") else "",
        "md": ",".join(["photo"] * len(t.get("photos") or []) + ["video"] * len(t.get("videos") or [])),
        "m": {"rep": t.get("replies"), "rt": t.get("retweets"), "like": t.get("likes"),
              "q": t.get("quotes"), "views": t.get("views")},
    }


def _name(a):
    if isinstance(a, dict):
        a = a.get("handle") or a.get("username") or a.get("name")
    return str(a or "").lstrip("@")


_TOK = re.compile(r'"([^"]+)"|(\S+)')


def _groups(q):
    """البحث ← مجموعات «أو»: لازم كلمة من كل مجموعة (تقريب محلي لمعرفة أي بحث جاب التغريدة)."""
    out, depth, cur, top = [], 0, "", ""
    for ch in q:
        if ch == "(":
            if depth == 0 and cur.strip():
                top += " " + cur
                cur = ""
            depth += 1
            if depth == 1:
                continue
        elif ch == ")":
            depth -= 1
            if depth == 0:
                out.append(cur)
                cur = ""
                continue
        cur += ch
    top += " " + cur

    def toks(part):
        r = []
        for m in _TOK.finditer(part):
            w = (m.group(1) or m.group(2) or "").strip()
            if not w or w == "OR" or w.startswith("-") or w.startswith("since_") or w.startswith("until_"):
                continue
            w = w.split(":", 1)[1] if w.startswith(("to:", "from:")) else w
            r.append(w.lstrip("@").lower())
        return [x for x in r if x]
    groups = [toks(g) for g in out]
    if " OR " in f" {top} ":  # كلمات خارج الأقواس بينها OR = مجموعة «أو» واحدة
        groups.append(toks(top))
    else:  # كلمات خارج الأقواس بلا OR = كل كلمة لازمة (مثل 997)
        groups += [[w] for w in toks(top)]
    return [g for g in groups if g]


_G = {}


def _match(k, t):
    g = _G.get(k) or _G.setdefault(k, _groups(QS[k]))
    hay = " ".join([t.get("tx", ""), t.get("qt", ""), t.get("sn", ""), t.get("rp", "")]).lower().replace("#", "")
    return all(any(w.replace("#", "") in hay for w in grp) for grp in g)


def _pick(keys, cur, n):
    """الأقدم تغطيةً أولًا؛ عند التساوي ترتيب الكلمات الأصلي (الأهم أولًا)."""
    order = list(QS)
    return sorted(keys, key=lambda k: (cur.get(k, 0), order.index(k)))[:n]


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
    if fetch and config.X_APIFY_CONTEXT:
        try:
            ctx, _, _ = _run({"tweetUrls": fetch, "maxItems": max(20, len(fetch))}, START_USD + 0.003 * len(fetch))
            for t in ctx:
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


def _slot():
    """هل حان وقت تشغيل جديد؟ يرجع (حالة المواعيد، None) أو (الحالة، وقت التشغيل القادم)."""
    from .. import store
    st = store.kv_get("x_slot") or {}
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time()))  # عدّاد الأداة يتجدد 00:00 UTC
    if st.get("day") != day:
        st.update(day=day, n=0)
    # تعثر مرة: محاولة أسرع بعد ساعة. تعثر متكرر: الموعد العادي (حتى لا تُحرق التشغيلات العشرة ولا بحث الويب)
    wait = 60 if st.get("fails") == 1 else config.X_RUN_EVERY_MIN
    nxt = (st.get("last") or 0) + wait * 60
    if st["n"] >= config.X_RUNS_DAY:
        nxt = max(nxt, (int(time.time()) // 86400 + 1) * 86400)
    return st, (nxt if time.time() < nxt - 300 else None)  # 5 دقائق سماح لأن الدورة لا تبدأ بالثانية


def _reserve(cur, keys, usage3, full, slot):
    """تشغيل واحد لـ memo23 للبحوث المطلوبة ← (db، المكتمل، ملاحظات، مرفوض؟)."""
    from .. import store
    max_items = _budget(*usage3)
    batch = _pick(keys, cur, len(keys))
    qmax = min(max_items, config.X_QUERY_TWEETS, max(20, max_items // 3))  # حتى لا يأكل بحث كثيف حصة غيره
    terms = [f"({QS[k]}) since_time:{cur[k]}" for k in batch]
    if full:
        slot["n"] = slot.get("n", 0) + 1
        store.kv_set("x_slot", slot)
    tw, txt, started = _run({"searchQueries": terms, "searchType": "Latest", "maxItems": max_items,
                             "maxTweetsPerQuery": qmax, "includeProfile": False}, START_USD + (max_items + 5) * TWEET_USD)
    info = _parse_log(txt, terms, max_items)
    db, per, by_q = {}, {k: 0 for k in batch}, {_nq(q): k for q, k in zip(terms, batch)}
    for raw in tw:
        t = _conv(raw)
        if not t.get("t"):
            continue
        k0 = by_q.get(_nq(raw.get("searchQuery")))
        hit = sorted({k for k in batch if _match(k, t)} | ({k0} if k0 else set())) or batch[:1]
        per[k0 or hit[0]] += 1
        if t["id"] not in db:
            t["qs"] = hit
            db[t["id"]] = t
    ok = [batch[i] for i in sorted(info["done"])]
    if not info["log"]:  # تعذر قراءة السجل: يكتمل فقط ما رجّع شيئًا والسقف لم يُبلغ
        ok = [k for k in batch if per[k]] if len(tw) < max_items else []
    caps = "".join(k for k in ok if per[k] >= qmax)
    notes = [n for n, on in (("DEADLINE", info["dead"]), ("FULL", info["full"]), ("NOLOG", not info["log"]),
                             ("CAP:" + caps, caps), ("run=" + info["runs"], info["runs"])) if on]
    return db, {k: started or time.time() for k in ok}, notes, info["throttled"] and not db


def collect(cut_unix, keys=None, use_pending=True):
    """يرجع (قائمة التغريدات بالشكل المختصر، الحالة). keys=None ← دورة كاملة بمؤشراتها."""
    if not config.X_APIFY_TOKEN:
        raise SourceDown("NO_KEY")
    from .. import store
    from . import x_xfeed
    full = not keys and use_pending
    now_u = int(time.time())
    cur = {}
    if full:
        try:
            cur = {k: int(v) for k, v in (store.kv_get("x_cursor") or {}).items()
                   if k in QS and isinstance(v, (int, float))}
        except Exception:
            cur = {}
    for k in QS:
        cur[k] = max(cur.get(k, cut_unix), now_u - FLOOR_H * 3600)
    used, cap, days = usage()

    # 1) الأساسي
    db, done, notes, err, runs, sec = {}, {}, [], "", 0, 0
    n = x_xfeed.budget(used, cap, days) if config.X_XFEED else None
    if n:
        r = x_xfeed.sweep(QS, cur, n, _run, only=None if full else 2)
        db, done, err, runs, sec = r["db"], r["done"], r["err"], r["runs"], r["sec"]
        notes = [f"xfeed={runs}/{r['total']}", f"{sec}s", f"slow={r['slow']}s"] + r["notes"]
        if err:
            notes.append("err=" + err)
    elif config.X_XFEED:
        err = f"BUDGET رصيد Apify للرصد {used:.2f}$ من {cap:.0f}$"
    main_ok = bool(done)
    _advance(cur, done)

    # 2) الاحتياط: فقط لما تأخرت تغطيته ساعتين ونصف، وفي موعد memo23
    late = [k for k in QS if now_u - cur[k] >= config.X_RUN_EVERY_MIN * 60 - 300]
    reserve, throttled, r_err, nxt = False, False, "", None
    if full and late:
        slot, nxt = _slot()
        if not nxt:
            # تُسجَّل المحاولة قبل بدايتها: أي عطل ينتظر موعده ولا يتكرر كل نصف ساعة
            slot.update(last=now_u, fails=(slot.get("fails") or 0) + 1)
            store.kv_set("x_slot", slot)
            try:
                db2, done2, notes2, throttled = _reserve(cur, late, (used, cap, days), full, slot)
                for i, t in db2.items():
                    db.setdefault(i, t)
                _advance(cur, done2)
                done.update(done2)
                notes += ["memo:" + "".join(done2)] + notes2
                reserve = bool(done2 or db2)
                if reserve:
                    slot["fails"] = 0
                    store.kv_set("x_slot", slot)
            except SourceDown as e:
                r_err = str(e)
            except Exception as e:
                r_err = f"{type(e).__name__}: {str(e)[:90]}"
    if full:
        store.kv_set("x_cursor", cur)

    if not done and not db:
        if throttled:
            status = "THROTTLED"
        elif full and (nxt or not late):  # الأساسي تعثر والاحتياط لم يحن موعده: لا يُحكم على الدورة
            return [], {"status": "NOT_DUE", "rl": f"xfeed تعثر ({err}) والاحتياط " + (
                "next=" + datetime.fromtimestamp(nxt, RIYADH).strftime("%H:%M") if nxt else "ينتظر")}
        else:
            raise SourceDown(f"xfeed: {err or '-'} | memo: {r_err or '-'}"[:140])
    else:
        status = "DONE" if main_ok else "DONE_RESERVE"
    if db:
        try:
            _context(db)
        except SourceDown:
            raise
        except Exception as e:
            log.warning("X: تعذر جلب سياق الردود: %s", str(e)[:120])
    u2, c2, _ = usage()
    if u2 is None:
        u2, c2 = used, cap
    else:
        store.kv_set("x_apify_usage", {"used": round(u2, 3), "cap": c2})
    log.info("X (Apify): %s تغريدة، %s بحث مكتمل، %s", len(db), len(done), " ".join(notes))
    rl = (f"apify {u2:.2f}/{c2:.0f}$" if u2 is not None else "apify") + (f" max={n}" if n else "")
    if full:
        rl += f" lag={round((now_u - min(cur.values())) / 3600, 1)}h"
    return list(db.values()), {"status": status, "done": len(done), "total": len(QS), "rl": " ".join([rl] + notes),
                               "account": "apify", "keys": "".join(done)}


def _advance(cur, done):
    for k, started in done.items():
        cur[k] = max(cur[k], int(started) - OVERLAP)


def _ts(s):
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None
