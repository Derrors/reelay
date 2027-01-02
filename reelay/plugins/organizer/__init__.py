"""媒体库整理：before_save 选存放目录 + after_save 整理入库。

两个 Hook 同名（organizer），共用一个开关与 plugins.organizer 设置：

- ``LibraryRouter``（转存前）：按目录方式（``layout``）决定存进哪个保存目录、其下哪个文件夹——
  二级分类（本目录的 ``category.yaml``，MoviePilot 风格，管理台只读）、按媒体类型（``type_dirs``）或不分类。分类结果的
  第一段与某个保存目录别名同名时转存根目录跟随它，所以必须在转存前决定（去重键含目标 CID）。
- ``Organizer``（转存完成后）：把落地的视频文件按媒体库规范改名、组织目录结构（全在网盘内部，
  不下载到本地），读回核验。网盘操作经存储 Provider 的 ``library()`` 接口（115 或模拟存储）。

执行顺序：before_save(LibraryRouter) → StorageProvider(转存) → after_save(Organizer) → 读回。

稳妥要点（整理有副作用）：
- 集数/季/标题来自 AI 解析，可能出错 → 关键字段不全时**不硬整理**，标 need_manual；
- 每一步先在 ctx 记「整理计划」，Pipeline 持久化后才执行；按文件 ID 读取实际位置续跑；
- 重名冲突策略（plugins.organizer.conflict）：
  - manual（默认）：保留两份文件并转人工，不标记完成；
  - skip：保留库中已有文件，删除本次新转存的文件（进 115 回收站）；
  - suffix：新文件改名为「名称 (2).ext」并存；
  - upgrade（洗版）：按 ``release`` 偏好比较（偏好的字幕 → 清晰度 → HDR → 音轨 → 片源 → 体积，
    与收件箱推荐版本同一套比较），新文件比同一位置的每个旧版本都好才删除它们（进回收站）后入库，否则同 skip。
    删除前先把决定（冲突记录、删除本次文件的记录与轨迹）记进任务并落库，中断后重放不会重复删除、误判或丢记录。
- 同一位置的判断只认命名模板实际会生成的版本差异（见 ``_same_slot``），版本信息只从片名之后读取，分段与花絮不算，
  不按片名前缀猜，宁可认不出也不把别的文件认成同一位置，免得洗版删掉别的作品。

命名模板取自 plugins.organizer.naming（遵循 Jellyfin/Emby 通用 SxxEyy 规范）。

本目录：``settings.py`` 默认设置与校验，``naming.py`` 受限 Jinja2 命名模板，
``category.py`` / ``category.yaml`` 目录方式与二级分类规则。
"""

from __future__ import annotations

import asyncio
import logging
import re

from ...core.contracts import ParsedResource, PipelineContext, StorageBusy
from ...core.io import run_blocking
from ...core.media import (
    episode_of as _episode_of,
    is_extra,
    is_subtitle,
    is_subtitle_entry,
    is_video,
    parse_episodes_in_filename,
    resolution_rank,
    strip_ext,
)
from ...core.registry import register
from ...core.validation import validate_resource
from ...core import release, runtime, tmdb
from .category import DEFAULT_TYPE_DIRS, categories, classify, describe, type_dir
from .naming import EMPTY_VARIABLES, file_info, render_path, sample_values, validate_template
from .settings import DEFAULT_NAMING

log = logging.getLogger("reelay.plugin.organizer")


def _safe(name: str) -> str:
    """清洗成合法目录/文件名片段。"""
    return re.sub(r'[\\/:*?"<>|]', " ", str(name or "")).strip()


