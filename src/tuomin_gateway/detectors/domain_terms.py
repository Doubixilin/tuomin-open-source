"""Words that look like names to a NER model but identify nobody.

Background (construction contracts): the CLUENER
model tags plenty of ordinary contract vocabulary as entities — "里程碑控制点"
and "现场中心实验室" as addresses, "行政管理部门" / "政府主管部门" / "公安机关" as
organisations, "毛重" as a person. Once tagged, a value is re-applied across the
whole document as a known value, so one mistake turns into dozens.

This module decides, from the text alone, that a model span (or a remembered
value) is not an identity:

- ``is_generic_value``: the value can be cut entirely into words from a
  vocabulary of construction / contract terms, contract roles, generic
  government-function words and institutional suffixes. A real name always
  carries something outside that vocabulary (a place, a brand, a person), so
  "政府林业部门" is generic while "浦东新区林业站" and "星河新能源" are not.
- ``region_only_address``: "某省某市" — administrative divisions without a
  road or number are public regions, not a locator.
- ``trim_address``: strips "东至 / 南至 / 位于" style lead-ins and dangling
  brackets or punctuation that the model pulls into a span.
- ``covered_by_domain_term``: the span lies inside an occurrence of a
  construction term in the text ("伏场" inside "光伏场").

Only model spans and remembered (session) values are filtered. Rule and
dictionary hits are deliberate and stay untouched.
"""
from __future__ import annotations

from functools import lru_cache
import re

# --------------------------------------------------------------------------- #
# vocabulary
# --------------------------------------------------------------------------- #
# Construction / project vocabulary: things, places on a site, documents,
# money terms and job titles that appear in almost every construction contract.
CONSTRUCTION_TERMS: tuple[str, ...] = (
    # 进度与节点
    "里程碑", "里程碑节点", "里程碑控制点", "控制点", "控制节点", "关键节点", "节点", "节点工期",
    "工期", "总工期", "开工日期", "竣工日期", "形象进度", "进度计划", "施工进度计划",
    # 现场与临建
    "现场", "施工现场", "工地", "施工区", "施工区域", "作业面", "工作面", "场区", "场地",
    "中心实验室", "现场中心实验室", "工地实验室", "试验室", "实验室", "标准养护室", "养护室",
    "生活区", "工人生活区", "办公区", "现场办公区", "加工区", "钢筋加工区", "钢筋加工场", "木工加工场",
    "材料堆场", "堆场", "仓库", "库房", "搅拌站", "拌合站", "拌和站", "临时设施", "临设", "临建",
    "临水", "临电", "临水临电", "围挡", "大门", "门卫室", "门禁", "洗车池", "排水沟", "沉淀池",
    "项目部", "项目经理部", "指挥部", "工区", "标段",
    # 能源与市政工程
    "光伏", "光伏场", "光伏场区", "光伏电站", "光伏区", "光伏组件", "渔光互补", "农光互补", "林光互补",
    "升压站", "开关站", "变电站", "箱变", "集电线路", "送出线路", "风电场", "储能站", "储能电站",
    "换流站", "汇流箱", "逆变器", "支架", "桩基", "管廊", "综合管廊", "泵站", "污水处理厂",
    # 构件与工序
    "主体结构", "二次结构", "主体", "结构", "基础", "地基", "基坑", "土方", "土石方", "地下室",
    "地下车库", "裙楼", "塔楼", "屋面", "外立面", "幕墙", "砌体", "砌筑", "抹灰", "防水", "保温",
    "钢筋", "模板", "混凝土", "钢结构", "脚手架", "塔吊", "塔式起重机", "施工电梯", "施工升降机",
    "机电", "机电安装", "安装", "给排水", "暖通", "强电", "弱电", "消防工程", "装饰装修", "精装修",
    "室外工程", "园林绿化", "绿化", "道路", "管网", "隐蔽工程", "分部工程", "分项工程", "分部分项工程",
    "检验批", "样板", "样板引路", "首件", "首件验收", "旁站", "平行检验", "见证取样", "复试",
    # 文件、计量与费用
    "工程量清单", "清单", "综合单价", "单价", "总价", "措施费", "措施项目", "规费", "税金", "暂列金额",
    "暂估价", "计日工", "签证", "现场签证", "变更", "设计变更", "工程变更", "洽商", "索赔",
    "进度款", "预付款", "工程款", "结算款", "质保金", "保修金", "质量保证金", "履约保证金",
    "履约保函", "保函", "预付款保函", "农民工工资", "农民工工资专户", "工资专户", "实名制",
    "竣工验收", "竣工结算", "竣工资料", "竣工图", "施工图", "图纸", "施工方案", "专项方案",
    "施工组织设计", "技术交底", "安全交底", "安全文明施工", "文明施工", "扬尘治理", "环境保护",
    "安全生产", "质量", "安全", "进度", "成本", "合同价", "合同价款", "合同总价",
    # 计量
    "毛重", "净重", "皮重", "重量", "吨位", "方量", "标高", "层高", "净高", "跨度", "轴线", "桩号",
    "里程", "坐标", "高程", "面积", "建筑面积",
    # 岗位
    "项目经理", "项目负责人", "技术负责人", "生产经理", "商务经理", "安全总监", "安全员", "质检员",
    "施工员", "资料员", "材料员", "劳务员", "机械员", "造价员", "测量员", "试验员", "班组长",
    "甲方代表", "乙方代表", "业主代表", "工程师代表", "总监理工程师", "总监", "监理工程师",
    "专业监理工程师", "监理员", "一级建造师", "二级建造师", "建造师", "特种作业人员",
)

