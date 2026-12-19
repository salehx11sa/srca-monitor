"""X عبر Apify (أداة kaitoeasyapi لسحب التغريدات): بدون متصفح وبدون أي حساب X لصالح، فلا يوجد حساب يُوقف.

تحديث 19 ديس 2026 — «حد الاستخدام العادل» للخطة المجانية:
من 18 ديس صارت الأداة تخدم الحساب المجاني بعدد قليل من التشغيلات في الساعة (~2–3)، والباقي يرجع «نجح» بصفر نتائج
(سجل التشغيل: FREE_QUEUE_BUSY_SKIP)، وكل تشغيل يقبل 5 بحوث كحد أقصى ويتوقف بعد ~4 طلبات. الكود القديم كان يطلق
21 تشغيلًا كل دورة فيُرفض أغلبها بصمت. الحل هنا:
- تشغيل واحد في الدورة (X_APIFY_RUNS) يحمل عدة بحوث (X_APIFY_TERMS) بالتناوب: الأقدم تغطيةً أولًا.
- لكل بحث مؤشر خاص (x_cursor = آخر وقت غُطّي فيه) ← البحث يكمل من نقطته، فلا فجوة مهما تأخر دوره (حد أقصى 24 ساعة).
- سجل التشغيل يُقرأ بعد كل تشغيل: لو «رُفض» (حد الاستخدام) لا يتقدم أي مؤشر وتُعلن الحالة THROTTLED (منبّه الأعطال يراها)،
  ولو توقفت الأداة مبكرًا يتقدم فقط ما ثبت أنه اكتمل.
- الدفع لكل تغريدة ترجع، وحارس يوقفه قبل نفاد الرصيد الشهري.
- سياق الردود (ردًا على / أصل النقاش) يُجلب بالمعرّفات في تشغيل واحد فقط إذا نجح البحث.
- المفتاح: X_APIFY_TOKEN (حساب Apify خاص بالرصد) — لا يُستخدم APIFY_TOKEN لأنه مشترك مع مشاريع أخرى."""
import json, re, time
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..util import log, post, get

ACTOR = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"
API = "https://api.apify.com/v2"
RUN_CHARGE_CAP = 0.012  # أقصى تكلفة للتشغيل الواحد (≈85 تغريدة) — حماية من بحث ينفجر
PARENT_CAP = 8       # أقصى تغريدات سياق (أصل الرد + أصل النقاش) تُجلب في الدورة
FLOOR_H = 24         # أقصى رجوع للخلف لأي بحث (ساعات)
OVERLAP = 120        # ثوانٍ تداخل عند تقديم المؤشر (تغريدات تتأخر فهرستها)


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


def _get_log(run_id):
    try:
        r = get(f"{API}/logs/{run_id}", headers=_h(), retries=1, timeout=20)
        return r.text if r.status_code == 200 else ""
    except Exception:
        return ""


def _parse_log(txt):
    """ملخص سجل التشغيل: هل رُفض بسبب حد الاستخدام؟ كم بحث قبلت الأداة؟ هل توقفت مبكرًا؟"""
    g = lambda pat, d=None: (re.search(pat, txt) or [None, d])[1]
    st = g(r"\[RunSummary\] status=(\w+)")
    return {
        "log": bool(txt),
        "summary": st,
        "throttled": st == "FREE_QUEUE_BUSY_SKIP" or "fair-use limit reached" in txt,
        "accepted": int(g(r"searchTerms=(\d+)", -1)),
        "early": "stopping remaining terms early" in txt,
        "gw": int(g(r"gw_calls=(\d+)", 0)),
        "real": int(g(r"\breal=(\d+)", 0)),
        "capped": int(g(r"capped=(\d+)", 0)),
        "max_items": int(g(r"max_items=(\d+)", 0)),
    }


def _run(body, timeout=150):
    """تشغيل واحد للأداة ← (التغريدات، ملخص السجل). لا يعتبر «نجح» بصفر نتائج نجاحًا حتى يقرأ السجل."""
    r = post(f"{API}/acts/{ACTOR}/runs", params={"waitForFinish": 60, "maxTotalChargeUsd": RUN_CHARGE_CAP},
             json=body, headers=_h(), retries=1, timeout=90)
    if r.status_code == 401:
        raise SourceDown("NO_KEY bad token")
    if r.status_code == 402:
        raise SourceDown("BUDGET رصيد Apify خلص")
    if r.status_code not in (200, 201):
        raise RuntimeError(f"HTTP{r.status_code} {r.text[:100]}")
    run = (r.json() or {}).get("data") or {}
    rid, t_end = run.get("id"), time.time() + timeout
    while run.get("status") in ("READY", "RUNNING") and time.time() < t_end:
        r = get(f"{API}/actor-runs/{rid}", params={"waitForFinish": 60}, headers=_h(), retries=1, timeout=90)
        run = (r.json() or {}).get("data") or run
    if run.get("status") != "SUCCEEDED":
        raise RuntimeError(f"RUN_{run.get('status')}")
    r = get(f"{API}/datasets/{run.get('defaultDatasetId')}/items", params={"clean": 1, "format": "json"},
            headers=_h(), retries=1, timeout=40)
    d = r.json() if r.status_code == 200 else None
    if not isinstance(d, list):
        raise RuntimeError("BAD_RESPONSE")
    tw = [t for t in d if isinstance(t, dict) and t.get("type") == "tweet" and t.get("id")]
    info = _parse_log(_get_log(rid))
    info["run"], info["started"] = rid, run.get("startedAt")
    return tw, info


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
    if fetch:
        try:
            ctx, ci = _run({"tweetIDs": fetch, "maxItems": max(20, len(fetch))}, timeout=120)
            if ci.get("throttled"):
                log.info("X: سياق الردود مؤجل (حد الاستخدام المجاني)")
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


