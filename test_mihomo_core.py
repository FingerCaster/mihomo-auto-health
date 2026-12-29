"""Optional real Mihomo core check: set MIHOMO_TEST_CORE to mihomo(.exe).

Uses a temporary workdir, loopback listeners only, and no TUN/system proxy.
Verifies zero-drop file proxy-provider hot reload for quarantine, recovery,
empty pool fallback, and newly added subscription nodes.
"""
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import auto_health as h


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class _Handler204(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get('MIHOMO_TEST_CORE'),
                     'Set MIHOMO_TEST_CORE for the optional real Mihomo core test')
class RealMihomoCoreTest(unittest.TestCase):
    def test_provider_hot_reload_zero_drop_quarantine_recovery_and_new_nodes(self):
        core = str(Path(os.environ['MIHOMO_TEST_CORE']).resolve())
        js_yaml = h.yaml_library()
        srv204 = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler204)
        port204 = srv204.server_address[1]
        threading.Thread(target=srv204.serve_forever, daemon=True).start()
        self.addCleanup(srv204.server_close)
        self.addCleanup(srv204.shutdown)

        echo = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        echo.bind(('127.0.0.1', 0))
        echo_port = echo.getsockname()[1]
        echo.listen(64)
        self.addCleanup(echo.close)

        def echo_loop():
            while True:
                try:
                    conn, _ = echo.accept()
                except OSError:
                    break
                def serve(c):
                    try:
                        while True:
                            data = c.recv(4096)
                            if not data:
                                break
                            c.sendall(data)
                    except OSError:
                        pass
                    finally:
                        c.close()
                threading.Thread(target=serve, args=(conn,), daemon=True).start()
        threading.Thread(target=echo_loop, daemon=True).start()

        with tempfile.TemporaryDirectory(prefix='mihomo-core-test-') as directory:
            root = Path(directory)
            work = root / 'work'
            home = root / 'adaptive-auto-selection'
            (root / 'override').mkdir()
            work.mkdir()
            home.mkdir()
            ctl_port = _free_port()
            mixed_port = _free_port()
            test_url = f'http://127.0.0.1:{port204}/generate_204'
            policy = dict(h.DEFAULTS, profile_id='test-prof', test_url=test_url)

            def http_api(_sock, path, method='GET', body=None, timeout=10):
                conn = http.client.HTTPConnection('127.0.0.1', ctl_port, timeout=timeout)
                try:
                    payload = json.dumps(body).encode('utf-8') if body is not None else None
                    conn.request(method, path, body=payload,
                                 headers={'Content-Type': 'application/json', 'Authorization': 'Bearer test-secret'})
                    resp = conn.getresponse()
                    data = resp.read()
                    if resp.status >= 400:
                        raise RuntimeError('Mihomo HTTP ' + str(resp.status))
                    return json.loads(data) if data else {}
                finally:
                    conn.close()

            raw_config = {
                'external-controller': f'127.0.0.1:{ctl_port}',
                'secret': 'test-secret',
                'mixed-port': mixed_port,
                'bind-address': '127.0.0.1',
                'allow-lan': False,
                'tun': {'enable': False},
                'dns': {'enable': False},
                'profile': {'store-selected': False},
                'proxies': [
                    {'name': 'Node A', 'type': 'direct'},
                    {'name': 'Node B', 'type': 'direct'},
                ],
                'proxy-groups': [
                    {'name': 'AutoAll', 'type': 'url-test', 'include-all': True, 'lazy': True},
                    {'name': 'AutoOnlyB', 'type': 'url-test', 'include-all': True, 'filter': 'Node B'},
                    {'name': 'Manual', 'type': 'select', 'include-all': True, 'proxies': ['AutoAll']},
                ],
                'rules': ['MATCH,AutoAll'],
            }
            transformed = h.transform(raw_config, set(), policy)
            (root / 'profile.yaml').write_text(h.yaml_dump({'current': 'test-prof'}), encoding='utf-8')
            (work / 'config.yaml').write_text(h.yaml_dump(transformed), encoding='utf-8')
            (work / h.POOL_FILENAME).write_text(h.render_pool(transformed, set()), encoding='utf-8')

            proc = subprocess.Popen([core, '-d', str(work), '-f', str(work / 'config.yaml')],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    **h.child_options())
            try:
                for _ in range(50):
                    try:
                        if 'version' in http_api(None, '/version', timeout=2):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail('Mihomo core did not start')
                time.sleep(0.4)

                # Confirm provider health check recorded live positive delay in extra[test_url].history
                pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                self.assertEqual([p['name'] for p in pool], ['Node A', 'Node B'])
                for entry in pool:
                    hist = entry.get('extra', {}).get(test_url, {}).get('history', [])
                    self.assertTrue(hist and hist[-1]['delay'] > 0, f'Expected positive delay for {entry["name"]}')

                # Manual group has all inline nodes once (no duplicates from auto_health_pool)
                proxies = http_api(None, '/proxies')['proxies']
                self.assertEqual(proxies['Manual']['all'], ['AutoAll', 'Node A', 'Node B'])
                self.assertEqual(proxies['AutoAll']['all'], ['Node A', 'Node B'])
                self.assertEqual(proxies['AutoOnlyB']['all'], ['Node B'])

                # Open a long-lived CONNECT tunnel + rapid background connector through mixed-port
                live_conn = socket.create_connection(('127.0.0.1', mixed_port), timeout=5)
                live_conn.sendall(f'CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n'.encode())
                self.assertIn(b'200', live_conn.recv(1024))
                live_conn.sendall(b'before')
                self.assertEqual(live_conn.recv(6), b'before')

                stats = {'ok': 0, 'errors': []}
                stop = threading.Event()
                pause_blaster = threading.Event()
                def blaster():
                    while not stop.is_set():
                        if pause_blaster.is_set():
                            time.sleep(0.02)
                            continue
                        s = None
                        try:
                            s = socket.create_connection(('127.0.0.1', mixed_port), timeout=2)
                            s.sendall(f'CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n'.encode())
                            r = s.recv(1024)
                            if b'200' not in r:
                                stats['errors'].append(f'bad status: {r[:32]}')
                            else:
                                s.sendall(b'ok')
                                if s.recv(2) == b'ok':
                                    stats['ok'] += 1
                                else:
                                    stats['errors'].append('short read')
                        except Exception as exc:
                            stats['errors'].append(repr(exc))
                        finally:
                            if s is not None:
                                s.close()
                        time.sleep(0.015)
                bt = threading.Thread(target=blaster, daemon=True)
                bt.start()

                with mock.patch.object(h, 'APP', root), mock.patch.object(h, 'HOME_DIR', home), \
                     mock.patch.object(h, 'yaml_library', return_value=js_yaml), \
                     mock.patch.object(h, 'api', side_effect=http_api), mock.patch.object(h, 'event'):
                    # 1. Quarantine Node A (zero PUT /configs!)
                    summary = {}
                    proxies = http_api(None, '/proxies')['proxies']
                    pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                    self.assertTrue(h.apply_rules({'Node A'}, policy, 'ctl', live_proxies=proxies, live_pool=pool, summary=summary))
                    self.assertTrue(summary['pool_updated'])
                    self.assertFalse(summary['config_reloaded'])
                    proxies = http_api(None, '/proxies')['proxies']
                    self.assertEqual(proxies['AutoAll']['all'], ['Node B'])
                    self.assertEqual(proxies['AutoAll']['now'], 'Node B')
                    self.assertEqual(proxies['Manual']['all'], ['AutoAll', 'Node A', 'Node B'])
                    # Recovery probe on quarantined inline Node A still succeeds!
                    self.assertTrue(h.probe('ctl', 'Node A', policy))

                    # 2. Subscription adds new Node C + Node A recovers -> hot-loaded with zero config reload!
                    transformed['proxies'].append({'name': 'Node C', 'type': 'direct'})
                    (work / 'config.yaml').write_text(h.yaml_dump(transformed), encoding='utf-8')
                    pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                    self.assertTrue(h.apply_rules({'Node B'}, policy, 'ctl', live_proxies=proxies, live_pool=pool, summary=summary))
                    self.assertTrue(summary['pool_updated'])
                    self.assertFalse(summary['config_reloaded'])
                    proxies = http_api(None, '/proxies')['proxies']
                    self.assertEqual(proxies['AutoAll']['all'], ['Node A', 'Node C'])
                    self.assertEqual(proxies['AutoOnlyB']['all'], ['REJECT'])

                    # 3. Recover Node B -> all three active
                    pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                    self.assertTrue(h.apply_rules(set(), policy, 'ctl', live_proxies=proxies, live_pool=pool, summary=summary))
                    self.assertTrue(summary['pool_updated'])
                    self.assertFalse(summary['config_reloaded'])
                    proxies = http_api(None, '/proxies')['proxies']
                    self.assertEqual(proxies['AutoAll']['all'], ['Node A', 'Node B', 'Node C'])
                    self.assertEqual(proxies['AutoOnlyB']['all'], ['Node B'])

                    # 4. Quarantine ALL nodes -> AutoAll & AutoOnlyB cleanly fall back to REJECT
                    # (Pause AutoAll traffic blaster while AutoAll is intentionally REJECT;
                    # the already-open long-lived TCP tunnel must STILL survive!)
                    pause_blaster.set()
                    time.sleep(0.05)
                    pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                    self.assertTrue(h.apply_rules({'Node A', 'Node B', 'Node C'}, policy, 'ctl', live_proxies=proxies, live_pool=pool, summary=summary))
                    self.assertTrue(summary['pool_updated'])
                    self.assertFalse(summary['config_reloaded'])
                    proxies = http_api(None, '/proxies')['proxies']
                    self.assertEqual(proxies['AutoAll']['all'], ['REJECT'])
                    self.assertEqual(proxies['AutoOnlyB']['all'], ['REJECT'])

                    # 5. Restore all nodes
                    pool = h.fetch_pool_proxies(lambda p: http_api(None, p))
                    self.assertTrue(h.apply_rules(set(), policy, 'ctl', live_proxies=proxies, live_pool=pool, summary=summary))
                    proxies = http_api(None, '/proxies')['proxies']
                    self.assertEqual(proxies['AutoAll']['all'], ['Node A', 'Node B', 'Node C'])

                # Verify long-lived TCP stream AND every background rapid connection had ZERO drops!
                live_conn.sendall(b'after_all')
                self.assertEqual(live_conn.recv(9), b'after_all')
                live_conn.close()
                stop.set()
                bt.join(timeout=2)
                self.assertGreater(stats['ok'], 5)
                self.assertEqual(stats['errors'], [], f'Connections dropped during hot reload: {stats["errors"]}')
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