# More construction vocabulary: machinery, materials, safety, site records,
# pricing and contract documents.
CONSTRUCTION_TERMS += (
    # 施工机械
    "挖掘机", "装载机", "推土机", "压路机", "平地机", "泵车", "汽车泵", "地泵", "混凝土泵车", "汽车吊",
    "履带吊", "汽车起重机", "履带起重机", "龙门吊", "门式起重机", "物料提升机", "吊篮", "旋挖钻机",
    "打桩机", "静压桩机", "搅拌桩机", "发电机", "空压机", "电焊机", "切割机", "振动棒", "运输车辆",
    "渣土车", "罐车", "混凝土罐车",
    # 材料
    "商品混凝土", "预拌混凝土", "预拌砂浆", "砂浆", "钢材", "型钢", "钢管", "扣件", "水泥", "砂石",
    "碎石", "石子", "黄沙", "砌块", "砖", "加气块", "防水卷材", "防水涂料", "保温板", "管材", "管件",
    "电缆", "电线", "桥架", "母线", "配电箱", "开关箱", "灯具", "阀门", "风管", "预制构件", "装配式构件",
    "叠合板", "预制楼梯", "钢筋笼", "预埋件", "止水钢板", "外加剂", "甲供材", "甲供材料", "乙供材料",
    # 安全与环保
    "安全帽", "安全带", "安全网", "防护栏杆", "临边防护", "洞口防护", "动火作业", "高处作业",
    "有限空间", "受限空间", "危大工程", "危险性较大的分部分项工程", "安全技术交底", "三级教育",
    "安全教育", "应急预案", "事故隐患", "隐患排查", "安全检查", "扬尘", "噪声", "夜间施工",
    "渣土", "建筑垃圾", "污水", "雨污分流", "裸土覆盖", "车辆冲洗",
    # 现场记录与往来文件
    "施工日志", "监理日志", "会议纪要", "监理例会", "工程例会", "工作联系单", "联系单", "监理通知单",
    "整改通知单", "停工令", "复工令", "开工令", "开工报告", "开工报审", "报验", "报审", "验收记录",
    "隐蔽验收", "检验报告", "检测报告", "试验报告", "合格证", "质量证明文件", "材料报验",
    "进场验收", "见证记录", "旁站记录", "签认", "确认单", "核定单", "结算书", "对账单", "支付申请",
    "付款申请", "进度款申请", "支付证书", "付款证书", "完工确认", "移交", "交付", "竣工备案",
    # 计价与合同文件
    "工程量", "计量", "计价", "定额", "清单计价", "预算", "概算", "结算", "决算", "审计", "审减",
    "固定总价", "固定单价", "总价包干", "单价包干", "可调价格", "调价", "价格调整", "材料调差",
    "人工费", "材料费", "机械费", "管理费", "利润", "安全文明施工费", "增值税", "专用发票",
    "增值税专用发票", "发票", "施工合同", "总承包合同", "分包合同", "劳务分包合同", "专业分包合同",
    "劳务合同", "采购合同", "补充协议", "补充合同", "合同条款", "通用条款", "专用条款", "合同附件",
    "技术规范", "技术标准", "验收规范", "施工规范", "强制性条文", "图集", "招标文件", "投标文件",
    "中标通知书", "工程量清单计价", "设计采购施工", "工程总承包", "EPC",
    # 工期与违约
    "违约金", "罚款", "扣款", "工期延误", "误期", "误期赔偿", "逾期", "停工", "窝工", "赶工",
    "抢工", "不可抗力", "保修期", "缺陷责任期", "质保期", "维修", "返工", "整改", "验收",
)

