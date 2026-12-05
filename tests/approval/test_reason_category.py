"""0.7.0（Trace #251，E-3）：代码里会产生的不建原因逐条归到具名类别，已知原因都不落进 other。

清单取自 approval/flow.py、approval/adapters.py、approval/parsing.py、approval/fill.py、mingdao/flow.py 与
mingdao/create_order.py 中 plan 可达的固定文案（含 f-string 的固定部分，变量处用合成占位）。合成数据。
"""

import pytest

from qianshu.approval.ports import (
    CATEGORIES, CATEGORY_LABELS, NEEDS_APPLICANT, NEEDS_CONFIGURER, NEEDS_REVIEW, OTHER_REASON, RULE_BLOCKED,
    SYSTEM_ISSUE, NotBuilt, reason_category,
)

KNOWN = {
    NEEDS_APPLICANT: (
        "公司不确定：需申请人补充",
        "跨国或国家不明，整封不建",
        "公司（国家）不明或跨公司，整封不建",
        "本条公司（国家）与整封不一致",
        "降包用户取消优惠须确认具体取值",
        "降包用户取消优惠待确认",
        "降包用户取消优惠尚待核对",
        "校验未完成，字段不全或不确定",
        "校验结果无法读取，字段不全或不确定",
        "字段不全或不确定：gift_days、packages",
        "字段不全或不确定：gift_days（模型补全未补出，交人工）",
        "字段不全或不确定：gift_days（已达每日解析上限，模型补全未做）",
        "草稿字段无效",
        "草稿缺少必填字段",
        "草稿缺少必填字段 gift_days",
        "草稿缺少有效优惠类型",
        "草稿用户范围格式无效，需人工",
        "草稿政策名称格式无效",
        "草稿日期格式无效",
        "草稿开始日期晚于结束日期",
        "草稿充值或赠送天数无效",
        "草稿用户标签格式无效",
        "草稿节目包格式无效",
        "草稿取值结构无效",
        "草稿字段 gift_days 待确认，需人工",
        "草稿字段 gift_days 缺少可核证据",
        "用户标签为空，需人工",
        "节目包行重复，需人工",
        "优惠字段 gift_days 格式无效",
        "优惠字段 gift_days 不适用",
        "优惠字段 gift_days 适用情况待确认",
        "缺少优惠字段 gift_days",
        "引文与明确归属声明矛盾",
        "所选标签缺少逐字标签引文",
    ),
    NEEDS_CONFIGURER: (
        "缺标签：需配置人先建",
        "R8 标签结束日期查不到",
        "R8 标签结束日期早于政策结束",
        "R8 标签结束日期无效",
        "测试档：标签已过期",
        "标签存在 _image 影子版本：需人工选择",
        "不同用户标签对应同一条记录",
        "本国缺模板",
        "本公司缺该类型历史政策",
        "本公司缺该类型历史政策（照抄来源记录不存在）",
        "本公司缺该类型历史政策（同国他公司兜底不借字段「合成字段」）",
        "本公司缺公司名称-使用（同国他公司兜底不照抄，公司表取不到）",
        "本条缺节目包（同公司历史政策中无该包对）",
        "本公司在公司表中查不到",
        "本条资费行查不到或不唯一",
        "本条公司ID缺失",
        "本条公司ID不唯一或缺失",
        "照抄来源缺字段「合成字段」",
        "字段「合成字段」为子表，060 flow 未接入",
        "表单未登记资费关联字段",
        "资费表缺列，无法核对",
        "资费生效区间无法核对",
        "资费表公司关联无法核对",
        "当前 X5 无法核对优惠字段 gift_days",
        "草稿与模板字段映射不唯一",
    ),
    RULE_BLOCKED: (
        "互斥组须为是，交人工确认",
        "触发次数、多买多送或生效倍数须人工确认",
        "政策类型与用户标签不一致",
        "开始日期调整后晚于结束日期",
        "该类型尚未经真实回读验证",
        "组合未验证",
        "指定升包任务的条目暂不建（升包任务表无读权限）",
        "测试档每次至多建 1 张",
        "测试档已建过 1 张，本轮不再建",
        "测试单名称缺「【测试】」前缀",
        "测试单日期未平移到今天起算",
        "测试单平移基准不是本条的原始日期",
        "测试单日期未按平移后日期判定，未建单",
        "测试单原始起止日期缺失，不能平移",
        "正式单不得平移日期",
        "正式单名称不得带「【测试】」前缀",
        "演练档不建单",
        "R1：开始日期早于今天",
    ),
    NEEDS_REVIEW: (
        "平台已有同名记录",
        "平台已有同名记录，未建单",
        "同一申请内有重名条目",
        "同一申请内有重名条目，这几条都不建",
        "平台已有同标签政策：需人工确认是否重复",
        "该申请已处理过，重复同意不再建单",
        "申请邮件不唯一，交人工",
        "找不到所回复的收件箱申请邮件",
        "申请含附件 / 图片未解析，交人工",
        "邮件读不出，交人工",
        "申请邮件没有可读正文",
        "新写部分与原文之间没有分隔，切不准，交人工",
        "申请已占用但未完成：需人工核对",
        "重启前本批未处理完，未发出的条目需人工核对",
        "没有解析出政策",
        "不满足建单条件",
        "状态历史无法证明未提交",
    ),
    SYSTEM_ISSUE: (
        "停写位生效",
        "停写位生效，本批余项不建",
        "停写位生效，待守望者核实清除后再处理",
        "存档失败，本批不建（create:http）",
        "存档结果未知，本批不建（unspecified）",
        "【测试】存档失败，本批不建（material_refs）",
        "【测试】存档结果未知，本批不建（call_exception）",
        "存档链接为空，未建",
        "本批存档链接无效，停单",
        "任务审批链接尚未绑定本批存档，未建单",
        "明道云登录失效，下一轮重试",
        "明道云网页登录失效，重新登录一次后仍失效，本批不建",
        "网页只读客户端不可用",
        "网页只读表列配置无效",
        "解析异常",
        "解析不完整",
        "解析草稿与政策条数不一致",
        "解析结果无法打包",
        "解析结果结构异常，未建单",
        "建单前置核对异常",
        "建单判定条数与草稿不一致，未建单",
        "建单判定结果无法识别",
        "建单失败：合成原因",
        "建单请求未发出",
        "建单结果未知",
        "建单回执未确认",
        "节目包读取未确认",
        "历史政策公司关联读取未确认",
        "同标签查重未确认，未建单",
        "判定时读取或解析未确认，未建单",
        "表结构读取未确认",
        "官方接口结果未确认",
        "官方接口响应超出限制",
        "平台查重分页不完整，未建单",
        "历史政策查询分页不完整",
        "凭据冲突，未建单",
        "关联列无法核对",
        "关联单元格格式无效",
        "关联计数与关联行不一致",
        "请求与拟写入值不一致",
        "用户标签与查得的标签行数不一致",
        "公司字段须为关联控件",
        "工作流回填排除清单无效：不得含草稿、固定或公司ID字段",
        "不写字段清单无效：不得含草稿、固定或公司ID字段",
        "表单含网页公式字段，060 flow 未接入，整体不装配建单",
        "档位须为 演练 / 测试 / 正式",
        "flow 私有配置无效",
        "模型补全异常",
        "模型补全调用失败",
    ),
}

