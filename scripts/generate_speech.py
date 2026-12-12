#!/usr/bin/env python3
"""
generate_speech.py - write one Chinese speech per day, with de-duplication.

Pipeline
  1. guards      : scheduled tick before 06:30 Beijing / target date already done
  2. bucket      : least-recently-used era pool (no fixed person list any more)
  3. prompt      : full history of used protagonists + last 30 topics/eras
  4. draft       : LLM returns title + body + a META fingerprint line
  5. length fix  : one extra call if the body is outside 1200-1600 CJK chars
  6. verify      : protagonist must appear in the text; topics must be in the
                   controlled vocabulary; hard conflicts vs history -> redraft
  7. write       : frontmatter carries the fingerprint; build_index.py turns
                   it into speeches/tags.json

Environment variables
  LLM_API_KEY        (required)
  LLM_API_BASE       (optional) default https://api.minimaxi.com/v1
  LLM_API_PATH       (optional) default /text/chatcompletion_v2
  LLM_MODEL          (optional) default MiniMax-M4
  LLM_FALLBACK_MODEL (optional) default MiniMax-M2.5
  LLM_EFFORT         (optional) reasoning effort for M4: low|medium|high|xhigh|max
  LLM_TIMEOUT        (optional) per-request seconds, default 600
  TARGET_DATE        (optional) YYYY-MM-DD, default today (Beijing)
  EARLIEST_HHMM      (optional) scheduled ticks no-op before this, default 06:30
  PEOPLE_COOLDOWN_DAYS (optional) a protagonist used inside this window is
                              off-limits; older ones may return with a new
                              story. Default 60. 0 disables the cooldown.
  FORCE_REGENERATE   (optional) 1/true to overwrite an existing file

GitHub Actions outputs (written to GITHUB_OUTPUT when present):
  generated   - true if a speech file was written, false for a no-op
  target_date - the date this run was responsible for
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tags  # noqa: E402

# --- Configuration -----------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEECHES_DIR = REPO_ROOT / "speeches"

LLM_API_BASE = os.environ.get("LLM_API_BASE", "https://api.minimaxi.com/v1").rstrip("/")
LLM_API_PATH = os.environ.get("LLM_API_PATH", "/text/chatcompletion_v2")
LLM_MODEL = os.environ.get("LLM_MODEL", "MiniMax-M4").strip() or "MiniMax-M4"
LLM_FALLBACK_MODEL = os.environ.get("LLM_FALLBACK_MODEL", "MiniMax-M2.5").strip()
LLM_EFFORT = os.environ.get("LLM_EFFORT", "medium").strip()
try:
    PEOPLE_COOLDOWN_DAYS = int(os.environ.get("PEOPLE_COOLDOWN_DAYS", "60"))
except ValueError:
    PEOPLE_COOLDOWN_DAYS = 60
try:
    LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "600"))
except ValueError:
    LLM_TIMEOUT = 600

BEIJING_TZ = timezone(timedelta(hours=8))

MIN_CHARS = 1200
MAX_CHARS = 1600
MAX_DRAFT_ATTEMPTS = 3   # 1 draft + up to 2 redrafts on hard conflicts

# Era pools. Deliberately NO person names: a fixed short list made the model
# pick the same famous figure every cycle (Liu Bang x14, Zhang Liang x13 ...).
BUCKETS = [
    ("先秦", "春秋战国时期(前770-前221)的真实人物与事件,取材《左传》《战国策》《论语》"
             "《孟子》《庄子》《荀子》《韩非子》《孙子兵法》等。"),
    ("秦汉", "秦朝与两汉(前221-220)的真实人物与事件,取材《史记》《汉书》《后汉书》。"),
    ("三国两晋南北朝", "三国、两晋、南北朝(220-589)的真实人物与事件,取材《三国志》"
                       "《资治通鉴》三国卷、《世说新语》。"),
    ("唐五代", "唐与五代(618-960)的真实人物与事件,取材《贞观政要》《旧唐书》《新唐书》"
               "《资治通鉴》唐纪。"),
    ("宋辽金", "宋、辽、金(960-1279)的真实人物与事件,取材《宋史》《宋史纪事本末》"
               "《容斋随笔》《东坡志林》。"),
    ("元明", "元与明(1271-1644)的真实人物与事件,取材《元史》《明史》《明实录》"
             "《阅微草堂笔记》。"),
    ("清", "清代前期与中期(1644-1840)的真实人物与事件,取材《清史稿》《啸亭杂录》"
           "《履园丛话》。"),
    ("晚清民国", "1840-1949 年间的真实历史片段,必须有明确年份与具体决定,"
                 "取材《清史稿》、人物年谱等可考来源。"),
    ("现代中国", "1949-2000 年中国土地上的真实人物与事件,必须可考,不要杜撰细节。"),
    ("当代中国与华人世界", "2000 年至今中国及海外华人社会的真实片段,"
                           "必须可考,突出面对逆境的选择与代价。"),
    ("西方古典与思想史", "古希腊罗马至 19 世纪的西方人物与事件,或思想家的人生片段"
                         "(讲人,不是讲思想体系),取材希罗多德、修昔底德、普鲁塔克、蒙田等。"),
    ("西方近现代", "1800 年至今的西方真实历史片段,讲述者用中文现代汉语,事例是西方的。"),
]
BUCKET_NAMES = [b[0] for b in BUCKETS]
BUCKET_HINTS = dict(BUCKETS)

SYSTEM_PROMPT = (
    "你是一位擅长中文演讲的资深演讲教练与世界经典故事编辑。"
    "你以从可考史料中提炼出贴近当下人生的演讲素材而闻名。"
    "请创作一篇 5 分钟左右的中文演讲稿,"
    "字数严格控制在 1200 到 1600 个汉字之间(不含标点)。\n\n"
    "硬性要求:\n"
    "1. 取材必须来自真实可考的史料,严禁虚构。优先库:\n"
    "   - 中国古典:《资治通鉴》《史记》《左传》《国语》《战国策》《论语》"
    "《孟子》《庄子》《世说新语》《贞观政要》《旧唐书》《新唐书》"
    "《宋史》《明史》《清史稿》《古文观止》及历代笔记(如《容斋随笔》《鹤林玉露》"
    "《阅微草堂笔记》)。\n"
    "   - 西方经典:希罗多德《历史》、修昔底德《伯罗奔尼撒战争史》、塔西佗《编年史》、"
    "普鲁塔克《希腊罗马名人传》、马可·奥勒留《沉思录》、蒙田《随笔集》。\n"
    "   - 近现代人物:必须是真实姓名、真实年代、真实事件。\n"
    "2. 每个故事必须明确交代:年代、人物、事件、地点(如有)。引用古文必须"
    "标注书名与篇名(例:《资治通鉴·唐纪》载……、《论语·卫灵公》)。\n"
    "3. 严禁虚构套路:不许用 我有一个朋友 / 我认识一个年轻人 / 我有个同事 /"
    "前两天我遇到一个人 等。演讲者身份(我)可以以 读史者 / 讲故事的人 现身,"
    "但故事主角必须是历史上真实存在过的人。\n"
    "4. 开场 30 秒内用一个具体画面、悬念或反常识事实抓住听众。\n"
    "5. 必须包含一个清晰的戏剧冲突(转折、误解、艰难选择、意外),让人产生共鸣。\n"
    "6. 主题要有哲理或管理哲学意味,避免空泛鸡汤;每次必须给出一个有锋芒的判断。\n"
    "7. 语言口语化,适合朗读,避免书面语和长句。\n"
    "8. 结构: 钩子(30 秒) -> 故事(2 分) -> 转折(1 分) -> 启示(1 分) -> 行动号召(30 秒)。\n"
    "9. 标题用书名号《》包裹,放在第一行,标题要具体"
    "(例:《周瑜为什么敢用三万人打赤壁》),不要用空泛格言式标题。\n\n"
    "输出格式(严格照此,不要任何额外说明或前言):\n"
    "《标题》\n"
    "(正文,自然段,不要分点列表)\n\n"
    "META: 一行合法 JSON,字段为 people / event / era / source / topics\n\n"
    "META 说明:\n"
    "- 必须放在全文最后,单独一行。\n"
    "- people: 只填真正的主角(1-3 人),必须是正文里出现过的真实姓名。\n"
    "- event: 一句话事件,不超过 30 字。\n"
    "- era: 年代,例如 前206年 / 1940s / 明。\n"
    "- source: 书名加篇名,例如 《史记·项羽本纪》;近现代无书名时填 公开史实。\n"
    "- topics: 必须从以下词表中选 1-3 个,不要自造: "
    + "、".join(tags.TOPICS) + "。"
)

# --- Helpers -----------------------------------------------------------------

CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def count_cjk(text: str) -> int:
    return len(CJK_CHAR_RE.findall(text))


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{name}={value}\n")


def resolve_target_date(now: datetime) -> str:
    raw = os.environ.get("TARGET_DATE", "").strip()
    if not raw:
        return now.strftime("%Y-%m-%d")
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        raise RuntimeError(f"TARGET_DATE must be YYYY-MM-DD, got {raw!r}")
    return raw


def before_earliest(now: datetime) -> bool:
    spec = os.environ.get("EARLIEST_HHMM", "06:30").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", spec)
    if not m:
        print(f"[warn] EARLIEST_HHMM={spec!r} unparseable; time guard disabled")
        return False
    return (now.hour, now.minute) < (int(m.group(1)), int(m.group(2)))


def strip_think_blocks(text: str) -> str:
    return THINK_BLOCK_RE.sub("", text)


def extract_title_and_body(raw: str) -> tuple:
    text = raw.strip()
    lines = text.splitlines()
    title = ""
    body_start = 0
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("《") and s.endswith("》") and len(s) > 2:
            title = s[1:-1].strip()
            body_start = i + 1
            break

    body = "\n".join(lines[body_start:]).strip()

    if not title:
        for i, line in enumerate(lines):
            s = line.strip()
            m = re.match(r"^#\s+(.+)$", s)
            if m:
                title = m.group(1).strip().strip("《》").strip()
                body = "\n".join(lines[i + 1:]).strip()
                break

    if not title:
        for line in lines:
            s = line.strip().strip("《》").strip()
            if s:
                title = s[:20]
                break

    if not body:
        body = "\n".join(lines[1:]).strip() if len(lines) > 1 else text

    if not title:
        title = body[:20].replace("\n", " ").strip() or "今日演讲"

    return title, body


def parse_meta(raw: str) -> tuple:
    """Split the trailing META json line off the draft. Never raises."""
    idx = raw.rfind("META")
    if idx == -1:
        return raw.strip(), {}
    head = raw[:idx].strip()
    tail = raw[idx:]
    start = tail.find("{")
    end = tail.rfind("}")
    if start == -1 or end == -1 or end < start:
        return head, {}
    blob = tail[start:end + 1]
    blob = re.sub(r"^\x60\x60\x60(?:json)?", "", blob.strip())
    blob = re.sub(r"\x60\x60\x60$", "", blob.strip())
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        try:
            fixed = blob.replace("'", '"').replace(",}", "}").replace(",]", "]")
            data = json.loads(fixed)
        except json.JSONDecodeError:
            print("[gen] warning: META line is not valid JSON; fingerprint will be partial")
            return head, {}
    if not isinstance(data, dict):
        return head, {}
    return head, data


def normalize_meta(meta: dict, title: str, body: str) -> dict:
    """Drop anything the model made up: people must be in the text, topics in the vocab."""
    text = title + "\n" + body
    people = []
    for p in meta.get("people") or []:
        p = str(p).strip().strip("《》").strip()
        if not p:
            continue
        if p not in text:
            print(f"[gen] warning: META people {p!r} not found in the text; dropped")
            continue
        if p not in people:
            people.append(p)
    topics = []
    for t in meta.get("topics") or []:
        t = str(t).strip()
        if t in tags.TOPIC_SET and t not in topics:
            topics.append(t)
    if not topics:
        print("[gen] warning: no valid topics in META; falling back to keyword guess")
        scored = sorted(
            ((sum(text.count(k) for k in kws), topic)
             for topic, kws in tags.TOPIC_KEYWORDS.items() if any(k in text for k in kws)),
            reverse=True,
        )
        topics = [t for _, t in scored[:2]]
    return {
        "people": people[:3],
        "event": str(meta.get("event", "")).strip()[:40] or title[:40],
        "era": str(meta.get("era", "")).strip()[:20],
        "source": (str(meta.get("source", "")).strip()[:40] or "公开史实"),
        "topics": topics[:3],
    }


# --- LLM ---------------------------------------------------------------------

RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504, 529}
# 4xx that mean this model/param is not available here -> try the next rung
MODEL_UNAVAILABLE_HTTP = {400, 403, 404, 422}


class _ModelUnavailable(RuntimeError):
    pass


def _post(url: str, payload: dict, api_key: str) -> str:
    body = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    with urlrequest.urlopen(req, timeout=LLM_TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _call_with_retries(url: str, payload: dict, api_key: str, attempts: int) -> str:
    last_err = None
    for attempt in range(attempts):
        try:
            raw_body = _post(url, payload, api_key)
            data = json.loads(raw_body)
            choices = data.get("choices") if isinstance(data, dict) else None
            if not choices:
                raise RuntimeError(f"LLM response has no choices: {raw_body[:200]}")
            content = (choices[0].get("message") or {}).get("content")
            if not content:
                raise RuntimeError("LLM returned empty content")
            return content
        except HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            if e.code in MODEL_UNAVAILABLE_HTTP:
                raise _ModelUnavailable(f"HTTP {e.code} {detail}") from e
            if e.code not in RETRYABLE_HTTP:
                raise RuntimeError(f"LLM request failed: HTTP {e.code} {detail}") from e
            last_err = RuntimeError(f"HTTP {e.code} {detail}")
        except (
            URLError,
            TimeoutError,
            json.JSONDecodeError,
            RuntimeError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
        ) as e:
            last_err = e
        if attempt < attempts - 1:
            delay = min(60, 5 * (2 ** attempt))
            print(f"[gen] LLM call failed ({last_err}); retry in {delay}s "
                  f"({attempt + 1}/{attempts})", flush=True)
            time.sleep(delay)
    raise RuntimeError(f"LLM request failed after {attempts} attempts: {last_err}")


def call_llm(messages: list, temperature: float = 0.9, attempts: int = 4) -> str:
    """
    Tries a ladder of configurations, stopping at the first that works:
      1. LLM_MODEL + reasoning_effort   (M4 documented OpenAI-compatible param)
      2. LLM_MODEL without the param    (in case this endpoint rejects it)
      3. LLM_FALLBACK_MODEL             (e.g. MiniMax-M2.5, no effort param)
    Only model/param availability errors walk the ladder; quota/auth errors
    (401/402) fail fast so a bad key is not silently papered over.
    """
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("LLM_API_KEY is not set")
    url = f"{LLM_API_BASE}{LLM_API_PATH}"

    ladder = [(LLM_MODEL, LLM_EFFORT)]
    if LLM_EFFORT:
        ladder.append((LLM_MODEL, None))
    if LLM_FALLBACK_MODEL and LLM_FALLBACK_MODEL != LLM_MODEL:
        ladder.append((LLM_FALLBACK_MODEL, None))

    last = None
    for i, (model, effort) in enumerate(ladder):
        payload = {"model": model, "messages": messages, "temperature": temperature}
        if effort:
            payload["reasoning_effort"] = effort
        print(f"[gen] trying model={model} effort={effort or '-'} "
              f"via {LLM_API_BASE}{LLM_API_PATH}", flush=True)
        try:
            return _call_with_retries(url, payload, api_key, attempts)
        except _ModelUnavailable as e:
            last = e
            nxt = ladder[i + 1][0] if i + 1 < len(ladder) else None
            print(f"[gen] {model} unavailable here ({e}); "
                  + (f"next rung: {nxt}" if nxt else "no fallback left"), flush=True)
    raise RuntimeError(f"every model configuration failed: {last}")


# --- Prompt ------------------------------------------------------------------

STATE_FILE = SPEECHES_DIR / "state.json"


def load_state() -> dict:
    """Bucket rotation state: which era pool was used last, by run sequence."""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("buckets"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"seq": 0, "buckets": {}}


def save_state(state: dict, bucket: str) -> None:
    state["seq"] = int(state.get("seq", 0)) + 1
    state.setdefault("buckets", {})[bucket] = state["seq"]
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def pick_bucket(state: dict) -> str:
    """
    Least-recently-used era pool.

    Ordering is by run sequence, NOT by speech date: back-filled speeches
    carry old dates, and a date-based LRU kept re-picking whichever pool
    happened to have the oldest newest entry.
    """
    used = state.get("buckets") or {}
    return sorted(BUCKET_NAMES, key=lambda n: (used.get(n, -1), BUCKET_NAMES.index(n)))[0]


def build_user_prompt(date_str: str, bucket: str, history: list,
                      ban_people: set, ban_titles: list,
                      cooldown_days: int = 60) -> str:
    """
    cooldown_days: a protagonist used inside this window is off-limits. Older
    ones may come back, but only with a story we have not told yet, so we list
    the stories already told about them.
    """
    try:
        today = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        today = datetime.now(BEIJING_TZ).date()
    cutoff = (today - timedelta(days=cooldown_days)).isoformat() if cooldown_days > 0 else ""

    recent_by_bucket = {}
    old_events = {}
    for e in history:
        b = e.get("bucket") or "其他"
        d = e.get("date", "")
        for p in e.get("people") or []:
            if cutoff and d >= cutoff:
                recent_by_bucket.setdefault(b, set()).add(p)
            else:
                old_events.setdefault(p, []).append((d, e.get("title", "")))

    recent_lines = []
    for name in BUCKET_NAMES + ["其他"]:
        if name in recent_by_bucket:
            recent_lines.append(name + ": " + "、".join(sorted(recent_by_bucket[name])))
    recent_block = "\n".join(recent_lines) if recent_lines else "(暂无)"

    old_lines = []
    for p, evs in sorted(old_events.items()):
        evs = sorted(evs, reverse=True)[:2]
        old_lines.append(p + "（" + "；".join(d + "《" + t + "》" for d, t in evs) + "）")
    old_block = "\n".join(old_lines[:40]) if old_lines else "(暂无)"

    recent30_lines = []
    for e in history[-30:]:
        t = "、".join(e.get("topics") or []) or "-"
        recent30_lines.append(e["date"] + " " + t + " / " + (e.get("era") or "-"))
    recent30_block = "\n".join(recent30_lines) if recent30_lines else "(暂无)"

    extra = []
    if ban_people:
        extra.append("人物: " + "、".join(sorted(ban_people)))
    if ban_titles:
        extra.append("标题不得与以下近似: " + "、".join("《" + t + "》" for t in ban_titles))
    extra_block = ("\n【本次额外禁用】\n" + "\n".join(extra)) if extra else ""

    if cooldown_days > 0:
        cooldown_note = "最近 %d 天讲过的主角 — 本次请避开" % cooldown_days
    else:
        cooldown_note = "最近讲过的主角 — 本次请避开"

    return (
        "今天是 " + date_str + " (北京时间)。\n\n"
        "【本次素材范围】\n" + BUCKET_HINTS[bucket] + "\n\n"
        "【" + cooldown_note + "】\n" + recent_block + "\n\n"
        "【更早讲过的主角 — 可以再用,但必须换一件没讲过的事】\n" + old_block + "\n\n"
        "【最近 30 篇的主题与年代 — 尽量避开】\n" + recent30_block + "\n"
        + extra_block + "\n\n"
        "硬性要求:\n"
        "1. 主角必须是历史上真实存在的人物。避开上面 最近讲过的主角 清单。\n"
        "2. 如果你想用 更早讲过的主角 里的人物,必须讲他身上另一件没讲过的事,"
        "不能是上面列出的那些事件。\n"
        "3. 事件必须具体(年份/地点/决定),必须真实可考,不能杜撰人名、事件、年份。\n"
        "4. 主题从词表里选 1-3 个,尽量避开最近 30 篇用过的。\n"
        "5. 标题要具体,不要空泛格言。\n"
        "请直接输出标题、正文与 META 行,不要任何额外说明。"
    )


def length_fix_prompt(current: str, actual_len: int) -> str:
    if actual_len < MIN_CHARS:
        delta = MIN_CHARS - actual_len
        return (
            f"你上一稿只有 {actual_len} 个汉字,偏短约 {delta} 字。"
            "请在保持结构(钩子->故事->转折->启示->行动号召)的前提下,"
            "扩写一个具体场景或补一段细节,让总汉字数落在 1200 到 1600 之间。"
            f"原稿如下,请在此基础上改写,直接输出新稿(标题 + 正文 + META 行):\n\n{current}"
        )
    return (
        f"你上一稿有 {actual_len} 个汉字,超出 1600 字上限。"
        "请精简非关键细节、压缩重复表达,让总汉字数落在 1200 到 1600 之间,"
        "结构与戏剧冲突必须保留。直接输出新稿(标题 + 正文 + META 行):\n\n"
        f"{current}"
    )


# --- Drafting ----------------------------------------------------------------

def draft_once(date_str: str, bucket: str, history: list,
               ban_people: set, ban_titles: list, cooldown_days: int = 60) -> tuple:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_prompt(date_str, bucket, history,
                                                      ban_people, ban_titles,
                                                      cooldown_days)},
    ]
    raw = call_llm(messages, temperature=0.9)
    text, meta_raw = parse_meta(raw)
    text = strip_think_blocks(text)
    title, body = extract_title_and_body(text)
    cjk_len = count_cjk(body)
    print(f"[gen] draft CJK length = {cjk_len}")

    if not (MIN_CHARS <= cjk_len <= MAX_CHARS):
        fix_messages = messages + [
            {"role": "assistant", "content": raw},
            {"role": "user", "content": length_fix_prompt(text, cjk_len)},
        ]
        try:
            raw2 = call_llm(fix_messages, temperature=0.7)
        except Exception as e:
            print(f"[gen] length-fix call failed ({e}); keeping first draft")
            raw2 = None
        if raw2 is not None:
            text2, meta2 = parse_meta(raw2)
            text2 = strip_think_blocks(text2)
            title2, body2 = extract_title_and_body(text2)
            cjk_len2 = count_cjk(body2)
            print(f"[gen] length-fix CJK length = {cjk_len2}")
            if meta2:
                meta_raw = meta2
            if MIN_CHARS <= cjk_len2 <= MAX_CHARS:
                title, body, cjk_len = title2, body2, cjk_len2
            else:
                mid = (MIN_CHARS + MAX_CHARS) / 2
                if abs(cjk_len2 - mid) < abs(cjk_len - mid):
                    title, body, cjk_len = title2, body2, cjk_len2
                print(f"[gen] warning: final CJK length {cjk_len} outside "
                      f"[{MIN_CHARS},{MAX_CHARS}]")

    meta = normalize_meta(meta_raw, title, body)
    return title, body, meta, cjk_len


def write_speech_file(date_str: str, title: str, body: str, meta: dict, bucket: str) -> Path:
    SPEECHES_DIR.mkdir(parents=True, exist_ok=True)
    out_path = SPEECHES_DIR / f"{date_str}.md"
    collection = os.environ.get("COLLECTION", "default").strip() or "default"
    fm = {
        "date": date_str,
        "title": title.replace("\n", " ").strip(),
        "collection": collection,
        "bucket": bucket,
        "people": tags.join_list(meta.get("people") or []),
        "event": meta.get("event", ""),
        "era": meta.get("era", ""),
        "source": meta.get("source", ""),
        "topics": tags.join_list(meta.get("topics") or []),
    }
    out_path.write_text(tags.format_frontmatter(fm) + body.strip() + "\n", encoding="utf-8")
    return out_path


# --- Main --------------------------------------------------------------------

def main() -> int:
    now = datetime.now(BEIJING_TZ)
    today = now.strftime("%Y-%m-%d")
    date_str = resolve_target_date(now)
    out_path = SPEECHES_DIR / f"{date_str}.md"
    force = os.environ.get("FORCE_REGENERATE", "").strip().lower() in ("1", "true", "yes")
    event = os.environ.get("GITHUB_EVENT_NAME", "").strip()

    set_output("target_date", date_str)
    print(f"[gen] Beijing now = {now:%Y-%m-%d %H:%M} | target = {date_str} | "
          f"event = {event or 'local'} | force = {force}")

    if out_path.exists() and not force:
        print(f"[skip] {rel(out_path)} already exists for {date_str}")
        set_output("generated", "false")
        return 0

    if event == "schedule" and date_str == today and before_earliest(now):
        print(f"[skip] too early - Beijing {now:%H:%M} is before "
              f"{os.environ.get('EARLIEST_HHMM', '06:30')}; a later tick picks it up")
        set_output("generated", "false")
        return 0

    if force and out_path.exists():
        print(f"[force] regenerating {rel(out_path)} for {date_str}")

    history = [e for e in tags.load_history(SPEECHES_DIR) if e.get("date") != date_str]
    state = load_state()
    bucket = pick_bucket(state)
    print(f"[gen] bucket = {bucket} (least recently used of {len(BUCKET_NAMES)})")
    print(f"[gen] history = {len(history)} speeches, "
          f"{len({p for e in history for p in (e.get('people') or [])})} distinct protagonists")

    ban_people = set()
    ban_titles = []
    title = body = ""
    meta = {}
    cjk_len = 0

    for attempt in range(MAX_DRAFT_ATTEMPTS):
        title, body, meta, cjk_len = draft_once(date_str, bucket, history, ban_people,
                                                ban_titles, PEOPLE_COOLDOWN_DAYS)
        conflicts = tags.find_conflicts(meta, title, body, history,
                                        cooldown_days=PEOPLE_COOLDOWN_DAYS, today=date_str)
        for s in conflicts["soft"]:
            print(f"[gen] soft: {s}")
        if not conflicts["hard"]:
            break
        for h in conflicts["hard"]:
            print(f"[gen] HARD CONFLICT (attempt {attempt + 1}/{MAX_DRAFT_ATTEMPTS}): {h}")
        if attempt == MAX_DRAFT_ATTEMPTS - 1:
            print("[gen] warning: still conflicting after all attempts; shipping anyway")
            break
        for p in meta.get("people") or []:
            ban_people.add(p)
        for e in history:
            t = e.get("title") or ""
            if t and t not in ban_titles and len(ban_titles) < 6:
                if tags.jaccard(tags.bigrams(title), tags.bigrams(t)) >= tags.TITLE_HARD:
                    ban_titles.append(t)
        if any("主角" in h for h in conflicts["hard"]):
            used_buckets = {e.get("bucket") for e in history}
            for name in BUCKET_NAMES:
                if name != bucket and name not in used_buckets:
                    print(f"[gen] switching bucket {bucket} -> {name}")
                    bucket = name
                    break

    file_rel = f"speeches/{date_str}.md"
    write_speech_file(date_str, title, body, meta, bucket)
    save_state(state, bucket)
    print(f"[ok] wrote {file_rel} title={title!r} cjk={cjk_len}")
    print(f"[ok] bucket={bucket} people={meta.get('people')} era={meta.get('era')!r} "
          f"source={meta.get('source')!r} topics={meta.get('topics')}")
    set_output("generated", "true")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"[error] {e}", file=sys.stderr)
        sys.exit(1)
