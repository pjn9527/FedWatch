"""Use a dedicated CME website session for the collector."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout


WEB_HOSTS = {"www.cmegroup.com", "cmegroup.com"}
LOGIN_HOST = "login.cmegroup.com"
SSO_HOSTS = {LOGIN_HOST, "auth.cmegroup.com"}
OFFICIAL_LOGIN = "https://login.cmegroup.com/"
LOGIN_LABEL = re.compile(r"^(?:log\s*in|sign\s*in)$", re.I)
LOGOUT_LABEL = re.compile(r"^(?:log\s*out|sign\s*out)$", re.I)
ACCESS_TITLE = re.compile(r"Maintain\s+free\s+access\s+to\s+10.minute\s+delayed\s+data", re.I)
BAD_GATEWAY = re.compile(r"^(?:502\s*[-:–]?\s*(?:Bad Gateway|Error)|Bad Gateway|HTTP (?:ERROR|错误)\s*502)$", re.I)


class CmeLoginError(RuntimeError):
    """Authentication failed before the collector could verify a signed-in page."""


def auth_directory():
    configured = os.environ.get("FEDWATCH_AUTH_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "FedWatch" / "auth"
    return Path.home() / ".local" / "state" / "fedwatch" / "auth"


@contextmanager
def locked_session():
    directory = auth_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Two collectors must not submit the same credentials or overwrite newer cookies.
    # SQLite releases the lock even if the browser or the process is interrupted.
    with closing(sqlite3.connect(directory / "session.lock", timeout=1)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise CmeLoginError("另一轮采集正在使用 CME 会话，请稍后重试。") from None
        username = os.environ.get("FEDWATCH_CME_USERNAME")
        # Switching accounts must not reuse the previous user's signed-in cookies.
        key = hashlib.sha256(username.casefold().encode("utf-8")).hexdigest() if username else "manual"
        yield directory / f"session-{key}.json"


def read_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(state, dict) and isinstance(state.get("cookies"), list)
                and isinstance(state.get("origins"), list)):
            return state
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError):
        pass
    logging.warning("CME 会话文件格式无效，将重新登录。")
    return None


def save_state(context, path):
    state = context.storage_state(indexed_db=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="session-")
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def host_of(page):
    url = urlsplit(page.url)
    return url.netloc.lower() if url.scheme == "https" else ""


def at_fedwatch(location, url):
    actual = urlsplit(location)
    expected = urlsplit(url).path.rstrip("/").removesuffix(".html")
    return (actual.scheme == "https" and actual.netloc.lower() in WEB_HOSTS
            and actual.path.rstrip("/").removesuffix(".html") == expected)


def action(container, label):
    return (container.get_by_role("button", name=label)
            .or_(container.get_by_role("link", name=label))
            .or_(container.get_by_role("menuitem", name=label)).filter(visible=True).first)


def access_notice(page):
    # The live site's heading is #cme-md-title; its dialog contains "Close modal".
    return (page.locator('[aria-labelledby~="cme-md-title"]')
            .or_(page.get_by_role("dialog", name=ACCESS_TITLE)).filter(visible=True).first)


def dismiss_access_notice(page):
    notice = access_notice(page)
    if not notice.is_visible():
        return False
    button = notice.get_by_role("button", name="Close modal", exact=True)
    logging.info("检测到 CME 行情公告，点击右上角关闭按钮。")
    try:
        button.click(timeout=4_000)
        notice.wait_for(state="hidden", timeout=4_000)
    except PlaywrightTimeout:
        if notice.is_visible():
            raise CmeLoginError("CME 行情公告仍遮挡页面，右上角的关闭按钮未生效。") from None
    logging.info("已确认 CME 行情公告消失。")
    return True


def account_status(page, dismiss_notices, *, wait_for_session=False):
    """Read an explicit Log In or Log Out action in the website account menu."""
    if host_of(page) not in WEB_HOSTS:
        raise CmeLoginError("未回到 CME 官网页面，无法确认登录状态。")
    dismiss_notices(page)
    header = page.get_by_role("banner").first
    login = action(header, LOGIN_LABEL)
    logout = action(page, LOGOUT_LABEL)
    menu = header.get_by_role("button", name="User account menu", exact=True)
    account_controls = logout.or_(menu).filter(visible=True).first
    login.or_(account_controls).filter(visible=True).first.wait_for(timeout=20_000)
    if not logout.is_visible() and not menu.is_visible():
        if not wait_for_session:
            return False
        # The guest link may stay visible alongside the hydrated account menu.
        try:
            account_controls.wait_for(state="visible", timeout=15_000)
        except PlaywrightTimeout:
            logging.info("CME 页头未出现账户菜单或退出入口（Log In 可见=%s）。", login.is_visible())
            return False
    if logout.is_visible():
        return True
    dismiss_notices(page)
    opened_here = menu.get_attribute("aria-expanded", timeout=5_000) != "true"
    if opened_here:
        menu.click(timeout=5_000)
    try:
        logout.wait_for(state="visible", timeout=15_000 if wait_for_session else 6_000)
        return True
    except PlaywrightTimeout:
        logging.info("CME 账户菜单中未见退出入口（Log In 可见=%s）。", login.is_visible())
        return False
    finally:
        if opened_here and menu.is_visible():
            try:
                menu.click(timeout=1_000)
            except PlaywrightTimeout:
                logging.info("CME 账户菜单收起超时，保留已读取的账户状态。")


def credentials():
    username = os.environ.get("FEDWATCH_CME_USERNAME")
    password = os.environ.get("FEDWATCH_CME_PASSWORD")
    if bool(username) != bool(password):
        raise CmeLoginError("自动登录需要同时提供 CME 用户名和密码。")
    return (username, password) if username else None


class LoginNavigation:
    """Record website/SSO navigation across tabs without retaining URLs or form values."""

    def __init__(self):
        self.stage = "检查 FedWatch 账户状态"
        self.gateway = None
        self.form_seen = False
        self.last_document = None
        self.target = None
        self.reset_returns()

    def reset_returns(self):
        self.sso_visited = False
        self.website_returned = False
        self.return_count = 0
        self.landing_tab = None

    def top_document(self, request):
        try:
            frame = request.frame
        except Error:
            # A popup's navigation may precede creation of its frame.
            return self.target is None
        if frame is None:
            return self.target is None
        return frame.parent_frame is None and (self.target is None or frame.page is self.target)

    def request(self, request):
        host = host_of(request)
        if request.resource_type != "document" or host not in WEB_HOSTS | SSO_HOSTS:
            return
        if not self.top_document(request):
            return
        self.last_document = (request.method, host)
        logging.info("CME 登录导航 | %s | %s %s", self.stage, request.method, host)

    def response(self, response):
        host = host_of(response)
        if host not in WEB_HOSTS and host not in SSO_HOSTS:
            return
        request = response.request
        document = request.resource_type == "document"
        if document:
            if not self.top_document(request):
                return
        elif not (self.target is None and host in SSO_HOSTS and request.resource_type in ("xhr", "fetch")
                  and response.status >= 500):
            return
        logging.info("CME 登录 | %s | %s %s | %s | HTTP %d",
                     self.stage, request.method, host, request.resource_type, response.status)
        if document and self.target is None and host in SSO_HOSTS:
            self.sso_visited = True
            self.website_returned = False
        elif (document and self.target is None and self.sso_visited and not self.website_returned
              and host in WEB_HOSTS and request.method == "GET" and 200 <= response.status < 300):
            self.website_returned = True
            self.return_count += 1
            try:
                self.landing_tab = getattr(request.frame, "page", None)
            except Error:
                self.landing_tab = None  # Some popup responses arrive before a frame is available.
        if response.status in (502, 503, 504) and (document or self.form_seen and request.method == "POST"):
            self.gateway = (request.method, host, response.status)

    def check_gateway(self):
        if self.gateway is not None:
            method, host, status = self.gateway
            raise CmeLoginError(f"{self.stage}遇到网关错误：{method} {host} HTTP {status}。") from None


class LoginEntranceError(CmeLoginError):
    """The website did not open the first login form."""


def wait_for_login(page, pair, interactive, navigation, dismiss_notices, *, from_header=False):
    """Return the live tab where CME landed, or the opener when the popup closed."""
    submitted = False
    used_popup = False
    started = time.monotonic()
    deadline = started + (240 if interactive else 45)

    while (now := time.monotonic()) < deadline:
        navigation.check_gateway()
        # The website may use either this tab or a separate SSO window.
        tabs = page.context.pages
        if not tabs:
            raise CmeLoginError("Chrome 已关闭，CME 登录尚未完成。")
        # The SSO callback can finish in the opener while a popup is still in front.
        if navigation.website_returned:
            logging.info("CME 登录流程已返回官网页面。")
            if navigation.landing_tab in tabs:
                return navigation.landing_tab
            return next((t for t in reversed(tabs) if host_of(t) in WEB_HOSTS), page)
        tab = tabs[-1]
        if tab is not page:
            used_popup = True
        elif used_popup:
            return page  # SSO closed its popup. Verify the shared session on FedWatch.
        host = host_of(tab)
        if host in SSO_HOSTS:
            # An initial redirect can load the login form before our listeners attach.
            navigation.sso_visited = True
        try:
            chrome_error = tab.url.startswith("chrome-error://")
            if host in WEB_HOSTS or host in SSO_HOSTS or chrome_error:
                try:
                    bad_gateway = tab.get_by_text(BAD_GATEWAY).first.is_visible()
                except Error:
                    if not chrome_error:
                        raise
                    bad_gateway = False
                if bad_gateway:
                    location = host or (navigation.last_document or ("", "Chrome"))[1]
                    raise LoginEntranceError(f"{navigation.stage}时，{location} 页面显示 502 Bad Gateway。")
            if chrome_error:
                # Chrome may replace a failed navigation with its own document.
                # Read only the error code if the page provides one.
                try:
                    labels = tab.locator(".error-code").all_text_contents()
                except Error:
                    labels = []
                net_error = re.search(r"\b(?:net::)?ERR_[A-Z0-9_]+\b", " ".join(labels))
                detail = f"（{net_error[0]}）" if net_error else ""
                message = f"{navigation.stage}时进入 Chrome 内部错误页{detail}。"
                if from_header and not navigation.form_seen:
                    raise LoginEntranceError(message)
                raise CmeLoginError(message)
            if host == LOGIN_HOST and tab.get_by_role("link", name="My Profile", exact=True).is_visible():
                return tab
            if host in WEB_HOSTS:
                # The pricing notice can also appear after the first LOG IN click.
                dismiss_notices(tab)
                guest = action(tab.get_by_role("banner").first, LOGIN_LABEL).is_visible()
                if not guest:
                    if action(tab, LOGOUT_LABEL).is_visible() or tab.get_by_role(
                            "button", name="User account menu", exact=True).is_visible():
                        return tab
                elif from_header and tab is page and not navigation.sso_visited and now - started >= 8:
                    raise LoginEntranceError("点击 LOG IN 后仍停在 FedWatch 游客页。")
            elif host == LOGIN_HOST and not submitted:
                user = tab.locator("input#user")
                password = tab.locator("input#pwd[type=password]")
                submit = tab.get_by_role("button", name=LOGIN_LABEL)
                if user.is_visible() and password.is_visible() and submit.is_visible():
                    if not navigation.form_seen:
                        logging.info("已到达 CME 官方账号密码表单。")
                    navigation.form_seen = True
                    navigation.stage = "处理 CME 登录表单"
                    if pair:
                        user.fill(pair[0], timeout=5_000)
                        password.fill(pair[1], timeout=5_000)
                        submitted = True
                        navigation.stage = "提交登录表单并等待验证"
                        submit.click(timeout=10_000)
                        logging.info("已提交一次 CME 登录表单，等待官网确认。")
            tab.wait_for_timeout(350)
        except Error:
            # A closing SSO popup can interrupt any locator call, including click.
            if not tab.is_closed() or not page.context.pages:
                raise
    else:
        if not navigation.form_seen:
            raise CmeLoginError("等待 CME 官方账号密码表单超时，未检测到完整表单。")
        raise CmeLoginError("已到达 CME 官方账号密码表单，等待官网确认登录超时。请在可见 Chrome 中查看页面提示。")


def check_fedwatch_tab(target, url, dismiss_notices, navigation):
    navigation.target = target
    navigation.gateway = None
    target.bring_to_front()
    response = target.goto(url, wait_until="domcontentloaded", timeout=90_000)
    navigation.check_gateway()
    if response is not None and not response.ok:
        raise CmeLoginError(f"重新打开 FedWatch 遇到 HTTP {response.status}，已保留暂存会话。")
    if not at_fedwatch(target.url, url):
        if host_of(target) not in WEB_HOSTS | SSO_HOSTS:
            raise CmeLoginError("打开 FedWatch 后被重定向到其他页面，已保留暂存会话。")
        # An HTTP 200 from SSO can be a form that automatically POSTs back to CME.
        try:
            target.wait_for_url(lambda location: at_fedwatch(location, url),
                                wait_until="domcontentloaded", timeout=20_000)
        except PlaywrightTimeout:
            navigation.check_gateway()
            raise CmeLoginError("重新打开 FedWatch 后仍停留在 CME 跳转页，已保留暂存会话。") from None
        navigation.check_gateway()
    signed_in = account_status(target, dismiss_notices, wait_for_session=True)
    if not at_fedwatch(target.url, url):
        raise CmeLoginError("确认账户时离开了 FedWatch 页面，已保留暂存会话。")
    return signed_in


def reopen_fedwatch(page, url, dismiss_notices, navigation, pending):
    context = page.context
    navigation.stage = "暂存 CME 登录会话"
    save_state(context, pending)
    logging.info("已暂存 CME 会话。")
    if navigation.return_count == 1:
        # The observed account page began a second SSO exchange eight seconds after its first 200.
        navigation.stage = "等待 CME 账户页完成后续登录回跳"
        logging.info("保持登录页打开，等待后续官网回跳（最多 15 秒）。")
        if page in context.pages:
            try:
                page.bring_to_front()
            except Error:
                if not page.is_closed():
                    raise
        try:
            context.wait_for_event(
                "response", predicate=lambda _: navigation.return_count > 1 or navigation.gateway is not None,
                timeout=15_000,
            )
        except PlaywrightTimeout:
            pass  # Some successful logins have just one round trip.
        if navigation.gateway:
            method, host, status = navigation.gateway
            logging.warning("登录页后续回跳遇到 %s %s HTTP %d，继续在 FedWatch 核实会话。", method, host, status)
        else:
            save_state(context, pending)
        logging.info("已观察到 %d 轮登录回跳，开始验证 FedWatch。", navigation.return_count)

    navigation.stage = "重新打开 FedWatch 确认登录"
    target = context.new_page()
    if not check_fedwatch_tab(target, url, dismiss_notices, navigation):
        # A new tab shares cookies, but the landing tab also keeps its own page session.
        landing = navigation.landing_tab or page
        if landing in context.pages and host_of(landing) in WEB_HOSTS:
            target = landing
            navigation.stage = "在登录返回的原标签页验证 FedWatch"
        else:
            navigation.stage = "在当前标签页重新加载 FedWatch"
        logging.info("新标签页未确认登录。%s，仅重新访问一次。", navigation.stage)
        if not check_fedwatch_tab(target, url, dismiss_notices, navigation):
            raise CmeLoginError("两次打开 FedWatch 均未确认登录，已保留暂存会话，本轮未采集 CME 数据。")
    logging.info("重新打开的 FedWatch 已确认登录。")
    return target


def sign_in(page, url, dismiss_notices, interactive, navigation, state_path):
    website = host_of(page) in WEB_HOSTS
    if not website and host_of(page) not in SSO_HOSTS:
        raise CmeLoginError("未到达 CME 官网或官方登录页。")
    pending = state_path.with_suffix(".pending")
    cached = state_path.is_file() or pending.is_file()
    if website and account_status(page, dismiss_notices, wait_for_session=cached):
        if not at_fedwatch(page.url, url):
            return reopen_fedwatch(page, url, dismiss_notices, navigation, pending)
        logging.info("CME 已确认登录，复用浏览器会话。")
        return page
    # The verified state was tried first. A newer login may have been interrupted
    # between reaching the account dashboard and verifying FedWatch.
    if state_path.is_file() and pending.is_file():
        candidate = read_state(pending)
        if candidate is not None:
            navigation.stage = "恢复上次暂存的会话"
            page.context.set_storage_state(candidate)
            page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            navigation.check_gateway()
            if host_of(page) in WEB_HOSTS and account_status(page, dismiss_notices, wait_for_session=True):
                if not at_fedwatch(page.url, url):
                    return reopen_fedwatch(page, url, dismiss_notices, navigation, pending)
                logging.info("FedWatch 已确认上次暂存的登录会话。")
                return page
            website = host_of(page) in WEB_HOSTS
            if not website and host_of(page) not in SSO_HOSTS:
                raise CmeLoginError("恢复会话后未到达 CME 官网或官方登录页。")

    pair = credentials()
    if not pair and not interactive:
        raise CmeLoginError("CME 需要重新登录。请提供登录凭据，或在本地运行可见浏览器完成登录。")
    logging.info("CME 需要登录。若出现额外验证，请在 Chrome 内完成。")
    navigation.stage = "打开 CME 登录表单"
    navigation.reset_returns()
    try:
        if website:
            # The header appears before CME inserts its pricing announcement.
            try:
                access_notice(page).wait_for(state="visible", timeout=3_000)
            except PlaywrightTimeout:
                pass  # Returning visitors may have no pricing announcement.
            dismiss_notices(page)
            login = action(page.get_by_role("banner").first, LOGIN_LABEL)
            try:
                login.click(timeout=5_000)
            except PlaywrightTimeout:
                if not dismiss_notices(page):
                    raise
                login.click(timeout=5_000)
        landing = wait_for_login(page, pair, interactive, navigation, dismiss_notices, from_header=website)
    except (Error, CmeLoginError) as exc:
        if navigation.form_seen:
            raise
        if navigation.gateway:
            method, host, status = navigation.gateway
            if method != "GET":
                raise
            reason = f"{host} HTTP {status}"
        elif isinstance(exc, LoginEntranceError) and (
                navigation.last_document is None or navigation.last_document[0] == "GET"):
            reason = str(exc)
        else:
            raise
        logging.warning("%s 尚未到达账号密码表单，改用一次 CME 官方登录入口。", reason)
        navigation.stage = "打开 CME 官方备用登录入口"
        navigation.gateway = None
        navigation.reset_returns()
        tab = page.context.pages[-1] if page.context.pages else page
        tab.goto(OFFICIAL_LOGIN, wait_until="domcontentloaded", timeout=45_000)
        landing = wait_for_login(page, pair, interactive, navigation, dismiss_notices)

    return reopen_fedwatch(landing, url, dismiss_notices, navigation, pending)


def authenticate(page, url, state_path, dismiss_notices, interactive):
    navigation = LoginNavigation()
    context = page.context
    listener = navigation.response
    requests = navigation.request
    context.on("request", requests)
    context.on("response", listener)
    try:
        target = sign_in(page, url, dismiss_notices, interactive, navigation, state_path)
        pending = state_path.with_suffix(".pending")
        navigation.stage = "保存已确认的 FedWatch 会话"
        save_state(context, pending)
        pending.replace(state_path)
        logging.info("已保存 FedWatch 登录会话，供下次采集复用。")
        return target
    except PlaywrightTimeout:
        navigation.check_gateway()
        raise CmeLoginError(f"{navigation.stage}超时。") from None
    except OSError as exc:
        raise CmeLoginError(f"{navigation.stage}时读写本地会话失败（{type(exc).__name__}）。") from None
    except Error as exc:
        navigation.check_gateway()
        # Playwright diagnostics can include form values and SSO callback URLs.
        net_error = re.search(r"\bnet::ERR_[A-Z0-9_]+\b", str(exc))
        detail = net_error[0] if net_error else type(exc).__name__
        raise CmeLoginError(f"{navigation.stage}失败（{detail}）。") from None
    finally:
        context.remove_listener("request", requests)
        context.remove_listener("response", listener)
