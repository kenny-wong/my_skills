"""Claude Code token usage report.

  report.py scan                     read the transcripts into the ledger, print what is known
  report.py build [CONFIG] [--out F] [--force]   write the HTML report (default config: config.json in the state folder)
  report.py months [--from YYYY-MM] [--to YYYY-MM] [--out F] [--force]   a page with one tab per calendar month and an "All" tab
  report.py shots FILE [DIR]         screenshots (desktop, phone) and a test of the currency switch (and the month tabs)

Standard library only. Only `build` goes online, for the ECB rates, and only if the config has no "fx".
"""
import collections, datetime as dt, glob, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.request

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
        inp INT, cw INT, cw1h INT, cr INT, out INT, fast INT, us INT, searches INT, cwd TEXT, branch TEXT);
      CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INT, mtime REAL);
      CREATE TABLE IF NOT EXISTS gaps(a TEXT, b TEXT);
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);''')
    if 'cwd' not in [c[1] for c in db.execute('PRAGMA table_info(r)')]:
        # Ledgers from 1.1 and earlier: add the working folder and git branch, and read every transcript
        # still on disk again to fill them in. Rows whose transcript is gone keep them empty.
        db.executescript('ALTER TABLE r ADD cwd TEXT; ALTER TABLE r ADD branch TEXT; DELETE FROM files;')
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
                                 g(u.get('server_tool_use'), 'web_search_requests'),
                                 d.get('cwd') or None, d.get('gitBranch') or None))
        except FileNotFoundError:  # cleaned up while we were reading
            continue
        # A transcript repeats a response once per content block, and resumed sessions copy it: keep one, the fullest.
        db.executemany('''INSERT INTO r VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
          t=min(t,excluded.t), sub=min(sub,excluded.sub), inp=max(inp,excluded.inp), cw=max(cw,excluded.cw),
          cw1h=max(cw1h,excluded.cw1h), cr=max(cr,excluded.cr), out=max(out,excluded.out),
          fast=max(fast,excluded.fast), us=max(us,excluded.us), searches=max(searches,excluded.searches),
          cwd=coalesce(cwd,excluded.cwd), branch=coalesce(branch,excluded.branch)''', rows)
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
    cols = 'id t model folder session sub inp cw cw1h cr out fast us searches cwd branch'.split()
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

    def name(r):
        # The folder the response ran in, written as Claude Code names transcript folders
        # (/Users/me/app -> -Users-me-app); the transcript folder when the ledger row has none.
        path = r.get('cwd') or ''
        folder = re.sub(r'[^A-Za-z0-9]', '-', path) if path else r['folder']
        branch = r.get('branch') if r.get('branch') not in (None, 'HEAD') else ''
        low = folder.lower()
        for part, label in rules:
            exact = part.startswith('=')
            i = (0 if low == part[1:] else -1) if exact else low.find(part)
            if i < 0:
                continue
            # {rest}: the first folder after the match. The encoding keeps every character's place,
            # so the real path shows where that folder ends; a row without a path has only the whole rest.
            after = '' if exact else (path or folder)[i + len(part):].strip('/\\-')
            rest = re.split(r'[/\\]', after)[0] if path else after
            ticket = next(iter(re.findall(r'(?<![A-Za-z0-9])([A-Z][A-Z0-9]+-\d+)', after + ' ' + branch)), '')
            out = label.replace('{rest}', rest).replace('{branch}', branch).replace('{ticket}', ticket).strip()
            if out:
                return out
            # a name that comes out empty (no ticket, no branch) lets the next rule try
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
                  projects.setdefault(name(r), zero()))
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


# ---------- month by month

def months(db, first, last, out, force):
    P = jload(os.path.join(ASSETS, 'prices.json'))
    cfgpath = os.path.join(STATE, 'config.json')
    cfg = jload(cfgpath) if os.path.exists(cfgpath) else {}
    now = dt.datetime.now(UTC)
    rows = [r for r in responses(db) if (not first or parse(r['t']).astimezone().strftime('%Y-%m') >= first)
            and (not last or parse(r['t']).astimezone().strftime('%Y-%m') <= last)]
    if not rows:
        sys.exit('No recorded responses in these months.')
    miss = missing_prices(rows, P)
    if miss:
        sys.exit(f'No price for {dict(miss)}: add it to assets/prices.json from the official price list.')
    name = project_names()
    zero = lambda: [0] * N
    add = lambda a, v: [x + y for x, y in zip(a, v)]
    M, ALL = {}, {'v': zero(), 'sessions': set(), 'sub': 0, 'days': {}, 'models': {}, 'projects': {}, 'months': {}}
    for r in rows:
        local = parse(r['t']).astimezone()
        k, d = local.strftime('%Y-%m'), str(local.date())
        v = [r['inp'], r['cw'], r['cr'], r['out'], 1] + costs(r, P)
        model, project = P['models'][base(r['model'])]['name'], name(r)
        m = M.setdefault(k, {'v': zero(), 'sessions': set(), 'sub': 0, 'days': {}, 'models': {}, 'projects': {}})
        for g in (m, ALL):
            g['v'] = add(g['v'], v)
            g['sessions'].add(r['session'])
            g['sub'] += sum(v[:4]) * r['sub']
            g['days'][d] = add(g['days'].get(d, zero()), v)
            g['models'][model] = add(g['models'].get(model, zero()), v)
            g['projects'][project] = add(g['projects'].get(project, zero()), v)
        # the All tab shows each project's and model's tokens in every month
        for kind, n in (('projects', project), ('models', model)):
            ALL['months'].setdefault(kind, {}).setdefault(n, {})
            ALL['months'][kind][n][k] = ALL['months'][kind][n].get(k, 0) + sum(v[:4])
    gaps = [(parse(a) if a != '0000' else None, parse(b)) for a, b in db.execute('SELECT a,b FROM gaps')]

    def pack(g, a, b):
        # every day from a to b, so that quiet days show as gaps in the chart
        days, d = [], a
        while d <= b:
            days.append([str(d), g['days'].get(str(d), zero())])
            d += dt.timedelta(1)
        grp = lambda groups, keep, rest: [(n, vs[0]) for n, vs in top({n: [v] for n, v in groups.items()}, keep, rest)]
        return {'v': g['v'], 'sessions': len(g['sessions']), 'sub': g['sub'], 'active': sum(1 for x in g['days'].values() if x[4]),
                'days': days, 'models': grp(g['models'], 6, 'Other models'), 'projects': grp(g['projects'], 12, 'Everything else')}

    out_months = []
    for k in sorted(M):
        y, mo = map(int, k.split('-'))
        a = dt.date(y, mo, 1)
        b = (dt.date(y + mo // 12, mo % 12 + 1, 1) - dt.timedelta(1))
        start = dt.datetime(y, mo, 1).astimezone()
        end = dt.datetime.combine(b + dt.timedelta(1), dt.time()).astimezone()
        so_far = end > now
        end_t = min(end, now)
        secs = sum(max(0, (min(end_t, y1) - max(start, x1 or start)).total_seconds()) for x1, y1 in gaps)
        share = secs / max(1, (end_t - start).total_seconds())
        info = pack(M[k], a, min(b, now.astimezone().date()) if so_far else b)
        info.update({'key': k, 'label': f'{a:%B %Y}', 'short': f'{a:%b %Y}', 'from': str(a), 'to': str(b),
                     'soFar': so_far, 'incomplete': share >= .1, 'low': 0 < share < .1})
        out_months.append(info)
    a0, b0 = dt.date.fromisoformat(out_months[0]['from']), min(dt.date.fromisoformat(out_months[-1]['to']), now.astimezone().date())
    allp = pack(ALL, a0, b0)
    allp['byMonth'] = {kind: {n: ms for n, ms in ALL['months'][kind].items()} for kind in ALL['months']}
    price_rows = []
    for m in sorted({base(r['model']) for r in rows}, key=lambda m: -P['models'][m]['rate'][0]):
        q = P['models'][m]
        if 'over' in q:
            price_rows += [[f"{q['name']}, prompts up to {q['over']['tokens']:,} tokens", *q['rate']],
                           [f"{q['name']}, longer prompts", *q['over']['rate']]]
        else:
            price_rows.append([q['name'], *q['rate']])
    cur = cfg.get('currencies') or ['GBP', 'HKD', 'USD']
    data = {'made': str(dt.date.today()), 'tz': cfg.get('timezone_label', "this PC's local time"), 'months': out_months, 'all': allp,
            'fx': cfg.get('fx') or ecb(sorted(set(cur) | {'USD'})), 'currencies': cur, 'cleanup': cleanup_days(),
            'prices': {'checked': P['checked'], 'source': P['source'], 'rows': price_rows},
            'fast': any(r['fast'] for r in rows), 'notes': cfg.get('notes', [])}
    k0, k1 = out_months[0]['key'], out_months[-1]['key']
    out = out or os.path.join(os.path.expanduser('~/Documents'), f'claude-code-usage-by-month-{k0}-to-{k1}.html')
    if os.path.exists(out) and not force:
        sys.exit(f'{out} already exists. Use --force to replace it, or --out for another name.')
    with open(os.path.join(ASSETS, 'months.html'), encoding='utf-8') as f:
        html = f.read()
    html = html.replace('/*DATA*/null', json.dumps(data, ensure_ascii=False).replace('<', '\\u003c'))
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)
    for m in out_months:
        v = m['v']
        print(f"{m['label']:15} {sum(v[:4]):>15,} tokens ({sum(v[:4]) - v[2]:,} without cache reads), {v[4]:,} responses, "
              f"{m['sessions']} sessions, US${sum(v[5:]):,.2f} at API prices"
              + (' - INCOMPLETE' if m['incomplete'] else ' - slightly low' if m['low'] else '') + (' - so far' if m['soFar'] else ''))
    v = allp['v']
    print(f"{'All':15} {sum(v[:4]):>15,} tokens ({sum(v[:4]) - v[2]:,} without cache reads), US${sum(v[5:]):,.2f} at API prices")
    fx = data['fx']
    print(f"Rates {fx['date']}: US$1 = " + ', '.join(f'{v} {c}' for c, v in fx['per_usd'].items() if c != 'USD'))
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
    url = 'file:///' + page.replace('\\', '/').lstrip('/')
    chrome = [CHROME, '--headless=new', '--user-data-dir=' + os.path.join(folder, 'profile'), '--virtual-time-budget=5000',
              '--no-first-run', '--disable-gpu']

    def run(args, done, log):
        # Headless Chrome can write its output and then never exit (seen on macOS), so wait for the output, then stop it.
        with open(log, 'w', encoding='utf-8') as f:
            p = subprocess.Popen([*chrome, *args], stdout=f, stderr=subprocess.DEVNULL)
            for _ in range(240):
                if p.poll() is not None or done():
                    break
                time.sleep(.5)
            time.sleep(.5)
            p.kill()
            p.wait()

    def shot(size, out, target):
        if os.path.exists(out):
            os.remove(out)
        size_now = lambda: os.path.getsize(out) if os.path.exists(out) else 0
        seen = []
        run(['--window-size=' + size, '--screenshot=' + out, target],
            lambda: bool(size_now()) and (seen.append(size_now()) or len(seen) > 2 and seen[-1] == seen[-2]), out + '.log')
        if not size_now():
            print('FAILED: no screenshot', out)

    # Headless Chrome will not go below about 500px wide, so a phone is an iframe.
    phone = os.path.join(folder, 'phone.html')
    with open(phone, 'w', encoding='utf-8') as f:
        f.write(f'<body style="margin:0"><iframe width="390" height="5200" style="border:0" src="{url}"></iframe>')
    shot('1200,4800', os.path.join(folder, 'desktop.png'), url)
    shot('520,5200', os.path.join(folder, 'phone.png'), 'file:///' + phone.replace('\\', '/').lstrip('/'))
    test = os.path.join(folder, 'click.html')
    with open(page, encoding='utf-8') as f:
        html = f.read()
    if 'function selfTest' in html:  # the month-by-month page tests itself
        js = "<script>document.body.replaceChildren(el('pre',{id:'r'},selfTest().join(' | ')))</script>"
    else:
        js = '''<script>const L=[];document.querySelectorAll('[data-cur]').forEach(b=>{b.click();const t=document.querySelector('#tproj tr.total td:last-child').textContent;
L.push(b.dataset.cur+' '+t+' '+(t===fmtc(sum(PS.map(p=>K(p.v)))*PER[b.dataset.cur],b.dataset.cur)&&document.querySelectorAll('[aria-pressed=true]').length===1?'ok':'WRONG'))});
document.body.replaceChildren(el('pre',{id:'r'},L.join(' | ')))</script>'''
    with open(test, 'w', encoding='utf-8') as f:
        f.write(html.replace('</body>', js + '</body>'))
    log = os.path.join(folder, 'dom.txt')
    read = lambda: open(log, encoding='utf-8', errors='replace').read() if os.path.exists(log) else ''
    run(['--dump-dom', 'file:///' + test.replace('\\', '/').lstrip('/')], lambda: '</pre>' in read() or '</html>' in read(), log)
    m = re.search(r'<pre id="r">(.*?)</pre>', read(), re.S)
    print('Self-test:', m[1] if m else 'FAILED: the page script did not run')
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
    elif cmd == 'months':
        opt = lambda k: a[a.index(k) + 1] if k in a else None
        db = ledger()
        scan(db)
        months(db, opt('--from'), opt('--to'), out, force)
    elif cmd == 'shots' and a:
        shots(a[0], a[1] if len(a) > 1 else None)
    else:
        sys.exit(__doc__)


main()
