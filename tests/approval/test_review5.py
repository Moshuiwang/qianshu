"""末轮（astra 复核 96b3480）：地址正则放宽到非 ASCII 域名。先在 96b3480 上判红。"""

import pytest

from qianshu.approval.redact import EMAIL_MASK, redact


@pytest.mark.parametrize("text, expected", [
    ("联系 alex@büro.example 即可", f"联系 {EMAIL_MASK} 即可"),                      # 重音字母域名
    ("联系 合成@例子.中国 即可", f"联系 {EMAIL_MASK} 即可"),                          # 中文域名
    ("发件人：合成甲 <alex@büro.example>", f"发件人：合成甲 <{EMAIL_MASK}>"),         # 尖括号
    ("抄送：合成乙 <用户@例子.公司>；合成丙", f"抄送：合成乙 <{EMAIL_MASK}>；合成丙"),
    ("联系 info@example.org。谢谢", f"联系 {EMAIL_MASK}。谢谢"),                      # 句末标点不吞
    ("| 发件人 | a@example.org |", f"| 发件人 | {EMAIL_MASK} |"),
])
def test_non_ascii_domains_masked(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize("text", ["请 @张三 看一下", "@张三 同意", "金额<100元的用户", "仅限充值金额<100元，>50元",
                                  "邮件 a@b 不完整"])
def test_mentions_and_lone_angle_kept(text):
    assert redact(text) == text
