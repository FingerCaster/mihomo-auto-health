#!/usr/bin/env python3
"""Local Mihomo health quarantine with persistent Clash Party override and recovery."""
import argparse
import concurrent.futures
import contextlib
import copy
import datetime as dt
import glob
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import struct
import sys
import tempfile
import time
import urllib.parse

IS_WINDOWS = os.name == 'nt'
if IS_WINDOWS:
    import msvcrt
else:
    import fcntl

APP = (Path(os.environ.get('APPDATA', str(Path.home() / 'AppData/Roaming'))) / 'mihomo-party'
       if IS_WINDOWS else Path.home() / 'Library/Application Support/mihomo-party')
HOME_DIR = APP / 'adaptive-auto-selection'
OVERRIDE_ID = 'adaptive-auto-selection'
POOL_PROVIDER = 'auto_health_pool'
POOL_FILENAME = 'auto-health-pool.yaml'
EMPTY_PLACEHOLDER = '__AUTO_HEALTH_EMPTY_REJECT__'
MAX_LOG_BYTES = 5 * 1024 * 1024
MARKER = '|(?<auto_health_quarantine>'
DEFAULTS = {
    'profile_id': None,
    'test_url': 'https://www.gstatic.com/generate_204',
    'timeout_ms': 3000, 'interval_seconds': 60, 'tolerance_ms': 80,
    'max_failed_times': 2, 'window_size': 10, 'min_samples': 8,
    'failed_samples': 3, 'consecutive_failures': 3,
    'min_sample_interval_seconds': 15,
    'recovery_interval_seconds': 120, 'recovery_successes': 3,
    'probe_workers': 6,
}


def runtime_settings():
    path = HOME_DIR / 'runtime.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def node_binary():
    configured = runtime_settings().get('node_path')
    candidates = [configured, shutil.which('node'), '/opt/homebrew/bin/node', '/usr/local/bin/node']
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise RuntimeError('Node.js not found; install Node.js or reinstall Auto Health')


def resources_dir():
    configured = runtime_settings().get('resources_dir')
    if configured:
        return Path(configured)
    if IS_WINDOWS:
        raise RuntimeError('Windows runtime.json is missing; run install_windows.ps1 first')
    return Path('/Applications/Clash Party.app/Contents/Resources')


def core_binary():
    configured = runtime_settings().get('core_path')
    return str(configured or resources_dir() / 'sidecar/mihomo-smart')


def child_options(*, detached=False):
    if not IS_WINDOWS:
        return {}
    # CREATE_NO_WINDOW still starts conhost. Windows PowerShell needs it for stdout.
    flags = subprocess.DETACHED_PROCESS if detached else subprocess.CREATE_NO_WINDOW
    return {'creationflags': flags}


@contextlib.contextmanager
def process_lock():
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    with (HOME_DIR / 'run.lock').open('a+b') as lock:
        if IS_WINDOWS and lock.tell() == 0:
            lock.write(b'0')
            lock.flush()
        lock.seek(0)
        acquired = False
        try:
            if IS_WINDOWS:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as error:
            if error.errno not in (11, 13, 35, 36):
                raise
        try:
            yield acquired
        finally:
            if acquired:
                lock.seek(0)
                if IS_WINDOWS:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_UN)


def stamp(value):
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError):
        return 0


def open_log(path, max_bytes=MAX_LOG_BYTES):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if max_bytes and path.exists() and path.stat().st_size >= max_bytes:
            backup = path.with_name(path.name + '.1')
            os.replace(path, backup)
    except OSError:
        pass
    return path.open('a', encoding='utf-8', buffering=1)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data.encode('utf-8') if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def yaml_library():
    # Prefer the js-yaml bundle already installed or shipped with Clash Party.
    # Ruby/Psych treats unquoted ::/0 as a Ruby symbol and loses one colon.
    target = HOME_DIR / 'js-yaml.cjs'
    if target.exists():
        return target
    existing = APP / 'adaptive-auto-selection' / 'js-yaml.cjs'
    if existing.exists():
        return existing
    asar = resources_dir() / 'app.asar'
    with asar.open('rb') as file:
        sizes = struct.unpack('<4I', file.read(16))
        tree = json.loads(file.read(sizes[3]).decode())
        node = tree
        try:
            for part in 'node_modules/js-yaml/dist/js-yaml.cjs.js'.split('/'):
                node = node['files'][part]
        except KeyError:
            return None
        file.seek(8 + sizes[1] + int(node['offset']))
        content = file.read(node['size']).decode()
    atomic_write(target, content)
    return target


