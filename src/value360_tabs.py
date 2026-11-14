"""value360_tabs.py

「KOSHIKI×La pilates バリュー360度評価（回答）」スプシを見やすくする。
フォームの回答タブ（店舗ごと＋本部）から、次の2つのタブを作り直す（毎回まるごと上書き）。

- 自己評価 : 月ごと（新しい月が上）に、スタッフの総合と6項目。出していない月は「未提出」
- 相互評価 : 相互評価をした月ごと（新しい月が上）に、他の人からもらった点数の総合と6項目・評価人数（自分の点は除く）
- 振り返り・キャリア : 回答の文章（振り返り・キャリアの興味・理由）を新しい月が上で並べる

ルール（project_value360_shukei のメモと同じ考え方）
- 対象月 = 20日までの回答は前月分・21日以降は当月分（例: 12/2の回答 → 11月分、10/31の回答 → 10月分）
- 自分の点: 名前欄の末尾ニックネーム（「川越店 AKI」）か、昔の漢字フルネームを対応表で引く
- 相互評価の回 = その店で「他の人を採点した人」が3人以上いた対象月（1〜2人は自己評価月のノイズとして除外）
- 表示するスタッフ = 直近3ヶ月のどこかで自己評価を出している人（退職・異動した人は出さない）

使い方:
    python3 src/value360_tabs.py           # 2タブを作り直す
    python3 src/value360_tabs.py --dry     # 書かずに集計結果を表示
    python3 src/value360_tabs.py --cleanup # 2タブを作った後、古いまとめタブを削除し回答タブを非表示にする
"""

import argparse
import datetime as dt
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import get_gspread_client  # noqa: E402

SSID = "1IBqXAe_QCpfaDwhf03dD5NknC6_xUz85jjTCkSeTqF8"
SELF_TAB = "自己評価"
MUTUAL_TAB = "相互評価"
TEXT_TAB = "振り返り・キャリア"   # 2026-11-15 松崎さん「回答の文章も見られるように」

# オープン日の古い順（feedback_pilates_sheet_open_date_order）＋本部
STORES = [
    ("川越店", "川越"), ("神戸元町店", "神戸元町"), ("大宮店", "大宮"), ("高崎店", "高崎"),
    ("西宮北口店", "西宮北口"), ("所沢", "所沢"), ("浦和店", "浦和"), ("本部", "本部"),
]
STORE_COLOR = {"川越": "#cfe2f3", "神戸元町": "#fce5cd", "大宮": "#d9ead3", "高崎": "#fff2cc",
               "西宮北口": "#d9d2e9", "所沢": "#f4cccc", "浦和": "#d0e0e3", "本部": "#eeeeee"}
ITEMS = ["自責思考", "素直さ", "ネガ0ポジ100", "向上心", "意思発信", "可能思考"]
OLD_TABS = ["9月自己評価", "相互評価まとめ", "自己評価まとめ", "総合評価", "自動集計"]
SELF_MONTHS = 6          # 自己評価タブに出す月数
ACTIVE_MONTHS = 3        # この月数のどこかで自己評価を出した人を「在籍中」とみなす
MIN_RATERS = 3           # 相互評価の回とみなす人数

# 昔の回答（漢字フルネーム）→ ニックネーム。自動推定で取れない人だけ書く
NAME_TO_NICK = {
    "ゆい": "YUI", "勅使川原唯": "YUI", "勅使川原 唯": "YUI",
    "山口瑶季": "TAMAKI", "遠藤瑶季": "TAMAKI", "小山田愛香": "MANAKA", "栗原愛香": "MANAKA",
    "土山晏奈": "ANNA", "岡本華奈": "HARUNA", "那須キリカ": "KIRIKA",
}
BLANK_NAME_NICK = {"西宮北口店": "KAREN"}   # 名前欄が店名だけの回答（本人確認済み）
# フォームの採点欄が隣の人とズレて入る（2026年5月〜・毎回同じズレ方）→ 列を入れ替えて戻す
#   (ニックネームA, 項目番号0〜5, ニックネームB, 項目番号)
COLUMN_SWAPS = {
    "西宮北口": [("NANA", 5, "HARUNA", 5)],     # 可能思考
    "神戸元町": [("SENA", 1, "ANNA", 1)],       # 素直さ
}
SWAP_SINCE = dt.date(2026, 5, 1)


