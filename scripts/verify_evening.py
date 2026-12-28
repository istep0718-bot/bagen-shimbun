#!/usr/bin/env python3
"""馬玄新聞 夜刊検証スクリプト（朝固定 headline_pick.json × 夜 history.json 照合）.

朝に固定した headline_pick.json と夜の history.json を照合し、
選定のやり直しや配当の再計算は一切行わず、
「朝の看板がどうなったか」（着順・買い目収支・中止/未確定の扱い）を
verification.json および VERIFICATION.md 形式のサマリとして出力する。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

JST = timezone(timedelta(hours=9))

CANCEL_STATUS_KEYWORDS = (
    "中止",
    "取止",
    "取りやめ",
    "不成立",
    "取得できませんでした",
)


def _iter_history_records(history_data: Any) -> List[Dict[str, Any]]:
    if isinstance(history_data, dict):
        snaps = history_data.get("snapshots")
        if isinstance(snaps, dict):
            return [v for v in snaps.values() if isinstance(v, dict)]
        if isinstance(snaps, list):
            return [v for v in snaps if isinstance(v, dict)]
    if isinstance(history_data, list):
        return [v for v in history_data if isinstance(v, dict)]
    return []


def _find_race_record(
    history_data: Any,
    race_id: str,
    race_date: str,
    course: Optional[str],
    race_no: Optional[int],
) -> Optional[Dict[str, Any]]:
    """朝の race_id で厳密照合する（別レースへのフォールバックは一切禁止）。"""
    if isinstance(history_data, dict) and isinstance(history_data.get("snapshots"), dict):
        snaps = history_data["snapshots"]
        if race_id and race_id in snaps and isinstance(snaps[race_id], dict):
            return snaps[race_id]

    for rec in _iter_history_records(history_data):
        if race_id and str(rec.get("race_id") or rec.get("id") or "") == race_id:
            return rec

    # race_id キー形式が異なる場合の同一レース照合（同日・同場・同Rのみ）
    if race_date and course and race_no is not None:
        for rec in _iter_history_records(history_data):
            if (
                rec.get("date") == race_date
                and rec.get("course") == course
                and rec.get("race_no") == race_no
            ):
                return rec
    return None


def _build_horse_name_map(record: Dict[str, Any]) -> Dict[int, str]:
    names: Dict[int, str] = {}
    fp = record.get("frozen_prediction") or {}
    if isinstance(fp, dict):
        for key in ("all_horses", "top5"):
            for h in fp.get(key) or []:
                if isinstance(h, dict) and h.get("horse_no") is not None:
                    no = int(h["horse_no"])
                    nm = h.get("name") or h.get("horse") or ""
                    if nm and no not in names:
                        names[no] = nm
    return names


def _classify_status(record: Optional[Dict[str, Any]]) -> str:
    if record is None:
        return "not_found"
    finishes = record.get("result_finishes") or []
    is_finished = bool(record.get("is_finished"))
    settled = bool(record.get("settlement_complete"))
    status_text = str(record.get("settlement_status") or "")

    if settled and finishes:
        return "settled"
    if any(kw in status_text for kw in CANCEL_STATUS_KEYWORDS) and not finishes:
        return "cancelled_or_unfetched"
    if is_finished and not settled and not finishes:
        return "cancelled_or_unfetched"
    return "pending"


def _evaluate_two_axes(
    axis_finish_rank: Optional[int],
    cost: Optional[int],
    ret: Optional[int],
    profit: Optional[int],
) -> Tuple[str, str, str]:
    """(axis_eval, ticket_eval, overall_verdict) を返す。"""
    if axis_finish_rank == 1:
        axis_eval = "1着"
    elif axis_finish_rank in (2, 3):
        axis_eval = f"{axis_finish_rank}着（馬券圏内）"
    elif axis_finish_rank is not None and axis_finish_rank >= 4:
        axis_eval = f"{axis_finish_rank}着（圏外）"
    else:
        axis_eval = "着順不明（着順表に記載なし）"

    if ret is None or profit is None or cost is None:
        ticket_eval = "未確定"
    elif profit > 0:
        ticket_eval = "黒字"
    elif profit == 0:
        ticket_eval = "収支均衡"
    elif ret > 0:
        ticket_eval = "赤字（一部的中）"
    else:
        ticket_eval = "全不的中"

    if ticket_eval == "未確定":
        verdict = f"{axis_eval}・収支未確定"
    elif axis_finish_rank == 1:
        if ticket_eval in ("黒字", "収支均衡"):
            verdict = f"完全的中（軸1着・買い目{ticket_eval}）"
        elif ticket_eval == "赤字（一部的中）":
            verdict = "軸的中・収支赤字（取りこぼし）"
        else:
            verdict = "軸的中・買い目不的中"
    elif axis_finish_rank in (2, 3):
        if ticket_eval in ("黒字", "収支均衡"):
            verdict = f"圏内・収支{ticket_eval}（相手拾い成功）"
        elif ticket_eval == "赤字（一部的中）":
            verdict = "圏内・収支赤字"
        else:
            verdict = "圏内・買い目全不的中"
    elif axis_finish_rank is not None and axis_finish_rank >= 4:
        if ticket_eval in ("黒字", "収支均衡"):
            verdict = f"軸圏外・買い目{ticket_eval}"
        elif ticket_eval == "赤字（一部的中）":
            verdict = "軸圏外・一部的中赤字"
        else:
            verdict = "完敗（軸圏外・全不的中）"
    else:
        verdict = f"着順不明・{ticket_eval}"

    return axis_eval, ticket_eval, verdict


def _fmt_yen_signed(val: Optional[int]) -> str:
    if val is None:
        return "—"
    if val > 0:
        return f"+{val:,}円"
    if val < 0:
        return f"−{abs(val):,}円"
    return "0円"


def _build_evening_headline(
    status: str,
    race_label: str,
    axis_name: str,
    axis_finish_rank: Optional[int],
    profit: Optional[int],
    roi_pct: Optional[float],
    verdict: Optional[str],
    settlement_status: Optional[str],
) -> str:
    if status == "settled":
        prof_s = _fmt_yen_signed(profit)
        roi_s = f"回収率{roi_pct:.1f}%" if roi_pct is not None else "回収率—"
        if axis_finish_rank == 1:
            if profit is not None and profit >= 0:
                return f"◎{axis_name}、1着で買い目も{prof_s}（{roi_s}） ― {race_label}"
            return f"◎{axis_name}、1着も買い目は{prof_s}（{roi_s}） ― {race_label}、取りこぼし"
        if axis_finish_rank in (2, 3):
            if profit is not None and profit >= 0:
                return f"◎{axis_name}、{axis_finish_rank}着で買い目{prof_s}（{roi_s}） ― {race_label}"
            return f"◎{axis_name}、{axis_finish_rank}着も買い目は{prof_s}（{roi_s}） ― {race_label}"
        if axis_finish_rank is not None:
            if verdict and "完敗" in verdict:
                return f"◎{axis_name}、{axis_finish_rank}着に沈み全不的中（{prof_s}） ― {race_label}、完敗"
            return f"◎{axis_name}、{axis_finish_rank}着（買い目{prof_s}／{roi_s}） ― {race_label}"
        return f"◎{axis_name}、着順表記載なし（買い目{prof_s}） ― {race_label}"
    if status == "cancelled_or_unfetched":
        detail = f"（{settlement_status}）" if settlement_status else ""
        return f"朝の看板 {race_label}（◎{axis_name}）は開催中止・結果未取得のため検証対象外{detail}"
    if status == "pending":
        return f"朝の看板 {race_label}（◎{axis_name}）は夜刊時点で未確定 ― 確定後に答え合わせ"
    if status == "not_found":
        return f"朝の看板 {race_label}（◎{axis_name}）は履歴データ未登録のため照合不能"
    return f"朝刊は個別看板なし（総括展望） ― 当日確定成績の検証"


def _compute_day_summary(history_data: Any, race_date: str) -> Dict[str, Any]:
    """当日全体の確定成績サマリ（参考枠・看板評価とは明確に分離）。"""
    day_recs = [r for r in _iter_history_records(history_data) if r.get("date") == race_date]
    settled = [r for r in day_recs if r.get("settlement_complete") and r.get("result_finishes") and r.get("bet_eligible") is not False]  # 公式集計スコープ
    unsettled = [r for r in day_recs if r not in settled]

    total_cost = sum(int(r.get("cost") or 0) for r in settled)
    total_return = sum(int(r.get("all_bet_return") or 0) for r in settled)
    total_profit = total_return - total_cost if settled else None
    roi_pct = round(total_return / total_cost * 100.0, 1) if total_cost > 0 else None
    win_hits = sum(1 for r in settled if r.get("win_hit"))

    axis_top3 = 0
    for r in settled:
        fin = r.get("result_finishes") or []
        fp = r.get("frozen_prediction") or {}
        t5 = fp.get("top5") if isinstance(fp, dict) else None
        if t5 and len(t5) > 0:
            ax_no = t5[0].get("horse_no")
            if ax_no in fin[:3]:
                axis_top3 += 1

    top3_rate = round(axis_top3 / len(settled) * 100.0, 1) if settled else None

    return {
        "race_date": race_date,
        "total_races_in_history": len(day_recs),
        "settled_races": len(settled),
        "unsettled_or_cancelled_races": len([r for r in day_recs if not r.get("settlement_complete")]),
        "excluded_skip_or_gate_races": len([r for r in day_recs if r.get("bet_eligible") is False]),
        "total_cost_yen": total_cost if settled else None,
        "total_return_yen": total_return if settled else None,
        "total_profit_yen": total_profit,
        "roi_pct": roi_pct,
        "axis_win_hits": win_hits if settled else None,
        "axis_top3_hits": axis_top3 if settled else None,
        "axis_top3_rate_pct": top3_rate,
    }


def verify(pick: Dict[str, Any], history_data: Any) -> Dict[str, Any]:
    verified_at = datetime.now(JST).isoformat(timespec="seconds")
    race_date = pick.get("race_date") or ""
    pick_mode = pick.get("pick_mode") or "race"
    day_summary = _compute_day_summary(history_data, race_date)
    history_updated_at = (
        history_data.get("updated_at") if isinstance(history_data, dict) else None
    )

    if pick_mode == "summary" or not pick.get("race"):
        headline_text = _build_evening_headline(
            "no_headline_race", "", "", None, None, None, None, None
        )
        return {
            "schema_version": "verification.v2",
            "verified_at": verified_at,
            "race_date": race_date,
            "history_updated_at": history_updated_at,
            "rule": pick.get("rule"),
            "verification_status": "no_headline_race",
            "include_in_headline_stats": False,
            "recalculation_performed": False,
            "morning_pick": pick,
            "result": None,
            "evaluation": None,
            "evening_headline_suggestion": headline_text,
            "day_summary_reference": day_summary,
        }

    picked_race = pick["race"]
    race_id = str(picked_race.get("race_id") or "")
    course = picked_race.get("course")
    race_no = picked_race.get("race_no")
    race_name = picked_race.get("name") or ""
    race_label = f"{course}{race_no}R {race_name}".strip()
    axis = picked_race.get("axis") or {}
    axis_no = axis.get("horse_no")
    axis_name = axis.get("name") or ""

    rec = _find_race_record(history_data, race_id, race_date, course, race_no)
    status = _classify_status(rec)

    if status != "settled" or rec is None:
        settlement_status = rec.get("settlement_status") if rec else None
        evening_hl = _build_evening_headline(
            status, race_label, axis_name, None, None, None, None, settlement_status
        )
        reason_map = {
            "cancelled_or_unfetched": "開催中止または結果ページ未取得のため実施なし・検証対象外（別レースへの差し替え禁止）",
            "pending": "夜刊照合時点で未確定（発走前または払戻未確認）のため答え合わせ持ち越し",
            "not_found": "history.json に朝刊固定 race_id の記録が存在しないため照合不能",
        }
        return {
            "schema_version": "verification.v2",
            "verified_at": verified_at,
            "race_date": race_date,
            "history_updated_at": history_updated_at,
            "rule": pick.get("rule"),
            "verification_status": status,
            "include_in_headline_stats": False,
            "recalculation_performed": False,
            "morning_pick": {
                "race_id": race_id,
                "race_label": race_label,
                "kind": picked_race.get("kind"),
                "axis_no": axis_no,
                "axis_name": axis_name,
                "axis_score": axis.get("score"),
                "axis_odds": axis.get("odds"),
                "score_gap": picked_race.get("score_gap"),
                "race_confidence_score": picked_race.get("race_confidence_score"),
                "tier": (pick.get("headline") or {}).get("tier"),
                "stamp": (pick.get("headline") or {}).get("stamp"),
                "suggested_title": (pick.get("headline") or {}).get("suggested_title"),
                "cautions": (pick.get("headline") or {}).get("cautions") or [],
            },
            "result": (
                {
                    "is_finished": rec.get("is_finished"),
                    "settlement_complete": rec.get("settlement_complete"),
                    "payout_confirmed": rec.get("payout_confirmed"),
                    "settlement_status": settlement_status,
                    "result_finishes": rec.get("result_finishes") or [],
                    "note": reason_map.get(status, ""),
                }
                if rec
                else {"note": reason_map["not_found"]}
            ),
            "evaluation": {
                "axis_eval": "対象外" if status == "cancelled_or_unfetched" else "未確定",
                "ticket_eval": "対象外" if status == "cancelled_or_unfetched" else "未確定",
                "overall_verdict": reason_map.get(status, status),
            },
            "evening_headline_suggestion": evening_hl,
            "day_summary_reference": day_summary,
        }

    # settled: read settled values as-is from history.json (NO recalculation)
    finishes = list(rec.get("result_finishes") or [])
    name_map = _build_horse_name_map(rec)
    axis_finish_rank: Optional[int] = None
    if axis_no is not None and axis_no in finishes:
        axis_finish_rank = finishes.index(axis_no) + 1

    top3 = [
        {
            "rank": idx + 1,
            "horse_no": no,
            "name": name_map.get(int(no), ""),
        }
        for idx, no in enumerate(finishes[:3])
    ]

    cost = rec.get("cost")
    ret = rec.get("all_bet_return")
    profit = rec.get("race_profit")
    if profit is None and cost is not None and ret is not None:
        profit = int(ret) - int(cost)
    roi_pct = round(ret / cost * 100.0, 1) if (cost and cost > 0 and ret is not None) else None

    settled_lines = list(rec.get("settled_lines") or [])
    hit_lines = [
        {
            "label": ln.get("label"),
            "type": ln.get("type"),
            "stake_yen": ln.get("stake_yen"),
            "return_yen": ln.get("return_yen"),
            "payout_per_100": ln.get("payout_per_100"),
        }
        for ln in settled_lines
        if ln.get("hit")
    ]

    morning_lines = (picked_race.get("tickets") or {}).get("lines") or []
    settled_labels = [ln.get("label") for ln in settled_lines if ln.get("label")]
    if morning_lines and settled_labels:
        ticket_consistency = (
            "matched" if list(morning_lines) == settled_labels else "differs_from_morning_pick"
        )
    else:
        ticket_consistency = "unavailable"

    axis_eval, ticket_eval, overall_verdict = _evaluate_two_axes(
        axis_finish_rank, cost, ret, profit
    )
    evening_hl = _build_evening_headline(
        "settled",
        race_label,
        axis_name,
        axis_finish_rank,
        profit,
        roi_pct,
        overall_verdict,
        rec.get("settlement_status"),
    )

    return {
        "schema_version": "verification.v2",
        "verified_at": verified_at,
        "race_date": race_date,
        "history_updated_at": history_updated_at,
        "rule": pick.get("rule"),
        "verification_status": "settled",
        "include_in_headline_stats": True,
        "recalculation_performed": False,
        "morning_pick": {
            "race_id": race_id,
            "race_label": race_label,
            "kind": picked_race.get("kind"),
            "axis_no": axis_no,
            "axis_name": axis_name,
            "axis_score": axis.get("score"),
            "axis_odds": axis.get("odds"),
            "score_gap": picked_race.get("score_gap"),
            "race_confidence_score": picked_race.get("race_confidence_score"),
            "tier": (pick.get("headline") or {}).get("tier"),
            "stamp": (pick.get("headline") or {}).get("stamp"),
            "suggested_title": (pick.get("headline") or {}).get("suggested_title"),
            "cautions": (pick.get("headline") or {}).get("cautions") or [],
            "tickets_lines": morning_lines,
        },
        "result": {
            "settlement_status": rec.get("settlement_status"),
            "axis_finish_rank": axis_finish_rank,
            "top3": top3,
            "cost_yen": cost,
            "all_bet_return_yen": ret,
            "race_profit_yen": profit,
            "roi_pct": roi_pct,
            "win_hit": rec.get("win_hit"),
            "win_return_yen": rec.get("win_return"),
            "settled_line_count": len(settled_lines),
            "hit_line_count": len(hit_lines),
            "hit_lines": hit_lines,
            "ticket_consistency": ticket_consistency,
        },
        "evaluation": {
            "axis_eval": axis_eval,
            "ticket_eval": ticket_eval,
            "overall_verdict": overall_verdict,
        },
        "evening_headline_suggestion": evening_hl,
        "day_summary_reference": day_summary,
    }


def render_markdown(v: Dict[str, Any]) -> str:
    """VERIFICATION.md 形式の人間向け検証サマリを生成する。"""
    lines: List[str] = []
    lines.append(f"# 夜刊検証レポート（{v['race_date']}）")
    lines.append("")
    lines.append(f"- 検証ルール：`{v.get('rule')}`（再選定・再計算なし／朝固定 `headline_pick.json` と `history.json` の厳密照合）")
    lines.append(f"- 検証ステータス：`{v['verification_status']}`（看板成績の集計対象：{'算入' if v['include_in_headline_stats'] else '除外'}）")
    if v.get("history_updated_at"):
        lines.append(f"- 参照 `history.json` 更新時刻：`{v['history_updated_at']}`")
    lines.append("")
    lines.append("## 夜刊見出し案")
    lines.append("")
    lines.append(f"> **{v['evening_headline_suggestion']}**")
    lines.append("")

    if v["verification_status"] == "no_headline_race":
        lines.append("朝刊は混戦（全レース指数差下限未満）のため個別看板レースなし。当日全体の確定成績のみ下に参考掲載する。")
        lines.append("")
    else:
        mp = v["morning_pick"]
        lines.append("## 朝の固定看板（headline_pick.json）")
        lines.append("")
        lines.append("| 項目 | 内容 |")
        lines.append("|---|---|")
        lines.append(f"| レース | {mp['race_label']}（{mp.get('kind', '')} / ID: `{mp['race_id']}`） |")
        odds_s = f"{mp['axis_odds']}倍" if mp.get("axis_odds") is not None else "—"
        lines.append(f"| ◎ 本命 | {mp['axis_no']}番 {mp['axis_name']}（指数 {mp.get('axis_score', '—')}／事前単勝 {odds_s}） |")
        gap_s = f"{mp['score_gap']:.2f}" if mp.get("score_gap") is not None else "—"
        lines.append(f"| 2位との指数差 / 信頼度 | {gap_s} / {mp.get('race_confidence_score', '—')} |")
        lines.append(f"| 看板の格（スタンプ） | Tier {mp.get('tier') or '—'}（{mp.get('stamp') or '—'}） |")
        if mp.get("cautions"):
            lines.append(f"| 朝の注意フラグ | {'；'.join(mp['cautions'])} |")
        lines.append("")

        lines.append("## 夜の答え合わせ（history.json 確定結果）")
        lines.append("")
        if v["verification_status"] == "settled":
            res = v["result"]
            ev = v["evaluation"]
            top3_s = " ／ ".join(
                f"{x['rank']}着 {x['horse_no']}番 {x['name']}".strip()
                for x in res["top3"]
            )
            roi_s = f"{res['roi_pct']:.1f}%" if res["roi_pct"] is not None else "—"
            lines.append("| 評価軸 | 結果 |")
            lines.append("|---|---|")
            lines.append(f"| ◎ 着順 | **{ev['axis_eval']}** |")
            lines.append(
                f"| 買い目収支 | 投資 {res['cost_yen']:,}円 → 回収 {res['all_bet_return_yen']:,}円（**{_fmt_yen_signed(res['race_profit_yen'])}**／回収率 **{roi_s}**） |"
            )
            lines.append(f"| 2軸総合判定 | **{ev['overall_verdict']}** |")
            lines.append(f"| 上位3頭 | {top3_s} |")
            if res["hit_lines"]:
                hit_s = "、".join(
                    f"{h['label']}→{h['return_yen']:,}円" for h in res["hit_lines"]
                )
            else:
                hit_s = "的中なし"
            lines.append(f"| 的中買い目 | {hit_s}（{res['hit_line_count']}/{res['settled_line_count']}点） |")
            if res["ticket_consistency"] == "differs_from_morning_pick":
                lines.append(
                    "| 買い目整合性 | **注意**：朝固定の買い目と夜の精算 `settled_lines` に差分あり（日中再生成の影響。数値は `history.json` 精算値をそのまま転記） |"
                )
            lines.append("")
        else:
            res = v.get("result") or {}
            ev = v.get("evaluation") or {}
            lines.append(f"- 判定：**{ev.get('overall_verdict', '')}**")
            if res.get("settlement_status"):
                lines.append(f"- `history.json` ステータス：`{res['settlement_status']}`")
            lines.append("- 処理方針：朝の看板レースを別レースへ差し替えず、不成立・未確定としてそのまま記録（看板的中率・回収率の分母からは除外）。")
            lines.append("")

    ds = v.get("day_summary_reference") or {}
    lines.append("## 当日全体の確定成績（参考・看板評価とは別枠）")
    lines.append("")
    if ds.get("settled_races"):
        lines.append(
            f"- 確定鞍数：{ds['settled_races']} / {ds['total_races_in_history']}鞍"
            f"（未確定・中止等：{ds['unsettled_or_cancelled_races']}鞍）"
        )
        lines.append(
            f"- 投資 {ds['total_cost_yen']:,}円 → 回収 {ds['total_return_yen']:,}円"
            f"（収支 {_fmt_yen_signed(ds['total_profit_yen'])}／回収率 {ds['roi_pct']:.1f}%）"
        )
        lines.append(
            f"- 本番軸の単勝的中：{ds['axis_win_hits']}鞍 ／ 3着内：{ds['axis_top3_hits']}鞍（{ds['axis_top3_rate_pct']:.1f}%）"
        )
    else:
        lines.append("- 該当日の確定済みレースはありません。")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="馬玄新聞 夜刊検証スクリプト（朝固定 headline_pick.json × history.json 照合）"
    )
    parser.add_argument(
        "--pick",
        "-p",
        required=True,
        help="朝に固定した headline_pick.json のパス",
    )
    parser.add_argument(
        "--history",
        "-H",
        required=True,
        help="夜の確定成績 history.json のパス",
    )
    parser.add_argument(
        "--output-json",
        default="verification.json",
        help="検証結果JSONの出力先（'-' で標準出力、default: verification.json）",
    )
    parser.add_argument(
        "--output-md",
        default="VERIFICATION.md",
        help="検証サマリMarkdownの出力先（'' で出力スキップ、default: VERIFICATION.md）",
    )
    args = parser.parse_args()

    pick_path = Path(args.pick)
    hist_path = Path(args.history)
    if not pick_path.is_file():
        print(f"ERROR: headline_pick.json が見つかりません: {pick_path}", file=sys.stderr)
        return 1
    if not hist_path.is_file():
        print(f"ERROR: history.json が見つかりません: {hist_path}", file=sys.stderr)
        return 1

    with pick_path.open("r", encoding="utf-8") as f:
        pick = json.load(f)
    with hist_path.open("r", encoding="utf-8") as f:
        history_data = json.load(f)

    result = verify(pick, history_data)
    md_text = render_markdown(result)

    json_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output_json == "-":
        sys.stdout.write(json_text)
    else:
        out_j = Path(args.output_json)
        out_j.parent.mkdir(parents=True, exist_ok=True)
        out_j.write_text(json_text, encoding="utf-8")

    if args.output_md:
        out_m = Path(args.output_md)
        out_m.parent.mkdir(parents=True, exist_ok=True)
        out_m.write_text(md_text, encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