def _pyyaml_load(text):
    import yaml
    class Loader(yaml.SafeLoader):
        yaml_implicit_resolvers = {
            key: [(tag, pattern) for tag, pattern in entries
                  if tag not in ('tag:yaml.org,2002:bool', 'tag:yaml.org,2002:timestamp')]
            for key, entries in yaml.SafeLoader.yaml_implicit_resolvers.items()}
    Loader.add_implicit_resolver('tag:yaml.org,2002:bool',
        re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$'), list('tTfF'))
    return yaml.load(text, Loader=Loader)


def _pyyaml_dump(obj):
    import yaml
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=100000)


def yaml_load(text):
    lib = yaml_library()
    if lib is None:
        return _pyyaml_load(text)
    code = "const fs=require('node:fs'),y=require(process.argv[1]);process.stdout.write(JSON.stringify(y.load(fs.readFileSync(0,'utf8'))));"
    return json.loads(subprocess.check_output(
        [node_binary(), '-e', code, str(lib)], input=text, text=True,
        encoding='utf-8', **child_options(detached=True)))


def yaml_dump(obj):
    lib = yaml_library()
    if lib is None:
        return _pyyaml_dump(obj)
    code = "const fs=require('node:fs'),y=require(process.argv[1]);process.stdout.write(y.dump(JSON.parse(fs.readFileSync(0,'utf8')),{lineWidth:-1,noRefs:true}));"
    return subprocess.check_output(
        [node_binary(), '-e', code, str(lib)], input=json.dumps(obj), text=True,
        encoding='utf-8', **child_options(detached=True))


def escaped_name(name):
    special = set('\\.^$|?*+()[]{}')
    return ''.join('\\' + c if c in special else c for c in name)


def base_exclusion(value):
    text = str(value or '')
    base = text.split(MARKER, 1)[0]
    return '' if MARKER in text and base == 'a^' else base


def _append_unique(items, additions):
    result = list(items)
    seen = set(result)
    for item in additions:
        if item not in seen:
            result.append(item)
            seen.add(item)
    return result


def pool_provider_config(policy):
    return {
        'type': 'file',
        'path': './' + POOL_FILENAME,
        'health-check': {
            'enable': True,
            'url': policy['test_url'],
            'interval': policy['interval_seconds'],
            'timeout': policy['timeout_ms'],
            'lazy': False,
            'expected-status': '204',
        },
    }


def pool_proxies(config, excluded):
    blocked = set(excluded or ())
    active = [copy.deepcopy(p) for p in config.get('proxies', [])
              if isinstance(p, dict) and p.get('name') not in blocked]
    entries = active if active else [{'name': EMPTY_PLACEHOLDER, 'type': 'reject'}]
    return active, entries


def render_pool(config, excluded):
    _, entries = pool_proxies(config, excluded)
    text = yaml_dump({'proxies': entries})
    return text[4:] if text.startswith('---\n') else text