# Building types and functional areas (hospital, school, office, public
# projects). A model tags "行政综合楼" / "体检中心" as addresses and clips
# "门诊楼" to "诊楼".
CONSTRUCTION_TERMS += (
    "门诊楼", "门急诊楼", "急诊楼", "住院楼", "病房楼", "医技楼", "医技综合楼", "感染楼", "传染病楼",
    "行政楼", "综合楼", "行政综合楼", "办公楼", "科研楼", "教学楼", "实验楼", "图书馆", "宿舍楼",
    "后勤楼", "后勤综合楼", "食堂", "职工食堂", "主楼", "附楼", "裙房", "连廊", "门诊", "急诊",
    "门急诊", "发热门诊", "住院部", "病房", "护理单元", "手术室", "手术部", "洁净手术部", "重症监护室",
    "体检中心", "康复中心", "护理中心", "养老中心", "老年护理", "老年护理中心", "老年护理康复中心",
    "供氧中心", "中心供氧", "医用气体", "消毒供应中心", "供应中心", "污水处理站", "太平间",
    "配套用房", "设备用房", "配电房", "配电室", "变配电室", "锅炉房", "水泵房", "消防泵房",
    "消防水池", "消防控制室", "电梯", "电梯井", "门卫", "停车场", "地面停车场",
)

# Contract roles and parties referred to by role, not by name.
ROLE_TERMS: tuple[str, ...] = (
    "甲方", "乙方", "丙方", "丁方", "双方", "各方", "对方", "本方", "业主", "业主方", "发包人", "发包方",
    "承包人", "承包方", "承包商", "总包", "总包方", "总承包", "总承包人", "总承包单位", "施工总承包",
    "分包", "分包人", "分包方", "分包商", "分包单位", "劳务分包", "专业分包", "劳务", "劳务队", "班组",
    "监理", "监理人", "监理方", "监理单位", "设计人", "设计方", "设计单位", "勘察单位", "建设单位",
    "施工单位", "供应商", "供货方", "采购人", "招标人", "投标人", "中标人", "担保人", "保证人",
    "开票方", "收款方", "付款方", "委托方", "受托方", "出租方", "承租方",
)