def collect(cut_unix, keys=None, use_pending=True):
    """يرجع (قائمة التغريدات بالشكل المختصر، الحالة). keys=None ← التناوب على كل البحوث بمؤشراتها."""
    if not config.X_APIFY_TOKEN:
        raise SourceDown("NO_KEY")
    from .. import store
    used, cap = usage()
    if used is not None and used >= cap - config.X_APIFY_MARGIN:
        raise SourceDown(f"BUDGET رصيد Apify للرصد {used:.2f}$ من {cap:.0f}$")
    full = not keys and use_pending
    now_u = int(time.time())
    floor = now_u - FLOOR_H * 3600
    cur = {}
    if full:
        try:
            cur = {k: int(v) for k, v in (store.kv_get("x_cursor") or {}).items()
                   if k in QS and isinstance(v, (int, float))}
        except Exception:
            cur = {}
        old = {}
        try:  # ترحيل: البحوث المؤجلة من الكود القديم تبدأ من نقطتها
            old = {k: int(v) for k, v in (store.kv_get("x_pending") or {}).items() if k in QS}
        except Exception:
            pass
        for k in QS:
            cur.setdefault(k, old.get(k, cut_unix))
            cur[k] = max(cur[k], floor)
    pool = [k for k in (keys or QS) if k in QS] or list(QS)[:1]
    db, qlog, done_keys, throttled, notes = {}, [], [], False, []
    t0 = time.time()
    for _ in range(max(1, config.X_APIFY_RUNS)):
        left = [k for k in pool if k not in done_keys and k not in [q["k"] for q in qlog]]
        if not left:
            break
        batch = _pick(left, cur, config.X_APIFY_TERMS) if full else left[:config.X_APIFY_TERMS]
        terms = [f"({QS[k]}) since_time:{cur.get(k, cut_unix) if full else cut_unix}" for k in batch]
        try:
            tw, info = _run({"searchTerms": terms, "maxItems": config.X_APIFY_MAX, "queryType": "Latest"})
        except SourceDown:
            raise
        except Exception as e:
            for k in batch:
                qlog.append({"k": k, "status": "ERR", "err": f"{type(e).__name__}: {str(e)[:80]}"})
            notes.append("ERR")
            break
        conv = [_conv(t) for t in tw]
        per = {k: 0 for k in batch}
        for t in conv:
            if not t.get("t"):
                continue
            hit = [k for k in batch if _match(k, t)] or batch[:1]
            for k in hit:
                per[k] += 1
            if t["id"] not in db:
                t["qs"] = hit
                db[t["id"]] = t
            else:
                db[t["id"]]["qs"] = sorted(set(db[t["id"]]["qs"]) | set(hit))
        if info["throttled"] or (not info["log"] and not conv):
            throttled = True
            for k in batch:
                qlog.append({"k": k, "status": "THROTTLED"})
            notes.append("THROTTLED" if info["throttled"] else "NOLOG")
            break  # لا نطلق تشغيلًا ثانيًا وهو مرفوض — قد يُحسب علينا
        n_ok = len(batch) if info["accepted"] < 0 else min(len(batch), info["accepted"])
        if info["early"]:
            last = max([i for i, k in enumerate(batch) if per[k]] or [-1])
            n_ok = min(n_ok, last + 1 if info["real"] else min(info["gw"], n_ok))
            notes.append("EARLY")
        started = _ts(info.get("started")) or now_u
        for i, k in enumerate(batch):
            if i < n_ok:
                done_keys.append(k)
                if full:
                    cur[k] = max(cur.get(k, 0), started - OVERLAP)
                capd = per[k] >= config.X_APIFY_MAX // max(1, len(batch)) and info["capped"]
                qlog.append({"k": k, "got": per[k], "status": "CAP" if capd else "end"})
            else:
                qlog.append({"k": k, "status": "CUT"})
    if full:
        try:
            store.kv_set("x_cursor", cur)
            store.kv_set("x_pending", {})
        except Exception as e:
            log.info("X: تعذر حفظ مؤشرات البحوث: %s", str(e)[:80])
    if db and not throttled and config.X_APIFY_CONTEXT:
        try:
            _context(db)
        except SourceDown:
            raise
        except Exception as e:
            log.warning("X: تعذر جلب سياق الردود: %s", str(e)[:120])
    lag = round((now_u - min(cur.values())) / 3600, 1) if cur else None
    status = "THROTTLED" if throttled else ("DONE" if done_keys else "FAILED_QUERIES")
    caps = [q["k"] for q in qlog if q.get("status") == "CAP"]
    if caps:
        log.info("X: بحوث وصلت السقف (ممكن فاتها شي): %s", ",".join(caps))
    try:
        u2, c2 = usage()
        if u2 is not None:
            store.kv_set("x_apify_usage", {"used": round(u2, 3), "cap": c2})
    except Exception:
        u2, c2 = used, cap
    log.info("X (Apify): %s تغريدة، %s بحث مكتمل %s في %.0f ث", len(db), len(done_keys), ",".join(notes), time.time() - t0)
    rl = f"apify {u2:.2f}/{c2:.0f}$" if u2 is not None else "apify"
    if lag is not None:
        rl += f" lag={lag}h"
    return list(db.values()), {"status": status, "queries": qlog, "done": len(done_keys),
                               "total": len(pool) if not full else len(QS), "rl": rl, "account": "apify",
                               "keys": "".join(done_keys) + ("" if not notes else " " + ",".join(notes))}


def _ts(s):
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None