def transform(config, excluded, policy):
    result = copy.deepcopy(config)
    groups = result.get('proxy-groups', [])
    if not any(g.get('type') == 'url-test' for g in groups):
        return result
    physical = {p['name'] for p in result.get('proxies', []) if isinstance(p, dict) and p.get('name')}
    providers = result.get('proxy-providers')
    if not isinstance(providers, dict):
        providers = {}
        result['proxy-providers'] = providers
    other_providers = [name for name in providers if name != POOL_PROVIDER]
    providers[POOL_PROVIDER] = pool_provider_config(policy)
    empty_suffix = MARKER + '^' + escaped_name(EMPTY_PLACEHOLDER) + '$)'
    for group in groups:
        if group.get('type') != 'url-test':
            if group.get('include-all'):
                group.pop('include-all', None)
                group['include-all-proxies'] = True
                if other_providers:
                    group['use'] = _append_unique(group.get('use') or [], other_providers)
            if group.get('include-all-providers'):
                group.pop('include-all-providers', None)
                if other_providers:
                    group['use'] = _append_unique(group.get('use') or [], other_providers)
            continue
        inc_all = bool(group.pop('include-all', False))
        inc_proxies = bool(group.pop('include-all-proxies', False))
        inc_providers = bool(group.pop('include-all-providers', False))
        raw_proxies = list(group.get('proxies') or [])
        physical_refs = [n for n in raw_proxies if n in physical]
        other_refs = [n for n in raw_proxies if n not in physical]
        use = list(group.get('use') or [])
        if inc_all or inc_providers:
            use = _append_unique(use, other_providers)
        other_use = [u for u in use if u != POOL_PROVIDER]
        already_using_pool = POOL_PROVIDER in use
        uses_inline = inc_all or inc_proxies or bool(physical_refs)
        if uses_inline or already_using_pool:
            use = _append_unique(use, [POOL_PROVIDER])
            if other_refs:
                group['proxies'] = other_refs
            else:
                group.pop('proxies', None)
            if physical_refs and not inc_all and not inc_proxies:
                exact = '^(?:' + '|'.join(escaped_name(n) for n in physical_refs) + ')$'
                if not other_use:
                    group['filter'] = exact
                elif group.get('filter'):
                    existing = str(group['filter'])
                    if exact not in existing.split('`'):
                        group['filter'] = existing + '`' + exact
        if use:
            group['use'] = use
        base = base_exclusion(group.get('exclude-filter'))
        # A nonempty never-matching prefix avoids an empty regex alternative.
        group['exclude-filter'] = (base or 'a^') + empty_suffix
        group.update({'tolerance': policy['tolerance_ms'],
                      'interval': policy['interval_seconds'],
                      'timeout': policy['timeout_ms'], 'lazy': False,
                      'max-failed-times': policy['max_failed_times'],
                      'url': policy['test_url'], 'expected-status': '204',
                      'empty-fallback': 'REJECT'})
    return result


