#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞牛论坛自动签到 —— 呆呆面板 / 青龙面板通用脚本（零第三方依赖）

来源: https://github.com/lyuroc/fnnas-sign  (fnOS 应用「飞牛论坛打卡」)
本脚本把该应用 1.0.1 修复版的签到内核抽成面板可直接调度的单文件脚本。

【为什么要用 1.0.1 的内核】原版 1.0 自动打卡从不成功，两个根因已在此规避:
  1) 调度器执行签到时读 cfg['sign_value']，而配置里根本没有这个键 →
     KeyError 被 except 吞掉，自动签到每次静默失败（手动路径用的是 .get 所以正常）。
     本脚本不存在该配置项，sign 一律从签到页实时提取，formhash 走 input 兜底。
  2) 原版只在「目标时间 ±10 分钟」内触发，NAS 重启错过窗口当天就彻底放弃。
     本脚本不做任何时间窗口判断：面板 cron 一触发就签，天然具备补签能力。
  另外保留 1.0.1 的重试策略: 单次运行最多 3 次、间隔 5 秒、每次新建会话。

new Env('飞牛论坛打卡')
cron: 30 10 * * *

环境变量（面板「环境变量」页面添加，二选一）:
  FNNAS_COOKIE    推荐。浏览器登录 club.fnnas.com 后 F12 复制的整串 Cookie，
                  需包含 *_saltkey 与 *_auth。多账号用换行分隔。
  FNNAS_SALTKEY + FNNAS_AUTH
                  兼容原 fnOS 应用的两个字段（应用设置里的 saltkey / auth）。
                  多账号同样按换行分隔，两个变量行数需一致。
  FNNAS_COOKIE_PREFIX  可选，配合上面两个变量使用，默认 pvRK_2132。

