"""One short-lived, owner-bound workspace for interactive authorization."""
import asyncio
import base64
import io
import logging
import os
import secrets
import shutil
import time
from urllib.parse import urlsplit, quote

import qrcode
from PIL import Image
from playwright.async_api import async_playwright, Error as BrowserError
from engine.const import PROVIDERS
from engine.providers import FengchaoClient
from engine.qr_login import TaobaoQrLogin
from engine.xiaomi_qr import XiaomiQrLogin
from engine.web_login import import_session, SessionImportError

SITES = {
    'jd': ('jd.com', '360buyimg.com', 'jdstatic.com', 'jdpay.com', 'jdcdn.com'),
    'pdd': ('yangkeduo.com', 'pinduoduo.com', 'pinduoduo.net', 'pddpic.com', 'pddstatic.com'),
    'taobao': ('taobao.com', 'tmall.com', 'alicdn.com', 'alibaba.com', 'alipay.com', 'tbcdn.cn', 'taobao.net'),
}
SITES['cainiao'] = SITES['taobao'] + ('cainiao.com',)


class Notice(Exception):
    """Only fixed, non-sensitive text may cross the API boundary."""


def allowed(site, url, top=False):
    try:
        u = urlsplit(url)
        if u.scheme != 'https' or u.port not in (443, None) or u.username is not None:
            return False
        host = u.hostname or ''
        domains = SITES[site]
        if top:
            domains = {'jd': ('jd.com',), 'taobao': ('taobao.com', 'tmall.com'),
                       'cainiao': ('taobao.com', 'tmall.com', 'cainiao.com'),
                       'pdd': ('yangkeduo.com', 'pinduoduo.com')}[site]
        return any(host == d or host.endswith('.' + d) for d in domains)
    except (KeyError, ValueError):
        return False


def portal(site):
    return PROVIDERS[site]['configuration_url']


def encode(data):
    return base64.b64encode(data).decode('ascii')


def frame_ready(raw):
    """Chromium can paint only the blank background during a redirect."""
    with Image.open(io.BytesIO(raw)) as frame:
        frame.draft('L', (180, 120))
        low, high = frame.convert('L').getextrema()
        return high - low > 12


# Report only the visible official image's position, never its source or contents.
JD_BOX = """() => {
    const img = document.getElementById("passport-main-qrcode-img");
    if (!img?.complete || !img.naturalWidth ||
        new URL(img.currentSrc || img.src, location.href).origin !== "https://qr.m.jd.com") return null;
    const {x,y,width,height} = img.getBoundingClientRect();
    if (width<72 || Math.abs(width-height)>4 || x<0 || y<0 ||
        x+width>innerWidth || y+height>innerHeight ||
        ![0.2,0.8].every(i=>{
            const cover = document.elementFromPoint(x+width*i,y+height*i);
            return cover===img || (cover?.closest('.qrcode-jd-logo-warp') &&
                document.elementsFromPoint(x+width*i,y+height*i).includes(img));
        })) return null;
    return [x,y,width,height];
}"""


def browser_login(site, rows):
    # Only cookies matching the official order URL from this login's isolated context.
    fields = {}
    for c in rows:
        if c['name'] not in fields and not any(k in c['value'] for k in '\r\n;'):
            fields[c['name']] = c['value']
    return import_session(site, '; '.join(k + '=' + v for k, v in fields.items()))


