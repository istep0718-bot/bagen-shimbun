#!/usr/bin/env python3
"""馬玄新聞 一面見出し選定スクリプト（legacy / v2 切替対応）.

data.json を入力として一面トップ（レース・◎・指数差・看板の格）を決定し、
朝の時点で固定する headline_pick.json を出力する。
BAGEN予測モデル本体の計算は一切変更・再計算しない。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

JST = timezone(timedelta(hours=9))

CHUO_COURSES = frozenset(
    ["札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉"]
)

# legacy (input/index.html L314-316)
LEGACY_SPECIAL_RE = re.compile(r"(記念|ステークス|カップ|賞)$")
LEGACY_KUMI_RE = re.compile(r"組$")

# v2 featured race detection (SPEC_v2.md Section 3.3)
V2_KUMI_EXCLUDE_RE = re.compile(r"組(?:\([^)]*\))?$")
V2_CHUO_FEATURED_KW_RE = re.compile(
    r"(記念|ステークス|カップ|賞|大賞典|ダービー|オークス|特別|重賞|トロフィー|スプリント|クラシック|グランプリ)"
)
V2_CHUO_FEATURED_SUFFIX_RE = re.compile(r"[^\x00-\x7F][CSＣＳ]$")
V2_CHIHO_GRADED_RE = re.compile(r"(重賞|大賞典|ダービー|オークス|グランプリ|Jpn|記念)")

# v2 thresholds (SPEC_v2.md Section 3.2)
V2_GAP_FLOOR = 3.0
V2_GAP_TIER_A = 5.0
V2_GAP_TIER_S = 10.0
V2_LOW_ODDS_THRESHOLD = 1.5

TIER_META: Dict[str, Dict[str, Any]] = {
    "S": {"rank": 3, "label": "断然・筆頭軸", "stamp": "筆頭軸"},
    "A": {"rank": 2, "label": "有力軸", "stamp": "有力軸"},
    "B": {"rank": 1, "label": "接戦注目", "stamp": "接戦注目"},
    "C": {"rank": 0, "label": "看板馬なし・総括", "stamp": "総括展望"},
}

GRADE_RANK: Dict[str, int] = {
    "超おすすめ": 2,
    "注目レース": 1,
}


def infer_kind(race: Dict[str, Any]) -> str:
    kind = race.get("kind")
    if kind in ("中央", "地方"):
        return kind
    course = race.get("course") or ""
    if course in CHUO_COURSES:
        return "中央"
    if course:
        return "地方"
    return "不明"


def is_special_legacy(race: Dict[str, Any]) -> bool:
    name = race.get("name") or ""
    return bool(LEGACY_SPECIAL_RE.search(name)) and not bool(LEGACY_KUMI_RE.search(name))


def feature_priority_v2(race: Dict[str, Any], kind: str) -> int:
    name = race.get("name") or ""
    if V2_KUMI_EXCLUDE_RE.search(name):
        return 0
    if kind == "中央":
        if V2_CHUO_FEATURED_KW_RE.search(name) or V2_CHUO_FEATURED_SUFFIX_RE.search(name):
            return 2
        return 0
    if kind == "地方":
        if V2_CHIHO_GRADED_RE.search(name):
            return 1
        return 0
    return 0


def adapt_race(raw: Dict[str, Any]) -> Dict[str, Any]:
    """index.html の adaptRace 相当のデータ正規化（元スコアは一切改変しない）。"""
    all_horses: Dict[Any, Dict[str, Any]] = {}
    for h in raw.get("horses") or []:
        no = h.get("horse_no")
        all_horses[no] = {
            "horse_no": no,
            "name": h.get("name") or h.get("horse") or "",
            "jockey": h.get("jockey") or "",
            "odds": h.get("odds"),
            "score": h.get("score"),
            "frame_no": h.get("frame_no"),
            "odds_free_rank": h.get("odds_free_rank"),
            "estimated_win_return_pct": h.get("estimated_win_return_pct"),
        }

    top5: List[Dict[str, Any]] = []
    for h in raw.get("top5") or []:
        no = h.get("horse_no")
        base = all_horses.get(no, {})
        entry = {
            "horse_no": no,
            "name": h.get("name") or h.get("horse") or base.get("name") or f"馬番{no}",
            "jockey": h.get("jockey") or base.get("jockey") or "",
            "odds": h.get("odds") if h.get("odds") is not None else base.get("odds"),
            "score": h.get("score"),
            "frame_no": h.get("frame_no") if h.get("frame_no") is not None else base.get("frame_no"),
            "odds_free_rank": (
                h.get("odds_free_rank")
                if h.get("odds_free_rank") is not None
                else base.get("odds_free_rank")
            ),
            "estimated_win_return_pct": (
                h.get("estimated_win_return_pct")
                if h.get("estimated_win_return_pct") is not None
                else base.get("estimated_win_return_pct")
            ),
        }
        top5.append(entry)
        if no not in all_horses:
            all_horses[no] = entry

    pure: Optional[Dict[str, Any]] = None
    for h in all_horses.values():
        if h.get("odds_free_rank") == 1:
            pure = h
            break
    if pure is None:
        hsm = raw.get("hybrid_shadow_meta") or {}
        if isinstance(hsm, dict) and isinstance(hsm.get("top"), list):
            for x in hsm["top"]:
                if x.get("odds_free_rank") == 1:
                    no = x.get("horse_no")
                    pure = all_horses.get(no) or {
                        "horse_no": no,
                        "name": x.get("name") or x.get("horse") or f"馬番{no}",
                    }
                    break

    tickets_raw = raw.get("tickets")
    tk0 = tickets_raw[0] if isinstance(tickets_raw, list) and tickets_raw else None
    tickets = (
        {
            "pattern_type": tk0.get("pattern_type"),
            "v35_line": tk0.get("v35_line"),
            "v35_axis_boost": tk0.get("v35_axis_boost"),
            "v35_l3_picks": list(tk0.get("v35_l3_picks") or []) or None,
            "skip_flag": tk0.get("skip_flag"),
            "skip_reason": tk0.get("skip_reason"),
            "cost_yen": tk0.get("cost_yen"),
            "lines": list(tk0.get("lines") or []),
        }
        if isinstance(tk0, dict)
        else None
    )

    kind = infer_kind(raw)
    gap: Optional[float] = None
    if (
        len(top5) >= 2
        and top5[0].get("score") is not None
        and top5[1].get("score") is not None
    ):
        gap = round(float(top5[0]["score"]) - float(top5[1]["score"]), 4)

    pure_match: Optional[bool] = None
    if pure is not None and top5:
        pure_match = pure.get("horse_no") == top5[0].get("horse_no")

    v35_line = tk0.get("v35_line") if isinstance(tk0, dict) else None
    v35_l3_picks = list(tk0.get("v35_l3_picks") or []) if isinstance(tk0, dict) else []
    l3_axis = all_horses.get(v35_l3_picks[0]) if (v35_line == "L3" and v35_l3_picks) else None
    v35_boost = tk0.get("v35_axis_boost") if isinstance(tk0, dict) else None
    if v35_boost is None and raw.get("horses"):
        h0 = raw["horses"][0]
        if isinstance(h0, dict):
            v35_boost = h0.get("v35_boost")
    skip_flag = tk0.get("skip_flag") if isinstance(tk0, dict) else None

    return {
        "race_id": str(raw.get("id") or ""),
        "kind": kind,
        "course": raw.get("course") or "?",
        "race_no": raw.get("race_no"),
        "name": raw.get("name") or "",
        "post_time": raw.get("post_time") or "",
        "surface": raw.get("surface") or "",
        "distance_m": raw.get("distance_m"),
        "runner_count": raw.get("runner_count"),
        "is_finished": bool(raw.get("is_finished")),
        "race_confidence_score": raw.get("race_confidence_score"),
        "race_grade": raw.get("race_grade") or "",
        "bet_eligible": raw.get("bet_eligible"),
        "v35_line": v35_line,
        "v35_l3_picks": v35_l3_picks,
        "l3_axis": l3_axis,
        "v35_axis_boost": float(v35_boost) if v35_boost is not None else None,
        "drift_warning": bool(raw.get("drift_warning") or (isinstance(tk0, dict) and tk0.get("drift_warning"))),
        "axis_early_odds": (tk0.get("axis_early_odds") if isinstance(tk0, dict) else None) or raw.get("axis_early_odds"),
        "axis_drift_pct": (tk0.get("axis_drift_pct") if isinstance(tk0, dict) else None) or raw.get("axis_drift_pct"),
        "skip_flag": skip_flag,
        "strict_fixed": raw.get("strict_fixed"),
        "strict_fixed_rank": raw.get("strict_fixed_rank"),
        "is_special_legacy": is_special_legacy(raw),
        "feature_priority_v2": feature_priority_v2(raw, kind),
        "score_gap": gap,
        "top5": top5,
        "pure": pure,
        "pure_axis_match": pure_match,
        "tickets": tickets,
    }


def _gap_or_neg_inf(race: Dict[str, Any]) -> float:
    return race["score_gap"] if race["score_gap"] is not None else -math.inf


def _conf_or_zero(race: Dict[str, Any]) -> float:
    c = race.get("race_confidence_score")
    return float(c) if c is not None else 0.0


def _race_payload(race: Dict[str, Any]) -> Dict[str, Any]:
    axis = race.get("l3_axis") or (race["top5"][0] if race["top5"] else None)
    second = race["top5"][1] if len(race["top5"]) >= 2 else None
    pure = race.get("pure")
    return {
        "race_id": race["race_id"],
        "kind": race["kind"],
        "course": race["course"],
        "race_no": race["race_no"],
        "name": race["name"],
        "post_time": race["post_time"],
        "surface": race["surface"],
        "distance_m": race["distance_m"],
        "runner_count": race["runner_count"],
        "race_confidence_score": race["race_confidence_score"],
        "race_grade": race["race_grade"],
        "is_featured_race": race["feature_priority_v2"] > 0,
        "feature_priority_v2": race["feature_priority_v2"],
        "score_gap": race["score_gap"],
        "axis": (
            {
                "horse_no": axis["horse_no"],
                "name": axis["name"],
                "score": axis["score"],
                "odds": axis["odds"],
                "odds_free_rank": axis["odds_free_rank"],
            }
            if axis
            else None
        ),
        "second": (
            {
                "horse_no": second["horse_no"],
                "name": second["name"],
                "score": second["score"],
                "odds": second["odds"],
            }
            if second
            else None
        ),
        "pure_axis": (
            {
                "horse_no": pure["horse_no"],
                "name": pure["name"],
                "matches_axis": race["pure_axis_match"],
            }
            if pure
            else None
        ),
        "tickets": race["tickets"],
    }


def _candidate_brief(race: Dict[str, Any], tier: Optional[str] = None) -> Dict[str, Any]:
    axis = race["top5"][0] if race["top5"] else {}
    return {
        "race_id": race["race_id"],
        "kind": race["kind"],
        "race_label": f"{race['course']}{race['race_no']}R {race['name']}",
        "axis_no": axis.get("horse_no"),
        "axis_name": axis.get("name"),
        "axis_odds": axis.get("odds"),
        "score_gap": race["score_gap"],
        "race_confidence_score": race["race_confidence_score"],
        "race_grade": race["race_grade"],
        "pure_axis_match": race["pure_axis_match"],
        "feature_priority_v2": race["feature_priority_v2"],
        "tier": tier,
    }


def select_legacy(races: List[Dict[str, Any]], data: Dict[str, Any], top_k: int) -> Dict[str, Any]:
    """input/index.html の buildHeadline + heroPick を忠実に再現する。"""
    chuo = [r for r in races if r["kind"] == "中央"]
    sp_chuo_list = sorted(
        [r for r in chuo if r["is_special_legacy"]],
        key=lambda r: -_conf_or_zero(r),
    )
    sp_chuo = sp_chuo_list[0] if sp_chuo_list else None

    by_gap = sorted(races, key=lambda r: -_gap_or_neg_inf(r))
    gap_top = by_gap[0] if by_gap else None

    sp_any_list = sorted(
        [r for r in races if r["is_special_legacy"]],
        key=lambda r: -_conf_or_zero(r),
    )
    sp_any = sp_any_list[0] if sp_any_list else None

    reason = ""
    if sp_chuo is not None:
        hero = sp_chuo
        stamp = "注目"
        reason = "legacy_spChuo: 中央特別戦を信頼度最優先"
    elif gap_top is not None and _gap_or_neg_inf(gap_top) >= 5.0:
        hero = gap_top
        stamp = "鉄板"
        reason = "legacy_gap_ge_5: 全レース最大指数差（>=5.0）"
    elif sp_any is not None:
        hero = sp_any
        stamp = "注目"
        reason = "legacy_spAny: 地方含む特別戦を信頼度優先"
    else:
        # index.html L404-409, L514-515 heroPick fallback
        pool = [r for r in races if r["top5"]]
        live = [r for r in pool if not r["is_finished"]]
        src = live if live else pool
        fallback = sorted(
            src,
            key=lambda r: (-_conf_or_zero(r), -_gap_or_neg_inf(r)),
        )
        hero = fallback[0] if fallback else None
        stamp = "号外"
        reason = "legacy_confTop_fallback: 特別戦・指数差5以上なしのため信頼度トップ"

    picked_at = datetime.now(JST).isoformat(timespec="seconds")
    race_date = data.get("race_date") or ""

    if hero is None:
        return {
            "schema_version": "headline_pick.v2",
            "rule": "legacy",
            "race_date": race_date,
            "data_generated_at": data.get("generated_at"),
            "picked_at": picked_at,
            "pick_mode": "summary",
            "headline": {
                "tier": None,
                "tier_label": "対象なし",
                "stamp": "号外",
                "selection_reason": "対象レースなし",
                "cautions": [],
                "suggested_title": f"{race_date} ― 本日の対象レースなし",
            },
            "race": None,
            "featured_chuo_note": None,
            "selection_summary": {
                "total_races": len(races),
                "candidates_top": [],
            },
        }

    axis = hero["top5"][0] if hero["top5"] else {}
    suggested_title = (
        f"【{hero['name']}】{hero['course']}{hero['race_no']}R "
        f"◎{axis.get('name', '')}（{stamp}／指数差{hero['score_gap']}）"
    )
    return {
        "schema_version": "headline_pick.v2",
        "rule": "legacy",
        "race_date": race_date,
        "data_generated_at": data.get("generated_at"),
        "picked_at": picked_at,
        "pick_mode": "race",
        "headline": {
            "tier": None,
            "tier_label": f"旧ルール（{stamp}）",
            "stamp": stamp,
            "selection_reason": reason,
            "cautions": [],
            "suggested_title": suggested_title,
        },
        "race": _race_payload(hero),
        "featured_chuo_note": None,
        "selection_summary": {
            "total_races": len(races),
            "sp_chuo_count": len(sp_chuo_list),
            "sp_any_count": len(sp_any_list),
            "candidates_top": [_candidate_brief(r) for r in by_gap[:top_k]],
        },
    }


def _evaluate_tier_v2(race: Dict[str, Any]) -> Tuple[str, str, bool]:
    """(effective_tier, base_tier, demoted) を返す。"""
    gap = race["score_gap"]
    if gap is None or gap < V2_GAP_FLOOR:
        return ("C", "C", False)
    if gap >= V2_GAP_TIER_S:
        base = "S"
    elif gap >= V2_GAP_TIER_A:
        base = "A"
    else:
        base = "B"

    # 純粋能力軸（odds_free_rank==1）が本紙◎と不一致なら実効Tierを1段階引き下げ
    if race["pure_axis_match"] is False:
        if base == "S":
            return ("A", base, True)
        if base == "A":
            return ("B", base, True)
        return ("B", base, False)
    return (base, base, False)


def _v2_sort_key(item: Tuple[Dict[str, Any], str, str, bool]) -> Tuple[Any, ...]:
    race, eff_tier, _base_tier, _demoted = item
    axis = race["top5"][0] if race["top5"] else {}
    has_odds = 1 if axis.get("odds") is not None else 0
    pure_match_rank = 1 if race["pure_axis_match"] is True else 0
    grade_rank = GRADE_RANK.get(race["race_grade"], 0)
    return (
        -TIER_META[eff_tier]["rank"],
        -has_odds,
        -race["feature_priority_v2"],
        -pure_match_rank,
        -_gap_or_neg_inf(race),
        -grade_rank,
        -_conf_or_zero(race),
        race["race_id"],
    )


def _build_v2_title(race: Dict[str, Any], eff_tier: str, low_odds: bool) -> str:
    axis = race.get("l3_axis") or race["top5"][0]
    gap_str = f"{race['score_gap']:.2f}" if race.get("score_gap") is not None else "—"
    race_tag = f"{race['course']}{race['race_no']}R {race['name']}".strip()
    v35_line = race.get("v35_line")
    boost = race.get("v35_axis_boost")
    if v35_line in ("L1", "L2", "L3") and boost is not None:
        line_lbl = (
            "Line3中央ダートBoost単勝" if v35_line == "L3"
            else ("Line2案A+B合体3連複" if v35_line == "L2" else "Line1安定単勝")
        )
        odds_s = f"単勝{float(axis['odds']):.1f}倍・" if axis.get("odds") is not None else ""
        stamp_w = "筆頭軸" if eff_tier == "S" else ("有力軸" if eff_tier == "A" else "安定軸")
        return f"【{stamp_w}】{race_tag} ◎{axis['name']}（{line_lbl}・{odds_s}v36.4ブースト{boost:.3f}倍）"
    suffix = "（低配当注意）" if low_odds else ""
    if eff_tier == "S":
        return f"【筆頭軸】{race_tag} ◎{axis['name']}、指数差{gap_str}で抜けた評価{suffix}"
    if eff_tier == "A":
        return f"【有力軸】{race_tag} ◎{axis['name']}が軸有力（指数差{gap_str}）{suffix}"
    return f"【接戦注目】{race_tag} 混戦の中で◎{axis['name']}が一歩リード（指数差{gap_str}）{suffix}"


def _featured_chuo_note(races: List[Dict[str, Any]], picked_race_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """一面トップにならなかった中央の重賞・特別戦（最注目1鞍）を別枠注記として返す。"""
    chuo_feat = [
        r
        for r in races
        if r["feature_priority_v2"] == 2
        and r["top5"]
        and r["race_id"] != picked_race_id
    ]
    if not chuo_feat:
        return None
    # 信頼度降順→指数差降順→レース番号降順（メイン11R寄り）
    chuo_feat.sort(
        key=lambda r: (
            -_conf_or_zero(r),
            -_gap_or_neg_inf(r),
            -(r["race_no"] or 0),
            r["race_id"],
        )
    )
    top = chuo_feat[0]
    axis = top["top5"][0]
    gap = top["score_gap"]
    reason = (
        f"指数差{gap:.2f}（下限{V2_GAP_FLOOR:.1f}未満の接戦）のため一面看板は見送り、別枠で注目戦として掲載"
        if gap is not None and gap < V2_GAP_FLOOR
        else "上位格・他候補が一面トップとなったため中央の別枠注目戦として掲載"
    )
    return {
        "race_id": top["race_id"],
        "race_label": f"{top['course']}{top['race_no']}R {top['name']}",
        "axis_no": axis["horse_no"],
        "axis_name": axis["name"],
        "score_gap": gap,
        "race_confidence_score": top["race_confidence_score"],
        "note": reason,
    }


def _evaluate_tier_v35(race: Dict[str, Any]) -> Tuple[str, str, bool]:
    """v36.4 対象レース（L2/L3/L1購入対象のみ）の看板Tier判定。"""
    line = race.get("v35_line")
    boost = float(race.get("v35_axis_boost") or 0.0)
    if line == "L3":
        if boost >= 1.07 or (boost >= 1.05 and race.get("feature_priority_v2", 0) > 0):
            return ("S", "S", False)
        return ("A", "A", False)
    if line == "L2":
        if boost >= 1.035 or (boost >= 1.02 and race.get("feature_priority_v2", 0) > 0):
            return ("S", "S", False)
        return ("A", "A", False)
    if line == "L1":
        if boost >= 1.025:
            return ("A", "A", False)
        return ("B", "B", False)
    return ("C", "C", False)


def _v35_sort_key(item: Tuple[Dict[str, Any], str, str, bool]) -> Tuple[Any, ...]:
    """v36.4一面見出しの選りすぐり順位: L2/L3最優先 → 残差ブースト降順 → 重賞特別優先 → 指数差降順。"""
    race, _eff_tier, _base_tier, _demoted = item
    line_prio = 2 if race.get("v35_line") in ("L2", "L3") else (1 if race.get("v35_line") == "L1" else 0)
    boost = float(race.get("v35_axis_boost") or 0.0)
    return (
        -line_prio,
        -round(boost, 4),
        -race["feature_priority_v2"],
        -_gap_or_neg_inf(race),
        race["race_id"],
    )


def select_v2(races: List[Dict[str, Any]], data: Dict[str, Any], top_k: int) -> Dict[str, Any]:
    """一面見出し選定（v36.4対応：見送りレースは完全除外し選りすぐりの1鞍を選ぶ）。"""
    picked_at = datetime.now(JST).isoformat(timespec="seconds")
    race_date = data.get("race_date") or ""
    has_v35 = any(r.get("v35_line") is not None for r in races)

    eligible: List[Tuple[Dict[str, Any], str, str, bool]] = []
    strict_today = (data.get("strict_fixed") or {}).get("today") or {}
    strict_ids = [str(x) for x in (strict_today.get("race_ids") or [])]
    strict_rank = {rid: idx for idx, rid in enumerate(strict_ids)}
    strict_aligned = False

    if has_v35:
        for r in races:
            if len(r["top5"]) < 2:
                continue
            # 見送り・ゲート外レースは絶対に一面トップに選ばない
            if r.get("bet_eligible") is False or r.get("skip_flag"):
                continue
            if r.get("v35_line") not in ("L1", "L2", "L3"):
                continue
            eff_tier, base_tier, demoted = _evaluate_tier_v35(r)
            eligible.append((r, eff_tier, base_tier, demoted))
        # ネオ馬玄の「朝固定厳選6R」が確定しており購入可能レースが残っていれば、
        # 必ず厳選6Rの中からさらに選りすぐりの1鞍を一面見出しに据える。
        strict_eligible = [
            item for item in eligible if str(item[0]["race_id"]) in strict_rank
        ]
        if strict_eligible:
            strict_aligned = True
            # ネオ馬玄の朝固定厳選ランク（💎1位→🥇2位→🥈3位…）を最優先して
            # 新聞一面見出し馬とネオ馬玄💎1位のズレを防ぐ
            strict_eligible.sort(
                key=lambda item: (
                    strict_rank.get(str(item[0]["race_id"]), 999),
                    _v35_sort_key(item),
                )
            )
            eligible = strict_eligible
        else:
            eligible.sort(key=_v35_sort_key)
    else:
        for r in races:
            if len(r["top5"]) < 2 or r["score_gap"] is None:
                continue
            if r.get("bet_eligible") is False or r.get("skip_flag"):
                continue
            if r["score_gap"] < V2_GAP_FLOOR:
                continue
            eff_tier, base_tier, demoted = _evaluate_tier_v2(r)
            eligible.append((r, eff_tier, base_tier, demoted))
        eligible.sort(key=_v2_sort_key)

    if not eligible:
        by_gap = sorted(races, key=lambda r: -_gap_or_neg_inf(r))
        max_ref = _candidate_brief(by_gap[0], tier="C") if by_gap else None
        return {
            "schema_version": "headline_pick.v2",
            "rule": "v35_2line" if has_v35 else "v2",
            "race_date": race_date,
            "data_generated_at": data.get("generated_at"),
            "picked_at": picked_at,
            "pick_mode": "summary",
            "headline": {
                "tier": "C",
                "tier_label": TIER_META["C"]["label"],
                "stamp": TIER_META["C"]["stamp"],
                "base_tier": "C",
                "tier_demoted_for_pure_mismatch": False,
                "low_odds_caution": False,
                "grade_caution": False,
                "strict_fixed_aligned": False,
                "strict_fixed_rank": None,
                "cautions": [
                    "購入対象となるv35（Line1/Line2）該当レースが無いため、個別馬を一面看板に据えず当日総括見出しとする。"
                    if has_v35 else
                    f"全対象レースが指数差下限（{V2_GAP_FLOOR:.1f}）未満のため、個別馬を一面看板に据えず当日総括見出しとする。"
                ],
                "selection_reason": (
                    f"全{len(races)}鞍でv35購入対象なし（全見送り・Tier C 総括）"
                    if has_v35 else f"全{len(races)}鞍で指数差{V2_GAP_FLOOR:.1f}以上なし（Tier C 総括）"
                ),
                "suggested_title": (
                    f"【総括展望】{race_date} 全{len(races)}鞍はv35条件外のため見送り ― オッズ確定待ち"
                    if has_v35 else f"【総括展望】{race_date} 全{len(races)}鞍は混戦模様 ― 凍結モデル34.23の結論"
                ),
            },
            "race": None,
            "max_gap_reference": max_ref,
            "featured_chuo_note": _featured_chuo_note(races, None),
            "selection_summary": {
                "total_races": len(races),
                "eligible_races_gap_ge_3": 0,
                "candidates_top": [_candidate_brief(r, tier="C") for r in by_gap[:top_k]],
            },
        }

    hero, eff_tier, base_tier, demoted = eligible[0]
    hero_strict_rank = (
        strict_rank[str(hero["race_id"])] + 1
        if str(hero["race_id"]) in strict_rank else None
    )
    axis = hero["top5"][0]
    axis_odds = axis.get("odds")
    low_odds = axis_odds is not None and float(axis_odds) <= V2_LOW_ODDS_THRESHOLD
    grade_caution = hero["race_grade"] == "データ不足・様子見"
    pure_mismatch_caution = hero["pure_axis_match"] is False

    cautions: List[str] = []
    if low_odds and hero.get("v35_line") != "L1":
        cautions.append(
            f"単勝{float(axis_odds):.1f}倍（{V2_LOW_ODDS_THRESHOLD:.1f}倍以下の低配当帯）：◎が1着でも相手の拾い方次第で買い目収支は赤字になり得る"
        )
    if pure_mismatch_caution and not has_v35:
        cautions.append(
            "純粋能力（オッズフリー1位）と本紙◎が不一致：オッズ由来の上乗せ寄与が大きい可能性あり"
        )
    if pure_mismatch_caution and has_v35 and hero.get("v35_line") == "L2":
        cautions.append(
            "オッズ1位と馬玄純粋ML1位が不一致（L2帯では妙味・回収率が出やすいパターン）"
        )
    if grade_caution:
        cautions.append(
            "レース格付けが「データ不足・様子見」：指数差の大きさとは別にデータ網羅性に留意"
        )
    if axis_odds is None:
        cautions.append("事前オッズ未取得の状態で選定されたレース")
    if hero.get("drift_warning"):
        dp = hero.get("axis_drift_pct")
        dp_s = f"（朝比+{float(dp):.1f}%上昇）" if dp is not None else ""
        cautions.append(f"⚠ 嫌われ軸警告{dp_s}：朝オッズより売られておらず直前気配に要注意")

    reason_parts = [f"Tier {eff_tier}（{TIER_META[eff_tier]['label']}）"]
    if strict_aligned and hero_strict_rank is not None:
        reason_parts.append(f"厳選{hero_strict_rank}位筆頭")
    if has_v35 and hero.get("v35_line"):
        line_name = "Line2高配当3連複6点" if hero["v35_line"] == "L2" else "Line1安定単勝"
        reason_parts.append(f"v36 {line_name}")
        if hero.get("v35_axis_boost") is not None:
            reason_parts.append(f"残差ブースト{hero['v35_axis_boost']:.3f}倍")
    if hero.get("score_gap") is not None:
        reason_parts.append(f"指数差{hero['score_gap']:.2f}")
    if demoted:
        reason_parts.append(f"純粋軸不一致によりTier {base_tier}→{eff_tier}へ格下げ")
    if hero["feature_priority_v2"] == 2:
        reason_parts.append("中央重賞・特別")
    elif hero["feature_priority_v2"] == 1:
        reason_parts.append("地方重賞")

    return {
        "schema_version": "headline_pick.v2",
        "rule": "v35_2line" if has_v35 else "v2",
        "race_date": race_date,
        "data_generated_at": data.get("generated_at"),
        "picked_at": picked_at,
        "pick_mode": "race",
        "headline": {
            "tier": eff_tier,
            "tier_label": TIER_META[eff_tier]["label"],
            "stamp": TIER_META[eff_tier]["stamp"],
            "base_tier": base_tier,
            "tier_demoted_for_pure_mismatch": demoted,
            "low_odds_caution": low_odds,
            "grade_caution": grade_caution,
            "pure_mismatch_caution": pure_mismatch_caution,
            "strict_fixed_aligned": strict_aligned,
            "strict_fixed_rank": hero_strict_rank,
            "cautions": cautions,
            "selection_reason": " / ".join(reason_parts),
            "suggested_title": _build_v2_title(hero, eff_tier, low_odds),
        },
        "race": _race_payload(hero),
        "featured_chuo_note": _featured_chuo_note(races, hero["race_id"]),
        "selection_summary": {
            "total_races": len(races),
            "eligible_races_gap_ge_3": len(eligible),
            "candidates_top": [
                _candidate_brief(r, tier=et) for r, et, _bt, _dm in eligible[:top_k]
            ],
        },
    }


def _format_compare_line(label: str, pick: Dict[str, Any]) -> str:
    if pick["pick_mode"] != "race" or not pick.get("race"):
        return f"[{label}] {pick['headline']['stamp']} / 看板馬なし（{pick['headline']['selection_reason']}）"
    r = pick["race"]
    ax = r["axis"]
    odds_s = f"{ax['odds']}倍" if ax.get("odds") is not None else "オッズなし"
    return (
        f"[{label}] {r['course']}{r['race_no']}R {r['name']} ({r['kind']}) | "
        f"◎{ax['horse_no']} {ax['name']} (指数{ax['score']}, 差{r['score_gap']:.2f}, 単勝{odds_s}, 信頼度{r['race_confidence_score']}) | "
        f"格={pick['headline']['stamp']} | 理由={pick['headline']['selection_reason']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="馬玄新聞 一面見出し選定スクリプト（legacy / v2 切替対応）"
    )
    parser.add_argument(
        "--input",
        "-i",
        required=True,
        help="入力 data.json のパス",
    )
    parser.add_argument(
        "--rule",
        choices=["v2", "legacy"],
        default="v2",
        help="選定ルール（default: v2）",
    )
    parser.add_argument(
        "--output",
        "-o",
        default="headline_pick.json",
        help="出力 headline_pick.json のパス（'-' で標準出力、default: headline_pick.json）",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="候補上位の記録件数（default: 5）",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="legacy と v2 の選定比較サマリを標準出力へ表示する",
    )
    args = parser.parse_args()

    in_path = Path(args.input)
    if not in_path.is_file():
        print(f"ERROR: 入力ファイルが見つかりません: {in_path}", file=sys.stderr)
        return 1

    with in_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    races = [adapt_race(r) for r in (data.get("races") or [])]
    pick_v2 = select_v2(races, data, args.top_k)
    pick_legacy = select_legacy(races, data, args.top_k)
    selected = pick_v2 if args.rule == "v2" else pick_legacy

    serialized = json.dumps(selected, ensure_ascii=False, indent=2) + "\n"
    if args.output == "-":
        sys.stdout.write(serialized)
    else:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized, encoding="utf-8")

    if args.compare:
        cmp_stream = sys.stderr if args.output == "-" else sys.stdout
        print(f"=== 見出し選定比較 ({data.get('race_date', '')}) ===", file=cmp_stream)
        print(_format_compare_line("legacy", pick_legacy), file=cmp_stream)
        print(_format_compare_line("v2    ", pick_v2), file=cmp_stream)
        same = (
            (pick_legacy.get("race") or {}).get("race_id")
            == (pick_v2.get("race") or {}).get("race_id")
        )
        print(f"選定レース一致: {'一致' if same else '変更あり'}", file=cmp_stream)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
