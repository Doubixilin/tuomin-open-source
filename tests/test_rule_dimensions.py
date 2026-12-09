import json
import re
from dataclasses import replace

import pytest

from tuomin_gateway import rule_dimensions as rd
from tuomin_gateway.detectors.dictionary import DictionaryDetector
from tuomin_gateway.detectors.ner import LABEL_MAP
from tuomin_gateway.detectors.rules import PublicContextRuleDetector, RuleDetector
from tuomin_gateway.profiles import (
    PRESETS,
    SCENARIO_PRESETS,
    SENSITIVITY_PRESETS,
    Profile,
    apply_profile,
    get_profile,
    is_fully_reversible,
    profile_for_scenario,
    profile_for_sensitivity,
)
from tuomin_gateway.schemas import DetectionSpan
from tuomin_gateway.service.registry import _profile_from_spec


ALL_PRESETS = {
    **{f"preset:{k}": v for k, v in PRESETS.items()},
    **{f"sensitivity:{k}": v for k, v in SENSITIVITY_PRESETS.items()},
    **{f"scenario:{k}": v for k, v in SCENARIO_PRESETS.items()},
}

BASE = "a1b2c3d4e5f6"


def _span(label: str, risk: str = "high") -> DetectionSpan:
    return DetectionSpan(
        start=0, end=2, label=label, confidence=1.0, source="test",
        detector_version="t", text_hash="h", risk_level=risk,
    )


def _draft(actions, **extra) -> str:
    payload = {"format": rd.DRAFT_FORMAT, "target": "files", "base_version": BASE,
               "actions": actions, **extra}
    return json.dumps(payload, ensure_ascii=False)


def _fenced(body: str) -> str:
    return f"方案如下：\n\n```json\n{body}\n```\n\n以上。"


# --- 目录 ---------------------------------------------------------------------


def test_catalog_covers_every_rule_and_ner_label():
    catalog_labels = {item["label"] for item in rd.catalog()}
    rule_labels = {pattern[1] for pattern in RuleDetector._PATTERNS}
    public_labels = {pattern[1] for pattern in PublicContextRuleDetector._PATTERNS}
    ner_labels = set(LABEL_MAP.values())

    assert rule_labels | public_labels | ner_labels <= catalog_labels
    # 私钥整块识别在 _PATTERNS 之外单独产出 CREDENTIAL。
    assert "CREDENTIAL" in catalog_labels
    by_label = {item["label"]: item for item in rd.catalog()}
    for label in rule_labels | public_labels:
        assert "rules" in by_label[label]["sources"], label
    for label in ner_labels:
        assert "ner" in by_label[label]["sources"], label


def test_catalog_labels_detected_on_sample_text_are_catalogued():
    text = (
        "甲方：某某建设集团有限公司，统一社会信用代码：91110000MA01ABCD2X，"
        "联系电话 13800138000，邮箱 test@example.com，合同金额 120 万元，"
        "签订日期 2026年1月2日，北京市朝阳区人民政府。"
    )
    found = {s.label for s in RuleDetector().detect(text)}
    found |= {s.label for s in PublicContextRuleDetector().detect(text)}
    assert found  # 样例确实产出了标签
    assert found <= set(rd.CATALOG_LABELS)


def test_catalog_shape_and_dimensions():
    items = rd.catalog()
    labels = [item["label"] for item in items]
    assert len(labels) == len(set(labels))
    for item in items:
        assert set(item) <= {"label", "name", "dimension", "sources", "keep_allowed", "hint"}
        assert item["dimension"] in rd.DIMENSION_NAMES
        assert rd.LABEL_PATTERN.match(item["label"])
        assert item["name"]
    locked = {item["label"] for item in items if not item["keep_allowed"]}
    assert locked == {"CREDENTIAL", "SYSTEM_URL"}
    assert {i["label"] for i in items if i["dimension"] == "entity"} == {
        "ORG", "SUPPLIER", "CUSTOMER", "PERSON", "PROJECT", "DEPARTMENT"}
    assert {i["label"] for i in items if i["dimension"] == "semantic"} == {
        "INTERNAL_OPINION", "LEGAL_STRATEGY", "RISK_JUDGMENT", "NEGOTIATION_FLOOR",
        "NEGOTIATION_STRATEGY", "NEGOTIATION_POSITION", "INTERNAL_PROCESS"}


