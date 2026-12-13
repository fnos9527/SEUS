"""
SEUS Community 每日自动抽奖脚本
流程：账号密码登录 -> 打开抽奖页 -> 记录积分/剩余次数 -> 抽奖（最多3次）-> 发送 TG 消息
"""
import os
import re
import time
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE = "https://s.eus"
HOME_URL = f"{BASE}/zh"
LOTTERY_URL = f"{BASE}/zh/lottery"
MAX_DRAWS = 3

EMAIL = os.environ["SEUS_EMAIL"]
PASSWORD = os.environ["SEUS_PASSWORD"]
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")


def send_tg(text: str):
    print(text)
    if not TG_TOKEN or not TG_CHAT_ID:
        print("未配置 TG_BOT_TOKEN / TG_CHAT_ID，跳过推送")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=20,
        )
    except Exception as e:
        print("TG 推送失败:", e)


def send_tg_photo(path: str, caption: str = ""):
    """把截图发到 TG，方便排查"""
    if not TG_TOKEN or not TG_CHAT_ID or not os.path.exists(path):
        return
    try:
        with open(path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                data={"chat_id": TG_CHAT_ID, "caption": caption[:1000]},
                files={"photo": f},
                timeout=60,
            )
    except Exception as e:
        print("TG 截图推送失败:", e)


def dump_page(page):
    """把当前页面的文字和输入框信息打印到日志，方便排查"""
    try:
        print("=" * 20, "页面调试信息", "=" * 20)
        print("URL:", page.url)
        print("标题:", page.title())
        print("页面文字(前2000字):\n", body_text(page)[:2000])
        inputs = page.locator("input").evaluate_all(
            "els => els.map(e => ({type: e.type, name: e.name, placeholder: e.placeholder, visible: !!e.offsetParent}))"
        )
        print("输入框:", inputs)
        print("=" * 52)
    except Exception as e:
        print("输出调试信息失败:", e)


def body_text(page) -> str:
    return page.locator("body").inner_text()


def get_points(page) -> str:
    """读取右侧 SEUS Coin 当前积分"""
    m = re.search(r"SEUS Coin\s+([\d,]+(?:\.\d+)?)", body_text(page))
    return m.group(1) if m else "未知"


def get_remaining(page) -> int:
    """读取 '今日剩余 N 次'"""
    m = re.search(r"今日剩余\s*(\d+)\s*次", body_text(page))
    return int(m.group(1)) if m else -1


def is_logged_out(page) -> bool:
    """未登录时页头有“立即加入”按钮"""
    btn = page.get_by_text("立即加入", exact=True)
    return btn.count() > 0 and btn.first.is_visible()


def click_first_visible(page, candidates, timeout=3000) -> bool:
    """依次尝试点击候选文字中第一个可见的元素，成功返回 True"""
    for text, exact in candidates:
        loc = page.get_by_text(text, exact=exact)
        for i in range(loc.count()):
            el = loc.nth(i)
            try:
                if el.is_visible():
                    el.click(timeout=timeout)
                    print(f"点击了：{text}")
                    return True
            except Exception:
                continue
    return False