退出码: 0=全部成功(含今日已打卡)  1=有账号失败  2=未配置凭据
通知: 优先使用面板内置 notify.py 的 send()，不可用时仅打印日志。
"""

import os
import re
import ssl
import sys
import time
import http.cookiejar
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

BASE_URL = 'https://club.fnnas.com'
SIGN_PAGE = BASE_URL + '/plugin.php?id=zqlj_sign'
TIMEOUT = 20
RETRY_TIMES = 3      # 1.0.1: 单次运行内的重试次数
RETRY_DELAY = 5      # 1.0.1: 重试间隔(秒)
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')


def now_str():
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d %H:%M:%S')


def log(msg):
    print(f'[{now_str()}] {msg}', flush=True)


# ---------------- 迷你 HTML 解析（沿用原应用 soup_mini，零依赖） ----------------
class _Node:
    __slots__ = ('tag', 'attrs', 'children', 'data')

    def __init__(self, tag=None, attrs=None, data=''):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.data = data

    def get_text(self):
        parts = []
        self._collect(parts)
        return ''.join(parts)

    def _collect(self, parts):
        if self.data:
            parts.append(self.data)
        for c in self.children:
            c._collect(parts)

    def get(self, key, default=''):
        v = self.attrs.get(key)
        return default if v is None else v

    def find(self, name, attrs=None):
        r = self.find_all(name, attrs)
        return r[0] if r else None

    def find_all(self, name, attrs=None):
        attrs = attrs or {}
        out, stack = [], list(self.children)
        while stack:
            n = stack.pop(0)
            if n.tag == name and all(
                n.attrs.get(k) is not None and (v is None or n.attrs.get(k) == v)
                for k, v in attrs.items()
            ):
                out.append(n)
            stack.extend(n.children)
        return out


class _Builder(HTMLParser):
    VOID = ('br', 'hr', 'input', 'img', 'meta', 'link', 'area',
            'base', 'col', 'embed', 'source', 'track', 'wbr')

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('__root__')
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self._stack[-1].children.append(node)
        if tag not in self.VOID:
            self._stack.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i].tag == tag:
                self._stack = self._stack[:i]
                break

    def handle_data(self, data):
        t = data.strip()
        if t:
            self._stack[-1].children.append(_Node(data=t))


def soup(html_text):
    b = _Builder()
    try:
        b.feed(html_text or '')
        b.close()
    except Exception:
        pass
    return b.root

# ---------------- HTTP 会话（标准库 urllib，零依赖） ----------------
class Session:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self._ctx = ssl.create_default_context()

    def _open(self, method, url, data=None, headers=None):
        hdrs = {'User-Agent': UA,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'}
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode('utf-8')
            hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        opener = urllib.request.build_opener(
            urllib.request.HTTPRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.HTTPSHandler(context=self._ctx),
        )
        try:
            r = opener.open(req, timeout=TIMEOUT)
            return r.status, r.read().decode('utf-8', errors='replace')
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode('utf-8', errors='replace')
        except urllib.error.URLError as e:
            raise RuntimeError(f'网络错误: {e.reason}')

    def get(self, url, cookie=''):
        return self._open('GET', url, headers={'Cookie': cookie} if cookie else None)

    def post(self, url, data, cookie=''):
        h = {'X-Requested-With': 'XMLHttpRequest', 'Referer': SIGN_PAGE}
        if cookie:
            h['Cookie'] = cookie
        return self._open('POST', url, data=data, headers=h)


# ---------------- Cookie 处理 ----------------
def cookie_from_env():
    """返回 [(账号序号, cookie字符串)]，支持多账号换行。"""
    raw = os.environ.get('FNNAS_COOKIE', '').strip()
    if raw:
        return [ln.strip() for ln in raw.splitlines() if ln.strip()]

    sk = os.environ.get('FNNAS_SALTKEY', '').strip()
    ak = os.environ.get('FNNAS_AUTH', '').strip()
    if sk and ak:
        prefix = os.environ.get('FNNAS_COOKIE_PREFIX', 'pvRK_2132').strip()
        sks = [x.strip() for x in sk.splitlines() if x.strip()]
        aks = [x.strip() for x in ak.splitlines() if x.strip()]
        if len(sks) != len(aks):
            raise ValueError('FNNAS_SALTKEY 与 FNNAS_AUTH 的账号行数不一致')
        return [f'{prefix}_saltkey={s}; {prefix}_auth={a}' for s, a in zip(sks, aks)]
    return []


def check_cookie(cookie):
    """整串 Cookie 必须含 *_saltkey 与 *_auth，否则论坛会当游客。"""
    names = [p.split('=', 1)[0].strip() for p in cookie.split(';') if '=' in p]
    has_sk = any(n.endswith('_saltkey') for n in names)
    has_ak = any(n.endswith('_auth') for n in names)
    return has_sk and has_ak


def mask(cookie):
    """日志只展示账号标识，不泄露凭据。"""
    for p in cookie.split(';'):
        if '_saltkey=' in p:
            v = p.split('=', 1)[1].strip()
            return f'saltkey={v[:3]}***'
    return 'cookie=***'

# ---------------- 签到内核（对齐 1.0.1 修复版 signer.py） ----------------
def _extract_sign_params(html_text):
    """从签到页提取 sign 与 formhash。sign 每次从页面实时取，不依赖任何配置项。"""
    doc = soup(html_text)
    formhash, sign = '', ''
    for a in doc.find_all('a'):
        href = a.get('href', '')
        if 'sign=' not in href:
            continue
        qs = href.split('?', 1)[1] if '?' in href else ''
        params = {}
        for p in qs.split('&'):
            if '=' in p:
                k, v = p.split('=', 1)
                params[k] = v
        formhash = params.get('formhash', formhash)
        sign = params.get('sign', sign)
        break
    if not sign:
        m = re.search(r'[?&]sign=([0-9a-zA-Z]+)', html_text)
        if m:
            sign = m.group(1)
    if not formhash:
        inp = doc.find('input', {'name': 'formhash'})
        if inp:
            formhash = inp.get('value', '')
    if not formhash:
        m = re.search(r'name="formhash"[^>]+value="([^"]+)"', html_text)
        if m:
            formhash = m.group(1)
    return sign, formhash


def sign_once(cookie):
    """执行一次签到。每次调用都用全新会话（1.0.1: 避免复用脏 Cookie）。"""
    s = Session()
    status, page = s.get(SIGN_PAGE, cookie)
    if status != 200:
        return {'success': False, 'error': f'签到页 HTTP {status}'}
    if '请先登录' in page or '您需要先登录' in page or '请登录之后继续' in page:
        return {'success': False,
                'error': 'Cookie 已过期或无效，请在面板「环境变量」更新 FNNAS_COOKIE'}

    sign, formhash = _extract_sign_params(page)
    if not sign:
        return {'success': False, 'error': '未能从签到页提取 sign，论坛页面可能已改版'}
    if not formhash:
        return {'success': False, 'error': '未能提取 formhash，Cookie 可能已失效'}

    _, text = s.post(BASE_URL + '/plugin.php',
                     {'id': 'zqlj_sign', 'sign': sign,
                      'formhash': formhash, 'inajax': '1'},
                     cookie)
    m = re.search(r'<!\[CDATA\[(.*?)\]\]>', text, re.DOTALL)
    if m:
        text = m.group(1)

    if '打卡成功' in text or '签到成功' in text:
        return {'success': True, 'message': '打卡成功 🎉'}
    if '已经打过卡' in text or '已签到' in text or '请勿重复操作' in text:
        return {'success': True, 'message': '今天已经打过卡了 ✅'}
    if '请先登录' in text or '请登录' in text or '登录之后继续' in text:
        return {'success': False,
                'error': 'Cookie 已过期或无效，请在面板「环境变量」更新 FNNAS_COOKIE'}
    m = re.search(r"errorhandle_\('([^']*)'", text)
    if m:
        return {'success': False, 'error': '打卡失败，论坛返回: ' + m.group(1)[:120]}
    plain = re.sub(r'<script.*?</script>', ' ', text, flags=re.S | re.I)
    plain = re.sub(r'<[^>]+>', ' ', plain)
    plain = re.sub(r'\s+', ' ', plain).strip()
    return {'success': False, 'error': f'打卡失败，论坛返回: {plain[:120] or "空响应"}'}


def sign_info(cookie):
    """抓取打卡详情（累计/连续/等级/奖励）。失败不影响签到结果。"""
    labels = [('recent_checkin', '最近打卡'), ('monthly_days', '本月打卡'),
              ('continuous_days', '连续打卡'), ('total_days', '累计打卡'),
              ('total_reward', '累计奖励'), ('recent_reward', '最近奖励'),
              ('level', '当前打卡等级')]
    info = {}
    try:
        _, page = Session().get(SIGN_PAGE, cookie)
        doc = soup(page)
        items = [li.get_text().strip() for li in doc.find_all('li')]
        for key, label in labels:
            for txt in items:
                if label in txt:
                    for sep in ('：', ':'):
                        if sep in txt:
                            info[key] = txt.split(sep, 1)[1].strip()
                            break
                if key in info:
                    break
    except Exception as e:
        log(f'  获取打卡详情失败(不影响签到): {e}')
    return info

# ---------------- 面板通知 ----------------
def panel_notify(title, content):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from notify import send as _send
    except Exception:
        log('  (面板 notify.py 不可用，跳过推送)')
        return
    try:
        _send(title, content)
        log('  通知已提交面板推送')
    except Exception as e:
        log(f'  通知发送失败: {e}')


def build_report(results):
    lines = []
    for r in results:
        lines.append(f'账号{r["idx"]}({r["who"]}): {r["message"]}')
        info = r.get('info') or {}
        if info:
            lines.append(f'  累计打卡: {info.get("total_days", "?")}'
                         f' | 连续: {info.get("continuous_days", "?")}'
                         f' | 本月: {info.get("monthly_days", "?")}')
            lines.append(f'  本次奖励: {info.get("recent_reward", "?")}'
                         f' | 累计奖励: {info.get("total_reward", "?")}'
                         f' | 等级: {info.get("level", "?")}')
            lines.append(f'  最近打卡: {info.get("recent_checkin", "?")}')
    return '\n'.join(lines)


# ---------------- 单账号流程（含 1.0.1 重试策略） ----------------
def run_account(idx, cookie):
    who = mask(cookie)
    if not check_cookie(cookie):
        msg = 'Cookie 缺少 *_saltkey 或 *_auth，请复制完整登录 Cookie'
        log(f'账号{idx} ❌ {msg}')
        return {'idx': idx, 'who': who, 'ok': False, 'message': msg, 'info': {}}

    last_err = '未知错误'
    for attempt in range(1, RETRY_TIMES + 1):
        try:
            r = sign_once(cookie)
        except Exception as e:
            r = {'success': False, 'error': f'签到异常: {e}'}
        if r.get('success'):
            info = sign_info(cookie)
            log(f'账号{idx} ✅ {r["message"]}')
            if info:
                log(f'  累计 {info.get("total_days", "?")}'
                    f' / 连续 {info.get("continuous_days", "?")}'
                    f' / 等级 {info.get("level", "?")}')
            return {'idx': idx, 'who': who, 'ok': True,
                    'message': r['message'], 'info': info}
        last_err = r.get('error', '未知错误')
        log(f'账号{idx} 第 {attempt}/{RETRY_TIMES} 次失败: {last_err}')
        if attempt < RETRY_TIMES:
            time.sleep(RETRY_DELAY)

    log(f'账号{idx} ❌ 最终失败: {last_err}')
    return {'idx': idx, 'who': who, 'ok': False, 'message': last_err, 'info': {}}


def main():
    log('===== 飞牛论坛打卡（呆呆面板版 / 内核 1.0.1）=====')
    try:
        cookies = cookie_from_env()
    except ValueError as e:
        log(f'[错误] {e}')
        return 2
    if not cookies:
        log('[错误] 未配置 Cookie。请在面板「环境变量」添加 FNNAS_COOKIE，'
            '或 FNNAS_SALTKEY + FNNAS_AUTH')
        return 2

    log(f'共 {len(cookies)} 个账号，无条件执行签到（不做时间窗口判断）')
    results = [run_account(i + 1, c) for i, c in enumerate(cookies)]
    ok = all(r['ok'] for r in results)

    report = build_report(results)
    log('----- 汇总 -----\n' + report)
    title = '飞牛论坛打卡' + ('' if ok else ' 失败 ❌')
    panel_notify(title, report)
    log('===== 结束: ' + ('全部成功' if ok else '存在失败账号') + ' =====')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