def test_catalog_returns_a_copy():
    items = rd.catalog()
    items[0]["name"] = "被改了"
    items[0]["sources"].append("x")
    assert rd.catalog()[0]["name"] != "被改了"
    assert "x" not in rd.catalog()[0]["sources"]


# --- 当前处理方式 -------------------------------------------------------------


def test_current_actions_maps_profile_decisions_to_verbs():
    actions = rd.current_actions(get_profile("file_workbench"))
    assert set(actions) == set(rd.CATALOG_LABELS)
    assert set(actions.values()) == {"replace"}

    contract = rd.current_actions(profile_for_scenario("contract"))
    assert contract["AMOUNT"] == "keep"
    assert contract["COURT"] == "keep"
    assert contract["LEGAL_STRATEGY"] == "block"
    assert contract["ADDRESS"] == "replace"  # 泛化也是替换
    details = rd.current_action_details(profile_for_scenario("contract"))
    assert details["ADDRESS"] == {"verb": "replace", "generalized": True}
    assert "generalized" not in details["ORG"]

    review = rd.current_actions(get_profile("review"))
    assert review["INTERNAL_OPINION"] == "keep"  # warn → keep


def test_current_actions_reports_depends_when_risk_changes_the_result():
    profile = Profile(name="t", min_risk="high")
    assert rd.current_actions(profile)["ORG"] == "depends"
    # min_risk=critical：low 与 high 都放行但 critical 替换，也必须是 depends，
    # 不能当成 keep 编译进去（否则 ID_CARD 等会被静默放宽）。
    critical = Profile(name="t", min_risk="critical")
    assert rd.current_actions(critical)["ID_CARD"] == "depends"


# --- 模板 ---------------------------------------------------------------------


def test_template_default_keeps_amount_date_rate_and_public():
    actions = rd.template_actions(None)
    assert set(actions) == set(rd.CATALOG_LABELS)
    kept = {label for label, verb in actions.items() if verb == "keep"}
    assert kept == set(rd.TEMPLATE_DEFAULT_KEEP)
    assert {"AMOUNT", "DATE", "DISCOUNT_RATE", "COURT", "PUBLIC_REGION"} <= kept
    for label in ("ORG", "SUPPLIER", "PERSON", "ORG_CODE", "CREDENTIAL", "CONTRACT_ID",
                  "ADDRESS", "LEGAL_STRATEGY"):
        assert actions[label] == "replace"


def test_template_custom_keep_and_rejects_other_dimensions():
    actions = rd.template_actions(["ADDRESS"])
    assert actions["ADDRESS"] == "keep"
    assert actions["AMOUNT"] == "replace"
    assert actions["COURT"] == "replace"
    assert set(rd.template_actions([]).values()) == {"replace"}
    for bad in (["ORG"], ["ORG_CODE"], ["CREDENTIAL"], ["INTERNAL_OPINION"], ["NOT_A_LABEL"]):
        with pytest.raises(ValueError):
            rd.template_actions(bad)


# --- 草案解析 -----------------------------------------------------------------


def test_parse_draft_accepts_plain_json():
    draft = rd.parse_draft(_draft({"AMOUNT": "keep", "CONTRACT_ID": "replace"}, note="说明"))
    assert draft == rd.RuleDraft(
        target="files", base_version=BASE,
        actions={"AMOUNT": "keep", "CONTRACT_ID": "replace"}, note="说明",
    )
    with pytest.raises(Exception):
        draft.target = "agent"  # frozen