class Workspace:
    def __init__(self, base, owner, site, action, name, replace_id, username='', password=''):
        self.owner, self.site, self.action = owner, site, action
        self.name, self.replace_id = name, replace_id
        self.username, self.password = username, password
        self.token = secrets.token_hex(20)
        self.profile = secrets.token_hex(32)
        self.directory = base / ('guotrace-jd-' + self.profile)
        self.deadline = time.monotonic() + 300
        self.pw = self.context = self.qr = self.challenge = None
        self.capture = self.target = None
        self.started_with = None
        self.returned = False
        self.redirects = 0
        self.session = None
        self.verified = None
        self.last_check = 0
        self.committed = False
        self.size = (1220, 790) if site != 'pdd' else (430, 820)

    async def open(self, session, phone, previous=None):
        self.session = session
        if self.action == 'password' and self.site in ('taobao', 'cainiao', 'jd'):
            # Headless form login: fill the official login page, submit, and
            # wait for the redirect that proves the session is valid.
            self.directory.mkdir(mode=0o700)
            self.pw = await async_playwright().start()
            w, h = self.size
            self.context = await self.pw.chromium.launch_persistent_context(
                str(self.directory), executable_path=os.environ.get('BROWSER_BIN', '/usr/bin/chromium'),
                headless=True, timeout=85000, accept_downloads=False, service_workers='block', locale='zh-CN',
                timezone_id='Asia/Shanghai', viewport={'width': w, 'height': h},
                args=['--disable-sync', '--disable-background-networking', '--disable-extensions',
                      '--disk-cache-size=33554432', '--disable-features=Translate',
                      '--disable-blink-features=AutomationControlled', '--no-sandbox'],
            )
            await self.context.route('**/*', self._filter)
            await self.context.add_init_script(
                'Object.defineProperty(navigator,"webdriver",{get:()=>undefined});'
                'window.chrome={runtime:{}};'
                'Object.defineProperty(navigator,"plugins",{get:()=>[1,2,3,4,5]});'
                'Object.defineProperty(navigator,"languages",{get:()=>["zh-CN","zh","en"]});'
            )
            page = self.page()
            if self.site in ('taobao', 'cainiao'):
                login = ('https://login.taobao.com/havanaone/login/login.htm?bizName=taobao&f=top&redirectURL='
                         + quote(portal(self.site), safe=''))
            else:
                login = 'https://passport.jd.com/login/login.aspx?ReturnUrl=' + quote(portal('jd'), safe='')
            await page.goto(login, wait_until='commit', timeout=32000)
            await self._fill_login(page)
            # Leave the deadline generous: the operator may need to solve a
            # slider or image challenge on screen before the session is valid.
            self.deadline = time.monotonic() + 300
            return {'width': w, 'height': h}
        if self.action == 'web' and self.site in SITES:
            if previous:
                # Only reuse this account's own private directory. Work on a copy so
                # closing a login attempt cannot invalidate the previous version.
                source = self.directory.parent / ('guotrace-jd-' + previous)
                if not source.is_dir() or source.is_symlink():
                    raise Notice('旧浏览器目录不可用，请选择新窗口登录。')
                await asyncio.to_thread(shutil.copytree, source, self.directory,
                    symlinks=True, ignore=shutil.ignore_patterns('Singleton*','Cache','Code Cache',
                        'GPUCache','ShaderCache','Crashpad','BrowserMetrics*','*.tmp','*.lock'))
                self.directory.chmod(0o700)
            else:
                self.directory.mkdir(mode=0o700)
            self.pw = await async_playwright().start()
            w, h = self.size
            self.context = await self.pw.chromium.launch_persistent_context(
                str(self.directory), executable_path=os.environ.get('BROWSER_BIN', '/usr/bin/chromium'),
                headless=True, timeout=85000, accept_downloads=False, service_workers='block', locale='zh-CN',
                timezone_id='Asia/Shanghai', viewport={'width': w, 'height': h},
                is_mobile=self.site == 'pdd', has_touch=self.site == 'pdd',
                args=['--disable-sync', '--disable-background-networking', '--disable-extensions',
                      '--disk-cache-size=33554432', '--disable-features=Translate',
                      '--disable-blink-features=AutomationControlled', '--no-sandbox'],
            )
            await self.context.route('**/*', self._filter)
            await self.context.add_init_script(
                'Object.defineProperty(navigator,"webdriver",{get:()=>undefined});'
                'window.chrome={runtime:{}};'
                'Object.defineProperty(navigator,"plugins",{get:()=>[1,2,3,4,5]});'
                'Object.defineProperty(navigator,"languages",{get:()=>["zh-CN","zh","en"]});'
            )
            if self.site == 'jd' and previous:
                self.started_with = await self._jd_binding()
            if self.site in ('taobao', 'cainiao') and not previous:
                login = 'https://login.taobao.com/havanaone/login/login.htm?bizName=taobao&f=top&redirectURL='
                await self.page().goto(login+quote(portal(self.site), safe=''), wait_until='commit', timeout=32000)
            else:
                await self.home()
            self.deadline = time.monotonic() + 300
            return {'width': w, 'height': h}
        if self.action == 'qr' and self.site in ('taobao', 'cainiao', 'xiaomi'):
            self.qr = (XiaomiQrLogin if self.site == 'xiaomi' else TaobaoQrLogin)(session)
            state = await self.qr.async_start()
            buf = io.BytesIO()
            qrcode.make(state.code_content).save(buf, format='PNG')
            return {'image': encode(buf.getvalue())}
        if self.action == 'sms' and self.site in ('fengchao', 'pdd'):
            if self.site == 'fengchao':
                self.challenge = await FengchaoClient.async_send_code(session, phone)
                return {'sent': True}
            # Pinduoduo SMS login: open the login page in headless browser,
            # auto-fill phone number, user enters SMS code on the live screen view.
            self.directory.mkdir(mode=0o700)
            self.pw = await async_playwright().start()
            w, h = self.size
            self.context = await self.pw.chromium.launch_persistent_context(
                str(self.directory), executable_path=os.environ.get('BROWSER_BIN', '/usr/bin/chromium'),
                headless=True, timeout=85000, accept_downloads=False, service_workers='block', locale='zh-CN',
                timezone_id='Asia/Shanghai', viewport={'width': w, 'height': h},
                is_mobile=True, has_touch=True,
                args=['--disable-sync', '--disable-background-networking', '--disable-extensions',
                      '--disk-cache-size=33554432', '--disable-features=Translate',
                      '--disable-blink-features=AutomationControlled', '--no-sandbox'],
            )
            await self.context.route('**/*', self._filter)
            await self.context.add_init_script(
                'Object.defineProperty(navigator,"webdriver",{get:()=>undefined});'
                'window.chrome={runtime:{}};'
                'Object.defineProperty(navigator,"plugins",{get:()=>[1,2,3,4,5]});'
                'Object.defineProperty(navigator,"languages",{get:()=>["zh-CN","zh","en"]});'
            )
            # Navigate to the Pinduoduo login page and auto-fill phone number
            page = self.page()
            login_url = 'https://mobile.yangkeduo.com/login.html?from=' + quote('https://mobile.yangkeduo.com/orders.html', safe='')
            await page.goto(login_url, wait_until='commit', timeout=32000)
            # Wait for login form to render, then fill phone number
            if phone:
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    try:
                        # 1. Click "手机登录" tab if present
                        await page.evaluate('''() => {
                            const els = document.querySelectorAll('a,button,div,span,li');
                            for (const el of els) {
                                const t = (el.innerText || '').trim();
                                if (t === '手机登录' || t === '手机号登录' || t === '短信登录') {
                                    el.click(); return;
                                }
                            }
                        }''')
                        # 2. Fill phone number using nativeInputValueSetter for React/Vue compatibility
                        filled = await page.evaluate('''(p) => {
                            const inputs = document.querySelectorAll('input');
                            for (const inp of inputs) {
                                const t = (inp.placeholder || inp.getAttribute('aria-label') || '').toLowerCase();
                                if (/手机|电话|号码|phone/i.test(t) || inp.type === 'tel') {
                                    inp.focus();
                                    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                                    setter.call(inp, p);
                                    inp.dispatchEvent(new Event('input', {bubbles:true}));
                                    inp.dispatchEvent(new Event('change', {bubbles:true}));
                                    return true;
                                }
                            }
                            return false;
                        }''', phone)
                        if filled:
                            # Wait for SPA to process the input and enable the button
                            await asyncio.sleep(1)
                            # 3. Check "同意服务协议" - click at checkbox icon coordinates
                            # Pinduoduo uses custom icon checkboxes; JS .click() doesn't trigger React.
                            # Use Playwright native mouse.click() at real coordinates.
                            for attempt in range(8):
                                try:
                                    # Find the text node, get its position, click to the LEFT (icon position)
                                    coords = await page.evaluate('''() => {
                                        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                                        let node;
                                        while (node = walker.nextNode()) {
                                            const t = node.textContent || '';
                                            if (/已阅读.*同意|同意.*协议/.test(t)) {
                                                const rect = node.parentElement?.getBoundingClientRect();
                                                if (rect) return {x: rect.x - 8, y: rect.y + rect.height/2, w: rect.width};
                                            }
                                        }
                                        return null;
                                    }''')
                                    if coords:
                                        # Click at icon position (left of text) and also try parent's left edge
                                        await page.mouse.click(coords['x'], coords['y'])
                                        await asyncio.sleep(0.3)
                                        # Also try clicking the parent element's left edge
                                        try:
                                            parent_coords = await page.evaluate('''() => {
                                                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                                                let node;
                                                while (node = walker.nextNode()) {
                                                    const t = node.textContent || '';
                                                    if (/已阅读.*同意/.test(t)) {
                                                        const parent = node.parentElement;
                                                        if (parent) {
                                                            const r = parent.getBoundingClientRect();
                                                            return {x: r.x + 5, y: r.y + r.height/2};
                                                        }
                                                    }
                                                }
                                                return null;
                                            }''')
                                            if parent_coords:
                                                await page.mouse.click(parent_coords['x'], parent_coords['y'])
                                        except Exception:
                                            pass
                                        await asyncio.sleep(0.5)
                                        # Verify it's checked
                                        checked = await page.evaluate('''() => {
                                            const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                                            let node;
                                            while (node = walker.nextNode()) {
                                                const t = node.textContent || '';
                                                if (/已阅读.*同意/.test(t)) {
                                                    const parent = node.parentElement;
                                                    if (parent) {
                                                        const icon = parent.querySelector('span,i,svg,div');
                                                        if (icon) {
                                                            const cls = (icon.className || '').toString();
                                                            if (/check|checked|active|on|selected/i.test(cls)) return true;
                                                        }
                                                    }
                                                }
                                            }
                                            return false;
                                        }''')
                                        if checked:
                                            break
                                    # Fallback: try clicking the text element directly
                                    try:
                                        await page.locator('text=已阅读').first.click(timeout=1500)
                                        break
                                    except Exception:
                                        pass
                                except Exception:
                                    await asyncio.sleep(0.5)
                            break
                        # Fallback: use Playwright native fill for first visible text input
                        try:
                            phone_input = page.locator('input:visible').first
                            await phone_input.fill(phone, timeout=2000)
                            await asyncio.sleep(1)
                            # Check agreement checkbox via coordinate click
                            for attempt in range(8):
                                try:
                                    coords = await page.evaluate('''() => {
                                        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                                        let node;
                                        while (node = walker.nextNode()) {
                                            const t = node.textContent || '';
                                            if (/已阅读.*同意|同意.*协议/.test(t)) {
                                                const rect = node.parentElement?.getBoundingClientRect();
                                                if (rect) return {x: rect.x - 8, y: rect.y + rect.height/2};
                                            }
                                        }
                                        return null;
                                    }''')
                                    if coords:
                                        await page.mouse.click(coords['x'], coords['y'])
                                        break
                                except Exception:
                                    await asyncio.sleep(0.5)
                            break
                        except Exception:
                            pass
                    except Exception:
                        pass
            self.deadline = time.monotonic() + 300
            return {'width': w, 'height': h}
        raise Notice('该平台不支持这个登录方式。')

    async def _filter(self, route):
        req = route.request
        top = req.is_navigation_request() and req.frame.parent_frame is None
        if not allowed(self.site, req.url, top):
            return await route.abort()
        await route.continue_()

    def page(self):
        pages = self.context.pages if self.context else []
        if not pages:
            raise Notice('登录窗口已关闭，请重新打开。')
        return pages[-1]

    async def home(self):
        page = self.page()
        await page.goto(portal(self.site), wait_until='commit', timeout=32000)

    async def _fill_login(self, page):
        if not (self.username and self.password):
            raise Notice('请提供用户名和密码。')
        # Official login pages render their form through JavaScript after the
        # navigation commits; poll every frame until both fields appear.
        user_input = pwd_input = None
        for _ in range(24):
            for frame in page.frames:
                user_input = (await frame.query_selector(
                    'input[name="loginId"], input#fm-snick, input[name="username"], '
                    'input#loginname, input[type="text"]'))
                pwd_input = await frame.query_selector('input[type="password"]')
                if user_input and pwd_input:
                    break
            if user_input and pwd_input:
                break
            await asyncio.sleep(1)
        if not (user_input and pwd_input):
            raise Notice('登录页表单未加载完成，请稍后重试。')
        await user_input.fill(self.username)
        await pwd_input.fill(self.password)
        # Auto-check "agree to terms" and "保持" if present.
        for frame in page.frames:
            for sel in ('input[type="checkbox"].agree-checkbox', '.agree-checkbox input[type="checkbox"]',
                        'input[type="checkbox"]', '.checkbox input[type="checkbox"]'):
                cb = await frame.query_selector(sel)
                if cb and not await cb.is_checked():
                    try:
                        await cb.click()
                    except Exception:
                        pass
            for txt in ('保持', '记住我', '保持登录', 'keep me signed in', 'remember me'):
                try:
                    await frame.click(f'xpath=//label[contains(.,"{txt}")]//input[@type="checkbox"]', timeout=500)
                except Exception:
                    pass
        submit = None
        frames = page.frames if hasattr(page, 'frames') else [page]
        for frame in frames:
            submit = (await frame.query_selector(
                'button[type="submit"], .btn-submit, input[type="submit"], '
                '.J-Submit, .login-btn, .btn-img, .btn-login, .password-login, .sign-btn')) \
                or await frame.query_selector('xpath=//button[contains(.,"登录") or contains(.,"Log In")]')
            if submit:
                break
        if submit:
            try:
                await submit.click()
            except BrowserError:
                logging.info('Login submit covered by an overlay; waiting for manual step')
        # Auto-slide captcha if it appears after submit.
        await self._auto_slider(page)
        self.deadline = time.monotonic() + 90

    async def _auto_slider(self, page):
        """Detect and auto-slide common slider captchas after login submit."""
        SLIDER_SEL = (
            '.slider-btn', '.slider_handler', '.btn_slide', '.nc_1_btn',
            '.nc_iconfont', '.nc_scale', '.nc_1_n1z', '.nc_1__scale_text',
            'div[class*="slider-btn"]', 'div[class*="slider_handler"]',
            '.JDJRV-slide-btn', '.slide-btn', '.slide_handler',
            '.nc_iconfont', '.btn_slide',
        )
        for _ in range(6):
            await asyncio.sleep(1.5)
            for frame in page.frames:
                for sel in SLIDER_SEL:
                    try:
                        el = await frame.query_selector(sel)
                        if not el:
                            continue
                        box = await el.bounding_box()
                        if not box or box['width'] < 20 or box['height'] < 10:
                            continue
                        logging.info('Slider detected, auto-sliding')
                        cx, cy = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
                        await page.mouse.move(cx, cy)
                        await page.mouse.down()
                        for dx in range(1, 31):
                            await page.mouse.move(cx + dx * 8, cy + (dx % 3 - 1) * 2)
                            await asyncio.sleep(0.03)
                        await page.mouse.up()
                        await asyncio.sleep(1)
                        return
                    except Exception:
                        continue
        return

    def _login_host(self):
        return {'taobao': 'login.taobao.com', 'cainiao': 'login.taobao.com',
                'jd': 'passport.jd.com'}[self.site]

    async def _wait_off_login(self, page):
        for _ in range(90):
            if time.monotonic() > self.deadline:
                raise Notice('登录超时或失败，请检查账号密码后重试。')
            await asyncio.sleep(1)
            host = (urlsplit(page.url).hostname or '').lower()
            if host != self._login_host():
                return
        raise Notice('登录超时或失败，请检查账号密码后重试。')

    async def _jd_binding(self):
        # Only inspect credentials already scoped to the chosen domestic order page.
        rows = await self.context.cookies([portal('jd')])
        try:
            browser_login('jd', rows)
        except SessionImportError:
            return None
        return {c['name']:c['value'] for c in rows if c['name'] in ('thor','pin','pt_pin','pt_key')}

    async def _jd_progress(self, page):
        valid = allowed('jd', page.url, True)
        host = urlsplit(page.url).hostname if valid else ''
        binding = await self._jd_binding()
        if binding and (host == 'order.jd.com' or
                        (binding != self.started_with and host in ('','passport.jd.com','www.jd.com'))):
            # A cross-site SSO tab can be blank or blocked even though JD has
            # finished. Saving still requires a verified domestic order request.
            return {'stage':'authorized','url':'order.jd.com'}
        if valid:
            return None
        self.redirects += 1
        if self.redirects <= 2:
            return {'pending':True, 'redirect':True}
        if not self.returned:
            self.returned = True
            await self.home()
            return {'pending':True, 'redirect':True}
        raise Notice('京东还未完成国内站授权，请确认手机提示，再点返回订单页。')

    async def screen(self, data):
        try:
            async with asyncio.timeout(50 if data.get('home') else 18):
                return await self._screen(data)
        except (BrowserError, TimeoutError):
            # A slow paint or a redirect must not permanently stop the live view.
            # The client can ask for the next frame without replaying a click.
            if not self.context or not self.context.pages:
                raise Notice('浏览器已关闭，请关闭弹窗重新登录。') from None
            return {'pending': True, 'slow': True}

    async def _screen(self, data):
        page = self.page()
        if data.get('home'):
            await self.home()
        if self.site == 'jd':
            progress = await self._jd_progress(page)
            if progress:
                return progress
        if not allowed(self.site, page.url, True):
            raise Notice('登录页跳转到了不支持的地址。可返回订单页或改用其他方式。')
        drag = data.get('drag')
        phase = data.get('phase')
        if drag and phase == 'down':
            pts = [(int(p[0]), int(p[1])) for p in drag
                   if isinstance(p, (list, tuple)) and len(p) >= 2][:2]
            if pts:
                await page.mouse.move(*pts[0])
                await page.mouse.down()
        elif drag and phase == 'move':
            pts = [(int(p[0]), int(p[1])) for p in drag
                   if isinstance(p, (list, tuple)) and len(p) >= 2][:2]
            if pts:
                await page.mouse.move(*pts[0])
        elif phase == 'up':
            await page.mouse.up()
        elif drag:
            # Backward compat: batch drag (down + moves + up)
            pts = [(int(p[0]), int(p[1])) for p in drag
                   if isinstance(p, (list, tuple)) and len(p) >= 2][:40]
            if pts:
                await page.mouse.move(*pts[0])
                await page.mouse.down()
                for x, y in pts[1:]:
                    await page.mouse.move(x, y)
                await page.mouse.up()
        elif 'x' in data:
            x, y = int(data['x']), int(data['y'])
            if not (0 <= x < self.size[0] and 0 <= y < self.size[1]):
                raise Notice('点击位置无效。')
            await page.mouse.click(x, y)
        if data.get('type'):
            await page.keyboard.type(str(data['type']), delay=80)
        if data.get('enter'):
            await page.keyboard.press('Enter')
        if data.get('wheel'):
            await page.mouse.wheel(0, max(-540, min(540, int(data['wheel']))))
        # Real-time drag: skip screenshot during move, only capture on up/release
        if data.get('no_screen'):
            return {'ok': True}
        # Capture the current viewport without waiting for web fonts or page load.
        if self.target != page:
            self.capture = await self.context.new_cdp_session(page)
            self.target = page
        url = page.url
        if not allowed(self.site, url, True):
            if self.site == 'jd':
                return {'pending':True, 'redirect':True}
            raise Notice('请返回订单页后重试。')
        host = urlsplit(url).hostname
        jd = self.site == 'jd' and host == 'passport.jd.com'
        box = await page.evaluate(JD_BOX) if jd else None
        frame = await self.capture.send('Page.captureScreenshot', {
            'format':'jpeg', 'quality':92, 'optimizeForSpeed':True,
        })
        if not allowed(self.site, page.url, True):
            if self.site == 'jd':
                return {'pending':True, 'redirect':True}
            raise Notice('请返回订单页后重试。')
        if page.url != url or not await asyncio.to_thread(frame_ready, base64.b64decode(frame['data'])):
            return {'pending':True, 'url':host}
        if box and box != await page.evaluate(JD_BOX):
            box = None
        if page.url != url:
            return {'pending':True}
        scanned = jd and not box and await page.evaluate(
            "() => /扫描成功|扫码成功|在手机上.*确认登录/.test(document.body?.innerText||'')")
        return {'url':host, 'image':frame['data'], 'box':box, 'scanned':scanned}

    async def check(self):
        if self.verified:
            return {'status': 'CONFIRMED'}
        if not self.qr:
            raise Notice('当前没有扫码任务。')
        if time.monotonic() - self.last_check < 2:
            return {'status': 'NEW'}
        self.last_check = time.monotonic()
        state = await self.qr.async_check()
        if state.status == 'CONFIRMED':
            self.verified = dict(self.qr.credentials)
        return {'status': state.status}

    async def credentials(self, data):
        if self.context:
            # Do not visit or read any profile outside the one created for this transaction.
            if self.action in ('password', 'sms') and self.site in ('taobao', 'cainiao', 'jd', 'pdd'):
                await self._wait_off_login(self.page())
            rows = await self.context.cookies([portal(self.site)])
            return browser_login(self.site, rows)
        if self.verified:
            return self.verified
        if self.challenge:
            self.verified = await FengchaoClient.async_complete_login(self.session, self.challenge,
                                                                    str(data.get('code', '')).strip())
            return self.verified
        raise Notice('请先在手机上完成扫码确认。')

    async def close_browser(self):
        try:
            if self.context:
                await self.context.close()
        finally:
            self.context = None
            self.capture = self.target = None
            if self.pw:
                await self.pw.stop()
                self.pw = None

    async def close(self):
        try:
            if self.qr and hasattr(self.qr, 'close'):
                self.qr.close()
            await self.close_browser()
        finally:
            if self.session:
                await self.session.close()
            if not self.committed and self.directory.exists():
                await asyncio.to_thread(shutil.rmtree, self.directory, True)