def render_override(excluded, policy):
    header = (
        '// 自动生成的覆写脚本：将 url-test 自动组接入本地动态节点池 auto_health_pool。\n'
        '// 隔离与恢复由后台热更新 auto-health-pool.yaml 并调用 PUT /providers/proxies/auto_health_pool 生效，\n'
        '// 无需重载整份配置，不断流、不影响监听端口和 TUN。\n'
        '// 未隔离节点与新增订阅节点会自动同步进入节点池；恢复后的节点会重新加入自动组。\n'
        '// 请修改 policy.json 调整规则，不要手改此文件。\n'
    )
    rules = json.dumps(policy, ensure_ascii=False, indent=2)
    return (header + 'const AUTO_HEALTH_RULES = ' + rules + ';\n'
            + 'const AUTO_HEALTH_POOL_PROVIDER = ' + json.dumps(POOL_PROVIDER) + ';\n'
            + 'const AUTO_HEALTH_POOL_FILE = ' + json.dumps('./' + POOL_FILENAME) + ';\n'
            + 'const AUTO_HEALTH_EMPTY_PLACEHOLDER = ' + json.dumps(EMPTY_PLACEHOLDER) + ';\n') + r'''
function main(config) {
  if (!config || !Array.isArray(config['proxy-groups'])) return config;
  const groups = config['proxy-groups'];
  if (!groups.some(g => g && g.type === 'url-test')) return config;
  const physical = new Set((config.proxies || []).map(p => p && p.name).filter(Boolean));
  const special = new Set('\\.^$|?*+()[]{}'.split(''));
  const escape = name => Array.from(name, c => special.has(c) ? '\\' + c : c).join('');
  const appendUnique = (items, additions) => {
    const out = Array.isArray(items) ? items.slice() : [];
    const seen = new Set(out);
    for (const item of additions) {
      if (!seen.has(item)) { out.push(item); seen.add(item); }
    }
    return out;
  };
  let providers = config['proxy-providers'];
  if (!providers || typeof providers !== 'object' || Array.isArray(providers)) {
    providers = {};
    config['proxy-providers'] = providers;
  }
  const otherProviders = Object.keys(providers).filter(name => name !== AUTO_HEALTH_POOL_PROVIDER);
  const p = AUTO_HEALTH_RULES;
  providers[AUTO_HEALTH_POOL_PROVIDER] = {
    type: 'file',
    path: AUTO_HEALTH_POOL_FILE,
    'health-check': {
      enable: true,
      url: p.test_url,
      interval: p.interval_seconds,
      timeout: p.timeout_ms,
      lazy: false,
      'expected-status': '204',
    },
  };
  const marker = '|(?<auto_health_quarantine>';
  const emptySuffix = marker + '^' + escape(AUTO_HEALTH_EMPTY_PLACEHOLDER) + '$)';
  for (const group of groups) {
    if (!group) continue;
    if (group.type !== 'url-test') {
      if (group['include-all']) {
        delete group['include-all'];
        group['include-all-proxies'] = true;
        if (otherProviders.length) group.use = appendUnique(group.use, otherProviders);
      }
      if (group['include-all-providers']) {
        delete group['include-all-providers'];
        if (otherProviders.length) group.use = appendUnique(group.use, otherProviders);
      }
      continue;
    }
    const incAll = Boolean(group['include-all']);
    const incProxies = Boolean(group['include-all-proxies']);
    const incProviders = Boolean(group['include-all-providers']);
    delete group['include-all'];
    delete group['include-all-proxies'];
    delete group['include-all-providers'];
    const rawProxies = Array.isArray(group.proxies) ? group.proxies.slice() : [];
    const physicalRefs = rawProxies.filter(n => physical.has(n));
    const otherRefs = rawProxies.filter(n => !physical.has(n));
    let use = Array.isArray(group.use) ? group.use.slice() : [];
    if (incAll || incProviders) use = appendUnique(use, otherProviders);
    const otherUse = use.filter(u => u !== AUTO_HEALTH_POOL_PROVIDER);
    const alreadyUsingPool = use.includes(AUTO_HEALTH_POOL_PROVIDER);
    const usesInline = incAll || incProxies || physicalRefs.length > 0;
    if (usesInline || alreadyUsingPool) {
      use = appendUnique(use, [AUTO_HEALTH_POOL_PROVIDER]);
      if (otherRefs.length) group.proxies = otherRefs;
      else delete group.proxies;
      if (physicalRefs.length > 0 && !incAll && !incProxies) {
        const exact = '^(?:' + physicalRefs.map(escape).join('|') + ')$';
        if (!otherUse.length) group.filter = exact;
        else if (group.filter) {
          const existing = String(group.filter);
          if (!existing.split('`').includes(exact)) group.filter = existing + '`' + exact;
        }
      }
    }
    if (use.length) group.use = use;
    const previous = String(group['exclude-filter'] || '');
    const prefix = previous.split(marker)[0];
    const base = previous.includes(marker) && prefix === 'a^' ? '' : prefix;
    group['exclude-filter'] = (base || 'a^') + emptySuffix;
    Object.assign(group, {
      tolerance: p.tolerance_ms, interval: p.interval_seconds,
      timeout: p.timeout_ms, lazy: false, 'max-failed-times': p.max_failed_times,
      url: p.test_url, 'expected-status': '204', 'empty-fallback': 'REJECT'
    });
  }
  return config;
}
'''


def observe(entry, history, policy, now):
    last_seen = entry.get('last_seen', 0)
    fresh = [h for h in history if stamp(h.get('time')) > last_seen]
    fresh.sort(key=lambda h: stamp(h['time']))
    if not fresh:
        return False
    samples = entry.setdefault('samples', [])
    min_gap = max(0, policy.get('min_sample_interval_seconds', 0))
    for item in fresh:
        ts = stamp(item['time'])
        ok = item.get('delay', 0) > 0
        entry['last_seen'] = max(entry.get('last_seen', 0), ts)
        if samples and min_gap and (ts - samples[-1]['time']) < min_gap:
            samples[-1]['ok'] = samples[-1]['ok'] or ok
            continue
        samples.append({'time': ts, 'ok': ok})
    entry['samples'] = samples[-policy['window_size']:]
    if entry.get('quarantined'):
        return False
    samples = entry['samples']
    consecutive = len(samples) >= policy['consecutive_failures'] and all(
        not x['ok'] for x in samples[-policy['consecutive_failures']:])
    frequent = len(samples) >= policy['min_samples'] and sum(
        not x['ok'] for x in samples) >= policy['failed_samples']
    if consecutive or frequent:
        entry.update(quarantined=True, quarantined_at=now,
                     recovery_streak=0, next_probe=now)
        return True
    return False


