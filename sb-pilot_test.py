import importlib.util, json, os, tempfile, unittest

spec = importlib.util.spec_from_file_location('sb_pilot', os.path.join(os.path.dirname(__file__), 'sb-pilot.py'))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def runs(tier, oks, minutes=10, at='2026-11-01T10:00:00', why=None):
    return [{'tier': tier, 'ok': ok, 'minutes': minutes, 'at': at, **({'reason': why} if why and not ok else {})} for ok in oks]


ZEP = ("graph failed: Traceback ... zep_cloud.errors.forbidden_error.ForbiddenError: headers: {...}, status_code: 403, body: "
       "message='forbidden: The batch needs 41 episode credits, but the account has 37 episode credits remaining. Split the batch "
       "into smaller batches or upgrade the plan.' ... RuntimeError: Zep batch 92f5 processing is unconfirmed")


class Pick(unittest.TestCase):
    def test_corrupt_profile_shapes_are_ignored(self):
        for value in ([], {'profiles': {}}):
            with tempfile.TemporaryDirectory() as d:
                p.TESTING = d
                with open(os.path.join(d, 'profiles.json'), 'w') as f: json.dump(value, f)
                self.assertIsNone(p.profile('App'))

    def test_project_profile_and_run_log(self):
        with tempfile.TemporaryDirectory() as d:
            p.TESTING = d
            with open(os.path.join(d, 'profiles.json'), 'w') as f:
                json.dump({'profiles': [{'project': '*', 'mirofish': {'agents': 9}}, {'project': 'App', 'mirofish': {'agents': 12}}]}, f)
            self.assertEqual(p.profile('App')['mirofish']['agents'], 12)
            self.assertEqual(p.profile('Other')['mirofish']['agents'], 9)
            p.test_run({'id': 'sim1', 'tool': 'mirofish'})
            with open(os.path.join(d, 'runs.jsonl')) as f: self.assertEqual(json.loads(f.readline())['id'], 'sim1')

    def test_project_name_is_the_git_top_level_else_the_cwd(self):
        class R:
            def __init__(self, code, out): self.returncode, self.stdout = code, out
        self.assertEqual(p.project_name(lambda *a, **k: R(0, '/x/Switchboard\n')), 'Switchboard')
        self.assertEqual(p.project_name(lambda *a, **k: R(128, '')), os.path.basename(os.getcwd()))

    def test_no_history_uses_guesses_and_skips_paid(self):
        self.assertEqual(p.pick([]), ['free', 'local'])

    def test_routine_sim_never_pays_even_with_credit(self):
        self.assertEqual(p.pick([], important=False, credit=50), ['free', 'local'])

    def test_important_sim_with_credit_goes_paid_first(self):
        self.assertEqual(p.pick([], important=True, credit=5), ['paid', 'free', 'local'])

    def test_important_sim_without_credit_stays_free(self):
        self.assertEqual(p.pick([], important=True, credit=0.4), ['free', 'local'])

    def test_failing_paid_tier_drops_out_for_important_sims(self):
        self.assertEqual(p.pick(runs('paid', [False] * 3), important=True, credit=5), ['free', 'local'])

    def test_no_key_leaves_local(self):
        self.assertEqual(p.pick([], important=True, credit=5, has_key=False), ['local'])

    def test_failing_tier_drops_out(self):
        self.assertEqual(p.pick(runs('free', [False, False, False])), ['local'])

    def test_rate_limit_waits_an_hour(self):
        h = runs('free', [False], at='2026-11-27T08:00:00', why='rate-limit')
        t = p.stamp(h[0])
        self.assertEqual(p.pick(h, now=t + 1800), ['local'])
        self.assertEqual(p.pick(h, now=t + 3700), ['free', 'local'])

    def test_faster_free_tier_learned_first(self):
        h = runs('free', [True, True], minutes=90) + runs('local', [True, True], minutes=40)
        self.assertEqual(p.pick(h), ['local', 'free'])

    def test_fallback_keeps_rate_limited_tier_benched(self):
        h = runs('free', [False], at='2026-11-27T08:00:00', why='rate-limit') + runs('local', [False] * 3)
        self.assertEqual(p.pick(h, now=p.stamp(h[0]) + 60), ['local'])

    def test_rate_limited_failing_tier_stays_benched(self):
        h = runs('free', [False] * 3, at='2026-11-27T08:00:00', why='rate-limit') + runs('local', [False] * 3)
        self.assertEqual(p.pick(h, now=p.stamp(h[0]) + 60), ['local'])

    def test_runs_of_a_replaced_model_do_not_count(self):
        h = [dict(r, model='old/model') for r in runs('free', [False] * 3)]
        self.assertEqual(p.pick(h), ['free', 'local'])

    def test_free_tier_waits_out_a_project_it_built_an_empty_graph_for(self):
        h = [dict(r, project='App') for r in runs('free', [False], why='no-entities')]
        self.assertEqual(p.pick(h, project='App'), ['local'])
        self.assertEqual(p.pick(h, project='Other'), ['free', 'local'])
        self.assertEqual(p.pick(h + runs('local', [False] * 3), project='App'), ['local'])
        self.assertEqual(p.pick(h + runs('free', [True] * 6), project='App'), ['free', 'local'])

    def test_local_is_left_when_every_tier_is_benched(self):
        h = [dict(r, project='App') for r in runs('free', [False], why='no-entities')] + runs('local', [False], why='rate-limit')
        self.assertEqual(p.pick(h, now=p.stamp(h[1]) + 60, project='App'), ['local'])

    def test_empty_graphs_do_not_count_against_the_model(self):
        h = [dict(r, project='App') for t in ('free', 'local') for r in runs(t, [False] * 3, why='no-entities')]
        self.assertEqual(p.pick(h, project='Other'), ['free', 'local'])
        self.assertEqual(p.pick(h, project='App'), ['local'])

    def test_all_failing_tries_all_again(self):
        h = runs('free', [False] * 3) + runs('local', [False] * 3)
        self.assertEqual(p.pick(h), ['free', 'local'])