CASES = [(category, reason) for category, reasons in KNOWN.items() for reason in reasons]


@pytest.mark.parametrize("category, reason", CASES, ids=[f"{c}-{i}" for i, (c, _) in enumerate(CASES)])
def test_known_reason_has_named_category(category, reason):
    assert reason_category(reason) == category
    assert reason_category(reason) != OTHER_REASON


def test_no_known_reason_falls_into_other():
    assert [reason for _, reason in CASES if reason_category(reason) == OTHER_REASON] == []


def test_eligible_joined_code_and_reason_keeps_category():
    # 主路在原因码与原因归类不同时写「原因码｜原因」（flow.eligible），拼接后仍按首个命中归类。
    assert reason_category("公司不确定：需申请人补充", "公司不确定") == NEEDS_APPLICANT
    assert reason_category("R8 标签结束日期查不到｜R8 标签结束日期查不到") == NEEDS_CONFIGURER


def test_unregistered_text_is_other_and_every_category_has_label():
    assert reason_category("合成的未登记原因") == OTHER_REASON
    assert reason_category(None) == OTHER_REASON
    assert set(CATEGORIES) == set(CATEGORY_LABELS) and OTHER_REASON in CATEGORIES
    assert set(KNOWN) | {OTHER_REASON} == set(CATEGORIES)


def test_not_built_event_categories_use_named_classes():
    event = NotBuilt("<r@example.com>", "<a@example.org>",
                     (("甲", "平台已有同名记录"), ("乙", "互斥组须为是，交人工确认"), ("整封", "解析异常")))
    assert event.categories == (NEEDS_REVIEW, RULE_BLOCKED, SYSTEM_ISSUE)