def recover(entry, passed, policy, now):
    entry['recovery_streak'] = entry.get('recovery_streak', 0) + 1 if passed else 0
    entry['last_probe'] = now
    entry['next_probe'] = now + policy['recovery_interval_seconds']
    if entry['recovery_streak'] >= policy['recovery_successes']:
        entry.update(quarantined=False, recovered_at=now, recovery_streak=0,
                     samples=[], last_seen=now)
        return True
    return False


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


NODE_IPC_CLIENT = r'''
const http = require('node:http');
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const payload = input.body == null ? '' : JSON.stringify(input.body);
const req = http.request({socketPath: input.socket, path: input.path,
  method: input.method, headers: {'Content-Type': 'application/json',
  'Content-Length': Buffer.byteLength(payload)}}, res => {
  const chunks = [];
  res.on('data', chunk => chunks.push(chunk));
  res.on('error', err => req.destroy(err));
  res.on('end', () => {
    clearTimeout(timer);
    if (res.statusCode >= 400) {
      process.stderr.write('Mihomo HTTP ' + res.statusCode); process.exitCode = 1;
    } else process.stdout.write(Buffer.concat(chunks).toString('utf8') || '{}');
  });
});
const timer = setTimeout(() => req.destroy(new Error('IPC timeout')), input.timeout_ms);
req.on('error', err => {
  clearTimeout(timer); process.stderr.write(err.code || err.message); process.exitCode = 1;
});
req.end(payload);
'''


def node_ipc_api(sock, path, method='GET', body=None, timeout=10):
    result = subprocess.run([node_binary(), '-e', NODE_IPC_CLIENT],
        input=json.dumps({'socket': sock, 'path': path, 'method': method, 'body': body,
                          'timeout_ms': max(1, int(timeout * 1000))}),
        text=True, encoding='utf-8', capture_output=True, timeout=timeout + 3,
        **child_options(detached=True))
    if result.returncode:
        raise RuntimeError('Mihomo IPC failed: ' + result.stderr.strip()[:160])
    return json.loads(result.stdout)


def api(sock, path, method='GET', body=None, timeout=10):
    if IS_WINDOWS:
        return node_ipc_api(sock, path, method, body, timeout)
    connection = UnixConnection(sock, timeout)
    try:
        connection.request(method, path, body=json.dumps(body) if body is not None else None,
                           headers={'Content-Type': 'application/json'})
        response = connection.getresponse()
        content = response.read()
        if response.status >= 400:
            raise RuntimeError('Mihomo HTTP ' + str(response.status))
        return json.loads(content) if content else {}
    finally:
        connection.close()


def split_windows_commandline(command):
    import ctypes
    from ctypes import wintypes
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    argc = ctypes.c_int()
    argv = shell.CommandLineToArgvW(command, ctypes.byref(argc))
    if not argv:
        raise OSError(ctypes.get_last_error(), 'Unable to parse core command line')
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        kernel.LocalFree(ctypes.cast(argv, wintypes.HLOCAL))


def windows_core_commands():
    process_filter = "Name='mihomo.exe' OR Name='mihomo-alpha.exe' OR Name='mihomo-smart.exe'"
    try:
        from _wmi import exec_query
        fields = exec_query('SELECT CommandLine FROM Win32_Process WHERE ' + process_filter)
    except (ImportError, OSError):
        # Fall back to PowerShell on Python builds without a working _wmi module.
        pass
    else:
        return [field.partition('=')[2] for field in fields.split('\0')
                if field.startswith('CommandLine=')]

    command = ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        f'$p = @(Get-CimInstance Win32_Process -Filter "{process_filter}" | '
        "Select-Object -ExpandProperty CommandLine); ConvertTo-Json -InputObject $p -Compress")
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', command],
        capture_output=True, text=True, encoding='utf-8-sig', timeout=15, **child_options())
    if result.returncode:
        raise RuntimeError('Cannot inspect the Windows Mihomo process')
    return json.loads(result.stdout or '[]')


def controller_from_args(args, workdir, normalise=os.path.normcase):
    try:
        configured = args[args.index('-d') + 1]
        pipe = args[args.index('-ext-ctl-pipe') + 1]
    except (ValueError, IndexError):
        return None
    return pipe if normalise(configured.rstrip('/\\')) == normalise(str(workdir).rstrip('/\\')) else None


