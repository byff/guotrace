"""Standalone GuoTrace. One process, one owner, no HA dependency."""
import asyncio
from collections import defaultdict
from contextlib import suppress
import datetime
import hashlib
import logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time

from aiohttp import web
from playwright.async_api import Error as BrowserError
from engine.const import PROVIDERS
from engine.api import CainiaoError
from carrier import failure, manual, fingerprint, http, read_account, timeline
from workspace import Workspace, Notice
from vault import Vault, tls, replace
from bridge_api import Bridge, bridge_zip
from pickup import display_rows, update_ticket
from updates import Updates, VERSION

ROOT = Path(__file__).parent / 'static'
ALLOWED = {'index.html', 'app.js', 'style.css', 'guotrace-logo.png', 'guotrace-map.js', 'guotrace-atlas.json'}
COOKIE = '__Host-gt_session'
PAUSED = {'expired', 'verify', 'limit'}
INTERVAL = max(15, min(1440, int(os.getenv('INTERVAL', '30'))))
NOW = lambda: int(time.time())


def visible(account):
    result = {k: account.get(k) for k in ('id', 'name', 'site', 'last', 'state', 'message',
                                       'method', 'changed', 'enabled', 'notes', 'hidden', 'attempt', 'follow_all', 'watch')}
    result['rows'] = list(display_rows(account))
    return result


