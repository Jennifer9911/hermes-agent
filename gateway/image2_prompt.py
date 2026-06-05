"""Hermes-owned prompt compiler for Feishu Image2 jobs.

This is intentionally small and local to Hermes.  It replaces the historical
``marketing-hub/scripts`` prompt-prep boundary for the fast-lane runtime so the
Feishu gateway can create durable, auditable prompt artifacts without shelling
out to marketing-hub.

Style system (v2.0, 2026-06-01):
  Placement-context → style family → visual direction text → compiled prompt.
  All four confirmed style families (blurred-scene, green-fresh, red-bustling,
  combo-poster) are routed through _select_style_family().
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Keyword hints — kept as simple lists for fast string-matching
# ---------------------------------------------------------------------------

DISH_HINTS = [
    "西红柿炒鸡蛋", "番茄炒蛋", "西红柿炖牛腩", "原汤肉丝粉", "茴香猪肉",
    "辣椒小炒肉", "剁椒鱼头", "糖油粑粑", "臭豆腐", "毛血旺",
    "排骨藕汤", "酸菜鱼", "牛肉粉", "小炒肉", "米粉",
]

BEVERAGE_HINTS = [
    "三杯", "饮品", "饮料", "果茶", "冰柠檬", "柠檬饮",
    "鲜果", "冷饮", "冰饮", "草莓", "沙棘", "蓝莓", "薄荷",
]

SOURCE_IMAGE_EDIT_HINTS = [
    "引用", "回复", "这张", "这图", "这个海报", "原图", "图片",
    "修改", "改一下", "改成", "换成", "替换", "删除", "去掉",
    "保留", "精修", "重设计", "重新设计", "背景", "尺寸",
    "补总标题", "补标题", "补卖点", "这个设计", "设计稿",
    "调整", "调成", "标题", "卖点", "文案", "中英文",
]

CONTINUATION_HINTS = [
    "我是说", "不是这张", "不是这个", "你生成的是什么",
    "继续执行", "继续在", "刚才那张", "上一版", "那张图", "那张海报",
]

SOURCE_IMAGE_MUST_NOT = [
    "辣椒小炒肉", "小炒肉", "肉片", "米饭", "餐盘", "热菜", "锅气",
    "火锅", "菜品海报默认模板", "火宫殿", "T3 到店即点", "机场路线",
    "二维码", "票据条码", "伪Logo", "AI假Logo", "无关中文标题",
]

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif", ".gif", ".avif"}

# ── Placement-context hints (wiki L158-174) ─────────────────────────────

PLACEMENT_STANDALONE_HINTS = [
    "灯箱", "独立", "单张", "单品", "立牌", "易拉宝",
    "单独展示", "一张海报", "独立展示",
]

PLACEMENT_GROUPED_HINTS = [
    "菜单屏", "菜单灯箱", "多菜", "系列", "菜单牌",
    "并排", "一起展示", "组合", "多张",
]

PLACEMENT_STORE_HINTS = [
    "门店", "门头", "店面", "收银台", "点餐区",
    "店内", "餐厅", "餐区", "桌卡",
]

PLACEMENT_SOCIAL_HINTS = [
    "小红书", "抖音", "朋友圈", "社媒", "封面",
    "图文", "种草", "笔记", "公众号",
]

# ── Dish-type hints (wiki L177-194) ─────────────────────────────────────

SPICY_DISH_HINTS = [
    "辣椒", "剁椒", "酸菜", "麻辣", "香辣", "辣子", "水煮",
    "干锅", "小炒肉", "小炒黄牛肉",
]

LIGHT_DISH_HINTS = [
    "豆腐", "杏仁", "布丁", "凉菜", "蒸", "清蒸",
    "时蔬", "青菜", "番茄", "蛋",
]

FESTIVAL_HINTS = [
    "春节", "端午", "中秋", "国庆", "元宵", "清明",
    "冬至", "节气", "节日", "新年", "圣诞", "情人节",
]

COMBO_HINTS = [
    "套餐", "组合", "单人餐", "双人餐", "午市套餐",
    "晚市套餐", "快餐", "外带套餐",
]


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _as_text(value: Any) -> str:
    return str(value or "").strip()


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _contains_any(text: str, hints: list[str]) -> bool:
    return any(hint in text for hint in hints)


def source_files_from_payload(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return normalized source file dictionaries from a payload/DB row."""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("source_files", "source_files_json"):
        value = payload.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = []
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, (str, os.PathLike)):
                record = {"path": str(item)}
            elif isinstance(item, Mapping):
                record = dict(item)
            else:
                continue
            identity = json.dumps(
                {
                    "path": record.get("path") or record.get("file") or record.get("file_path") or record.get("local_path") or record.get("name"),
                    "image_key": record.get("image_key"),
                    "file_key": record.get("file_key"),
                    "mime": record.get("mime_type") or record.get("mime"),
                    "source": record.get("source"),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            if identity in seen:
                continue
            seen.add(identity)
            result.append(record)
    return result


def _looks_like_image_source(item: Mapping[str, Any]) -> bool:
    mime = _as_text(item.get("mime_type") or item.get("mime") or item.get("content_type")).lower()
    path = _as_text(item.get("path") or item.get("file") or item.get("file_path") or item.get("local_path") or item.get("name"))
    suffix = Path(path.split("?", 1)[0]).suffix.lower()
    return mime.startswith("image/") or suffix in IMAGE_SUFFIXES or bool(item.get("image_key") or item.get("file_key"))


def _has_image_source(payload: Mapping[str, Any]) -> bool:
    return any(_looks_like_image_source(item) for item in source_files_from_payload(payload))


def _is_meta_instruction(value: str) -> bool:
    """Return True when value is a Chinese meta-instruction (not real copy text).

    Meta-instructions like "突出食欲、产品利益点" or "按用户本条需求克制呈现"
    should NEVER appear as rendered image text.  They leak when wrapped in
    「」 brackets because ChatGPT's image generator treats them as literal copy.
    """
    return bool(value) and any(
        kw in value
        for kw in (
            "突出食欲", "产品利益点", "按用户", "不要乱写", "不要新增",
            "保留上一版", "只按本条", "克制呈现", "不要写", "沿用上一版",
            "如果用户没有给标题", "根据本条需求", "不重写",
        )
    )


def _extract_aspect_ratio(text: str) -> str:
    ratio_match = re.search(r"(\d{1,3})\s*[:：]\s*(\d{1,3})", text)
    if ratio_match:
        return f"{int(ratio_match.group(1))}:{int(ratio_match.group(2))}"
    size_match = re.search(r"(\d{1,4})(?:\.\d+)?\s*(?:[xX×✕✖\*＊]\ufe0f?)\s*(\d{1,4})(?:\.\d+)?", text)
    if size_match:
        width = int(size_match.group(1))
        height = int(size_match.group(2))
        if width > 0 and height > 0:
            divisor = math.gcd(width, height)
            return f"{width // divisor}:{height // divisor}"
    if "竖版" in text or "海报" in text:
        return "2:3"
    return "3:4"


def _has_explicit_aspect_hint(text: str) -> bool:
    return bool(
        re.search(r"(\d{1,3})\s*[:：]\s*(\d{1,3})", text)
        or re.search(r"(\d{1,4})(?:\.\d+)?\s*(?:[xX×✕✖\*＊]\ufe0f?)\s*(\d{1,4})(?:\.\d+)?", text)
        or any(word in text for word in ("竖版", "横版", "比例", "尺寸"))
    )


def _source_aspect_ratio(source_files: list[dict[str, Any]]) -> str:
    for item in source_files:
        path = _as_text(item.get("path") or item.get("file") or item.get("file_path") or item.get("local_path"))
        if not path:
            continue
        try:
            from PIL import Image

            with Image.open(Path(path).expanduser()) as image:
                width, height = image.size
        except Exception:
            continue
        if width > 0 and height > 0:
            divisor = math.gcd(width, height)
            return f"{width // divisor}:{height // divisor}"
    return ""


def _extract_explicit_title(text: str) -> str:
    for label in ("主标题", "补总标题", "标题", "大标题", "文案"):
        pattern = re.compile(rf"{re.escape(label)}\s*[:：]\s*([^\n；;，,。]+)")
        match = pattern.search(text)
        if match:
            return match.group(1).strip().strip("『』《》\"'""''")
    quoted = re.search(r'[『《"“]([^『』《》"“”]{2,16})[』》"”]', text)
    if quoted and any(word in text for word in ("标题", "文案")):
        return quoted.group(1).strip()
    return ""


def _wants_generated_title(text: str) -> bool:
    return any(word in text for word in ("标题你帮我想", "帮我想一个", "想一个好", "起一个", "取一个", "标题文案", "文案")) and any(word in text for word in ("标题", "文案"))


def _headline_limit(text: str) -> int:
    match = re.search(r"(\d{1,2})\s*个?字以内", text)
    if match:
        return max(2, int(match.group(1)))
    return 12


def _fit_headline(value: str, limit: int) -> str:
    clean = re.sub(r"\s+", "", value).strip("，。；;、")
    return clean[:limit] if len(clean) > limit else clean


def _is_internal_placeholder(value: str) -> bool:
    text = _as_text(value)
    return (
        not text
        or "本次指定" in text
        or "沿用参考图" in text
        or "用户本条需求" in text
        or "当前图片" in text
        or "视觉主体" in text
        or "引用图片" in text
    )


def _suggest_headline(text: str, subject: str) -> str:
    explicit = _extract_explicit_title(text)
    if explicit:
        return _fit_headline(explicit, max(_headline_limit(text), len(explicit)))
    limit = _headline_limit(text)
    if _wants_generated_title(text):
        if "臭豆腐" in subject or "臭豆腐" in text:
            return _fit_headline("非遗臭豆腐", limit)
        if any(word in text for word in ("冰柠", "柠檬", "鲜果", "饮品", "果茶")) or any(word in subject for word in ("饮品", "冰柠", "鲜果")):
            return _fit_headline("鲜果冰柠一夏", limit)
        if subject and not _is_internal_placeholder(subject):
            return _fit_headline(f"{subject}上新", limit)
        return ""
    if subject and not _is_internal_placeholder(subject):
        return subject
    return ""


def _extract_headline(text: str, fallback: str) -> str:
    explicit = _extract_explicit_title(text)
    if explicit:
        return explicit
    subject = _extract_subject_anchor(text)
    if subject:
        return _suggest_headline(text, subject)
    if _wants_generated_title(text):
        return _suggest_headline(text, fallback)
    return ""


def _title_instruction(headline: Any, fallback_instruction: str) -> str:
    value = _as_text(headline)
    if value and not _is_internal_placeholder(value):
        return f"主标题「{value}」"
    return f"主标题：{fallback_instruction}；不得把这句说明当作画面文字"


def _extract_copy_line(text: str, label: str, fallback: str) -> str:
    pattern = re.compile(rf"{re.escape(label)}\s*[:：]\s*([^\n；;]+)")
    match = pattern.search(text)
    if match:
        return match.group(1).strip()
    return fallback


def _extract_subject_anchor(text: str) -> str:
    for dish in sorted(DISH_HINTS, key=len, reverse=True):
        if dish in text:
            return dish
    explicit_subject_patterns = [
        r"(?:招牌|主推|主视觉|主体|菜品|产品)\s*[:：]?\s*([一-龥A-Za-z0-9·]{2,16})",
    ]
    for pattern in explicit_subject_patterns:
        match = re.search(pattern, text)
        if match:
            candidate = match.group(1).strip()
            if candidate and candidate not in ("海报", "设计", "测试", "主展示"):
                return candidate
    flavors = [name for name in ["草莓", "沙棘", "蓝莓"] if name in text]
    if "三杯" in text and any(word in text for word in ("冰柠檬", "饮品", "冰饮", "柠檬饮", "鲜果")):
        suffix = f"（{'、'.join(flavors)}）" if flavors else ""
        return f"三杯夏日冰柠檬饮品{suffix}"
    if any(word in text for word in BEVERAGE_HINTS):
        suffix = f"（{'、'.join(flavors)}）" if flavors else ""
        return f"饮品海报主体{suffix}"
    # ── Fallback: extract dish name from common request patterns ──
    # Users say things like "设计个北京烤鸭海报" or "帮我做牛肉面".
    # When no hardcoded DISH_HINTS match, try structural extraction.
    patterns = [
        r"重新生成下?(.+?)(?:绿色|红色|背景|版本|设计|海报|$)",
        r"重做下?(.+?)(?:绿色|红色|背景|版本|设计|海报|$)",
        r"改成(.+?)(?:绿色|红色|背景|版本|设计|海报|$)",
        r"设计个(.+?)海报",
        r"做[个张]?(.+?)海报",
        r"(.+?)的单品海报",
        r"(.+?)海报",
        r"帮我做[个张]?(.+?)(?:图|海报|$)",
        r"生成[个张]?(.+?)(?:的)?(?:图|海报|图片)",
        r"「(.+?)」",
        r"【(.+?)】",
    ]
    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            candidate = m.group(1).strip().rstrip("的个张")
            # Filter out generic words that aren't dish names
            if candidate and len(candidate) >= 2 and candidate not in (
                "一个", "一张", "这款", "这个", "预览", "设计", "图片",
                "单品", "菜单", "海报", "竖版", "横版", "预览图",
            ):
                return candidate
    return ""


def _is_source_image_edit(payload: Mapping[str, Any], text: str) -> bool:
    if not _has_image_source(payload):
        return False
    return any(word in text for word in SOURCE_IMAGE_EDIT_HINTS) or any(word in text for word in BEVERAGE_HINTS)


def _is_continuation_correction(payload: Mapping[str, Any], text: str, subject: str) -> bool:
    if payload.get("chatgpt_continuation_mode") is True:
        return True
    if not subject:
        return False
    return any(word in text for word in CONTINUATION_HINTS)


def _source_main_visual(text: str) -> str:
    subject = _extract_subject_anchor(text)
    if subject:
        if subject.startswith("饮品") or subject.startswith("三杯"):
            return f"引用图中的{subject}"
        return subject
    return "引用图片中的原主体"


def _parent_main_visual(payload: Mapping[str, Any]) -> str:
    value = _as_text(payload.get("parent_main_visual_object")).strip(" 「」“”")
    if value and not _is_internal_placeholder(value) and not any(
        word in value
        for word in ("修改", "调整", "优化", "放多", "多点", "多一点", "少点", "少一点", "增加", "减少", "去掉", "删除")
    ):
        return value
    return ""


def _source_file_summary(source_files: list[dict[str, Any]]) -> str:
    values: list[str] = []
    for item in source_files[:5]:
        path = _as_text(item.get("path") or item.get("file") or item.get("file_path") or item.get("local_path") or item.get("name"))
        if path:
            values.append(path)
        elif item.get("image_key"):
            values.append(f"Feishu image_key:{item.get('image_key')}")
    return "；".join(values) if values else "无"


def _source_edit_visibility_instruction(text: str, main_visual: str) -> str:
    raw = _as_text(text)
    if any(word in raw for word in ("放多点", "多一点", "多些", "增加", "加多", "加一点", "加些")):
        target = ""
        match = re.search(r"(?:把|让|菜品上|菜品里|画面里|图里)?([一-龥A-Za-z0-9·]{2,8})(?:放多点|多一点|多些|增加|加多|加一点|加些)", raw)
        if match:
            target = match.group(1).strip("的上里")
        target_text = f"「{target}」" if target else "用户指定食材"
        return (
            f"本次修改必须肉眼可见：在保持「{main_visual}」菜品、标题、版式和整体风格不变的前提下，"
            f"明显增加菜品区域中{target_text}的可见数量/面积/分布；不要只轻微调色或原样重绘。"
        )
    if any(word in raw for word in ("少一点", "少些", "减少", "去掉", "删除")):
        return (
            f"本次修改必须肉眼可见：在保持「{main_visual}」菜品、标题、版式和整体风格不变的前提下，"
            "按用户要求减少或移除指定元素；不要只轻微调色或原样重绘。"
        )
    return (
        f"本次修改必须肉眼可见：保持「{main_visual}」主体、标题、比例和版式关系不变，"
        "只执行用户本条明确修改点；不要原样回传或换成新主题。"
    )


# ═══════════════════════════════════════════════════════════════════════════
# Style system v2.0 (wiki: visual-design-output-plan.md 附录)
# ═══════════════════════════════════════════════════════════════════════════

# ── Placement-context detection (wiki L536-559) ──────────────────────────

def _detect_placement_context(text: str, subject: str) -> str:
    """Detect the placement context from user text.

    Returns one of: "standalone", "grouped", "store", "social".
    Standalone is the default for single-dish posters.
    """
    # Grouped/menu-board wording must win over generic "lightbox" wording.
    # A request like "菜单灯箱/多张菜牌并排" should inherit the surrounding menu
    # system, not jump into a standalone single-dish style just because it
    # contains "灯箱".
    if _contains_any(text, PLACEMENT_GROUPED_HINTS):
        return "grouped"
    if _contains_any(text, PLACEMENT_STANDALONE_HINTS):
        return "standalone"
    if _contains_any(text, PLACEMENT_STORE_HINTS):
        return "store"
    if _contains_any(text, PLACEMENT_SOCIAL_HINTS):
        return "social"
    # Heuristics
    if subject in DISH_HINTS or any(word in text for word in ("单品", "一个菜", "一道菜", "臭豆腐", "小炒肉")):
        return "standalone"
    if any(word in text for word in ("套餐", "组合")):
        return "grouped"
    return "standalone"


# ── Style family selection (wiki L562-608) ───────────────────────────────

def _select_style_family(
    placement: str,
    text: str,
    subject: str,
    *,
    user_style_hint: str = "",
) -> str:
    """Route to a style family based on placement-context, dish type, and user hints.

    Returns one of the four confirmed style family keys:
      "blurred-scene", "green-fresh", "red-bustling", "combo-poster"

    Priority:
      1. User explicit style hint ("用绿色"/"用红色"/"虚化"/"套餐")
      2. Combo hints → combo-poster
      3. Placement-context based routing
    """
    # 1. User explicit style hint
    user_lower = user_style_hint.lower()
    if any(word in user_lower for word in ("虚化", "背景虚化", "blurred")):
        return "blurred-scene"
    if any(word in user_lower for word in ("绿色", "green", "清新")):
        return "green-fresh"
    if any(word in user_lower for word in ("红色", "red", "热闹")):
        return "red-bustling"
    if any(word in user_lower for word in ("套餐", "combo")):
        return "combo-poster"

    # Check text for style hints too
    if _contains_any(text, ["背景虚化", "虚化背景"]):
        return "blurred-scene"
    if _contains_any(text, ["绿色", "绿底", "翠绿"]):
        return "green-fresh"
    if _contains_any(text, ["红色", "红底", "中国红"]):
        return "red-bustling"

    # 2. Combo priority (highest functional priority)
    if _contains_any(text, COMBO_HINTS):
        return "combo-poster"

    # 3. Placement-based routing
    if placement == "standalone":
        # For standalone single-dish posters at airport:
        # Default: blurred-scene (food hero with blurred backdrop)
        # green-fresh also works well for standalone
        return "blurred-scene"
    elif placement == "grouped":
        return "combo-poster"
    elif placement == "store":
        return "green-fresh"
    elif placement == "social":
        return "blurred-scene"

    # Fallback
    return "blurred-scene"


# ── Dish-production-realism section (wiki L611-621) ─────────────────────

def _dish_realism_section(text: str, subject: str) -> str:
    """Generate dish-production-realism hard constraints.

    These constraints prevent the AI from making up portion sizes,
    plate/bowl choices, sauce levels, and plating details.
    Source priority: 门店标准 → 门店实拍 → 过往同类照片.
    """
    lines: list[str] = []

    lines.append("【菜品出品真实性硬约束】")
    lines.append("- 分量、排骨几块、藕片/配菜数量、碗盘大小、汤汁高度、摆盘状态，必须来自门店标准、门店随手实拍或过往同类菜品照片")
    lines.append("- 如果本条任务没有提供这些标准/照片，只能做适度食欲美化，不得凭空扩大分量、换盛器、加不存在的配料或做成与实际出品不一致")

    # Per-dish realism rules
    if "臭豆腐" in subject or "臭豆腐" in text:
        lines.append("- 臭豆腐规格：黑色方块豆腐约6-8块，外脆里嫩裂纹表面")
        lines.append("- 配菜：红色辣椒酱、白色蒜末、绿色香菜碎，撒在豆腐上和碗边")
        lines.append("- 盛器：浅口白瓷碗，汤汁高度不超过豆腐块的1/2，豆腐顶部露出汤面以上")
        lines.append("- 质感：黑色豆腐外皮有裂纹和光泽反光，蒸汽可见")
    elif ("辣椒" in subject and "肉" in subject) or "小炒肉" in text:
        lines.append("- 辣椒小炒肉规格：青红辣椒+薄五花肉片，干香少汤汁")
        lines.append("- 盛器：铁锅或深色陶盘，有锅气感")
    elif "鱼头" in subject or "鱼头" in text:
        lines.append("- 鱼头规格：整只大鱼头，铺满剁椒/黄椒，蒸笼或大瓷盘")
    elif "排骨" in subject or "排骨" in text:
        lines.append("- 排骨规格：小段排骨，红亮酱色，带骨可见")
        lines.append("- 排骨块数、藕片数量和汤汁高度必须按参考/门店标准，不得为显得丰盛自行加量")
    elif "饮品" in subject or "冰柠" in subject or "柠檬" in text:
        lines.append("- 饮品规格：透明玻璃杯，冰块可见，柠檬片/薄荷装饰")
    else:
        lines.append("- 按门店标准出品规格呈现，不得AI自行决定分量/碗盘/汤汁高度/摆盘状态")

    lines.append("- 菜品主体比例应服从实际物料和周边菜牌系列关系；不要为了视觉冲击把菜品放大到不真实")
    lines.append("- 汤汁不淹没主料，食材层次分明")
    lines.append("- 光线：暖色光源从左上方打向菜品，突出食材质感和蒸汽")

    return "\n".join(lines)


# ── Style direction descriptions (wiki L624-646) ─────────────────────────

_STYLE_DIRECTIONS: dict[str, str] = {
    "blurred-scene": (
        "【风格：背景虚化版】\n"
        "- 前景菜品高清锐利，占画面45%-60%，作为绝对视觉焦点\n"
        "- 背景虚化50%-75%，可以是机场航站楼/门店餐区/暗色布景的柔和虚化\n"
        "- 色彩基调：菜品真实色（黑色/红色/绿色保持原色），背景中性深灰或暗木色\n"
        "- 灯光：单束暖光从上方打向菜品，形成自然的暗角（vignette）\n"
        "- 视觉效果：像专业美食摄影，远看菜品跳出画面，近看质感真实\n"
        "- 适合：独立灯箱、单品海报、社媒封面"
    ),
    "green-fresh": (
        "【风格：绿色轻爽版】\n"
        "- 背景以浅绿、翠绿或薄荷绿渐变为主，干净现代\n"
        "- 菜品真实色为主，不套绿色滤镜——红是红、黑是黑、金是金\n"
        "- 红金元素只做品牌小锚点（如标题一抹暗金描边），不铺满\n"
        "- 现代餐厅质感：干净留白，呼吸感强\n"
        "- 适合：单品海报、主KV、轻国潮品牌表达"
    ),
    "red-bustling": (
        "【风格：红色热闹版（克制版）】\n"
        "- 背景以砖红、深红或暗红色调为主，有烟火气但不俗艳\n"
        "- 暖金色标题，大菜压场，画面有热闹氛围但不过度\n"
        "- 严格禁止：大红大金庙会风、祥云/龙纹/凤凰/宫殿堆砌\n"
        "- 品牌线索：火宫殿老字号感通过色调和排版传递，不靠纹样堆\n"
        "- 适合：主KV、品牌海报（不适合单品卖菜海报）"
    ),
    "combo-poster": (
        "【风格：套餐海报版】\n"
        "- 多菜组合呈现，主菜在前占比大，配菜/饮品在后或侧边\n"
        "- 信息效率优先：套餐名、价格、内容一目了然\n"
        "- 背景干净，不抢菜，适合快速决策\n"
        "- 机场快决策信息架构：3秒看懂卖什么、多少钱\n"
        "- 适合：套餐促销、易拉宝、菜单灯箱"
    ),
}


def _style_direction_section(style_family: str) -> str:
    """Return the visual direction text for a given style family."""
    return _STYLE_DIRECTIONS.get(
        style_family,
        _STYLE_DIRECTIONS["blurred-scene"],
    )


def _font_style_section(text: str, asset_type: str, main_visual: str) -> str:
    """Return title typography constraints from the latest wiki style rules."""
    explicit_brush = any(word in text for word in ("毛笔字", "毛笔", "书法", "手写字", "手写标题"))
    is_poster_design = (
        any(word in text for word in ("海报", "立牌", "易拉宝", "灯箱", "菜单屏", "菜牌", "主KV", "封面"))
        or any(word in asset_type for word in ("海报", "立牌", "灯箱", "菜单", "KV", "封面"))
    )
    if not explicit_brush and not is_poster_design:
        return ""

    strength = "硬性要求" if explicit_brush else "海报默认要求"
    return (
        f"【标题字体：{strength}】\n"
        "- 所有海报一级标题默认使用无版权毛笔字/书法字形：有手写笔触、飞白、自然粗细变化和老字号餐饮气质\n"
        "- 页脚、卖点、辅助信息必须跟随一级标题的字形气质，不做系统字体化处理\n"
        "- 不得使用宋体、仿宋、黑体、等线、思源黑体、思源宋体、阿里巴巴普惠体等机械字体观感或默认安全字体基线\n"
        "- 不得模仿方正、汉仪、站酷等商用字体特征；标题要像手写书法字形融入版式\n"
        "- 二级信息可以更简洁，但必须是可商用、无版权风险、与毛笔标题同气质的设计字形，不能像系统字体后贴"
    )


# ═══════════════════════════════════════════════════════════════════════════
# Visual brief builder (updated with style system) — wiki L649+
# ═══════════════════════════════════════════════════════════════════════════

def build_visual_brief_from_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Build a compact Hermes-owned visual brief from a Feishu Image2 payload.

    v2.0: Now includes placement-context detection, style family selection,
    dish-production-realism constraints, and style direction text.
    """
    text = _as_text(payload.get("text"))
    source_files = source_files_from_payload(payload)
    aspect_ratio = _extract_aspect_ratio(text)
    if source_files and not _has_explicit_aspect_hint(text):
        aspect_ratio = _source_aspect_ratio(source_files) or aspect_ratio
    inherited_aspect_ratio = _as_text(payload.get("inherited_aspect_ratio"))
    if inherited_aspect_ratio and not _has_explicit_aspect_hint(text):
        aspect_ratio = inherited_aspect_ratio
    subject = _extract_subject_anchor(text)

    # ── Source image edit / continuation paths (unchanged) ─────────────
    if _is_source_image_edit(payload, text):
        parent_visual = _parent_main_visual(payload)
        main_visual = parent_visual or _source_main_visual(text)
        return {
            "brand": "用户引用图",
            "asset_type": "参考图精修海报",
            "channel": "飞书/Image2 引用图快通道",
            "business_goal": "基于用户引用图片和回复文字完成同主题设计修改",
            "main_visual_object": main_visual,
            "copy": {
                "headline": parent_visual or _extract_headline(text, "沿用参考图里的核心标题/商品名层级"),
                "selling_point": _extract_copy_line(text, "补卖点", "按用户回复的完整修改要求执行，不臆造菜品卖点"),
                "info_line": "保留参考图已有信息位置；不要新增门店/T3/菜品信息",
            },
            "constraints": {
                "aspect_ratio": aspect_ratio,
                "source_image_required": True,
                "must_not": _unique(SOURCE_IMAGE_MUST_NOT),
            },
            "font_style": _font_style_section(text, "参考图精修海报", main_visual),
            "source_edit_mode": True,
            "chatgpt_continuation_mode": bool(payload.get("chatgpt_continuation_mode")),
            "source_files": source_files,
            "source_text": text,
            "parent_main_visual_object": parent_visual,
        }

    if subject and _is_continuation_correction(payload, text, subject):
        return {
            "brand": "同话题 Image2 精修",
            "asset_type": "参考图精修海报",
            "channel": "飞书/Image2 同话题连续精修",
            "business_goal": "在同一 Image2 设计链路里纠正主体漂移并继续精修",
            "main_visual_object": subject,
            "copy": {
                "headline": f"沿用上一版标题层级；主体锁定为{subject}",
                "selling_point": "只按本条反馈收敛，不重写无关卖点",
                "info_line": "保留上一版已有信息和价格区；不要新增门店/T3/菜品信息",
            },
            "constraints": {
                "aspect_ratio": aspect_ratio,
                "source_image_required": False,
                "must_not": _unique(SOURCE_IMAGE_MUST_NOT + ["脱离上一版重新编主题", "新开无上下文生图窗口"]),
            },
            "font_style": _font_style_section(text, "参考图精修海报", subject),
            "source_edit_mode": True,
            "chatgpt_continuation_mode": True,
            "source_files": source_files,
            "source_text": text,
        }

    # ── Default path: new visual generation with style system ──────────
    default_subject = subject or "用户本条需求中的视觉主体"

    # Detect placement context
    placement = _detect_placement_context(text, subject)

    # Select style family
    style_family = _select_style_family(placement, text, subject)

    # Build dish realism section
    dish_realism = _dish_realism_section(text, default_subject)

    # Build style direction
    style_direction = _style_direction_section(style_family)

    return {
        "brand": "火宫殿 T3" if "火宫殿" in text or subject in DISH_HINTS else "用户视觉任务",
        "asset_type": "单品菜品海报" if subject in DISH_HINTS or "菜" in text else "完整海报设计稿",
        "channel": "飞书/Image2 快通道",
        "business_goal": "生成同比例完整海报预览，过视觉 gate 后发送飞书原生图片",
        "main_visual_object": default_subject,
        "placement_context": placement,
        "style_family": style_family,
        "style_direction": style_direction,
        "dish_realism": dish_realism,
        "font_style": _font_style_section(text, "单品菜品海报" if subject in DISH_HINTS or "菜" in text else "完整海报设计稿", default_subject),
        "copy": {
            "headline": _extract_headline(text, default_subject),
            "selling_point": _extract_copy_line(text, "卖点", "突出食欲、产品利益点和本次业务目标"),
            "info_line": "按用户本条需求克制呈现；不要乱写价格、二维码或小字",
        },
        "constraints": {
            "aspect_ratio": aspect_ratio,
            "logo_policy": "reserve_clean_logo_safe_area_only",
            "source_image_required": False,
            "must_not": _unique(["伪Logo", "AI假Logo", "火宫殿字标", "店招", "门头", "二维码", "乱码小字", "多菜混搭"]),
        },
        "source_edit_mode": False,
        "chatgpt_continuation_mode": False,
        "source_files": source_files,
        "source_text": text,
    }


# ═══════════════════════════════════════════════════════════════════════════
# Prompt builders
# ═══════════════════════════════════════════════════════════════════════════

def _subject_lock_line(main_visual: str, *, source_edit_mode: bool) -> str:
    if main_visual and main_visual != "引用图片中的原主体" and not main_visual.startswith("引用图中的"):
        return f"本次必须仍是「{main_visual}」海报/设计；不得改成任何其他菜品、饮品或泛海报主题。"
    if source_edit_mode:
        return "必须忠实保留引用图片中的原主体/产品类别/版式关系，不得改成火宫殿默认菜品海报或无关主题。"
    return "必须围绕本次用户指定主体生成，不得漂移成无关菜品、饮品或泛海报主题。"


def _build_source_edit_prompt(brief: Mapping[str, Any]) -> str:
    copy = _as_mapping(brief.get("copy"))
    constraints = _as_mapping(brief.get("constraints"))
    source_files = list(brief.get("source_files") or [])
    main_visual = _as_text(brief.get("main_visual_object")) or "引用图片中的原主体"
    subject_lock = _subject_lock_line(main_visual, source_edit_mode=True)
    font_style = _as_text(brief.get("font_style"))
    continuation = "继续编辑同一个 Image2/ChatGPT 生图会话，不要新开无上下文任务。\n" if brief.get("chatgpt_continuation_mode") else ""
    edit_visibility = _source_edit_visibility_instruction(_as_text(brief.get("source_text")), main_visual)

    headline = copy.get("headline", "")
    selling = copy.get("selling_point", "")
    info = copy.get("info_line", "")
    copy_parts: list[str] = []
    if headline and not _is_meta_instruction(headline):
        copy_parts.append(f"主标题：「{headline}」")
    elif headline:
        copy_parts.append("主标题：沿用参考图已有标题层级，不要照抄prompt说明文字")
    if selling and not _is_meta_instruction(selling):
        copy_parts.append(f"一句卖点：「{selling}」")
    elif selling:
        copy_parts.append("一句卖点：按用户反馈生成恰当卖点短句")
    if info and not _is_meta_instruction(info):
        copy_parts.append(f"信息线：「{info}」")
    elif info:
        copy_parts.append("信息线：保留参考图信息位置，不放无关文字")
    copy_line = "；".join(copy_parts) if copy_parts else "按参考图已有的文案层级执行"
    return f"""
基于用户引用图片进行 Image2 完整海报精修，比例 {constraints.get('aspect_ratio', '3:4')}。
{continuation}主视觉对象：{main_visual}。
{subject_lock}
用户原始修改要求：{brief.get('source_text', '')}
{edit_visibility}
文案上图要求：{copy_line}。
{font_style}
参考源文件：{_source_file_summary(source_files)}。
只使用当前飞书话题、本条用户需求和引用/上传图片，不得从旧任务或历史会话抓取标题/主体；不要新增火宫殿/T3/机场/门店信息，除非用户在本条需求里明确要求；不得套用默认辣椒小炒肉/火宫殿单品模板。
最终图必须是完整可审阅海报/配图，不是裸底图、局部补丁或等待脚本后期贴字的半成品。
候选图必须先过 subject/freshness/no-logo gate；P0/P1 不准进入飞书发送。
""".strip()


def _build_default_prompt(brief: Mapping[str, Any]) -> str:
    """Build the default image generation prompt, now with style system integration."""
    copy = _as_mapping(brief.get("copy"))
    constraints = _as_mapping(brief.get("constraints"))
    main_visual = _as_text(brief.get("main_visual_object")) or "主视觉对象"
    style_family = _as_text(brief.get("style_family"))
    style_direction = _as_text(brief.get("style_direction"))
    dish_realism = _as_text(brief.get("dish_realism"))
    font_style = _as_text(brief.get("font_style"))
    placement = _as_text(brief.get("placement_context"))

    # Build the prompt sections
    sections: list[str] = []

    sections.append(
        f"用于华卓/火宫殿 T3 营销物料的同比例设计预览，"
        f"比例 {constraints.get('aspect_ratio', '3:4')}。"
    )
    sections.append(
        f"业务归属：{brief.get('brand', '火宫殿 T3')}；"
        f"但这只是内部归属，不要在画面中生成品牌字标或门头。"
    )
    sections.append(
        f"物料类型：{brief.get('asset_type')}；"
        f"投放场景：{placement}；"
        f"业务目标：{brief.get('business_goal')}。"
    )

    # Style direction — the core of v2.0
    if style_direction:
        sections.append(f"\n{style_direction}")

    sections.append(f"\n主视觉对象：{main_visual}。")

    # Dish realism — prevent AI from making up food specs
    if dish_realism:
        sections.append(f"\n{dish_realism}")

    if font_style:
        sections.append(f"\n{font_style}")

    # Copy instructions — only pass through real copy text, never meta-instructions.
    headline = copy.get("headline", "")
    selling = copy.get("selling_point", "")
    info = copy.get("info_line", "")

    copy_parts: list[str] = []
    if headline and not _is_meta_instruction(headline):
        copy_parts.append(f"主标题：「{headline}」")
    elif headline:
        copy_parts.append(f"主标题：根据菜品名生成合适短标题（不要把'{headline}'这行说明写到画面上）")

    if selling and not _is_meta_instruction(selling):
        copy_parts.append(f"一句卖点：「{selling}」")
    elif selling:
        copy_parts.append("一句卖点：生成简短食欲卖点短句（不要照抄prompt里的说明文字）")

    if info and not _is_meta_instruction(info):
        copy_parts.append(f"信息线：「{info}」")
    elif info:
        copy_parts.append("信息线：简洁克制，不放价格/二维码/杂乱小字")

    if copy_parts:
        sections.append(f"\n文案上图要求：{'；'.join(copy_parts)}。")

    # Hard constraints
    sections.append(
        "\n默认不生成 Logo、火宫殿字标、店招、印章或任何伪品牌标识；"
        "只保留自然 Logo 安全区。"
    )
    sections.append(
        "只使用当前飞书话题和本条用户需求，不得从旧任务或历史会话抓取标题/主体。"
    )

    # Style-specific final rules
    if style_family == "blurred-scene":
        sections.append(
            "画面必须：菜品在前景高清锐利，背景柔和虚化，"
            "像专业美食摄影，不是平面设计拼贴。"
        )
    elif style_family == "green-fresh":
        sections.append(
            "画面必须：绿色调背景干净现代，菜品保持真实色，"
            "留白充足，轻国潮识别。"
        )
    elif style_family == "red-bustling":
        sections.append(
            "画面必须：砖红/深红底色有烟火气但不俗艳，"
            "严禁祥云龙纹凤凰宫殿元素堆砌。"
        )
    elif style_family == "combo-poster":
        sections.append(
            "画面必须：多菜阶梯式排列，主菜在前占比最大，"
            "套餐名和价格信息清晰可读。"
        )

    sections.append(
        "\n最终图必须是完整可审阅海报设计稿，"
        "不是裸底图、拼贴图或脚本后期贴字半成品。"
    )
    sections.append(
        "请直接调用图片生成工具生成一张完整图片，不要只输出文字分析、方案说明或制作建议。"
    )

    return "\n".join(sections)


# ═══════════════════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════════════════

def compile_image2_prompt_payload(
    payload: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a Feishu Image2 payload into durable prompt artifacts.

    v2.0: Now includes style_family, placement_context, style_direction,
    and dish_realism in both the brief and the compiled prompt.
    """
    built_brief = dict(brief or build_visual_brief_from_payload(payload))
    source_edit_mode = bool(built_brief.get("source_edit_mode"))
    prompt = (
        _build_source_edit_prompt(built_brief)
        if source_edit_mode
        else _build_default_prompt(built_brief)
    )
    summary = {
        "brand": built_brief.get("brand"),
        "asset_type": built_brief.get("asset_type"),
        "channel": built_brief.get("channel"),
        "main_visual_object": built_brief.get("main_visual_object"),
        "placement_context": built_brief.get("placement_context"),
        "style_family": built_brief.get("style_family"),
        "source_edit_mode": source_edit_mode,
        "chatgpt_continuation_mode": bool(built_brief.get("chatgpt_continuation_mode")),
        "aspect_ratio": _as_mapping(built_brief.get("constraints")).get("aspect_ratio"),
        "font_style": built_brief.get("font_style"),
    }
    return {
        "visual_brief_summary": summary,
        "brief": built_brief,
        "one_shot_design_prompt": prompt,
        "compliance_review_checklist": _unique(
            [
                "候选图必须是 fresh image file，不得是旧图库、reference/wiki/cache/gallery 图片，也不得复制源参考图。",
                "检查主体是否与 visual_brief_summary.main_visual_object 一致；主体漂移是 P1。",
                "检查是否没有 AI 生成 Logo、伪Logo、品牌字标、店招、二维码、乱码小字或乱价。",
                "飞书交付必须发送原生图片本体；路径文本不算交付成功。",
                f"检查风格是否与 summary.style_family（{summary.get('style_family', 'N/A')}）一致；风格漂移是 P0。",
            ]
            + list(_as_mapping(built_brief.get("constraints")).get("must_not") or [])
        ),
        "aesthetic_review_checklist": _unique(
            [
                "是否像完整海报/完整设计稿，而不是裸底图、局部补丁、拼贴或底图+脚本贴字。",
                "主标题、卖点、主体、光影、字体和版式是否融在同一构图里。",
                "所有海报一级标题是否为无版权毛笔字/书法字形，卖点/页脚/辅助信息是否跟随同一字形气质且没有宋体/仿宋/黑体/等线等机械字体观感。",
                "留白、边距、Logo 安全区是否自然，画面是否有呼吸感。",
            ]
        ),
    }