def test_parse_draft_extracts_single_code_block():
    text = (
        "先说明一下。\n```python\nprint('hi')\n```\n"
        + _fenced(_draft({"AMOUNT": "keep"}))
    )
    draft = rd.parse_draft(text)
    assert draft.actions == {"AMOUNT": "keep"}
    assert draft.note == ""


def test_parse_draft_rejects_multiple_or_missing_blocks():
    one = _fenced(_draft({"AMOUNT": "keep"}))
    with pytest.raises(rd.RuleDraftError) as exc:
        rd.parse_draft(one + "\n" + one)
    assert exc.value.code == "multiple_drafts"
    with pytest.raises(rd.RuleDraftError) as exc:
        rd.parse_draft("这里没有草案")
    assert exc.value.code == "no_draft"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (_draft({"CREDENTIAL": "keep"}), "locked_label"),
        (_draft({"SYSTEM_URL": "keep"}), "locked_label"),
        (_draft({"AMOUNT": "keep"}, extra="x"), "unknown_field"),
        (_draft({"AMOUNT": "generalize"}), "bad_verb"),
        (_draft({"AMOUNT": "redact"}), "bad_verb"),
        (_draft({"amount": "keep"}), "bad_label"),
        (_draft({"A": "keep"}), "bad_label"),
        (_draft({}), "empty_actions"),
        (_draft({f"L{i:03d}": "replace" for i in range(65)}), "too_many_actions"),
        (_draft({"AMOUNT": "keep"}, note="长" * 501), "bad_note"),
        (json.dumps({"format": "v0", "target": "files", "base_version": BASE,
                     "actions": {"AMOUNT": "keep"}}), "bad_format"),
        (json.dumps({"format": rd.DRAFT_FORMAT, "target": "files",
                     "actions": {"AMOUNT": "keep"}}), "missing_field"),
        (json.dumps({"format": rd.DRAFT_FORMAT, "target": "../x y", "base_version": BASE,
                     "actions": {"AMOUNT": "keep"}}), "bad_target"),
        (json.dumps({"format": rd.DRAFT_FORMAT, "target": "files", "base_version": "XYZ",
                     "actions": {"AMOUNT": "keep"}}), "bad_base_version"),
        ('{"format": "tuomin-rule-draft-v1", "format": "x"}', "duplicate_key"),
        ("{not json", "invalid_json"),
        ("[1, 2]", "no_draft"),
    ],
)
def test_parse_draft_rejects_invalid_drafts(text, code):
    with pytest.raises(rd.RuleDraftError) as exc:
        rd.parse_draft(text)
    assert exc.value.code == code


def test_parse_draft_rejects_oversized_input_and_never_echoes_content():
    secret = "示建集团绿洲项目"
    big = _fenced(_draft({"AMOUNT": "keep"}, note=secret)) + ("x" * (32 * 1024))
    with pytest.raises(rd.RuleDraftError) as exc:
        rd.parse_draft(big)
    assert exc.value.code == "too_large"
    with pytest.raises(rd.RuleDraftError) as exc:
        rd.parse_draft(_draft({"AMOUNT": "keep"}, note=secret, extra=secret))
    assert secret not in str(exc.value)
    assert secret not in exc.value.message


def test_parse_draft_allows_custom_labels():
    draft = rd.parse_draft(_draft({"DEPARTMENT_X": "keep"}))
    assert draft.actions == {"DEPARTMENT_X": "keep"}