def _date(s: str):
    m = re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})", s or "")
    return dt.date(*map(int, m.groups())) if m else None


def target_month(d: dt.date) -> tuple:
    """何月分の回答か。20日までの回答は前月分、21日以降は当月分
    （2026-11〜は毎月1日にお願いが出て月初に答える。それ以前の月末回答も当月分になる）"""
    if d.day <= 20:
        return (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
    return (d.year, d.month)


def _num(s):
    try:
        return float(str(s).strip())
    except ValueError:
        return None


def _norm(s: str) -> str:
    return re.sub(r"[\s　]", "", s or "")


def parse_tab(rows: list, store: str) -> list:
    """回答1件ずつ [{date, month, me, blocks:{nick: [6点]}}] にする"""
    hdr = rows[0]
    blocks = []
    for i, h in enumerate(hdr):
        m = re.match(r"^([A-Za-z]+)\s*1\s*自責", h)
        if m:
            blocks.append((i, m.group(1).upper()))
        elif re.match(r"^1\s*自責", h):
            blocks.append((i, None))            # 西宮の先頭にある無名の自己評価ブロック
    text_cols = {}
    for i, h in enumerate(hdr):
        if h.startswith("振り返り"):
            text_cols["review"] = i
        elif h.startswith("今後のキャリア"):
            text_cols["career"] = i
        elif h.startswith("その理由"):
            text_cols["reason"] = i
    start = {nk: i for i, nk in blocks if nk}
    swaps = [(start[a] + ia, start[b] + ib) for a, ia, b, ib in COLUMN_SWAPS.get(store, [])
             if a in start and b in start]
    out = []
    for r in rows[1:]:
        d = _date(r[0] if r else "")
        if not d:
            continue
        if d >= SWAP_SINCE and swaps:
            r = list(r) + [""] * (max(max(x) for x in swaps) + 1 - len(r))
            for x, y in swaps:
                r[x], r[y] = r[y], r[x]
        b = {}
        for i, nk in blocks:
            vals = [_num(r[i + k]) if i + k < len(r) else None for k in range(6)]
            if all(v is not None for v in vals):
                b[nk] = vals
        texts = {k: (r[i].strip() if i < len(r) else "") for k, i in text_cols.items()}
        out.append({"date": d, "month": target_month(d), "name": r[1].strip() if len(r) > 1 else "",
                    "blocks": b, "nicks": [nk for _, nk in blocks if nk], "texts": texts})
    return out


def resolve_me(ans: dict, learned: dict, store: str):
    """回答者本人のニックネーム"""
    name = _norm(ans["name"])
    up = name.upper()
    for nk in sorted(ans["nicks"], key=len, reverse=True):
        if up.endswith(nk):
            return nk
    if name in NAME_TO_NICK:
        return NAME_TO_NICK[name]
    if name in BLANK_NAME_NICK and store == "西宮北口":
        return BLANK_NAME_NICK[name]
    if name in learned:
        return learned[name]
    named = [k for k in ans["blocks"] if k]
    if len(named) == 1 and None not in ans["blocks"]:
        return named[0]
    return None


def collect():
    gc = get_gspread_client()
    sh = gc.open_by_key(SSID)
    self_rows, mutual, texts = [], [], []
    self_monthly, mutual_monthly = [], []
    today = dt.date.today()
    latest = target_month(today)
    for tab, store in STORES:
        try:
            rows = sh.worksheet(tab).get_all_values()
        except Exception as e:
            print(f"  ⚠️ {tab} を読めません: {e}")
            continue
        ans = parse_tab(rows, store)
        # 漢字名→ニックネームを「1ブロックだけ埋めた回答」から学習（多数決）
        votes = {}
        for a in ans:
            named = [k for k in a["blocks"] if k]
            if len(named) == 1:
                votes.setdefault(_norm(a["name"]), {}).setdefault(named[0], 0)
                votes[_norm(a["name"])][named[0]] += 1
        learned = {n: max(v, key=v.get) for n, v in votes.items()}

        selfs = {}       # (nick, month) -> (date, avg, items)
        raters = {}      # month -> set(me)
        given = {}       # (month, nick) -> [items...]
        for a in ans:
            if any(a["texts"].values()):
                texts.append({"store": store, "nick": resolve_me(a, learned, store) or a["name"],
                              "month": a["month"], "date": a["date"], **a["texts"]})
        for a in ans:
            me = resolve_me(a, learned, store)
            mine = a["blocks"].get(me) or (a["blocks"].get(None) if None in a["blocks"] else None)
            if me and mine:
                key = (me, a["month"])
                if key not in selfs or a["date"] >= selfs[key][0]:
                    selfs[key] = (a["date"], round(sum(mine) / 6, 2), mine)
            others = {k: v for k, v in a["blocks"].items() if k and k != me}
            if others and me:
                raters.setdefault(a["month"], set()).add(me)
                for k, v in others.items():
                    given.setdefault((a["month"], k), []).append(v)

        months_all = sorted({m for (_, m) in selfs})
        recent = set()
        y, mo = latest
        for _ in range(ACTIVE_MONTHS):
            recent.add((y, mo))
            y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
        order = list(dict.fromkeys(ans[0]["nicks"])) if ans else []
        active = [nk for nk in order if any((nk, m) in selfs for m in recent)]
        # 名前欄の新形式でしか出てこない人（ブロックが無い新人など）も拾う
        for (nk, m) in selfs:
            if m in recent and nk not in active:
                active.append(nk)

        rounds = sorted([m for m, s in raters.items() if len(s) >= MIN_RATERS])
        for nk in active:
            mine = [m for m in months_all if (nk, m) in selfs]
            for m in months_all:
                if mine and m >= mine[0]:      # その人が初めて出した月以降は、出していない月も「未提出」で出す
                    it = selfs.get((nk, m))
                    self_monthly.append({"store": store, "nick": nk, "month": m,
                                         "avg": it[1] if it else None,
                                         "items": [float(x) for x in it[2]] if it else None})
            for m in rounds:
                if (m, nk) in given:
                    vs = given[(m, nk)]
                    mutual_monthly.append({"store": store, "nick": nk, "month": m, "n": len(vs),
                                           "avg": round(sum(sum(v) / 6 for v in vs) / len(vs), 2),
                                           "items": [round(sum(v[i] for v in vs) / len(vs), 1) for i in range(6)]})
            self_rows.append({"store": store, "nick": nk,
                              "by_month": {m: selfs[(nk, m)][1] for m in mine},
                              "latest": mine[-1] if mine else None,
                              "items": [float(x) for x in selfs[(nk, mine[-1])][2]] if mine else None})
            rec = {"store": store, "nick": nk, "round": None, "n": 0, "avg": None, "items": None,
                   "prev_round": None, "prev_avg": None}
            got = [m for m in rounds if (m, nk) in given]
            if got:
                m = got[-1]
                vs = given[(m, nk)]
                rec.update(round=m, n=len(vs),
                           items=[round(sum(v[i] for v in vs) / len(vs), 1) for i in range(6)])
                rec["avg"] = round(sum(sum(v) / 6 for v in vs) / len(vs), 2)
                if len(got) >= 2:
                    pm = got[-2]
                    pv = given[(pm, nk)]
                    rec.update(prev_round=pm, prev_avg=round(sum(sum(v) / 6 for v in pv) / len(pv), 2))
            mutual.append(rec)
    return sh, self_rows, mutual, texts, self_monthly, mutual_monthly


# ── 書き込み ────────────────────────────────────────────────
def _rgb(hexs: str) -> dict:
    h = hexs.lstrip("#")
    return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}


