"""规则助手一期的规则模型（纯函数、无 I/O）。

把档位（``profiles.Profile``）按“维度 × 标签 × 动作”呈现给普通员工和本机 AI 工具：

- ``LABEL_CATALOG``：标签目录，每个标签属于一个维度（主体、能反查主体的标识、锁定、
  业务数据、公开信息、内部判断），带中文名、识别来源与提示；
- 三个动词 ``replace`` / ``keep`` / ``block``，分别对应档位动作 redact / pass / block；
- ``parse_draft``：把 AI 产出的规则草案当不可信输入严格解析；
- ``compile_profile_spec``：从当前生效档位编译出完整、无 base、fail-closed 的内联档位；
- ``validate_profile_spec``：管理端 PUT/PATCH 与规则助手共用的档位声明校验；
- ``diff_profiles``：改前改后的中文差异，标出放宽项；
- ``build_prompt`` / ``prompt_self_check``：只含规则结构的提示词与发出前自检。

本模块不读文件、不访问网络，也不 import ``tuomin_gateway.service``（避免循环依赖）。
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from tuomin_gateway.generalizers import GENERALIZERS
from tuomin_gateway.policy import dimensions_from_profile
from tuomin_gateway.profiles import (
    BLOCK,
    GENERALIZE,
    PASS,
    REDACT,
    WARN,
    Profile,
    is_fully_reversible,
    resolve_named_profile,
)
from tuomin_gateway.roles import ROLE_SETS
from tuomin_gateway.schemas import DetectionSpan

DRAFT_FORMAT = "tuomin-rule-draft-v1"
COMPILED_PROFILE_NAME = "rule_assistant"

# 草案与界面的三个动词。一期不支持 generalize。
VERB_REPLACE = "replace"
VERB_KEEP = "keep"
VERB_BLOCK = "block"
VERB_DEPENDS = "depends"  # 只出现在 current_actions/diff 里：结果随风险级别不同
DRAFT_VERBS = frozenset({VERB_REPLACE, VERB_KEEP, VERB_BLOCK})

_VERB_TO_ACTION = {VERB_REPLACE: REDACT, VERB_KEEP: PASS, VERB_BLOCK: BLOCK}
_ACTION_TO_VERB = {
    REDACT: VERB_REPLACE,
    GENERALIZE: VERB_REPLACE,
    PASS: VERB_KEEP,
    WARN: VERB_KEEP,
    BLOCK: VERB_BLOCK,
}

VERB_NAMES = {
    VERB_REPLACE: "替换",
    VERB_KEEP: "保留明文",
    VERB_BLOCK: "替换并禁止外发",
    VERB_DEPENDS: "视风险级别而定",
}

# 结尾用 \Z 而不是 $：$ 在结尾换行符前也算匹配，"CREDENTIAL\n" 会被当成合法标签。
LABEL_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,31}\Z")
MAX_DRAFT_BYTES = 32 * 1024
MAX_DRAFT_ACTIONS = 64
MAX_NOTE_CHARS = 500
_TARGET_PATTERN = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}\Z")
_BASE_VERSION_PATTERN = re.compile(r"^[0-9a-f]{8,64}\Z")
_DRAFT_KEYS = frozenset({"format", "target", "base_version", "actions", "note"})
_DRAFT_REQUIRED = frozenset({"format", "target", "base_version", "actions"})

# --- 维度与标签目录 -----------------------------------------------------------

DIMENSIONS: tuple[dict[str, str], ...] = (
    {"key": "entity", "name": "主体"},
    {"key": "identifier", "name": "能反查主体的标识"},
    {"key": "locked", "name": "锁定"},
    {"key": "data", "name": "业务数据"},
    {"key": "public", "name": "公开信息"},
    {"key": "semantic", "name": "内部判断"},
)
DIMENSION_NAMES = {item["key"]: item["name"] for item in DIMENSIONS}
CUSTOM_DIMENSION = "custom"
CUSTOM_DIMENSION_NAME = "自定义标签"

_RULES = "rules"
_NER = "ner"
_DICT = "dictionary"


def _entry(
    label: str,
    name: str,
    dimension: str,
    sources: tuple[str, ...],
    *,
    keep_allowed: bool = True,
    hint: str = "",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "label": label,
        "name": name,
        "dimension": dimension,
        "sources": list(sources),
        "keep_allowed": keep_allowed,
    }
    if hint:
        item["hint"] = hint
    return item


# sources 依据代码：规则层（detectors/rules.py 的 RuleDetector 与 PublicContextRuleDetector）、
# NER（detectors/ner.py 的 LABEL_MAP）；词典可以给任何标签录条目，所以每项都带 dictionary。
LABEL_CATALOG: tuple[dict[str, Any], ...] = (
    # 主体
    _entry("ORG", "单位名称", "entity", (_NER, _DICT),
           hint="词典外的单位名只能靠 NER 识别，可能漏识别"),
    _entry("SUPPLIER", "交易对手单位", "entity", (_RULES, _DICT),
           hint="规则按甲方、乙方、供应商等线索识别出的单位名用这个标签"),
    _entry("CUSTOMER", "客户", "entity", (_DICT,), hint="只能靠词典识别"),
    _entry("PERSON", "人名", "entity", (_NER, _DICT)),
    _entry("PROJECT", "项目名称", "entity", (_DICT,), hint="只能靠词典识别"),
    _entry("DEPARTMENT", "部门名称", "entity", (_DICT,), hint="只能靠词典识别"),
    # 能反查主体的标识
    _entry("ORG_CODE", "统一社会信用代码", "identifier", (_RULES, _DICT),
           hint="一个代码唯一对应一家单位"),
    _entry("BANK_ACCOUNT", "银行账号", "identifier", (_RULES, _DICT),
           hint="账号能反查开户单位"),
    _entry("CONTACT", "电话与邮箱", "identifier", (_RULES, _DICT),
           hint="邮箱后缀常是单位域名"),
    _entry("ID_CARD", "身份证号", "identifier", (_RULES, _DICT)),
    # 锁定：只能替换或禁止外发
    _entry("CREDENTIAL", "密钥与口令", "locked", (_RULES, _DICT), keep_allowed=False,
           hint="锁定，不能保留明文"),
    _entry("SYSTEM_URL", "内部系统地址", "locked", (_RULES, _DICT), keep_allowed=False,
           hint="锁定，不能保留明文"),
    # 业务数据
    _entry("AMOUNT", "金额", "data", (_RULES, _DICT)),
    _entry("DATE", "日期", "data", (_RULES, _DICT)),
    _entry("DISCOUNT_RATE", "费率与折扣", "data", (_RULES, _DICT)),
    _entry("CONTRACT_ID", "合同编号", "data", (_RULES, _DICT),
           hint="编号前缀常是单位缩写，保留可能反查单位"),
    _entry("BID_ID", "招标编号", "data", (_DICT,),
           hint="编号前缀常是单位缩写，保留可能反查单位"),
    _entry("ADDRESS", "具体地址", "data", (_NER, _DICT), hint="具体地址能定位单位"),
    _entry("LAND_PARCEL", "地块编号", "data", (_DICT,), hint="地块编号是公开可查的，能定位项目"),
    _entry("ROLE_TITLE", "职务", "data", (_DICT,), hint="职务加单位类型可能指向具体的人"),
    # 公开信息
    _entry("COURT", "法院名称", "public", (_DICT,)),
    _entry("ARBITRATION", "仲裁机构", "public", (_DICT,)),
    _entry("STATUTE", "法律法规", "public", (_DICT,)),
    _entry("PUBLIC_REGION", "公开地名", "public", (_RULES, _DICT),
           hint="地名与金额、日期组合起来可能缩小到一家单位"),
    _entry("PUBLIC_AUTHORITY", "政府机关", "public", (_RULES, _DICT)),
    # 内部判断
    _entry("INTERNAL_OPINION", "内部意见", "semantic", (_DICT,)),
    _entry("LEGAL_STRATEGY", "法律策略", "semantic", (_DICT,)),
    _entry("RISK_JUDGMENT", "风险判断", "semantic", (_DICT,)),
    _entry("NEGOTIATION_FLOOR", "谈判底线", "semantic", (_DICT,)),
    _entry("NEGOTIATION_STRATEGY", "谈判策略", "semantic", (_DICT,)),
    _entry("NEGOTIATION_POSITION", "谈判立场", "semantic", (_DICT,)),
    _entry("INTERNAL_PROCESS", "内部流程", "semantic", (_DICT,)),
)

_CATALOG_BY_LABEL: dict[str, dict[str, Any]] = {item["label"]: item for item in LABEL_CATALOG}
CATALOG_LABELS: tuple[str, ...] = tuple(item["label"] for item in LABEL_CATALOG)
LOCKED_LABELS = frozenset(item["label"] for item in LABEL_CATALOG if not item["keep_allowed"])
_TEMPLATE_KEEP_DIMENSIONS = frozenset({"data", "public"})

# “只断开单位关联”模板默认保留明文的标签。
TEMPLATE_DEFAULT_KEEP: frozenset[str] = frozenset(
    {"AMOUNT", "DATE", "DISCOUNT_RATE"}
    | {item["label"] for item in LABEL_CATALOG if item["dimension"] == "public"}
)
TEMPLATE_KEEP_OPTIONS: tuple[str, ...] = tuple(
    item["label"] for item in LABEL_CATALOG if item["dimension"] in _TEMPLATE_KEEP_DIMENSIONS
)

_STRONG_WARNING = (
    "放宽后真实的单位、人员或其标识会以明文发给 AI，可直接反查到主体，"
    "与“断开主体与数据的关联”的做法相反，请确认确有必要"
)
_CUSTOM_WARNING = "目录外的自定义标签（多来自词典），保留后词典里这一类条目会以明文发出"
_UNBLOCK_WARNING = "原本含此类内容的请求禁止外发，改后会以占位符外发，请确认确有必要"


def catalog() -> list[dict[str, Any]]:
    """标签目录的深拷贝（调用方随意修改不影响模块常量）。"""
    return copy.deepcopy(list(LABEL_CATALOG))


def dimension_of(label: str) -> str:
    item = _CATALOG_BY_LABEL.get(label)
    return item["dimension"] if item else CUSTOM_DIMENSION


# --- 当前处理方式 -------------------------------------------------------------

# 合成 span 覆盖全部风险级别：只比较 low 与 high 会漏掉 min_risk="critical" 这类档位
# （high 与 low 都放行、critical 却替换），编译时被当成 keep 就成了未经确认的放宽。
_PROBE_RISKS = ("low", "medium", "high", "critical", "unknown")


def _probe(label: str, risk: str) -> DetectionSpan:
    return DetectionSpan(
        start=0, end=1, label=label, confidence=1.0, source="rule_assistant",
        detector_version="rule-assistant-probe", text_hash="", risk_level=risk,
    )


def _label_state(profile: Profile, label: str) -> tuple[str, bool]:
    """返回 (动词, 是否泛化)。动词是 replace/keep/block/depends。"""
    decisions = [profile.decide(_probe(label, risk)) for risk in _PROBE_RISKS]
    verbs = {_ACTION_TO_VERB.get(decision, VERB_REPLACE) for decision in decisions}
    verb = verbs.pop() if len(verbs) == 1 else VERB_DEPENDS
    return verb, GENERALIZE in decisions


def label_verb(profile: Profile, label: str) -> str:
    return _label_state(profile, label)[0]


def current_actions(profile: Profile) -> dict[str, str]:
    """目录每个标签在该档位下的动词（replace/keep/block/depends）。"""
    return {label: label_verb(profile, label) for label in CATALOG_LABELS}


def current_action_details(profile: Profile) -> dict[str, dict[str, Any]]:
    """同 ``current_actions``，泛化的标签额外带 ``generalized: true``。"""
    details: dict[str, dict[str, Any]] = {}
    for label in CATALOG_LABELS:
        verb, generalized = _label_state(profile, label)
        item: dict[str, Any] = {"verb": verb}
        if generalized:
            item["generalized"] = True
        details[label] = item
    return details


# --- 模板 ---------------------------------------------------------------------


def template_actions(
    keep: Iterable[str] | None = None, current: Profile | None = None
) -> dict[str, str]:
    """“只断开单位关联”模板：返回目录全部标签的动词。

    ``keep`` 只能含业务数据、公开信息维度的标签；``None`` 表示默认集合。
    给出 ``current`` 时，模板要替换、而当前已是 ``block`` 的标签保持 ``block``：
    模板只负责断开单位关联，不顺带撤掉场景预设里的禁止外发。
    """
    if keep is None:
        keep_set = set(TEMPLATE_DEFAULT_KEEP)
    else:
        if isinstance(keep, (str, bytes)):
            raise ValueError("keep 必须是标签列表")
        keep_set = set()
        for label in keep:
            if not isinstance(label, str) or label not in _CATALOG_BY_LABEL:
                raise ValueError("keep 里有不认识的标签")
            if _CATALOG_BY_LABEL[label]["dimension"] not in _TEMPLATE_KEEP_DIMENSIONS:
                raise ValueError(f"{label} 不属于业务数据或公开信息，模板不能保留它")
            keep_set.add(label)
    result: dict[str, str] = {}
    for item in LABEL_CATALOG:
        label = item["label"]
        if item["dimension"] in _TEMPLATE_KEEP_DIMENSIONS and label in keep_set:
            result[label] = VERB_KEEP
        elif current is not None and label_verb(current, label) == VERB_BLOCK:
            result[label] = VERB_BLOCK
        else:
            result[label] = VERB_REPLACE
    return result


# --- 草案解析 -----------------------------------------------------------------


class RuleDraftError(ValueError):
    """草案不合法。message 为中文，不回显草案内容。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class RuleDraft:
    target: str
    base_version: str
    actions: dict[str, str]
    note: str = ""