def find_core():
    if IS_WINDOWS:
        paths = set()
        for command in windows_core_commands():
            if not command:
                continue
            pipe = controller_from_args(split_windows_commandline(command), APP / 'work')
            if pipe:
                paths.add(pipe)
        if len(paths) > 1:
            raise RuntimeError('Multiple cores use this profile directory; refusing ambiguous controller')
        for pipe in paths:
            try:
                api(pipe, '/version', timeout=3)
                return pipe
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                pass
        return None
    paths = sorted(glob.glob('/tmp/mihomo-party-' + str(os.getuid()) + '-*.sock'),
                   key=os.path.getmtime, reverse=True)
    for path in paths:
        try:
            api(path, '/version', timeout=2)
            return path
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def probe(sock, name, policy):
    query = urllib.parse.urlencode({'url': policy['test_url'],
                                   'timeout': policy['timeout_ms'], 'expected': '204'})
    try:
        response = api(sock, '/proxies/' + urllib.parse.quote(name, safe='') + '/delay?' + query,
                       timeout=policy['timeout_ms'] / 1000 + 3)
        return response.get('delay', 0) > 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return False


def _section_span(text, key):
    pattern = r'(?m)^' + re.escape(key) + r':[^\n]*(?:\r?\n|$)(?:(?:[ \t#\-][^\n]*|)(?:\r?\n|$))*'
    return re.search(pattern, text)


def _dump_section(key, value):
    block = yaml_dump({key: value})
    if block.startswith('---\n'):
        block = block[4:]
    if block and not block.endswith('\n'):
        block += '\n'
    return block


def patch_group_block(text, groups):
    block = _dump_section('proxy-groups', groups)
    match = _section_span(text, 'proxy-groups')
    if not match:
        raise RuntimeError('proxy-groups block not found')
    patched = text[:match.start()] + block + text[match.end():]
    before, after = yaml_load(text), yaml_load(patched)
    expected = copy.deepcopy(before)
    expected['proxy-groups'] = groups
    if after != expected:
        raise RuntimeError('Unexpected non-group change')
    return patched


def patch_config_blocks(text, groups, providers):
    patched = text
    group_block = _dump_section('proxy-groups', groups)
    group_match = _section_span(patched, 'proxy-groups')
    if not group_match:
        raise RuntimeError('proxy-groups block not found')
    patched = patched[:group_match.start()] + group_block + patched[group_match.end():]
    if providers is not None:
        provider_block = _dump_section('proxy-providers', providers)
        prov_match = _section_span(patched, 'proxy-providers')
        if prov_match:
            patched = patched[:prov_match.start()] + provider_block + patched[prov_match.end():]
        else:
            group_match = _section_span(patched, 'proxy-groups')
            patched = patched[:group_match.start()] + provider_block + patched[group_match.start():]
    before, after = yaml_load(text), yaml_load(patched)
    expected = copy.deepcopy(before)
    expected['proxy-groups'] = groups
    if providers is not None:
        expected['proxy-providers'] = providers
    if after != expected:
        raise RuntimeError('Unexpected non-managed change')
    return patched


def event(message, **fields):
    print(json.dumps({'time': dt.datetime.now().isoformat(timespec='seconds'),
                      'event': message, **fields}, ensure_ascii=False), flush=True)


def fetch_pool_proxies(fetch_fn):
    try:
        response = fetch_fn('/providers/proxies/' + urllib.parse.quote(POOL_PROVIDER, safe=''))
    except Exception:
        return None
    proxies = response.get('proxies') if isinstance(response, dict) else None
    return proxies if isinstance(proxies, list) else None


def refresh_quarantined_groups(api_call, runtime, live_proxies, excluded):
    if not excluded or not live_proxies:
        return
    for group in runtime.get('proxy-groups', []):
        if group.get('type') != 'url-test':
            continue
        name = group.get('name')
        info = live_proxies.get(name, {})
        # Reset fastSingle immediately when an unpinned url-test group is still on a
        # newly quarantined node, without pinning or disturbing user-pinned groups.
        if info.get('type') == 'URLTest' and not info.get('fixed') and info.get('now') in excluded:
            try:
                api_call('/proxies/' + urllib.parse.quote(name, safe=''), 'DELETE')
            except Exception:
                pass