class Gemini(unittest.TestCase):
    def test_explicit_only_and_env_key_wins(self):
        self.assertNotIn('gemini', p.pick([], has_key=True))
        os.environ['SB_TEST_KEY'] = 'from-env'
        try:
            self.assertEqual(p.api_key('SB_TEST_KEY'), 'from-env')
        finally:
            del os.environ['SB_TEST_KEY']


class Credit(unittest.TestCase):
    def test_key_limit_wins(self):
        self.assertEqual(p.credit_left('k', lambda path: {'limit_remaining': 7.5}), 7.5)

    def test_account_balance_when_no_key_limit(self):
        data = {'/key': {'limit_remaining': None}, '/credits': {'total_credits': 70, 'total_usage': 70.22}}
        self.assertAlmostEqual(p.credit_left('k', data.get), -0.22)

    def test_error_counts_as_no_credit(self):
        def boom(path): raise OSError('offline')
        self.assertEqual(p.credit_left('k', boom), 0.0)


class Signals(unittest.TestCase):
    def test_reason(self):
        self.assertEqual(p.reason('POST /x -> 429: Rate limit exceeded'), 'rate-limit')
        self.assertEqual(p.reason('HTTP 402 Insufficient credits'), 'no-credit')
        self.assertEqual(p.reason('POST /x -> timed out'), 'timeout')
        self.assertEqual(p.reason('graph failed'), 'error')
        self.assertEqual(p.reason(ZEP), 'zep-credit')

    def test_short_error_keeps_the_zep_sentence_and_the_traceback_tail(self):
        self.assertEqual(p.short(ZEP), 'The batch needs 41 episode credits, but the account has 37 episode credits remaining.')
        tb = 'graph failed: Traceback ' + 'x' * 500 + ' RuntimeError: boom'
        self.assertTrue(p.short(tb).startswith('graph failed') and p.short(tb).endswith('RuntimeError: boom'))
        self.assertEqual(p.short('short one'), 'short one')

    def test_zep_running_dry_does_not_bench_the_model(self):
        self.assertIn('free', p.pick(runs('free', [False] * 6, why='zep-credit'), now=1e10))

    def test_ipv4_first(self):
        spec = importlib.util.spec_from_file_location('v4', os.path.join(os.path.dirname(__file__), 'net', 'sitecustomize.py'))
        m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
        real, m._gai = m._gai, lambda *a, **k: [(m.socket.AF_INET6, 1, 6, '', ('::1', 443)), (m.socket.AF_INET, 1, 6, '', ('1.2.3.4', 443))]
        try: self.assertEqual([i[0] for i in m.socket.getaddrinfo('x', 443)], [m.socket.AF_INET, m.socket.AF_INET6])
        finally: m._gai = real

    def test_network_error_exits_with_message(self):
        with self.assertRaises(SystemExit) as e:
            p.call('http://127.0.0.1:9', 'GET', '/x', timeout=2)
        self.assertIn('/x ->', str(e.exception))

    def test_weak_report(self):
        self.assertTrue(p.weak('short'))
        self.assertTrue(p.weak('\u6a21' * 2000))
        self.assertFalse(p.weak('word ' * 400))

    def test_record_round_trip(self):
        f = os.path.join(tempfile.mkdtemp(), 'sub', 'picks.jsonl')
        p.record({'tier': 'local', 'ok': True}, f)
        self.assertEqual(p.history(f), [{'tier': 'local', 'ok': True}])
        self.assertEqual(p.history(f + '.missing'), [])