def _ym(m) -> str:
    return f"{m[0]}年{m[1]}月分" if m else ""


def _get_or_create(sh, title: str, rows: int, cols: int, index: int):
    try:
        ws = sh.worksheet(title)
        sh.batch_update({"requests": [{"unmergeCells": {"range": {"sheetId": ws.id}}}]})
        ws.clear()
        sh.batch_update({"requests": [
            {"updateSheetProperties": {"properties": {"sheetId": ws.id, "index": index,
                                                      "gridProperties": {"rowCount": max(rows, 50),
                                                                         "columnCount": max(cols, 14)}},
                                       "fields": "index,gridProperties.rowCount,gridProperties.columnCount"}}]})
        # 前回の書式と条件付き書式を消す
        meta = sh.fetch_sheet_metadata({"fields": "sheets(properties.sheetId,conditionalFormats)"})
        n = next((len(s.get("conditionalFormats", [])) for s in meta["sheets"]
                  if s["properties"]["sheetId"] == ws.id), 0)
        reqs = [{"deleteConditionalFormatRule": {"sheetId": ws.id, "index": 0}} for _ in range(n)]
        reqs.append({"repeatCell": {"range": {"sheetId": ws.id},
                                    "cell": {"userEnteredFormat": {}}, "fields": "userEnteredFormat"}})
        sh.batch_update({"requests": reqs})
        return ws
    except Exception as e:
        if "not found" not in str(e).lower() and "WorksheetNotFound" not in type(e).__name__:
            raise
        ws = sh.add_worksheet(title=title, rows=max(rows, 50), cols=max(cols, 14), index=index)
        return ws