# Generic government / institutional function words.
FUNCTION_TERMS: tuple[str, ...] = (
    "国家", "政府", "人民政府", "地方", "地方政府", "各级", "省级", "市级", "县级", "区级", "乡镇",
    "上级", "当地", "有关", "相关", "主管", "行政", "管理", "行政管理", "监督", "监管", "执法",
    "内部", "本单位", "本公司", "公司", "集团", "总部", "下属", "所属",
    "环保", "环境保护", "生态环境", "林业", "园林", "质监", "质量监督", "安监", "安全监督",
    "安全生产监督", "应急管理", "消防", "消防救援", "公安", "公安消防", "司法", "纪检", "监察",
    "纪检监察", "审计", "财政", "税务", "国税", "地税", "海关", "工商", "市场监督", "市场监管",
    "文物", "文物管理", "工伤认定", "劳动", "劳动保障", "人力资源", "人社", "社保", "医保",
    "规划", "国土", "国土资源", "自然资源", "住建", "住房", "城乡建设", "住房和城乡建设",
    "住房城乡建设", "建设", "建设行政", "建委", "交通", "交通运输", "水利", "水务", "电力",
    "电力工业", "工业", "能源", "发展改革", "发改", "城管", "城市管理", "市政", "卫生",
    "卫生健康", "疾控", "气象", "地震", "人防", "人民防空", "档案", "统计", "物价", "价格",
    "商务", "法务", "合规", "财务", "人事", "行政人事", "办公", "综合", "工程", "技术", "商务法务",
    "安全质量", "质量安全", "物资", "设备", "采购", "招标", "招投标", "合约", "成本",
    "银行", "商业银行", "金融机构", "保险机构", "担保机构", "仲裁", "司法鉴定", "鉴定", "检测",
    "检验", "检验检测", "认证", "认定", "公证", "律师",
    "中央", "国务院", "中华人民共和国", "人民银行", "中国人民银行",
    "社会保障", "人力资源和社会保障", "人力资源社会保障", "造价", "工程造价", "造价管理",
    "治安", "治安管理", "社会治安", "行业", "物业", "企业", "产业", "民工", "维权", "联防", "群防",
    "老年", "护理", "康复", "养老", "医疗", "医疗卫生", "街道", "社区",
)

# Institutional suffixes: a generic phrase usually ends with one of these.
SUFFIX_TERMS: tuple[str, ...] = (
    "部门", "机构", "机关", "单位", "部", "局", "总局", "厅", "委", "委员会", "办", "办公室", "处",
    "科", "所", "站", "队", "中心", "院", "组", "小组", "法院", "人民法院", "检察院", "人民检察院",
    "仲裁委员会", "仲裁院", "仲裁机构", "政府", "人民政府", "支行", "分行", "银行", "主管部门",
    "管理部门", "监管部门", "行政主管部门", "行政管理部门",
    "协会", "学会", "商会", "联合会", "工会", "组织", "居委会", "村委会",
)

# Filler that joins vocabulary words without adding identity. The bare
# division words cover "市建设行政管理部门" (any city's department).
FILLER_TERMS: tuple[str, ...] = (
    "和", "及", "与", "或", "、", "的", "之", "本", "该", "此", "项目", "工程", "区", "场", "等",
    "其他", "其它", "以上", "以下", "省", "市", "县", "镇", "乡", "州",
)

# A government body of a named region is public: "示例县人民政府",
# "上海市浦东新区住房和城乡建设委员会". Only government endings qualify, so a
# region-named company ("某某市建设集团") is still a name.
_GOVERNMENT_ENDINGS = (
    "人民政府", "政府", "政府办", "政府办公室", "办公室", "委员会", "委", "厅", "总局", "局",
    "部门", "机关", "人民法院", "法院", "人民检察院", "检察院",
)
# Government document abbreviations: "某政办", "某政府" (one-character region).
_GOVERNMENT_ABBREVIATION = re.compile(r"[一-鿿](?:政府办|政府|政办|府办)")

