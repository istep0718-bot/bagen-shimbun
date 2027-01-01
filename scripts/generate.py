#!/usr/bin/env python3
"""馬玄新聞 GitHub Actions用 生成スクリプト（朝刊/夜刊）。

朝刊(morning): data.json を取得 → select_headline.py（ルールv2）で見出しを朝固定
  → テンプレートで一面記事を生成 → daily_article.json の morning を更新。
夜刊(evening): history.json を取得 → verify_evening.py で朝固定pickを照合（再選定なし）
  → テンプレートで検証記事を生成 → daily_article.json の evening を更新。

予想モデル本体（BAGEN 34.23）には一切触れない。数値は取得データからのみ拾う。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
DATA_URL = "https://istep0718-bot.github.io/bagen-keiba/data.json"
HISTORY_URL = "https://istep0718-bot.github.io/bagen-keiba/history.json"
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


def now_jst() -> datetime:
    return datetime.now(JST)


def today_jst() -> str:
    return now_jst().strftime("%Y-%m-%d")


def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "bagen-shimbun-actions"})
    with urllib.request.urlopen(req, timeout=120) as res:
        return json.loads(res.read().decode("utf-8"))


def fmt_int(n: Optional[float]) -> str:
    if n is None:
        return "―"
    return f"{int(round(float(n))):,}"


def fmt_sign_yen(n: Optional[float]) -> str:
    if n is None:
        return "―"
    v = int(round(float(n)))
    return f"{'+' if v >= 0 else '−'}{abs(v):,}円"


def fmt_num(x: Optional[float], digits: int = 2) -> str:
    if x is None:
        return "―"
    return f"{float(x):.{digits}f}"


def date_label_jp(date_str: str) -> str:
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d")
        return f"{d.month}月{d.day}日"
    except Exception:
        return date_str


def load_daily_article() -> Dict[str, Any]:
    p = ROOT / "daily_article.json"
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("articles"), dict):
                return d
        except Exception:
            pass
    return {"articles": {}}


def save_daily_article(d: Dict[str, Any]) -> None:
    d["updated_at"] = now_jst().isoformat()
    (ROOT / "daily_article.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def set_article(date: str, edition: str, article: Dict[str, Any]) -> None:
    d = load_daily_article()
    d.setdefault("articles", {}).setdefault(date, {})[edition] = article
    save_daily_article(d)


def history_snapshots(history: Any) -> List[Dict[str, Any]]:
    if isinstance(history, dict) and isinstance(history.get("snapshots"), dict):
        return [v for v in history["snapshots"].values() if isinstance(v, dict)]
    if isinstance(history, dict) and isinstance(history.get("snapshots"), list):
        return [v for v in history["snapshots"] if isinstance(v, dict)]
    return []


def day_summary(history: Any, date: str) -> Optional[Dict[str, Any]]:
    snaps = [s for s in history_snapshots(history) if s.get("date") == date and s.get("settlement_complete") and s.get("bet_eligible") is not False]  # 公式集計スコープ（見送り・ゲート外を除く）
    if not snaps:
        return None
    cost = sum(float(s.get("cost") or 0) for s in snaps)
    ret = sum(float(s.get("all_bet_return") or 0) for s in snaps)
    win_hits = sum(1 for s in snaps if s.get("win_hit"))
    top3_hits = 0
    for s in snaps:
        fp = s.get("frozen_prediction") or {}
        top5 = fp.get("top5") or []
        finishes = s.get("result_finishes") or []
        if top5 and finishes:
            axis_no = top5[0].get("horse_no")
            if axis_no in finishes[:3]:
                top3_hits += 1
    return {
        "races": len(snaps),
        "cost": cost,
        "ret": ret,
        "profit": ret - cost,
        "roi": (ret / cost * 100) if cost > 0 else None,
        "win_hits": win_hits,
        "top3_hits": top3_hits,
        "top3_rate": (top3_hits / len(snaps) * 100) if snaps else None,
    }


def course_breakdown(history: Any, date: str) -> List[Dict[str, Any]]:
    snaps = [s for s in history_snapshots(history) if s.get("date") == date and s.get("settlement_complete") and s.get("bet_eligible") is not False]  # 公式集計スコープ（見送り・ゲート外を除く）
    by: Dict[str, Dict[str, Any]] = {}
    for s in snaps:
        c = s.get("course") or "不明"
        b = by.setdefault(c, {"course": c, "races": 0, "cost": 0.0, "ret": 0.0})
        b["races"] += 1
        b["cost"] += float(s.get("cost") or 0)
        b["ret"] += float(s.get("all_bet_return") or 0)
    out = []
    for b in by.values():
        b["profit"] = b["ret"] - b["cost"]
        b["roi"] = (b["ret"] / b["cost"] * 100) if b["cost"] > 0 else None
        out.append(b)
    return out



def central_turf_caution(data: Dict[str, Any], races: List[Dict[str, Any]]) -> str:
    """中央芝の低回収を正直に警告する定型文（表示専用・モデル不変）。

    Gemini相談（2026-12-13）に基づく表示改善。数値は data.json の
    CENTRAL_VALIDATION_V1 前方集計から拾い、取れない日は件数だけ述べる。
    """
    turf_today = [r for r in races if r.get("kind") == "中央" and r.get("surface") == "芝"]
    if not turf_today:
        return ""
    super_turf = [r for r in turf_today if r.get("race_grade") == "超おすすめ"]
    txt = f"なお中央芝は本モデルの低回収ゾーンで、本日は{len(turf_today)}鞍が該当する。"
    try:
        cv = (data.get("paper_betting") or {}).get("stats", {}).get("phase3_experiments", {}).get("experiments", {}).get("CENTRAL_VALIDATION_V1", {}).get("forward", {})
        turf = (cv.get("中央芝") or {}).get("agg") or {}
        dirt = (cv.get("中央ダート") or {}).get("agg") or {}
        if turf.get("races") and dirt.get("races"):
            txt += (f"前方検証（seedと合算なし）では中央芝{turf['races']}レース・回収率{fmt_num(turf.get('roi_pct'), 1)}%に対し、"
                    f"中央ダートは{dirt['races']}レース・回収率{fmt_num(dirt.get('roi_pct'), 1)}%と条件差が大きい。")
    except Exception:
        pass
    txt += "13頭以上・2000m以上・1400m以下の中央芝は特に慎重に読みたい。"
    if super_turf:
        names = "、".join(f"{r.get('course')}{r.get('race_no')}R" for r in super_turf[:3])
        txt += f"{names}の「超おすすめ」表示も、中央芝では過去実績が低調なため「モデル上位（低信頼度注意）」と読み替えてほしい。"
        txt += "別枠検証として、中央芝154Rで回収率97.4%だった市場ベース参考買い目（1人気軸－2〜6人気相手の3連複10点）も本家サイトに併記している。本番買い目とは別枠で、利益保証はない。"
    txt += "本番34.23は凍結のまま、これは表示上の警告であり買い目の変更ではない。"
    return txt

# ---------------------------------------------------------------- 朝刊

TRACK_BIAS_VALIDATED = [{'track_name': '園田', 'surface': 'ダート', 'badge_label': '園田ダート・外枠 好走傾向 (+6.9%)'}, {'track_name': '高知', 'surface': 'ダート', 'badge_label': '高知ダート・外枠 好走傾向 (+7.0%)'}, {'track_name': '笠松', 'surface': 'ダート', 'badge_label': '笠松ダート・外枠 好走傾向 (+5.6%)'}, {'track_name': '水沢', 'surface': 'ダート', 'badge_label': '水沢ダート・外枠 不振傾向 (-5.1%)'}, {'track_name': '水沢', 'surface': 'ダート', 'badge_label': '水沢ダート・内枠 好走傾向 (+5.1%)'}, {'track_name': '笠松', 'surface': 'ダート', 'badge_label': '笠松ダート・内枠 不振傾向 (-4.7%)'}, {'track_name': '東京', 'surface': '芝', 'badge_label': '東京芝・内枠 不振傾向 (-4.6%)'}, {'track_name': '福島', 'surface': '芝', 'badge_label': '福島芝・中枠 不振傾向 (-5.0%)'}, {'track_name': '福島', 'surface': 'ダート', 'badge_label': '福島ダート・中枠 不振傾向 (-4.6%)'}, {'track_name': '高知', 'surface': 'ダート', 'badge_label': '高知ダート・中枠 不振傾向 (-3.5%)'}, {'track_name': '東京', 'surface': '芝', 'badge_label': '東京芝・中枠 好走傾向 (+3.6%)'}, {'track_name': '高知', 'surface': 'ダート', 'badge_label': '高知ダート・内枠 不振傾向 (-3.3%)'}, {'track_name': '金沢', 'surface': 'ダート', 'badge_label': '金沢ダート・逃げ・先行 好走傾向 (+3.4%)'}, {'track_name': '園田', 'surface': 'ダート', 'badge_label': '園田ダート・中枠 不振傾向 (-3.0%)'}, {'track_name': '福島', 'surface': 'ダート', 'badge_label': '福島ダート・内枠 好走傾向 (+3.1%)'}]

def track_bias_note(races):
    """場別傾向（検証通過15件）のうち本日開催場に該当するものを朝刊に併記。表示専用。"""
    today = {(r.get("course"), r.get("surface")) for r in races}
    hits = [b["badge_label"] for b in TRACK_BIAS_VALIDATED if (b["track_name"], b["surface"]) in today]
    if not hits:
        return ""
    return ("場別傾向メモ（過去2,422R・人気調整済み残差で前後半とも再現したもののみ）："
            + "、".join(hits) + "。本番モデルの順位・買い目には反映しておらず、読みの補助として併記する。")



def skip_note(races):
    """見送りレースと理由を記事本文に明記（v35 2ライン対応・表示専用）。"""
    floor, odds, v35_skip, gate = [], [], [], 0
    l1_cnt = l2_cnt = 0
    for r in races:
        tk = (r.get("tickets") or [{}])[0] if r.get("tickets") else {}
        flag = tk.get("skip_flag")
        line = tk.get("v35_line")
        label = f"{r.get('course')}{r.get('race_no')}R"
        if not flag and r.get("bet_eligible") is not False:
            if line == "L1":
                l1_cnt += 1
            elif line == "L2":
                l2_cnt += 1
            continue
        if flag == "floor_unmet_skip":
            mp, ratio, req = tk.get("min_profit_est_yen"), tk.get("min_payout_ratio_est"), tk.get("floor_ratio_required")
            trig = tk.get("trigami_prob_pct_est")
            floor.append(
                f"{label}（フロア未達：推定払戻比{ratio}倍＜必要{req}倍、最低利益推定"
                f"{'+' if isinstance(mp, (int, float)) and mp >= 0 else ''}{mp}円、"
                f"トリガミ確率{trig}%）")
        elif flag == "odds_missing_floor_unverified":
            odds.append(f"{label}（オッズ欠測）")
        elif flag and str(flag).startswith("v35_"):
            v35_skip.append(f"{label}（{tk.get('skip_reason') or flag}）")
        elif r.get("bet_eligible") is False:
            gate += 1
    total_skip = len(floor) + len(odds) + len(v35_skip) + gate
    bought = len(races) - total_skip
    if not total_skip:
        return f"本日は見送りなし、全{len(races)}鞍が購入対象だ。"
    line_str = f"（Line1安定{l1_cnt}鞍・Line2高配当{l2_cnt}鞍）" if (l1_cnt or l2_cnt) else ""
    txt = (f"購入対象は全{len(races)}鞍中{bought}鞍{line_str}、見送りは{total_skip}鞍"
           f"（v35条件外{len(v35_skip)}鞍・オッズ欠測{len(odds)}鞍・フロア未達{len(floor)}鞍・その他{gate}鞍）。"
           "見送りレースの買い目は記録用表示で、本精算には含めない。")
    if floor:
        txt += "フロア未達は" + "、".join(floor[:8]) + "。"
    if odds:
        txt += f"オッズ欠測は{len(odds)}鞍（" + "、".join(odds[:6]) + ("ほか" if len(odds) > 6 else "") + "）。"
    return txt

def _strict_tier_tag(rank):
    if rank == 1:
        return "💎ダイヤモンド1位"
    if rank == 2:
        return "🥇ゴールド2位"
    if rank == 3:
        return "🥈シルバー3位"
    if isinstance(rank, int) and 4 <= rank <= 6:
        return f"🥉ブロンズ{rank}位"
    return ""


def p2a_note(races, data=None):
    """厳選欄の解説文（v35 2ライン優先・朝固定対応・4段階ランク表示）。"""
    fixed = ((data or {}).get("strict_fixed") or {}).get("today") or {}
    fixed_races = fixed.get("races") if isinstance(fixed, dict) else None
    has_v35 = any(((r.get("tickets") or [{}])[0] or {}).get("v35_line") is not None
                  for r in races if r.get("tickets"))
    if isinstance(fixed_races, list):
        labels = []
        for idx, e in enumerate(fixed_races, 1):
            if not isinstance(e, dict):
                continue
            rk = e.get("rank") or idx
            tier_tag = _strict_tier_tag(rk)
            line = e.get("v35_line")
            boost = e.get("v35_boost_at_fix")
            gap = e.get("gap_at_fix")
            odds = e.get("axis_odds_at_fix")
            parts = []
            if line:
                parts.append("L2高配当" if line == "L2" else "L1安定")
            if boost is not None:
                parts.append(f"ブースト{float(boost):.3f}x")
            elif gap is not None:
                parts.append(f"差{float(gap):.2f}")
            if odds is not None:
                parts.append(f"軸{float(odds):.1f}倍")
            detail = f"（{'・'.join(parts)}）" if parts else ""
            prefix = f"【{tier_tag}】" if tier_tag else ""
            labels.append(f"{prefix}{e.get('course')}{e.get('race_no')}R{detail}")
        fixed_at = str(fixed.get("fixed_at") or "")[11:16]
        if has_v35:
            txt = (f"v35厳選（Line2高配当3連複6点を最優先＋残枠をLine1安定単複・残差ブースト順・最大6）は"
                   f"朝{fixed_at}に固定し、本日全{len(races)}鞍中{len(labels)}鞍。見送りレースは一切含まない。")
        else:
            txt = (f"厳選（買うレース・最大6）は朝{fixed_at}に固定し、本日全{len(races)}鞍中{len(labels)}鞍。"
                   "日中はオッズ変動で再選別しない。")
        if labels:
            txt += "厳選は" + "、".join(labels) + "。"
        return txt

    # 朝固定前フォールバック（v35優先）
    if has_v35:
        elig = []
        for r in races:
            tk = (r.get("tickets") or [{}])[0] if r.get("tickets") else {}
            if r.get("bet_eligible") is False or tk.get("skip_flag"):
                continue
            ln = tk.get("v35_line")
            if ln not in ("L1", "L2"):
                continue
            boost = tk.get("v35_axis_boost")
            t5 = r.get("top5") or []
            odds = t5[0].get("odds") if t5 else None
            prio = 2 if ln == "L2" else 1
            elig.append((prio, float(boost or 0.0), r, ln, boost, odds))
        elig.sort(key=lambda x: (-x[0], -x[1]))
        labels = [
            f"【{_strict_tier_tag(idx)}】{r.get('course')}{r.get('race_no')}R（{'L2高配当' if ln == 'L2' else 'L1安定'}"
            + (f"・ブースト{float(boost):.3f}x" if boost is not None else "")
            + (f"・軸{float(odds):.1f}倍" if odds is not None else "") + "）"
            for idx, (_, _, r, ln, boost, odds) in enumerate(elig[:6], 1)
        ]
        txt = (f"v35厳選（Line2高配当最優先＋Line1安定・最大6）は本日全{len(races)}鞍中、"
               f"購入対象{len(elig)}鞍（朝固定前・参考）。")
        if labels:
            txt += "上位候補は" + "、".join(labels) + "。"
        return txt

    cond, elig = [], []
    for r in races:
        t5 = r.get("top5") or []
        gap = race_gap(r)
        odds = t5[0].get("odds") if t5 else None
        if gap is None or gap < 1:
            continue
        odds_s = f"・軸{float(odds):.1f}倍" if odds is not None else ""
        label = f"{r.get('course')}{r.get('race_no')}R（差{gap:.2f}{odds_s}）"
        cond.append(label)
        tk = (r.get("tickets") or [{}])[0] if r.get("tickets") else {}
        if r.get("bet_eligible") is not False and not tk.get("skip_flag"):
            elig.append(label)
    txt = (f"厳選対象は本日全{len(races)}鞍中、条件該当{len(cond)}鞍・見送り除く{len(elig)}鞍（朝固定前・参考）。")
    if elig:
        txt += "厳選対象は" + "、".join(elig) + "。"
    return txt


def race_gap(race: Dict[str, Any]) -> Optional[float]:
    t5 = race.get("top5") or []
    if len(t5) >= 2 and t5[0].get("score") is not None and t5[1].get("score") is not None:
        return float(t5[0]["score"]) - float(t5[1]["score"])
    return None


def build_morning_article(pick: Dict[str, Any], data: Dict[str, Any], history: Any) -> Dict[str, Any]:
    races = data.get("races") or []
    total = len(races)
    venues = sorted({r.get("course") for r in races if r.get("course")})
    chuo = [r for r in races if r.get("kind") == "中央"]
    chiho = [r for r in races if r.get("kind") == "地方"]
    grade_super = [r for r in races if r.get("race_grade") == "超おすすめ"]
    grade_feature = [r for r in races if r.get("race_grade") == "注目レース"]
    prev_date = None
    dates = sorted({s.get("date") for s in history_snapshots(history) if s.get("date")})
    past = [d for d in dates if d and d < today_jst()]
    if past:
        prev_date = past[-1]
    prev_sum = day_summary(history, prev_date) if prev_date else None

    def prev_paragraph() -> str:
        base_tail = "凍結モデルは数字をいじらない分、その日の地力がそのまま紙面に出る。シャドウ（純粋能力・EV）の列は検証中の参考表示であり、本番の買い目とは分けて読んでほしい。答え合わせは今夜の検証号で。"
        if prev_sum:
            return (
                f"前日（{date_label_jp(prev_date)}）は確定{prev_sum['races']}鞍で投資{fmt_int(prev_sum['cost'])}円に対し回収{fmt_int(prev_sum['ret'])}円、"
                f"回収率{fmt_num(prev_sum['roi'], 1)}%、収支{fmt_sign_yen(prev_sum['profit'])}。軸の単勝的中は{prev_sum['win_hits']}鞍、"
                f"3着内率は{fmt_num(prev_sum['top3_rate'], 1)}%（{prev_sum['top3_hits']}/{prev_sum['races']}鞍）だった。{base_tail}"
            )
        return base_tail

    if pick.get("pick_mode") != "race" or not pick.get("race"):
        title = f"本日全{total}鞍は混戦模様 ― 指数差3.0以上の看板レースなし"
        lead = (
            f"本日の一面は総括展望。凍結モデル34.23の選定ルールv2では、全{total}鞍を通じて2番手との指数差が3.0以上開いたレースがなく、"
            f"看板レースは立てない日となった。{'・'.join(venues)}の{total}鞍を、印と買い目で追う。"
        )
        p2 = (
            f"内訳は中央{len(chuo)}鞍・地方{len(chiho)}鞍。超おすすめは{len(grade_super)}鞍、注目レースは{len(grade_feature)}鞍。"
            "指数差の小さい日は無理に軸を立てず、各レースの印の並びと買い目の妙味で読むのが本紙の姿勢だ。"
        )
        caution = central_turf_caution(data, races)
        body = [p2, p2a_note(races, data), skip_note(races), "v36方針: Line1は1.3〜1.6倍の単勝500円のみ（薄利・複勝トリガミ排除）、Line2は案A（本線3連複推定4.0倍未満のガチガチ戦は丸ごと見送り）を本番採用。案B（推定6.0倍未満カット）・嫌われ軸（ドリフト）回避・純粋ML乖離穴馬はシャドウ並走計測中。"] + ([caution] if caution else []) + ([track_bias_note(races)] if track_bias_note(races) else []) + [prev_paragraph()]
        return {"title": title, "lead": lead, "body": body, "generated_at": now_jst().isoformat()}

    pr = pick["race"]
    ph = pick.get("headline") or {}
    axis = pr.get("axis") or {}
    second = pr.get("second") or {}
    gap = pr.get("score_gap")
    live_race = next((r for r in races if str(r.get("id")) == str(pr.get("race_id"))), None)
    t5 = (live_race or {}).get("top5") or []
    third = t5[2] if len(t5) >= 3 else None

    gaps = [race_gap(r) for r in races]
    gaps = [g for g in gaps if g is not None]
    is_max_gap = gap is not None and gaps and abs(max(gaps) - float(gap)) < 0.005

    low_caution = bool(ph.get("low_odds_caution"))
    title = (
        f"指数差{fmt_num(gap)}、{pr.get('course')}{pr.get('race_no')}Rに{ph.get('tier_label') or '筆頭軸'} ― "
        f"◎{axis.get('name')}" + ("、低配当注意で挑む" if low_caution else "")
    )
    day_ctx = (
        f"中央開催はなく、地方{len(venues)}場{total}鞍の中で、"
        if not chuo else
        f"中央{len(chuo)}鞍・地方{len(chiho)}鞍の全{total}鞍の中で、"
    )
    lead = (
        f"本日の一面は{pr.get('course')}{pr.get('race_no')}R・{pr.get('name')}。馬玄v36は{axis.get('horse_no')}番{axis.get('name')}を本命に据えた。"
        f"指数{fmt_num(axis.get('score'))}、信頼度{fmt_num(pr.get('race_confidence_score'), 1)}。"
        f"{day_ctx}2番手との指数差{fmt_num(gap)}は{'当日最大の開きとなった' if is_max_gap else '看板に立つ開きとなった'}。"
    )

    p1_parts = [f"{axis.get('name')}の指数{fmt_num(axis.get('score'))}に対し、○{second.get('horse_no')}番{second.get('name')}は{fmt_num(second.get('score'))}"]
    if third:
        p1_parts.append(f"▲{third.get('horse_no')}番{third.get('name')}は{fmt_num(third.get('score'))}")
    p1 = "、".join(p1_parts) + "。"
    pure = pr.get("pure_axis") or {}
    if pure.get("matches_axis"):
        p1 += "純粋能力の軸とも一致する。"
    elif pure:
        p1 += "なお純粋能力の軸とは一致しておらず、その点は割り引いて読みたい。"
    tk = pr.get("tickets") or {}
    lines = tk.get("lines") or []
    if lines:
        p1 += f"買い目は{len(lines)}点、計{fmt_int(tk.get('cost_yen'))}円を軸中心に組み立てている。"
    p1 += f"{pr.get('surface')}{pr.get('distance_m')}m、{pr.get('runner_count')}頭立て、{pr.get('post_time')}発走。"
    for c in ph.get("cautions") or []:
        p1 += f"注意点として、{c}。"

    cands = ((pick.get("selection_summary") or {}).get("candidates_top") or [])
    p2_parts = []
    others = [c for c in cands if str(c.get("race_id")) != str(pr.get("race_id"))]
    if others:
        o = others[0]
        p2_parts.append(
            f"もう1つの勝負は{o.get('race_label')}。◎{o.get('axis_no')}番{o.get('axis_name')}、2番手との差{fmt_num(o.get('score_gap'))}、格付けはTier {o.get('tier')}。"
        )
    if grade_super:
        ss = []
        for r in grade_super[:3]:
            rt5 = (r.get("top5") or [{}])
            ax = rt5[0] if rt5 else {}
            ss.append(f"{r.get('course')}{r.get('race_no')}R・{r.get('name')}の◎{ax.get('horse_no')}番{ax.get('name')}（信頼度{fmt_num(r.get('race_confidence_score'), 0)}）")
        p2_parts.append(f"本日の超おすすめは{len(grade_super)}鞍で、{'、'.join(ss)}が並ぶ。")
    p2_parts.append(
        f"本日は{'・'.join(venues)}の全{total}鞍で、超おすすめ{len(grade_super)}鞍、注目レース{len(grade_feature)}鞍、残る{total - len(grade_super) - len(grade_feature)}鞍はデータ不足・様子見の扱いだ。"
    )
    p2 = "".join(p2_parts)

    caution = central_turf_caution(data, races)
    body = [p1, p2, p2a_note(races, data), skip_note(races), "v36方針: Line1は1.3〜1.6倍の単勝500円のみ（薄利・複勝トリガミ排除）、Line2は案A（本線3連複推定4.0倍未満のガチガチ戦は丸ごと見送り）を本番採用。案B（推定6.0倍未満カット）・嫌われ軸（ドリフト）回避・純粋ML乖離穴馬はシャドウ並走計測中。"] + ([caution] if caution else []) + ([track_bias_note(races)] if track_bias_note(races) else []) + [prev_paragraph()]
    return {"title": title, "lead": lead, "body": body, "generated_at": now_jst().isoformat()}



def write_verify_slim(history: Any) -> None:
    """夜号表示用の軽量履歴（直近3日分・必要項目のみ）。
    history.json 本体は約49MBありスマホで開けないため、表示専用の抜粋を作る。"""
    try:
        snaps = history_snapshots(history)
        dates = sorted({s.get("date") for s in snaps if s.get("date")})[-3:]
        keep = ("date","kind","course","race_no","name","post_time","settlement_complete","bet_eligible","skip_flag",
                "cost","all_bet_return","race_profit","win_hit","result_finishes",
                "settled_lines","post_odds","surface")
        out = {}
        for s in snaps:
            if s.get("date") not in dates:
                continue
            fp = s.get("frozen_prediction") or {}
            rec = {k: s.get(k) for k in keep}
            for _k in ("alloc_d_settlement","hybrid_shadow_settlement","floor_tilt_settlement"):
                _v = s.get(_k) or {}
                if isinstance(_v, dict) and _v.get("settlement_complete"):
                    rec[_k] = {"settlement_complete": True,
                               "cost": sum(int(l.get("stake_yen") or 0) for l in (_v.get("settled_lines") or []) if isinstance(l, dict)),
                               "all_bet_return": _v.get("all_bet_return")}
            rec["last_top6"] = [{"horse_no": x.get("horse_no"), "form_score": x.get("form_score")}
                                for x in (s.get("last_top6") or []) if isinstance(x, dict)]
            rec["frozen_prediction"] = {
                "top5": [{"horse_no": x.get("horse_no"), "name": x.get("name")} for x in (fp.get("top5") or [])],
                "all_horses": [{"horse_no": x.get("horse_no"), "name": x.get("name")} for x in (fp.get("all_horses") or [])],
            }
            out[str(s.get("race_id") or len(out))] = rec
        payload = {"updated_at": (history or {}).get("updated_at"), "snapshots": out}
        (ROOT / "verify_slim.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        # Actionsのcommit対象はdaily_article.json等に限られるため、同じ抜粋をそこにも同梱する
        d = load_daily_article(); d["verify_slim"] = payload; save_daily_article(d)
        print(f"verify_slim.json written: {len(out)} races, dates={dates}")
    except Exception as e:
        print(f"verify_slim write failed (continuing): {e}", file=sys.stderr)

def run_morning() -> int:
    today = today_jst()
    no_wait = os.environ.get("SHIMBUN_NO_WAIT") == "1"
    # 朝刊は朝に確定し日中差し替えない。schedule遅延実行による上書き防止（手動triggerが先行した場合）
    if os.environ.get("SHIMBUN_FORCE") != "1":
        try:
            existing = (load_daily_article().get("articles") or {}).get(today) or {}
            pick_path = ROOT / "headline_pick.json"
            pick_date = json.loads(pick_path.read_text(encoding="utf-8")).get("race_date") if pick_path.exists() else None
            if existing.get("morning") and pick_date == today:
                print(f"morning already published for {today}; skipping regeneration (headline fixed in the morning)")
                try:
                    write_verify_slim(fetch_json(HISTORY_URL))
                except Exception as e:
                    print(f"verify_slim refresh failed (continuing): {e}", file=sys.stderr)
                return 0
        except Exception as e:
            print(f"morning idempotency check failed (continuing): {e}", file=sys.stderr)
    data = None
    for attempt in range(7):
        try:
            data = fetch_json(DATA_URL)
        except Exception as e:
            print(f"data.json fetch failed (attempt {attempt + 1}): {e}", file=sys.stderr)
            data = None
        if data and data.get("race_date") == today:
            break
        if attempt < 6 and not no_wait:
            print("data.json is not for today yet; waiting 5 minutes...", file=sys.stderr)
            time.sleep(300)
        data = data if (data and data.get("race_date") == today) else None
        if no_wait:
            break
    if not data:
        print("ERROR: today's data.json is not available; aborting without changes.", file=sys.stderr)
        return 1
    tmp = Path("/tmp/shimbun-data.json")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = ROOT / "headline_pick.json"
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "select_headline.py"), "--input", str(tmp), "--rule", "v2", "--output", str(out)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        print("select_headline.py failed:", r.stdout, r.stderr, file=sys.stderr)
        return 1
    pick = json.loads(out.read_text(encoding="utf-8"))
    if pick.get("race_date") != today:
        print("ERROR: headline_pick.json race_date mismatch; aborting.", file=sys.stderr)
        return 1
    try:
        history = fetch_json(HISTORY_URL)
    except Exception as e:
        print(f"history.json fetch failed (continuing without it): {e}", file=sys.stderr)
        history = {}
    write_verify_slim(history)
    article = build_morning_article(pick, data, history)
    set_article(today, "morning", article)
    print(f"morning published: {article['title']}")
    return 0


# ---------------------------------------------------------------- 夜刊

def build_evening_article(v: Dict[str, Any], history: Any, pick: Dict[str, Any]) -> Dict[str, Any]:
    mp = v.get("morning_pick") or {}
    status = v.get("verification_status")
    date = v.get("race_date") or today_jst()
    label = mp.get("race_label") or "朝刊トップ"
    closing = "モデル34.23は凍結のまま手を入れない。勝った日も負けた日も、朝の見出しと夜の結果を並べて検証し続けることが本紙の役割になる。"

    if status == "no_headline_race":
        title = "本日は看板レースなし ― 総括の日の検証"
        lead = "本日は朝刊で看板レースを立てない総括の日だったため、検証号も個別レースの答え合わせは行わない。"
        ds = v.get("day_summary_reference") or {}
        p = ""
        if ds.get("settled_races"):
            p = (f"当日全体では{ds.get('settled_races')}鞍が確定し、投資{fmt_int(ds.get('total_cost_yen'))}円に対し回収{fmt_int(ds.get('total_return_yen'))}円、"
                 f"回収率{fmt_num(ds.get('roi_pct'), 1)}%、収支{fmt_sign_yen(ds.get('total_profit_yen'))}だった。")
        return {"title": title, "lead": lead, "body": [p, closing], "generated_at": now_jst().isoformat()}

    if status in ("cancelled_or_unfetched", "pending"):
        reason = "開催中止または結果未取得のため、答え合わせは実施できなかった" if status == "cancelled_or_unfetched" else "夜刊の照合時点では結果が未確定で、答え合わせは持ち越しとなった"
        title = (f"{label}は開催中止・結果未取得 ― ◎{mp.get('axis_name')}の答え合わせは実施なし" if status == "cancelled_or_unfetched"
                 else f"{label}は結果未確定 ― ◎{mp.get('axis_name')}の答え合わせは持ち越し")
        lead = (
            f"朝刊の一面トップに据えられた{label}は、{reason}。別レースへの差し替えはせず、朝の見出しはそのまま記録する。"
            f"朝の指数は◎{mp.get('axis_no')}番{mp.get('axis_name')}が{fmt_num(mp.get('axis_score'))}、2番手との差{fmt_num(mp.get('score_gap'))}、格付けはTier {mp.get('tier')}だった。"
        )
        return {"title": title, "lead": lead, "body": [closing], "generated_at": now_jst().isoformat()}

    res = v.get("result") or {}
    ev = v.get("evaluation") or {}
    top3 = res.get("top3") or []
    top3_txt = "、".join(f"{t.get('rank')}着に{'◎' if t.get('horse_no') == mp.get('axis_no') else ''}{t.get('horse_no')}番{t.get('name')}" for t in top3)
    profit = res.get("race_profit_yen")
    title = v.get("evening_headline_suggestion") or f"{label}の答え合わせ"
    lead = (
        f"朝刊の一面トップに据えられた{label}は、◎{mp.get('axis_no')}番{mp.get('axis_name')}が{res.get('axis_finish_rank')}着。"
        f"着順は{top3_txt}。買い目は{res.get('settled_line_count')}点のうち{res.get('hit_line_count')}点が的中して{fmt_int(res.get('all_bet_return_yen'))}円を回収し、"
        f"この一戦の収支は{fmt_sign_yen(profit)}、回収率{fmt_num(res.get('roi_pct'), 1)}%。2軸判定は「{ev.get('overall_verdict')}」となった。"
    )
    hits = res.get("hit_lines") or []
    hit_txt = "、".join(f"{h.get('label')}（{fmt_int(h.get('stake_yen'))}円→{fmt_int(h.get('return_yen'))}円）" for h in hits)
    p1 = (
        f"朝の指数は◎{mp.get('axis_name')}{fmt_num(mp.get('axis_score'))}、2番手との差{fmt_num(mp.get('score_gap'))}だった。"
        f"結果は{top3_txt}。"
        + (f"的中した買い目は{hit_txt}の{len(hits)}点で、投資{fmt_int(res.get('cost_yen'))}円に対し{fmt_int(res.get('all_bet_return_yen'))}円を回収、収支は{fmt_sign_yen(profit)}。" if hits else f"買い目は的中なく、投資{fmt_int(res.get('cost_yen'))}円は実らなかった。")
    )
    for c in mp.get("cautions") or []:
        p1 += f"朝刊で触れた注意点（{c}）も含めての結果である。"

    ds = v.get("day_summary_reference") or {}
    p2 = ""
    if ds.get("settled_races"):
        p2 = (
            f"当日全体では{ds.get('settled_races')}鞍が確定し、投資{fmt_int(ds.get('total_cost_yen'))}円に対し回収{fmt_int(ds.get('total_return_yen'))}円、"
            f"回収率{fmt_num(ds.get('roi_pct'), 1)}%、収支{fmt_sign_yen(ds.get('total_profit_yen'))}。本番の軸の単勝的中は{ds.get('axis_win_hits')}鞍、"
            f"3着内率は{fmt_num(ds.get('axis_top3_rate_pct'), 1)}%（{ds.get('axis_top3_hits')}/{ds.get('settled_races')}鞍）だった。"
        )
        cb = course_breakdown(history, date)
        if len(cb) >= 2:
            plus = [b for b in cb if (b.get("profit") or 0) > 0]
            worst = min(cb, key=lambda b: b.get("profit") or 0)
            if plus:
                best = max(plus, key=lambda b: b.get("profit") or 0)
                p2 += f"場別では{best['course']}が回収率{fmt_num(best.get('roi'), 1)}%とプラス（{fmt_sign_yen(best.get('profit'))}）。"
            if worst and (worst.get("profit") or 0) < 0:
                p2 += f"{worst['course']}は回収率{fmt_num(worst.get('roi'), 1)}%（{fmt_sign_yen(worst.get('profit'))}）と全体の足を引っ張った。"

    p3_parts = []
    cands = ((pick.get("selection_summary") or {}).get("candidates_top") or [])
    others = [c for c in cands if str(c.get("race_id")) != str(mp.get("race_id"))]
    if others:
        o = others[0]
        snaps = {str(s.get("race_id")): s for s in history_snapshots(history)}
        s = snaps.get(str(o.get("race_id")))
        if s and s.get("settlement_complete"):
            finishes = s.get("result_finishes") or []
            axis_no = o.get("axis_no")
            rank = (finishes.index(axis_no) + 1) if axis_no in finishes else None
            rank_txt = f"{rank}着" if rank else "着外"
            p3_parts.append(
                f"もう1つの勝負・{o.get('race_label')}は、◎{axis_no}番{o.get('axis_name')}が{rank_txt}、収支は{fmt_sign_yen(s.get('race_profit'))}だった。"
            )
    p3_parts.append(closing)
    p3 = "".join(p3_parts)

    body = [p for p in [p1, p2, p3] if p]
    return {"title": title, "lead": lead, "body": body, "generated_at": now_jst().isoformat()}


def run_evening() -> int:
    today = today_jst()
    pick_path = ROOT / "headline_pick.json"
    if not pick_path.exists():
        print("ERROR: headline_pick.json not found; aborting (no reselection).", file=sys.stderr)
        return 1
    pick = json.loads(pick_path.read_text(encoding="utf-8"))
    if pick.get("race_date") != today:
        print(f"ERROR: headline_pick.json race_date={pick.get('race_date')} != today {today}; aborting.", file=sys.stderr)
        return 1
    try:
        history = fetch_json(HISTORY_URL)
    except Exception as e:
        print(f"ERROR: history.json fetch failed: {e}", file=sys.stderr)
        return 1
    tmp = Path("/tmp/shimbun-history.json")
    tmp.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "verify_evening.py"),
         "--pick", str(pick_path), "--history", str(tmp),
         "--output-json", str(ROOT / "verification.json"), "--output-md", str(ROOT / "VERIFICATION.md")],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        print("verify_evening.py failed:", r.stdout, r.stderr, file=sys.stderr)
        return 1
    write_verify_slim(history)
    v = json.loads((ROOT / "verification.json").read_text(encoding="utf-8"))
    article = build_evening_article(v, history, pick)
    set_article(today, "evening", article)
    print(f"evening published: {article['title']}")
    return 0


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("morning", "evening"):
        print("usage: generate.py [morning|evening]", file=sys.stderr)
        return 2
    return run_morning() if sys.argv[1] == "morning" else run_evening()


if __name__ == "__main__":
    sys.exit(main())