class People(unittest.TestCase):
    def sim(self, names):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, 'simulation_config.json'), 'w') as f:
            json.dump({'agent_configs': [{'agent_id': i, 'entity_name': n} for i, n in enumerate(names)]}, f)
        return d

    def test_reads_agent_names(self):
        self.assertEqual(p.people(self.sim(['Switchboard', 'Claude', 'Codex'])), ['Switchboard', 'Claude', 'Codex'])
        self.assertEqual(p.people(self.sim([])), [])

    def test_no_people_stops_without_trying_the_next_tier(self):
        import sys, unittest.mock as um
        calls, rows = [], []
        def run(a, base):
            calls.append(a.tier)
            raise p.NoPeople('no people in the seeds: add a people file (3 agents: A, B, C)')
        with um.patch.object(p, 'listening', return_value=False), um.patch.object(p, 'start_backend', return_value=None), \
             um.patch.object(p, 'run', run), um.patch.object(p, 'record', rows.append), um.patch.object(p, 'low_memory', return_value=None), \
             um.patch.object(p, 'history', return_value=[]), um.patch.dict(os.environ, {'OPENROUTER_API_KEY': 'x'}), \
             um.patch.object(sys, 'argv', ['sb-pilot.py', '--goal', 'g', '--out', '/dev/null', 'seed.md']):
            with self.assertRaises(p.NoPeople) as e:
                p.main()
        self.assertIn('no people in the seeds', str(e.exception))
        self.assertEqual((len(calls), rows), (1, []))


    def test_an_empty_graph_moves_the_next_auto_run_off_the_free_tier(self):
        import sys, unittest.mock as um
        calls, rows = [], []
        def run(a, base):
            raise SystemExit('prepare failed: 没有找到符合条件的实体，请检查图谱是否正确构建')
        with um.patch.object(p, 'local_only', return_value=False), um.patch.object(p, 'profile', return_value=None), \
             um.patch.object(p, 'listening', return_value=False), um.patch.object(p, 'start_backend', lambda tier, base: calls.append(tier)), \
             um.patch.object(p, 'ollama_slot', return_value=None), um.patch.object(p.subprocess, 'run'), \
             um.patch.object(p, 'run', run), um.patch.object(p, 'record', rows.append), um.patch.object(p, 'low_memory', return_value=None), \
             um.patch.object(p, 'history', lambda: rows), um.patch.dict(os.environ, {'OPENROUTER_API_KEY': 'x'}), \
             um.patch.object(sys, 'argv', ['sb-pilot.py', '--goal', 'g', '--out', '/dev/null', '--project', 'App', 'seed.md']):
            for _ in range(2):
                with self.assertRaises(p.NoPeople): p.main()
        self.assertEqual(calls, ['free', 'local'])
        self.assertEqual([(r['project'], r['ok'], r['reason']) for r in rows], [('App', False, 'no-entities')] * 2)