# --------------------------------------------------------------------------- #
# equipment / material brands
# --------------------------------------------------------------------------- #
# Construction contracts name the brands of elevators, switchgear, cables, HVAC
# and materials ("电梯品牌：OTIS奥的斯电梯、通力KONE电梯或同等档次"). These are
# public manufacturers; redacting them hides the specification from the AI.
# Short words that are also ordinary words or
# likely company short names (远东, 江南, 熊猫 ...) only count with their
# product word. A legal name ("上海三菱电梯有限公司") is never treated as a brand.
BRAND_TERMS: tuple[str, ...] = (
    # 电梯
    "奥的斯", "通力", "迅达", "三菱", "上海三菱", "三菱电机", "日立", "蒂森", "蒂森克虏伯", "东芝",
    "富士达", "华升富士达", "康力", "西子", "西奥", "广日", "博林特", "永大电梯", "快意电梯", "东南电梯",
    # 电气、照明、电源
    "施耐德", "西门子", "正泰", "德力西", "良信", "常熟开关", "人民电器", "天正电气", "罗格朗", "西蒙",
    "公牛", "欧普", "飞利浦", "雷士", "三雄极光", "松下", "伊顿", "艾默生", "维谛", "山特", "科华",
    # 电缆
    "远东电缆", "宝胜", "起帆", "熊猫电缆", "亨通", "中天电缆", "上上电缆", "江南电缆", "金杯电缆",
    "南洋电缆", "胜华电缆",
    # 暖通、水泵、自控
    "格力", "美的", "大金", "约克", "开利", "特灵", "麦克维尔", "海尔", "海信", "三菱重工", "江森自控",
    "霍尼韦尔", "丹佛斯", "格兰富", "威乐", "凯泉", "连成", "南方泵业",
    # 管材、防水、涂料、板材
    "联塑", "伟星", "日丰", "公元管道", "永高", "东方雨虹", "雨虹", "科顺", "卓宝", "凯伦", "北新建材",
    "立邦", "多乐士", "三棵树", "嘉宝莉", "龙牌", "泰山石膏", "可耐福", "圣戈班", "拉法基",
    # 水泥、钢材
    "海螺", "海螺水泥", "华新水泥", "中联水泥", "冀东水泥", "金隅", "南方水泥", "宝钢", "鞍钢", "武钢",
    "沙钢", "首钢", "马钢",
    # 门窗、玻璃、型材、五金
    "旭格", "坚朗", "南玻", "信义玻璃", "耀皮", "福耀", "兴发铝业", "凤铝", "坚美", "亚铝", "王力安防",
    # 洁具
    "科勒", "东陶", "美标", "汉斯格雅", "箭牌卫浴", "九牧", "恒洁", "惠达",
    # 消防、安防、网络
    "海湾消防", "泰和安", "利达消防", "松江消防", "北大青鸟", "青鸟消防", "海康威视", "海康", "大华股份",
    "华为", "思科", "新华三",
)
BRAND_LATIN: frozenset[str] = frozenset(
    word.lower()
    for word in (
        "OTIS", "KONE", "Schindler", "Mitsubishi", "Hitachi", "ThyssenKrupp", "TK", "TKE", "Toshiba",
        "Fujitec", "Schneider", "ABB", "Siemens", "CHINT", "Delixi", "Legrand", "Simon", "BULL", "OPPLE",
        "Philips", "NVC", "Panasonic", "Eaton", "Emerson", "Vertiv", "Santak", "Gree", "Midea", "Daikin",
        "York", "Carrier", "Trane", "McQuay", "Haier", "Hisense", "Honeywell", "Danfoss", "Grundfos",
        "Wilo", "Johnson", "Controls", "Nippon", "Dulux", "Knauf", "Saint-Gobain", "Lafarge", "Schuco",
        "Schüco", "Kohler", "TOTO", "American", "Standard", "Hansgrohe", "Hikvision", "Dahua", "Huawei",
        "Cisco", "H3C", "LONGi", "JA", "Jinko", "Trina", "Sungrow", "Huawei",
    )
)
PRODUCT_TERMS: tuple[str, ...] = (
    "电梯", "扶梯", "自动扶梯", "直梯", "空调", "中央空调", "多联机", "冷水机组", "电缆", "电线", "线缆",
    "开关", "插座", "断路器", "配电柜", "低压柜", "高压柜", "变压器", "灯具", "照明", "涂料", "油漆",
    "乳胶漆", "卷材", "防水", "水泥", "钢材", "钢筋", "管材", "管道", "管业", "阀门", "水泵", "泵业",
    "风机", "门窗", "型材", "铝材", "铝业", "铝型材", "玻璃", "幕墙", "洁具", "卫浴", "龙头", "地板",
    "瓷砖", "石膏板", "吊顶", "防火门", "安防", "监控", "消防", "报警", "电器", "电气", "电机", "机电",
    "设备", "组件", "逆变器", "中国", "品牌", "牌", "系列", "产品", "或", "及", "、", "/", "（", "）",
    "(", ")",
)
_BRAND_VOCABULARY = frozenset(BRAND_TERMS + PRODUCT_TERMS) | frozenset(CONSTRUCTION_TERMS)
_BRAND_WORDS = frozenset(BRAND_TERMS)
_LATIN_TOKEN = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9&.\-]*")
_LEGAL_NAME = re.compile(r"有限公司|有限责任|股份|公司|集团|厂\Z")
_BRAND_LIST_OPEN = re.compile(r"(?:品牌|牌子)(?:要求|为|如下|包括|选用|推荐|参考)?[:：]")
_BRAND_TRAILER = re.compile(r"\A[^。；;\n]{0,12}?(?:或同等档次|同等档次|同档次|或同等|同等品质|或相当)")
_SENTENCE_BREAK = "。；;\n\r"


