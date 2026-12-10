"""Claude Code token usage report.

  report.py scan                     read the transcripts into the ledger, print what is known
  report.py build [CONFIG] [--out F] [--force]   write the HTML report (default config: config.json in the state folder)
  report.py shots FILE [DIR]         screenshots (desktop, phone) and a test of the currency switch

Standard library only. Only `build` goes online, for the ECB rates, and only if the config has no "fx".
"""
import collections, datetime as dt, glob, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
ASSETS = os.path.join(SKILL, 'assets')
CLAUDE = os.path.normpath(os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude'))
# Outside the skill, because a plugin's folder is replaced by every update.
STATE = os.environ.get('TOKEN_USAGE_STATE') or os.path.join(CLAUDE, 'token-usage-report')
ROOT = os.path.join(CLAUDE, 'projects')
CHROME = next((c for c in (os.environ.get('CHROME'), r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                           '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                           shutil.which('google-chrome'), shutil.which('chromium')) if c and os.path.exists(c)), None)
UTC = dt.timezone.utc
N = 10  # per group: input, cache write, cache read, output, responses, then US$ for input, write, read, output, searches


def jload(p):
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def parse(t):
    d = dt.datetime.fromisoformat(t.replace('Z', '+00:00'))
    return d if d.tzinfo else d.astimezone()  # no offset: this PC's local time


def iso(d):
    return d.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


# ---------- ledger: one row per response, so totals outlive the transcript cleanup

def ledger():
    os.makedirs(STATE, exist_ok=True)
    db = sqlite3.connect(os.path.join(STATE, 'ledger.sqlite'))
    db.executescript('''
      CREATE TABLE IF NOT EXISTS r(id TEXT PRIMARY KEY, t TEXT, model TEXT, folder TEXT, session TEXT, sub INT,
        inp INT, cw INT, cw1h INT, cr INT, out INT, fast INT, us INT, searches INT);
      CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INT, mtime REAL);
      CREATE TABLE IF NOT EXISTS gaps(a TEXT, b TEXT);
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);''')
    return db


def cleanup_days():
    try:
        return int(jload(os.path.join(CLAUDE, 'settings.json')).get('cleanupPeriodDays') or 30)
    except (OSError, ValueError):
        return 30


def scan(db):
    now = dt.datetime.now(UTC)
    known = {p: (s, m) for p, s, m in db.execute('SELECT * FROM files')}
    files = bad = 0
    for p in sorted(glob.glob(ROOT + '/**/*.jsonl', recursive=True)):
        try:
            st = os.stat(p)
            if known.get(p) == (st.st_size, st.st_mtime):
                continue
            rel = os.path.relpath(p, ROOT).split(os.sep)
            sub = int('subagents' in rel or rel[-1].startswith('agent-'))
            rows = []
            with open(p, encoding='utf-8', errors='replace') as f:
                for line in f:
                    if '"usage"' not in line or '"assistant"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:  # a line still being written
                        bad += 1
                        continue
                    m = d.get('message') or {}
                    u = m.get('usage')
                    if d.get('type') != 'assistant' or not u or m.get('model') == '<synthetic>' or not d.get('timestamp'):
                        continue
                    g = lambda o, k: (o or {}).get(k) or 0
                    rows.append((m.get('id') or d.get('uuid'), d['timestamp'], m.get('model'), rel[0], d.get('sessionId'), sub,
                                 g(u, 'input_tokens'), g(u, 'cache_creation_input_tokens'),
                                 g(u.get('cache_creation'), 'ephemeral_1h_input_tokens'),
                                 g(u, 'cache_read_input_tokens'), g(u, 'output_tokens'),
                                 int(u.get('speed') == 'fast'), int(u.get('inference_geo') == 'us'),
                                 g(u.get('server_tool_use'), 'web_search_requests')))
        except FileNotFoundError:  # cleaned up while we were reading
            continue
        # A transcript repeats a response once per content block, and resumed sessions copy it: keep one, the fullest.
        db.executemany('''INSERT INTO r VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
          t=min(t,excluded.t), sub=min(sub,excluded.sub), inp=max(inp,excluded.inp), cw=max(cw,excluded.cw),
          cw1h=max(cw1h,excluded.cw1h), cr=max(cr,excluded.cr), out=max(out,excluded.out),
          fast=max(fast,excluded.fast), us=max(us,excluded.us), searches=max(searches,excluded.searches)''', rows)
        db.execute('INSERT OR REPLACE INTO files VALUES(?,?,?)', (p, st.st_size, st.st_mtime))
        files += 1
    # Where records may be missing: before the first scan's reach, or between scans further apart than the cleanup.
    last = db.execute("SELECT v FROM meta WHERE k='last_scan'").fetchone()
    if not last:  # 30 days whatever the setting says now: it may have been raised only recently
        db.execute('INSERT INTO gaps VALUES(?,?)', ('0000', iso(now - dt.timedelta(min(30, cleanup_days())))))
    elif last[0] < iso(now - dt.timedelta(cleanup_days())):
        db.execute('INSERT INTO gaps VALUES(?,?)', (last[0], iso(now - dt.timedelta(cleanup_days()))))
    db.execute("INSERT OR REPLACE INTO meta VALUES('last_scan',?)", (iso(now),))
    db.commit()
    return files, bad


def responses(db):
    cols = 'id t model folder session sub inp cw cw1h cr out fast us searches'.split()
    for row in db.execute('SELECT * FROM r'):
        yield dict(zip(cols, row))


# ---------- prices

def base(model):
    return re.sub(r'-20\d{6}$', '', model or 'unknown')


def costs(r, P):
    m = P['models'][base(r['model'])]
    over = m.get('over')
    q = over['rate'] if over and r['inp'] + r['cw'] + r['cr'] > over['tokens'] else m['rate']
    k = (m['fast'] if r['fast'] else 1) * (P['us_multiplier'] if r['us'] else 1) / 1e6
    return [r['inp'] * q[0] * k, ((r['cw'] - r['cw1h']) * q[1] + r['cw1h'] * q[2]) * k, r['cr'] * q[3] * k,
            r['out'] * q[4] * k, r['searches'] * P['web_search_per_1000'] / 1000]


def missing_prices(rows, P):
    c = collections.Counter(base(r['model']) for r in rows if base(r['model']) not in P['models'])
    c.update(base(r['model']) + ' (fast mode)' for r in rows
             if r['fast'] and 'fast' not in P['models'].get(base(r['model']), {'fast': 1}))
    return c


def ecb(currencies):
    url = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
    x = urllib.request.urlopen(url, timeout=30).read().decode()
    e = {'EUR': 1.0, **{c: float(v) for c, v in re.findall(r"currency='(\w+)' rate='([\d.]+)'", x)}}
    return {'date': re.search(r"time='([\d-]+)'", x)[1], 'source': 'European Central Bank reference rates',
            'per_usd': {c: round(e[c] / e['USD'], 5) for c in currencies}}


# ---------- report

def project_names():
    own = os.path.join(STATE, 'projects.json')  # optional: folders are named after themselves without it
    rules = jload(own)['rules'] if os.path.exists(own) else []

    def name(folder):
        low = folder.lower()
        for part, label in rules:
            if (low == part[1:]) if part.startswith('=') else (part in low):
                return label
        m = re.search(r'-projects-(.+)$', folder, re.I)
        return m[1] if m else None  # None: folded into "Everything else"
    return name


def dates(a, b, is_open):
    f = lambda d: f'{d.day} {d:%b}' + (f' {d.year}' if a.year != b.year else '')
    return f'since {f(a)}' if is_open else f'{f(a)} to {f(b)}'


def top(groups, keep, rest):
    total = lambda vs: sum(sum(v[:4]) for v in vs)
    named = sorted(((n, v) for n, v in groups.items() if n), key=lambda x: -total(x[1]))
    tail = [v for _, v in named[keep:]] + ([groups[None]] if None in groups else [])
    out = named[:keep]
    if tail:
        out.append((rest, [[sum(c) for c in zip(*vs)] for vs in zip(*tail)]))
    return out


def build(db, cfgpath, out, force):
    if not os.path.exists(cfgpath):
        sys.exit(f'No config at {cfgpath}: copy assets/config.example.json there and fill in the periods.')
    cfg, P = jload(cfgpath), jload(os.path.join(ASSETS, 'prices.json'))
    now = dt.datetime.now(UTC)
    ps = []
    for c in cfg['periods']:
        is_open = not c.get('end') or parse(c['end']) > now
        a, b = parse(c['start']), now if is_open else parse(c['end'])
        ps.append({**c, 'a': a, 'b': b, 'open': is_open})
    ps.sort(key=lambda p: p['a'])
    if not 1 <= len(ps) <= 8:
        sys.exit('Give 1 to 8 periods: the chart has 8 distinguishable colours. Merge older ones.')
    for p, q in zip(ps, ps[1:]):
        if p['b'] > q['a']:
            sys.exit(f"Periods overlap: {p['plan']} ends {p['b']} after {q['plan']} starts {q['a']}")
    gaps = db.execute('SELECT a,b FROM gaps').fetchall()
    for p in ps:
        secs = sum(max(0, (min(p['b'], parse(y)) - max(p['a'], parse(x) if x != '0000' else p['a'])).total_seconds())
                   for x, y in gaps)
        share = secs / (p['b'] - p['a']).total_seconds()
        p.setdefault('incomplete', share >= .1)
        p['slightly_low'] = not p['incomplete'] and secs > 0
    plans = [p['plan'] for p in ps]
    for p in ps:
        p['label'] = p['plan'] if plans.count(p['plan']) == 1 else f"{p['plan']} ({p['a'].astimezone().day} {p['a'].astimezone():%b})"

    edges = [(iso(p['a']), iso(p['b'])) for p in ps]
    rows = []
    for r in responses(db):
        t = iso(parse(r['t']))
        for i, (x, y) in enumerate(edges):
            if x <= t < y:
                rows.append((i, r))
                break
    if not rows:
        sys.exit('No recorded responses in these periods.')
    miss = missing_prices([r for _, r in rows], P)
    if miss:
        sys.exit(f'No price for {dict(miss)}: add it to assets/prices.json from the official price list.')

    zero = lambda: [[0] * N for _ in ps]
    d0, d1 = ps[0]['a'].astimezone().date(), ps[-1]['b'].astimezone().date()
    week = (d1 - d0).days > 120
    key = lambda d: d - dt.timedelta(d.weekday()) if week else d
    buckets, d = {}, key(d0)
    while d <= d1:
        buckets[d] = zero()
        d += dt.timedelta(7 if week else 1)
    total, models, projects = zero(), {}, {}
    sessions, sub, name = [set() for _ in ps], [0] * len(ps), project_names()
    for i, r in rows:
        v = [r['inp'], r['cw'], r['cr'], r['out'], 1] + costs(r, P)
        groups = (total, buckets[key(parse(r['t']).astimezone().date())],
                  models.setdefault(P['models'][base(r['model'])]['name'], zero()),
                  projects.setdefault(name(r['folder']), zero()))
        for g in groups:
            g[i] = [x + y for x, y in zip(g[i], v)]
        sessions[i].add(r['session'])
        sub[i] += sum(v[:4]) * r['sub']
    for g in (buckets, models, projects):
        for i in range(len(ps)):
            for j in range(N):
                assert abs(sum(v[i][j] for v in g.values()) - total[i][j]) < 1e-3, 'a breakdown does not add up'

    price_rows = []
    for m in sorted({base(r['model']) for _, r in rows}, key=lambda m: -P['models'][m]['rate'][0]):
        q = P['models'][m]
        if 'over' in q:
            price_rows += [[f"{q['name']}, prompts up to {q['over']['tokens']:,} tokens", *q['rate']],
                           [f"{q['name']}, longer prompts", *q['over']['rate']]]
        else:
            price_rows.append([q['name'], *q['rate']])
    cur = cfg.get('currencies') or ['GBP', 'HKD', 'USD']
    need = set(cur) | {'USD'} | {p.get('currency', 'GBP') for p in ps} | {P['plans']['local_currency']}
    data = {
        'start': str(d0), 'end': str(d1), 'made': str(dt.date.today()), 'tz': cfg.get('timezone_label', "this PC's local time"),
        'bucket': 'week' if week else 'day',
        'periods': [{'label': p['label'], 'plan': p['plan'], 'dates': dates(p['a'].astimezone(), p['b'].astimezone(), p['open']), 'open': p['open'],
                     'incomplete': p['incomplete'], 'low': p['slightly_low'], 'evidence': p.get('evidence'), 'paid': p.get('paid_with_tax'),
                     'net': p.get('plan_cost_before_tax'), 'cur': p.get('currency', 'GBP'),
                     'from': str(p['a'].astimezone().date()), 'to': str(p['b'].astimezone().date()),
                     'v': total[i], 'sessions': len(sessions[i]), 'sub': sub[i]} for i, p in enumerate(ps)],
        'buckets': [[str(k), v] for k, v in buckets.items()],
        'models': top(models, 6, 'Other models'), 'projects': top(projects, 12, 'Everything else'),
        'fx': cfg.get('fx') or ecb(sorted(need)), 'currencies': cur,
        'prices': {'checked': P['checked'], 'source': P['source'], 'rows': price_rows}, 'plans': P['plans'],
        'fast': any(r['fast'] for _, r in rows), 'planNote': cfg.get('plan_note'), 'notes': cfg.get('notes', []),
    }
    out = out or os.path.join(os.path.expanduser('~/Documents'), f'claude-code-usage-{d0}-to-{d1}.html')
    if os.path.exists(out) and not force:
        sys.exit(f'{out} already exists. Use --force to replace it, or --out for another name.')
    with open(os.path.join(ASSETS, 'template.html'), encoding='utf-8') as f:
        html = f.read()
    # "<" is escaped so that no name can close the script element
    html = html.replace('/*DATA*/null', json.dumps(data, ensure_ascii=False).replace('<', '\\u003c'))
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)
    for p in data['periods']:
        print(f"{p['label']}, {p['dates']}: {sum(p['v'][:4]):,} tokens ({sum(p['v'][:4]) - p['v'][2]:,} without cache reads), "
              f"{p['v'][4]:,} responses, {p['sessions']} sessions, US${sum(p['v'][5:]):,.2f} at API prices"
              + (' - INCOMPLETE' if p['incomplete'] else ' - slightly low' if p['low'] else ''))
    fx = data['fx']
    print(f"Rates {fx['date']}: US$1 = " + ', '.join(f'{v} {c}' for c, v in fx['per_usd'].items() if c != 'USD'))
    print(f"API prices checked {P['checked']}, plan prices checked {P['plans']['checked']}")
    print('Report:', os.path.abspath(out))


def show(db, files, bad):
    P = jload(os.path.join(ASSETS, 'prices.json'))
    rows = list(responses(db))
    if not rows:
        sys.exit(f'No transcripts with token counts found in {ROOT}')
    print(f'{files} new or changed transcripts read' + (f', {bad} unreadable lines' if bad else ''))
    print(f'Ledger: {len(rows):,} responses, {min(r["t"] for r in rows)} to {max(r["t"] for r in rows)}')
    print(f'Transcripts are deleted after {cleanup_days()} days (cleanupPeriodDays)')
    for a, b in db.execute('SELECT a,b FROM gaps'):
        print('Records may be missing', f'before {b}' if a == '0000' else f'from {a} to {b}')
    try:
        own = os.environ.get('CLAUDE_CONFIG_DIR')
        o = jload(os.path.join(own, '.claude.json') if own else os.path.expanduser('~/.claude.json')).get('oauthAccount', {})
        print('Account now:', o.get('organizationType'), '- subscription created', o.get('subscriptionCreatedAt'))
    except OSError:
        pass
    print('\nMonth    tokens            responses')
    c = collections.defaultdict(lambda: [0, 0])
    for r in rows:
        x = c[r['t'][:7]]
        x[0] += r['inp'] + r['cw'] + r['cr'] + r['out']
        x[1] += 1
    for k in sorted(c):
        print(f'{k}  {c[k][0]:>15,}  {c[k][1]:>9,}')
    miss = missing_prices(rows, P)
    print('\nModels without a price in assets/prices.json:', dict(miss) or 'none')
    print(f"API prices checked {P['checked']}, plan prices checked {P['plans']['checked']}")
    cfg = os.path.join(STATE, 'config.json')
    if os.path.exists(cfg):
        print(f'\nKnown periods ({cfg}):')
        for p in jload(cfg)['periods']:
            print(f"  {p['plan']}: {p['start']} to {p.get('end') or 'now'}")
    else:
        print(f'\nNo periods set up yet: {cfg} does not exist')


def shots(page, folder):
    if not CHROME:
        sys.exit('Chrome not found: set the CHROME environment variable to its path.')
    page = os.path.abspath(page)
    folder = os.path.abspath(folder or tempfile.mkdtemp(prefix='usage-report-'))
    os.makedirs(folder, exist_ok=True)
    url = 'file:///' + page.replace('\\', '/')
    chrome = [CHROME, '--headless=new', '--user-data-dir=' + os.path.join(folder, 'profile'), '--virtual-time-budget=5000']
    run = lambda *a: subprocess.run([*chrome, *a], capture_output=True, timeout=120).stdout.decode('utf-8', 'replace')
    # Headless Chrome will not go below about 500px wide, so a phone is an iframe.
    phone = os.path.join(folder, 'phone.html')
    with open(phone, 'w', encoding='utf-8') as f:
        f.write(f'<body style="margin:0"><iframe width="390" height="5200" style="border:0" src="{url}"></iframe>')
    run('--window-size=1200,4800', '--screenshot=' + os.path.join(folder, 'desktop.png'), url)
    run('--window-size=520,5200', '--screenshot=' + os.path.join(folder, 'phone.png'), 'file:///' + phone.replace('\\', '/'))
    test = os.path.join(folder, 'click.html')
    with open(page, encoding='utf-8') as f:
        html = f.read()
    js = '''<script>const L=[];document.querySelectorAll('[data-cur]').forEach(b=>{b.click();const t=document.querySelector('#tproj tr.total td:last-child').textContent;
L.push(b.dataset.cur+' '+t+' '+(t===fmtc(sum(PS.map(p=>K(p.v)))*PER[b.dataset.cur],b.dataset.cur)&&document.querySelectorAll('[aria-pressed=true]').length===1?'ok':'WRONG'))});
document.body.replaceChildren(el('pre',{id:'r'},L.join(' | ')))</script>'''
    with open(test, 'w', encoding='utf-8') as f:
        f.write(html.replace('</body>', js + '</body>'))
    m = re.search(r'<pre id="r">(.*?)</pre>', run('--dump-dom', 'file:///' + test.replace('\\', '/')), re.S)
    print('Currency switch:', m[1] if m else 'FAILED: the page script did not run')
    print('Look at:', os.path.join(folder, 'desktop.png'), 'and', os.path.join(folder, 'phone.png'))


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    a = sys.argv[1:]
    cmd = a.pop(0) if a else ''
    force = '--force' in a
    a = [x for x in a if x != '--force']
    out = None
    if '--out' in a:
        i = a.index('--out')
        out = a[i + 1]
        del a[i:i + 2]
    if cmd == 'scan':
        db = ledger()
        show(db, *scan(db))
    elif cmd == 'build':
        db = ledger()
        scan(db)
        build(db, a[0] if a else os.path.join(STATE, 'config.json'), out, force)
    elif cmd == 'shots' and a:
        shots(a[0], a[1] if len(a) > 1 else None)
    else:
        sys.exit(__doc__)


main()