def _fmt_requests(ws, n_rows: int, n_cols: int, store_rows: list, score_cols: list, widths: list,
                  two_dec: tuple = ()) -> list:
    sid = ws.id
    reqs = [
        {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {
            "frozenRowCount": 3, "frozenColumnCount": 2}}, "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"}},
        # 全体
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": n_rows, "startColumnIndex": 0, "endColumnIndex": n_cols},
                        "cell": {"userEnteredFormat": {"verticalAlignment": "MIDDLE", "wrapStrategy": "WRAP",
                                                       "textFormat": {"fontSize": 11}}},
                        "fields": "userEnteredFormat(verticalAlignment,wrapStrategy,textFormat)"}},
        # タイトル
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 14},
                                                       "wrapStrategy": "OVERFLOW_CELL"}},
                        "fields": "userEnteredFormat(textFormat,wrapStrategy)"}},
        {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 0, "endIndex": 2},
                                       "properties": {"pixelSize": 30}, "fields": "pixelSize"}},
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": 2},
                        "cell": {"userEnteredFormat": {"textFormat": {"fontSize": 10, "foregroundColor": _rgb("#666666")},
                                                       "wrapStrategy": "OVERFLOW_CELL"}},
                        "fields": "userEnteredFormat(textFormat,wrapStrategy)"}},
        # 見出し
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": n_cols},
                        "cell": {"userEnteredFormat": {"backgroundColor": _rgb("#434343"), "horizontalAlignment": "CENTER",
                                                       "textFormat": {"bold": True, "foregroundColor": _rgb("#ffffff")}}},
                        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)"}},
        {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 2, "endIndex": 3},
                                       "properties": {"pixelSize": 40}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 3, "endIndex": n_rows},
                                       "properties": {"pixelSize": 28}, "fields": "pixelSize"}},
    ]
    for i, w in enumerate(widths):
        reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                                                   "properties": {"pixelSize": w}, "fields": "pixelSize"}})
    # 店舗ごとの色・店舗名は太字・数値は中央
    for (r0, r1, store) in store_rows:
        reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                    "cell": {"userEnteredFormat": {"backgroundColor": _rgb(STORE_COLOR.get(store, "#ffffff"))}},
                                    "fields": "userEnteredFormat.backgroundColor"}})
        if r1 - r0 > 1:
            reqs.append({"mergeCells": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r1,
                                                  "startColumnIndex": 0, "endColumnIndex": 1}, "mergeType": "MERGE_ALL"}})
        reqs.append({"updateBorders": {"range": {"sheetId": sid, "startRowIndex": r1 - 1, "endRowIndex": r1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                       "bottom": {"style": "SOLID", "color": _rgb("#999999")}}})
    reqs += [
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 3, "endRowIndex": n_rows, "startColumnIndex": 0, "endColumnIndex": 2},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}, "horizontalAlignment": "CENTER"}},
                        "fields": "userEnteredFormat(textFormat,horizontalAlignment)"}},
        {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 3, "endRowIndex": n_rows, "startColumnIndex": 2, "endColumnIndex": n_cols},
                        "cell": {"userEnteredFormat": {"horizontalAlignment": "CENTER"}},
                        "fields": "userEnteredFormat.horizontalAlignment"}},
    ]
    for c in score_cols:      # 8点以上=緑の太字 / 6点未満=赤
        rng = {"sheetId": sid, "startRowIndex": 3, "endRowIndex": n_rows, "startColumnIndex": c, "endColumnIndex": c + 1}
        reqs.append({"addConditionalFormatRule": {"rule": {"ranges": [rng], "booleanRule": {
            "condition": {"type": "NUMBER_GREATER_THAN_EQ", "values": [{"userEnteredValue": "8"}]},
            "format": {"textFormat": {"bold": True, "foregroundColor": _rgb("#38761d")}}}}, "index": 0}})
        reqs.append({"addConditionalFormatRule": {"rule": {"ranges": [rng], "booleanRule": {
            "condition": {"type": "NUMBER_LESS", "values": [{"userEnteredValue": "6"}]},
            "format": {"textFormat": {"foregroundColor": _rgb("#cc0000")}}}}, "index": 0}})
        reqs.append({"repeatCell": {"range": rng, "cell": {"userEnteredFormat": {"numberFormat": {
                                    "type": "NUMBER", "pattern": "0.00" if c in two_dec else "0.0"}}},
                                    "fields": "userEnteredFormat.numberFormat"}})
    return reqs