class LocalOnly(unittest.TestCase):
    def test_switch_is_on_unless_lab_saved_it_off(self):
        import unittest.mock as um
        d = tempfile.mkdtemp()
        with um.patch.object(p, 'LAB', d):
            self.assertTrue(p.local_only())
            with open(os.path.join(d, 'profiles.json'), 'w') as f: json.dump({'localOnly': False, 'profiles': []}, f)
            self.assertFalse(p.local_only())

    def main(self, *argv, stop=None):
        import sys, unittest.mock as um
        tiers, credit = [], []
        def run(a, base):
            tiers.append(a.tier)
            self.ran = a
            raise stop or p.NoPeople('stop here')
        with um.patch.object(p, 'local_only', return_value=True), um.patch.object(p, 'listening', return_value=False), \
             um.patch.object(p, 'start_backend', return_value=None), um.patch.object(p, 'run', run), um.patch.object(p, 'record', lambda r: None), \
             um.patch.object(p, 'low_memory', return_value=None), um.patch.object(p, 'credit_left', lambda *a: credit.append(a) or 9.0), \
             um.patch.object(p, 'history', return_value=[]), um.patch.dict(os.environ, {'OPENROUTER_API_KEY': 'x'}), \
             um.patch.object(sys, 'argv', ['sb-pilot.py', '--goal', 'g', '--out', '/dev/null', *argv, 'seed.md']):
            with self.assertRaises(SystemExit) as e:
                p.main()
        return tiers, credit, str(e.exception)

    def test_local_only_runs_the_local_tier_and_never_checks_credit(self):
        self.assertEqual(self.main('--important', 'big call')[:2], (['local'], []))
        self.assertEqual(self.main()[:2], (['local'], []))

    def test_out_may_be_a_folder(self):
        import unittest.mock as um
        with tempfile.TemporaryDirectory() as d, um.patch.object(p, 'profile', return_value={'mirofish': {'people': 'Ana, 30'}}):
            self.main('--out', d)
            self.assertEqual(self.ran.out, os.path.join(d, 'report.md'))
            self.main('--out', os.path.join(d, 'new', 'sim.md'))
            self.assertEqual(self.ran.out, os.path.join(d, 'new', 'sim.md'))
            self.assertFalse(os.path.exists(self.ran.out))
            with open(self.ran.seeds[-1]) as f: self.assertEqual(f.read(), 'Ana, 30')
        with tempfile.TemporaryDirectory() as d, um.patch.object(p, 'profile', return_value=None):
            self.main('--out', os.path.join(d, 'new', 'sim.md'))
            self.assertTrue(os.path.isdir(os.path.join(d, 'new')))

    def test_a_graph_with_nobody_in_it_stops_the_run(self):
        # the backend's own words, simulation_manager.py
        tiers, _, msg = self.main(stop=SystemExit('prepare failed: 没有找到符合条件的实体，请检查图谱是否正确构建'))
        self.assertEqual(tiers, ['local'])
        self.assertIn('no people in the seeds', msg)

    def test_local_only_refuses_a_cloud_tier(self):
        tiers, _, msg = self.main('--tier', 'free')
        self.assertEqual(tiers, [])
        self.assertIn('Local only is on', msg)


