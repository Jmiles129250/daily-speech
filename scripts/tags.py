#!/usr/bin/env python3
"""
tags.py — structured fingerprints used for de-duplication.

Every speech carries a small fingerprint in its YAML frontmatter:

    bucket:  秦汉                       # which era pool it came from
    people:  刘邦, 张良                 # real protagonists (1-3)
    event:   鸿门宴上刘邦脱身           # the concrete event, <= 40 chars
    era:     前206年 / 1940s / 明       # when it happened
    source:  《史记·项羽本纪》           # book + chapter, or 公开史实
    topics:  决策担当, 危机应对          # 1-3, MUST come from TOPICS

Why a controlled topic vocabulary: free-text tags cannot be compared. If the
model writes 坚持 today and 长期主义 tomorrow, a naive tag diff calls that
"different" while the reader hears the same speech twice.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

# --- Controlled vocabulary --------------------------------------------------
TOPICS = [
    "求真务实", "长期主义", "用人识人", "决策担当", "改革变法", "危机应对",
    "教育传承", "技术创新", "家国情怀", "自我选择", "诚实守信", "制度流程",
    "逆境韧性", "合作竞争", "利益底线", "沟通说服", "权力责任", "学习成长",
]
TOPIC_SET = set(TOPICS)

# Keyword hints, used ONLY when back-filling fingerprints for old speeches
# (no LLM call). The model supplies real tags going forward.
TOPIC_KEYWORDS = {
    "求真务实": ["真话", "真相", "求真", "诚实", "造假", "数据", "实录", "考据", "较真"],
    "长期主义": ["长期", "坚持", "十年", "二十年", "一辈子", "韧性", "熬", "久久", "耐心"],
    "用人识人": ["用人", "识人", "人才", "任命", "提拔", "任用", "考核", "伯乐", "托付"],
    "决策担当": ["担当", "责任", "负责", "决策", "决断", "拍板", "承担", "引咎", "扛"],
    "改革变法": ["变法", "改革", "新政", "改制", "开放", "革新", "推行"],
    "危机应对": ["危机", "危局", "生死", "存亡", "应急", "抢险", "救火", "险情"],
    "教育传承": ["读书", "教育", "学生", "老师", "大学", "学府", "讲学", "书院", "授業"],
    "技术创新": ["技术", "创新", "发明", "专利", "实验", "工程", "芯片", "科学", "研发"],
    "家国情怀": ["国家", "民族", "家国", "抗战", "救国", "山河", "苍生", "百姓"],
    "自我选择": ["选择", "人生", "内心", "孤独", "尊严", "信仰", "自我", "活法"],
    "诚实守信": ["信用", "守信", "承诺", "契约", "骗", "谎", "失信"],
    "制度流程": ["制度", "规矩", "流程", "法度", "章程", "体制", "程序"],
    "逆境韧性": ["逆境", "挫折", "失败", "困境", "低谷", "翻身", "落难"],
    "合作竞争": ["合作", "联盟", "竞争", "对手", "共赢", "联手"],
    "利益底线": ["利益", "钱", "贿赂", "贪", "底线", "清廉", "诱惑"],
    "沟通说服": ["说服", "进谏", "沟通", "劝", "演讲", "辩论", "谏"],
    "权力责任": ["权力", "职位", "升迁", "罢免", "权术", "官位"],
    "学习成长": ["学习", "成长", "自省", "改过", "进修", "读书人"],
}

CJK_RE = re.compile(r"[\u4e00-\u9fff]")


# --- Frontmatter ------------------------------------------------------------

def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Minimal --- ... --- parser. Returns (meta, body)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    i = 1
    while i < len(lines) and lines[i].strip() != "---":
        line = lines[i].rstrip()
        if line.strip() and not line.lstrip().startswith("#") and ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
        i += 1
    body = "\n".join(lines[i + 1:]).lstrip("\n")
    return meta, body


def split_list(value: str) -> list[str]:
    """'刘邦, 张良' -> ['刘邦', '张良']"""
    if not value:
        return []
    out = []
    for p in re.split(r"[,，、;；]", value):
        p = p.strip().strip("《》").strip()
        if p and p not in out:
            out.append(p)
    return out


def join_list(items) -> str:
    return ", ".join(str(x) for x in items if x)


def format_frontmatter(meta: dict) -> str:
    """Stable key order so diffs stay readable."""
    order = ["date", "title", "collection", "bucket", "people", "event", "era", "source", "topics"]
    keys = [k for k in order if k in meta] + [k for k in meta if k not in order]
    lines = ["---"]
    for k in keys:
        v = str(meta[k]).replace("\n", " ").strip()
        lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


# --- Fingerprint index ------------------------------------------------------

def scan_speeches(speeches_dir: Path) -> list[dict]:
    """Read every speech file and return its fingerprint (oldest first)."""
    out = []
    for path in sorted(speeches_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = parse_frontmatter(text)
        out.append({
            "date": meta.get("date") or path.stem,
            "title": meta.get("title") or path.stem,
            "file": f"speeches/{path.name}",
            "bucket": meta.get("bucket", ""),
            "people": split_list(meta.get("people", "")),
            "event": meta.get("event", ""),
            "era": meta.get("era", ""),
            "source": meta.get("source", ""),
            "topics": [t for t in split_list(meta.get("topics", "")) if t in TOPIC_SET],
            "body": body,
        })
    out.sort(key=lambda e: e["date"])
    return out


def load_history(speeches_dir: Path) -> list[dict]:
    """Prefer the pre-built tags.json; fall back to scanning the files."""
    tags_file = speeches_dir / "tags.json"
    if tags_file.exists():
        try:
            data = json.loads(tags_file.read_text(encoding="utf-8"))
            entries = data.get("entries") if isinstance(data, dict) else data
            if isinstance(entries, list) and entries:
                bodies = {}
                for p in speeches_dir.glob("*.md"):
                    try:
                        _, b = parse_frontmatter(p.read_text(encoding="utf-8"))
                        bodies[p.stem] = b
                    except OSError:
                        pass
                for e in entries:
                    e.setdefault("body", bodies.get(e.get("date", ""), ""))
                return sorted(entries, key=lambda e: e.get("date", ""))
        except (OSError, json.JSONDecodeError):
            pass
    return scan_speeches(speeches_dir)


def write_tags(speeches_dir: Path, entries: list[dict]) -> Path:
    """Write speeches/tags.json (bodies stripped, so it stays small)."""
    slim = []
    for e in sorted(entries, key=lambda x: x.get("date", "")):
        slim.append({k: e.get(k, "") for k in
                     ("date", "title", "file", "bucket", "people", "event", "era", "source", "topics")})
    out = speeches_dir / "tags.json"
    out.write_text(json.dumps({"entries": slim}, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    return out


# --- Similarity -------------------------------------------------------------

def bigrams(text: str) -> set:
    s = "".join(CJK_RE.findall(text or ""))
    return {s[i:i + 2] for i in range(len(s) - 1)}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


class Similarity:
    """Caches bigram sets so one candidate can be scored against all history."""

    def __init__(self, history: list):
        self.history = history
        self._title = {}
        self._body = {}

    def _t(self, i: int) -> set:
        if i not in self._title:
            self._title[i] = bigrams(self.history[i].get("title", ""))
        return self._title[i]

    def _b(self, i: int) -> set:
        if i not in self._body:
            self._body[i] = bigrams(self.history[i].get("body", ""))
        return self._body[i]

    def best_title(self, title: str, threshold: float):
        cand = bigrams(title)
        best, idx = 0.0, -1
        for i in range(len(self.history)):
            s = jaccard(cand, self._t(i))
            if s > best:
                best, idx = s, i
        return (best, self.history[idx]) if best >= threshold else (best, None)

    def best_body(self, body: str, threshold: float):
        cand = bigrams(body)
        best, idx = 0.0, -1
        for i in range(len(self.history)):
            s = jaccard(cand, self._b(i))
            if s > best:
                best, idx = s, i
        return (best, self.history[idx]) if best >= threshold else (best, None)


# --- Conflict rules ---------------------------------------------------------

TITLE_HARD = 0.45   # title bigram Jaccard: same story, reworded
BODY_HARD = 0.10    # body bigram Jaccard: same story told twice
EVENT_HARD = 0.45   # event-text Jaccard: same protagonist, same event


def find_conflicts(meta: dict, title: str, body: str, history: list,
                   cooldown_days: int = 60, today=None) -> dict:
    """
    Returns {"hard": [...], "soft": [...]}, each item a short readable string.

    The rule is about STORIES, not people: a protagonist may come back with a
    different story once the cooldown has passed. What is never allowed is the
    same story told twice.

    hard -> the draft must be regenerated with these explicitly banned
    soft -> acceptable, worth logging
    """
    hard, soft = [], []
    sim = Similarity(history)
    people = set(meta.get("people") or [])

    cutoff = ""
    if cooldown_days and cooldown_days > 0:
        if today is None:
            base = datetime.now(timezone(timedelta(hours=8))).date()
        elif isinstance(today, str):
            base = datetime.strptime(today, "%Y-%m-%d").date()
        else:
            base = today
        cutoff = (base - timedelta(days=cooldown_days)).isoformat()

    # 1. protagonist cooldown — the same person too soon, whatever the story
    if cutoff:
        for e in history:
            clash = people & set(e.get("people") or [])
            if clash and e.get("date", "") >= cutoff:
                hard.append("主角冷却期内重复(%d天): %s 已在 %s《%s》讲过"
                            % (cooldown_days, sorted(clash), e["date"], e["title"]))
                break

    # 2. the same story, whoever tells it
    ts, te = sim.best_title(title, TITLE_HARD)
    if te is not None:
        hard.append("标题过近 (%.2f): %s《%s》" % (ts, te["date"], te["title"]))

    bs, be = sim.best_body(body, BODY_HARD)
    if be is not None:
        hard.append("正文过近 (%.2f): %s《%s》" % (bs, be["date"], be["title"]))

    # 3. same protagonist, same event (the thing we actually care about)
    event = (meta.get("event") or "").strip()
    if event and people:
        cand = bigrams(event)
        for e in history:
            if people & set(e.get("people") or []):
                other = (e.get("event") or e.get("title") or "").strip()
                s = jaccard(cand, bigrams(other))
                if s >= EVENT_HARD:
                    hard.append("同一主角的同一事件 (%.2f): %s《%s》" % (s, e["date"], e["title"]))
                    break

    topics = set(meta.get("topics") or [])
    for e in history[-30:]:
        overlap = topics & set(e.get("topics") or [])
        if overlap:
            soft.append("主题与 %s 重合: %s" % (e["date"], sorted(overlap)))
            break

    src = (meta.get("source") or "").strip()
    if src and src != "公开史实":
        for e in history[-60:]:
            if (e.get("source") or "").strip() == src:
                soft.append("出处与 %s 相同: %s" % (e["date"], src))
                break

    return {"hard": hard, "soft": soft}