def _brand_segments(cjk: str) -> tuple[bool, bool]:
    """(segmentable into brand/product words, contains a brand word)."""
    if not cjk:
        return True, False
    length = len(cjk)
    best: list[int] = [-1] * (length + 1)  # max brand words used to reach i
    best[0] = 0
    max_word = max(len(word) for word in _BRAND_VOCABULARY)
    for start in range(length):
        if best[start] < 0:
            continue
        for size in range(1, min(max_word, length - start) + 1):
            word = cjk[start : start + size]
            if word in _BRAND_VOCABULARY:
                score = best[start] + (1 if word in _BRAND_WORDS else 0)
                best[start + size] = max(best[start + size], score)
    return best[length] >= 0, best[length] > 0


@lru_cache(maxsize=4096)
def is_brand_value(value: str) -> bool:
    """"OTIS奥的斯电梯", "通力KONE电梯", "施耐德", "远东电缆": a product brand.

    Every Latin token must be a known brand (or the Chinese part names one), and
    the Chinese part must be brand and product words only.
    """
    compact = "".join(value.split()).strip(_EDGE_PUNCTUATION)
    if not compact or _LEGAL_NAME.search(compact):
        return False
    latin = _LATIN_TOKEN.findall(compact)
    cjk = _LATIN_TOKEN.sub("", compact)
    if re.search(r"[0-9]", cjk):
        return False
    segmentable, has_brand = _brand_segments(cjk)
    if not segmentable:
        return False
    known_latin = [token for token in latin if token.lower() in BRAND_LATIN]
    if latin and len(known_latin) < len(latin) and not has_brand:
        return False
    return has_brand or bool(known_latin)


def in_brand_list(text: str, start: int, end: int) -> bool:
    """The span sits in a brand specification: "电梯品牌：X、Y" or "X或同等档次"."""
    value = text[start:end]
    if _LEGAL_NAME.search(value) or len(value) > 16:
        return False
    # "品牌：" / "品牌要求：" opening a list that runs up to the span. Only list
    # separators may sit between, so "按约定品牌：…，由星河确认" does not release
    # the party named after the comma.
    left = start
    while left > 0 and start - left < 40 and text[left - 1] not in _SENTENCE_BREAK + "，,":
        left -= 1
    if _BRAND_LIST_OPEN.search(text[left:start]):
        return True
    return _BRAND_TRAILER.match(text, end) is not None


_VOCABULARY = frozenset(CONSTRUCTION_TERMS + ROLE_TERMS + FUNCTION_TERMS + SUFFIX_TERMS + FILLER_TERMS)
_MAX_WORD = max(len(word) for word in _VOCABULARY)
_CJK = re.compile(r"[㐀-鿿]")
_EDGE_PUNCTUATION = " \t\r\n,，.。;；:：、!！?？“”‘’\"'"
_OPEN_BRACKETS = "（(【[《〈「『"
_CLOSE_BRACKETS = "）)】]》〉」』"

