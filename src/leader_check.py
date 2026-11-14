"""leader_check.py

ピラティスの店長・リーダーが「キャリアラダー」の基準をクリアしているかを毎月チェックし、
① 松崎さんへSlack DMで下書きを送る → ② 松崎さんがOK(✅リアクション or スレッドに「OK」)
→ ③ 1人ずつ本人へ個別DMで送る、までを行う（2026-11-14 チャンネル投稿→個別DMに変更）。

【基準（キャリアラダー）】
- リーダー : 前月レッスン75本以上（立候補・オーナー判断は人が判断）
- 店長へ   : バリュー8点以上 / 直近3ヶ月平均レッスン100本以上
             / 店舗契約率50%以上(2ヶ月連続) / 店舗退会率3%以下(2ヶ月連続)
- 店長の降格: バリュー8点未満 / スタッフ満足度3点以下 / 店舗契約率30%以下(3ヶ月連続)

【データ】
- レッスン数 : ペンギン「担当者別 売上・客数」CSV の消化客数（monthly_ranking と同じ）
- 店舗契約率 : 「KOSHIKI×La pilates実績」スプシの「契約率」タブ
- 店舗退会率 : 同スプシ「解約率」タブ（解約数 ÷ 月末時点会員数）
- バリュー   : 「バリュー360度評価（回答）」スプシの「相互評価」タブ（value360_tabs.py が作る・他者評価のみ）
- スタッフ満足度: 仕組みが無いので「未計測」と表示
- 対象者     : data/leader_roster.json

使い方:
    python3 src/leader_check.py --dry                 # 前月分を計算して表示だけ
    python3 src/leader_check.py --dry --month 2026-10
    python3 src/leader_check.py --auto                # 定期実行用（下書きDM→OK確認→投稿）
    python3 src/leader_check.py --post-now --month 2026-10   # OK済みとして即個別送信（手動用）
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
import monthly_ranking as mr                       # noqa: E402
from common import (PROJECT_ROOT, get_gspread_client, slack_bot_token,  # noqa: E402
                    slack_post_message)

JST = timezone(timedelta(hours=9))

JISSEKI_SSID = "1K0_PP4mGQBHzzKYOo2E8bulcwSJJVShS8JK875bdoZA"   # KOSHIKI×La pilates実績
VALUE_SSID = "1IBqXAe_QCpfaDwhf03dD5NknC6_xUz85jjTCkSeTqF8"     # バリュー360度評価（回答）
VALUE_TAB = "相互評価"

LEADER_CHANNEL = "C08QUNMTADR"     # #ピラティス_リーダー
MATSUZAKI_UID = "U05J3802C9H"      # 松崎さん（承認のDM先）
SLACK_WS = "koshikitalk"

ROSTER = PROJECT_ROOT / "data" / "leader_roster.json"
STATE_DIR = PROJECT_ROOT / "data" / "leader_check"
STATE_FILE = STATE_DIR / "state.json"
OUTBOX = STATE_DIR / "outbox"

# 基準値
LEADER_LESSONS = 75
TENCHO_LESSONS_AVG = 100
VALUE_MIN = 8.0
STORE_CONTRACT_MIN = 50.0
STORE_CANCEL_MAX = 3.0
DEMOTE_CONTRACT = 30.0

OK_REACTIONS = {"white_check_mark", "heavy_check_mark", "ok", "ok_hand", "+1",
                "ok_woman", "woman-gesturing-ok", "man-gesturing-ok", "maru"}


# ── 期間ユーティリティ ───────────────────────────────────────
def prev_months(year: int, month: int, n: int) -> list:
    """(year, month) を含めて過去 n ヶ月 [(y,m), ...]（新しい順）"""
    out = []
    y, m = year, month
    for _ in range(n):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def ym_label(y: int, m: int) -> str:
    return f"{y}年{m}月"


def phase_text(today: datetime) -> list:
    """昇格スケジュール上の「今どの時期か」を返す（投稿の冒頭に入れる）
    年内=いつでも立候補OK／2027年〜 前期:12〜4月に2ヶ月連続達成→5月面談→6月就任
    後期:6〜11月に2ヶ月連続達成→12月面談→翌1月就任（2026-11-14 La pilates本部 友香さん回答）"""
    y, m = today.year, today.month
    if (y, m) < (2027, 1):
        return ["📅 店長の条件を2ヶ月連続で達成すれば昇格面談へ",
                "2027年1月からは年2回（前期と後期）になります"]
    if m in (1, 2, 3, 4):
        return ["📅 今は前期のチャレンジ期間（12月〜4月）",
                "店長の条件を2ヶ月連続で達成",
                "→ 5月に昇格面談 → 6月に就任"]
    if m == 5:
        return ["📅 今月は前期の昇格面談です", "→ 6月に就任",
                "後期のチャレンジは6月〜11月です"]
    if 6 <= m <= 11:
        return ["📅 今は後期のチャレンジ期間（6月〜11月）",
                "店長の条件を2ヶ月連続で達成",
                "→ 12月に昇格面談 → 翌年1月に就任"]
    return ["📅 今月は後期の昇格面談です（→ 1月に就任）",
            "前期のチャレンジ期間（12月〜4月）も始まります"]


# ── データ取得 ──────────────────────────────────────────────
def load_roster() -> dict:
    return json.loads(ROSTER.read_text(encoding="utf-8"))


def load_lessons(y: int, m: int):
    """{(店舗, NICK): 本数}, {NICK: [(店舗,本数)...]} を返す。CSVが無ければ None"""
    if not mr._find_lesson_csv(y, m):
        return None
    saved = mr.TOP_N
    mr.TOP_N = 100000
    try:
        items, _ = mr.load_lesson_ranking(y, m)
    finally:
        mr.TOP_N = saved
    by_nick = {}
    for x in items:
        by_nick.setdefault(x["name"].upper(), []).append((x["store"], x["value"]))
    return by_nick


def lesson_of(by_nick, nick: str, store: str):
    """店舗が一致する行を優先。無ければ店舗名なしの行（ペンギンは自店スタッフに店舗名が付かない）"""
    if by_nick is None:
        return None
    rows = by_nick.get(nick.upper(), [])
    for s, v in rows:
        if s == store:
            return v
    blanks = [v for s, v in rows if not s]
    if len(blanks) == 1:
        return blanks[0]
    if len(rows) == 1 and not blanks:
        return None          # 同じニックネームの別店舗の人しかいない
    return 0 if not rows else None


def _num(s):
    try:
        return float(str(s).replace("%", "").replace(",", "").strip())
    except ValueError:
        return None


def _store_key(s: str) -> str:
    return re.sub(r"\s|\(.*|（.*|店$", "", str(s).split("\n")[0]).strip()


def load_store_rates(gc) -> tuple:
    """契約率 {(店舗,y,m): %} と 退会率 {(店舗,y,m): %} を返す"""
    sh = mr_retry(gc.open_by_key, JISSEKI_SSID)

    contract = {}
    rows = mr_retry(sh.worksheet("契約率").get_all_values)
    hdr = rows[0]
    store_cols = {}
    for i, h in enumerate(hdr):
        if h.strip() and i > 0:
            store_cols[_store_key(h)] = i       # 新規数の列。契約率は +2
    for r in rows[2:]:
        mt = re.match(r"(\d{4})年(\d{1,2})月", r[0] if r else "")
        if not mt:
            continue
        y, m = int(mt.group(1)), int(mt.group(2))
        for st, i in store_cols.items():
            den, num = _num(r[i]) if i < len(r) else None, _num(r[i + 1]) if i + 1 < len(r) else None
            if den:
                contract[(st, y, m)] = round(num / den * 100) if num is not None else None

    cancel = {}
    rows = mr_retry(sh.worksheet("解約率").get_all_values)
    top, hdr = rows[0], rows[1]
    blocks = {}
    cur = None
    for i, t in enumerate(top):
        if t.strip():
            cur = t.strip()
        if cur and i > 0 and hdr[i].strip():
            blocks.setdefault(cur, {})[_store_key(hdr[i])] = i
    cxl = blocks.get("解約数", {})
    mem = blocks.get("月末時点会員数", {})
    for r in rows[2:]:
        mt = re.match(r"(\d{4})年(\d{1,2})月", r[0] if r else "")
        if not mt:
            continue
        y, m = int(mt.group(1)), int(mt.group(2))
        for st, i in cxl.items():
            j = mem.get(st)
            c = _num(r[i]) if i < len(r) else None
            n = _num(r[j]) if j is not None and j < len(r) else None
            if c is not None and n:
                cancel[(st, y, m)] = round(c / n * 100, 1)
    return contract, cancel


def load_values(gc) -> tuple:
    """{(店舗, NICK): 相互評価の総合}, いつの相互評価か（表示用）
    「相互評価」タブ（value360_tabs.py が作る・月ごと・新しい月が上・自分の点は除く）を読み、
    その人のいちばん新しい月の総合を使う"""
    sh = mr_retry(gc.open_by_key, VALUE_SSID)
    rows = mr_retry(sh.worksheet(VALUE_TAB).get_all_values)
    out, month_of = {}, {}
    h_idx = next((i for i, r in enumerate(rows) if "総合" in r and "スタッフ" in r), None)
    if h_idx is None:
        return out, ""
    hdr = rows[h_idx]
    i_st, i_nm, i_avg = hdr.index("店舗"), hdr.index("スタッフ"), hdr.index("総合")
    cur = ""
    for r in rows[h_idx + 1:]:
        if r and r[0].startswith("■"):
            cur = r[0].lstrip("■ ").strip()
            continue
        if len(r) <= i_avg:
            continue
        key = (_store_key(r[i_st]), r[i_nm].strip().upper())
        v = _num(r[i_avg])
        if v is not None and key not in out:          # 新しい月が上なので最初に出てきた値が最新
            out[key] = v
            month_of[key] = cur
    ms = list(month_of.values())
    latest = max(set(ms), key=ms.count) if ms else ""
    return out, (latest.replace("分", "") + "の相互評価") if latest else ""


def mr_retry(fn, *a, **k):
    from store_summary_reader import with_retry
    return with_retry(fn, *a, **k)


# ── 判定 ────────────────────────────────────────────────────
def judge(year: int, month: int) -> dict:
    roster = load_roster()
    gc = get_gspread_client()
    contract, cancel = load_store_rates(gc)
    values, value_title = load_values(gc)
    m3 = prev_months(year, month, 3)                # 対象月を含む直近3ヶ月
    m4 = prev_months(year, month, 4)                # 前月の3ヶ月平均にもう1ヶ月必要
    lessons = {ym: load_lessons(*ym) for ym in m4}

    # 参考: 個人契約率（対象月・全店合算）。合否には使わない
    personal = {}
    try:
        from contract_rate_alert import collect_staff, _STORE_PREFIX_RE
        for (_st, staff), v in collect_staff(gc, year, month).items():
            nm = _STORE_PREFIX_RE.sub("", staff).strip() or staff
            nm = mr._split_store(nm)[1].upper()
            e = personal.setdefault(nm, {"new": 0, "contract": 0})
            e["new"] += v["new"]
            e["contract"] += v["contract"]
    except Exception as e:
        print(f"  ⚠️ 個人契約率の取得に失敗(参考なので無視): {e}")

    people = []
    for p in roster["members"]:
        st, nick = p["store"], p["nick"].upper()
        les = [lesson_of(lessons[ym], nick, st) for ym in m4]
        c3 = [contract.get((st, y, m)) for (y, m) in m3]
        x3 = [cancel.get((st, y, m)) for (y, m) in m3]
        val = values.get((st, nick))
        people.append({**p, "nick": nick, "lessons": les, "contract3": c3,
                       "cancel3": x3, "value": val, "months": m3,
                       "personal": personal.get(nick)})
    return {"year": year, "month": month, "months": m3, "people": people,
            "value_title": value_title,
            "lesson_ready": lessons[m3[0]] is not None,
            "store_ready": all(contract.get((p["store"], year, month)) is not None
                               and cancel.get((p["store"], year, month)) is not None
                               for p in roster["members"])}


def _pct(v):
    return "—" if v is None else f"{v:g}%"


COND_SHORT = ["レッスン", "バリュー", "契約率", "退会率"]


def same_window(a: tuple, b: tuple) -> bool:
    """2ヶ月連続の数え方が同じ期間に入るか（年内／前期12〜4月／後期6〜11月）"""
    def wid(ym):
        y, m = ym
        if ym <= (2026, 12):
            return ("年内",)
        if m == 12:
            return ("前期", y + 1)
        if m <= 4:
            return ("前期", y)
        if 6 <= m <= 11:
            return ("後期", y)
        return None            # 5月は面談の月（期間外）
    wa, wb = wid(a), wid(b)
    return wa is not None and wa == wb


def next_month_label(ym: tuple) -> str:
    return f"{1 if ym[1] == 12 else ym[1] + 1}月"


def month_conds(p: dict, i: int) -> list:
    """i=0:対象月 / i=1:前月 の店長条件4つ [(文言, ok)]"""
    les = p["lessons"][i:i + 3]
    if len(les) == 3 and all(v is not None for v in les):
        avg = round(sum(les) / 3, 1)
        c1 = (f"3ヶ月平均レッスン {avg:g}本（{TENCHO_LESSONS_AVG}本〜）", avg >= TENCHO_LESSONS_AVG)
    else:
        c1 = ("3ヶ月平均レッスン —（データ不足）", None)
    v = p["value"]
    c2 = (f"バリュー {v:g}点（{VALUE_MIN:g}点〜）" if v is not None else "バリュー 相互評価の結果なし",
          None if v is None else v >= VALUE_MIN)
    c = p["contract3"][i]
    c3 = (f"店舗契約率 {_pct(c)}（{STORE_CONTRACT_MIN:g}%〜）", None if c is None else c >= STORE_CONTRACT_MIN)
    x = p["cancel3"][i]
    c4 = (f"店舗退会率 {_pct(x)}（{STORE_CANCEL_MAX:g}%以下）", None if x is None else x <= STORE_CANCEL_MAX)
    return [c1, c2, c3, c4]


def check_person(p: dict) -> dict:
    """各条件を ✅/❌/❓ で評価した行と、まとめ一言を返す"""
    les = p["lessons"]
    lines = []
    if p["role"] == "リーダー":
        last = les[0]
        ok_leader = last is not None and last >= LEADER_LESSONS
        lines.append(("リーダー基準", "head"))
        lines.append((f"前月レッスン {last if last is not None else '—'}本（{LEADER_LESSONS}本〜）",
                      None if last is None else ok_leader))

        mo = p["months"]
        conds = month_conds(p, 0)
        lines.append((f"店長の条件（{mo[0][1]}月の数字）", "head"))
        lines += conds
        ng = [short for (_, ok), short in zip(conds, COND_SHORT) if ok is False]
        unk = [short for (_, ok), short in zip(conds, COND_SHORT) if ok is None]
        head = "リーダー基準クリア✨" if ok_leader else ("前月レッスン未取得" if last is None else "リーダー基準 未達⚠️")

        # リーダーは全員「店長になりたくてリーダーになっている」＝全員が店長への挑戦中（2026-11-14 松崎さん）
        # → 立候補月は持たず、直近2ヶ月（同じ期間内）の連続達成を見る
        lines.append(("2ヶ月連続の達成状況", "head"))
        months_in = [i for i in (1, 0) if same_window(mo[i], mo[0])]
        res_m = {}
        for i in months_in:
            c = month_conds(p, i)
            bad = [sh for (_, ok), sh in zip(c, COND_SHORT) if ok is False]
            unknown = [sh for (_, ok), sh in zip(c, COND_SHORT) if ok is None]
            ok = None if (unknown and not bad) else (not bad)
            res_m[i] = ok
            detail = "達成" if ok else (f"未達（{'と'.join(bad)}）" if bad else f"判定できず（{'と'.join(unknown)}）")
            lines.append((f"{mo[i][1]}月：{detail}", ok))
        if res_m.get(1) and res_m.get(0):
            lines.append(("2ヶ月連続達成🎉 → 昇格面談へ", "info"))
            tail = "店長の条件を2ヶ月連続達成🎉"
        elif res_m.get(0):
            lines.append((f"1ヶ月達成！{next_month_label(mo[0])}も達成で2ヶ月連続🔥", "info"))
            tail = "今月は店長の条件を達成🔥"
        else:
            tail = f"店長まであと{len(ng)}つ" + (f"（{len(unk)}つ判定できず）" if unk else "")
        pc = p.get("personal")
        if pc and pc["new"]:
            lines.append((f"（参考）個人契約率 {round(pc['contract'] / pc['new'] * 100)}%"
                          f"（{pc['contract']}/{pc['new']}件）", "info"))
        summary = f"{head}／{tail}"
        flag = "✅" if ok_leader else "⚠️"
    else:
        lines.append(("店長キープ（降格条件に当たっていないか）", "head"))
        v = p["value"]
        lines.append((f"バリュー {v:g}点（{VALUE_MIN:g}点未満で降格）" if v is not None
                       else "バリュー 相互評価の結果なし", None if v is None else v >= VALUE_MIN))
        c3 = p["contract3"]
        three_low = None if None in c3 else all(x <= DEMOTE_CONTRACT for x in c3)
        lines.append((f"店舗契約率 {'→'.join(_pct(x) for x in reversed(c3))}（{DEMOTE_CONTRACT:g}%以下が3ヶ月続くと降格）",
                      None if three_low is None else not three_low))
        lines.append(("スタッフ満足度 未計測", None))
        les0 = les[0]
        lines.append((f"（参考）前月レッスン {les0 if les0 is not None else '—'}本", "info"))
        bad = [t for t, ok in lines if ok is False]
        unk = [t for t, ok in lines if ok is None]
        if bad:
            summary, flag = "降格条件に当たっています⚠️", "⚠️"
        elif any("バリュー" in t for t in unk):
            summary, flag = "契約率OK／バリューは判定できず", "✅"
        else:
            summary, flag = "店長キープ✨", "✅"
    return {"lines": lines, "summary": summary, "flag": flag}


# ── 文面 ────────────────────────────────────────────────────
def mark(ok):
    return {True: "✅", False: "❌", None: "❓", "info": "📝"}[ok]


def _short(text: str) -> str:
    """スマホ用に（〜）の基準カッコを外して短くする 例:「バリュー 7.44点（8点〜）」→ そのまま／長い注記は削る"""
    return text.replace("（参考）", "").strip()


def smartphone_text(p: dict, c: dict, m: int, today: datetime) -> list:
    """本人に届く文面（スマホで読みやすい形：結論→足りないもの→できてること→2ヶ月連続）
    2026-11-14 松崎さん「スマホでSlack見るので読みやすいように」"""
    sec, cur = {}, None
    for text, ok in c["lines"]:
        if ok == "head":
            cur = text
            sec[cur] = []
        elif cur:
            sec[cur].append((text, ok))

    body = [f"【{m}月分】昇格基準のチェック📋", "",
            "今月の結果を共有します🔥", ""]
    if p["role"] == "リーダー":
        leader = sec.get("リーダー基準", [])
        conds = next((v for k, v in sec.items() if k.startswith("店長の条件")), [])
        streak = sec.get("2ヶ月連続の達成状況", [])
        ok_leader = bool(leader) and leader[0][1] is True
        ng = [t for t, ok in conds if ok is False]
        unk = [t for t, ok in conds if ok is None]
        good = [t for t, ok in conds if ok is True]
        if leader and leader[0][1] is True:
            good.insert(0, leader[0][0])
        body += ["■ まとめ",
                 "リーダー基準はクリア✨" if ok_leader else "リーダー基準（前月75本）が未達⚠️",
                 (f"店長まではあと{len(ng)}つ" if ng else "店長の数字条件はクリア🎉"), ""]
        if ng:
            body += [f"■ 店長まであと{len(ng)}つ", *[f"❌ {t}" for t in ng], ""]
        if unk:
            body += ["■ まだ判定できないもの", *[f"❓ {t}" for t in unk], ""]
        if good:
            body += ["■ クリアしていること", *[f"✅ {t}" for t in good], ""]
        months = [(t, ok) for t, ok in streak if ok != "info"]
        infos = [t for t, ok in streak if ok == "info" and "個人契約率" not in t]
        if months:
            body += ["■ 2ヶ月連続の達成",
                     *[f"{'✅' if ok else ('❓' if ok is None else '❌')} {t}" for t, ok in months]]
            body += infos + [""]
        body += ["店長の条件を2ヶ月連続で", "達成すれば昇格面談へ🔥", ""]
        pc = p.get("personal")
        if pc and pc["new"]:
            body += [f"📝 参考：個人契約率 {round(pc['contract'] / pc['new'] * 100)}%（{pc['contract']}/{pc['new']}件）", ""]
    else:
        keep = sec.get("店長キープ（降格条件に当たっていないか）", [])
        bad = [t for t, ok in keep if ok is False]
        body += ["■ まとめ", "降格条件に当たっています⚠️" if bad else "店長キープ✨", "",
                 "■ 降格条件のチェック",
                 *[f"{mark(ok)} {t}" for t, ok in keep if ok != "info"], ""]
        body += [t for t, ok in keep if ok == "info"] + [""]
    body += ["分からないことがあれば", "気軽に聞いてください🙌"]
    return body


def build_messages(res: dict, today: datetime) -> list:
    """本人に個別DMで送る文面 [{nick, name, uid, store, role, summary, flag, text}] を返す
    （2026-11-14 松崎さん指示: チャンネルでの全員共有ではなく個別に送る）"""
    m = res["month"]
    vt = res['value_title'].replace('バリュー360度 総合評価', '').strip('（）() ') or '最新の相互評価'
    out = []
    for p in res["people"]:
        c = check_person(p)
        body = smartphone_text(p, c, m, today)
        out.append({"nick": p["nick"], "name": p["name"], "uid": p.get("slack_id"),
                    "store": p["store"], "role": p["role"], "summary": c["summary"],
                    "flag": c["flag"], "text": "\n".join(body)})
    return out


# ── Slack ───────────────────────────────────────────────────
def _api(method: str, http="post", **kw):
    h = {"Authorization": f"Bearer {slack_bot_token()}"}
    if http == "get":
        r = requests.get(f"https://slack.com/api/{method}", headers=h, params=kw, timeout=30)
    else:
        r = requests.post(f"https://slack.com/api/{method}", headers=h, json=kw, timeout=30)
    return r.json()


def permalink(ch: str, ts: str) -> str:
    res = _api("chat.getPermalink", http="get", channel=ch, message_ts=ts)
    return res.get("permalink") or f"https://{SLACK_WS}.slack.com/archives/{ch}/p{ts.replace('.', '')}"


def roster_gap() -> list:
    """#ピラティス_リーダー にいて名簿に無い人（新しいリーダーの登録もれ検知）"""
    try:
        roster = load_roster()
        known = {re.sub(r"\s", "", p["name"]) for p in roster["members"]} | \
                {re.sub(r"\s", "", n) for n in roster.get("not_checked", [])}
        mem = _api("conversations.members", http="get", channel=LEADER_CHANNEL, limit=200).get("members", [])
        miss = []
        for uid in mem:
            u = _api("users.info", http="get", user=uid).get("user", {})
            if u.get("is_bot") or u.get("deleted") or uid == MATSUZAKI_UID:
                continue
            nm = re.sub(r"\s", "", u.get("profile", {}).get("real_name") or u.get("real_name") or "")
            if nm and nm not in known:
                miss.append(nm)
        return miss
    except Exception as e:
        print(f"  ⚠️ 名簿照合に失敗(無視): {e}")
        return []


