"""中/英/俄三语数据手册声明式语义词表加载器与安全正则编译器。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator
import yaml

from app.conversion.docx_rules.text_semantics import parse_toc_entry_text


DATASHEET_SEMANTICS_VERSION = "datasheet-semantics/v1"
REQUIRED_LANGUAGES = frozenset({"zh", "en", "ru"})
DEFAULT_DATASHEET_SEMANTICS_PATH = (
    Path(__file__).resolve().parents[3] / "resources" / "layout_rules" / "datasheet_semantics.yaml"
)
_WORD_LETTER_CLASS = r"A-Za-z0-9\u0400-\u04ff"
_NON_HEADING_TERMINATORS = ("。", ".", "？", "?", "！", "!", "；", ";")
_MAX_FEATURE_LIST_HEADING_CHARS = 48
_MAX_TOC_TITLE_CHARS = 40


class LanguageSemanticsConfig(BaseModel):
    """单一语言的声明式语义词表，所有列表必填且不得为空。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    feature_list_headings: tuple[str, ...]
    major_chapter_headings: tuple[str, ...]
    cover_doc_keywords: tuple[str, ...]
    toc_titles: tuple[str, ...]
    figure_labels: tuple[str, ...]
    table_labels: tuple[str, ...]
    figure_prose_ref_verbs: tuple[str, ...]

    @field_validator(
        "feature_list_headings",
        "major_chapter_headings",
        "cover_doc_keywords",
        "toc_titles",
        "figure_labels",
        "table_labels",
        "figure_prose_ref_verbs",
        mode="before",
    )
    @classmethod
    def _validate_phrase_list(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("语义词表字段必须为非空字符串列表。")
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("语义词表项必须为字符串。")
            cleaned = re.sub(r"\s+", " ", item.strip())
            if not cleaned:
                raise ValueError("语义词表不得包含空字符串。")
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        if not normalized:
            raise ValueError("语义词表归一化后不得为空。")
        return tuple(normalized)


class DatasheetSemanticsConfig(BaseModel):
    """三语数据手册语义词表顶层配置模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["datasheet-semantics/v1"]
    languages: dict[str, LanguageSemanticsConfig]

    @model_validator(mode="after")
    def _ensure_required_languages(self) -> DatasheetSemanticsConfig:
        missing = sorted(REQUIRED_LANGUAGES - set(self.languages))
        if missing:
            raise ValueError(f"语义词表缺少必需语言配置: {', '.join(missing)}")
        return self


@dataclass(frozen=True, slots=True)
class CompiledDatasheetSemantics:
    """由声明式词表确定性编译的只读正则与标签集合。"""

    config: DatasheetSemanticsConfig
    feature_list_heading_re: re.Pattern[str]
    major_chapter_heading_re: re.Pattern[str]
    cover_doc_keyword_re: re.Pattern[str]
    toc_title_re: re.Pattern[str]
    caption_prefix_re: re.Pattern[str]
    standalone_figure_caption_re: re.Pattern[str]
    figure_prose_ref_re: re.Pattern[str]
    figure_label_terms: tuple[str, ...]
    table_label_terms: tuple[str, ...]
    figure_labels_lower: frozenset[str]
    table_labels_lower: frozenset[str]


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0xF900 <= code <= 0xFAFF


def _is_alpha_word_char(ch: str) -> bool:
    """判断字符是否为需要字母边界隔离的拉丁/西里尔等文字（排除 CJK）。"""
    return ch.isalpha() and not _is_cjk_char(ch)


def _escape_phrase(phrase: str) -> str:
    """将声明式短语安全转义为字面正则，内部空白归一化为 \\s+。"""
    parts = [re.escape(part) for part in phrase.strip().split()]
    return r"\s+".join(parts)


def _collect_terms(config: DatasheetSemanticsConfig, field_name: str) -> tuple[str, ...]:
    """跨语言收集词条并按长度降序去重，避免短前缀词抢先匹配长词。"""
    seen: set[str] = set()
    terms: list[str] = []
    for lang in sorted(config.languages):
        for term in getattr(config.languages[lang], field_name):
            key = term.lower()
            if key not in seen:
                seen.add(key)
                terms.append(term)
    terms.sort(key=lambda item: (-len(item), item.lower()))
    return tuple(terms)


def _compile_heading_alternatives(terms: tuple[str, ...]) -> str:
    """为标题前缀词表拼接正则分支，保留词尾边界并兼容带点缩写。"""
    branches: list[str] = []
    for term in terms:
        escaped = _escape_phrase(term)
        if term[-1].isalnum():
            branches.append(rf"{escaped}\b")
        else:
            branches.append(escaped)
    return "|".join(branches)


def _compile_inline_keyword_alternatives(terms: tuple[str, ...]) -> str:
    """为正文子串搜索词表拼接正则分支，对非 CJK 字母词强制左右词边界。"""
    branches: list[str] = []
    for term in terms:
        escaped = _escape_phrase(term)
        left = rf"(?<![{_WORD_LETTER_CLASS}])" if _is_alpha_word_char(term[0]) else ""
        right = rf"(?![{_WORD_LETTER_CLASS}])" if _is_alpha_word_char(term[-1]) else ""
        branches.append(f"{left}{escaped}{right}")
    return "|".join(branches)


def _compile_standalone_figure_caption_re(figure_terms: tuple[str, ...]) -> re.Pattern[str]:
    """构建独立短图注段落匹配正则（中/英/俄标签均支持）。"""
    branches: list[str] = []
    for term in figure_terms:
        escaped = _escape_phrase(term)
        if _is_cjk_char(term[-1]):
            branches.append(rf"{escaped}\s*\d+(?:[\u4e00-\u9fff]|\s|$|[:：.\-—（(])")
        elif term.endswith("."):
            branches.append(rf"{escaped}\s*\d+(?:\s|$|[:：.\-—（(])")
        else:
            branches.append(rf"{escaped}\s+\d+(?:\s|$|[:：.\-—（(])")
    return re.compile(rf"^\s*(?:{'|'.join(branches)})", re.IGNORECASE)


def _compile_caption_prefix_re(figure_terms: tuple[str, ...], table_terms: tuple[str, ...]) -> re.Pattern[str]:
    """构建封面排除用的图注/表题前缀正则。"""
    all_terms = tuple(sorted({*figure_terms, *table_terms}, key=lambda item: (-len(item), item.lower())))
    branches: list[str] = []
    for term in all_terms:
        escaped = _escape_phrase(term)
        if _is_cjk_char(term[-1]) or term.endswith("."):
            branches.append(rf"{escaped}\s*\d")
        else:
            branches.append(rf"{escaped}\s+\d")
    return re.compile(rf"^\s*(?:{'|'.join(branches)})", re.IGNORECASE)


def compile_datasheet_semantics(config: DatasheetSemanticsConfig) -> CompiledDatasheetSemantics:
    """从已校验配置编译全套只读正则与标签集合。"""
    feature_terms = _collect_terms(config, "feature_list_headings")
    chapter_terms = _collect_terms(config, "major_chapter_headings")
    cover_terms = _collect_terms(config, "cover_doc_keywords")
    toc_terms = _collect_terms(config, "toc_titles")
    figure_terms = _collect_terms(config, "figure_labels")
    table_terms = _collect_terms(config, "table_labels")
    prose_ref_terms = _collect_terms(config, "figure_prose_ref_verbs")

    feature_list_heading_re = re.compile(
        r"^\s*(?:(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[.、\s]+)?"
        rf"(?:{_compile_heading_alternatives(feature_terms)})",
        re.IGNORECASE,
    )
    major_chapter_heading_re = re.compile(
        rf"^\s*(?:{_compile_heading_alternatives(chapter_terms)})",
        re.IGNORECASE,
    )
    cover_doc_keyword_re = re.compile(
        rf"(?:{_compile_inline_keyword_alternatives(cover_terms)})",
        re.IGNORECASE,
    )
    toc_title_re = re.compile(
        rf"^\s*(?:{_compile_heading_alternatives(toc_terms)})",
        re.IGNORECASE,
    )
    caption_prefix_re = _compile_caption_prefix_re(figure_terms, table_terms)
    standalone_figure_caption_re = _compile_standalone_figure_caption_re(figure_terms)
    figure_prose_ref_re = re.compile(
        rf"(?:{_compile_inline_keyword_alternatives(prose_ref_terms)})",
        re.IGNORECASE,
    )
    return CompiledDatasheetSemantics(
        config=config,
        feature_list_heading_re=feature_list_heading_re,
        major_chapter_heading_re=major_chapter_heading_re,
        cover_doc_keyword_re=cover_doc_keyword_re,
        toc_title_re=toc_title_re,
        caption_prefix_re=caption_prefix_re,
        standalone_figure_caption_re=standalone_figure_caption_re,
        figure_prose_ref_re=figure_prose_ref_re,
        figure_label_terms=figure_terms,
        table_label_terms=table_terms,
        figure_labels_lower=frozenset(term.lower() for term in figure_terms),
        table_labels_lower=frozenset(term.lower() for term in table_terms),
    )


def _read_and_validate_yaml(config_path: Path) -> DatasheetSemanticsConfig:
    if not config_path.is_file():
        raise ValueError(f"数据手册语义词表文件不存在: {config_path}")
    try:
        raw_text = config_path.read_text(encoding="utf-8")
        payload = yaml.safe_load(raw_text)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"读取或解析数据手册语义词表 YAML 失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("数据手册语义词表 YAML 顶层必须为键值映射对象。")
    try:
        return DatasheetSemanticsConfig.model_validate(payload)
    except ValidationError as exc:
        raise ValueError(f"数据手册语义词表配置校验失败: {exc}") from exc


@lru_cache(maxsize=1)
def _load_default_semantics_config() -> DatasheetSemanticsConfig:
    return _read_and_validate_yaml(DEFAULT_DATASHEET_SEMANTICS_PATH)


@lru_cache(maxsize=1)
def _load_default_compiled_semantics() -> CompiledDatasheetSemantics:
    return compile_datasheet_semantics(_load_default_semantics_config())


def load_datasheet_semantics(path: Path | str | None = None) -> DatasheetSemanticsConfig:
    """加载并严格校验三语数据手册语义词表；缺省读取仓库默认配置并缓存。"""
    if path is None:
        return _load_default_semantics_config()
    return _read_and_validate_yaml(Path(path))


def get_datasheet_semantics() -> CompiledDatasheetSemantics:
    """获取缓存后的默认三语编译语义集合。"""
    return _load_default_compiled_semantics()


def feature_list_heading_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().feature_list_heading_re


def is_feature_list_heading_text(text: str) -> bool:
    """判断短标题是否属于特征/应用类列表双栏区块标题，排除带句尾标点的长正文句。"""
    cleaned = (text or "").strip()
    if (
        not cleaned
        or "\n" in cleaned
        or len(cleaned) > _MAX_FEATURE_LIST_HEADING_CHARS
        or cleaned.endswith(_NON_HEADING_TERMINATORS)
    ):
        return False
    return bool(feature_list_heading_regex().match(cleaned))


def major_chapter_heading_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().major_chapter_heading_re


def cover_doc_keyword_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().cover_doc_keyword_re


def toc_title_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().toc_title_re


def is_multilang_toc_title_text(text: str) -> bool:
    """识别中/英/俄三语目录标题，同时排除带页码的目录项与长正文句。"""
    cleaned = (text or "").strip()
    if (
        not cleaned
        or "\n" in cleaned
        or len(cleaned) > _MAX_TOC_TITLE_CHARS
        or cleaned.endswith(_NON_HEADING_TERMINATORS)
        or parse_toc_entry_text(cleaned) is not None
    ):
        return False
    return bool(toc_title_regex().match(cleaned))


def caption_prefix_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().caption_prefix_re


def standalone_figure_caption_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().standalone_figure_caption_re


def figure_prose_ref_regex() -> re.Pattern[str]:
    return get_datasheet_semantics().figure_prose_ref_re


def multilang_caption_labels() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回（图注标签词表, 表题标签词表），均按长度降序排列。"""
    compiled = get_datasheet_semantics()
    return compiled.figure_label_terms, compiled.table_label_terms