def apply_rules(excluded, policy, sock, live_proxies=None, live_pool=None, summary=None):
    generated = render_override(excluded, policy)
    script_path = APP / 'override' / (OVERRIDE_ID + '.js')
    previous_script = script_path.read_text(encoding='utf-8') if script_path.exists() else None
    runtime_path = APP / 'work/config.yaml'
    pool_path = APP / 'work' / POOL_FILENAME
    before_text = runtime_path.read_text(encoding='utf-8')
    before = yaml_load(before_text)
    after = transform(before, excluded, policy)
    config_changed = after != before
    active_nodes, pool_entries = pool_proxies(before, excluded)
    pool_text = render_pool(before, excluded)
    previous_pool = pool_path.read_text(encoding='utf-8') if pool_path.exists() else None
    pool_file_changed = previous_pool != pool_text
    expected_pool_names = [p['name'] for p in pool_entries]
    live_pool_names = ([p.get('name') for p in live_pool if isinstance(p, dict)]
                       if live_pool is not None else None)
    provider_out_of_sync = live_pool_names is not None and live_pool_names != expected_pool_names
    replacement = (patch_config_blocks(before_text, after['proxy-groups'], after.get('proxy-providers'))
                   if config_changed else before_text)

    def unchanged():
        profile = yaml_load((APP / 'profile.yaml').read_text(encoding='utf-8'))
        return profile.get('current') == policy['profile_id'] and runtime_path.read_text(encoding='utf-8') == before_text

    if config_changed:
        candidate = HOME_DIR / 'candidate.yaml'
        atomic_write(candidate, replacement)
        core = core_binary()
        validation = subprocess.run([core, '-t', '-d', str(APP / 'work'), '-f', str(candidate)],
                                    capture_output=True, text=True, encoding='utf-8', timeout=20,
                                    **child_options(detached=True))
        if validation.returncode:
            raise RuntimeError('Candidate config rejected by core')
        # Refuse to overwrite a concurrent subscription switch/update.
        if not unchanged():
            event('defer_concurrent_profile_update')
            return False
        if previous_script != generated:
            atomic_write(script_path, generated)
        # One-time bootstrap / policy change: write pool file first so Mihomo loads it cleanly.
        if pool_file_changed:
            atomic_write(pool_path, pool_text)
        atomic_write(runtime_path, replacement)
        try:
            api(sock, '/configs', 'PUT', {'path': str(runtime_path)}, timeout=30)
        except Exception:
            atomic_write(runtime_path, before_text)
            if pool_file_changed:
                if previous_pool is None:
                    pool_path.unlink(missing_ok=True)
                else:
                    atomic_write(pool_path, previous_pool)
            if previous_script is not None:
                atomic_write(script_path, previous_script)
            api(sock, '/configs', 'PUT', {'path': str(runtime_path)}, timeout=30)
            raise
        if summary is not None:
            summary.update(pool_updated=True, config_reloaded=True)
        event('rules_applied', mode='config_reload', quarantined=len(excluded), active=len(active_nodes))
        return True

    if previous_script != generated:
        if not unchanged():
            event('defer_concurrent_profile_update')
            return False
        atomic_write(script_path, generated)
    if pool_file_changed or provider_out_of_sync:
        if not unchanged():
            event('defer_concurrent_profile_update')
            return False
        if pool_file_changed:
            atomic_write(pool_path, pool_text)
        provider_path = '/providers/proxies/' + urllib.parse.quote(POOL_PROVIDER, safe='')
        try:
            api(sock, provider_path, 'PUT', timeout=15)
        except Exception:
            if pool_file_changed:
                if previous_pool is None:
                    pool_path.unlink(missing_ok=True)
                else:
                    atomic_write(pool_path, previous_pool)
                try:
                    if previous_pool is not None:
                        api(sock, provider_path, 'PUT', timeout=15)
                except Exception:
                    pass
            raise
        refresh_quarantined_groups(lambda path, method='GET', body=None: api(sock, path, method, body),
                                   before, live_proxies, excluded)
        if summary is not None:
            summary.update(pool_updated=True, config_reloaded=False)
        event('pool_updated', quarantined=len(excluded), active=len(active_nodes))
    elif summary is not None:
        summary.update(pool_updated=False, config_reloaded=False)
    return True