def _drive_id(value) -> int | str:
    """兼容数字 ID 网盘（115 / dryrun 用 int）与字符串 ID 网盘（Google Drive / 夸克等用 str）。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value)
    return int(text) if text.isdecimal() else text


def _ext_of(filename: str, default: str = "mp4") -> str:
    m = re.search(r"\.([A-Za-z0-9]{1,5})$", filename or "")
    return m.group(1) if m else default


def _layout() -> tuple[str, dict]:
    """当前作用域的（目录方式, 媒体类型文件夹）。"""
    organizer = runtime.get("plugins.organizer", {}) or {}
    return organizer.get("layout", "category"), organizer.get("type_dirs") or DEFAULT_TYPE_DIRS


def route(p, source_rule: dict, *, current: str | None = None, pinned: str | None = None) -> dict:
    """按当前作用域的配置算出目标目录，不修改任务。

    返回 alias（None 表示沿用任务/来源目录）、category_path / relative_category（保存目录下的子目录）
    与写入轨迹的 note。人工指定的目录（pinned）与分类结果不一致时直接存进该目录、不套用分类子目录：
    两者不一致通常说明分类本身就不对。
    """
    if pinned:
        auto = route(p, source_rule)
        if pinned == (auto["alias"] or source_rule.get("save_to") or "默认"):
            return auto
        return {"alias": pinned, "category_path": None, "relative_category": "",
                "note": f"手动指定目录「{pinned}」，不套用分类子目录"}
    result = {"alias": None, "category_path": None, "relative_category": "", "note": None}
    layout, type_dirs = _layout()
    if layout == "none":
        return result
    if layout == "category":
        selected = classify(categories(), p.media_type, p.genre_ids, p.origin_country, p.year) if p else None
        note = f"二级分类命中「{selected}」"
    else:
        selected = type_dir(type_dirs, p.media_type, p.genre_ids) if p else None
        note = f"按媒体类型归入「{selected}」"
    if selected:
        root, _, rest = selected.partition("/")
        # 第一段是某个保存目录的别名时，转存根目录跟随它；否则保留来源指定目录，
        # 整理时在其下创建完整路径。
        if root in (runtime.get("save_dirs", {}) or {}):
            return {**result, "alias": root, "category_path": selected, "relative_category": rest, "note": note}
        return {**result, "alias": current, "category_path": selected, "relative_category": selected, "note": note}
    alias = current or source_rule.get("save_to") or "默认"
    missing = "二级分类元数据" if layout == "category" else "可识别的媒体类型"
    return {**result, "alias": alias, "note": f"无{missing}，用根目录「{alias}」"}


def _episodic(p) -> bool:
    return p.media_type == "tv" or bool(p.episodes)


def _template(p) -> tuple[str, str]:
    """当前作用域的（命名模板, 名称）：剧集或电影。"""
    naming = runtime.get("plugins.organizer.naming", {}) or {}
    kind = "tv" if _episodic(p) else "movie"
    return naming.get(kind, DEFAULT_NAMING[kind]), f"{'剧集' if kind == 'tv' else '电影'}命名模板"


def _file_values(p, name: str, mapping: dict[str, tuple]) -> dict:
    """一个落地文件代入命名模板的变量。剧集的季集取转存清单里的（mapping），没有时从文件名识别，并核对识别结果。"""
    if not _episodic(p):
        return _naming_values(p, name, _ext_of(name), None, None)
    detected_season, episode = mapping.get(name) or _episode_of(name)
    if episode is None:
        raise ValueError(f"无法从文件名识别集号：{name}")
    if p.episodes and episode not in p.episodes:
        raise ValueError(f"文件集号 E{episode:02d} 不在已识别集数中：{name}")
    season = detected_season if detected_season is not None else (p.season if p.season is not None else 1)
    if p.season is not None and season != p.season:
        raise ValueError(f"文件季号与识别结果不一致：{name}")
    return _naming_values(p, name, _ext_of(name), season, episode)


def _manifest_mapping(ctx: PipelineContext) -> dict[str, tuple]:
    """转存清单里每个文件的（季, 集）：已经过校验（含转人工前 AI 补出、经规则校验的季集），整理沿用它。"""
    manifest = ctx.ns("storage").get("manifest") or {}
    return {
        f["name"]: (f.get("season"), f["episode"])
        for f in manifest.get("files", [])
        if not is_subtitle_entry(f) and f.get("name") and type(f.get("episode")) is int
    }


def _manifest_subtitle_pairs(ctx: PipelineContext) -> dict[str, str]:
    """转存清单里伴随字幕文件名 → 配对视频文件名的映射。"""
    manifest = ctx.ns("storage").get("manifest") or {}
    return {
        f["name"]: f["paired_video"]
        for f in manifest.get("files", [])
        if is_subtitle_entry(f) and f.get("name") and f.get("paired_video")
    }


def _manifest_subtitle_partners(ctx: PipelineContext) -> dict[str, str]:
    """转存清单里成对 .idx/.sub 图形字幕文件名 → 另一半文件名的映射。"""
    manifest = ctx.ns("storage").get("manifest") or {}
    return {
        f["name"]: f["vobsub_partner"]
        for f in manifest.get("files", [])
        if is_subtitle_entry(f) and f.get("name") and f.get("vobsub_partner")
    }


_SUB_STEM_BOUNDARY = frozenset({".", "_", "-", " ", "[", "("})
_SUB_MULTIPART_RE = re.compile(
    r"(?i)(?<![a-z0-9])(cd|disc|disk|part|pt)[ ._\-]*0*(\d+)(?![0-9])|([上下][部集])"
)
_SUB_LOCALE_CANON = {
    "zh-hans": "zh-Hans", "zh_hans": "zh-Hans",
    "zh-hant": "zh-Hant", "zh_hant": "zh-Hant",
    "zh-cn": "zh-CN", "zh_cn": "zh-CN",
    "zh-tw": "zh-TW", "zh_tw": "zh-TW",
    "zh-hk": "zh-HK", "zh_hk": "zh-HK",
    "zh-sg": "zh-SG", "zh_sg": "zh-SG",
    "english": "eng", "chinese": "zh",
    "simplified": "chs", "traditional": "cht",
    "japanese": "jpn", "korean": "kor",
}
_SUB_MODIFIER_TAGS = frozenset({"特效", "sdh", "forced", "default"})
_SUB_TAG_RE = re.compile(
    r"(?i)"
    r"(?<![A-Za-z0-9])("
    r"zh[-_](?:hans|hant|cn|tw|hk|sg)"
    r"|(?:chs|cht|sc|tc)[&_](?:eng|en|jpn|jp|ja)"
    r"|jpsc|jptc|scjp|tcjp"
    r"|chs|cht|zho|chi|zh|sc|tc|eng|en|jpn|ja|jp|kor|ko|yue|cmn"
    r"|simplified|traditional|chinese|english|japanese|korean"
    r"|forced|default|sdh"
    r")(?![A-Za-z0-9])"
    r"|(简英双语|繁英双语|简日双语|繁日双语|中英双语|中日双语|中韩双语"
    r"|简繁英|简繁日|简繁|简体中文|繁体中文"
    r"|简英|繁英|简日|繁日|中英|中日|中韩|简中|繁中"
    r"|简体|繁体|双语|中字|中文|英文|英语|日文|日语|韩文|韩语|特效)"
)


def _sub_multipart_tag(name: str) -> str | None:
    tags: set[str] = set()
    for match in _SUB_MULTIPART_RE.finditer(strip_ext(name or "")):
        if match.group(3):
            tags.add(match.group(3))
        else:
            kind = match.group(1).lower()
            if kind == "disk":
                kind = "disc"
            elif kind == "pt":
                kind = "part"
            tags.add(f"{kind}{int(match.group(2))}")
    return next(iter(tags)) if len(tags) == 1 else None


def _sub_stem_tail(video_name: str, sub_name: str) -> str | None:
    """若字幕去扩展名后以视频 stem 开头且紧跟结尾或分隔符，返回其后的原始尾部；否则返回 None。"""
    v_stem = strip_ext(video_name or "")
    s_stem = strip_ext(sub_name or "")
    if not v_stem or len(s_stem) < len(v_stem):
        return None
    if not s_stem.casefold().startswith(v_stem.casefold()):
        return None
    tail = s_stem[len(v_stem):]
    if not tail or tail[0] in _SUB_STEM_BOUNDARY:
        return tail
    return None


def _normalize_subtitle_tail(raw_tail: str) -> str:
    """将原字幕位于视频 stem 之后的尾部规范化为 Jellyfin/Emby 风格（以 '.' 开头或空串）。"""
    tail = _safe(raw_tail).strip(" ._-")
    if not tail:
        return ""
    tail = re.sub(r"[\[\(【（]\s*([^\]\)】）]+?)\s*[\]\)】）]", r".\1.", tail)
    tail = re.sub(r"\s+", " ", tail)
    tail = re.sub(r"\s*\.\s*", ".", tail)
    tail = re.sub(r"\.\s*[-_]\s*\.", ".", tail)
    tail = re.sub(r"\.{2,}", ".", tail)
    tail = tail.strip(" ._-")
    return f".{tail}" if tail else ""


def _extract_subtitle_tags(sub_name: str) -> str:
    """从字幕文件名提取常见语言、双语与特效/forced/default 标签，规范拼为 '.标签'；无显著标签时返回空串。"""
    stem = strip_ext(sub_name or "")
    langs: list[str] = []
    mods: list[str] = []
    seen: set[str] = set()
    for match in _SUB_TAG_RE.finditer(stem):
        raw = match.group(1) or match.group(2)
        if not raw:
            continue
        low = raw.lower()
        tag = _SUB_LOCALE_CANON.get(low, low if match.group(1) else raw)
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        if key in _SUB_MODIFIER_TAGS:
            mods.append(tag)
        else:
            langs.append(tag)
    ordered = [*langs, *mods]
    return "." + ".".join(ordered) if ordered else ""


def _subtitle_base_suffix(video_src_name: str, sub_src_name: str) -> str:
    raw_tail = _sub_stem_tail(video_src_name, sub_src_name)
    if raw_tail is not None:
        return _normalize_subtitle_tail(raw_tail)
    return _extract_subtitle_tags(sub_src_name)


def _fit_subtitle_suffix(video_target_stem: str, suffix: str, sub_ext: str, sub_name: str) -> str:
    if len(f"{video_target_stem}{suffix}.{sub_ext}".encode("utf-8")) <= 255:
        return suffix
    fallback = _extract_subtitle_tags(sub_name)
    if len(f"{video_target_stem}{fallback}.{sub_ext}".encode("utf-8")) <= 255:
        return fallback
    return ""


def _retarget_subtitle_name(item: dict, orig_video_name: str, new_video_name: str) -> str:
    """配对主视频改名（如 suffix 加 ' (2)'）后，同步替换伴随字幕的片名前缀。"""
    new_stem = strip_ext(new_video_name)
    if "subtitle_suffix" in item:
        sub_ext = _ext_of(item.get("target_name", ""), default=_ext_of(item.get("src_name", ""), default="srt")).lower()
        return f"{new_stem}{item['subtitle_suffix']}.{sub_ext}"
    orig_stem = strip_ext(orig_video_name)
    cur_target = item.get("target_name") or ""
    if orig_stem and cur_target.startswith(orig_stem):
        return new_stem + cur_target[len(orig_stem):]
    return cur_target


def _match_subtitle_to_video(
    p,
    sub: dict,
    video_plan: list[dict],
    by_src_id: dict[str, dict],
    by_src_name: dict[str, dict],
    by_src_name_cf: dict[str, dict],
    mapping: dict[str, tuple],
    subtitle_pairs: dict[str, str],
) -> dict | None:
    """将落地字幕关联到同批已规划的主视频（显式 paired_video 优先；显式配对主视频未落地时绝不回退乱绑）。"""
    has_explicit_pair = False
    if sub.get("paired_video_id") is not None:
        has_explicit_pair = True
        hit = by_src_id.get(str(sub["paired_video_id"]))
        if hit is not None:
            return hit
    sub_name = sub.get("name", "")
    paired_name = sub.get("paired_video") or subtitle_pairs.get(sub_name)
    if paired_name:
        has_explicit_pair = True
        hit = by_src_name.get(paired_name) or by_src_name_cf.get(paired_name.casefold())
        if hit is not None:
            return hit
    if has_explicit_pair:
        return None

    # 回退 1：stem 前缀精确匹配（取最长匹配视频 stem）
    best_stem: tuple[int, dict, str] | None = None
    for v in video_plan:
        tail = _sub_stem_tail(v["src_name"], sub_name)
        if tail is None:
            continue
        score = len(strip_ext(v["src_name"]))
        if best_stem is None or score > best_stem[0]:
            best_stem = (score, v, tail)
    if best_stem is not None:
        _, matched_v, tail = best_stem
        return None if is_extra(tail) else matched_v

    if is_extra(sub_name):
        return None

    # 回退 2：剧集按单集 (season, episode) 唯一匹配
    if _episodic(p):
        multi, has_unparsed = parse_episodes_in_filename(sub_name)
        if has_unparsed or len(multi) > 1:
            return None
        sub_s, sub_e = _episode_of(sub_name)
        if sub_e is None:
            return None
        hits: list[dict] = []
        default_s = p.season if p.season is not None else 1
        video_seasons: set[int] = set()
        for v in video_plan:
            vs, ve = mapping.get(v["src_name"]) or _episode_of(v["src_name"])
            eff_s = int(vs if vs is not None else default_s)
            video_seasons.add(eff_s)
            if ve == sub_e and (sub_s is None or eff_s == sub_s):
                hits.append(v)
        if sub_s is None and len(video_seasons) > 1:
            return None
        return hits[0] if len(hits) == 1 else None

    # 回退 3：电影按明确分段标记或单文件非分段正片匹配
    sub_multi, sub_unparsed = parse_episodes_in_filename(sub_name)
    if sub_unparsed or sub_multi or _episode_of(sub_name)[1] is not None:
        return None
    sub_mp = _sub_multipart_tag(sub_name)
    if sub_mp is not None:
        mp_hits = [v for v in video_plan if _sub_multipart_tag(v["src_name"]) == sub_mp]
        return mp_hits[0] if len(mp_hits) == 1 else None
    if len(video_plan) == 1 and _sub_multipart_tag(video_plan[0]["src_name"]) is None:
        return video_plan[0]
    return None


def build_plan(p, landed: list[dict], category_path: str = "",
               mapping: dict[str, tuple] | None = None,
               subtitle_pairs: dict[str, str] | None = None,
               subtitle_partners: dict[str, str] | None = None) -> list[dict]:
    """按命名模板生成整理计划：每个落地正片视频及其伴随外挂字幕的目标目录与文件名（相对保存目录）。

    伴随字幕遵循 Jellyfin/Emby 规范紧随配对主视频输出，确保执行时主视频优先处理、字幕可协同跟进冲突结果。
    配对主视频缺失或成对 .idx/.sub 图形字幕残缺的孤立字幕不进入媒体库整理计划。
    """
    template, label = _template(p)
    effective_mapping = mapping or {}
    video_plan: list[dict] = []
    videos = [x for x in landed if not x.get("is_dir") and not is_subtitle_entry(x)]
    subtitles = [x for x in landed if not x.get("is_dir") and is_subtitle_entry(x)]
    for f in videos:
        rel = render_path(template, _file_values(p, f.get("name", ""), effective_mapping), label=label)
        if category_path:
            rel = category_path.strip("/") + "/" + rel
        parts = rel.split("/")
        video_plan.append({
            "src_id": f["id"], "src_name": f.get("name", ""),
            "size": f.get("size"), "sha1": f.get("sha1"),
            "target_dir": "/".join(parts[:-1]), "target_name": parts[-1],
        })
    if len({(x["target_dir"], x["target_name"]) for x in video_plan}) != len(video_plan):
        raise ValueError("整理计划中的多个文件具有相同目标名称")
    video_plan.sort(key=lambda item: item["target_name"])
    if not subtitles or not video_plan:
        return video_plan

    by_src_id = {str(v["src_id"]): v for v in video_plan}
    by_src_name = {v["src_name"]: v for v in video_plan}
    by_src_name_cf = {v["src_name"].casefold(): v for v in video_plan}
    effective_sub_pairs = subtitle_pairs or {}
    effective_sub_partners = subtitle_partners or {}

    subs_by_video: dict[str, list[dict]] = {str(v["src_id"]): [] for v in video_plan}
    for sub in subtitles:
        matched = _match_subtitle_to_video(
            p, sub, video_plan, by_src_id, by_src_name, by_src_name_cf, effective_mapping, effective_sub_pairs,
        )
        if matched is not None:
            subs_by_video[str(matched["src_id"])].append(sub)

    used_targets: set[tuple[str, str]] = {(v["target_dir"], v["target_name"].casefold()) for v in video_plan}
    plan: list[dict] = []

    for v in video_plan:
        plan.append(v)
        v_id_str = str(v["src_id"])
        raw_vid_subs = sorted(subs_by_video.get(v_id_str) or (), key=lambda x: x.get("name", ""))
        if not raw_vid_subs:
            continue
        sub_names_cf = {str(s.get("name") or "").casefold() for s in raw_vid_subs}
        sub_stems_by_ext: dict[str, set[str]] = {"idx": set(), "sub": set()}
        for s in raw_vid_subs:
            ext = _ext_of(s.get("name", ""), default="").lower()
            if ext in sub_stems_by_ext:
                sub_stems_by_ext[ext].add(strip_ext(s.get("name", "")).casefold())
        vid_subs: list[dict] = []
        for s in raw_vid_subs:
            s_name = s.get("name", "")
            partner = s.get("vobsub_partner") or effective_sub_partners.get(s_name)
            if partner and partner.casefold() not in sub_names_cf:
                continue  # 成对接收的 .idx/.sub 缺失另一半，不移入媒体库
            if (
                _ext_of(s_name, default="").lower() == "idx"
                and strip_ext(s_name).casefold() not in sub_stems_by_ext["sub"]
            ):
                continue  # 孤立 .idx 索引文件无配套 .sub，不移入媒体库
            vid_subs.append(s)
        if not vid_subs:
            continue
        target_dir = v["target_dir"]
        v_target_stem = strip_ext(v["target_name"])

        # 同一配对视频下，同原始 stem 的 .idx 与 .sub 图形字幕保持相同目标前缀
        vobsub_groups: dict[str, dict[str, list[int]]] = {}
        for idx_pos, sub in enumerate(vid_subs):
            ext = _ext_of(sub.get("name", ""), default="srt").lower()
            if ext in ("idx", "sub"):
                skey = strip_ext(sub.get("name", "")).casefold()
                vobsub_groups.setdefault(skey, {"idx": [], "sub": []})[ext].append(idx_pos)
        atomic_partner: dict[int, int] = {}
        for buckets in vobsub_groups.values():
            if buckets["idx"] and buckets["sub"]:
                p_idx, p_sub = buckets["idx"][0], buckets["sub"][0]
                atomic_partner[p_idx] = p_sub
                atomic_partner[p_sub] = p_idx

        handled: set[int] = set()
        sub_items: list[dict] = []

        for pos, sub in enumerate(vid_subs):
            if pos in handled:
                continue
            sub_name = sub.get("name", "")
            sub_ext = _ext_of(sub_name, default="srt").lower()
            raw_suffix = _subtitle_base_suffix(v["src_name"], sub_name)
            base_suffix = _fit_subtitle_suffix(v_target_stem, raw_suffix, sub_ext, sub_name)

            if pos in atomic_partner:
                other_pos = atomic_partner[pos]
                handled.add(pos)
                handled.add(other_pos)
                other_sub = vid_subs[other_pos]
                other_name = other_sub.get("name", "")
                other_ext = _ext_of(other_name, default="srt").lower()
                n = 1
                while True:
                    try_suffix = base_suffix if n == 1 else f"{base_suffix}.{n}"
                    cand_a = f"{v_target_stem}{try_suffix}.{sub_ext}"
                    cand_b = f"{v_target_stem}{try_suffix}.{other_ext}"
                    if (
                        (target_dir, cand_a.casefold()) not in used_targets
                        and (target_dir, cand_b.casefold()) not in used_targets
                    ):
                        break
                    n += 1
                used_targets.add((target_dir, cand_a.casefold()))
                used_targets.add((target_dir, cand_b.casefold()))
                for entry_sub, entry_name, cand_name in ((sub, sub_name, cand_a), (other_sub, other_name, cand_b)):
                    sub_items.append({
                        "src_id": entry_sub["id"],
                        "src_name": entry_name,
                        "size": entry_sub.get("size"),
                        "sha1": entry_sub.get("sha1"),
                        "target_dir": target_dir,
                        "target_name": cand_name,
                        "kind": "subtitle",
                        "paired_src_id": v_id_str,
                        "subtitle_suffix": try_suffix,
                    })
                continue

            handled.add(pos)
            n = 1
            while True:
                try_suffix = base_suffix if n == 1 else f"{base_suffix}.{n}"
                cand = f"{v_target_stem}{try_suffix}.{sub_ext}"
                if (target_dir, cand.casefold()) not in used_targets:
                    break
                n += 1
            used_targets.add((target_dir, cand.casefold()))
            sub_items.append({
                "src_id": sub["id"],
                "src_name": sub_name,
                "size": sub.get("size"),
                "sha1": sub.get("sha1"),
                "target_dir": target_dir,
                "target_name": cand,
                "kind": "subtitle",
                "paired_src_id": v_id_str,
                "subtitle_suffix": try_suffix,
            })

        sub_items.sort(key=lambda item: item["target_name"])
        plan.extend(sub_items)

    return plan


def _naming_values(p, name: str, ext: str, season: int | None, episode: int | None) -> dict:
    """命名模板的变量，名称与含义同 MoviePilot；电影的季集为空字符串。"""
    stem = strip_ext(name)
    en_name = _title_before_markers(re.sub(r"^\s*[\[【][^\]】]+[\]】]", "", stem))
    tv = episode is not None
    return {
        **{key: "" for key in EMPTY_VARIABLES},
        # 清晰度、编码、片源等以每个文件自己的文件名为准；文件名里没有清晰度时用识别结果
        **{key: _safe(value) for key, value in file_info(name, p.resolution).items()},
        "title": _safe(p.title), "original_title": _safe(p.raw_fields.get("original_title") or p.title),
        "name": _safe(_guess_title(stem) or p.title), "en_name": "" if _CJK.search(en_name) else _safe(en_name),
        "year": str(p.year or ""), "tmdbid": str(p.raw_fields.get("tmdbid") or ""),
        "season": season if tv else "", "episode": episode if tv else "",
        "season_episode": f"S{season:02d}E{episode:02d}" if tv else "",
        "fileExt": f".{ext}", "original_name": name,
    }


_YEAR = re.compile(r"(?<![0-9])(19[0-9]{2}|20[0-9]{2})(?![0-9])")
_CJK = re.compile(r"[\u4e00-\u9fff]")


def _guess_title(stem: str) -> str:
    bracket = re.match(r"^\s*[\[【]([^\]】]+)[\]】]", stem)
    rest = _title_before_markers(stem[bracket.end():] if bracket else stem)
    # 开头方括号：后面还有中文片名时它是字幕组标签，否则（后面是英文名）它就是中文片名
    if bracket and _CJK.search(bracket.group(1)) and not _CJK.search(rest):
        return bracket.group(1).strip()
    return rest


def _title_before_markers(stem: str) -> str:
    cut = re.search(r"(?i)(?<![A-Za-z0-9])(?:S\d{1,2}[ ._-]*E\d{1,4}|S\d{1,2}|E\d{1,4}|19\d{2}|20\d{2}|"
                    r"2160p|1080p|720p|4k)(?![A-Za-z0-9])|第\s*\d+\s*[集话話季]", stem)
    title = stem[:cut.start()] if cut else stem
    return re.sub(r"[._]+", " ", title).strip(" -[]【】")


def guess_from_names(names: list[str]) -> dict:
    """从文件名猜片名、年份、季与集：开头方括号里的中文名优先，否则取年份 / 季集之前的部分。"""
    if not names:
        return {"title": "", "year": None, "media_type": None, "season": None, "episodes": []}
    stem = strip_ext(names[0])
    year = _YEAR.search(re.sub(r"(?i)\d{3,4}[pi]", "", stem))
    pairs = [_episode_of(name) for name in names]
    episodes = sorted({ep for _, ep in pairs if ep is not None})
    seasons = {season for season, ep in pairs if ep is not None and season is not None}
    return {"title": _guess_title(stem), "year": int(year.group(1)) if year else None,
            "media_type": "tv" if episodes else "movie",
            "season": seasons.pop() if len(seasons) == 1 else (1 if episodes and not seasons else None),
            "episodes": episodes}


# 同一位置（同一部电影 / 同一集）的不同版本，命名时只差这些变量：清晰度、编码、音轨、片源、特效与扩展名，
# 取值都来自固定的写法表。不含：分段（part，CD1 与 CD2 是不同的位置）；发布组（releaseGroup，取的是末尾任意
# 「-词」，认不出「-CD2」「-Trailer」「-Extended」这类不是发布组的后缀，拿它判定同一位置会在洗版时删错文件）。
_VERSION_VARIABLES = ("videoFormat", "videoCodec", "audioCodec", "resourceType", "effect", "edition", "fileExt")


def _same_slot(template: str, values: dict, existing: dict) -> bool:
    """库里的这个文件是不是本次文件（命名变量 values）的同一个位置的另一个版本。宁可认不出（两份都保留），
    也不能把别的文件认成同一位置（洗版、覆盖时会删掉它）。

    文件名带清晰度、编码等信息后，同一集的两个版本名字不同，不能只看是否同名。做法：

    1. 把版本变量都清空后用同一个模板渲染出「片名部分」（如「Opus (2025)」「剧 - S01E02 - 第 2 集」），
       它的文件名必须以此开头；版本信息只从这之后的部分读取，片名里的词（如电影《Opus》）不会被当成音轨；
    2. 之后的部分是花絮、预告等，或又出现了分段（CD2、Part 2）时，不是同一位置（本次的分段在片名部分里）；
    3. 把读出的版本信息代入本次文件的命名变量再渲染一次，结果与它的位置和名称完全一致才算。清晰度写法不标准
       （如「原盘」，读不出来）时，再用本次文件的清晰度试一次：只有它的名字恰好就是这样渲染出来的才算。

    只认模板实际会生成的版本差异，不按片名前缀猜（平铺模板下「Alien」不会把「Aliens (1986)」当成同一部）。
    以前按别的模板命名的文件认不出来，按不同的文件保留。
    """
    name = existing.get("name") or ""
    if existing.get("is_dir") or not is_video(name):
        return False
    try:
        ours_dir, _, _ = render_path(template, values).rpartition("/")
        bare = render_path(template, {**values, **{key: "" for key in _VERSION_VARIABLES}}).rpartition("/")[2]
    except ValueError:
        return False
    if not name.startswith(bare):
        return False
    rest = name[len(bare):]
    info = file_info(rest)
    if is_extra(rest) or info["part"]:
        return False  # 本次的分段已在片名部分里（part 不是版本变量）；之后再出现分段说明是另一段
    theirs = {**values, **{key: _safe(info[key]) for key in _VERSION_VARIABLES if key in info},
              "fileExt": f".{_ext_of(name)}"}
    expected = f"{ours_dir}/{name}" if ours_dir else name
    tries = [theirs] if theirs["videoFormat"] else [theirs, {**theirs, "videoFormat": values.get("videoFormat", "")}]
    try:
        return any(render_path(template, attempt) == expected for attempt in tries)
    except ValueError:
        return False


def _version(entry: dict) -> dict:
    """库中文件的版本（与本次文件的 candidate 同形，供 release.compare）：清晰度与版本信息从文件名识别，体积取网盘列表。"""
    name = entry.get("name")
    return {"rank": resolution_rank(name), "release": release.from_text(name), "size": entry.get("size")}


class _MediaLibrary:
    """两个挂载点共用名称：一个开关、一份 plugins.organizer 设置，管理台里是一张卡片。"""
    name = "organizer"
    ui_label = "媒体库整理"
    ui_description = ("转存前按目录方式（二级分类 / 按媒体类型 / 不分类）选定存放位置，"
                      "转存后按命名模板建目录、改名、移动，并读回核验。")
    ui_config_type = "media_library"
    # 管理台设置编辑器调用的动作（POST /api/extensions/organizer/actions/<名>）
    ui_actions = ("preview_naming", "category_rules", "preview_plan", "parse_names")
    # 整理要用存储 Provider 的网盘接口（见 contracts.StorageProvider）；没有它的存储不能开启整理
    requires_storage = ("library",)

    def preview_naming(self, payload: dict) -> dict:
        """用示例影片渲染命名模板，返回整理后的相对路径；模板不安全或无效时抛 ValueError。"""
        kind = payload.get("kind", "movie")
        if kind not in ("movie", "tv"):
            raise ValueError("kind 必须为 movie 或 tv")
        label = f"{kind}命名模板"
        validate_template(payload.get("template"), label)
        return {"path": render_path(payload["template"], sample_values(kind), label=label)}

    def category_rules(self, payload: dict) -> dict:
        """二级分类规则（category.yaml）的只读展示：按文件顺序，条件值附中文名。"""
        return {"media": describe(categories())}

    def preview_plan(self, payload: dict) -> dict:
        """整理效果预览：算出一组文件名整理后的位置（不碰网盘）。

        naming 是设置页里还没保存的命名模板（{movie, tv}），省略时用已保存的。
        """
        landed = payload.get("landed", [])
        if not isinstance(landed, list) or any(not isinstance(f, dict) for f in landed):
            raise ValueError("landed 必须是文件对象数组")
        resource = ParsedResource(**validate_resource(payload.get("parsed")))
        naming = payload.get("naming")
        if naming is None:
            return {"items": build_plan(resource, landed)}
        if not isinstance(naming, dict) or set(naming) - {"movie", "tv"}:
            raise ValueError("naming 只能包含 movie 与 tv 模板")
        for kind, template in naming.items():
            validate_template(template, f"{kind}命名模板")
        cfg = runtime.get_config()
        draft = {**cfg, "plugins": {**cfg.get("plugins", {}), "organizer": {
            **(cfg.get("plugins", {}).get("organizer") or {}),
            "naming": {**(runtime.get("plugins.organizer.naming", {}) or {}), **naming}}}}
        with runtime.scope(draft):
            return {"items": build_plan(resource, landed)}

    async def parse_names(self, payload: dict) -> dict:
        """「预览整理效果」：从贴进来的文件名识别片名、年份、季与集，用来预填表单。

        和真实整理一样以 TMDB 为准：配了 TMDB key 时用文件名里的片名（中文名、英文名依次）去搜，
        可信匹配时换成规范片名、年份与 tmdbid；tmdb 字段说明结果来源。
        """
        names = payload.get("names", [])
        if not isinstance(names, list) or any(type(n) is not str for n in names):
            raise ValueError("names 必须是文件名数组")
        names = [n.strip() for n in names if n.strip()]
        guess = {**guess_from_names(names), "tmdbid": None, "tmdb": "unconfigured"}
        if not names or not guess["title"] or not tmdb.api_key():
            return guess
        stem = strip_ext(names[0])
        en_name = _title_before_markers(re.sub(r"^\s*[\[【][^\]】]+[\]】]", "", stem))
        queries = list(dict.fromkeys(q for q in (guess["title"], en_name) if q))
        kinds = ["tv"] if guess["episodes"] else ["movie", "tv"]
        language, timeout = runtime.get("tmdb.language", "zh-CN"), runtime.get("tmdb.timeout", 10)

        def lookup(kind: str, query: str) -> dict | None:
            hit, _ = tmdb.best_match(kind, query, guess["year"], language=language, timeout=timeout)
            if hit or _CJK.search(query) or language.lower().startswith("en"):
                return hit
            # 英文文件名：按所设语言搜到的是译名，比不上英文名；用英文结果确定条目，再取所设语言的片名
            hit, _ = tmdb.best_match(kind, query, guess["year"], language="en-US", timeout=timeout)
            if not hit:
                return None
            local = [c for c in tmdb.search(kind, query, guess["year"], language=language, timeout=timeout)
                     if c.get("id") == hit.get("id")]
            return {**hit, **(local[0] if local else {})}

        try:
            for query in queries:
                for kind in kinds:
                    hit = await asyncio.to_thread(lookup, kind, query)
                    if hit:
                        return {**guess, "title": hit.get("title") or hit.get("name") or guess["title"],
                                "year": tmdb.candidate_year(hit) or guess["year"], "media_type": kind,
                                "tmdbid": hit.get("id"), "tmdb": "matched"}
        except Exception as exc:
            log.warning("命名预览查询 TMDB 失败：%s", exc)
            return {**guess, "tmdb": "failed"}
        return {**guess, "tmdb": "unmatched"}


@register(kind="hook", stage="before_save", order=10)
class LibraryRouter(_MediaLibrary):
    stage = "before_save"
    order = 10

    async def run(self, ctx: PipelineContext) -> bool:
        ns = ctx.ns("library")
        target = route(ctx.parsed, ctx.source_rule, current=ctx.save_dir_alias, pinned=ns.get("pinned"))
        if target["alias"]:
            ctx.save_dir_alias = target["alias"]
        ns.pop("category_path", None)
        ns.pop("relative_category", None)
        if target["category_path"]:
            ns["category_path"] = target["category_path"]
            ns["relative_category"] = target["relative_category"]
        # 等待同一集的其他任务时每轮都会重新路由，结果不变就不再写轨迹
        if target["note"] and target["note"] != ns.get("note"):
            ctx.log(target["note"])
        ns["note"] = target["note"]
        return True

    def preview(self, ctx: PipelineContext) -> str:
        """待审批任务不改目录时将存入的位置，如「剧集/国产剧集」。"""
        target = route(ctx.parsed, ctx.source_rule)
        alias = target["alias"] or ctx.source_rule.get("save_to") or "默认"
        return f"{alias}/{target['relative_category']}" if target["relative_category"] else alias


@register(kind="hook", stage="after_save", order=20)
class Organizer(_MediaLibrary):
    stage = "after_save"
    order = 20

    async def prepare(self, ctx: PipelineContext) -> None:
        """Pipeline 在执行前持久化此计划；恢复沿同一组文件 ID 续跑。重新整理时内核会先清掉旧计划。"""
        ns = ctx.ns("organize")
        relative_category = ctx.ns("library").get("relative_category", "")
        if (ns.get("plan") and ns.get("base_cid") == ctx.save_dir_cid
                and ns.get("relative_category", "") == relative_category):
            return
        problem = self._validate(ctx.parsed) if ctx.parsed else "缺识别结果"
        if problem:
            raise ValueError(problem)
        landed = ctx.ns("storage").get("landed") or []
        if not landed:
            raise ValueError("缺少已核验的落地文件")
        ns["plan"] = build_plan(
            ctx.parsed, landed, relative_category, _manifest_mapping(ctx),
            subtitle_pairs=_manifest_subtitle_pairs(ctx),
            subtitle_partners=_manifest_subtitle_partners(ctx),
        )
        ns["base_cid"] = ctx.save_dir_cid
        ns["relative_category"] = relative_category
        ns.pop("error", None)
        if not any(not is_subtitle_entry(item) for item in ns["plan"]):
            raise ValueError("整理计划没有视频文件")

    async def run(self, ctx: PipelineContext) -> bool:
        try:
            await self.prepare(ctx)
            plan = ctx.ns("organize")["plan"]
            drive = runtime.services().storage_for(ctx).library()
            await run_blocking(self._apply_sync, ctx, ctx.parsed, plan, drive)
            await run_blocking(self._cleanup, ctx, drive)
            ctx.ns("organize")["applied"] = True
            for key in ("error", "pending_conflict", "resolve", "resolve_target", "skipped", "pending_removals", "dir_changed"):
                ctx.ns("organize").pop(key, None)
            ctx.log("整理文件 ID、目录和名称全部读回核验通过")
        except StorageBusy:
            raise  # 网盘暂时拒绝一切请求（如 115 风控冷却）：交给内核到点再整理，不算失败
        except Exception as exc:
            ctx.ns("organize")["error"] = str(exc)
            ctx.ns("organize")["applied"] = False
            ctx.log(f"整理未完成：{exc}")
            if ctx.result is not None:
                ctx.result["verified"] = False
        return True

    def _cleanup(self, ctx: PipelineContext, drive) -> None:
        """整理成功后删除空的 .reelay-<task> 暂存目录（非空则保留，绝不误删）。"""
        manifest = ctx.ns("storage").get("manifest") or {}
        stage = manifest.get("staging_cid")
        if stage is None or stage == "":
            return
        stage_id = _drive_id(stage)
        try:
            if drive.iterdir(stage_id):
                log.info("暂存目录非空，保留：%s", stage_id)
                return
            drive.delete([stage_id])
            ctx.log("已清理空暂存目录")
        except Exception as exc:
            # 清理失败不影响已完成的整理结果
            log.warning("清理暂存目录失败（已忽略）：%s", exc)

    @staticmethod
    def _remove(drive, file_id: int | str, parent: int | str, what: str) -> None:
        """删除（进回收站）后读回目录，确认文件已不在原处。删除可重复执行，结果不明时重来即可。"""
        drive.delete([file_id])
        if any(_drive_id(x["id"]) == file_id for x in drive.iterdir(_drive_id(parent))):
            raise RuntimeError(f"删除{what}后读回仍在原目录，停止整理")

    def _resolve_conflict(self, ctx, strategy, drive, target_cid, item, source_id, source_parent, others: list[dict],
                          candidate, *, target_items: list[dict] | None = None) -> tuple[str, str, list[dict]]:
        """按策略处理库里同一位置已有的文件（others，同名的排在最前），返回 (动作, 本次文件的最终名称, 删掉的库中文件)。

        candidate 是本次文件的 ``{"rank", "release", "size"}``；库中文件的版本从文件名识别（命名模板带清晰度、
        编码等），体积取网盘列表，不知道的项不参与比较。洗版（upgrade）要比同一位置的每个旧版本都好才换掉它们，
        否则保留库里的（如库里已有 720p 与 2160p 时，1080p 不会换掉 720p 而留下 2160p）。replace 是人工选的
        「覆盖保存」：不比较版本，换掉冲突提示里的那一个（others[0]）。

        处理结果（冲突记录、要删除的本次文件）与轨迹在删除前一并落库，只落一次：删除中断后重放时据此续跑，
        记录与轨迹不会丢，也不会重复删除或误判。
        """
        name = item["target_name"]
        if strategy == "suffix":
            self._record_conflict(ctx, item, "suffix", others[0]["id"])
            stem, dot, ext = name.rpartition(".")
            stem, ext = (stem, f".{ext}") if dot else (name, "")
            entries = target_items if target_items is not None else drive.iterdir(target_cid)
            taken = {x["name"]: _drive_id(x["id"]) for x in entries}
            if taken.get(name) in (None, source_id):
                return "suffix", name, []  # 文件名本来就不同（如清晰度不同），两份各用自己的名字
            for index in range(2, 100):
                candidate = f"{stem} ({index}){ext}"
                if taken.get(candidate) in (None, source_id):
                    return "suffix", candidate, []
            raise FileExistsError(f"同名文件过多，保留源文件：{name}")
        if strategy not in ("skip", "upgrade", "replace"):
            raise FileExistsError(f"库里已有「{others[0].get('name')}」，请选择删除转存文件或覆盖保存")
        prefs = runtime.get("release")
        if strategy == "replace":
            doomed = others[:1]
        elif strategy == "upgrade" and all(release.compare(candidate, _version(x), prefs, strict=True) > 0
                                           for x in others):
            doomed = others
        else:
            doomed = []
        if doomed:
            # 先把替换记录与待核验删除登记进任务并落库，再逐个删除；
            # 若删除未生效就报错，后续重试会按远端真实读回结果撤销未发生的删除记录，绝不把失败意图当永久墓碑。
            pending_removals = ctx.ns("organize").setdefault("pending_removals", {})
            for old in doomed:
                self._record_conflict(ctx, item, strategy, old["id"])
                pending_removals[str(old["id"])] = {"target_cid": target_cid}
            names = "、".join(f"「{old.get('name')}」" for old in doomed)
            ctx.log(f"覆盖保存：删除库里的{names}，换成本次转存的文件" if strategy == "replace"
                    else f"洗版：本次转存的「{item.get('src_name')}」更好，删除库里的{names}")
            runtime.services().save_task(ctx)
            for idx, old in enumerate(doomed):
                old_id = _drive_id(old["id"])
                try:
                    self._remove(drive, old_id, target_cid, "库里的旧文件")
                except Exception:
                    unattempted = {str(x["id"]) for x in doomed[idx + 1:]}
                    still_alive = set(unattempted)
                    try:
                        live_ids = {str(x["id"]) for x in drive.iterdir(_drive_id(target_cid))}
                        if str(old["id"]) in live_ids:
                            still_alive.add(str(old["id"]))
                    except Exception:
                        pass
                    if still_alive:
                        self._prune_unremoved_conflicts(ctx, still_alive)
                        if ctx.ns("organize").get("resolve") and str(old["id"]) in still_alive:
                            ctx.ns("organize")["pending_conflict"] = {
                                "target_dir": item["target_dir"], "target_name": item["target_name"],
                                "existing": {"id": str(old["id"]), "name": old.get("name"), "size": old.get("size")},
                                "incoming": {"id": str(source_id), "name": item.get("src_name"), "size": candidate.get("size")},
                            }
                    raise
                pending_removals.pop(str(old["id"]), None)
            if not pending_removals:
                ctx.ns("organize").pop("pending_removals", None)
            return strategy, name, doomed
        kept, parent_id = others[0], _drive_id(source_parent)
        # 先把「删除本次的文件」连同冲突记录、被删入件 ID 与轨迹记进任务并落库，再删除：中断后重放时据此只核对删除，不再当作新文件整理
        self._record_conflict(ctx, item, "skip", kept["id"])
        skipped_ids = ctx.ns("organize").setdefault("skipped_ids", [])
        if str(source_id) not in skipped_ids:
            skipped_ids.append(str(source_id))
        ctx.ns("organize").setdefault("skipped", {})[str(source_id)] = {
            "kept": str(kept["id"]), "name": name, "parent": parent_id}
        ctx.log(f"删除本次转存的「{item.get('src_name')}」，保留库里的「{kept.get('name')}」")
        runtime.services().save_task(ctx)
        try:
            self._remove(drive, source_id, parent_id, "本次转存的文件")
        except Exception:
            still_alive = False
            try:
                still_alive = any(_drive_id(x["id"]) == source_id for x in drive.iterdir(parent_id))
            except Exception:
                pass
            if still_alive and ctx.ns("organize").get("resolve"):
                # 读回确认本次文件仍在盘上：保留待决冲突供用户按需改选覆盖保存；若直接点「重新整理」则继续完成本次 skip 删除
                ctx.ns("organize")["pending_conflict"] = {
                    "target_dir": item["target_dir"], "target_name": item["target_name"],
                    "existing": {"id": str(kept["id"]), "name": kept.get("name"), "size": kept.get("size")},
                    "incoming": {"id": str(source_id), "name": item.get("src_name"), "size": candidate.get("size")},
                }
            raise
        return "skip", name, []

    # ------------------------------------------------------------------ #
    def _validate(self, p) -> str | None:
        if not p.title:
            return "缺标题"
        if p.media_type == "tv":
            if not p.episodes:
                return "剧集缺集数"
            # 季允许缺省为 1
        return None

    @staticmethod
    def _prune_unremoved_conflicts(ctx: PipelineContext, alive_ids: set[str]) -> None:
        """撤销盘上读回确认仍存活文件对应的未生效 replace/upgrade 冲突记录，并同步清理 pending_removals。"""
        if not alive_ids:
            return
        organize = ctx.ns("organize")
        conflicts = organize.get("conflicts")
        if isinstance(conflicts, list):
            organize["conflicts"] = [
                c for c in conflicts
                if not (
                    isinstance(c, dict)
                    and c.get("action") in ("replace", "upgrade")
                    and str(c.get("existing_id")) in alive_ids
                )
            ]
        pending = organize.get("pending_removals")
        if isinstance(pending, dict):
            for aid in alive_ids:
                pending.pop(aid, None)
            if not pending:
                organize.pop("pending_removals", None)

    @staticmethod
    def _prune_unremoved_skip(ctx: PipelineContext, source_id: str, kept_id: str | None = None) -> None:
        """撤销盘上读回确认仍存活入件对应的未生效 skip 意图，防止改选覆盖或换目录时被误删或被媒体库隐藏。"""
        organize = ctx.ns("organize")
        skipped_map = organize.get("skipped")
        if isinstance(skipped_map, dict):
            entry = skipped_map.pop(str(source_id), None)
            if kept_id is None and isinstance(entry, dict) and entry.get("kept") is not None:
                kept_id = str(entry["kept"])
            if not skipped_map:
                organize.pop("skipped", None)
        skipped_ids = organize.get("skipped_ids")
        if isinstance(skipped_ids, list):
            organize["skipped_ids"] = [sid for sid in skipped_ids if str(sid) != str(source_id)]
            if not organize["skipped_ids"]:
                organize.pop("skipped_ids", None)
        conflicts = organize.get("conflicts")
        if isinstance(conflicts, list) and kept_id is not None:
            organize["conflicts"] = [
                c for c in conflicts
                if not (
                    isinstance(c, dict)
                    and c.get("action") == "skip"
                    and str(c.get("existing_id")) == str(kept_id)
                )
            ]

    @staticmethod
    def _record_conflict(ctx: PipelineContext, item: dict, action: str, existing_id: int | str) -> None:
        """记下这次冲突怎么处理的（同一个目标与库中文件只记一次，且新结论覆盖相反的未生效旧意图）；落库由调用方在删除前统一做。"""
        conflicts = ctx.ns("organize").setdefault("conflicts", [])
        target = f"{item['target_dir']}/{item['target_name']}"
        ex_str = str(existing_id)
        if action == "skip":
            conflicts[:] = [
                c for c in conflicts
                if not (isinstance(c, dict) and c.get("existing_id") == ex_str and c.get("action") in ("replace", "upgrade"))
            ]
        elif action in ("replace", "upgrade"):
            conflicts[:] = [
                c for c in conflicts
                if not (isinstance(c, dict) and c.get("existing_id") == ex_str and c.get("action") == "skip")
            ]
        if not any(c["target"] == target and c["existing_id"] == ex_str and c.get("action") == action for c in conflicts):
            rec: dict = {"target": target, "action": action, "existing_id": ex_str}
            if ctx.parsed and _episodic(ctx.parsed):
                mapping = _manifest_mapping(ctx)
                src = item.get("src_name") or ""
                s, e = mapping.get(src) or _episode_of(src)
                if type(e) is int:
                    rec["season"] = int(s if s is not None else (ctx.parsed.season if ctx.parsed.season is not None else 1))
                    rec["episode"] = int(e)
            conflicts.append(rec)

    def _apply_sync(self, ctx: PipelineContext, p, plan: list[dict], drive) -> None:
        base_cid = _drive_id(ctx.save_dir_cid if ctx.save_dir_cid not in (None, "") else 0)
        dir_cache: dict[str, int | str] = {}
        # 缓存同一目标目录的现有条目，避免多集整理对同一季目录反复全量 iterdir；变更后增量同步，异常重试时清空。
        target_entries: dict[int | str, list[dict]] = {}

        def entries_of(cid: int | str) -> list[dict]:
            if cid not in target_entries:
                target_entries[cid] = list(drive.iterdir(cid))
            return target_entries[cid]

        def ensure_dir(rel_dir: str) -> int | str:
            """按相对路径逐级建目录（幂等：已存在则复用），返回末级目录 cid。"""
            if rel_dir in dir_cache:
                return dir_cache[rel_dir]
            pid = base_cid
            acc = []
            for seg in rel_dir.split("/"):
                if not seg:
                    continue
                acc.append(seg)
                key = "/".join(acc)
                if key in dir_cache:
                    pid = dir_cache[key]
                    continue
                # 找同名子目录，没有则建
                found = next((item["id"] for item in drive.iterdir(pid) if item["is_dir"] and item["name"] == seg),
                             None)
                if found is None:
                    found = drive.mkdir(pid, seg)
                found = _drive_id(found)
                dir_cache[key] = found
                pid = found
            dir_cache[rel_dir] = pid
            return pid

        organize = ctx.ns("organize")
        organize.setdefault("conflicts", [])  # 每处冲突怎么处理的（见 _record_conflict），媒体库据此排除被替换的文件
        # 重放前先核验上一轮尚未读回确认的删除登记：仍在盘上的撤销旧 replace/upgrade 意图，已不在盘上的确认删除成立
        pending_removals = organize.get("pending_removals")
        if isinstance(pending_removals, dict) and pending_removals:
            still_alive: set[str] = set()
            confirmed_gone: set[str] = set()
            for oid, info in list(pending_removals.items()):
                tcid = info.get("target_cid") if isinstance(info, dict) else None
                if tcid is None:
                    continue
                try:
                    live_ids = {str(x["id"]) for x in entries_of(_drive_id(tcid))}
                except FileNotFoundError:
                    confirmed_gone.add(str(oid))
                    continue
                if str(oid) in live_ids:
                    still_alive.add(str(oid))
                else:
                    confirmed_gone.add(str(oid))
            if still_alive:
                self._prune_unremoved_conflicts(ctx, still_alive)
            if confirmed_gone and isinstance(organize.get("pending_removals"), dict):
                for gid in confirmed_gone:
                    organize["pending_removals"].pop(gid, None)
                if not organize["pending_removals"]:
                    organize.pop("pending_removals", None)
        # 配置默认冲突策略；人工单次冲突裁决（resolve + resolve_target）按 (目标、旧文件 ID、入件 ID) 绑定并一次性消费，
        # 绝不把针对第一处冲突的确认复用到同批次中未向用户展示的其他文件上。
        base_strategy = runtime.get("plugins.organizer.conflict", "manual")
        new_rank = resolution_rank(p.resolution)
        template, mapping = _template(p)[0], _manifest_mapping(ctx)
        ours = {_drive_id(item["src_id"]) for item in plan}  # 同一批的其他文件（如分段电影）不算冲突

        manifest = ctx.ns("storage").get("manifest") or {}
        raw_stage = manifest.get("staging_cid")
        staging_cid: int | str | None = _drive_id(raw_stage) if raw_stage not in (None, "") else None
        staging_entries: dict[int | str, dict] = {}
        staging_loaded = False

        def load_staging() -> None:
            nonlocal staging_loaded
            staging_entries.clear()
            staging_loaded = False
            if staging_cid is None:
                return
            try:
                listed = drive.iterdir(staging_cid)
            except FileNotFoundError:
                staging_loaded = True
                return
            for entry in listed:
                if entry.get("is_dir"):
                    continue
                eid = _drive_id(entry["id"])
                item_copy = dict(entry)
                if "parent_id" not in item_copy or item_copy["parent_id"] is None:
                    item_copy["parent_id"] = staging_cid
                staging_entries[eid] = item_copy
            staging_loaded = True

        # 前置 1 次列暂存目录预取落地文件属性，省去 N 次逐文件 get_attr；未命中者（如续跑已移走文件）按需回退 get_attr。
        load_staging()

        pending_moves: dict[int | str, list[dict]] = {}
        pending_move_ids: set[int | str] = set()
        source_occupied: dict[int | str, dict[str, int | str]] = {}
        expected_by_target: dict[int | str, list[tuple[int | str, str]]] = {}
        video_outcomes: dict[str, dict] = {}

        def flush_moves(target_cid: int | str) -> None:
            batch = pending_moves.pop(target_cid, None)
            if not batch:
                return
            for rec in batch:
                pending_move_ids.discard(rec["source_id"])
                occ = source_occupied.get(rec["source_parent"])
                if occ and occ.get(rec["target_name"]) == target_cid:
                    occ.pop(rec["target_name"], None)
            fids = [rec["source_id"] for rec in batch]
            if len(fids) > 1 and hasattr(drive, "move_many"):
                drive.move_many(fids, target_cid)
            else:
                for fid in fids:
                    drive.move(fid, target_cid)
            for fid in fids:
                staging_entries.pop(fid, None)

        def _is_still_in_dir(source_id: int | str, parent) -> bool:
            if parent is None:
                return False
            if staging_loaded and staging_cid is not None and _drive_id(parent) == staging_cid:
                return source_id in staging_entries
            try:
                return any(_drive_id(x["id"]) == source_id for x in drive.iterdir(_drive_id(parent)))
            except FileNotFoundError:
                return False  # 原目录都已不在，文件也就不在那里了

        def _enqueue_move_and_verify(
            source_id: int | str,
            current: dict,
            target_cid: int | str,
            target_name: str,
        ) -> None:
            # 根据真实文件 ID 的当前位置续跑；已改名或已移动的步骤无需重做。
            cur_parent = _drive_id(current["parent_id"])
            if current["name"] != target_name:
                # 若同一源目录内已有另一待移动文件占用目标名（如多季共用暂存目录且目标文件名相同），先移走对方避免 rename 冲突
                conflict_tcid = source_occupied.get(cur_parent, {}).get(target_name)
                if conflict_tcid is not None:
                    flush_moves(conflict_tcid)
                drive.rename(source_id, target_name)
                if source_id in staging_entries:
                    staging_entries[source_id] = {**staging_entries[source_id], "name": target_name}
            if cur_parent != target_cid:
                pending_moves.setdefault(target_cid, []).append({
                    "source_id": source_id,
                    "target_name": target_name,
                    "source_parent": cur_parent,
                })
                pending_move_ids.add(source_id)
                source_occupied.setdefault(cur_parent, {})[target_name] = target_cid
            expected_by_target.setdefault(target_cid, []).append((source_id, target_name))
            target_entries[target_cid] = [
                *[x for x in target_entries[target_cid] if _drive_id(x["id"]) != source_id],
                {"id": source_id, "name": target_name, "is_dir": False,
                 "size": current.get("size"), "parent_id": target_cid},
            ]

        def prepare_subtitle_item(item: dict) -> None:
            source_id = _drive_id(item["src_id"])
            paired_src_id = str(item.get("paired_src_id") or "")
            outcome = video_outcomes.get(paired_src_id)
            skipped_ids_set = {str(x) for x in (organize.get("skipped_ids") or ())}
            paired_skipped = bool(
                (outcome and outcome["action"] == "skip")
                or (paired_src_id and (paired_src_id in (organize.get("skipped") or {}) or paired_src_id in skipped_ids_set))
            )

            skipped = (organize.get("skipped") or {}).get(str(source_id))
            if skipped:
                parent = skipped.get("parent")
                if _is_still_in_dir(source_id, parent):
                    if not paired_skipped and (outcome is not None or organize.get("dir_changed")):
                        self._prune_unremoved_skip(ctx, str(source_id), skipped.get("kept"))
                    else:
                        self._remove(drive, source_id, parent, "本次转存的伴随字幕")
                        staging_entries.pop(source_id, None)
                        return
                else:
                    return

            if paired_skipped:
                cached_attr = staging_entries.get(source_id)
                if cached_attr is not None:
                    current = cached_attr
                else:
                    try:
                        current = drive.get_attr(source_id)
                    except FileNotFoundError:
                        return  # 已删除，幂等跳过
                parent_id = _drive_id(current["parent_id"])
                skipped_ids = organize.setdefault("skipped_ids", [])
                if str(source_id) not in skipped_ids:
                    skipped_ids.append(str(source_id))
                organize.setdefault("skipped", {})[str(source_id)] = {
                    "kept": paired_src_id, "name": item["target_name"], "parent": parent_id,
                }
                ctx.log(f"配对视频已跳过，删除伴随字幕「{item.get('src_name')}」")
                runtime.services().save_task(ctx)
                self._remove(drive, source_id, parent_id, "本次转存的伴随字幕")
                staging_entries.pop(source_id, None)
                return

            target_cid = ensure_dir(item["target_dir"])
            cached_attr = staging_entries.get(source_id)
            if cached_attr is not None and (not item.get("sha1") or "sha1" in cached_attr):
                current = cached_attr
            else:
                current = drive.get_attr(source_id)
            if item.get("size") is not None and current.get("size") != item["size"]:
                raise ValueError("落地字幕文件大小已变化，停止整理")
            if item.get("sha1") and (current.get("sha1") or "").upper() != item["sha1"].upper():
                raise ValueError("落地字幕文件内容已变化，停止整理")

            target_name = item["target_name"]
            if (
                outcome
                and outcome.get("target_name")
                and outcome["target_name"] != outcome.get("orig_target_name")
            ):
                target_name = _retarget_subtitle_name(item, outcome["orig_target_name"], outcome["target_name"])

            current_entries = entries_of(target_cid)
            same_named = [
                x for x in current_entries
                if _drive_id(x["id"]) != source_id and x.get("name") == target_name
            ]
            if same_named:
                if any(_drive_id(x["id"]) in pending_move_ids for x in same_named):
                    flush_moves(target_cid)
                for existing in same_named:
                    if existing.get("is_dir") or not is_subtitle(existing.get("name") or ""):
                        raise FileExistsError(f"目标目录已有非字幕同名项「{existing.get('name')}」，停止覆盖")
                    ex_id = _drive_id(existing["id"])
                    ctx.log(f"覆盖同名字幕：删除库里的「{existing.get('name')}」，换成本次伴随字幕")
                    self._remove(drive, ex_id, target_cid, "库里的旧同名字幕")
                    target_entries[target_cid] = [
                        x for x in target_entries[target_cid] if _drive_id(x["id"]) != ex_id
                    ]
                    if target_cid in expected_by_target:
                        expected_by_target[target_cid] = [
                            pair for pair in expected_by_target[target_cid] if pair[0] != ex_id
                        ]
            _enqueue_move_and_verify(source_id, current, target_cid, target_name)

        def prepare_item(item: dict) -> None:
            if is_subtitle_entry(item):
                prepare_subtitle_item(item)
                return
            source_id = _drive_id(item["src_id"])
            item_target = f"{item['target_dir']}/{item['target_name']}"
            skipped = (organize.get("skipped") or {}).get(str(source_id))
            if skipped:
                # 冲突时曾决定删除本次的新文件：先读回确认是否已删；若仍在盘上且用户已改选策略或更换目标目录，撤销未生效 skip 意图
                parent = skipped.get("parent")
                if _is_still_in_dir(source_id, parent):
                    rt = organize.get("resolve_target")
                    resolve_replace_this = (
                        organize.get("resolve") == "replace"
                        and (not isinstance(rt, dict) or not rt.get("incoming_id") or str(rt["incoming_id"]) == str(source_id))
                    )
                    if resolve_replace_this or organize.get("dir_changed"):
                        self._prune_unremoved_skip(ctx, str(source_id), skipped.get("kept"))
                    else:
                        self._remove(drive, source_id, parent, "本次转存的文件")
                        staging_entries.pop(source_id, None)
                        video_outcomes[str(source_id)] = {
                            "action": "skip",
                            "target_name": item["target_name"],
                            "orig_target_name": item["target_name"],
                            "target_cid": None,
                        }
                        return
                else:
                    video_outcomes[str(source_id)] = {
                        "action": "skip",
                        "target_name": item["target_name"],
                        "orig_target_name": item["target_name"],
                        "target_cid": None,
                    }
                    return
            target_cid = ensure_dir(item["target_dir"])
            cached_attr = staging_entries.get(source_id)
            if cached_attr is not None and (not item.get("sha1") or "sha1" in cached_attr):
                current = cached_attr
            else:
                current = drive.get_attr(source_id)
            if item.get("size") is not None and current.get("size") != item["size"]:
                raise ValueError("落地文件大小已变化，停止整理")
            if item.get("sha1") and (current.get("sha1") or '').upper() != item["sha1"].upper():
                raise ValueError("落地文件内容已变化，停止整理")
            target_name = item["target_name"]
            current_entries = entries_of(target_cid)
            live_here = {str(x["id"]) for x in current_entries if not x.get("is_dir")}
            if live_here:
                self._prune_unremoved_conflicts(ctx, live_here)
            values = _file_values(p, item["src_name"], mapping)
            others = [x for x in current_entries if _drive_id(x["id"]) != source_id and (
                x["name"] == target_name or _drive_id(x["id"]) not in ours and _same_slot(template, values, x))]
            candidate = {"rank": resolution_rank(item.get("src_name")) or new_rank,
                         "release": release.fill(p.release, release.from_text(item.get("src_name"))),
                         "size": current.get("size") or 0}
            video_action = "kept"
            if others:
                # 若命中同批尚未移出的文件（例如模板产出重名），先刷出该目录待移动队列再按真实在盘状态消解冲突
                if any(_drive_id(x["id"]) in pending_move_ids for x in others):
                    flush_moves(target_cid)
                # 同名的先处理（覆盖后目标名要空出来），其余按名称排定，重放时顺序不变
                others.sort(key=lambda x: (x.get("name") != target_name, x.get("name") or ""))
                manual_choice = organize.get("resolve")
                rt = organize.get("resolve_target")
                item_strategy = base_strategy
                used_manual_resolve = False
                if manual_choice:
                    if isinstance(rt, dict):
                        bound_target = str(rt.get("target") or "")
                        bound_existing = str(rt.get("existing_id") or "")
                        bound_incoming = str(rt.get("incoming_id") or "")
                        matched_existing = (
                            next((x for x in others if str(x["id"]) == bound_existing), None)
                            if bound_existing else others[0]
                        )
                        target_ok = not bound_target or bound_target == item_target
                        incoming_ok = not bound_incoming or bound_incoming == str(source_id)
                        if target_ok and incoming_ok and matched_existing is not None:
                            if matched_existing is not others[0]:
                                others = [matched_existing, *(x for x in others if x is not matched_existing)]
                            item_strategy = manual_choice
                            used_manual_resolve = True
                    else:
                        item_strategy = manual_choice
                        used_manual_resolve = True
                if item_strategy == "manual":
                    # 留给管理台展示两份文件，供人选择删除转存文件或覆盖保存
                    existing = others[0]
                    organize["pending_conflict"] = {
                        "target_dir": item["target_dir"], "target_name": item["target_name"],
                        "existing": {"id": str(existing["id"]), "name": existing.get("name"),
                                     "size": existing.get("size")},
                        "incoming": {"id": str(source_id), "name": item.get("src_name"), "size": current.get("size")},
                    }
                action, target_name, removed = self._resolve_conflict(
                    ctx, item_strategy, drive, target_cid, item, source_id, current["parent_id"], others, candidate,
                    target_items=current_entries)
                video_action = action
                if used_manual_resolve:
                    # 一次性消费该处人工冲突裁决，绝不复用到下一处未展示的冲突文件
                    organize.pop("resolve", None)
                    organize.pop("resolve_target", None)
                if removed:
                    gone = {_drive_id(x["id"]) for x in removed}
                    target_entries[target_cid] = [x for x in target_entries[target_cid] if _drive_id(x["id"]) not in gone]
                    if target_cid in expected_by_target:
                        expected_by_target[target_cid] = [
                            pair for pair in expected_by_target[target_cid] if pair[0] not in gone
                        ]
                if action == "skip":
                    staging_entries.pop(source_id, None)
                    video_outcomes[str(source_id)] = {
                        "action": "skip",
                        "target_name": target_name,
                        "orig_target_name": item["target_name"],
                        "target_cid": target_cid,
                    }
                    return
            video_outcomes[str(source_id)] = {
                "action": video_action,
                "target_name": target_name,
                "orig_target_name": item["target_name"],
                "target_cid": target_cid,
            }
            _enqueue_move_and_verify(source_id, current, target_cid, target_name)

        def cleanup_orphan_subtitles() -> None:
            """清理未进入整理计划的孤立/残缺落地字幕（如部分接收后配对主视频或 VobSub 另一半未落地），
            确保既不污染媒体库，也不会滞留暂存目录阻碍空目录回收。"""
            planned_ids = {str(item["src_id"]) for item in plan}
            landed_list = ctx.ns("storage").get("landed") or []
            for sub in landed_list:
                if (
                    not isinstance(sub, dict)
                    or sub.get("is_dir")
                    or not is_subtitle_entry(sub)
                    or sub.get("id") is None
                    or str(sub["id"]) in planned_ids
                ):
                    continue
                source_id = _drive_id(sub["id"])
                if staging_cid is not None:
                    if source_id not in staging_entries:
                        skipped_ids = organize.setdefault("skipped_ids", [])
                        if str(source_id) not in skipped_ids:
                            skipped_ids.append(str(source_id))
                        continue
                    parent_id = staging_cid
                else:
                    try:
                        current = drive.get_attr(source_id)
                    except FileNotFoundError:
                        skipped_ids = organize.setdefault("skipped_ids", [])
                        if str(source_id) not in skipped_ids:
                            skipped_ids.append(str(source_id))
                        continue
                    parent_id = _drive_id(current["parent_id"])
                skipped_ids = organize.setdefault("skipped_ids", [])
                if str(source_id) not in skipped_ids:
                    skipped_ids.append(str(source_id))
                organize.setdefault("skipped", {})[str(source_id)] = {
                    "kept": "", "name": sub.get("name", ""), "parent": parent_id, "orphan": True,
                }
                ctx.log(f"清理未配对或残缺的落地字幕「{sub.get('name', '')}」")
                runtime.services().save_task(ctx)
                try:
                    self._remove(drive, source_id, parent_id, "未配对或残缺的落地字幕")
                except FileNotFoundError:
                    pass  # 孤立字幕或暂存目录已不存在，幂等视为已清理
                staging_entries.pop(source_id, None)

        for attempt in range(2):
            try:
                for item in plan:
                    prepare_item(item)
                for target_cid in list(pending_moves):
                    flush_moves(target_cid)
                cleanup_orphan_subtitles()
                break
            except FileNotFoundError as exc:
                if attempt:
                    raise
                # 目标目录在整理途中被移走了（如媒体服务器刚整理过「待整理」目录）：重新找或建目录，再试一次。
                # 每一步都按文件的当前位置续跑，已改名/已移动/已跳过项不会重复执行，重做是安全的。
                log.info("整理时目录已不在（%s），重新建目录后再试一次", exc)
                ctx.log(f"整理时目录已不在（{exc}），重新建目录后再试一次")
                dir_cache.clear()
                target_entries.clear()
                pending_moves.clear()
                pending_move_ids.clear()
                source_occupied.clear()
                expected_by_target.clear()
                video_outcomes.clear()
                load_staging()

        # 后置批量读回核验：每个涉及的目标目录发 1 次全新 iterdir（绝不复用移动前缓存），核验全部落盘文件的 ID、父目录与名称。
        for target_cid, expected_items in expected_by_target.items():
            try:
                fresh_entries = list(drive.iterdir(target_cid))
            except FileNotFoundError:
                raise RuntimeError("整理读回核验不通过，保留计划供后续重试") from None
            actual_by_id = {_drive_id(x["id"]): x for x in fresh_entries if not x.get("is_dir")}
            for source_id, target_name in expected_items:
                final = actual_by_id.get(source_id)
                if (
                    final is None
                    or _drive_id(final.get("parent_id", target_cid)) != target_cid
                    or final.get("name") != target_name
                ):
                    raise RuntimeError("整理读回核验不通过，保留计划供后续重试")
            target_entries[target_cid] = fresh_entries
