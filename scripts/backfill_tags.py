#!/usr/bin/env python3
"""
backfill_tags.py — one-off: give every existing speech a fingerprint.

No LLM calls. Everything is derived from the text itself:

  bucket  <- dynasty keywords / the earliest year mentioned
  people  <- a curated list of well-known figures, matched in title then body
  era     <- earliest 4-digit year -> decade, else dynasty
  source  <- first 《...》 citation in the body
  event   <- the title
  topics  <- top keyword hits against tags.TOPIC_KEYWORDS

Existing date/title/collection are preserved; only the new keys are added.
Run with --dry-run to see the distribution without touching files, or
--force-bucket to re-detect the era pool of speeches that already have one.
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tags  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SPEECHES_DIR = REPO_ROOT / "speeches"

NAMES = """
孔子 孟子 庄子 老子 墨子 韩非 孙子 荀子 司马迁 班固 项羽 刘邦 张良 韩信 萧何 陈平 樊哙 蔺相如 触龙
曹操 诸葛亮 周瑜 鲁肃 司马懿 嵇康 阮籍 王羲之 谢安 陶渊明 刘备 孙权 关羽 张飞 赵云 荀彧 郭嘉
魏徵 房玄龄 杜如晦 长孙无忌 狄仁杰 郭子仪 李泌 李世民 武则天 唐玄宗 颜真卿 韩愈 柳宗元 白居易
范仲淹 欧阳修 司马光 王安石 苏轼 苏辙 岳飞 文天祥 辛弃疾 陆游 朱熹 沈括 毕昇
王阳明 张居正 海瑞 徐光启 左光斗 戚继光 李时珍 宋应星 徐霞客 崇祯 袁崇焕
林则徐 曾国藩 左宗棠 李鸿章 张之洞 张謇 严复 梁启超 詹天佑 蔡元培 鲁迅 胡适 傅斯年
辜鸿铭 陈寅恪 钱穆 梅贻琦 张爱玲 沈从文 梁思成 林徽因 西南联大
毛泽东 周恩来 邓小平 陈云 袁隆平 钟南山 屠呦呦 钱学森 邓稼先 钱三强 王淦昌 于敏
柳传志 张瑞敏 任正非 马云 郎平 谭千秋 孔繁森 焦裕禄 王进喜
达尔文 华莱士 爱因斯坦 居里夫人 香奈儿 图灵 曼德拉 丘吉尔 罗斯福 林肯 拿破仑 凯撒
培根 笛卡尔 尼采 加缪 波伏娃 哈耶克 柏拉图 苏格拉底 亚里士多德 奥古斯都 蒙田
福特 乔布斯 马斯克 贝索斯 稻盛和夫 松下幸之助 盛田昭夫 井深大 卡内基 洛克菲勒 德鲁克 韦尔奇
希罗多德 修昔底德 塔西佗 普鲁塔克 亚当·斯密 凯恩斯 熊彼特 巴菲特 芒格 亨利·福特
""".split()
NAMES = sorted(set(NAMES), key=len, reverse=True)

WESTERN_MARKERS = ["希腊", "罗马", "雅典", "斯巴达", "欧洲", "美国", "英国", "法国", "德国", "苏联",
                   "柏拉图", "苏格拉底", "亚里士多德", "培根", "笛卡尔", "尼采", "加缪", "波伏娃",
                   "哈耶克", "爱因斯坦", "达尔文", "图灵", "曼德拉", "丘吉尔", "罗斯福", "林肯",
                   "拿破仑", "凯撒", "乔布斯", "马斯克", "稻盛和夫", "松下幸之助", "洛克菲勒", "卡内基"]

DYNASTY_RULES = [
    ("先秦", ["春秋", "战国", "左传", "战国策", "论语", "孟子", "庄子", "荀子", "韩非子", "孔子", "老子", "墨子", "孙子"]),
    ("秦汉", ["秦朝", "秦代", "西汉", "东汉", "汉朝", "汉代", "史记", "汉书", "后汉书", "项羽", "刘邦", "张良", "韩信", "司马迁"]),
    ("三国两晋南北朝", ["三国", "魏晋", "西晋", "东晋", "南北朝", "世说新语", "三国志", "嵇康", "阮籍", "王羲之", "谢安", "陶渊明", "曹操", "诸葛亮", "周瑜"]),
    ("唐五代", ["唐朝", "唐代", "贞观", "开元", "安史", "旧唐书", "新唐书", "魏徵", "李世民", "武则天", "郭子仪", "狄仁杰", "韩愈", "白居易"]),
    ("宋辽金", ["宋朝", "宋代", "北宋", "南宋", "宋史", "辽", "金朝", "范仲淹", "欧阳修", "司马光", "王安石", "苏轼", "岳飞", "文天祥", "朱熹"]),
    ("元明", ["元朝", "明朝", "明代", "明史", "万历", "张居正", "海瑞", "王阳明", "徐光启", "戚继光", "左光斗", "崇祯"]),
    ("清", ["清朝", "清代", "康熙", "雍正", "乾隆", "清史稿", "和珅", "纪晓岚"]),
]


def detect_bucket(title: str, body: str) -> str:
    head = (title + "\n" + body[:400])
    text = title + "\n" + body
    years = [int(y) for y in re.findall(r"(1[0-9]{3}|20[0-2][0-9])年", text)]

    if any(m in text for m in WESTERN_MARKERS):
        if any(k in text for k in ["希腊", "罗马", "雅典", "斯巴达", "柏拉图", "苏格拉底",
                                   "亚里士多德", "培根", "笛卡尔", "尼采", "加缪", "波伏娃", "哈耶克"]):
            return "西方古典与思想史"
        return "西方近现代"

    # Title first: it almost always names the protagonist, and the body often
    # mentions other eras in passing (a Cao Cao speech quoting the Shiji).
    for name, kws in DYNASTY_RULES:
        if any(k in title for k in kws):
            return name
    for name, kws in DYNASTY_RULES:
        if any(k in head for k in kws):
            return name

    if years:
        y = min(years)
        if y >= 2000:
            return "当代中国与华人世界"
        if y >= 1949:
            return "现代中国"
        if y >= 1840:
            return "晚清民国"
        for name, kws in DYNASTY_RULES:
            if any(k in text for k in kws):
                return name
        return "晚清民国"
    return "现代中国"


def detect_era(title: str, body: str, bucket: str) -> str:
    years = [int(y) for y in re.findall(r"(1[0-9]{3}|20[0-2][0-9])年", title + "\n" + body)]
    if years:
        y = min(years)
        return f"{y // 10 * 10}s"
    for name, _ in DYNASTY_RULES:
        if name == bucket:
            return bucket
    return bucket


def detect_people(title: str, body: str) -> list:
    in_title = [n for n in NAMES if n in title]
    if in_title:
        return in_title[:3]
    in_body = [n for n in NAMES if n in body]
    return in_body[:3]


def detect_source(body: str) -> str:
    cites = re.findall(r"《([^》]{1,30})》", body)
    for c in cites:
        if "·" in c or "〈" in c:
            return f"《{c}》"
    for c in cites:
        if len(c) >= 2 and not re.match(r"^[\u4e00-\u9fff]{1,3}$", c):
            return f"《{c}》"
    return "公开史实"


def detect_topics(title: str, body: str) -> list:
    text = title + "\n" + body
    scored = []
    for topic, kws in tags.TOPIC_KEYWORDS.items():
        hits = sum(text.count(k) for k in kws)
        if hits:
            scored.append((hits, topic))
    scored.sort(reverse=True)
    return [t for _, t in scored[:2]]


def main() -> int:
    dry = "--dry-run" in sys.argv
    force_bucket = "--force-bucket" in sys.argv
    files = sorted(SPEECHES_DIR.glob("*.md"))
    if not files:
        print("[error] no speeches found", file=sys.stderr)
        return 1

    bucket_count = Counter()
    no_people = []
    changed = 0

    for path in files:
        text = path.read_text(encoding="utf-8")
        meta, body = tags.parse_frontmatter(text)
        title = meta.get("title") or path.stem
        bucket = detect_bucket(title, body) if (force_bucket or not meta.get("bucket")) else meta["bucket"]
        people = tags.split_list(meta.get("people", "")) or detect_people(title, body)
        era = meta.get("era") or detect_era(title, body, bucket)
        source = meta.get("source") or detect_source(body)
        event = meta.get("event") or title[:40]
        topics = tags.split_list(meta.get("topics", "")) or detect_topics(title, body)

        meta.update({
            "bucket": bucket,
            "people": tags.join_list(people),
            "event": event,
            "era": era,
            "source": source,
            "topics": tags.join_list(topics),
        })
        bucket_count[bucket] += 1
        if not people:
            no_people.append(path.stem)

        new_text = tags.format_frontmatter(meta) + body.strip() + "\n"
        if new_text != text:
            changed += 1
            if not dry:
                path.write_text(new_text, encoding="utf-8")

    print(f"[backfill] {len(files)} 篇，已更新 {changed} 篇" + ("（dry-run，未写盘）" if dry else ""))
    print("[backfill] 桶分布:")
    for b, c in bucket_count.most_common():
        print(f"  {b:<16} {c}")
    print(f"[backfill] 未识别出主角: {len(no_people)} 篇")
    if no_people:
        print("  " + " ".join(no_people[:20]) + (" ..." if len(no_people) > 20 else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
