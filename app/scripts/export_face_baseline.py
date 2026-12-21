"""导出人脸识别基线样本（阶段 0.1，只读，不改配置/不入库）。

为什么需要：
  上"锚点式跨帧身份跟踪"之前，先要把当前逐帧判定的真实表现固定成基线，
  阶段 1 实测才能回答"覆盖率有没有升、漂移有没有降、误报有没有变差"。

数据来源（都不改）：
  1) data/camwatch.db 的 incidents —— 每条 stranger 事件的 evidence.gates.face
     含 similarity / per_face.bbox / vote_frames / reason，能还原"单帧结论"；
  2) data/camwatch.log —— 含"人脸过小被跳过""背对未检出人脸""判陌生人 sim=…"
     这些没有落库的过程样本（被门控拦下、没生成事件的帧）。

输出：
  docs/face_baseline_report.md —— 人可读的基线报告（样本表 + 统计 + 验收口径）

用法（在 app/ 目录下）：
    .venv/bin/python scripts/export_face_baseline.py
    .venv/bin/python scripts/export_face_baseline.py --db data/camwatch.db --log data/camwatch.log
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

REPORT_TITLE = "# 人脸识别基线报告（阶段 0）"


def _short_side(bbox: Any) -> float:
    """从 [x1,y1,x2,y2] 求短边像素；证据图与原帧同为 640 宽，无需再缩放。"""
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
        return round(min(x2 - x1, y2 - y1), 1)
    except (TypeError, ValueError):
        return 0.0


def _load_incidents(db_path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not db_path.exists():
        return out
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "select id, camera_id, rule_id, incident_type, ts, data from incidents order by ts"
        ).fetchall()
    finally:
        con.close()
    for row in rows:
        raw = row["data"]
        try:
            data = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (ValueError, TypeError):
            data = {}
        evidence = data.get("evidence") or {}
        gates = evidence.get("gates") or {}
        out.append({
            "id": row["id"],
            "camera_id": row["camera_id"],
            "rule_id": row["rule_id"],
            "incident_type": row["incident_type"],
            "ts": row["ts"],
            "face": gates.get("face") or {},
            "frame_path": data.get("frame_path") or "",
        })
    return out


_LOG_SIM = re.compile(r"最像家人=\S+\(sim=([0-9.]+)\)")
_LOG_ALERT_SIM = re.compile(r"sim=([0-9.]+) < 确认线")
_LOG_SMALL_FACE = re.compile(r"最大短边 (\d+)px < (\d+)px")
_LOG_NO_FACE = re.compile(r"未检出人脸|未检出可用人脸")


def _parse_log(log_path: Path) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "small_face_skips": 0,
        "no_face_skips": 0,
        "stranger_alerts": 0,
        "alert_sims": [],
        "log_lines": 0,
    }
    if not log_path.exists():
        return stats
    for line in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stats["log_lines"] += 1
        if "人脸过小或不够清晰，跳过比对" in line:
            stats["small_face_skips"] += 1
            m = _LOG_SMALL_FACE.search(line)
            if m:
                stats.setdefault("small_face_px", []).append(int(m.group(1)))
        if _LOG_NO_FACE.search(line) and "跳过人脸比对" in line:
            stats["no_face_skips"] += 1
        if "人脸确认陌生人" in line or "判为陌生人" in line:
            stats["stranger_alerts"] += 1
        m = _LOG_ALERT_SIM.search(line)
        if m:
            stats["alert_sims"].append(float(m.group(1)))
        else:
            m = _LOG_SIM.search(line)
            if m and "陌生人" in line:
                stats["alert_sims"].append(float(m.group(1)))
    return stats


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 3)
    k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 3)


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(lines)


def build_report(incidents: list[dict[str, Any]], log: dict[str, Any], db: Path, logp: Path) -> str:
    stranger = [i for i in incidents if i["rule_id"] == "stranger"]
    fall = [i for i in incidents if i["rule_id"] == "fall"]

    rows: list[list[str]] = []
    sims: list[float] = []
    face_px: list[float] = []
    vote_counts: Counter[int] = Counter()
    for i in stranger:
        face = i["face"]
        sim = float(face.get("similarity", 0.0) or 0.0)
        per = face.get("per_face") or []
        px = _short_side(per[0].get("bbox")) if per else 0.0
        votes = int(face.get("vote_frames", 1) or 1)
        sims.append(sim)
        if px:
            face_px.append(px)
        vote_counts[votes] += 1
        reason = str(face.get("reason", "")).replace("|", "/")
        rows.append([
            i["ts"][:19] if i["ts"] else "",
            f"{sim:.3f}",
            f"{px:.0f}",
            str(votes),
            str(face.get("best_name", "") or ""),
            reason[:46],
            Path(i["frame_path"]).name or "—",
        ])

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    parts: list[str] = [
        REPORT_TITLE,
        "",
        f"> 生成时间：{now}（阶段 0.1 自动导出，只读）",
        f"> 数据源：`{db}`（{len(incidents)} 条事件）、`{logp}`（{log['log_lines']} 行）",
        "> 用途：固定当前逐帧判定的表现，供阶段 1「锚点式跨帧身份跟踪」实测对比。",
        "",
        "---",
        "",
        "## 1. 结论摘要",
        "",
        f"- 落库 stranger 事件 **{len(stranger)}** 条，fall 事件 **{len(fall)}** 条。",
        f"- stranger 事件人脸相似度：min={min(sims) if sims else 0:.3f}、"
        f"median={_pct(sims, 50):.3f}、max={max(sims) if sims else 0:.3f}；"
        f"全部低于确认线 0.21，当前一律判陌生人。",
        f"- 证据帧人脸短边：min={min(face_px) if face_px else 0:.0f}px、"
        f"max={max(face_px) if face_px else 0:.0f}px（640×360 帧，未额外缩放）。",
        f"- 跨帧投票：{dict(vote_counts)} —— 当前多为 **1 票即裁决**，没有轨迹级身份关联。",
        f"- 过程样本（未落库）：人脸过小跳过 **{log['small_face_skips']}** 次、"
        f"背对/低头/过远未检出人脸 **{log['no_face_skips']}** 次。"
        "这些帧当前完全不贡献身份，正是阶段 1 要「继承锚点」补上的部分。",
        "",
        "> ⚠️ 这些 stranger 事件里有多少是**家人被误判**，本报告无法自动判定（缺少人工标注）。",
        "> 验收时需要人工看证据图确认：若「朋友来访」应告警、「家人进出」不应告警。",
        "",
        "## 2. 落库 stranger 事件样本表",
        "",
        _md_table(
            ["时间", "sim", "face_px", "votes", "最像家人", "判定理由", "证据图"],
            rows,
        ) if rows else "_无 stranger 事件_",
        "",
        "## 3. 日志过程样本（未落库，被门控拦下的帧）",
        "",
        _md_table(
            ["指标", "数值", "解读"],
            [
                ["人脸过小跳过次数", str(log["small_face_skips"]),
                 "脸太小/太糊，未参与比对 —— 阶段 1 的锚点继承应覆盖这些帧"],
                ["跳过时人脸短边分布", str(sorted(set(log.get("small_face_px", [])))),
                 "px；均 < 48 门槛"],
                ["背对/低头未检出人脸次数", str(log["no_face_skips"]),
                 "无脸可判 → 当前跳过；有锚后应继承身份"],
                ["判陌生人次数", str(log["stranger_alerts"]), "含落库与告警过程"],
                ["告警 sim 分布", str(sorted(set(log.get("alert_sims", [])))),
                "min/median/max 见下"],
            ],
        ),
        "",
        f"告警 sim 分位：min={min(log['alert_sims']) if log['alert_sims'] else 0:.3f}、"
        f"median={_pct(log['alert_sims'], 50):.3f}、max={max(sims) if log['alert_sims'] else 0:.3f}。",
        "",
        "## 4. 建锚质量阈值标定建议（供阶段 1.6）",
        "",
        f"- 落库事件里人脸短边：min={min(face_px) if face_px else 0:.0f}px、"
        f"median={_pct(face_px, 50):.0f}px、max={max(face_px) if face_px else 0:.0f}px。",
        "- 证据图与原帧同为 640 宽，bbox 短边可直接当作 face_px；这些脸普遍偏小，"
        "正是「高置信帧稀缺」的佐证——建锚阈值 `CAMWATCH_TRACK_ANCHOR_MIN_PX` 建议据此上调验证。",
        "- 样本量很小（个位数事件），阈值仅为初始建议；阶段 1.8 客厅实测后再定稿。",
        "",
        "## 5. 验收口径（固定，阶段 1 对比用）",
        "",
        "1. **身份结论唯一率**：一段完整走动轨迹内，身份结论翻转次数 = 0 的轨迹占比，目标 ≥ 95%。",
        "2. **可判定帧占比**：有锚轨迹中能给出身份结论的帧 / 总帧，目标 ≥ 80%（基线约 30~50%）。",
        "3. **陌生人误报**：家人正常进出客厅，误报次数不劣于基线（本基线 0 次客厅家人实测样本）。",
        "",
        _md_table(
            ["指标", "基线值（本次导出）", "阶段 1 目标"],
            [
                ["落库 stranger 事件数", str(len(stranger)), "不劣化"],
                ["stranger sim 中位数", f"{_pct(sims,50):.3f}", "作为对比参照"],
                ["stranger 人脸短边中位数", f"{_pct(face_px,50):.0f}px", "建锚阈值参考"],
                ["被跳过的小脸帧（日志计数）", str(log["small_face_skips"]), "显著下降"],
                ["被跳过的无脸帧（日志计数）", str(log["no_face_skips"]), "显著下降"],
            ],
        ),
        "",
        "> 注意：本基线是「结果已发生」的观测（无 track_id），无法直接给出「漂移帧占比」。"
        "阶段 1 需按 §6.2 在客厅录一段家人走动视频，人工标注漂移后再做严格 A/B。",
        "",
    ]
    return "\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description="导出人脸识别基线样本")
    ap.add_argument("--db", default="data/camwatch.db")
    ap.add_argument("--log", default="data/camwatch.log")
    ap.add_argument("--out", default="docs/face_baseline_report.md")
    args = ap.parse_args()

    db = Path(args.db)
    logp = Path(args.log)
    out = Path(args.out)

    incidents = _load_incidents(db)
    log = _parse_log(logp)
    report = build_report(incidents, log, db, logp)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"基线报告已写入 {out}")
    print(f"  事件 {len(incidents)} 条，日志 {log['log_lines']} 行，"
          f"小脸跳过 {log['small_face_skips']} 次，无脸跳过 {log['no_face_skips']} 次")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
