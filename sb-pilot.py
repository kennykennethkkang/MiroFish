#!/usr/bin/env python3
"""Headless MiroFish run: seed files + goal -> graph -> simulation -> report.

usage: sb-pilot.py --goal "..." --out report.md [--agents 20] [--rounds 10] [--tier auto] seed1.md seed2.pdf
Starts its own backend on the picked model and stops it after; refuses when another backend holds --base.
With Switchboard Lab's Local only switch on (the default), every sim runs on the local tier and nothing reaches OpenRouter.
"""
import argparse, json, mimetypes, os, re, signal, socket, subprocess, sys, tempfile, time, uuid, urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
NET = os.path.join(HERE, 'net')  # sitecustomize: IPv4 first for the backend
PICKS = os.path.expanduser('~/.claude/switchboard/mirofish/picks.jsonl')
JEV = os.path.expanduser('~/.claude/skills/claude-x-jev/scripts/jev.py')
TESTING = os.environ.get('SB_TESTING_DIR', os.path.expanduser('~/.claude/switchboard/testing'))
def _real_home():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):  # Windows has no pwd
        return os.path.expanduser('~')


# the Local only switch: from the user record, never HOME or SB_TESTING_DIR, so a command cannot turn it off for itself
LAB = os.path.join(_real_home(), '.claude', 'switchboard', 'testing')
OR = 'https://openrouter.ai/api/v1'
# guess = minutes per sim until real runs replace it; paid runs only for --important sims with credit left, or --tier paid
TIERS = {
    # gemma-4 free models 429 from Google's shared pool on nearly every call (2026-11-27); nemotron answers with tools and JSON
    'free': {'url': OR, 'model': 'nvidia/nemotron-3.5-super-vl:free', 'key': 'OPENROUTER_API_KEY', 'paid': False, 'guess': 30},
    # qwen3 4b instruct: native tool calls (OASIS actions need them, gemma3 has none), no thinking channel, ~4 GB loaded
    'local': {'url': 'http://localhost:11434/v1', 'model': 'qwen3-mirofish', 'base': 'qwen3:4b-instruct-2507-q4_K_M', 'ctx': 16384,
              'key': None, 'paid': False, 'guess': 240},
    # Google AI Studio free key: tools and json_object pass (2026-12-01); its own daily cap, so it backs up the free tier
    'gemini': {'url': 'https://generativelanguage.googleapis.com/v1beta/openai/', 'model': 'gemini-3.5-flash-lite',
               'key': 'GEMINI_API_KEY', 'paid': False, 'guess': 60, 'auto': False},
    'paid': {'url': OR, 'model': 'qwen/qwen-plus', 'key': 'OPENROUTER_API_KEY', 'paid': True, 'guess': 20},
}


def history(path=PICKS):
    try:
        with open(path) as f:
            return [json.loads(l) for l in f if l.strip()]
    except FileNotFoundError:
        return []


MIN_CREDIT = 1.0  # dollars; a paid sim has cost about that