# Construction terms long enough to locate safely in running text.
_DOMAIN_TERM_RE = re.compile(
    "|".join(
        re.escape(term)
        for term in sorted(
            {term for term in CONSTRUCTION_TERMS if len(term) >= 3}, key=len, reverse=True
        )
    )
)


# --------------------------------------------------------------------------- #
# generic values
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=4096)
def is_generic_value(value: str, named_bodies: bool = True) -> bool:
    """True when ``value`` is made only of vocabulary words.

    "政府林业部门" = 政府 + 林业 + 部门; "渔光互补项目光伏场" = 渔光互补 + 项目 + 光伏场.
    A value with anything outside the vocabulary (a place name, a brand, a
    person) is not generic.
    """
    compact = "".join(value.split()).strip(_EDGE_PUNCTUATION)
    if len(compact) < 2 or not _CJK.search(compact):
        return False
    if named_bodies and _GOVERNMENT_ABBREVIATION.fullmatch(compact):
        return True
    if named_bodies and compact.endswith(_GOVERNMENT_ENDINGS):
        for cut in range(2, len(compact) - 1):
            if _REGION_ONLY.fullmatch(compact[:cut]) and _segmentable(compact[cut:]):
                return True
    return _segmentable(compact)


def is_vocabulary_only(value: str) -> bool:
    """Like ``is_generic_value`` but without the named-region government rule."""
    compact = "".join(value.split()).strip(_EDGE_PUNCTUATION)
    return len(compact) >= 2 and bool(_CJK.search(compact)) and _segmentable(compact)


def _segmentable(compact: str) -> bool:
    length = len(compact)
    reachable = [False] * (length + 1)
    reachable[0] = True
    for start in range(length):
        if not reachable[start]:
            continue
        for size in range(1, min(_MAX_WORD, length - start) + 1):
            if compact[start : start + size] in _VOCABULARY:
                reachable[start + size] = True
    return reachable[length]


# Administrative divisions only: 浙江省 / 上海市浦东新区 / 某市县镇.
_REGION_ONLY = re.compile(
    r"(?:[一-鿿]{1,8}?(?:省|自治区|特别行政区|市|自治州|地区|盟|区|新区|县|自治县|旗|镇|乡|街道))+"
)
_LOCATOR_HINT = re.compile(r"[0-9０-９]|路|街(?!道)|道(?!路)|巷|弄|号|村|组|大厦|广场|楼|栋|幢|层|室|座|园|小区|地块")


def region_only_address(value: str) -> bool:
    compact = "".join(value.split()).strip(_EDGE_PUNCTUATION)
    if not compact or _LOCATOR_HINT.search(compact):
        return False
    return _REGION_ONLY.fullmatch(compact) is not None


# --------------------------------------------------------------------------- #
# boundary trimming
# --------------------------------------------------------------------------- #
_ADDRESS_LEAD_IN = re.compile(r"^(?:东至|西至|南至|北至|东临|西临|南临|北临|东邻|西邻|南邻|北邻|东侧|西侧|南侧|北侧|位于|坐落于|地址为|地址：|地址:|地处|至)")


def trim_span(value: str, *, address: bool) -> tuple[int, int]:
    """Offsets ``(left, right)`` to cut from each side of ``value``.

    Drops edge punctuation, a bracket left open or closed at the edge, and for
    addresses a leading direction / location cue ("东至示例路" -> "示例路").
    """
    start, end = 0, len(value)
    changed = True
    while changed and start < end:
        changed = False
        if address:
            lead = _ADDRESS_LEAD_IN.match(value, start)
            if lead and lead.end() < end:
                start = lead.end()
                changed = True
        while start < end and value[start] in _EDGE_PUNCTUATION:
            start += 1
            changed = True
        while end > start and value[end - 1] in _EDGE_PUNCTUATION:
            end -= 1
            changed = True
        inner = value[start:end]
        if end > start and value[end - 1] in _OPEN_BRACKETS:
            end -= 1
            changed = True
        elif end > start and value[start] in _CLOSE_BRACKETS:
            start += 1
            changed = True
        elif end > start and value[start] in _OPEN_BRACKETS and not any(ch in _CLOSE_BRACKETS for ch in inner):
            start += 1
            changed = True
        elif end > start and value[end - 1] in _CLOSE_BRACKETS and not any(ch in _OPEN_BRACKETS for ch in inner):
            end -= 1
            changed = True
    return start, len(value) - end