def send_draft(msgs: list, ym: str) -> dict:
    """松崎さんへ確認用DM。親=全員のまとめ、スレッド=1人ずつ本人に届く文面"""
    op = _api("conversations.open", users=MATSUZAKI_UID)
    if not op.get("ok"):
        raise RuntimeError(f"DMを開けません: {op}")
    dm = op["channel"]["id"]
    gap = roster_gap()
    intro = [f"【確認のお願い】{ym} 店長・リーダー基準チェックの下書きです📋",
             "",
             "OKならこのメッセージに ✅ を押すか",
             "スレッドに「OK」と返してください",
             "→ Claudeが松崎さんの名前で、1人ずつ個別DMを送ります",
             ""]
    for role in ("店長", "リーダー"):
        grp = [x for x in msgs if x["role"] == role]
        if grp:
            intro.append(f"■ {role}")
            intro += [f"{x['flag']} {x['store']} {x['nick']}：{x['summary']}" for x in grp]
            intro.append("")
    missing = [x["nick"] for x in msgs if not x["uid"]]
    if missing:
        intro += ["⚠️ SlackのIDが名簿に無いので送れない人がいます", *[f"・{n}" for n in missing], ""]
    if gap:
        intro += ["⚠️ #ピラティス_リーダー にいて名簿に無い人がいます",
                  *[f"・{n}" for n in gap],
                  "対象に入れる時は leader_roster.json に追加してください", ""]
    intro.append("本人に届く文面はスレッドに入れました👇")
    head = _api("chat.postMessage", channel=dm, text="\n".join(intro), unfurl_links=False)
    if not head.get("ok"):
        raise RuntimeError(f"DM送信失敗: {head}")
    for x in msgs:
        r = _api("chat.postMessage", channel=dm, thread_ts=head["ts"], unfurl_links=False,
                 text=f"▼ {x['nick']}さん（{x['name']}）に届く文面\n\n{x['text']}")
        if not r.get("ok"):
            raise RuntimeError(f"DM送信失敗: {r}")
        time.sleep(1)
    return {"dm": dm, "ts": head["ts"]}