def _store_bands(rows_store: list, start: int) -> list:
    bands, i = [], 0
    while i < len(rows_store):
        j = i
        while j < len(rows_store) and rows_store[j] == rows_store[i]:
            j += 1
        bands.append((start + i, start + j, rows_store[i]))
        i = j
    return bands


def write_monthly(sh, title_tab: str, index: int, rows: list, title: str, note: str, with_n: bool):
    """新しい月が上。「■ 2026年10月分」の見出し行の下に、その月のスタッフ（店舗順）を並べる"""
    order = {st: i for i, (_, st) in enumerate(STORES)}
    head = ["店舗", "スタッフ"] + (["評価した人数"] if with_n else []) + ["総合"] + ITEMS
    n_cols = len(head)
    c_avg = 3 if with_n else 2
    values = [[title], [note], head]
    bands, colors = [], []          # 月見出しの行番号 / (行番号, 店舗)
    months = sorted({r["month"] for r in rows}, reverse=True)
    for m in months:
        bands.append(len(values))
        values.append([f"■ {_ym(m)}"] + [""] * (n_cols - 1))
        for r in sorted([x for x in rows if x["month"] == m], key=lambda x: (order.get(x["store"], 99), x["nick"])):
            colors.append((len(values), r["store"]))
            if r["avg"] is None:
                values.append([r["store"], r["nick"]] + (["—"] if with_n else []) + ["未提出"] + [""] * 6)
            else:
                values.append([r["store"], r["nick"]] + ([f"{r['n']}人"] if with_n else []) + [r["avg"], *r["items"]])
    ws = _get_or_create(sh, title_tab, len(values) + 5, n_cols + 2, index)
    ws.update(values=values, range_name="A1", value_input_option="USER_ENTERED")
    n = len(values)
    widths = [110, 110] + ([100] if with_n else []) + [80] + [90] * 6
    reqs = _fmt_requests(ws, n, n_cols, [], list(range(c_avg, n_cols)), widths, two_dec=(c_avg,))
    # 月見出しを横いっぱいに結合するので、列の固定はしない（固定列をまたぐ結合はできない）
    reqs[0]["updateSheetProperties"]["properties"]["gridProperties"]["frozenColumnCount"] = 0
    sid = ws.id
    for r0, st in colors:
        reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                    "cell": {"userEnteredFormat": {"backgroundColor": _rgb(STORE_COLOR.get(st, "#ffffff"))}},
                                    "fields": "userEnteredFormat.backgroundColor"}})
    for r0 in bands:
        reqs.append({"mergeCells": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                    "mergeType": "MERGE_ALL"}})
        reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                    "cell": {"userEnteredFormat": {"backgroundColor": _rgb("#7a9f72"), "horizontalAlignment": "LEFT",
                                                                   "textFormat": {"bold": True, "fontSize": 12, "foregroundColor": _rgb("#ffffff")}}},
                                    "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)"}})
        reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": r0, "endIndex": r0 + 1},
                                                   "properties": {"pixelSize": 32}, "fields": "pixelSize"}})
    reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 3, "endRowIndex": n, "startColumnIndex": c_avg, "endColumnIndex": c_avg + 1},
                                "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 12}}},
                                "fields": "userEnteredFormat.textFormat"}})
    # 月見出しの文字は太字白に戻す（上の総合列の太字指定で上書きされないよう最後にもう一度）
    for r0 in bands:
        reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 0, "endColumnIndex": n_cols},
                                    "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 12, "foregroundColor": _rgb("#ffffff")}}},
                                    "fields": "userEnteredFormat.textFormat"}})
    sh.batch_update({"requests": reqs})
    return ws