# --- 编译 ---------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(ALL_PRESETS))
def test_compiled_spec_is_fail_closed_and_constructible(name):
    current = ALL_PRESETS[name]
    spec = rd.compile_profile_spec(current, {"AMOUNT": "keep"})

    assert "base" not in spec
    assert spec["name"] == "rule_assistant"
    assert spec["labels"] is None
    assert spec["deny_labels"] == []
    assert spec["min_risk"] == "low"
    assert spec["generalize"] == {}
    assert spec["use_ner"] is True
    assert set(rd.CATALOG_LABELS) <= set(spec["action"])
    assert set(spec["action"].values()) <= {"redact", "pass", "block"}
    for key in ("ner_required", "scope", "refill_strict", "roles", "scan_injection",
                "scan_input_secrets", "check_tool_results", "scan_output_secrets",
                "scan_output_pii", "block_on_hallucinated_placeholder",
                "alert_min_severity", "block_min_severity"):
        assert spec[key] == getattr(current, key), key
    json.dumps(spec)  # 能写进配置文件

    rd.validate_profile_spec(spec)
    profile = _profile_from_spec(spec)
    assert is_fully_reversible(profile)
    assert profile.decide(_span("AMOUNT")) == "pass"
    assert profile.decide(_span("CREDENTIAL")) in {"redact", "block"}
    assert profile.decide(_span("SYSTEM_URL")) in {"redact", "block"}


def test_compiled_spec_template_keeps_supplier_replaced_and_custom_labels_redacted():
    current = profile_for_scenario("contract")
    spec = rd.compile_profile_spec(current, rd.template_actions(None))
    profile = _profile_from_spec(spec)

    assert profile.decide(_span("SUPPLIER")) == "redact"
    assert profile.decide(_span("ORG")) == "redact"
    assert profile.decide(_span("ADDRESS")) == "redact"  # 泛化被换成可逆替换
    assert profile.decide(_span("AMOUNT")) == "pass"
    # 目录外、没写动作的自定义词典标签默认替换。
    assert "DEPARTMENT_X" not in spec["action"]
    assert profile.decide(_span("DEPARTMENT_X")) == "redact"
    assert profile.decide(_span("DEPARTMENT_X", "low")) == "redact"
    # ner 与角色等沿用当前档位。
    assert profile.ner_required is True
    assert profile.roles == "contract"
    kept, blocked = apply_profile([_span("LEGAL_STRATEGY")], profile)
    assert kept and blocked == []  # 模板把 block 改为 replace，仍然替换


def test_compiled_spec_keeps_existing_custom_actions_and_draft_custom_labels():
    current = replace(get_profile("strict"), action={"MY_TAG": "pass", "OTHER": "generalize"})
    spec = rd.compile_profile_spec(current, {"NEW_TAG": "block"})
    assert spec["action"]["MY_TAG"] == "pass"
    assert spec["action"]["OTHER"] == "redact"
    assert spec["action"]["NEW_TAG"] == "block"


def test_compiled_spec_depends_becomes_replace_and_locked_never_keep():
    current = Profile(name="t", min_risk="critical", action={"CREDENTIAL": "pass"})
    spec = rd.compile_profile_spec(current, {})
    assert spec["action"]["ID_CARD"] == "redact"
    assert spec["action"]["ORG"] == "redact"
    assert spec["action"]["CREDENTIAL"] == "redact"
    with pytest.raises(ValueError):
        rd.compile_profile_spec(current, {"CREDENTIAL": "keep"})
    with pytest.raises(ValueError):
        rd.compile_profile_spec(current, {"AMOUNT": "generalize"})


def test_compiled_spec_disabled_ner_is_turned_back_on():
    current = profile_for_sensitivity("light")
    profile = _profile_from_spec(rd.compile_profile_spec(current, {}))
    assert profile.use_ner is True
    assert profile.ner_required is False


# --- 差异 ---------------------------------------------------------------------