def approved(dm: str, ts: str) -> bool:
    h = _api("conversations.history", http="get", channel=dm, latest=ts, oldest=ts,
             inclusive="true", limit=1)
    for msg in h.get("messages", []):
        for rc in msg.get("reactions", []) or []:
            if rc.get("name", "").split("::")[0] in OK_REACTIONS and MATSUZAKI_UID in rc.get("users", []):
                return True
    rep = _api("conversations.replies", http="get", channel=dm, ts=ts, limit=50)
    for msg in rep.get("messages", [])[1:]:
        if msg.get("user") == MATSUZAKI_UID and re.search(
                r"(?i)(?<![a-z])ok(?![a-z])|ＯＫ|おけ|オッケー|送って|お願いします", msg.get("text", "")):
            return True
    return False


def send_individual(msgs: list, ym: str, st: dict) -> dict:
    """1人ずつ本人へDM。途中で落ちても送った人には二度送らない（stateに都度保存）"""
    cur = st.setdefault(ym, {})
    sent = cur.setdefault("sent", {})
    for x in msgs:
        if x["nick"] in sent or not x["uid"]:
            continue
        op = _api("conversations.open", users=x["uid"])
        if not op.get("ok"):
            raise RuntimeError(f"{x['nick']}のDMを開けません: {op}")
        ch = op["channel"]["id"]
        r = _api("chat.postMessage", channel=ch, text=x["text"], unfurl_links=False)
        if not r.get("ok"):
            raise RuntimeError(f"{x['nick']}へ送信失敗: {r}")
        sent[x["nick"]] = {"ch": ch, "ts": r["ts"]}
        save_state(st)
        time.sleep(1)
    cur["done"] = True
    save_state(st)
    return sent


