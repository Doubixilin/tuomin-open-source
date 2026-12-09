"""Generic contract vocabulary is not an identity."""
from __future__ import annotations

import pytest

from tuomin_gateway.detectors.domain_terms import is_generic_value, screen_name_span


def _screen(value: str, label: str):
    text = "按" + value + "的要求。"
    return screen_name_span(text, 1, 1 + len(value), label)


@pytest.mark.parametrize(
    "label,value",
    [
        ("ORG", "人力资源社会保障部门"),
        ("ORG", "市建设行政管理部门"),
        ("ORG", "工程造价管理机构"),
        ("ORG", "中华人民共和国"),
        ("ORG", "中国人民银行"),
        ("ORG", "治安管理机构"),
        ("ORG", "民工维权组"),
        ("ORG", "联防组织"),
        ("ORG", "行业协会"),
        ("ORG", "示例县人民政府"),
        ("ORG", "示例市浦东新区住房和城乡建设委员会"),
        ("ORG", "某政办"),
        ("ADDRESS", "老年护理康复中心"),
        ("ADDRESS", "行政综合楼"),
        ("ADDRESS", "体检中心"),
        ("ADDRESS", "供氧中心"),
    ],
)
def test_public_bodies_and_building_types_are_not_names(label, value):
    assert _screen(value, label) is None


@pytest.mark.parametrize(
    "label,value",
    [
        ("ORG", "星河新能源"),
        ("ORG", "中国银行上海浦东支行"),
        ("ORG", "示例市建设集团有限公司"),
        ("ORG", "中国电力建设集团"),
        ("ORG", "中国建设银行"),
        ("ORG", "浦东新区林业站"),
        ("ADDRESS", "示例北路"),
    ],
)
def test_names_with_identity_are_kept(label, value):
    assert _screen(value, label) is not None


@pytest.mark.parametrize(
    "text,fragment,label",
    [
        ("由行业管理部门负责", "业管理部门", "ORG"),
        ("报示例县政府备案", "示例县政", "ORG"),
        ("新建门诊楼一栋", "诊楼", "ADDRESS"),
        ("医技楼三层", "技楼", "ADDRESS"),
        ("住院楼", "院楼", "ADDRESS"),
    ],
)
def test_clipped_fragments_of_generic_phrases_are_dropped(text, fragment, label):
    start = text.index(fragment)
    assert screen_name_span(text, start, start + len(fragment), label) is None


def test_region_named_company_is_not_a_government_body():
    assert not is_generic_value("示例市建设集团")
    assert is_generic_value("示例市建设局")


@pytest.mark.parametrize("value", ["OTIS奥的斯电梯", "通力KONE电梯", "施耐德", "远东电缆", "上海三菱电梯", "KONE"])
def test_equipment_brands_are_not_names(value):
    assert _screen(value, "ORG") is None


@pytest.mark.parametrize("value", ["上海三菱电梯有限公司", "星河", "远东", "江南", "示例电梯", "XYZ电梯"])
def test_legal_names_short_names_and_unknown_makers_are_kept(value):
    assert _screen(value, "ORG") is not None


def test_brand_list_context_releases_unknown_brands_only_inside_the_list():
    text = "电梯品牌：示例电梯、样例电梯或同等档次。按约定品牌：甲类，由星河确认。"
    for value in ("示例电梯", "样例电梯"):
        start = text.index(value)
        assert screen_name_span(text, start, start + len(value), "ORG") is None
    start = text.index("星河")
    assert screen_name_span(text, start, start + 2, "ORG") is not None
    # A brand is never a reason to release an address.
    assert _screen("示例北路", "ADDRESS") is not None


def test_remembered_brand_like_party_name_keeps_following_the_party():
    from tuomin_gateway.session import _known_value_detections

    text = "格力应按期付款。"
    spans = _known_value_detections(text, (("ORG", "格力"),))
    assert [(s.start, s.end) for s in spans] == [(0, 2)]


def test_remembered_ascii_value_does_not_match_inside_emails_or_words():
    # Emails were cut to "zhangsan@" after a remembered "abc".
    from tuomin_gateway.session import _known_value_detections

    text = "邮箱 zhangsan@abc.com.cn，官网 www.abc.com.cn，abcpower 公司，ABC 项目。"
    spans = _known_value_detections(text, (("ORG", "abc"), ("ORG", "ABC")))
    assert [text[s.start : s.end] for s in spans] == ["ABC"]


def test_remembered_named_public_body_keeps_following_the_party():
    from tuomin_gateway.session import _known_value_detections

    text = "招标人：示例县住房和城乡建设局。示例县住房和城乡建设局负责审批。"
    spans = _known_value_detections(text, (("SUPPLIER", "示例县住房和城乡建设局"),))
    assert len(spans) == 2


@pytest.mark.parametrize(
    "text,fragment,expected",
    [
        ("示例建设集团与合成供应商丙签约。", "建设集团", "示例建设集团"),
        ("委托示例建设集团施工。", "建设集团", "示例建设集团"),
        ("由恒通物流承运。", "恒通", "恒通物流"),
        ("由恒通国际物流承运。", "恒通", "恒通国际物流"),
        ("恒通物流有限公司负责运输。", "恒通", "恒通物流有限公司"),
    ],
)
def test_model_company_spans_grow_to_the_whole_name(text, fragment, expected):
    from tuomin_gateway.detectors.ner import _repair_company_boundaries
    from tuomin_gateway.schemas import DetectionSpan, hash_text

    start = text.index(fragment)
    span = DetectionSpan(start=start, end=start + len(fragment), label="ORG", confidence=0.9, source="model",
                         detector_version="stub", text_hash=hash_text(fragment), risk_level="high")
    (grown,) = _repair_company_boundaries(text, [span])
    assert text[grown.start : grown.end] == expected


@pytest.mark.parametrize(
    "text,fragment",
    [("乙方建设集团负责施工。", "建设集团"), ("中建国际确认后自行运营。", "中建国际"), ("星河负责物流。", "星河"), ("星河建设期间不得停工。", "星河"), ("本公司与该集团协商。", "该集团")],
)
def test_model_company_spans_do_not_grow_across_clause_words(text, fragment):
    from tuomin_gateway.detectors.ner import _repair_company_boundaries
    from tuomin_gateway.schemas import DetectionSpan, hash_text

    start = text.index(fragment)
    span = DetectionSpan(start=start, end=start + len(fragment), label="ORG", confidence=0.9, source="model",
                         detector_version="stub", text_hash=hash_text(fragment), risk_level="high")
    (kept,) = _repair_company_boundaries(text, [span])
    assert (kept.start, kept.end) == (span.start, span.end)


def test_model_company_span_recovers_a_dropped_first_character():
    from tuomin_gateway.detectors.ner import _grow_company_one_left

    text = "沈括与宏图示例规划设计院对接。"
    start = text.index("图示例规划设计院")
    assert text[_grow_company_one_left(text, start, start + 8) : start + 8] == "宏图示例规划设计院"
    text = "，请星河示例设计院确认。"
    start = text.index("星河")
    assert _grow_company_one_left(text, start, start + 7) == start