# --------------------------------------------------------------------------- #
# position-aware checks
# --------------------------------------------------------------------------- #
def domain_term_intervals(text: str) -> list[tuple[int, int]]:
    return [match.span() for match in _DOMAIN_TERM_RE.finditer(text)]


def covered_by_domain_term(intervals: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(left <= start and end <= right for left, right in intervals)


def _han_run_bounds(text: str, start: int, end: int, limit: int) -> tuple[int, int]:
    left = start
    while left > 0 and start - left < limit and _CJK.match(text[left - 1]):
        left -= 1
    right = end
    while right < len(text) and right - end < limit and _CJK.match(text[right]):
        right += 1
    return left, right


def is_generic_in_context(text: str, start: int, end: int, named_bodies: bool = True) -> bool:
    """The span, possibly cut short by the model, belongs to a generic phrase.

    The model often drops the first or last characters: "定机构" from
    "工伤认定机构", "行政管理部" from "行政管理部门". Try widening the span over
    adjacent Han characters (up to four on each side). A widening counts only
    when it is generic AND ends like a complete phrase — with an institutional
    suffix or a construction term — so "国家电" inside "国家电力投资集团" is not
    explained away by the generic-looking "国家电力".
    """
    if is_generic_value(text[start:end], named_bodies):
        return True
    left_limit, right_limit = _han_run_bounds(text, start, end, 4)
    for left in range(start, left_limit - 1, -1):
        for right in range(end, right_limit + 1):
            if (left, right) == (start, end):
                continue
            candidate = text[left:right]
            if candidate.endswith(_PHRASE_ENDINGS) and is_generic_value(candidate, named_bodies):
                return True
    return False


_PHRASE_ENDINGS = tuple(sorted(set(SUFFIX_TERMS) | set(CONSTRUCTION_TERMS), key=len, reverse=True))

# Labels a NER model produces for names. Rule / dictionary hits never pass here.
_NAME_LABELS = frozenset({"ORG", "ADDRESS", "PERSON", "LOCATION", "SUPPLIER", "CUSTOMER", "DEPARTMENT"})
_ADDRESS_LABELS = frozenset({"ADDRESS", "LOCATION"})
_ORG_LABELS = frozenset({"ORG", "SUPPLIER", "CUSTOMER"})


def screen_name_span(text: str, start: int, end: int, label: str,
                     domain_intervals: list[tuple[int, int]] | None = None,
                     *, remembered: bool = False) -> tuple[int, int] | None:
    """Trimmed ``(start, end)`` for a model / remembered name span, or ``None``
    when it identifies nobody. Labels outside the name set pass unchanged.

    ``remembered=True`` is for values masked once on purpose (a party declared
    as "以下简称“格力”", a named authority that is a contract party): product
    brands and named public bodies keep following them."""
    if label not in _NAME_LABELS:
        return start, end
    left, right = trim_span(text[start:end], address=label in _ADDRESS_LABELS)
    start, end = start + left, end - right
    value = text[start:end]
    if len(_CJK.findall(value)) < 2 and not re.search(r"[A-Za-z0-9]{3,}", value):
        return None
    if label in _ADDRESS_LABELS and region_only_address(value):
        return None
    intervals = domain_term_intervals(text) if domain_intervals is None else domain_intervals
    if covered_by_domain_term(intervals, start, end):
        return None
    if is_generic_in_context(text, start, end, not remembered):
        return None
    if not remembered and label in _ORG_LABELS and (is_brand_value(value) or in_brand_list(text, start, end)):
        return None
    return start, end