# ── 状態 ────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def notify_dm(text: str):
    op = _api("conversations.open", users=MATSUZAKI_UID)
    if op.get("ok"):
        _api("chat.postMessage", channel=op["channel"]["id"], text=text)


# ── main ───────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", help="対象月 YYYY-MM（省略時=前月）")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--auto", action="store_true")
    ap.add_argument("--post-now", action="store_true")
    ap.add_argument("--pending", action="store_true",
                    help="OK済みで未送信の人をJSONで出す（本文はoutboxのtxt）。Chrome送信タスク用")
    ap.add_argument("--mark-sent", nargs=2, metavar=("NICK", "LINK"),
                    help="松崎さん名義で送った人に送信済みの印を付ける（--month 必須）")
    a = ap.parse_args()

    today = datetime.now(JST)
    if a.month:
        y, m = map(int, a.month.split("-"))
    else:
        y, m = prev_months(today.year, today.month, 2)[1]
    ym = f"{y}-{m:02d}"

    st = load_state()
    cur = st.get(ym, {})

    if a.pending:
        out = []
        OUTBOX.mkdir(parents=True, exist_ok=True)
        for k, c in sorted(st.items()):
            if not c.get("approved_at") or c.get("done"):
                continue
            for x in c["msgs"]:
                if x["nick"] in c.get("sent", {}) or not x.get("uid"):
                    continue
                f = OUTBOX / f"{k}_{x['nick']}.txt"
                f.write_text(x["text"], encoding="utf-8")
                out.append({"month": k, "nick": x["nick"], "name": x["name"], "uid": x["uid"],
                            "text_file": str(f)})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if a.mark_sent:
        if not a.month or ym not in st:
            print("--month YYYY-MM を指定してください"); return 1
        nick, link = a.mark_sent
        cur.setdefault("sent", {})[nick.upper()] = {"link": link, "at": today.strftime("%Y-%m-%d %H:%M")}
        left = [x["nick"] for x in cur["msgs"] if x.get("uid") and x["nick"] not in cur["sent"]]
        if not left:
            cur["done"] = True
            lines = ["✅ 1人ずつ松崎さんの名前で個別DMを送りました"]
            lines += [f"・{n}さん：" + ("今回は送らない" if v.get("skipped") else v.get("link", ""))
                      for n, v in cur["sent"].items()]
            _api("chat.postMessage", channel=cur["dm"], thread_ts=cur["draft_ts"],
                 text="\n".join(lines), unfurl_links=False)
        st[ym] = cur
        save_state(st)
        print(f"{ym}: {nick} 送信済み（残り {len(left)}人: {', '.join(left)}）")
        return 0

    if a.auto and cur.get("done"):
        print(f"{ym}: 個別DM送信済み → 何もしない")
        return 0

    # 下書き送信済み → 承認待ち
    if a.auto and cur.get("draft_ts"):
        if not approved(cur["dm"], cur["draft_ts"]):
            print(f"{ym}: 松崎さんのOK待ち")
            return 0
        # 案A（2026-11-14 松崎さん）: 個別DMは松崎さん名義で送る → Botは送らない。
        # OKの印だけ付け、送信は Claude の定期タスク(pilates-leader-check-send)が Chrome の Slack から行う
        if not cur.get("approved_at"):
            cur["approved_at"] = today.strftime("%Y-%m-%d %H:%M")
            st[ym] = cur
            save_state(st)
            _api("chat.postMessage", channel=cur["dm"], thread_ts=cur["draft_ts"],
                 text="👌 OK受け取りました\nClaudeが松崎さんの名前で、1人ずつ個別DMを送ります", unfurl_links=False)
        print(f"{ym}: OK済み → 松崎さん名義の個別送信待ち")
        return 0

    if a.auto and not a.month:
        if today.day < 3:
            print(f"{ym}: 月初1〜2日は集計待ち")
            return 0
        if not mr._find_lesson_csv(y, m):          # 重い集計の前に、まずレッスンCSVの有無だけ見る
            print(f"{ym}: レッスン数CSV待ち（data/lessons/{ym}.csv）")
            if today.day >= 10 and not cur.get("wait_notified"):
                notify_dm(f"⚠️ {m}月分の店長・リーダー基準チェックがまだ作れません\n"
                          f"足りないもの：レッスン数CSV（data/lessons/{ym}.csv）\nそろったら自動で下書きを送ります")
                cur["wait_notified"] = today.strftime("%Y-%m-%d")
                st[ym] = cur
                save_state(st)
            return 0

    res = judge(y, m)
    if a.auto and not (res["lesson_ready"] and res["store_ready"]):
        missing = []
        if not res["lesson_ready"]:
            missing.append(f"レッスン数CSV（data/lessons/{ym}.csv）")
        if not res["store_ready"]:
            missing.append("実績スプシの契約率と解約率のタブ")
        print(f"{ym}: データ待ち → {'、'.join(missing)}")
        if today.day >= 10 and not cur.get("wait_notified"):
            notify_dm(f"⚠️ {m}月分の店長・リーダー基準チェックがまだ作れません\n"
                      f"足りないもの：{'、'.join(missing)}\nそろったら自動で下書きを送ります")
            cur["wait_notified"] = today.strftime("%Y-%m-%d")
            st[ym] = cur
            save_state(st)
        return 0

    msgs = build_messages(res, today)
    for x in msgs:
        print(f"\n===== {x['nick']}さん（{x['uid']}）へ =====")
        print(x["text"])
    if a.dry:
        return 0

    if a.post_now:
        st[ym] = {**cur, "msgs": msgs}
        sent = send_individual(msgs, ym, st)
        print("送信:", ", ".join(sent))
        return 0

    d = send_draft(msgs, f"{m}月分")
    st[ym] = {"msgs": msgs, "dm": d["dm"], "draft_ts": d["ts"],
              "drafted_at": today.strftime("%Y-%m-%d %H:%M")}
    save_state(st)
    print(f"{ym}: 松崎さんへ下書きDMを送りました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