def pick(hist, important=False, credit=0.0, has_key=True, now=None, project=None):
    """Tiers to try, best first, learned from past runs: a tier that keeps failing drops out,
    a free tier that got a 429 in the last hour waits, and the faster $0 tier goes first.
    The free tier also sits out a project it built an empty graph for, until its next 6 runs push that one out.
    Paid credit only goes to an important sim, first in line, while credit is left."""
    now = now or time.time()
    paid_ok = important and credit >= MIN_CREDIT
    allowed = [n for n, t in TIERS.items() if t.get('auto', True) and (paid_ok or not t['paid']) and (has_key or not t['key'])]
    keep, benched = [], set()
    for name in allowed:
        # a swapped model starts fresh; rows without a model predate the field
        # Zep running out of credits is not the model's fault
        runs = [h for h in hist if h.get('tier') == name and h.get('model', TIERS[name]['model']) == TIERS[name]['model']
                and h.get('reason') != 'zep-credit'][-6:]
        if name == 'free' and any(h.get('reason') == 'no-entities' and h.get('project') == project for h in runs):
            benched.add(name)
            continue
        # seeds that name nobody look the same, so other projects do not hold it against the model
        runs = [h for h in runs if h.get('reason') != 'no-entities']
        oks = sum(1 for h in runs if h.get('ok'))
        if any(h.get('reason') == 'rate-limit' and now - stamp(h) < 3600 for h in runs):
            benched.add(name)
            continue
        if len(runs) >= 3 and (oks + 1) / (len(runs) + 2) < 0.5:
            continue
        mins = sorted(h['minutes'] for h in runs if h.get('ok') and h.get('minutes'))
        keep.append((not TIERS[name]['paid'], mins[len(mins) // 2] if mins else TIERS[name]['guess'], name))
    # every tier failing lately: try them all again rather than never run
    return [n for _, _, n in sorted(keep)] or [n for n in allowed if n not in benched] or ['local']


def credit_left(key, get=None):
    """Dollars left on the OpenRouter key: its own limit when one is set, else the account balance; 0 on any error."""
    def fetch(path):
        req = urllib.request.Request(OR + path, headers={'Authorization': f'Bearer {key}'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)['data']
    get = get or fetch
    try:
        k = get('/key')
        if k.get('limit_remaining') is not None:
            return float(k['limit_remaining'])
        c = get('/credits')
        return float(c['total_credits']) - float(c['total_usage'])
    except Exception:
        return 0.0


def stamp(row):
    try:
        return time.mktime(time.strptime(row['at'], '%Y-%m-%dT%H:%M:%S'))
    except (KeyError, ValueError):
        return 0.0


def reason(msg):
    m = str(msg).lower()
    if 'episode credits' in m: return 'zep-credit'
    if '429' in m or 'rate limit' in m or 'rate-limit' in m: return 'rate-limit'
    if '402' in m or 'insufficient credits' in m: return 'no-credit'
    if 'timed out' in m: return 'timeout'
    return 'error'


ZEP_SHORT = re.compile(r'The batch needs \d+ episode credits, but the account has \d+ episode credits remaining\.')


def short(msg):
    """Error text for picks.jsonl: Zep's own sentence, else head and tail (a traceback's last line says what failed)."""
    if m := ZEP_SHORT.search(msg): return m.group(0)
    return msg if len(msg) <= 300 else msg[:100] + ' ... ' + msg[-200:]


def weak(md):
    cjk = sum(1 for c in md if '\u4e00' <= c <= '\u9fff')
    return len(md) < 1500 or cjk > len(md) * 0.3


def record(row, path=PICKS):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(row) + '\n')


def local_only():
    """Switchboard Lab's "local models only" switch; on unless the Lab saved it off."""
    try:
        with open(os.path.join(LAB, 'profiles.json')) as f: return json.load(f).get('localOnly') is not False
    except (OSError, ValueError, AttributeError): return True


def profile(project):
    try:
        with open(os.path.join(TESTING, 'profiles.json')) as f: data = json.load(f)
    except (OSError, ValueError): return None
    profiles = data.get('profiles', []) if isinstance(data, dict) else []
    if not isinstance(profiles, list): return None
    return next((x for x in profiles if isinstance(x, dict) and x.get('project') == project), None) or next((x for x in profiles if isinstance(x, dict) and x.get('project') == '*'), None)


def project_name(run=subprocess.run):
    """Same default as crowd-ab: the git top level of the cwd, else the cwd."""
    try:
        top = run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=5)
        if top.returncode == 0 and top.stdout.strip(): return os.path.basename(top.stdout.strip())
    except (OSError, subprocess.SubprocessError): pass
    return os.path.basename(os.getcwd())


def test_run(row):
    os.makedirs(TESTING, exist_ok=True)
    with open(os.path.join(TESTING, 'runs.jsonl'), 'a') as f: f.write(json.dumps(row) + '\n')


SIMS = os.path.join(HERE, 'backend', 'uploads', 'simulations')


def spread_day(path, rounds):
    """Rounds start at midnight, so 10 one-hour rounds only reach 9 am and evening agents never act.
    A sim shorter than a day gets its rounds spread over 24 hours instead."""
    with open(path) as f:
        cfg = json.load(f)
    t = cfg.get('time_config')
    # the runner stops at max_rounds, so the window is rounds x minutes, whatever total hours says
    if not t or rounds < 1 or rounds * (t.get('minutes_per_round') or 60) >= 24 * 60:
        return
    t.update(total_simulation_hours=24, minutes_per_round=24 * 60 // rounds)
    try:
        with open(path + '.tmp', 'w') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(path + '.tmp', path)
    finally:
        if os.path.exists(path + '.tmp'): os.unlink(path + '.tmp')


def acted(sim_dir):
    """True when some agent did something after the seed posts of round 0."""
    for plat in ('twitter', 'reddit'):
        try:
            with open(os.path.join(sim_dir, plat, 'actions.jsonl')) as f:
                for line in f:
                    try: row = json.loads(line)
                    except ValueError: continue  # a line cut short when the runner was stopped
                    if isinstance(row, dict) and row.get('action_type') and (row.get('round') or 0) >= 1:
                        return True
        except FileNotFoundError:
            pass
    return False


class NoPeople(SystemExit):
    """Seeds problem, not a model problem: stop instead of trying the next tier."""


def people(sim_dir):
    with open(os.path.join(sim_dir, 'simulation_config.json')) as f:
        return [c.get('entity_name') or '?' for c in json.load(f).get('agent_configs') or []]


def listening(base):
    host, _, port = base.split('//', 1)[-1].partition(':')
    try:
        socket.create_connection((host, int(port.split('/')[0] or 80)), timeout=2).close()
        return True
    except OSError:
        return False


def ensure_local_model(t, run=subprocess.run):
    if run(['ollama', 'show', t['model']], capture_output=True).returncode == 0:
        return
    # 16k context: the 4096 default cuts ontology and profile prompts; /v1 cannot set num_ctx per request
    with tempfile.NamedTemporaryFile('w', suffix='.Modelfile', delete=False) as f:
        f.write(f"FROM {t['base']}\nPARAMETER num_ctx {t['ctx']}\n")
    try:
        run(['ollama', 'create', t['model'], '-f', f.name], check=True, capture_output=True)
    finally:
        os.unlink(f.name)


def ollama_slot(model, job, jev=JEV, **kw):
    """Waits in jev.py's Ollama queue so a sim and a local Jev run take turns instead of swapping models on
    every call; returns the held slot file, or None when the kit's jev.py is not installed."""
    if not os.path.exists(jev): return None
    import importlib.util
    spec = importlib.util.spec_from_file_location('jev', jev)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ollama_slot(model, job, say=lambda m: print(m, flush=True), **kw)


SWAP_MAX_GB = 4  # past this the Mac is already paging; a 4 to 6 GB model on top freezes every app (2026-11-29)
MEMORY_WAIT_MIN = 15


def low_memory(run=subprocess.run):
    """Why a local model should not load now, or None. Not macOS: sysctl gives nothing, so None."""
    def sysctl(name):
        try: return run(['sysctl', '-n', name], capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError): return ''
    level = sysctl('kern.memorystatus_vm_pressure_level')  # 1 normal, 2 warn, 4 critical
    if level in ('2', '4'):
        return f'macOS memory pressure is {"critical" if level == "4" else "high"}'
    m = re.search(r'used = ([\d.]+)M', sysctl('vm.swapusage'))
    if m and float(m[1]) / 1024 > SWAP_MAX_GB:
        return f'{float(m[1]) / 1024:.1f} GB of swap in use'
    return None


def wait_for_memory(minutes=MEMORY_WAIT_MIN, check=None, sleep=time.sleep):
    """None when memory is fine. Else waits while macOS reports memory pressure (swap alone eases too slowly
    to wait for), up to minutes, and returns why the local run should go lighter."""
    check = check or low_memory
    why, waited = check(), 0
    while why and 'pressure' in why and waited < minutes * 60:
        if not waited: print(f'{why}: waiting up to {minutes} min before loading the local model', flush=True)
        sleep(30)
        waited += 30
        why = check()
    if why: print(f'{why}: running the local model with one profile at a time instead of stopping', flush=True)
    return why


def api_key(name):
    """Env first, else the key Switchboard saved (Keychain service switchboard), as the gemini skill reads it."""
    if os.environ.get(name):
        return os.environ[name]
    r = subprocess.run(['security', 'find-generic-password', '-s', 'switchboard', '-a', name, '-w'], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ''


def start_backend(tier, base):
    t = TIERS[tier]
    if tier == 'local':
        ensure_local_model(t)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [NET, os.environ.get('PYTHONPATH')])), MIROFISH_SHELL_ENV='1', LLM_BASE_URL=t['url'], LLM_MODEL_NAME=t['model'],
               LLM_API_KEY=api_key(t['key']) if t['key'] else 'ollama', GRAPH_STORE=os.environ.get('GRAPH_STORE', 'local'))
    log = open(os.path.join(HERE, 'backend', 'logs', f'sb-pilot-{tier}.log'), 'a')
    proc = subprocess.Popen(['uv', 'run', 'python', 'run.py'], cwd=os.path.join(HERE, 'backend'),
                            env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        for _ in range(90):
            if listening(base):
                return proc
            if proc.poll() is not None:
                sys.exit(f'backend exited with code {proc.returncode}; see backend/logs/sb-pilot-{tier}.log')
            time.sleep(1)
        sys.exit('backend did not come up in 90 s')
    except BaseException:  # Ctrl-C included: the caller never gets proc, so stop it here
        stop_backend(proc)
        raise


def stop_backend(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass  # exited between the timeout and the kill
        proc.wait(timeout=10)
    except ProcessLookupError:
        pass


def call(base, method, path, body=None, files=None, fields=None, timeout=600):
    # MiroFish writes reports in the request's language and defaults to Chinese.
    headers, data = {'Accept-Language': 'en'}, None
    if files is not None:
        b = uuid.uuid4().hex
        parts = []
        for k, v in (fields or {}).items():
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for p in files:
            ct = mimetypes.guess_type(p)[0] or 'text/plain'
            head = f'--{b}\r\nContent-Disposition: form-data; name="files"; filename="{os.path.basename(p)}"\r\nContent-Type: {ct}\r\n\r\n'
            with open(p, 'rb') as f:
                parts.append(head.encode() + f.read() + b'\r\n')
        data = b''.join(parts) + f'--{b}--\r\n'.encode()
        headers['Content-Type'] = f'multipart/form-data; boundary={b}'
    elif body is not None:
        data = json.dumps(body).encode()
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f'{method} {path} -> {e.code}: {e.read().decode(errors="replace")[:500]}')
    except OSError as e:  # timeouts and refused connections, so the run is recorded and the next tier gets a turn
        sys.exit(f'{method} {path} -> {e}')
    if not res.get('success', True):
        sys.exit(f'{method} {path} failed: {res.get("error")}')
    return res.get('data', res)


def poll(label, fetch, done, deadline, every=5):
    while True:
        d = fetch()
        st = d.get('status') or d.get('runner_status')
        print(f'  {label}: {st} {d.get("progress", d.get("progress_percent", ""))} {d.get("message", "")}'[:160], flush=True)
        if st == 'failed':
            sys.exit(f'{label} failed: {d.get("error") or d.get("message")}')
        if done(d):
            return d
        if time.time() > deadline:
            sys.exit(f'{label} timed out')
        time.sleep(every)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('seeds', nargs='+')
    ap.add_argument('--goal', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--agents', type=int)
    ap.add_argument('--rounds', type=int)
    ap.add_argument('--project')
    ap.add_argument('--kind')
    ap.add_argument('--name', default='sb-pilot')
    ap.add_argument('--base', default=os.environ.get('MIROFISH_URL', 'http://localhost:5001'))
    ap.add_argument('--timeout', type=int, default=3600, help='seconds per stage')
    ap.add_argument('--tier', choices=['auto', *TIERS], default=None, help='model tier; auto learns from picks.jsonl')
    ap.add_argument('--important', metavar='WHY', help='a decision that needs the smarter paid model; spends OpenRouter credit if any is left')
    a = ap.parse_args()
    if os.path.isdir(a.out): a.out = os.path.join(a.out, 'report.md')  # Switchboard's Lab passes a folder
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    a.project = a.project or project_name()
    prof = profile(a.project)
    miro = (prof or {}).get('mirofish', {})
    if local_only():
        if a.tier not in (None, 'auto', 'local'):
            sys.exit(f"Local only is on in Switchboard's Lab, so --tier {a.tier} is off; run without --tier, or turn Local only off in Lab")
        if a.important:
            print('Local only is on: --important spends no OpenRouter credit, so this runs on the local model', flush=True)
        a.tier, a.important = 'local', None
    # command line first, then the saved profile, then auto
    a.tier = a.tier or (miro['tier'] if miro.get('on') and miro.get('tier') in ('auto', 'free', 'local') else None) or 'auto'
    a.agents = a.agents if a.agents is not None else miro.get('agents', 20)
    a.rounds = a.rounds if a.rounds is not None else miro.get('rounds', 10)
    if miro.get('people') and not any('people' in os.path.basename(s).lower() for s in a.seeds):
        people_seed = os.path.join(os.path.dirname(os.path.abspath(a.out)), 'people-profile.md')
        with open(people_seed, 'w') as f: f.write(miro['people'] if isinstance(miro['people'], str) else json.dumps(miro['people'], ensure_ascii=False, indent=2))
        a.seeds.append(people_seed)
    base = a.base.rstrip('/')
    if listening(base):
        # its model comes from the env file (maybe paid qwen-plus), so sb-pilot cannot pick a tier for it
        sys.exit(f'a MiroFish backend already runs on {base}; stop it so sb-pilot can start one on the picked model')
    if a.tier == 'paid' and not a.important:
        sys.exit('--tier paid spends OpenRouter credit: add --important "<why>"')
    key = os.environ.get('OPENROUTER_API_KEY', '')
    credit = credit_left(key) if a.important and key else 0.0
    tiers = [a.tier] if a.tier != 'auto' else pick(history(), bool(a.important), credit, bool(key), project=a.project)
    if a.tier == 'paid' and credit < MIN_CREDIT:
        sys.exit(f'--tier paid needs at least ${MIN_CREDIT:.2f} of OpenRouter credit; ${credit:.2f} left')
    # a busy Mac tries a $0 cloud tier first when auto has one; a local run waits or goes lighter, never stops
    if a.tier == 'auto' and len(tiers) > 1 and 'local' in tiers and (why := low_memory()):
        print(f'local tier moved last: {why}', flush=True)
        tiers = [t for t in tiers if t != 'local'] + ['local']
    if a.important and 'paid' not in tiers:
        print(f'important, but paid is out (credit left ${credit:.2f}); using $0 models', flush=True)
    for tier in tiers[:2]:
        print(f'model tier: {tier} ({TIERS[tier]["model"]})', flush=True)
        t0, proc, slot = time.time(), None, None
        row = {'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'tier': tier, 'model': TIERS[tier]['model'], 'project': a.project, 'goal': a.goal[:80],
               **({'important': a.important[:120]} if a.important else {})}
        try:
            if tier == 'local': slot = ollama_slot(TIERS[tier]['model'], f'MiroFish sim ({a.goal[:40]})')
            a.light = tier == 'local' and bool(wait_for_memory())
            proc = start_backend(tier, base)
            md, sim = run(a, base)
            row.update(ok=not weak(md) and acted(os.path.join(SIMS, sim)), minutes=round((time.time() - t0) / 60, 1))
            if not row['ok']: row['reason'] = 'weak-report' if weak(md) else 'empty-sim'
        except NoPeople:
            raise
        except (SystemExit, Exception) as e:
            if '没有找到符合条件的实体' in str(e):  # no graph entity became a person
                record({**row, 'ok': False, 'minutes': round((time.time() - t0) / 60, 1), 'reason': 'no-entities', 'error': short(str(e))})
                raise NoPeople('no people in the seeds: add a people file (the graph has nobody in it)') from None
            # anything else (ollama create, Popen) still counts as this tier failing
            row.update(ok=False, minutes=round((time.time() - t0) / 60, 1), reason=reason(e), error=short(str(e)))
        finally:
            try:
                if proc: stop_backend(proc)
            except Exception as e:  # never lose the row or the run's own error to cleanup
                print(f'backend stop failed: {e}', flush=True)
            if tier == 'local':  # free the RAM now, not after keep-alive
                try: subprocess.run(['ollama', 'stop', TIERS[tier]['model']], capture_output=True, timeout=30)
                except (OSError, subprocess.SubprocessError): pass
                if slot and os.path.exists(slot): os.remove(slot)
        record(row)
        if row['ok']:
            test_run({'id': sim, 'at': int(time.time() * 1000), 'tool': 'mirofish', 'project': a.project, 'kind': a.kind, 'goal': a.goal, 'labels': [], 'n': a.agents})
            return
        print(f'{tier} failed ({row["reason"]}): {row.get("error", "")}', flush=True)
        if row['reason'] == 'zep-credit':  # the graph store is shared by every tier, so the next one fails the same way
            sys.exit('MiroFish keeps its graph in Zep Cloud, and Zep is out of episode credits: ' + row['error']
                     + ' Do not retry or switch tiers; decide on crowd-ab alone and top up or wait for the monthly reset at https://app.getzep.com')
    sys.exit('every tier tried failed; see ' + PICKS)


def run(a, base):
    T = lambda: time.time() + a.timeout

    print('1/6 upload + ontology')
    # ponytail: the API has no agent cap; agents come from graph entities, so the count is a prompt hint
    # one long synchronous call: about 10+ minutes on a local model
    proj = call(base, 'POST', '/api/graph/ontology/generate', timeout=a.timeout, files=a.seeds, fields={
        'simulation_requirement': a.goal,
        'project_name': a.name,
        'additional_context': f'Keep the simulation small: about {a.agents} agents.',
    })
    pid = proj['project_id']

    print('2/6 build graph', pid)
    # Zep bills one credit per started 350 bytes of each chunk: the default 500 + 50 overlap paid 2 per chunk.
    # 330 chars leaves room for a few multibyte characters.
    # shortcut: the backend splits by characters, so CJK seeds still pay ~3 credits a chunk; split by bytes if CJK seeds become common
    task = call(base, 'POST', '/api/graph/build', {'project_id': pid, 'chunk_size': 330, 'chunk_overlap': 0})['task_id']
    graph = poll('graph', lambda: call(base, 'GET', f'/api/graph/task/{task}'),
                 lambda d: d['status'] == 'completed', T())['result']['graph_id']

    print('3/6 create simulation', graph)
    sim = call(base, 'POST', '/api/simulation/create', {'project_id': pid, 'graph_id': graph})['simulation_id']

    print('4/6 prepare', sim)
    prep = call(base, 'POST', '/api/simulation/prepare', {'simulation_id': sim, **({'parallel_profile_count': 1} if getattr(a, 'light', False) else {})})
    if not prep.get('already_prepared'):
        poll('prepare', lambda: call(base, 'POST', '/api/simulation/prepare/status',
                                     {'task_id': prep.get('task_id'), 'simulation_id': sim}),
             lambda d: d.get('already_prepared') or d.get('status') in ('completed', 'ready'), T())

    # MiroFish makes one agent per graph entity; seeds without a people file give only the products (sim_b3827e2ebd6e: 3)
    names = people(os.path.join(SIMS, sim))
    if len(names) < 5:
        raise NoPeople(f'no people in the seeds: add a people file ({len(names)} agents: {", ".join(names)})')
    spread_day(os.path.join(SIMS, sim, 'simulation_config.json'), a.rounds)
    print('5/6 run', a.rounds, 'rounds')
    call(base, 'POST', '/api/simulation/start', {'simulation_id': sim, 'max_rounds': a.rounds})
    poll('run', lambda: call(base, 'GET', f'/api/simulation/{sim}/run-status'),
         # The runner idles afterwards for interviews, so both platforms done counts as done.
         lambda d: d.get('runner_status') in ('completed', 'stopped')
         or (d.get('twitter_completed') and d.get('reddit_completed')), T(), every=10)

    print('6/6 report')
    # The backend 409s report/generate while the runner is active, and the runner idles after the last round.
    try: call(base, 'POST', '/api/simulation/stop', {'simulation_id': sim})
    except SystemExit as e: print('stop failed:', e)
    for _ in range(60):
        st = call(base, 'GET', f'/api/simulation/{sim}/run-status').get('runner_status')
        if st in ('completed', 'stopped'): break
        time.sleep(5)
    rep = call(base, 'POST', '/api/report/generate', {'simulation_id': sim})
    poll('report', lambda: call(base, 'POST', '/api/report/generate/status',
                                {'task_id': rep.get('task_id'), 'simulation_id': sim}),
         lambda d: d.get('status') == 'completed', T(), every=10)
    md = call(base, 'GET', f'/api/report/by-simulation/{sim}').get('markdown_content', '')
    with open(a.out, 'w') as f:
        f.write(md)
    print(f'saved {len(md)} chars to {a.out} (project {pid}, simulation {sim})')
    if not acted(os.path.join(SIMS, sim)):
        print('no agent acted after round 0; the report rests on seed text only', flush=True)
    return md, sim


if __name__ == '__main__':
    main()