class OllamaQueue(unittest.TestCase):
    def test_no_kit_jev_means_no_queue(self):
        self.assertIsNone(p.ollama_slot('qwen3-mirofish', 'MiroFish sim', jev='/nonexistent/jev.py'))

    @unittest.skipUnless(os.path.exists(p.JEV), 'kit jev.py not installed')
    def test_sim_waits_for_a_jev_run_on_another_model(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as d:
            jev = os.path.join(d, f'{os.getppid()}.json')
            with open(jev, 'w') as f: json.dump({'pid': os.getppid(), 'model': 'qwen3:4b', 'job': 'Jev ask'}, f)
            out = io.StringIO()
            with redirect_stdout(out):
                slot = p.ollama_slot('qwen3-mirofish', 'MiroFish sim', folder=d, sleep=lambda s: os.remove(jev))
            self.assertIn('waiting for Ollama: Jev ask', out.getvalue())
            with open(slot) as f: self.assertEqual(json.load(f)['model'], 'qwen3-mirofish')


class MemoryWait(unittest.TestCase):
    def test_fine_memory_goes_at_once(self):
        self.assertIsNone(p.wait_for_memory(15, lambda: None, lambda s: self.fail('slept')))

    def test_swap_alone_goes_lighter_without_waiting(self):
        self.assertEqual(p.wait_for_memory(15, lambda: '11.2 GB of swap in use', lambda s: self.fail('slept')), '11.2 GB of swap in use')

    def test_pressure_waits_until_it_eases(self):
        seq, slept = ['macOS memory pressure is high', 'macOS memory pressure is high', None], []
        self.assertIsNone(p.wait_for_memory(15, lambda: seq.pop(0), slept.append))
        self.assertEqual(slept, [30, 30])

    def test_pressure_that_stays_goes_lighter_after_the_wait(self):
        slept = []
        self.assertIn('pressure', p.wait_for_memory(2, lambda: 'macOS memory pressure is high', slept.append))
        self.assertEqual(len(slept), 4)


class LocalModel(unittest.TestCase):
    def fake(self, exists):
        seen = []
        def run(cmd, **kw):
            if cmd[1] == 'create':
                with open(cmd[-1]) as f: seen.append((cmd, f.read()))
            else:
                seen.append((cmd, None))
            return type('R', (), {'returncode': 0 if exists or cmd[1] != 'show' else 1})()
        return seen, run

    def test_modelfile_comes_from_the_tier(self):
        seen, run = self.fake(exists=False)
        p.ensure_local_model(p.TIERS['local'], run)
        self.assertEqual(seen[-1][0][:3], ['ollama', 'create', 'qwen3-mirofish'])
        self.assertEqual(seen[-1][1], 'FROM qwen3:4b-instruct-2507-q4_K_M\nPARAMETER num_ctx 16384\n')

    def test_existing_model_is_kept(self):
        seen, run = self.fake(exists=True)
        p.ensure_local_model(p.TIERS['local'], run)
        self.assertEqual([c[0][1] for c in seen], ['show'])


class LowMemory(unittest.TestCase):
    def fake(self, level='1', swap='total = 12288.00M  used = 1024.00M  free = 11264.00M'):
        out = {'kern.memorystatus_vm_pressure_level': level, 'vm.swapusage': swap}
        return lambda cmd, **kw: type('R', (), {'stdout': out[cmd[2]] + '\n'})()

    def test_calm_mac_allows_local(self):
        self.assertIsNone(p.low_memory(self.fake()))

    def test_pressure_warn_and_critical_block(self):
        self.assertIn('high', p.low_memory(self.fake(level='2')))
        self.assertIn('critical', p.low_memory(self.fake(level='4')))

    def test_heavy_swap_blocks(self):
        self.assertEqual(p.low_memory(self.fake(swap='total = 20480.00M  used = 19037.19M  free = 1442.81M')), '18.6 GB of swap in use')

    def test_no_sysctl_allows_local(self):
        def run(cmd, **kw): raise FileNotFoundError(cmd[0])
        self.assertIsNone(p.low_memory(run))


class SimClock(unittest.TestCase):
    def config(self, hours=72, mpr=60):
        f = os.path.join(tempfile.mkdtemp(), 'simulation_config.json')
        with open(f, 'w') as fh: json.dump({'time_config': {'total_simulation_hours': hours, 'minutes_per_round': mpr}, 'x': 1}, fh)
        return f

    def read(self, f):
        with open(f) as fh: return json.load(fh)

    def test_short_sim_spreads_over_one_day(self):
        for rounds in (10, 7, 12):
            f = self.config()
            p.spread_day(f, rounds)
            t = self.read(f)['time_config']
            self.assertEqual(t['total_simulation_hours'], 24)
            self.assertEqual(24 * 60 // t['minutes_per_round'], rounds)
        self.assertEqual(self.read(f)['x'], 1)

    def test_sim_that_already_covers_a_day_is_kept(self):
        f = self.config(72, 60)
        p.spread_day(f, 72)
        self.assertEqual(self.read(f)['time_config'], {'total_simulation_hours': 72, 'minutes_per_round': 60})

    def test_config_without_time_or_with_zero_minutes(self):
        f = os.path.join(tempfile.mkdtemp(), 'c.json')
        with open(f, 'w') as fh: json.dump({}, fh)
        p.spread_day(f, 10)
        self.assertEqual(self.read(f), {})
        f = self.config()
        p.spread_day(f, 0)
        self.assertEqual(self.read(f)['time_config']['minutes_per_round'], 60)
        f = self.config(72, 0)
        p.spread_day(f, 10)
        self.assertEqual(self.read(f)['time_config']['minutes_per_round'], 144)

    def test_acted_skips_a_cut_line(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, 'reddit'))
        with open(os.path.join(d, 'reddit', 'actions.jsonl'), 'w') as fh:
            fh.write('{"round": 2, "action_type": "LIKE_POST"}\n{"round": 3, "act')
        self.assertTrue(p.acted(d))

    def test_acted_needs_an_agent_action_after_the_seed_posts(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, 'twitter'))
        rows = [{'round': 0, 'action_type': 'CREATE_POST'}, {'round': 1}, {'round': 2}]
        with open(os.path.join(d, 'twitter', 'actions.jsonl'), 'w') as fh: fh.write('\n'.join(json.dumps(r) for r in rows))
        self.assertFalse(p.acted(d))
        with open(os.path.join(d, 'twitter', 'actions.jsonl'), 'a') as fh: fh.write('\n' + json.dumps({'round': 3, 'action_type': 'LIKE_POST'}) + '\n')
        self.assertTrue(p.acted(d))
        self.assertFalse(p.acted(os.path.join(d, 'missing')))


class Backend(unittest.TestCase):
    def test_stop_survives_a_group_gone_before_sigkill(self):
        import subprocess, unittest.mock as um
        class Proc:
            pid, waits = 4242, 0
            def wait(self, timeout):
                self.waits += 1
                if self.waits == 1: raise subprocess.TimeoutExpired('x', timeout)
        def killpg(pid, sig):
            if sig == p.signal.SIGKILL: raise ProcessLookupError
        with um.patch.object(p.os, 'killpg', killpg):
            p.stop_backend(Proc())

    def test_stop_kills_a_child_that_ignores_sigterm(self):
        import subprocess, sys
        proc = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(120)'],
                                stdout=subprocess.PIPE, start_new_session=True)
        proc.stdout.readline()
        p.stop_backend(proc)
        proc.stdout.close()
        self.assertIsNotNone(proc.poll())


if __name__ == '__main__':
    unittest.main()