_FENCE = re.compile(r"```[ \t]*([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RuleDraftError("duplicate_key", "草案里有重复的字段")
        result[key] = value
    return result


def _reject_constant(_name: str) -> Any:
    raise RuleDraftError("invalid_json", "草案不是合法的 JSON")


def _extract_draft_json(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("{"):
        return stripped
    candidates = [
        match.group(2)
        for match in _FENCE.finditer(text)
        if match.group(1).lower() in {"", "json"} and DRAFT_FORMAT in match.group(2)
    ]
    if not candidates:
        raise RuleDraftError(
            "no_draft", f"没有找到包含 {DRAFT_FORMAT} 的 ```json 代码块"
        )
    if len(candidates) > 1:
        raise RuleDraftError("multiple_drafts", "找到多个规则草案代码块，请只保留一个")
    return candidates[0]


def parse_draft(text: str) -> RuleDraft:
    """严格解析 AI 产出的规则草案（不可信输入）。"""
    if not isinstance(text, str):
        raise RuleDraftError("invalid_input", "草案必须是文本")
    if len(text.encode("utf-8")) > MAX_DRAFT_BYTES:
        raise RuleDraftError("too_large", "草案超过 32 KB，请只粘贴规则草案代码块")
    raw = _extract_draft_json(text)
    try:
        data = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except RuleDraftError:
        raise
    except (ValueError, RecursionError):
        raise RuleDraftError("invalid_json", "草案不是合法的 JSON") from None
    if not isinstance(data, dict):
        raise RuleDraftError("invalid_schema", "草案必须是一个 JSON 对象")
    if set(data) - _DRAFT_KEYS:
        raise RuleDraftError(
            "unknown_field", "草案里有多余的字段，只允许 format、target、base_version、actions、note"
        )
    if _DRAFT_REQUIRED - set(data):
        raise RuleDraftError(
            "missing_field", "草案缺少必填字段（format、target、base_version、actions）"
        )
    if data["format"] != DRAFT_FORMAT:
        raise RuleDraftError("bad_format", f"format 必须是 {DRAFT_FORMAT}")
    target = data["target"]
    if not isinstance(target, str) or not _TARGET_PATTERN.fullmatch(target):
        raise RuleDraftError("bad_target", "target 不合法，请照抄提示词里给出的值")
    base_version = data["base_version"]
    if not isinstance(base_version, str) or not _BASE_VERSION_PATTERN.fullmatch(base_version):
        raise RuleDraftError("bad_base_version", "base_version 不合法，请照抄提示词里给出的值")
    note = data.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS:
        raise RuleDraftError("bad_note", f"note 必须是不超过 {MAX_NOTE_CHARS} 字的文字")
    actions = data["actions"]
    if not isinstance(actions, dict):
        raise RuleDraftError("invalid_schema", "actions 必须是“标签: 动作”的对象")
    if not actions:
        raise RuleDraftError("empty_actions", "actions 不能为空")
    if len(actions) > MAX_DRAFT_ACTIONS:
        raise RuleDraftError("too_many_actions", f"actions 最多 {MAX_DRAFT_ACTIONS} 项")
    checked: dict[str, str] = {}
    for label, verb in actions.items():
        if not isinstance(label, str) or not LABEL_PATTERN.fullmatch(label):
            raise RuleDraftError("bad_label", "actions 里有格式不对的标签（应为大写字母、数字、下划线）")
        if not isinstance(verb, str) or verb not in DRAFT_VERBS:
            raise RuleDraftError("bad_verb", "动作只能是 replace、keep、block")
        if verb == VERB_KEEP and label in LOCKED_LABELS:
            raise RuleDraftError("locked_label", f"{label} 属于锁定类，只能替换或禁止外发")
        checked[label] = verb
    return RuleDraft(
        target=target,
        base_version=base_version,
        actions=dict(sorted(checked.items())),
        note=note,
    )


# --- 档位声明校验 -------------------------------------------------------------

_PROFILE_FIELDS = {item.name for item in fields(Profile)}
_SPEC_KEYS = _PROFILE_FIELDS | {"base"}
_PROFILE_ACTIONS = frozenset({REDACT, PASS, BLOCK, GENERALIZE, WARN})
_RISK_LEVELS = frozenset({"low", "medium", "high", "critical"})
_SCOPES = frozenset({"document", "session"})
_SEVERITY_RANK = {"info": 1, "warn": 2, "critical": 3}
_BOOL_FIELDS = (
    "use_ner",
    "ner_required",
    "refill_strict",
    "scan_injection",
    "scan_input_secrets",
    "check_tool_results",
    "scan_output_secrets",
    "scan_output_pii",
    "block_on_hallucinated_placeholder",
)


def _known_name(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    try:
        resolve_named_profile(name)
    except KeyError:
        return False
    return True


def _check_label_list(key: str, value: Any) -> None:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"{key} 必须是标签列表")
    for label in value:
        if not isinstance(label, str) or not LABEL_PATTERN.fullmatch(label):
            raise ValueError(f"{key} 里有格式不对的标签")


def _check_label_map(key: str, value: Any, allowed: Iterable[str], what: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{key} 必须是“标签: {what}”的对象")
    allowed_set = set(allowed)
    for label, item in value.items():
        if not isinstance(label, str) or not LABEL_PATTERN.fullmatch(label):
            raise ValueError(f"{key} 里有格式不对的标签")
        if not isinstance(item, str) or item not in allowed_set:
            raise ValueError(f"{key} 里 {label} 的{what}不认识（可选：{'、'.join(sorted(allowed_set))}）")


def _build_profile(spec: dict[str, Any]) -> Profile:
    """与 ``service.registry._profile_from_spec`` 对内联 dict 的构造方式一致。"""
    data = dict(spec)
    base = resolve_named_profile(data.pop("base")) if "base" in data else None
    for key in ("labels", "deny_labels"):
        if key in data and data[key] is not None:
            data[key] = frozenset(data[key])
    for key in ("action", "generalize"):
        if key in data:
            data[key] = dict(data[key])
    if base is not None:
        if data.get("use_ner") is False and "ner_required" not in data:
            data["ner_required"] = False
        return replace(base, **data)
    data.setdefault("name", "custom")
    return Profile(**data)


def validate_profile_spec(spec: Any) -> None:
    """严格校验应用的 profile 声明；失败抛 ``ValueError``（中文原因）。"""
    if isinstance(spec, str):
        if not _known_name(spec):
            raise ValueError("profile 名称不认识，请使用内置档位、敏感级或场景名")
        return
    if not isinstance(spec, dict):
        raise ValueError("profile 必须是档位名称或对象")
    extra = set(spec) - _SPEC_KEYS
    if extra:
        raise ValueError(f"profile 里有不认识的字段：{'、'.join(sorted(str(k) for k in extra))}")
    if "base" in spec and not _known_name(spec["base"]):
        raise ValueError("profile.base 必须是已知的档位名称")
    if "name" in spec and (not isinstance(spec["name"], str) or not spec["name"].strip()
                           or len(spec["name"]) > 64):
        raise ValueError("profile.name 必须是不超过 64 字的非空文字")
    if "action" in spec:
        _check_label_map("action", spec["action"], _PROFILE_ACTIONS, "动作")
        for label in sorted(LOCKED_LABELS):
            if spec["action"].get(label) in {PASS, WARN}:
                raise ValueError(f"{label} 属于锁定类，action 不能写 pass 或 warn")
    if "generalize" in spec:
        _check_label_map("generalize", spec["generalize"], GENERALIZERS, "泛化方式")
    if "min_risk" in spec and spec["min_risk"] not in _RISK_LEVELS:
        raise ValueError("min_risk 只能是 low、medium、high、critical")
    if "labels" in spec and spec["labels"] is not None:
        _check_label_list("labels", spec["labels"])
    if "deny_labels" in spec:
        _check_label_list("deny_labels", spec["deny_labels"])
    if "roles" in spec and (not isinstance(spec["roles"], str)
                            or (spec["roles"] and spec["roles"] not in ROLE_SETS)):
        raise ValueError(f"roles 只能为空或 {'、'.join(sorted(ROLE_SETS))}")
    if "scope" in spec and spec["scope"] not in _SCOPES:
        raise ValueError("scope 只能是 document 或 session")
    if "alert_min_severity" in spec and spec["alert_min_severity"] not in _SEVERITY_RANK:
        raise ValueError("alert_min_severity 只能是 info、warn、critical")
    if "block_min_severity" in spec and (
        spec["block_min_severity"] is not None
        and spec["block_min_severity"] not in _SEVERITY_RANK
    ):
        raise ValueError("block_min_severity 只能为空或 info、warn、critical")
    for key in _BOOL_FIELDS:
        if key in spec and not isinstance(spec[key], bool):
            raise ValueError(f"{key} 必须是 true 或 false")
    try:
        profile = _build_profile(spec)
        # 检测层一致性（ner_required 必须同时 use_ner）由五维模型把关。
        dimensions_from_profile(profile)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("profile 无法构造，请检查字段取值") from exc


def locked_labels_exposed(profile: Profile) -> list[str]:
    """该档位下没有一律替换或禁止外发的锁定标签（明文或视风险而定）。

    ``validate_profile_spec`` 只拒绝 action 里显式写 pass/warn；labels 白名单、
    deny_labels、min_risk 也能让锁定标签放行，规则助手的回滚等写入路径用它把关。
    """
    return [label for label in sorted(LOCKED_LABELS)
            if label_verb(profile, label) not in {VERB_REPLACE, VERB_BLOCK}]


# --- 编译 ---------------------------------------------------------------------

_COPIED_FIELDS = (
    "ner_required",
    "scope",
    "refill_strict",
    "roles",
    "scan_injection",
    "scan_input_secrets",
    "check_tool_results",
    "scan_output_secrets",
    "scan_output_pii",
    "block_on_hallucinated_placeholder",
    "alert_min_severity",
    "block_min_severity",
)


def _check_actions(actions: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(actions, Mapping):
        raise ValueError("actions 必须是“标签: 动作”的对象")
    checked: dict[str, str] = {}
    for label, verb in actions.items():
        if not isinstance(label, str) or not LABEL_PATTERN.fullmatch(label):
            raise ValueError("actions 里有格式不对的标签")
        if verb not in DRAFT_VERBS:
            raise ValueError("动作只能是 replace、keep、block")
        if verb == VERB_KEEP and label in LOCKED_LABELS:
            raise ValueError(f"{label} 属于锁定类，只能替换或禁止外发")
        checked[label] = verb
    return checked


def compile_profile_spec(
    current: Profile, actions: Mapping[str, str], *, ner_available: bool = True,
) -> dict[str, Any]:
    """从当前生效档位出发叠加 ``actions``，产出完整、无 base 的内联档位声明。

    ``ner_available=False``（不带模型的 Lite 构建）时编译出不用 NER 的档位，否则
    规则一改，没有模型的工作台就会因“检测器未就绪”拦下所有外发；当前档位要求
    NER 时 ``validate_profile_spec`` 会拒绝，不会悄悄放宽。

    fail-closed：``labels=None``、``min_risk="low"``、``deny_labels=[]``、``generalize={}``，
    目录每个标签都写显式动作；目录外且没写动作的标签（以后新增的、自定义词典标签）默认替换。
    """
    overlay = _check_actions(actions)
    verbs: dict[str, str] = {}
    for label, verb in current_actions(current).items():
        verbs[label] = VERB_REPLACE if verb == VERB_DEPENDS else verb
    # 目录外、当前档位显式写了动作的标签沿用（同样映射成三动词）。
    for label, action in current.action.items():
        if label in _CATALOG_BY_LABEL or not LABEL_PATTERN.fullmatch(label):
            continue
        verbs[label] = _ACTION_TO_VERB.get(action, VERB_REPLACE)
    verbs.update(overlay)
    for label in LOCKED_LABELS:
        if verbs.get(label) == VERB_KEEP:  # 当前档位放行锁定标签时也收紧回替换
            verbs[label] = VERB_REPLACE
    spec: dict[str, Any] = {
        "name": COMPILED_PROFILE_NAME,
        "labels": None,
        "deny_labels": [],
        "min_risk": "low",
        "action": {label: _VERB_TO_ACTION[verb] for label, verb in sorted(verbs.items())},
        "generalize": {},
        "use_ner": bool(ner_available),
    }
    for key in _COPIED_FIELDS:
        spec[key] = getattr(current, key)
    validate_profile_spec(spec)
    if not is_fully_reversible(_build_profile(spec)):
        raise ValueError("编译出的规则含不可逆泛化")
    return spec


# --- 差异 ---------------------------------------------------------------------

_BOOL_RELAX_FIELDS = (
    "use_ner",
    "ner_required",
    "rules_required",
    "declared_dictionary_required",
    "refill_strict",
    "scan_injection",
    "scan_input_secrets",
    "check_tool_results",
    "scan_output_secrets",
    "scan_output_pii",
    "block_on_hallucinated_placeholder",
)


def _comparable_fields(profile: Profile) -> dict[str, Any]:
    """``dimensions_from_profile`` 中标签相关字段（labels/deny_labels/action/min_risk/
    generalize）之外的全部字段，按 Profile 字段名铺平。"""
    dims = dimensions_from_profile(profile).to_safe_dict()
    flat: dict[str, Any] = dict(dims["detection"])  # type: ignore[arg-type]
    flat["roles"] = dims["scenario"]["roles"]  # type: ignore[index]
    flat["scope"] = dims["mapping"]["mode"]  # type: ignore[index]
    flat["refill_strict"] = dims["refill"]["strict"]  # type: ignore[index]
    flat.update(dims["guard"])  # type: ignore[arg-type]
    return flat


def _field_change(name: str, before: Any, after: Any) -> str:
    if before == after:
        return "same"
    if name in _BOOL_RELAX_FIELDS:
        return "relaxed" if before is True and after is False else "tightened"
    if name == "block_min_severity":
        # None = 守护层从不硬拦截，最宽松；阈值越高拦得越少。
        before_rank = _SEVERITY_RANK.get(before, 99) if before is not None else 99
        after_rank = _SEVERITY_RANK.get(after, 99) if after is not None else 99
        return "relaxed" if after_rank > before_rank else "tightened"
    if name == "alert_min_severity":
        before_rank = _SEVERITY_RANK.get(before, 99)
        after_rank = _SEVERITY_RANK.get(after, 99)
        return "relaxed" if after_rank > before_rank else "tightened"
    return "changed"


def _label_change(before: str, after: str) -> str:
    if before == after:
        return "same"
    if after == VERB_KEEP:
        return "relaxed"
    if before == VERB_BLOCK:
        # 去掉“禁止外发”：原来整次请求被拦，改后会带着占位符（或明文）外发。
        # 规格写的 replace↔block 记 changed 会让模板悄悄撤掉硬拦截，这里按放宽处理。
        return "relaxed"
    if after == VERB_DEPENDS:
        # 部分风险级别改为保留：按放宽处理，要求确认。
        return "tightened" if before == VERB_KEEP else "relaxed"
    if after == VERB_BLOCK:
        return "tightened"
    if before in {VERB_KEEP, VERB_DEPENDS}:
        return "tightened"
    return "changed"


def _profile_labels(profile: Profile) -> set[str]:
    labels = set(profile.action) | set(profile.generalize) | set(profile.deny_labels)
    if profile.labels is not None:
        labels |= set(profile.labels)
    return labels


def _sort_labels(labels: Iterable[str]) -> list[str]:
    order = {label: index for index, label in enumerate(CATALOG_LABELS)}
    return sorted(labels, key=lambda label: (order.get(label, len(order)), label))


def diff_profiles(old: Profile, new: Profile) -> dict[str, Any]:
    """改前改后的差异；``relaxed`` 列出需要用户逐项确认的放宽项。"""
    labels = set(CATALOG_LABELS) | _profile_labels(old) | _profile_labels(new)
    rows: list[dict[str, Any]] = []
    relaxed: list[str] = []
    tightened: list[str] = []
    changed_count = 0
    for label in _sort_labels(labels):
        before = label_verb(old, label)
        after = label_verb(new, label)
        change = _label_change(before, after)
        item = _CATALOG_BY_LABEL.get(label)
        custom = item is None
        dimension = CUSTOM_DIMENSION if custom else item["dimension"]
        warning = ""
        if change == "relaxed" and before == VERB_BLOCK and after == VERB_REPLACE:
            warning = _UNBLOCK_WARNING
        elif change == "relaxed":
            if dimension in {"entity", "identifier"}:
                warning = _STRONG_WARNING
            elif custom:
                warning = _CUSTOM_WARNING
            elif item.get("hint"):
                warning = item["hint"]
        rows.append(
            {
                "label": label,
                "name": label if custom else item["name"],
                "dimension": dimension,
                "before": before,
                "after": after,
                "change": change,
                "custom": custom,
                "warning": warning,
            }
        )
        if change == "relaxed":
            relaxed.append(label)
        elif change == "tightened":
            tightened.append(label)
        if change != "same":
            changed_count += 1
    field_rows: list[dict[str, Any]] = []
    old_fields = _comparable_fields(old)
    new_fields = _comparable_fields(new)
    for name in old_fields:
        before, after = old_fields[name], new_fields.get(name)
        change = _field_change(name, before, after)
        if change == "same":
            continue
        field_rows.append({"field": name, "before": before, "after": after, "change": change})
        changed_count += 1
        if change == "relaxed":
            relaxed.append(f"field:{name}")
        elif change == "tightened":
            tightened.append(f"field:{name}")
    return {
        "labels": rows,
        "fields": field_rows,
        "relaxed": relaxed,
        "tightened": tightened,
        "changed_count": changed_count,
    }


# --- 提示词 -------------------------------------------------------------------

_SOURCE_NAMES = {_RULES: "规则", _NER: "模型", _DICT: "词典"}
_GENERIC_TARGET_LABELS = {"files": "文件工作台与剪贴板", "agent": "AI 工具"}
_OTHER_TARGET_LABEL = "其他应用"


def _cell(text: str) -> str:
    return text.replace("|", "｜").replace("\n", " ")


def build_prompt(
    target_key: str,
    target_label: str,
    profile: Profile,
    dictionary_counts: Mapping[str, int],
    base_version: str,
) -> str:
    """生成发给本机 AI 工具的中文提示词。只含规则结构，不含词典原值、路径、应用显示名。"""
    if not isinstance(target_key, str) or not _TARGET_PATTERN.fullmatch(target_key):
        raise ValueError("target 不合法")
    if not isinstance(base_version, str) or not _BASE_VERSION_PATTERN.fullmatch(base_version):
        raise ValueError("base_version 不合法")
    # 提示词里只用通用的目标名；调用方传来的名称含路径分隔符时一律换成通用名。
    label = target_label if isinstance(target_label, str) else ""
    if (not label.strip() or len(label) > 40 or "/" in label or "\\" in label):
        label = _GENERIC_TARGET_LABELS.get(target_key, _OTHER_TARGET_LABEL)
    counts: dict[str, int] = {}
    for key, value in (dictionary_counts or {}).items():
        if isinstance(key, str) and LABEL_PATTERN.fullmatch(key) and isinstance(value, int) \
                and not isinstance(value, bool) and value >= 0:
            counts[key] = value

    details = current_action_details(profile)
    table = [
        "| 标签 | 中文名 | 维度 | 当前处理 | 识别来源 | 词典条数 | 提示 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in LABEL_CATALOG:
        lbl = item["label"]
        verb = details[lbl]["verb"]
        current = VERB_NAMES[verb]
        if details[lbl].get("generalized"):
            current += "（现为粗化）"
        sources = "、".join(_SOURCE_NAMES[s] for s in item["sources"])
        hint = item.get("hint", "")
        if not item["keep_allowed"]:
            hint = hint or "锁定，不能保留明文"
        table.append(
            f"| {lbl} | {item['name']} | {DIMENSION_NAMES[item['dimension']]} | {current} "
            f"| {sources} | {counts.get(lbl, 0)} | {_cell(hint)} |"
        )
    custom_labels = sorted(
        (set(counts) | {k for k in profile.action if LABEL_PATTERN.fullmatch(k)})
        - set(CATALOG_LABELS)
    )
    for lbl in custom_labels:
        current = VERB_NAMES[label_verb(profile, lbl)]
        table.append(
            f"| {lbl} | （自定义） | {CUSTOM_DIMENSION_NAME} | {current} | 词典 "
            f"| {counts.get(lbl, 0)} | 目录外的标签，没写动作时默认替换 |"
        )

    dims = "\n".join(
        f"- {item['name']}（`{item['key']}`）：" + "、".join(
            entry["label"] for entry in LABEL_CATALOG if entry["dimension"] == item["key"]
        )
        for item in DIMENSIONS
    )
    example = {
        "format": DRAFT_FORMAT,
        "target": target_key,
        "base_version": base_version,
        "actions": {"AMOUNT": "keep", "CONTRACT_ID": "replace"},
        "note": "用一两句话说明为什么这样调整（不超过 500 字，不要写真实名称）",
    }
    example_json = json.dumps(example, ensure_ascii=False, indent=2)

    sections = [
        "# 帮我调整 Tuomin 的脱敏规则",
        "",
        "## 1. 你的角色",
        f"你在帮用户调整 Tuomin（本机脱敏网关）对“{label}”使用的脱敏规则。"
        "请按顺序做三件事：先向用户提问，弄清要给 AI 看哪些内容；再用几句话给出调整方案，"
        "请用户确认；最后只输出一个规则草案代码块，由用户贴回 Tuomin 预览、试跑并确认生效。",
        "",
        "## 2. 安全约束（必须遵守）",
        "- 不要读取或打开 Tuomin 数据目录里的任何文件（令牌、词典、配置都不行），也不要去找这个目录在哪里。",
        "- 不要调用 Tuomin 的 `/admin` 或 `/api/v1/documents` 接口；规则只能由用户在 Tuomin 本机界面里确认生效。",
        "- 不要向用户索要、也不要在对话里写出任何真实的单位、人员、项目名称。需要举例时用“某公司”“某项目”这类泛称。",
        "- 词典条目只能由用户在 Tuomin 本机界面录入，你不要代写词典内容。",
        "",
        "## 3. 规则怎么写",
        "每个标签只有三种处理方式：",
        "- `replace`：替换成占位符（例如 `<ORG_001>`），AI 看不到原文，回答后 Tuomin 会在本机还原；",
        "- `keep`：保留明文，AI 能直接看到；",
        "- `block`：同样替换，并标记这次请求禁止外发。",
        "",
        "标签分六个维度：",
        dims,
        "",
        "推荐思路是“断开主体与数据的关联”：主体和能反查主体的标识一律替换，"
        "业务数据和公开信息按分析需要保留明文。这样 AI 能分析金额、日期、条款，却不知道是哪家单位。"
        "锁定维度只能用 `replace` 或 `block`。没在草案里出现的标签维持当前处理；"
        "目录外、也没写动作的标签一律替换。",
        "",
        "## 4. 当前规则",
        "\n".join(table),
        "",
        "## 5. 先问用户这些问题",
        "1. 这次要让 AI 分析哪些内容？哪些数据需要明文给 AI（例如金额、日期、费率、条款）？",
        "2. 合同编号、招标编号里是否带有单位缩写或项目简称？",
        "3. 具体地址对分析有没有用？如果用不上，保持替换即可。",
        "4. 人名、部门名称、职务是否需要保留？只保留职务能不能满足需要？",
        "5. 材料里有没有内部意见、谈判底线、法律策略这类内部判断？它们能不能发给 AI？",
        "6. 有没有词典还没收录、但必须隐藏的名称？如果有，请用户先在 Tuomin 本机界面录入词典。",
        "",
        "## 6. 风险提醒（给方案时要向用户说明）",
        "- 组合反查：金额、日期、地名同时保留时，几项合在一起可能只对应一家单位。",
        "- 编号前缀：合同编号、招标编号的前缀常是单位缩写，保留编号可能暴露单位。",
        "- 词典之外的单位名只能靠模型识别，可能有漏网的，保留越多风险越大。",
        "- 规则放宽后，已打开的代理会话仍用旧规则，需要新建会话才生效。",
        "",
        "## 7. 输出格式",
        "确认方案后，只输出一个 ```json 代码块，不要输出第二个代码块。字段要求：",
        f"- `format` 固定为 `{DRAFT_FORMAT}`；",
        f"- `target` 照抄 `{target_key}`，`base_version` 照抄 `{base_version}`，都不要改；",
        "- `actions` 只写要调整的标签，值只能是 `replace`、`keep`、`block`，至少 1 项、最多 64 项；",
        "- `note` 选填，不超过 500 字，不要写真实名称；",
        "- 不要加其他字段。",
        "",
        "示例：",
        "```json",
        example_json,
        "```",
    ]
    return "\n".join(sections) + "\n"


_HIDDEN = "[已隐藏]"


def prompt_self_check(prompt: str, detectors: Iterable[Any]) -> tuple[str, int]:
    """用检测器（词典 + 规则）扫描提示词，命中片段替换为 ``[已隐藏]``。

    返回（新文本，命中数）。目录、中文名与静态文案不应命中；命中说明有东西混进来了。
    """
    ranges: list[tuple[int, int]] = []
    for detector in detectors:
        for span in detector.detect(prompt):
            if 0 <= span.start < span.end <= len(prompt):
                ranges.append((span.start, span.end))
    if not ranges:
        return prompt, 0
    ranges.sort()
    merged: list[list[int]] = []
    for start, end in ranges:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(prompt[cursor:start])
        parts.append(_HIDDEN)
        cursor = end
    parts.append(prompt[cursor:])
    return "".join(parts), len(merged)