def write_texts(sh, texts: list):
    """振り返り・キャリアの文章を、新しい月が上・店舗順に並べる"""
    order = {st: i for i, (_, st) in enumerate(STORES)}
    texts = sorted(texts, key=lambda t: (-t["month"][0] * 100 - t["month"][1], order.get(t["store"], 99), t["nick"]))
    today = dt.date.today()
    head = ["店舗", "スタッフ", "何月分", "回答日", "振り返り・次の月に意識すること", "今後のキャリアの興味", "その理由・なってみたい姿"]
    body = [[t["store"], t["nick"], _ym(t["month"]), f"{t['date']:%m/%d}",
             t.get("review", ""), t.get("career", "").replace(", ", "\n"), t.get("reason", "")] for t in texts]
    values = [["振り返り・キャリア（バリュー360の回答の文章）"],
              [f"新しい月が上です。点数は「自己評価」「相互評価」タブ　更新 {today:%Y/%m/%d}"], head] + body
    ws = _get_or_create(sh, TEXT_TAB, len(values) + 5, len(head) + 2, 2)
    ws.update(values=values, range_name="A1", value_input_option="RAW")
    n = len(values)
    reqs = _fmt_requests(ws, n, len(head), [], [], [100, 100, 110, 70, 420, 200, 320])
    for i, t in enumerate(texts):
        reqs.append({"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 3 + i, "endRowIndex": 4 + i,
                                              "startColumnIndex": 0, "endColumnIndex": 4},
                                    "cell": {"userEnteredFormat": {"backgroundColor": _rgb(STORE_COLOR.get(t["store"], "#ffffff"))}},
                                    "fields": "userEnteredFormat.backgroundColor"}})
    reqs += [
        {"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 3, "endRowIndex": n, "startColumnIndex": 4, "endColumnIndex": 7},
                        "cell": {"userEnteredFormat": {"horizontalAlignment": "LEFT", "verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat(horizontalAlignment,verticalAlignment)"}},
        {"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 3, "endRowIndex": n, "startColumnIndex": 0, "endColumnIndex": 4},
                        "cell": {"userEnteredFormat": {"verticalAlignment": "TOP"}},
                        "fields": "userEnteredFormat.verticalAlignment"}},
        {"updateBorders": {"range": {"sheetId": ws.id, "startRowIndex": 3, "endRowIndex": n, "startColumnIndex": 0, "endColumnIndex": 7},
                           "innerHorizontal": {"style": "SOLID", "color": _rgb("#cccccc")}}},
        {"autoResizeDimensions": {"dimensions": {"sheetId": ws.id, "dimension": "ROWS", "startIndex": 3, "endIndex": n}}},
    ]
    sh.batch_update({"requests": reqs})
    return ws


