import copy
import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import auto_health as h

P = h.DEFAULTS


def history(results, start=100, step=60):
    return [{'time': dt.datetime.fromtimestamp(start + i * step, dt.timezone.utc).isoformat(),
             'delay': 120 if ok else 0} for i, ok in enumerate(results)]


class HealthRulesTest(unittest.TestCase):
    def test_yaml_preserves_ipv6_and_colon_literals(self):
        text = "lan-allowed-ips:\n  - 0.0.0.0/0\n  - ::/0\nlabel: :literal\n"
        result = h.yaml_load(text)
        self.assertEqual(result['lan-allowed-ips'][1], '::/0')
        self.assertEqual(result['label'], ':literal')
        self.assertEqual(h.yaml_load(h.yaml_dump(result)), result)

    def test_three_consecutive_failures_isolate(self):
        entry = {}
        self.assertTrue(h.observe(entry, history([False] * 3), P, 300))
        self.assertTrue(entry['quarantined'])

    def test_burst_samples_within_min_interval_are_deduplicated(self):
        entry = {}
        # Three probes 2 seconds apart (e.g. overlapping checks / manual test) count as one sample.
        self.assertFalse(h.observe(entry, history([False] * 3, start=100, step=2), P, 120))
        self.assertFalse(entry.get('quarantined'))
        self.assertEqual(len(entry['samples']), 1)
        # A success within the same burst window clears the transient failure.
        self.assertFalse(h.observe(entry, history([True], start=108, step=1), P, 121))
        self.assertEqual(len(entry['samples']), 1)
        self.assertTrue(entry['samples'][0]['ok'])

    def test_mixed_failures_need_enough_samples(self):
        entry = {}
        self.assertFalse(h.observe(entry, history([False, True, False, True, False, True, True]), P, 500))
        self.assertTrue(h.observe(entry, history([True], start=100 + 7 * 60), P, 560))

    def test_duplicate_samples_and_old_history_ignored(self):
        entry = {}
        samples = history([True, False, True])
        h.observe(entry, samples, P, 300)
        h.observe(entry, samples, P, 301)
        self.assertEqual(len(entry['samples']), 3)
        entry.update(quarantined=True, recovery_streak=2)
        self.assertTrue(h.recover(entry, True, P, 1000))
        self.assertFalse(h.observe(entry, history([False] * 10, start=100), P, 1001))
        self.assertEqual(entry['samples'], [])

    def test_recovery_requires_three_consecutive_successes(self):
        entry = {'quarantined': True}
        self.assertFalse(h.recover(entry, True, P, 100))
        self.assertFalse(h.recover(entry, False, P, 220))
        self.assertEqual(entry['recovery_streak'], 0)
        self.assertFalse(h.recover(entry, True, P, 340))
        self.assertFalse(h.recover(entry, True, P, 460))
        self.assertTrue(h.recover(entry, True, P, 580))
        self.assertFalse(entry['quarantined'])
        self.assertEqual(entry['next_probe'], 700)

    def test_recovered_node_is_quarantined_if_it_fails_again(self):
        entry = {'quarantined': True, 'recovery_streak': 2}
        self.assertTrue(h.recover(entry, True, P, 200))
        self.assertFalse(entry['quarantined'])
        self.assertTrue(h.observe(entry, history([False, False, False], start=260), P, 400))
        self.assertTrue(entry['quarantined'])
        self.assertEqual(entry['recovery_streak'], 0)

    def test_previously_healthy_new_node_has_no_permanent_allowance(self):
        entry = {}
        self.assertFalse(h.observe(entry, history([True] * 8, start=100), P, 600))
        self.assertTrue(h.observe(entry, history([False] * 3, start=600), P, 780))
        self.assertTrue(entry['quarantined'])

    def fixture(self):
        return {'proxies': [{'name': 'node (v6) | [A]+', 'type': 'ss'}, {'name': '日本', 'type': 'ss'}],
                'proxy-groups': [
                    {'name': '自动选择', 'type': 'url-test', 'include-all': True,
                     'tolerance': 0, 'lazy': True, 'exclude-filter': '(?i)IPLC|住宅'},
                    {'name': '指定自动', 'type': 'url-test',
                     'proxies': ['node (v6) | [A]+', '日本', 'DIRECT']},
                    {'name': '手选', 'type': 'select', 'include-all': True},
                    {'name': '手选列表', 'type': 'select', 'proxies': ['日本']}],
                'rules': ['MATCH,自动选择'], 'dns': {'enable': True}}

    def test_pool_excludes_quarantined_and_handles_empty_and_new_nodes(self):
        config = self.fixture()
        active, entries = h.pool_proxies(config, {'node (v6) | [A]+'})
        self.assertEqual([p['name'] for p in active], ['日本'])
        self.assertEqual([p['name'] for p in entries], ['日本'])
        # All nodes quarantined -> placeholder reject entry so Mihomo accepts the file provider.
        active_empty, entries_empty = h.pool_proxies(config, {'node (v6) | [A]+', '日本'})
        self.assertEqual(active_empty, [])
        self.assertEqual(entries_empty, [{'name': h.EMPTY_PLACEHOLDER, 'type': 'reject'}])
        # Newly added node in subscription immediately appears in pool.
        config['proxies'].append({'name': '新增节点', 'type': 'ss'})
        active_new, _ = h.pool_proxies(config, {'node (v6) | [A]+'})
        self.assertEqual([p['name'] for p in active_new], ['日本', '新增节点'])

    def test_transform_uses_static_file_provider_and_preserves_manual_routes(self):
        original = self.fixture()
        updated = h.transform(original, ['node (v6) | [A]+'], P)
        # Config output is independent of the current quarantine list (no config reload needed!).
        self.assertEqual(updated, h.transform(original, [], P))
        self.assertEqual(updated, h.transform(updated, ['日本'], P))
        self.assertEqual(updated['proxy-providers'][h.POOL_PROVIDER]['type'], 'file')
        self.assertEqual(updated['proxy-providers'][h.POOL_PROVIDER]['path'], './' + h.POOL_FILENAME)
        # include-all url-test group switches to use: [auto_health_pool]
        auto_group = updated['proxy-groups'][0]
        self.assertEqual(auto_group['use'], [h.POOL_PROVIDER])
        self.assertNotIn('include-all', auto_group)
        self.assertEqual(auto_group['tolerance'], 80)
        self.assertFalse(auto_group['lazy'])
        self.assertEqual(auto_group['empty-fallback'], 'REJECT')
        self.assertTrue(auto_group['exclude-filter'].startswith('(?i)IPLC|住宅' + h.MARKER))
        self.assertIn(h.EMPTY_PLACEHOLDER, auto_group['exclude-filter'])
        # Explicit-proxies url-test group keeps non-physical refs and filters pool to original physical nodes
        explicit_auto = updated['proxy-groups'][1]
        self.assertEqual(explicit_auto['use'], [h.POOL_PROVIDER])
        self.assertEqual(explicit_auto['proxies'], ['DIRECT'])
        self.assertEqual(explicit_auto['filter'], r'^(?:node \(v6\) \| \[A\]\+|日本)$')
        # Manual include-all group switches to include-all-proxies so it does not duplicate pool nodes
        manual_all = updated['proxy-groups'][2]
        self.assertNotIn('include-all', manual_all)
        self.assertTrue(manual_all['include-all-proxies'])
        # Manual explicit list group is untouched
        self.assertEqual(updated['proxy-groups'][3], original['proxy-groups'][3])
        self.assertEqual(updated['rules'], original['rules'])
        self.assertEqual(updated['dns'], original['dns'])
        self.assertEqual(updated['proxies'], original['proxies'])

    def test_legacy_quarantine_marker_is_stripped_cleanly(self):
        config = self.fixture()
        config['proxy-groups'][0]['exclude-filter'] = '(?i)IPLC|住宅' + h.MARKER + '^(?:日本)$)'
        updated = h.transform(config, [], P)
        self.assertEqual(
            updated['proxy-groups'][0]['exclude-filter'],
            '(?i)IPLC|住宅' + h.MARKER + '^' + h.EMPTY_PLACEHOLDER + '$)')

    def test_no_base_filter_uses_never_matching_prefix(self):
        config = self.fixture()
        del config['proxy-groups'][0]['exclude-filter']
        changed = h.transform(config, [], P)
        self.assertTrue(changed['proxy-groups'][0]['exclude-filter'].startswith('a^|'))

    def test_javascript_override_matches_python_and_is_idempotent(self):
        cfg = self.fixture()
        code = h.render_override(['node (v6) | [A]+', 'missing-node'], P)
        runner = "const vm=require('node:vm');const x=JSON.parse(require('node:fs').readFileSync(0,'utf8'));const c=vm.createContext({});vm.runInContext(x.code,c);c.cfg=x.config;let once=vm.runInContext('main(cfg)',c);let twice=vm.runInContext('main(cfg)',c);process.stdout.write(JSON.stringify({once,twice}));"
        result = json.loads(subprocess.check_output([h.node_binary(), '-e', runner],
             input=json.dumps({'code': code, 'config': cfg}), text=True, encoding='utf-8'))
        expected = h.transform(cfg, ['node (v6) | [A]+', 'missing-node'], P)
        self.assertEqual(result['once'], expected)
        self.assertEqual(result['twice'], expected)

    def test_config_patch_preserves_all_other_sections(self):
        cfg = self.fixture()
        text = h.yaml_dump(cfg)
        updated = h.transform(cfg, ['日本'], P)
        changed = h.patch_config_blocks(text, updated['proxy-groups'], updated.get('proxy-providers'))
        self.assertEqual(h.yaml_load(changed), updated)
        # Re-patching when proxy-providers already exists also preserves everything.
        re_patched = h.patch_config_blocks(changed, updated['proxy-groups'], updated.get('proxy-providers'))
        self.assertEqual(h.yaml_load(re_patched), updated)

    def test_evaluate_health_reads_provider_history_before_inline_fallback(self):
        cfg = self.fixture()
        policy = dict(P, profile_id='p1')
        data = {'自动选择': {'all': ['日本']}, '日本': {'extra': {}}}
        pool = [{'name': '日本', 'extra': {policy['test_url']: {'history': history([False] * 3)}}}]
        state = {'nodes': {}}
        excluded, due = h.evaluate_health(cfg, data, state, policy, lambda _: False, pool_proxies=pool)
        self.assertEqual(excluded, {'日本'})
        self.assertEqual(due, 1)

    def test_apply_rules_uses_provider_hot_reload_without_config_reload(self):
        js_yaml = h.yaml_library()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / 'adaptive-auto-selection'
            (root / 'work').mkdir()
            (root / 'override').mkdir()
            home.mkdir()
            cfg = self.fixture()
            transformed = h.transform(cfg, [], P)
            (root / 'profile.yaml').write_text(h.yaml_dump({'current': 'p1'}), encoding='utf-8')
            (root / 'work/config.yaml').write_text(h.yaml_dump(transformed), encoding='utf-8')
            (root / 'work' / h.POOL_FILENAME).write_text(h.render_pool(transformed, []), encoding='utf-8')
            policy = dict(P, profile_id='p1')
            calls = []
            def fake_api(sock, path, method='GET', body=None, timeout=10):
                calls.append((method, path))
                return {}
            with mock.patch.object(h, 'APP', root), mock.patch.object(h, 'HOME_DIR', home), \
                 mock.patch.object(h, 'yaml_library', return_value=js_yaml), \
                 mock.patch.object(h, 'api', side_effect=fake_api), mock.patch.object(h, 'event'):
                live = {'自动选择': {'type': 'URLTest', 'fixed': '', 'now': '日本'}}
                summary = {}
                # Quarantine '日本': must hot-reload provider and reset unpinned group, NEVER PUT /configs!
                self.assertTrue(h.apply_rules({'日本'}, policy, 'pipe', live_proxies=live,
                                              live_pool=[{'name': 'node (v6) | [A]+'}, {'name': '日本'}],
                                              summary=summary))
                self.assertTrue(summary['pool_updated'])
                self.assertFalse(summary['config_reloaded'])
                self.assertEqual(calls, [
                    ('PUT', '/providers/proxies/' + h.POOL_PROVIDER),
                    ('DELETE', '/proxies/%E8%87%AA%E5%8A%A8%E9%80%89%E6%8B%A9'),
                ])
                pool_loaded = h.yaml_load((root / 'work' / h.POOL_FILENAME).read_text(encoding='utf-8'))
                self.assertEqual([p['name'] for p in pool_loaded['proxies']], ['node (v6) | [A]+'])

                # Steady state next cycle: zero API calls!
                calls.clear()
                self.assertTrue(h.apply_rules({'日本'}, policy, 'pipe', live_proxies=live,
                                              live_pool=[{'name': 'node (v6) | [A]+'}],
                                              summary=summary))
                self.assertFalse(summary['pool_updated'])
                self.assertFalse(summary['config_reloaded'])
                self.assertEqual(calls, [])

                # Subscription update adds a new node to work/config.yaml: hot-loaded via provider PUT!
                transformed['proxies'].append({'name': '新加坡新节点', 'type': 'ss'})
                (root / 'work/config.yaml').write_text(h.yaml_dump(transformed), encoding='utf-8')
                self.assertTrue(h.apply_rules({'日本'}, policy, 'pipe', live_proxies={},
                                              live_pool=[{'name': 'node (v6) | [A]+'}],
                                              summary=summary))
                self.assertTrue(summary['pool_updated'])
                self.assertFalse(summary['config_reloaded'])
                self.assertEqual(calls, [('PUT', '/providers/proxies/' + h.POOL_PROVIDER)])
                pool_loaded = h.yaml_load((root / 'work' / h.POOL_FILENAME).read_text(encoding='utf-8'))
                self.assertEqual([p['name'] for p in pool_loaded['proxies']], ['node (v6) | [A]+', '新加坡新节点'])

    def test_open_log_rotates_oversized_file(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'agent.log'
            log.write_text('x' * 200, encoding='utf-8')
            with h.open_log(log, max_bytes=100) as f:
                f.write('fresh\n')
            self.assertEqual(log.read_text(encoding='utf-8'), 'fresh\n')
            self.assertEqual((Path(td) / 'agent.log.1').read_text(encoding='utf-8'), 'x' * 200)


if __name__ == '__main__':
    unittest.main()