def evaluate_health(runtime, data, state, policy, probe_node, force_probe=False, pool_proxies=None):
    """Shared health state machine; client adapters own I/O and configuration."""
    names = {p['name'] for p in runtime.get('proxies', [])}
    eligible = set()
    for g in runtime.get('proxy-groups', []):
        if g.get('type') == 'url-test':
            eligible.update(data.get(g['name'], {}).get('all', []))
    pool_by_name = {p['name']: p for p in (pool_proxies or []) if isinstance(p, dict) and p.get('name')}
    nodes = state.setdefault('nodes', {})
    # Track existing automatic candidates plus previously quarantined nodes.
    now = time.time()
    for name in (eligible | set(nodes)) & names:
        proxy = pool_by_name.get(name) or data.get(name)
        if not proxy:
            continue
        entry = nodes.setdefault(name, {})
        history = proxy.get('extra', {}).get(policy['test_url'], {}).get('history', [])
        if observe(entry, history, policy, now):
            event('quarantine', node=name)
    due = [n for n, e in nodes.items() if n in names and e.get('quarantined') and
           (force_probe or e.get('next_probe', 0) <= now)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=policy['probe_workers']) as pool:
        futures = {pool.submit(probe_node, n): n for n in due}
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            if recover(nodes[name], future.result(), policy, time.time()):
                event('recover', node=name)
    # Forget subscriptions removed for >7 days; retain brief disappearances.
    for name in list(nodes):
        if name in names:
            nodes[name]['present_at'] = now
        elif now - nodes[name].get('present_at', now) > 7 * 86400:
            del nodes[name]
    excluded = {n for n, e in nodes.items() if e.get('quarantined') and n in names}
    state.update(updated_at=now, profile_id=policy['profile_id'])
    return excluded, len(due)


def run_once(force_probe=False):
    policy = {**DEFAULTS, **json.loads((HOME_DIR / 'policy.json').read_text(encoding='utf-8'))}
    profile = yaml_load((APP / 'profile.yaml').read_text(encoding='utf-8'))
    if profile.get('current') != policy['profile_id']:
        event('inactive_profile')
        return
    sock = find_core()
    if not sock:
        event('core_not_running')
        return
    data = api(sock, '/proxies')['proxies']
    live_pool = fetch_pool_proxies(lambda path: api(sock, path))
    runtime = yaml_load((APP / 'work/config.yaml').read_text(encoding='utf-8'))
    state_path = HOME_DIR / 'state.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'nodes': {}}
    excluded, recovery_probes = evaluate_health(
        runtime, data, state, policy, lambda name: probe(sock, name, policy),
        force_probe, pool_proxies=live_pool)
    nodes = state['nodes']
    atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))
    summary = {'pool_updated': False, 'config_reloaded': False}
    applied = apply_rules(excluded, policy, sock, live_proxies=data, live_pool=live_pool, summary=summary)
    snapshot = {'updated_at': dt.datetime.now().isoformat(timespec='seconds'),
                'profile_id': policy['profile_id'], 'quarantined_count': len(excluded),
                'recovery_probes': recovery_probes, 'rules_applied': applied,
                'pool_updated': summary['pool_updated'], 'config_reloaded': summary['config_reloaded'],
                'recovering': {n: e.get('recovery_streak', 0) for n, e in nodes.items()
                               if n in excluded and e.get('recovery_streak', 0)}}
    atomic_write(HOME_DIR / 'status.json', json.dumps(snapshot, ensure_ascii=False, indent=2))
    event('cycle_complete', **{k: v for k, v in snapshot.items() if k != 'recovering'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force-probe', action='store_true', help='Run quarantined node probes now')
    parser.add_argument('--data-dir', type=Path, help='Clash Party data directory (portable installs)')
    parser.add_argument('--log-file', type=Path, help='Append UTF-8 logs when launched by pythonw')
    args = parser.parse_args()
    if args.data_dir:
        APP = args.data_dir.resolve()
        HOME_DIR = APP / 'adaptive-auto-selection'
    if args.log_file:
        sys.stdout = sys.stderr = open_log(args.log_file)
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    with process_lock() as acquired:
        if not acquired:
            raise SystemExit(0)
        try:
            run_once(args.force_probe)
        except Exception as exc:
            event('cycle_error', error=type(exc).__name__ + ': ' + str(exc))
            raise SystemExit(1)
