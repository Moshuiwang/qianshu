"""#276：网页只读客户端不得携带服务端下发的会话 cookie（合成服务端，不连真实明道云）。"""
import httpx

from qianshu.mingdao import web_read as W

TABLES = {"company": {"worksheet_id": "ws_web_company", "app_id": "app_other", "view_id": "view_company"}}
OLD, NEW = "tok-old-aaaaaaaaaaaa", "tok-new-bbbbbbbbbbbb"


class Server:
    """模拟明道云：响应用 Set-Cookie 下发会话；请求带 cookie 时优先认 cookie、不看 Authorization 头。"""

    def __init__(self):
        self.valid = {OLD}
        self.tokens = [OLD, NEW]
        self.relogins = 0
        self.seen = []  # (cookie 头, Authorization 头, 状态码)

    def token(self):
        return self.tokens[min(self.relogins, 1)]

    def relogin(self):
        # 旧会话已过期；重登把新会话写进状态文件。
        self.relogins += 1

    def handler(self, request):
        cookie = request.headers.get("cookie")
        auth = request.headers.get("authorization", "")
        if cookie and "md_pss_id=" in cookie:
            session = cookie.split("md_pss_id=", 1)[1].split(";")[0]
        else:
            session = auth.removeprefix("md_pss_id ")
        status = 200 if session in self.valid else 401
        self.seen.append((cookie, auth, status))
        if status == 401:
            return httpx.Response(401, json={"state": 0, "exception": "帐号已退出"})
        return httpx.Response(200, headers={"Set-Cookie": f"md_pss_id={session}; Domain=.mingdao.com; Path=/"},
                              json={"state": 1, "data": {"controls": []}})


def test_relogin_uses_new_session_not_stored_cookie():
    server = Server()
    reader = W.WebReader(TABLES, server.token, relogin=server.relogin, transport=httpx.MockTransport(server.handler))
    try:
        assert reader.schema("company") == {"controls": []}   # 首次 200，服务端下发旧会话 cookie
        server.valid = {NEW}                                    # 旧会话过期，只认新会话
        assert reader.schema("company") == {"controls": []}   # 401 → 重登 → 用新会话重试成功
    finally:
        reader.close()
    assert server.relogins == 1
    assert [status for _, _, status in server.seen] == [200, 401, 200]
    cookie, auth, _ = server.seen[-1]
    assert cookie is None or OLD not in cookie
    assert auth == "md_pss_id " + NEW
    assert all(c is None for c, _, _ in server.seen)