class Manager:
    def __init__(self, path):
        self.store = Vault(path)
        self.bridge = Bridge(self.store.path)
        self.updates = Updates(self.store.path)
        self.flow = None
        self.sessions = {}
        self.attempts = defaultdict(list)
        self.locks = defaultdict(asyncio.Lock)
        self.workspace_lock = asyncio.Lock()
        self.sync_gate = asyncio.Semaphore(1)
        self.deadlines = {}
        self.jobs = {}
        self.refresh_config = self._load_refresh()
        for aid in self.store.accounts:
            self.deadlines[aid] = self.next_deadline(aid)


    def _load_refresh(self):
        path = self.store.path / 'refresh.json'
        default = {'mode': 'interval', 'interval': INTERVAL, 'schedule': []}
        if path.exists():
            try:
                raw = json.loads(self.store.cipher.decrypt(path.read_bytes()))
                if isinstance(raw, dict):
                    return {**default, **raw}
            except Exception:
                pass
        return default

    def _save_refresh(self):
        path = self.store.path / 'refresh.json'
        replace(path, self.store.cipher.encrypt(json.dumps(self.refresh_config, ensure_ascii=False).encode()))

    def next_deadline(self, aid):
        cfg = self.refresh_config
        now = NOW()
        candidates = []
        interval = cfg.get('interval', 30)
        mode = cfg.get('mode', 'interval')
        if interval and mode in ('interval', 'both'):
            candidates.append(now + interval * 60)
        if cfg.get('schedule') and mode in ('schedule', 'both'):
            t = datetime.datetime.now()
            today = int(t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            for s in cfg['schedule']:
                parts = s.split(':')
                h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                target = today + h * 3600 + m * 60
                if target <= now:
                    target += 86400
                candidates.append(target)
        if not candidates:
            return now + 60
        return min(candidates)


    @property
    def accounts(self):
        return self.store.accounts

    def limit(self, key, maximum, seconds):
        recent = [t for t in self.attempts[key] if time.monotonic()-t < seconds]
        if len(recent) >= maximum:
            raise Notice('操作太频繁，请稍后再试。')
        self.attempts[key] = recent + [time.monotonic()]

    async def clean_profile(self, key):
        if key and re.fullmatch('[a-f0-9]{64}', key):
            path = self.store.path / ('guotrace-jd-' + key)
            if path.is_dir() and not path.is_symlink():
                await asyncio.to_thread(shutil.rmtree, path, True)

    async def end(self):
        flow, self.flow = self.flow, None
        if flow:
            await flow.close()

    async def auth(self, action, data, user):
        async with self.workspace_lock:
            if self.flow and (self.flow.deadline <= time.monotonic() or self.flow.owner not in self.sessions):
                await self.end()
            if action in ('begin', 'import'):
                self.limit(('auth', user), 12, 300)
                if self.flow and self.flow.owner != user:
                    raise Notice('另一个管理窗口正在登录，完成或超时后再试。')
                await self.end()
                site, name, aid = data.get('site'), str(data.get('name','')).strip()[:36], data.get('id','')
                if site not in PROVIDERS or not name:
                    raise Notice('请选择平台并填写账号名称。')
                if aid and (aid not in self.accounts or self.accounts[aid]['site'] != site):
                    raise Notice('原账号不存在或平台不匹配。')
                if not aid and len(self.accounts) >= 30:
                    raise Notice('当前已达到 30 个账号上限。')
                if action == 'import':
                    creds = manual(site, str(data.get('text', '')))
                    return await self.bind(site, name, aid, creds, 'cookie')
                method = data.get('method')
                if method == 'web' and self.jobs:
                    raise Notice('正在同步账号，请稍后打开网页登录窗口。')
                if method == 'sms':
                    self.limit('sms', 1, 90)
                    self.limit('smsday', 5, 86400)
                flow = self.flow = Workspace(self.store.path, user, site, method, name, aid)
                try:
                    if aid and method == 'web' and not data.get('clean'):
                        async with self.locks[aid]:
                            result = await flow.open(http(), '', self.accounts[aid].get('profile'))
                    else:
                        result = await flow.open(http(), str(data.get('phone','')).strip())
                    return {**result, 'token': flow.token}
                except BaseException:
                    await self.end()
                    raise
            flow = self.flow
            if not flow or user != flow.owner or flow.token != data.get('token'):
                raise Notice('登录工作区已结束，请重新打开。')
            if action == 'close':
                await self.end()
                return {}
            if action == 'frame':
                return await flow.screen(data)
            if action == 'check':
                return await flow.check()
            if action == 'save':
                self.limit(('bind', flow.token), 5, 300)
                creds = await flow.credentials(data)
                profile = flow.profile if flow.context else ''
                if profile:
                    await flow.close_browser()
                try:
                    return await self.bind(flow.site, flow.name, flow.replace_id, creds, flow.action, profile)
                finally:
                    await self.end()
            raise Notice('不支持此操作。')

    async def bind(self, site, name, old_id, creds, method, profile=''):
        uid = fingerprint(site, creds)
        if any(k != old_id and a['uid'] == uid for k,a in self.accounts.items()):
            raise Notice('这个账号已经添加，请在原账号上选择重新登录。')
        aid = old_id or secrets.token_hex(12)
        async with self.locks[aid]:
            old = self.accounts.get(aid, {})
            if old_id and old.get('uid') != uid:
                raise Notice('与原账号身份不一致，已保留原账号。请核对后再试。')
            candidate = {**old, 'id': aid, 'name': name, 'uid': uid, 'site': site,
                         'creds': creds, 'profile':profile, 'method':method, 'attempt':NOW(),
                         'changed':0, 'enabled':old.get('enabled',True)}
            async with self.sync_gate:
                async with asyncio.timeout(130):
                    fresh = await read_account(candidate)
            if fresh['uid'] != uid:
                raise Notice('平台账号核对失败，原数据未改动。')
            self.store.put(aid, fresh)
            if profile:
                self.flow.committed = True
            self.deadlines[aid] = self.next_deadline(aid)
            await self.clean_profile(old.get('profile'))
            return {'id': aid, 'count': len(fresh['rows']), 'message':fresh.get('message','')}

    async def sync(self, aid):
        async with self.locks[aid], self.sync_gate:
            old = self.accounts.get(aid)
            if not old:
                return
            try:
                async with asyncio.timeout(130):
                    fresh = await read_account(old)
            except Exception as exc:
                state, message = failure(exc)
                fresh = {**old, 'state':state, 'message':message}
                logging.warning('Sync %s / %s / %s',old['site'],state,type(exc).__name__)
            self.deadlines[aid] = self.next_deadline(aid)
            self.store.put(aid, {**fresh, 'attempt':NOW()})

    def schedule(self, aid, force=False):
        a = self.accounts[aid]
        if aid in self.jobs or (self.flow and (self.flow.action == 'web' or aid == self.flow.replace_id)):
            return False
        if force:
            if NOW() - a.get('attempt',0) < 60:
                return False
        elif (not a['enabled'] or a['state'] in PAUSED or
              self.deadlines.get(aid, self.next_deadline(aid))>NOW()):
            return False
        job = self.jobs[aid] = asyncio.create_task(self.sync(aid))
        def complete(task):
            self.jobs.pop(aid, None)
            if not task.cancelled() and task.exception():
                logging.error('Storage error %s', type(task.exception()).__name__)
        job.add_done_callback(complete)
        return True

    async def request(self, action, data, user):
        if action == 'check_version':
            return await self.updates.check()
        if action == 'auto_version':
            if not isinstance(data.get('enabled'), bool):
                raise Notice('请确认是否开启每日检查。')
            return await self.updates.check(enabled=data['enabled'])
        if action == 'ha_status':
            return self.bridge.info()
        if action == 'ha_create':
            self.limit(('ha', user), 6, 90)
            return self.bridge.issue(data.get('details'))
        if action == 'ha_revoke':
            return self.bridge.revoke()
        if action == 'list':
            return {'accounts':[visible(a) for a in self.accounts.values()], 'busy':list(self.jobs),
                    'interval':self.refresh_config.get('interval', INTERVAL),
                    'refresh':self.refresh_config,
                    'updates':self.updates.info()}
        if action == 'get_refresh':
            return self.refresh_config
        if action == 'set_refresh':
            cfg = data
            if not isinstance(cfg, dict):
                raise Notice('无效的刷新设置。')
            mode = cfg.get('mode', 'interval')
            if mode not in ('interval', 'schedule', 'both'):
                raise Notice('无效的刷新模式。')
            interval = int(cfg.get('interval', 30))
            if interval < 5 or interval > 1440:
                raise Notice('间隔时间需在 5-1440 分钟之间。')
            schedule = cfg.get('schedule', [])
            if not isinstance(schedule, list):
                raise Notice('定时列表无效。')
            cleaned = []
            for s in schedule:
                s = str(s).strip()
                if not re.match(r'^\d{1,2}(:\d{2})?$', s):
                    raise Notice('时间格式无效，请使用 HH:MM 或 HH。')
                parts = s.split(':')
                h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                if h > 23 or m > 59:
                    raise Notice('时间格式无效。')
                cleaned.append(f'{h:02d}:{m:02d}')
            self.refresh_config = {'mode': mode, 'interval': interval, 'schedule': sorted(set(cleaned))}
            self._save_refresh()
            for aid in self.accounts:
                self.deadlines[aid] = self.next_deadline(aid)
            return {'ok': True, 'config': self.refresh_config}
        if action == 'logout':
            self.sessions.pop(user, None)
            async with self.workspace_lock:
                if self.flow and self.flow.owner == user:
                    await self.end()
            return {}
        if action in ('begin','import','close','check','frame','save'):
            return await self.auth(action, data, user)
        aid = data.get('id')
        if action == 'sync':
            keys = [aid] if aid in self.accounts else [] if aid else list(self.accounts)
            count = sum(self.schedule(k, True) for k in keys if aid or (
                self.accounts[k]['enabled'] and self.accounts[k]['state'] not in PAUSED))
            if not count:
                raise Notice('暂无可刷新的账号。请检查登录状态，或在上次同步一分钟后重试。')
            return {'started':count}
        if aid not in self.accounts:
            raise Notice('找不到这个账号。')
        async with self.locks[aid]:
            account = self.accounts.get(aid)
            if account is None:
                raise Notice('账号已移除。')
            if action == 'remove':
                if self.flow and self.flow.replace_id == aid:
                    raise Notice('请先结束该账号的登录工作区。')
                self.store.put(aid, None)
                await self.clean_profile(account.get('profile'))
                return {}
            if action == 'edit':
                name = str(data.get('name', '')).strip()[:36] or account['name']
                enabled = data.get('enabled',account['enabled']) is True
                follow = data.get('follow_all',account.get('follow_all',False)) is True
                self.store.put(aid, {**account, 'name':name, 'enabled':enabled, 'follow_all':follow})
                return {}
            pid = data.get('parcel')
            row = next((r for r in account['rows'] if r['parcel_id']==pid), None)
            if row is None:
                raise Notice('该包裹已更新，请刷新列表。')
            if action == 'ticket':
                updated = update_ticket(account, row, data)
                self.store.put(aid, updated)
                return {}
            if action == 'timeline':
                if account['state'] in PAUSED:
                    raise Notice('请先恢复账号登录。')
                self.limit(('track',aid,pid),1,60)
                async with asyncio.timeout(35):
                    events = await timeline(account, row)
                if not events:
                    raise Notice('平台没有提供更多轨迹。')
                updated = [{**r, 'timeline':events} if r['parcel_id']==pid else r for r in account['rows']]
                self.store.put(aid, {**account,'rows':updated})
                return {'events':events}
            if action == 'watch':
                watch = dict(account.get('watch', {}))
                value = data.get('value')
                if value is None:
                    watch.pop(pid, None)
                elif isinstance(value, bool):
                    watch[pid] = value
                else:
                    raise Notice('无效的关注设置。')
                self.store.put(aid, {**account, 'watch':watch})
                return {}
            if action == 'note':
                notes = dict(account.get('notes', {}))
                text = str(data.get('text', '')).strip()[:100]
                if text: notes[pid] = text
                else: notes.pop(pid,None)
                self.store.put(aid, {**account, 'notes':notes})
                return {}
            if action == 'hide':
                hidden = set(account.get('hidden', []))
                if data.get('hidden') is True: hidden.add(pid)
                else: hidden.discard(pid)
                self.store.put(aid, {**account,'hidden':sorted(hidden)})
                return {}
            raise Notice('无效请求。')

    async def loop(self):
        while True:
            await asyncio.sleep(12)
            for token, expiry in list(self.sessions.items()):
                if time.monotonic() >= expiry:
                    self.sessions.pop(token, None)
            if self.flow and not self.workspace_lock.locked() and (
                self.flow.deadline <= time.monotonic() or self.flow.owner not in self.sessions):
                async with self.workspace_lock:
                    with suppress(BrowserError, OSError):
                        await self.end()
            for aid in list(self.accounts):
                if aid not in self.deadlines:
                    self.deadlines[aid] = NOW() - 1
                a = self.accounts[aid]
                dl = self.deadlines.get(aid)
                if dl is not None and dl <= NOW():
                    logging.info('Auto-sync triggered for %s (deadline passed)', aid[:8])
                self.schedule(aid)

    async def lifecycle(self, app):
        logging.info('Startup: %d accounts, deadlines=%s', len(self.accounts), {k: v for k, v in self.deadlines.items()})
        live = {a.get('profile') for a in self.accounts.values()}
        for path in self.store.path.glob('guotrace-jd-*'):
            key = path.name.removeprefix('guotrace-jd-')
            if key not in live:
                await self.clean_profile(key)
        task = asyncio.create_task(self.loop())
        check = asyncio.create_task(self.updates.loop())
        yield
        check.cancel()
        with suppress(asyncio.CancelledError):
            await check
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await self.end()
        if self.jobs:
            await asyncio.gather(*self.jobs.values(), return_exceptions=True)


def build(manager, digest, host, port, extra_origins=''):
    origins = {'https://' + x + ':' + str(port) for x in {host,'127.0.0.1','localhost'}}
    for d in extra_origins.split(','):
        d = d.strip()
        if d:
            origins.add('https://' + d + ':' + str(port))
            origins.add('https://' + d)
    state = {'digest': digest}

    @web.middleware
    async def protect(request, handler):
        try:
            result = await handler(request)
        except web.HTTPException as e:
            result = web.json_response({'error':'请求被拒绝。'},status=e.status)
        except (ValueError, TypeError, KeyError):
            result = web.json_response({'error':'资料不完整，请核对登录方式和输入。'},status=400)
        except BrowserError:
            result = web.json_response({'error':'无法打开官方网页，请检查网络或改用其他登录方式。'},status=422)
        except (Notice, CainiaoError, TimeoutError, OSError) as exc:
            result = web.json_response({'error':failure(exc)[1]},status=422)
        except Exception as exc:
            logging.error('API failed: %s',type(exc).__name__)
            result = web.json_response({'error':'操作未完成，原有数据已保留。'},status=500)
        result.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
            'Referrer-Policy':'no-referrer','X-Frame-Options':'DENY',
            'Content-Security-Policy':"default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'"})
        return result

    async def static(request):
        name = request.match_info.get('file','index.html')
        if name not in ALLOWED:
            raise web.HTTPNotFound()
        return web.FileResponse(ROOT/name)

    async def api(request):
        origin = request.headers.get('Origin','')
        if (origin not in origins or
                request.content_type!='application/json' or request.headers.get('X-GuoTrace')!='1'):
            raise web.HTTPForbidden()
        data = await request.json()
        if not isinstance(data,dict):
            raise web.HTTPBadRequest()
        action = request.match_info['action']
        if action == 'unlock':
            manager.limit(('login',request.remote), 10, 90)
            if not hmac.compare_digest(hashlib.sha256(str(data.get('key','')).encode()).hexdigest(),state['digest']):
                raise Notice('访问码不正确。')
            token = secrets.token_urlsafe(32)
            manager.sessions[token] = time.monotonic()+3600
            result = web.json_response({'ok':True})
            result.set_cookie(COOKIE, token, httponly=True, secure=True, samesite='Strict',path='/')
            return result
        user = request.cookies.get(COOKIE,'')
        if manager.sessions.get(user,0) <= time.monotonic():
            raise web.HTTPUnauthorized()
        if action == 'change_key':
            return await change_key(data, user)
        if action not in ('list', 'frame', 'check'):
            manager.sessions[user] = time.monotonic()+3600
        result = web.json_response(await manager.request(action, data, user))
        if action=='logout':
            result.set_cookie(COOKIE, '', max_age=0, httponly=True, secure=True, samesite='Strict',path='/')
        return result

    async def change_key(data, user):
        old_key = str(data.get('old_key', ''))
        new_key = str(data.get('new_key', ''))
        if not hmac.compare_digest(hashlib.sha256(old_key.encode()).hexdigest(), state['digest']):
            raise Notice('旧访问码不正确。')
        if len(new_key) < 8:
            raise Notice('新访问码至少需要 8 位。')
        if not (re.search(r'[A-Z]', new_key) and re.search(r'[a-z]', new_key)
                and re.search(r'[0-9]', new_key) and re.search(r'[^A-Za-z0-9]', new_key)):
            raise Notice('新访问码需同时包含大写字母、小写字母、数字和特殊字符。')
        if 'guotrace' in new_key.lower() or 'admin' in new_key.lower():
            raise Notice('新访问码不能包含 guotrace 或 admin。')
        new_digest = hashlib.sha256(new_key.encode()).hexdigest()
        if new_digest == state['digest']:
            raise Notice('新访问码不能与当前访问码相同。')
        history_path = manager.store.path / 'access_history.json'
        history = []
        if history_path.exists():
            try:
                raw = json.loads(manager.store.cipher.decrypt(history_path.read_bytes()))
                if isinstance(raw, list):
                    history = raw
            except Exception:
                history = []
        if any(isinstance(h, dict) and h.get('hash') == new_digest for h in history):
            raise Notice('新访问码不能与最近使用过的访问码相同。')
        history.append({'hash': state['digest'], 'time': NOW()})
        history = history[-5:]
        replace(history_path, manager.store.cipher.encrypt(json.dumps(history, ensure_ascii=False).encode()))
        replace(manager.store.path / 'access.json',
                manager.store.cipher.encrypt(json.dumps({'digest': new_digest}, ensure_ascii=False).encode()))
        state['digest'] = new_digest
        return web.json_response({'ok': True})

    async def health(request):
        return web.json_response({'status':'ok','version':VERSION})

    async def ha_read(request):
        if not manager.bridge.valid(request.headers.get('Authorization','')):
            raise web.HTTPUnauthorized()
        return web.json_response(manager.bridge.snapshot(manager.accounts))

    async def ha_download(request):
        if manager.sessions.get(request.cookies.get(COOKIE,''),0) <= time.monotonic():
            raise web.HTTPUnauthorized()
        return web.Response(body=await asyncio.to_thread(bridge_zip), content_type='application/zip',
                            headers={'Content-Disposition':f'attachment; filename="GuoTrace-Bridge-{VERSION}.zip"'})

    app = web.Application(client_max_size=120000,middlewares=[protect])
    app.cleanup_ctx.append(manager.lifecycle)
    app.router.add_get('/health',health)
    app.router.add_get('/api/v1/parcels',ha_read)
    app.router.add_get('/ha-bridge.zip',ha_download)
    app.router.add_get('/',static)
    app.router.add_get('/guotrace/{file}',static)
    app.router.add_post('/api/{action}',api)
    return app


if __name__=='__main__':
    os.umask(0o077)
    Path.home().mkdir(exist_ok=True, parents=True)
    host, port, digest = os.getenv('BIND_IP','127.0.0.1'), os.getenv('PORT','18445'), os.getenv('ADMIN_SHA256','')
    if not re.fullmatch('[a-f0-9]{64}',digest):
        raise SystemExit('Missing admin key. Run setup_local.py before starting.')
    manager = Manager(os.getenv('GT_DATA','/data'))
    for logger in ('engine','aiohttp.access'):
        logging.getLogger(logger).setLevel(logging.CRITICAL)
    web.run_app(build(manager,digest,host,port,os.getenv('ALLOWED_ORIGINS','')),host='0.0.0.0',port=8443,
                access_log=None,ssl_context=tls(manager.store.path,host),shutdown_timeout=20)