def test_diff_reports_relaxed_tightened_and_warnings():
    old = get_profile("file_workbench")
    new = _profile_from_spec(rd.compile_profile_spec(
        old, {"AMOUNT": "keep", "ORG": "keep", "CREDENTIAL": "block", "MY_TAG": "keep"}))
    diff = rd.diff_profiles(old, new)
    rows = {row["label"]: row for row in diff["labels"]}

    assert set(rd.CATALOG_LABELS) <= set(rows)
    assert rows["AMOUNT"]["change"] == "relaxed"
    assert rows["AMOUNT"]["before"] == "replace" and rows["AMOUNT"]["after"] == "keep"
    assert rows["ORG"]["change"] == "relaxed"
    assert rows["ORG"]["warning"]  # 主体被放宽：强警告
    # replace → block 是收紧；反过来去掉“禁止外发”是放宽（见下方 back）。
    assert rows["CREDENTIAL"]["change"] == "tightened"
    assert rows["MY_TAG"]["custom"] is True
    assert rows["MY_TAG"]["dimension"] == "custom"
    assert rows["MY_TAG"]["warning"]
    assert rows["SUPPLIER"]["change"] == "same"
    assert set(diff["relaxed"]) == {"AMOUNT", "ORG", "MY_TAG"}
    assert diff["tightened"] == ["CREDENTIAL"]
    assert diff["changed_count"] == 4

    back = rd.diff_profiles(new, old)
    assert set(back["tightened"]) == {"AMOUNT", "ORG", "MY_TAG"}
    assert back["relaxed"] == ["CREDENTIAL"]
    back_rows = {row["label"]: row for row in back["labels"]}
    assert "禁止外发" in back_rows["CREDENTIAL"]["warning"]


def test_diff_reports_field_relaxation():
    old = profile_for_sensitivity("ultra")
    new = replace(old, use_ner=False, ner_required=False, scan_injection=False,
                  block_min_severity=None, refill_strict=False, roles="contract")
    diff = rd.diff_profiles(old, new)
    fields = {row["field"]: row for row in diff["fields"]}
    for name in ("use_ner", "ner_required", "scan_injection", "block_min_severity",
                 "refill_strict"):
        assert fields[name]["change"] == "relaxed", name
        assert f"field:{name}" in diff["relaxed"]
    assert fields["roles"]["change"] == "changed"
    assert "labels" not in fields and "action" not in fields

    tighter = rd.diff_profiles(replace(old, block_min_severity="critical"),
                               replace(old, block_min_severity="warn"))
    assert tighter["tightened"] == ["field:block_min_severity"]
    looser = rd.diff_profiles(replace(old, block_min_severity="warn"),
                              replace(old, block_min_severity="critical"))
    assert looser["relaxed"] == ["field:block_min_severity"]


def test_diff_same_profile_is_empty():
    profile = profile_for_scenario("litigation")
    diff = rd.diff_profiles(profile, profile)
    assert diff["relaxed"] == [] and diff["tightened"] == []
    assert diff["fields"] == [] and diff["changed_count"] == 0


# --- 档位声明校验 -------------------------------------------------------------


def test_validate_profile_spec_accepts_known_names_and_review_preset():
    for name in ("strict", "file_workbench", "review", "light", "contract"):
        rd.validate_profile_spec(name)
    rd.validate_profile_spec({"base": "review"})
    rd.validate_profile_spec({"base": "strict", "use_ner": False})
    rd.validate_profile_spec({"name": "x", "action": {"ORG": "warn", "AMOUNT": "generalize"},
                              "generalize": {"AMOUNT": "amount_bucket"}, "labels": None,
                              "deny_labels": ["DATE"], "roles": "contract",
                              "block_min_severity": None})


@pytest.mark.parametrize(
    "spec",
    [
        "redakt",
        {"base": "nope"},
        {"action": {"ORG": "redakt"}},
        {"action": {"org": "redact"}},
        {"action": ["ORG"]},
        {"generalize": {"AMOUNT": "nope"}},
        {"min_risk": "extreme"},
        {"labels": "ORG"},
        {"labels": ["org"]},
        {"deny_labels": None},
        {"roles": "nope"},
        {"scope": "namespace"},
        {"alert_min_severity": "loud"},
        {"block_min_severity": "never"},
        {"use_ner": "yes"},
        {"refill_strict": 1},
        {"unknown_key": 1},
        {"use_ner": False, "ner_required": True},
        123,
        None,
    ],
)
def test_validate_profile_spec_rejects_bad_specs(spec):
    with pytest.raises(ValueError):
        rd.validate_profile_spec(spec)