def login(page):
    """
    兼容两种登录界面：
      A. 弹窗「加入 SEUS Community」：点“账号密码登录 / 使用邮箱登录”展开输入框
      B. 完整登录页「登录 欢迎回到 SEUS Community」：点“账号密码”标签页
    """
    page.goto(HOME_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(3000)

    pwd_input = page.locator('input[type="password"]:visible').first

    # 1. 打开登录界面（点页头/侧栏的“登录”）
    if not pwd_input.is_visible():
        click_first_visible(page, [("登录", True)])
        page.wait_for_timeout(2500)

    # 2. 切换到账号密码方式（两种界面的文字都尝试，最多重试几轮）
    switch_candidates = [
        ("账号密码登录", False),   # 弹窗 A
        ("使用邮箱登录", False),   # 弹窗 A 的另一种文案
        ("邮箱登录", False),
        ("账号密码", True),        # 完整页 B 的标签页
    ]
    for _ in range(5):
        if pwd_input.is_visible():
            break
        if not click_first_visible(page, switch_candidates):
            print("未找到切换账号密码的入口，等待页面加载…")
        page.wait_for_timeout(1500)

    try:
        pwd_input.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        page.screenshot(path="login_failed.png", full_page=True)
        dump_page(page)
        raise RuntimeError("没有找到密码输入框（登录界面可能又改版了），已保存截图 login_failed.png")

    # 3. 填写账号密码
    email_input = page.locator(
        'input[placeholder*="邮箱"]:visible, input[type="email"]:visible, input[name="email"]:visible, '
        'input[autocomplete="email"]:visible, input[autocomplete="username"]:visible, input[type="text"]:visible'
    ).first
    # 逐字输入，确保触发网页的输入事件（直接 fill 有时前端拿不到值）
    email_input.click()
    email_input.fill("")
    email_input.press_sequentially(EMAIL, delay=50)
    pwd_input.click()
    pwd_input.fill("")
    pwd_input.press_sequentially(PASSWORD, delay=50)
    page.wait_for_timeout(800)

    # 记录登录接口的返回（只看本站 /api/ 下的接口，忽略统计请求）
    login_result = {}

    def on_response(resp):
        u = resp.url
        if resp.request.method == "POST" and "s.eus/api/" in u and any(
            k in u for k in ("auth", "login", "session", "signin")
        ):
            try:
                body = resp.text()[:300]
            except Exception:
                body = ""
            print(f"[登录接口] {resp.status} {u}\n  返回: {body}")
            if "/login" in u:
                login_result["status"] = resp.status
                login_result["body"] = body

    page.on("response", on_response)

    # 4. 提交：点击和密码框在同一个弹窗里的“登录”按钮（弹窗中没有 <form>）
    submit = pwd_input.locator(
        'xpath=ancestor::*[.//button[normalize-space()="登录"]][1]//button[normalize-space()="登录"]'
    ).first
    if submit.count() > 0:
        print("找到弹窗内的登录按钮，点击提交")
        submit.scroll_into_view_if_needed()
        submit.click()
    else:
        print("未找到弹窗内登录按钮，改为回车提交")
        pwd_input.press("Enter")

    # 5. 以登录接口的返回为准（页面头部的登录状态刷新不及时，不能作为依据）
    for _ in range(20):
        if login_result:
            break
        page.wait_for_timeout(1000)
    page.wait_for_timeout(2000)
    page.remove_listener("response", on_response)
    print("已提交登录表单，当前页面:", page.url)

    if login_result:
        ok = login_result["status"] < 400 and '"ok"' in login_result["body"]
        if ok:
            cookies = [c["name"] for c in page.context.cookies() if "s.eus" in c.get("domain", "")]
            print("登录接口返回成功，当前 Cookie:", cookies)
            return
        page.screenshot(path="login_failed.png", full_page=True)
        raise RuntimeError(
            f"登录失败：接口返回 {login_result['status']} {login_result['body']}（请检查账号密码）"
        )

    # 没捕获到登录接口时，退回到页面判断
    for _ in range(15):
        page.wait_for_timeout(1000)
        try:
            if not pwd_input.is_visible() and not is_logged_out(page):
                print("登录成功:", page.url)
                return
        except Exception:
            pass

    page.screenshot(path="login_failed.png", full_page=True)
    dump_page(page)
    raise RuntimeError(
        "登录失败：未检测到登录接口返回，也未检测到登录状态，已保存截图 login_failed.png"
    )


def close_popup(page):
    """关闭抽奖结果弹窗"""
    for name in ["关闭", "确定", "知道了", "好的", "我知道了", "收下", "继续", "OK"]:
        btn = page.get_by_role("button", name=name, exact=True)
        if btn.count() > 0 and btn.first.is_visible():
            btn.first.click()
            page.wait_for_timeout(1000)
            return
    close_icon = page.locator('[role="dialog"] button[aria-label*="lose"], [role="dialog"] button:has(svg)').first
    if close_icon.count() > 0 and close_icon.is_visible():
        close_icon.click()
    else:
        page.keyboard.press("Escape")
    page.wait_for_timeout(1000)


def parse_prize(text: str) -> str:
    """从弹窗文字中提取奖品名，如 '20.00 SEC'、'昵称颜色卡「RedName Benefits」· 30 天'"""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if "获得" in lines:
        idx = lines.index("获得")
        if idx + 1 < len(lines):
            return lines[idx + 1]
    flat = " ".join(text.split())
    m = re.search(r"获得\s*(.+?)\s*(?:已到账|已自动|关闭|Close|$)", flat)
    if m:
        s = m.group(1).strip()
        # 去掉重复，如 "20.00 SEC 20.00 SEC 20.00 SEC" -> "20.00 SEC"
        r = re.match(r"^(.+?)(?:\s+\1)+$", s)
        return r.group(1) if r else s
    return flat


def wait_lottery_page(page):
    """等待抽奖页加载完成（次数用完后'立即抽奖'按钮可能消失，故不依赖它）"""
    page.get_by_text("幸运大转盘").first.wait_for(timeout=30000)
    for _ in range(15):  # 等积分数据加载，最多约 15 秒
        if get_points(page) != "未知":
            break
        page.wait_for_timeout(1000)
    page.wait_for_timeout(1000)


def draw_once(page) -> str:
    """点击立即抽奖并返回结果文字"""
    page.get_by_text("立即抽奖").first.click()
    result = ""
    try:
        dialog = page.locator('[role="dialog"], [role="alertdialog"]').first
        dialog.wait_for(state="visible", timeout=20000)
        page.wait_for_timeout(800)
        result = parse_prize(dialog.inner_text())
    except PWTimeout:
        # 没有弹窗时，读取“本轮结果”区域
        page.wait_for_timeout(3000)
        m = re.search(r"本轮结果\s+([^\n]+)", body_text(page))
        result = m.group(1).strip() if m else "未识别到结果"
    close_popup(page)
    return result


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            locale="zh-CN",
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = ctx.new_page()
        try:
            login(page)

            page.goto(LOTTERY_URL, wait_until="domcontentloaded")
            wait_lottery_page(page)

            before = get_points(page)
            if before == "未知":
                dump_page(page)
                print("⚠️ 抽奖页没读到积分，可能登录状态没有生效，请看上面的页面调试信息")
            remaining = get_remaining(page)
            print(f"抽奖前积分: {before}, 今日剩余: {remaining}")

            times = MAX_DRAWS if remaining < 0 else min(remaining, MAX_DRAWS)
            results = []
            for i in range(times):
                r = draw_once(page)
                print(f"第 {i + 1} 次: {r}")
                results.append(f"第{i + 1}次：{r}")
                page.wait_for_timeout(1500)

            try:
                page.reload(wait_until="domcontentloaded")
                wait_lottery_page(page)
                after = get_points(page)
                left = get_remaining(page)
            except Exception as e:  # 抽奖已完成，读取失败也照常推送
                print("读取抽奖后积分失败:", e)
                after, left = "未知", -1

            msg = [
                "🎰 SEUS 每日抽奖",
                f"账号：{EMAIL}",
                f"抽奖前积分：{before} SEC",
                f"今日可抽：{remaining if remaining >= 0 else '未知'} 次",
                "",
            ]
            msg += results if results else ["今日没有抽奖次数"]
            msg += ["", f"抽奖后积分：{after} SEC", f"剩余次数：{left if left >= 0 else '未知'}"]
            send_tg("\n".join(msg))
        except Exception as e:
            try:
                page.screenshot(path="error.png", full_page=True)
            except Exception:
                pass
            send_tg(f"❌ SEUS 抽奖失败\n账号：{EMAIL}\n错误：{e}\n页面：{page.url}")
            for shot in ("login_failed.png", "error.png"):
                send_tg_photo(shot, f"SEUS 失败截图 {shot}\n{page.url}")
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()