def cleanup(sh):
    """古いまとめタブを削除・回答タブを非表示（2026-11-15 松崎さんOK）"""
    reqs = []
    for w in sh.worksheets():
        if w.title in OLD_TABS:
            reqs.append({"deleteSheet": {"sheetId": w.id}})
        elif w.title not in (SELF_TAB, MUTUAL_TAB, TEXT_TAB) and not w.isSheetHidden:
            reqs.append({"updateSheetProperties": {"properties": {"sheetId": w.id, "hidden": True}, "fields": "hidden"}})
    if reqs:
        sh.batch_update({"requests": reqs})
    return len(reqs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--cleanup", action="store_true")
    a = ap.parse_args()
    sh, self_rows, mutual, texts, self_monthly, mutual_monthly = collect()
    if a.dry:
        for r in self_rows:
            print("自己", r["store"], r["nick"], {f"{m[0]}-{m[1]}": v for m, v in sorted(r["by_month"].items())[-6:]})
        for r in mutual:
            print("相互", r["store"], r["nick"], r["round"], r["n"], r["avg"], r["items"], r["prev_round"], r["prev_avg"])
        return 0
    # 別のフォーム（異動先の店舗や本部）でその月を出している人は「未提出」にしない（例: SAYAKA 元町→本部）
    done = {(r["nick"], r["month"]) for r in self_monthly if r["avg"] is not None}
    self_monthly = [r for r in self_monthly if r["avg"] is not None or (r["nick"], r["month"]) not in done]
    today = dt.date.today()
    write_monthly(sh, SELF_TAB, 0, self_monthly, "自己評価（自分で付けた点・10点満点）",
                  f"月ごとの自己評価です。新しい月が上。8点以上は緑・6点未満は赤　更新 {today:%Y/%m/%d}", False)
    write_monthly(sh, MUTUAL_TAB, 1, mutual_monthly, "相互評価（他のスタッフからもらった点数の平均・自分の点は除く・10点満点）",
                  f"相互評価をした月ごとです。新しい月が上。3人以上が他の人を採点した月を相互評価の回としています。8点以上は緑・6点未満は赤　更新 {today:%Y/%m/%d}", True)
    write_texts(sh, texts)
    print(f"自己評価 {len(self_rows)}人・相互評価 {len(mutual)}人・文章 {len(texts)}件を書きました")
    try:   # 作り直すたびに文字の見切れを直す（sheets-no-clip スキル）
        import os
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.service_account import Credentials
        sys.path.insert(0, os.path.expanduser("~/.claude/skills/sheets-no-clip"))
        import check_clip
        S = AuthorizedSession(Credentials.from_service_account_file(
            str(Path(__file__).resolve().parent.parent / "config" / "credentials.json"),
            scopes=["https://www.googleapis.com/auth/spreadsheets"]))
        check_clip.fix(S, SSID, [SELF_TAB, MUTUAL_TAB], verbose=False)   # 文章タブは行の高さ自動調整
    except Exception as e:
        print(f"  ⚠️ 見切れチェックに失敗(無視): {e}")
    if a.cleanup:
        print("整理:", cleanup(sh), "件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