# --- 提示词 -------------------------------------------------------------------

_DICT_ENTRIES = [
    {"canonical_value": "示建集团", "label": "ORG", "aliases": ["示建"]},
    {"canonical_value": "绿洲项目", "label": "PROJECT"},
    {"canonical_value": "示建集团法务部", "label": "DEPARTMENT_X"},
]
_DICT_COUNTS = {"ORG": 1, "PROJECT": 1, "DEPARTMENT_X": 1}

_PATH_TOKEN = re.compile(r"(?<![A-Za-z0-9_.:])/[^\s`，。；、）)|]*")


def _prompt(profile=None, **kwargs):
    profile = profile or profile_for_scenario("contract")
    return rd.build_prompt(
        kwargs.get("target_key", "files"),
        kwargs.get("target_label", "文件工作台与剪贴板"),
        profile,
        kwargs.get("counts", _DICT_COUNTS),
        kwargs.get("base_version", BASE),
    )


def _detectors():
    return [DictionaryDetector.from_entries(_DICT_ENTRIES), RuleDetector(),
            PublicContextRuleDetector()]


@pytest.mark.parametrize("name", sorted(ALL_PRESETS))
def test_prompt_contains_structure_but_no_dictionary_values_or_paths(name):
    prompt = _prompt(ALL_PRESETS[name])

    for value in ("示建集团", "示建", "绿洲项目", "法务部"):
        assert value not in prompt
    # 只允许出现两个接口路径（安全约束里要求点名禁止调用），不能有任何文件路径。
    assert set(_PATH_TOKEN.findall(prompt)) <= {"/admin", "/api/v1/documents"}
    for root in ("/Users", "/Volumes", "/home", "/private", "/tmp", "/var", "C:\\"):
        assert root not in prompt
    assert rd.DRAFT_FORMAT in prompt
    assert BASE in prompt
    assert "`files`" in prompt
    for label in rd.CATALOG_LABELS:
        assert f"| {label} |" in prompt
    assert "| DEPARTMENT_X |" in prompt  # 自定义标签只给名字和条数
    assert prompt.count("```json") >= 2  # 输出格式说明里的一处 + 示例代码块

    # 提示词里自带的示例草案能被解析。
    example = prompt.split("示例：\n", 1)[1]
    draft = rd.parse_draft(example)
    assert draft.target == "files" and draft.base_version == BASE


def test_prompt_self_check_finds_nothing_in_clean_prompt():
    for profile in ALL_PRESETS.values():
        prompt = _prompt(profile)
        checked, hits = rd.prompt_self_check(prompt, _detectors())
        assert hits == 0
        assert checked == prompt


def test_prompt_self_check_hides_leaked_values():
    prompt = _prompt() + "\n补充：示建集团的绿洲项目，联系 13800138000。\n"
    checked, hits = rd.prompt_self_check(prompt, _detectors())
    assert hits >= 3
    assert "示建集团" not in checked
    assert "绿洲项目" not in checked
    assert "13800138000" not in checked
    assert "[已隐藏]" in checked


def test_prompt_uses_generic_target_label_and_validates_inputs():
    prompt = _prompt(target_key="app:contract_review", target_label="/Users/x/秘密应用")
    assert "/Users" not in prompt
    assert "其他应用" in prompt
    assert "`app:contract_review`" in prompt
    with pytest.raises(ValueError):
        _prompt(base_version="not-hex")
    with pytest.raises(ValueError):
        _prompt(target_key="bad target")
    # 不合法的词典计数被忽略，不会写进提示词。
    prompt = _prompt(counts={"ORG": 2, "示建集团": 3, "lower": 1, "AMOUNT": -1})
    assert "示建集团" not in prompt and "| lower |" not in prompt


# --- 修复阶段回归 -------------------------------------------------------------


@pytest.mark.parametrize("text", ["CREDENTIAL\n", "ORG\n", "AMOUNT\n"])
def test_label_pattern_rejects_trailing_newline(text):
    assert not rd.LABEL_PATTERN.fullmatch(text)
    draft = ("```json\n" + json.dumps({
        "format": rd.DRAFT_FORMAT, "target": "files", "base_version": "a" * 12,
        "actions": {text: "keep"}}) + "\n```")
    with pytest.raises(rd.RuleDraftError) as info:
        rd.parse_draft(draft)
    assert info.value.code == "bad_label"
    with pytest.raises(ValueError):
        rd.compile_profile_spec(get_profile("file_workbench"), {text: "replace"})
    with pytest.raises(ValueError):
        rd.validate_profile_spec({"base": "strict", "action": {text: "redact"}})


def test_target_and_base_version_reject_trailing_newline():
    for target, base in (("files\n", "a" * 12), ("files", "a" * 12 + "\n")):
        draft = ("```json\n" + json.dumps({
            "format": rd.DRAFT_FORMAT, "target": target, "base_version": base,
            "actions": {"AMOUNT": "keep"}}) + "\n```")
        with pytest.raises(rd.RuleDraftError):
            rd.parse_draft(draft)
    with pytest.raises(ValueError):
        rd.build_prompt("files\n", "", get_profile("file_workbench"), {}, "a" * 12)


@pytest.mark.parametrize("action", ["pass", "warn"])
@pytest.mark.parametrize("label", sorted(rd.LOCKED_LABELS))
def test_validate_rejects_locked_label_explicit_pass(label, action):
    with pytest.raises(ValueError):
        rd.validate_profile_spec({"base": "strict", "action": {label: action}})


def test_locked_labels_exposed_covers_whitelist_deny_and_min_risk():
    assert rd.locked_labels_exposed(get_profile("strict")) == []
    # labels 白名单里不放、deny_labels 里放，都能让锁定标签放行。
    whitelist = Profile(name="w", labels=frozenset({"ORG"}))
    assert set(rd.locked_labels_exposed(whitelist)) == set(rd.LOCKED_LABELS)
    deny = Profile(name="d", deny_labels=frozenset({"CREDENTIAL"}))
    assert rd.locked_labels_exposed(deny) == ["CREDENTIAL"]
    for key, profile in ALL_PRESETS.items():
        assert rd.locked_labels_exposed(profile) == [], key


def test_block_to_replace_is_relaxed_and_replace_to_block_tightened():
    assert rd._label_change("block", "replace") == "relaxed"
    assert rd._label_change("block", "keep") == "relaxed"
    assert rd._label_change("block", "depends") == "relaxed"
    assert rd._label_change("replace", "block") == "tightened"
    assert rd._label_change("depends", "block") == "tightened"
    assert rd._label_change("keep", "block") == "tightened"


@pytest.mark.parametrize("kind,name,labels", [
    ("scenario", "contract", ("LEGAL_STRATEGY", "NEGOTIATION_POSITION")),
    ("sensitivity", "ultra", ("CREDENTIAL",)),
])
def test_template_keeps_existing_block(kind, name, labels):
    current = ALL_PRESETS[f"{kind}:{name}"]
    for label in labels:
        assert rd.label_verb(current, label) == "block"
    actions = rd.template_actions(None, current=current)
    candidate = _profile_from_spec(rd.compile_profile_spec(current, actions))
    diff = rd.diff_profiles(current, candidate)
    for label in labels:
        assert actions[label] == "block"
        assert rd.label_verb(candidate, label) == "block"
        assert label not in diff["relaxed"]


def test_draft_replace_on_blocked_label_needs_confirmation():
    current = ALL_PRESETS["sensitivity:ultra"]
    candidate = _profile_from_spec(rd.compile_profile_spec(current, {"CREDENTIAL": "replace"}))
    diff = rd.diff_profiles(current, candidate)
    assert "CREDENTIAL" in diff["relaxed"]
