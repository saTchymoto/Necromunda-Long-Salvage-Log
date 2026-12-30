"""Tests for the battle log. Builds the live and Claude versions into a temporary folder, serves them, and drives them in
Chromium (Playwright) against a campaign backup, with a stand-in database (fbmock.js) for the saving tests.

  python3 tests/run_tests.py <backup.json> [test names...]

The backup is any file from the Backup button; it is only read. Needs: pip install playwright && playwright install chromium.
Names of the tests: see TESTS at the bottom. With none given, all run."""
import functools, http.server, json, os, re, shutil, subprocess, sys, tempfile, threading, traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MOCK = os.path.join(HERE, 'fbmock.js')

if len(sys.argv) < 2 or not os.path.exists(sys.argv[1]):
    sys.exit(__doc__)
BACKUP = json.load(open(sys.argv[1], encoding='utf-8'))
ONLY = set(sys.argv[2:])
DATA = {k: BACKUP.get(k) or {} for k in ('gangs', 'battles', 'territories', 'config')}

from playwright.sync_api import sync_playwright  # noqa: E402

# ---------- build and serve ----------
TMP = tempfile.mkdtemp(prefix='lsl-tests-')
for script, sub in (('build_hosted.py', 'hosted'), ('build_claude_copy.py', 'claude')):
    subprocess.run([sys.executable, os.path.join(ROOT, 'tools', script), os.path.join(TMP, sub)], check=True, stdout=subprocess.DEVNULL)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def guess_type(self, path):  # say UTF-8, as the real hosts do
        t = super().guess_type(path)
        return t + '; charset=utf-8' if t in ('text/html', 'application/javascript', 'text/plain') else t


def serve(folder):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=folder))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return 'http://127.0.0.1:%d/index.html' % srv.server_address[1]


HOSTED_URL, CLAUDE_URL = serve(os.path.join(TMP, 'hosted')), serve(os.path.join(TMP, 'claude'))
PW = sync_playwright().start()
BROWSER = PW.chromium.launch()


def store_js(data):
    store = {f'{k}/{i}': v for k in ('gangs', 'battles', 'territories') for i, v in (data.get(k) or {}).items()}
    return 'Object.assign(window.__store, %s);' % json.dumps(store)


def page(mode='local', data=None, width=1400, height=900, lat=30, extra=''):
    """mode: local (browser storage), hosted (live build, stand-in Firebase) or claude (Claude copy, stand-in Claude database)."""
    data = DATA if data is None else data
    ctx = BROWSER.new_context(viewport={'width': width, 'height': height})
    ctx.route('**/fonts.googleapis.com/**', lambda r: r.fulfill(body='', content_type='text/css'))
    ctx.route('**/firebasejs/**', lambda r: r.fulfill(body='', content_type='application/javascript'))
    if mode == 'local':
        ctx.add_init_script('localStorage.setItem("long-salvage-log-v1", %s)' % json.dumps(json.dumps(data)))
    else:
        ctx.add_init_script(path=MOCK)
        init = store_js(data) + f'window.__lat={lat};'
        if mode == 'claude':
            init += ('const __fs = window.firebase.firestore(); delete window.firebase;'
                     'window.claude = { use: async n => n === "db" ? __fs : n === "user" ? { id: async () => "u1", profiles: async ids => Object.fromEntries(ids.map(i => [i, { name: "Tester" }])) } : null };')
        ctx.add_init_script(init + extra)
    pg = ctx.new_page()
    pg.errors = []
    pg.on('pageerror', lambda e: pg.errors.append(str(e)))
    pg.on('console', lambda m: m.type == 'error' and 'fonts.googleapis' not in m.text and 'ERR_' not in m.text and pg.errors.append('console: ' + m.text[:300]))
    pg.goto(HOSTED_URL if mode == 'hosted' else CLAUDE_URL)
    pg.wait_for_timeout(1300)
    return pg


def close(pg):
    pg.context.close()


def all_views(pg, each):
    """Open every tab, gang page, battle and post-cycle gang tab, calling each(label) after each one."""
    for t in pg.eval_on_selector_all('[data-tab]', 'els => els.map(e => e.dataset.tab)'):
        pg.click(f'[data-tab="{t}"]'); pg.wait_for_timeout(200); each('tab ' + t)
        if t in ('gangs', 'npcs'):
            for v in pg.eval_on_selector_all('[data-act="gangView"]', 'els => els.map(e => e.dataset.id)'):
                pg.click(f'[data-act="gangView"][data-id="{v}"]'); pg.wait_for_timeout(100); each(f'{t}/{v}')
        if t == 'rules':
            for o in pg.eval_on_selector_all('#rules-pick option', 'els => els.map(e => e.value)'):
                pg.select_option('#rules-pick', o); pg.wait_for_timeout(60)
    pg.click('[data-tab="battles"]')
    for i in pg.evaluate('Object.keys(S.battles)'):
        pg.evaluate('id => { S.sel = id; render(); }', i); pg.wait_for_timeout(100); each('battle ' + i)
        for s in pg.eval_on_selector_all('[data-act="pcGang"]', 'els => els.map(e => e.dataset.id)'):
            pg.evaluate('s => document.querySelector(`[data-act="pcGang"][data-id="${s}"]`)?.click()', s); pg.wait_for_timeout(80); each(f'{i}/{s}')


# ---------- tests: each returns a list of problems (empty = pass) ----------
def t_syntax():
    src = open(os.path.join(ROOT, 'src', 'long-salvage-log.html'), encoding='utf-8').read()
    js = max(re.findall(r'<script[^>]*>(.*?)</script>', src, re.S), key=len)
    if not shutil.which('node'):
        return []
    f = os.path.join(TMP, 'main.js'); open(f, 'w', encoding='utf-8').write(js)
    r = subprocess.run(['node', '--check', f], capture_output=True, text=True)
    return [r.stderr.strip()[:400]] if r.returncode else []


def t_equipment():
    out = []
    r = subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'equipment.py'), 'check'], capture_output=True, text=True)
    if r.returncode: out.append(r.stdout.strip())
    pg = page()
    out += pg.evaluate("""() => { const out = [], ids = new Set();
      for (const it of Object.values(EQUIPMENT.items)) { if (ids.has(it.id)) out.push('duplicate item id ' + it.id); ids.add(it.id);
        if (it.optionOf && !eqItem(it.optionOf)) out.push('optionOf points nowhere: ' + it.id); }
      for (const sec of EQUIPMENT.tradingPost) for (const g of sec.groups) for (const id of g.items) if (!eqItem(id)) out.push('Trading Post lists a missing item: ' + id);
      for (const gl of EQUIPMENT.gangLists) for (const part of ['ranged', 'close', 'wargear']) for (const g of gl.list?.[part] || []) for (const e of g.entries) {
        if (!eqItem(e.item)) out.push(gl.title + ': list entry for a missing item ' + e.item);
        if (e.credits === undefined || e.credits === '' || isNaN(+e.credits)) out.push(gl.title + ': price is not a number for ' + e.item); }
      for (const g of ['delaque', 'gsc', 'kyn', 'fangs']) if (!buyOptions(g, 'list').length) out.push('no Equipment List items for ' + g);
      if (!buyOptions('kyn', 'tp').length) out.push('no Trading Post items');
      return out; }""")
    out += pg.errors; close(pg)
    # Same scheme as the Skills weapon profile: all cells boxed, title rows a shade darker, other rows as they are
    pg2 = page('claude'); pg2.click('#tab-equipment'); pg2.wait_for_timeout(300)
    chk = """() => { const full = e => { const c = getComputedStyle(e); return ['Top','Right','Bottom','Left'].every(k => c['border' + k + 'Style'] !== 'none' && c['border' + k + 'Width'] !== '0px'); };
      const sunk = getComputedStyle(document.documentElement).getPropertyValue('--sunk').trim(), bg = e => getComputedStyle(e).backgroundColor;
      const hex = h => { const n = parseInt(h.slice(1), 16); return `rgb(${n >> 16}, ${(n >> 8) & 255}, ${n & 255})`; };
      const tabs = [...document.querySelectorAll('#view .eq-weap, #view .eq-all, #view .eq-ltab')];
      return { n: tabs.length, cells: tabs.every(t => [...t.querySelectorAll('th, td')].every(full)),
        heads: tabs.every(t => [...t.querySelectorAll('thead th, .eq-lgroup th')].every(h => bg(h) === hex(sunk))),
        body: tabs.every(t => [...t.querySelectorAll('tbody td')].every(d => bg(d) !== hex(sunk))) }; }"""
    for view in ['tp', pg2.evaluate("() => EQUIPMENT.gangLists[0].id"), 'all']:
        pg2.evaluate(f"() => {{ S.eqView = '{view}'; render(); }}"); pg2.wait_for_timeout(250)
        r = pg2.evaluate(chk)
        if not r['n'] or not r['cells'] or not r['heads'] or not r['body']: out.append(f'table scheme in {view}: {r}')
    # Quick links under "Buying from the Trading Post": a table, one row per main group (title left), its sub groups to the right; each jumps there
    pg2.evaluate("() => { S.eqView = 'tp'; render(); }"); pg2.wait_for_timeout(250)
    jt = pg2.evaluate("""() => { const t = document.querySelector('#view .eq-jtab'); if (!t) return null;
      const buy = [...document.querySelectorAll('#view .eq-buy')][0];
      return { after: !!buy && (buy.compareDocumentPosition(t) & 4) > 0 && !t.closest('.eq-buy'),
        heads: [...t.querySelectorAll('tbody th[scope=row]')].map(th => th.textContent.trim()),
        cols: [...t.querySelectorAll('tbody tr')].map(r => [...r.querySelectorAll('td a')].map(a => a.textContent.trim())),
        rows: t.querySelectorAll('tr').length, height: Math.round(t.getBoundingClientRect().height),
        broken: [...t.querySelectorAll('a')].filter(a => !document.getElementById(a.dataset.id)).map(a => a.textContent) }; }""")
    want_h = pg2.evaluate("() => EQUIPMENT.tradingPost.map(s => s.title)")
    want_c = pg2.evaluate("() => EQUIPMENT.tradingPost.map(s => s.groups.map(g => g.title).filter(t => t && t !== 'Core Trading Post' && t !== 'Exclusive'))")
    if not jt: out.append('no quick-link table')
    else:
        if not jt['after']: out.append('quick-link table not under Buying from the Trading Post')
        if jt['heads'] != want_h: out.append(f'quick-link titles {jt["heads"]}')
        if jt['cols'] != want_c: out.append(f'quick-link sub groups {jt["cols"]}')
        if jt['broken']: out.append(f'quick links going nowhere: {jt["broken"]}')
        if jt['rows'] != len(want_h): out.append(f'quick-link table has {jt["rows"]} rows, not one per main group')
        for label, target in [('Grenades', 'eq-ranged-grenades'), ('Gang Equipment', 'eq-gang'), ('Shock Weapons', 'eq-close-shock-weapons')]:
            pg2.evaluate("() => window.scrollTo(0, 0)"); pg2.wait_for_timeout(100)
            pg2.click(f'.eq-jtab a:text-is("{label}")'); pg2.wait_for_timeout(1800)
            top = pg2.evaluate(f"() => {{ const e = document.getElementById('{target}'); return e ? Math.round(e.getBoundingClientRect().top) : null; }}")
            if top is None or not (-5 <= top < 200): out.append(f'{label} went to {top}')
    # House lists name no gangs (they're for every gang of that house)
    names = pg2.evaluate("() => Object.values(S.gangs).flatMap(g => [g.name, g.short]).filter(Boolean)")
    chips = pg2.eval_on_selector_all('#view .eq-views .chip', 'els => els.map(e => e.textContent.trim())')
    if [c for c in chips if any(n in c for n in names)] or pg2.query_selector('#view .eq-views .gdot'): out.append(f'gang names on the list buttons: {chips}')
    for gl in pg2.evaluate("() => EQUIPMENT.gangLists.map(g => g.id)"):
        pg2.evaluate(f"() => {{ S.eqView = '{gl}'; render(); }}"); pg2.wait_for_timeout(150)
        rule = pg2.evaluate("() => document.querySelector('#view .eq-sec .eq-rule')?.textContent || ''")
        if 'Used by' in rule or any(n in rule for n in names): out.append(f'{gl} list names our gangs: {rule[:80]}')
    # Hovering an item shows a card: its profile as a small table (all cells boxed, titles darker), or its rules, and where to buy
    if pg2.query_selector('#view .eq-has[title]'): out.append('items still use the plain browser tooltip')
    weap = pg2.evaluate("() => [...document.querySelectorAll('#view .eq-list .eq-has')].findIndex(e => eqItem(e.dataset.tip)?.profile)")
    el = pg2.query_selector_all('#view .eq-list .eq-has')[weap]; el.scroll_into_view_if_needed(); el.hover(); pg2.wait_for_timeout(200)
    tip = pg2.evaluate("""() => { const t = document.getElementById('eq-tip'); if (!t || t.hidden) return null;
      const full = e => { const c = getComputedStyle(e); return ['Top','Right','Bottom','Left'].every(k => c['border' + k + 'Style'] !== 'none' && c['border' + k + 'Width'] !== '0px'); };
      const tab = t.querySelector('.eq-tip-tab'), bg = e => getComputedStyle(e).backgroundColor;
      return { tab: !!tab, cells: tab ? [...tab.querySelectorAll('th, td')].every(full) : false,
        darker: tab ? bg(tab.querySelector('thead th')) !== bg(tab.querySelector('tbody td')) : false, where: !!t.querySelector('.eq-tip-where'),
        heads: tab ? [...tab.querySelectorAll('thead th')].map(h => h.textContent) : [] }; }""")
    if not tip or not tip['tab'] or not tip['cells'] or not tip['darker'] or not tip['where'] or tip['heads'] != ['Weapon', 'SR', 'LR', 'Str', 'AP', 'L', 'Traits']: out.append(f'weapon hover card {tip}')
    pg2.mouse.move(5, 5); pg2.wait_for_timeout(150)
    if not pg2.evaluate("() => document.getElementById('eq-tip').hidden"): out.append('hover card stays after the pointer leaves')
    gear = pg2.evaluate("() => [...document.querySelectorAll('#view .eq-list .eq-has')].findIndex(e => { const i = eqItem(e.dataset.tip); return !i.profile && !i.modes && !i.parts && (i.rules || []).length; })")
    el = pg2.query_selector_all('#view .eq-list .eq-has')[gear]; el.focus(); pg2.wait_for_timeout(150)
    if not pg2.evaluate("() => { const t = document.getElementById('eq-tip'); return !t.hidden && !!t.querySelector('p') && !t.querySelector('table'); }"): out.append('wargear card (keyboard) missing its rules')
    # Weapons with a * (two weapon slots): every hover over them ends with that, on its own line; others don't say it
    NOTE = 'This weapon takes up two weapon slots instead of one.'
    pg2.evaluate("() => { S.eqView = 'tp'; render(); }"); pg2.wait_for_timeout(250)
    names = pg2.query_selector_all('#view .eq-weap tr.eq-main th[scope=row] .eq-has[data-tip]')
    if len(names) != len(pg2.query_selector_all('#view .eq-weap tr.eq-main th[scope=row]')): out.append('weapon table names without a hover card')
    starred = [n for n in names if n.text_content().strip().endswith('*')]
    if not starred: out.append('no starred weapons in the Trading Post tables')
    for el in [starred[0], starred[-1]] if starred else []:
        el.scroll_into_view_if_needed(); el.hover(); pg2.wait_for_timeout(150)
        card = pg2.evaluate("""() => { const t = document.getElementById('eq-tip'), kids = [...t.children], line = e => getComputedStyle(e).borderTopStyle !== 'none' && getComputedStyle(e).borderTopWidth !== '0px';
          return { hidden: t.hidden, last: kids.at(-1)?.textContent, lastLine: line(kids.at(-1)), where: kids.at(-2)?.className, whereLine: line(kids.at(-2)), table: !!t.querySelector('table') }; }""")
        if card['hidden'] or card['last'] != NOTE or not card['lastLine'] or card['where'] != 'eq-tip-where' or not card['whereLine'] or card['table']: out.append(f'{el.text_content()} card {card}')
        pg2.mouse.move(2, 2); pg2.wait_for_timeout(100)
    plain = next(n for n in names if not n.text_content().strip().endswith('*')); plain.scroll_into_view_if_needed(); plain.hover(); pg2.wait_for_timeout(150)
    if NOTE in pg2.evaluate("() => document.getElementById('eq-tip').innerText"): out.append('unstarred weapons say they take two slots')
    pg2.mouse.move(2, 2)
    gl = pg2.evaluate("() => EQUIPMENT.gangLists.find(g => g.list.ranged.some(gr => gr.entries.some(e => eqItem(e.item).star)))?.id")
    pg2.evaluate(f"() => {{ S.eqView = '{gl}'; render(); }}"); pg2.wait_for_timeout(250)
    hs = pg2.query_selector_all('#view .eq-list .eq-has[data-tip]')
    el = next((h for h in hs if h.text_content().strip().endswith('*')), None)
    if not el: out.append('no starred item card in a house list')
    else:
        el.scroll_into_view_if_needed(); el.hover(); pg2.wait_for_timeout(150)
        last = pg2.evaluate("() => { const t = document.getElementById('eq-tip'); return t.lastElementChild?.textContent; }")
        if last != NOTE: out.append(f'starred card ends with {last!r}')
        pg2.mouse.move(2, 2)
    el = next(h for h in hs if not h.text_content().strip().endswith('*')); el.scroll_into_view_if_needed(); el.hover(); pg2.wait_for_timeout(150)
    if NOTE in pg2.evaluate("() => document.getElementById('eq-tip').innerText"): out.append('unstarred card says two slots')
    pg2.mouse.move(2, 2)
    out += pg2.errors; close(pg2)
    return out


FAULT = "couldn't be shown"


def t_every_view():
    out = []
    for w, h, tag in ((1400, 900, 'desktop'), (390, 844, 'phone'), (320, 640, 'small phone')):
        pg = page(width=w, height=h)
        def check(label):
            wide = pg.evaluate('() => document.documentElement.scrollWidth - innerWidth')
            if wide > 2: out.append(f'{tag} {label}: page is {wide}px wider than the screen')
            if FAULT in pg.inner_text('#view'): out.append(f'{tag} {label}: the view showed the data-fault message')
        all_views(pg, check)
        out += [f'{tag}: {e}' for e in pg.errors]; close(pg)
    return out


def t_injection():
    pay = '"\'><img src=x onerror="(window.__xss=window.__xss||[]).push(1)">'
    keep = {'id', 'updated', 'kind', 'role', 'status', 'gang', 'fighter', 'victim', 'by', 'target', 'action', 'result', 'date', 'owner', 'rival',
            'sel', 'table', 'method', 'priority', 'visibilityMode', 'winner', 'scenario', 'cycle', 'house', 'type', 'item', 'source', 'claimT', 'tid'}
    def poison(v, k=''):
        if isinstance(v, dict): return {a: (b if a in keep else poison(b, a)) for a, b in v.items()}
        if isinstance(v, list): return [poison(x, k) for x in v]
        return v + pay if isinstance(v, str) and len(v) > 2 and not re.fullmatch(r'[\d-]+', v) else v
    data = {k: poison(DATA[k]) for k in ('gangs', 'battles', 'territories')}; data['config'] = DATA['config']
    pg = page(data=data); hits = []
    all_views(pg, lambda label: hits.append(label) if pg.evaluate('(window.__xss || []).splice(0).length') or FAULT in pg.inner_text('#view') else None)
    out = [f'text typed into the log ran as code, or broke the view, on {h}' for h in hits] + pg.errors; close(pg)
    return out


def type_during_save(mode, wait):
    pg = page(mode, lat=400 if mode == 'hosted' else 300)
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.sel = id; render(); }', bid); pg.wait_for_timeout(300)
    box = pg.locator('[data-bind="b.pre"]').first
    box.scroll_into_view_if_needed(); box.click(); pg.keyboard.press('Control+End')
    pg.keyboard.type(' AAAA', delay=20); pg.wait_for_timeout(wait); pg.keyboard.type(' BBBB', delay=20); pg.wait_for_timeout(5000)
    got = [box.input_value(), pg.evaluate('id => S.battles[id].pre', bid), pg.evaluate('id => window.__store["battles/" + id].pre', bid)]
    out = [f'{mode}, typing again {wait} ms into a save: {where} ends "{v[-10:]}"' for where, v in zip(('the box', 'the log', 'the database'), got) if not v.endswith('AAAA BBBB')]
    out += pg.errors; close(pg)
    return out


def t_typing_during_save():
    return type_during_save('hosted', 800) + type_during_save('hosted', 1100) + type_during_save('hosted', 1250) + type_during_save('claude', 800) + type_during_save('claude', 1000)


def two_editors(mode, field, at, echo_first=False):
    pg = page(mode, lat=400, extra='window.__echoFirst = true;' if echo_first else '')
    pg.evaluate('() => { window.__toasts = []; const o = toast; window.toast = m => { window.__toasts.push(m); o(m); }; }')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.sel = id; render(); }', bid); pg.wait_for_timeout(300)
    box = pg.locator('[data-bind="b.pre"]').first
    box.scroll_into_view_if_needed(); box.click(); pg.keyboard.press('Control+End')
    pg.keyboard.type(' AAAA', delay=20); pg.wait_for_timeout(at)
    pg.evaluate("""([id, f]) => { const d = JSON.parse(JSON.stringify(window.__store['battles/' + id])); d[f] = (d[f] || '') + ' REMOTE'; window.__remoteWrite('battles/' + id, d); }""", [bid, field])
    pg.wait_for_timeout(max(50, 1100 - at)); pg.keyboard.type(' BBBB', delay=20); pg.wait_for_timeout(5000)
    S = pg.evaluate('id => S.battles[id]', bid); D = pg.evaluate('id => window.__store["battles/" + id]', bid); toasts = pg.evaluate('window.__toasts')
    label = f'{mode}{" (echo first)" if echo_first else ""}, other person edits {field} at {at} ms'
    out = []
    for where, rec in (('log', S), ('database', D)):
        if not (rec.get('pre') or '').endswith('AAAA BBBB'): out.append(f'{label}: my typing lost in the {where}')
        if field != 'pre' and not (rec.get(field) or '').endswith('REMOTE'): out.append(f'{label}: their change lost in the {where}')
    clash = any('same time' in t for t in toasts)
    if field == 'pre' and not clash: out.append(f'{label}: no warning that we both changed the same thing')
    if field != 'pre' and clash: out.append(f'{label}: false "edited at the same time" warning')
    out += pg.errors; close(pg)
    return out


def t_two_editors():
    out = []
    for mode in ('hosted', 'claude'):
        out += two_editors(mode, 'post', 300) + two_editors(mode, 'post', 900) + two_editors(mode, 'treachResult', 1150) + two_editors(mode, 'pre', 300)
    return out + two_editors('claude', 'post', 900, echo_first=True) + two_editors('claude', 'pre', 300, echo_first=True)


def t_critical_injury():
    pg = page()
    r = pg.evaluate("""() => { const out = {}; const g = S.gangs.kyn, f = g.fighters.find(x => x.role === 'ganger' && !isGone(x) && x.status !== 'retired');
      const st = () => { AVAIL = null; const x = availability().now[f.id]; return x ? x.s : 'fine'; };
      const battle = (id, date, gangs, inj) => ({ kind: 'conflict', avail: true, injuryTable: 'n26', id, date, scenario: id, gangs, attacker: [], defender: [], events: [], injuries: inj, rewards: [], participants: [] });
      S.battles['b-t1'] = battle('b-t1', '2099-01-01', ['kyn', 'gsc'], [{ id: 'i1', victim: f.id, roll: '63' }]); out.afterBattle = st();
      S.battles['pc-t'] = { type: 'postcycle', avail: true, id: 'pc-t', date: '2099-01-03', cycle: 'T', sheets: {} }; out.postCycleStarted = st(); out.inGraveyard = inGraveyard(f);
      S.battles['b-t2'] = battle('b-t2', '2099-01-10', ['gsc', 'fangs'], []); out.nextBattleNoEscort = st();
      const leader = g.fighters.find(x => x.role === 'leader')?.id;
      S.battles['pc-t'].sheets = { kyn: { actions: [{ id: 'm1', kind: 'medical', fighter: leader, target: f.id, pay: true, extra: '', d6: '6', d6b: '' }] } }; out.escortSaved = st();
      S.battles['pc-t'].sheets.kyn.actions[0].d6 = '1'; out.escortComplications = st();
      return out; }""")
    want = {'afterBattle': 'critical', 'postCycleStarted': 'critical', 'inGraveyard': False, 'nextBattleNoEscort': 'dead', 'escortSaved': 'recovery', 'escortComplications': 'dead'}
    out = [f'{k}: got {r[k]}, expected {v}' for k, v in want.items() if r[k] != v] + pg.errors; close(pg)
    return out


def t_map_setup():
    delay_real = """(() => { const fs = window.firebase.firestore(), orig = fs.collection; let first = true;
      const terr = Object.fromEntries(Object.entries(window.__store).filter(([k]) => k.startsWith('territories/')));
      fs.collection = c => { const q = orig(c); if (c !== 'territories' || !first) return q; first = false;
        return { ...q, onSnapshot: (...a) => { const fn = a.find(x => typeof x === 'function'); setTimeout(() => fn({ metadata: { fromCache: true }, docChanges: () => [] }), 5);
          setTimeout(() => fn({ metadata: { fromCache: false }, docChanges: () => Object.entries(terr).map(([k, v]) => ({ type: 'added', doc: { id: k.split('/')[1], exists: true, data: () => JSON.parse(JSON.stringify(v)) } })) }), 900);
          return () => {}; } }; };
      window.firebase.firestore = () => fs; })();"""
    empty = """(() => { for (const k of Object.keys(window.__store)) if (k.startsWith('territories/')) delete window.__store[k];
      const fs = window.firebase.firestore(), orig = fs.collection; let first = true;
      fs.collection = c => { const q = orig(c); if (c !== 'territories' || !first) return q; first = false;
        return { ...q, onSnapshot: (...a) => { const fn = a.find(x => typeof x === 'function'); setTimeout(() => fn({ metadata: { fromCache: true }, docChanges: () => [] }), 5); return () => {}; } }; };
      window.firebase.firestore = () => fs; })();"""
    out = []
    for label, extra, want_seed in (('empty cache, real map in the database', delay_real, False), ('empty cache, empty database', empty, True), ('normal load', '', False)):
        pg = page('hosted', extra=extra); pg.wait_for_timeout(2000)
        seeded = pg.evaluate('!!(window.__store["territories/_meta"] || {}).seeded && window.__store["territories/_meta"].seeded.slice(0, 4) >= "2026" && window.__writes.filter(w => w[0].startsWith("territories/")).length > 5')
        if seeded != want_seed: out.append(f'{label}: fresh map {"set up" if seeded else "not set up"}')
        out += pg.errors; close(pg)
    return out


def t_missing_gang():
    out = []
    for gid in [g for g in DATA['gangs']]:
        data = json.loads(json.dumps(DATA)); data['gangs'].pop(gid)
        pg = page(data=data); all_views(pg, lambda label: None)
        out += [f'without {gid}: {e}' for e in pg.errors]
        if pg.evaluate('document.body.innerText.includes("couldn\'t be shown")'): out.append(f'without {gid}: a view showed the data-fault message')
        close(pg)
    return out


def t_log_record_purchases():
    pg = page('claude')
    pc = pg.evaluate('Object.keys(S.battles).find(id => isPC(S.battles[id]))')
    if not pc:
        close(pg); return []
    r = pg.evaluate("""pcid => { const pc = S.battles[pcid]; const gid = Object.keys(pc.sheets || {})[0] || 'kyn'; const sh = ((pc.sheets ||= {})[gid] ||= {}); sh.actions ||= [];
      let a = sh.actions.find(x => x.kind === 'trade'); if (!a) { a = { id: 'pcaT', kind: 'trade', fighter: '', lines: [] }; sh.actions.push(a); } a.lines ||= [];
      const snap = () => JSON.parse(JSON.stringify(pc)), out = {};
      let p0 = snap(); a.lines.push({ id: 'tlX', type: 'buy', source: '', item: '', name: '', credits: '', tp: '', qty: 1 }); out.empty = actDiff('battles', p0, snap()).length;
      p0 = snap(); Object.assign(a.lines.at(-1), { source: 'tp', item: 'autogun', name: 'Autogun', credits: '15', tp: '1' }); out.bought = actDiff('battles', p0, snap()).map(x => x[1]).join(' ');
      p0 = snap(); a.lines.at(-1).credits = '20'; out.changed = actDiff('battles', p0, snap()).map(x => x[1]).join(' ');
      p0 = snap(); a.lines.pop(); out.removed = actDiff('battles', p0, snap()).map(x => x[1]).join(' ');
      return out; }""", pc)
    out = []
    if r['empty']: out.append('an empty purchase line was logged')
    if 'bought Autogun' not in r['bought']: out.append('buying was not logged: ' + r['bought'])
    if 'changed' not in r['changed'] or '20 credits' not in r['changed']: out.append('a price change was not logged: ' + r['changed'])
    if 'removed purchase' not in r['removed']: out.append('removing a purchase was not logged: ' + r['removed'])
    out += pg.errors; close(pg)
    return out


def t_laptop_build():
    f = os.path.join(TMP, 'laptop.html')
    subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'build_laptop.py'), sys.argv[1], f], check=True, stdout=subprocess.DEVNULL)
    ctx = BROWSER.new_context(); ctx.route('**/fonts.googleapis.com/**', lambda r: r.fulfill(body='', content_type='text/css'))
    pg = ctx.new_page(); errs = []; pg.on('pageerror', lambda e: errs.append(str(e)))
    pg.goto('file://' + f); pg.wait_for_timeout(1200)
    n = pg.evaluate('[S.mode, Object.keys(S.gangs).length, Object.keys(S.battles).length]')
    out = [] if n == ['local', len(DATA['gangs']), len(DATA['battles'])] else [f'laptop build opened with {n}']
    ctx.close()
    return out + errs


def t_change_back():
    """I save a record; someone else changes it, then changes it back to exactly what I saved: I must see their change-back,
    and my next edit must not undo it."""
    out = []
    for mode in ('hosted', 'claude'):
        pg = page(mode)
        bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
        pg.evaluate('id => { S.battles[id].post = "MINE A"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
        theirs = """([id, v]) => { const d = JSON.parse(JSON.stringify(window.__store['battles/' + id])); d.post = v; window.__remoteWrite('battles/' + id, d); }"""
        pg.evaluate(theirs, [bid, 'THEIRS B']); pg.wait_for_timeout(400)
        pg.evaluate(theirs, [bid, 'MINE A']); pg.wait_for_timeout(400)
        shown = pg.evaluate('id => S.battles[id].post', bid)
        pg.evaluate('id => { S.battles[id].pre = "edited"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
        stored = pg.evaluate('id => window.__store["battles/" + id].post', bid)
        if shown != 'MINE A': out.append(f'{mode}: after their change-back the log still shows "{shown}"')
        if stored != 'MINE A': out.append(f'{mode}: my next edit wrote "{stored}" over their change-back')
        out += pg.errors; close(pg)
    return out


def t_restore_point():
    """Opening a restore point taken from the current data must show no differences, and must not change any record
    (the one-time fixes it has already had are not run again). Also for restore points saved before they listed their fixes."""
    out = []
    pg = page('hosted')
    pg.evaluate('async () => { rpMade = false; await makeRestorePoint(); }')
    rid = pg.evaluate('Object.keys(window.__store).find(k => k.startsWith("restorepoints/"))')
    if not rid:
        close(pg); return ['no restore point was made']
    rid = rid.split('/')[1]
    for label, prep in (('new restore point', ''), ('restore point without a fix list', f'() => {{ delete window.__store["restorepoints/{rid}"].applied; }}')):
        if prep: pg.evaluate(prep)
        pg.evaluate('async id => { pendingRestore = null; await loadRestorePoint(id); }', rid); pg.wait_for_timeout(300)
        r = pg.evaluate("""() => { const p = pendingRestore; if (!p) return null;
          const changed = []; for (const k of ['gangs', 'battles', 'territories']) for (const id of Object.keys(p.d[k] || {})) if (id !== '_meta' && stable(p.d[k][id]) !== stable(S[k][id])) changed.push(k + '/' + id);
          return { rows: p.rows.length, changed, heading: document.querySelector('#restore-confirm b')?.textContent || '' }; }""")
        if r is None: out.append(f'{label}: did not open'); continue
        if r['rows']: out.append(f'{label}: shows {r["rows"]} differences with the data it was just taken from')
        if r['changed']: out.append(f'{label}: opening it changed {", ".join(r["changed"][:5])}')
        if not r['heading'].startswith('Restore point'): out.append(f'{label}: heading says "{r["heading"]}"')
    # every one-time fix must leave up-to-date data alone when run again
    again = pg.evaluate("""() => { const keep = { gangs: S.gangs, battles: S.battles, territories: S.territories, config: S.config }, out = [];
      for (const p of ROSTER_PATCHES) {
        S.gangs = JSON.parse(JSON.stringify(keep.gangs)); S.battles = JSON.parse(JSON.stringify(keep.battles)); S.territories = JSON.parse(JSON.stringify(keep.territories)); S.config = { applied: ROSTER_PATCHES.filter(x => x !== p).map(x => x.id) };
        applyRosterPatches();
        for (const k of ['gangs', 'battles']) for (const id of Object.keys(keep[k])) if (stable(JSON.parse(JSON.stringify(S[k][id]))) !== stable(keep[k][id])) out.push(p.id + ' changes ' + k + '/' + id);
      }
      Object.assign(S, keep); reindex(); return out; }""")
    out += ['running a fix again: ' + x for x in again if 'injury-table' not in x]
    out += pg.errors; close(pg)
    return out


def t_munda_same_day():
    """Munda XP typed in, then a battle logged later the same day: Should show counts that battle's XP; a battle logged
    earlier that day doesn't count (Munda already had it)."""
    pg = page()
    r = pg.evaluate("""() => { const g = Object.values(S.gangs).find(x => !x.npc), f = g.fighters.find(x => canEarnXp(x.id) && !isGone(x) && !isVehicleRole(x.id) && !x.mundaSkip);
      const today = localDay(), mk = (id, n) => ({ kind: 'conflict', id, date: today, scenario: id, gangs: [g.id], attacker: [], defender: [], injuries: [], participants: [], rewards: [{ id: 'r' + id, kind: 'xp', fighter: f.id, gang: g.id, amount: n }], events: [] });
      S.battles['b-early'] = mk('b-early', 5);           // logged before the Munda XP was typed (no time in its id: treated as earlier)
      AVAIL = null; setMundaXp(f.id, 40);
      S.battles[uid('b-')] = mk('later', 3);              // logged afterwards, same day
      for (const [id, b] of Object.entries(S.battles)) b.id = id;
      AVAIL = null; return mundaXpOf(f, career()[f.id]); }""")
    out = [] if r.get('since') == 3 else [f'XP since the Munda value: got {r.get("since")}, expected 3 (only the battle logged afterwards)']
    out += pg.errors; close(pg)
    return out


def views_of(pg):
    """Every view: the tabs, each gang page, each battle, and each gang's sheet of each post-cycle."""
    v = [{'label': 'battle list', 'tab': 'battles'}] + [{'label': 'tab ' + t, 'tab': t} for t in ('territories', 'equipment', 'skills', 'rules')]
    for g in pg.evaluate('Object.keys(S.gangs)'):
        if g == 'env': v.append({'label': 'tab env', 'tab': 'env'}); continue
        npc = pg.evaluate('g => !!S.gangs[g].npc', g); v.append({'label': ('npcs/' if npc else 'gangs/') + g, 'tab': 'npcs' if npc else 'gangs', 'gangView': g})
    for bid in pg.evaluate('Object.keys(S.battles)'):
        if pg.evaluate('id => isPC(S.battles[id])', bid):
            for g in pg.evaluate('pcGangIds()'): v.append({'label': bid + '/' + g, 'tab': 'battles', 'sel': bid, 'pcGang': g})
        else: v.append({'label': bid, 'tab': 'battles', 'sel': bid})
    return v


CONTROLS_JS = r"""
async ({ views, mode }) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const errs = []; let cur = '';
  window.addEventListener('error', e => errs.push(cur + ': ' + e.message));
  window.addEventListener('unhandledrejection', e => errs.push(cur + ': ' + (e.reason && e.reason.message || e.reason)));
  const ce = console.error; console.error = (...a) => { errs.push(cur + ': ' + a.map(String).join(' ').slice(0, 200)); ce(...a); };
  window.print = () => {}; window.confirm = () => true; window.alert = () => {}; window.prompt = () => null;
  const base = JSON.stringify({ gangs: S.gangs, battles: S.battles, territories: S.territories });
  const go = v => { S.tab = v.tab; S.sel = v.sel || null; if (v.gangView) { S.gangView = v.gangView; S.npcView = v.gangView; } if (v.pcGang) (S.pcTab ||= {})[v.sel] = v.pcGang; render(); };
  const reset = async v => { const d = JSON.parse(base); S.gangs = d.gangs; S.battles = d.battles; S.territories = d.territories; reindex(); AVAIL = null;
    S.confirmDel = null; S.copyText = ''; const o = document.querySelector('#print-overlay'); if (o) o.hidden = true; go(v); await sleep(10); };
  const pat = x => x.replace(/(^|\.)([a-z]+-)?[a-z0-9]*\d[a-z0-9-]*(?=\.|$)/gi, '$1*');
  const unsaved = () => { const out = [];
    for (const k of ['gangs', 'battles', 'territories']) for (const id of Object.keys(S[k])) {
      const a = stable(JSON.parse(JSON.stringify(S[k][id]))), b = window.__store[k + '/' + id] ? stable(window.__store[k + '/' + id]) : 'none'; if (a !== b) out.push(k + '/' + id); }
    return out; };
  const seen = new Set(), faults = [], notSaved = []; let done = 0;
  for (const v of views) {
    if (mode === 'click') {
      await reset(v);
      const sig = el => (v.sel ? (v.pcGang ? 'pc' : 'battle') : v.tab) + ':' + el.dataset.act + ':' + (el.dataset.kind || el.dataset.type || '');
      const n = document.querySelectorAll('#view [data-act]').length;
      for (let i = 0; i < n; i++) {
        await reset(v); const el = document.querySelectorAll('#view [data-act]')[i]; if (!el || el.dataset.act === 'loadBackup') continue;
        const k = sig(el); if (seen.has(k)) continue; seen.add(k); cur = v.label + ' → ' + el.dataset.act;
        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })); done++; await sleep(30);
        if (document.querySelector('#view').innerText.includes("couldn't be shown")) faults.push(cur);
      }
    } else {
      go(v); await sleep(300);
      const n = document.querySelectorAll('#view [data-bind]').length;
      for (let i = 0; i < n; i++) {
        const el = document.querySelectorAll('#view [data-bind]')[i]; if (!el) continue;
        const k = pat(el.dataset.bind) + ':' + (el.tagName === 'SELECT' ? 'sel' : el.type); if (seen.has(k)) continue; seen.add(k); cur = v.label + ' → ' + el.dataset.bind;
        if (el.tagName === 'SELECT') { const o = [...el.options].find(o => o.value && o.value !== el.value); if (!o) continue; el.value = o.value; el.dispatchEvent(new Event('change', { bubbles: true })); }
        else if (el.type === 'checkbox') { el.checked = !el.checked; el.dispatchEvent(new Event('change', { bubbles: true })); }
        else { el.value = el.type === 'number' ? '7' : el.type === 'date' ? '2026-11-20' : (el.value || '') + 'z'; el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); }
        done++; await sleep(1100);
        if (document.querySelector('#view').innerText.includes("couldn't be shown")) faults.push(cur);
        const u = unsaved(); if (u.length) notSaved.push(cur + ' (' + u.join(', ') + ')');
      }
    }
  }
  return { done, errs, faults, notSaved };
}"""


def t_every_button():
    """Press every kind of button in every view (data put back after each): nothing may error or break the view."""
    pg = page(); r = pg.evaluate(CONTROLS_JS, {'views': views_of(pg), 'mode': 'click'})
    out = [] if r['done'] >= 80 else [f'only {r["done"]} kinds of button found']
    out += list(dict.fromkeys(r['errs']))[:10] + ['data-fault message after ' + f for f in r['faults'][:10]] + pg.errors; close(pg)
    return out


def t_every_field():
    """Change every kind of field in every view (Claude copy, stand-in database): nothing may error, and the change
    must reach the database."""
    pg = page('claude'); r = pg.evaluate(CONTROLS_JS, {'views': views_of(pg), 'mode': 'fill'})
    out = [] if r['done'] > 150 else [f'only {r["done"]} kinds of field found']
    out += list(dict.fromkeys(r['errs']))[:10] + ['data-fault message after ' + f for f in r['faults'][:10]] + ['not saved: ' + f for f in r['notSaved'][:10]] + pg.errors; close(pg)
    return out


def t_report_text():
    """Every view, copied report and printout: no "undefined", "NaN", "[object Object]", "null", or a dash before a minus."""
    bad = re.compile(r'\bundefined\b|\bNaN\b|\[object Object\]|(?<![\w-])null(?![\w-])|– -\d')
    pg = page(); pg.evaluate('() => { window.print = () => {}; }'); out = []
    def scan(label, text):
        for m in bad.finditer(text or ''): out.append(f'{label}: …{text[max(0, m.start() - 40):m.end() + 20]}…'.replace('\n', ' | '))
    for v in views_of(pg):
        pg.evaluate("""v => { S.tab = v.tab; S.sel = v.sel || null; if (v.gangView) { S.gangView = v.gangView; S.npcView = v.gangView; } if (v.pcGang) (S.pcTab ||= {})[v.sel] = v.pcGang; S.copyText = ''; render(); }""", v)
        pg.wait_for_timeout(80)
        scan(v['label'], pg.evaluate("() => document.querySelector('#view').innerText + [...document.querySelectorAll('#view [title]')].map(e => e.title).join(' ')"))
        if pg.query_selector('#view [data-act="copyReport"]'):
            pg.evaluate("() => document.querySelector('#view [data-act=\"copyReport\"]').click()"); pg.wait_for_timeout(60)
            scan(v['label'] + ' copied text', pg.evaluate("S.copyText || ''"))
        for sel in ('#view [data-act="openPrint"]:not([data-all])', '#view [data-act="openPrint"][data-all="1"]'):
            if pg.query_selector(sel):
                pg.evaluate('s => document.querySelector(s).click()', sel); pg.wait_for_timeout(120)
                scan(v['label'] + ' printout', pg.evaluate("document.querySelector('#print-overlay')?.innerText || ''"))
                pg.evaluate("() => { const o = document.querySelector('#print-overlay'); if (o) o.hidden = true; }")
    out = list(dict.fromkeys(out))[:15] + pg.errors; close(pg)
    return out


FAIL_JS = """([code, times]) => { const od = db.doc.bind(db); let left = times;
  db.doc = p => { const r = od(p); if (p.startsWith('battles/')) { const s = r.set; r.set = async x => { if (left > 0) { left--; const e = new Error('x'); e.code = code; throw e; } return s(x); }; } return r; };
  if (db.runTransaction) { const rt = db.runTransaction.bind(db); db.runTransaction = async fn => { if (left > 0) { left--; const e = new Error('x'); e.code = code; throw e; } return rt(fn); }; } }"""


def t_failed_save():
    """A save that fails is kept, retried by itself and by Retry now, and closing warns meanwhile; when it finally goes
    through on the live site it is merged, so someone else's change made in the meantime survives. Not being allowed
    to edit is not retried. Hiding the page starts a waiting save at once."""
    out = []
    warns = "(() => { const e = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(e); return e.defaultPrevented; })()"
    for mode in ('hosted', 'claude'):
        pg = page(mode)
        bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))'); dbv = lambda f='post': pg.evaluate('([id, f]) => window.__store["battles/" + id][f]', [bid, f])
        pg.evaluate(FAIL_JS, ['unavailable', 2])
        pg.evaluate('id => { S.battles[id].post = "MINE"; save("battles", id); }', bid)
        try: pg.wait_for_selector('#save-retry', state='visible', timeout=4000)
        except Exception: pass
        if not pg.is_visible('#save-retry'): out.append(f'{mode}: no Retry now button after a failed save')
        if not pg.evaluate(warns): out.append(f'{mode}: closing the page with an unsaved change does not warn')
        pg.evaluate("""id => { const d = JSON.parse(JSON.stringify(window.__store['battles/' + id])); d.pre = 'THEIRS'; window.__remoteWrite('battles/' + id, d); }""", bid)
        pg.wait_for_timeout(8000)
        if dbv() != 'MINE': out.append(f'{mode}: the failed save was not retried by itself')
        if mode == 'hosted' and dbv('pre') != 'THEIRS': out.append(f'{mode}: the retried save overwrote a change someone else made meanwhile')
        if pg.evaluate(warns): out.append(f'{mode}: closing still warns after everything saved')
        pg.evaluate(FAIL_JS, ['internal', 1])
        pg.evaluate('id => { S.battles[id].post = "AGAIN"; save("battles", id); }', bid); pg.wait_for_timeout(1200)
        if pg.is_visible('#save-retry'): pg.click('#save-retry'); pg.wait_for_timeout(2500)  # Claude copy: may wait for its own lease to lapse
        if dbv() != 'AGAIN': out.append(f'{mode}: Retry now did not save')
        pg.evaluate(FAIL_JS, ['permission-denied', 1])
        pg.evaluate('id => { S.battles[id].post = "NOPE"; save("battles", id); }', bid); pg.wait_for_timeout(4500)
        if dbv() == 'NOPE' or pg.is_visible('#save-retry'): out.append(f'{mode}: a save the account isn\'t allowed to make was retried')
        pg.evaluate('id => { S.battles[id].post = "HIDDEN"; save("battles", id); Object.defineProperty(document, "hidden", { value: true, configurable: true }); document.dispatchEvent(new Event("visibilitychange")); }', bid)
        pg.wait_for_timeout(300)
        if dbv() != 'HIDDEN': out.append(f'{mode}: hiding the page did not start the waiting save')
        out += pg.errors; close(pg)
    return out


def t_reconnect():
    """When the database ends a live listener, the log says it isn't up to date (a later save mustn't hide that),
    reconnects by itself, then has everyone's changes, including a record deleted meanwhile; a save made while
    disconnected keeps the other person's change. Withdrawn access shows as read-only and isn't retried."""
    out = []
    for mode in ('claude', 'hosted'):
        pg = page(mode)
        ids = pg.evaluate('Object.keys(S.battles).filter(id => !isPC(S.battles[id]))'); a, gone = ids[0], ids[1]
        pg.evaluate('() => window.__endListeners("battles", "unavailable")'); pg.wait_for_timeout(200)
        if 'reconnecting' not in pg.inner_text('#save-state'): out.append(f'{mode}: status after the listener ended: "{pg.inner_text("#save-state")}"')
        theirs = """([id, f, v]) => { const d = JSON.parse(JSON.stringify(window.__store['battles/' + id])); d[f] = v; window.__remoteWrite('battles/' + id, d); }"""
        pg.evaluate(theirs, [a, 'post', 'THEIRS'])
        pg.evaluate('id => { delete window.__store["battles/" + id]; }', gone)
        pg.evaluate('id => { S.battles[id].pre = "MINE"; save("battles", id); }', a); pg.wait_for_timeout(1000)
        if 'reconnecting' not in pg.inner_text('#save-state'): out.append(f'{mode}: a save while disconnected made the status say "{pg.inner_text("#save-state")}"')
        if pg.evaluate('id => window.__store["battles/" + id].post', a) != 'THEIRS': out.append(f'{mode}: a save while disconnected overwrote the other person’s change')
        pg.wait_for_timeout(3000)
        st = pg.evaluate('id => [S.battles[id].post, S.battles[id].pre]', a)
        if st != ['THEIRS', 'MINE']: out.append(f'{mode}: after reconnecting the log shows {st}, expected their post and my pre')
        if pg.evaluate('id => !!S.battles[id]', gone): out.append(f'{mode}: a battle deleted while disconnected is still shown')
        if pg.inner_text('#save-state').strip() != 'All changes saved': out.append(f'{mode}: status after reconnecting: "{pg.inner_text("#save-state")}"')
        pg.evaluate(theirs, [a, 'post', 'LIVE AGAIN']); pg.wait_for_timeout(400)
        if pg.evaluate('id => S.battles[id].post', a) != 'LIVE AGAIN': out.append(f'{mode}: changes still don’t arrive after reconnecting')
        if mode == 'claude':
            # reconnecting when the new listener delivers in pages: nothing may vanish meanwhile, the open battle stays open
            pg.evaluate("id => { S.tab = 'battles'; S.sel = id; render(); window.__pagedNext = { battles: true }; window.__endListeners('battles', 'unavailable'); }", a)
            counts = []
            for _ in range(14): pg.wait_for_timeout(250); counts.append(pg.evaluate('Object.keys(S.battles).length'))
            if min(counts) < max(counts): out.append(f'{mode}: while reconnecting page by page the battle list shrank to {min(counts)} of {max(counts)}')
            if pg.evaluate('S.sel') != a: out.append(f'{mode}: reconnecting page by page closed the battle being viewed')
            if pg.inner_text('#save-state').strip() != 'All changes saved': out.append(f'{mode}: after reconnecting page by page the status says "{pg.inner_text("#save-state")}"')
            pg.evaluate('() => window.__endListeners("gangs", "revoked")'); pg.wait_for_timeout(2500)
            if 'Read-only' not in pg.inner_text('#save-state'): out.append(f'{mode}: withdrawn access shows "{pg.inner_text("#save-state")}"')
            n = pg.evaluate('() => (window.__listeners.gangs || []).length')
            if n != 1: out.append(f'{mode}: after access was withdrawn the log subscribed again ({n} listeners)')
        out += pg.errors; close(pg)
    return out


def t_save_error_codes():
    """Each kind of save error: the ones that can never succeed aren't retried and say what's wrong; busy, full and
    connection errors are retried and say which it is."""
    out = []
    cases = [('revoked', False, 'access to this log changed'), ('not_granted', False, "isn't allowed to save"), ('capability_disabled', False, "isn't available"),
             ('transform_error', False, "couldn't be prepared"), ('invalid_argument', False, 'view this log but not edit'), ('unauthenticated', False, 'signed out'),
             ('resource_exhausted', True, 'too many saves at once'), ('quota_exceeded', True, 'storage is full'), ('resource-exhausted', True, 'daily limit'), ('unavailable', True, 'connection problem')]
    pg = page('claude')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    for code, retried, words in cases:
        pg.evaluate(FAIL_JS, [code, 3])
        pg.evaluate('([id, v]) => { S.battles[id].post = v; save("battles", id); }', [bid, 'try ' + code])
        try: pg.wait_for_function('() => document.querySelector("#save-text").textContent.startsWith("Not saved")', timeout=5000)
        except Exception: pass
        text, shown = pg.inner_text('#save-text'), pg.is_visible('#save-retry')
        if words not in text: out.append(f'{code}: status says "{text}"')
        if shown != retried: out.append(f'{code}: {"no retry scheduled" if retried else "retried although it can never succeed"}')
        pg.evaluate('() => { for (const k of Object.keys(retryT)) { clearTimeout(retryT[k]); delete retryT[k]; } for (const k of Object.keys(dirty)) dirty[k] = false; }')
        pg.evaluate(FAIL_JS, [code, 0])
    out += pg.errors; close(pg)
    return out


def t_redraw_speed():
    """Sizing the notes boxes after a redraw happens in one go: on a phone-speed processor (4× slower) it takes under
    25 ms for every box on the Gangs tab and on a battle (one box at a time took 130–210 ms), and every box gets exactly
    the height that sizing them one at a time gives."""
    out = []
    pg = page(width=390, height=844)
    cdp = pg.context.new_cdp_session(pg); cdp.send('Emulation.setCPUThrottlingRate', {'rate': 4})
    bid = pg.evaluate('Object.values(S.battles).filter(b => !isPC(b)).sort((a, b) => b.date.localeCompare(a.date))[0].id')
    for label, setup in (('Gangs tab', "S.tab = 'gangs'"), ('newest battle', f"S.tab = 'battles'; S.sel = '{bid}'")):
        r = pg.evaluate(f"""() => {{ {setup}; render(); const v = document.querySelector('#view'), tas = [...v.querySelectorAll('textarea')];
          const one = tas.map(t => {{ t.style.height = ''; fitTextarea(t); return t.style.height; }});
          tas.forEach(t => t.style.height = ''); document.body.offsetHeight;
          const t0 = performance.now(); fitTextareas(tas, () => 0); const ms = performance.now() - t0;
          const differ = tas.filter((t, i) => t.style.height !== one[i]).length;
          return {{ ms, differ, n: tas.length }}; }}""")
        if r['ms'] > 25: out.append(f'{label}: sizing {r["n"]} notes boxes takes {round(r["ms"])} ms on a phone-speed processor')
        if r['differ']: out.append(f'{label}: {r["differ"]} of {r["n"]} notes boxes get a different height than before')
    cdp.send('Emulation.setCPUThrottlingRate', {'rate': 1})
    out += pg.errors; close(pg)
    return out


def t_status_while_saving():
    """The status line never says "All changes saved" while a change here is still waiting to save or being retried,
    even when other people's changes arrive meanwhile; it does once the change has saved."""
    out = []
    theirs = """([coll, id]) => { const d = JSON.parse(JSON.stringify(window.__store[coll + '/' + id])); d.note = 'THEIRS ' + Date.now(); window.__remoteWrite(coll + '/' + id, d); }"""
    for mode in ('hosted', 'claude'):
        pg = page(mode)
        bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
        other = pg.evaluate('id => Object.keys(S.battles).find(x => x !== id && !isPC(S.battles[x]))', bid)
        gid = pg.evaluate('Object.keys(S.gangs)[0]')
        txt = lambda: pg.inner_text('#save-text')
        # a change waiting out the pause before it saves
        pg.evaluate('id => { S.battles[id].post = "MINE"; save("battles", id); }', bid)
        pg.evaluate(theirs, ['battles', other]); pg.wait_for_timeout(100)
        if txt() == 'All changes saved': out.append(f'{mode}: says all saved while a change is waiting to save')
        pg.wait_for_timeout(1500)
        if txt() != 'All changes saved': out.append(f'{mode}: after the change saved the status says {txt()!r}')
        # a save that fails and is being retried
        pg.evaluate(FAIL_JS, ['unavailable', 50])
        pg.evaluate('id => { S.battles[id].post = "AGAIN"; save("battles", id); }', bid)
        try: pg.wait_for_selector('#save-retry', state='visible', timeout=6000)
        except Exception: out.append(f'{mode}: the failing save never showed Retry now')
        for coll, id in (('battles', other), ('gangs', gid)):
            pg.evaluate(theirs, [coll, id]); pg.wait_for_timeout(300)
            if txt() == 'All changes saved': out.append(f'{mode}: says all saved while a failed save is being retried (after a {coll} change arrived)')
        out += pg.errors; close(pg)
    return out


ODD_RECORDS = [
    ('battles', {'id': 'b-odd-gangs', 'date': '2026-11-02', 'gangs': 'kyn'}),
    ('battles', {'id': 'b-odd-events', 'date': '2026-11-02', 'gangs': ['kyn', 'fangs'], 'events': {}}),
    ('battles', {'id': 'b-odd-rewards', 'date': '2026-11-02', 'gangs': ['kyn', 'fangs'], 'rewards': [None]}),
    ('battles', {'id': 'b-odd-xp', 'date': '2026-11-02', 'gangs': ['kyn', 'fangs'], 'events': [None, {'id': 'e1', 'by': 'ghost', 'action': 'zzz'}], 'injuries': [None]}),
    ('battles', {'id': 'pc-odd', 'type': 'postcycle', 'date': '2026-11-03', 'sheets': {'kyn': {'actions': [{'id': 'a1', 'kind': 'nonsense', 'crew': None}, None]}, 'zzz': None}}),
    ('gangs', {'id': 'g-odd', 'name': 'Odd', 'fighters': [None, {'name': 'no id'}, {'id': 'g-odd-a', 'injuries': 'Hobbled'}]}),
]


def t_odd_records():
    """One record of an unexpected shape (a list stored as text or an object, empty entries in a list) never stops the log
    showing: every tab and battle still shows, whether the record is there on opening, arrives from someone else, or comes in
    a backup file. If the gang strip itself fails, the rest of the log still shows. Records of the right shape are untouched."""
    import copy
    out = []
    views = "() => { const v = []; for (const t of ['battles','gangs','npcs','env','territories','stats','equipment','skills','rules']) v.push([t, null]); for (const id of Object.keys(S.battles)) v.push(['battles', id]); return v; }"
    def check(pg, label):
        if pg.evaluate('!S.loaded') or 'Loading the campaign log' in pg.inner_text('#view'): out.append(f'{label}: stuck on Loading'); return
        for t, sel in pg.evaluate(views):
            err = pg.evaluate("([t, s]) => { try { S.tab = t; S.sel = s; render(); return ''; } catch (e) { return String(e); } }", [t, sel])
            txt = pg.inner_text('#view')
            if err or "couldn't be shown" in txt: out.append(f'{label}: {t}/{sel} failed {err or txt[:120]!r}'); return
    for kind, rec in ODD_RECORDS:
        for mode in ('local', 'claude', 'hosted'):
            d = copy.deepcopy(DATA); d[kind][rec['id']] = copy.deepcopy(rec)
            pg = page(mode, data=d); pg.wait_for_timeout(300)
            check(pg, f'{mode}, {rec["id"]} there on opening')
            if mode != 'local': out += [f'{mode} {rec["id"]}: {e}' for e in pg.errors]
            close(pg)
        pg = page('claude')
        pg.evaluate('([p, d]) => window.__remoteWrite(p, d)', [f'{kind}/{rec["id"]}', rec]); pg.wait_for_timeout(400)
        check(pg, f'{rec["id"]} arriving from someone else'); out += [f'arriving {rec["id"]}: {e}' for e in pg.errors]; close(pg)
    # a backup file holding all of them, plus entries that aren't records at all
    bk = copy.deepcopy(DATA); bk['app'] = 'long-salvage-log'; bk['version'] = 1
    for kind, rec in ODD_RECORDS: bk[kind][rec['id']] = copy.deepcopy(rec)
    bk['battles']['b-null'] = None; bk['gangs']['g-text'] = 'just text'
    path = '/tmp/odd-backup.json'; open(path, 'w').write(json.dumps(bk))
    pg = page('local')
    # Load backup must ask for the file picker; the file is then handed to it directly (headless Chromium sometimes doesn't
    # report the picker opening, though the page asked for it correctly).
    asked = pg.evaluate("() => { const fi = document.getElementById('backup-file'); let n = 0; fi.click = () => { n++; }; document.querySelector('[data-act=loadBackup]').click(); return n; }")
    if asked != 1: out.append('odd backup: Load backup did not open the file picker')
    pg.set_input_files('#backup-file', path); pg.wait_for_timeout(400)
    if not pg.is_visible('#restore-confirm'): out.append('odd backup: the compare screen did not open')
    else:
        pg.click('[data-act=replaceRestore]'); pg.wait_for_timeout(400); check(pg, 'odd backup loaded')
        if pg.evaluate("'b-null' in S.battles || 'g-text' in S.gangs"): out.append('odd backup: entries that are not records were taken in')
    out += [f'backup: {e}' for e in pg.errors]; close(pg)
    # the gang strip failing on its own
    pg = page('claude')
    err = pg.evaluate("() => { window.battleGangDeltas = () => { throw new Error('strip test'); }; try { S.tab = 'gangs'; render(); return ''; } catch (e) { return String(e); } }"); pg.wait_for_timeout(100)
    if err: out.append(f'strip failing: drawing the page stopped ({err})')
    txt = pg.inner_text('#view')
    if "couldn't be shown" in txt or 'Loading' in txt or len(txt) < 200: out.append(f'strip failing: the Gangs tab did not show ({txt[:80]!r})')
    close(pg)
    # records of the right shape are left exactly as they are
    pg = page('local')
    same = pg.evaluate("d => { if (typeof tidyRec !== 'function') return ['(no tidying at all)']; const out = []; for (const k of ['gangs','battles','territories']) for (const [id, r] of Object.entries(d[k])) { const c = JSON.parse(JSON.stringify(r)); if (tidyRec(c) || JSON.stringify(c) !== JSON.stringify(r)) out.push(k + '/' + id); } return out; }", DATA)
    if same: out.append(f'tidying changed records that were fine: {same[:5]}')
    close(pg)
    return out


def t_activity_owner():
    """Live site: Log record entries carry the signed-in account's email (which the database rules check), and the example
    rules only let an entry be added under your own account and never change the account on it."""
    out = []
    pg = page('hosted')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.battles[id].post = "logged"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
    pg.evaluate('id => { S.battles[id].post = "logged again"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
    acts = pg.evaluate("Object.entries(window.__store).filter(([p]) => p.startsWith('activity/')).map(([p, v]) => v)")
    if not acts: out.append('no Log record entry was written')
    for a in acts:
        if a.get('email') != 't@example.com': out.append(f'entry email is {a.get("email")!r}, not the signed-in account')
    out += pg.errors; close(pg)
    rules = open(os.path.join(ROOT, 'firestore.rules.example')).read()
    block = rules[rules.index('match /activity/'):]
    if 'allow create: if isPlayer() && request.resource.data.email == request.auth.token.email' not in block: out.append('rules: adding an entry is not limited to your own account')
    if 'request.resource.data.email == resource.data.email' not in block: out.append('rules: the account on an entry can be changed')
    if re.search(r'allow [^;]*\bcreate\b[^;]*: if isPlayer\(\);', block): out.append('rules: anyone may still add entries under any name')
    return out


def t_messages():
    """Messages at the bottom stay up long enough to read; a long one isn't replaced by the next message straight away (the next
    follows it); clicking dismisses; each message is also put where screen readers read it out."""
    out = []
    pg = page('claude')
    clash = "Someone else edited this at the same time. Their other changes were merged in; where you both changed the same thing, yours was kept."
    if pg.evaluate('m => toastMs(m)', clash) < 6000: out.append('the merge message is up for less than 6 s')
    if pg.evaluate('toastMs("Saved")') < 2200: out.append('short messages are up for less than 2.2 s')
    pg.evaluate('m => toast(m)', clash); pg.wait_for_timeout(600)
    pg.evaluate('toast("Kyn: +1 XP")'); pg.wait_for_timeout(100)
    if pg.inner_text('#toast') != clash: out.append('the long message was replaced straight away')
    if 'merged in' not in pg.inner_text('#sr-status'): out.append('the long message was not put where screen readers read it')
    pg.wait_for_timeout(4000)
    if not pg.is_visible('#toast') or pg.inner_text('#toast') != clash: out.append('the long message went before 4.5 s')
    pg.wait_for_timeout(2600)
    if pg.inner_text('#toast') != 'Kyn: +1 XP' or not pg.is_visible('#toast'): out.append(f'the waiting message did not follow: {pg.inner_text("#toast")!r}')
    if pg.inner_text('#sr-status').strip() != 'Kyn: +1 XP': out.append('the following message was not read out')
    pg.evaluate('m => toast(m)', clash); pg.wait_for_timeout(200); pg.click('#toast'); pg.wait_for_timeout(100)
    if pg.is_visible('#toast'): out.append('clicking did not dismiss the message')
    pg.evaluate('toast("One")'); pg.wait_for_timeout(100); pg.evaluate('toast("Two")'); pg.wait_for_timeout(100)
    if pg.inner_text('#toast') != 'Two': out.append('a short message held up the next one')
    pg.wait_for_timeout(2500)
    if pg.is_visible('#toast'): out.append('a short message stayed up too long')
    out += pg.errors; close(pg)
    return out


def t_panels_keyboard():
    """Log record, Restore points, the backup compare screen and the print preview: opening one moves keyboard focus into it,
    Escape closes it (a backup: same as Cancel), and focus goes back to the button it was opened from. Tab stays inside the
    print preview."""
    import copy
    out = []
    pg = page('hosted')
    inside = "sel => { const p = document.querySelector(sel); return !!p && (p === document.activeElement || p.contains(document.activeElement)); }"
    focused = "() => { const a = document.activeElement; return a ? (a.id || a.dataset.act || a.tagName) : ''; }"
    for btn, label in (('#act-btn', 'Log record'), ('#rp-btn', 'Restore points')):
        pg.wait_for_selector(btn, state='visible', timeout=12000)
        pg.focus(btn); pg.keyboard.press('Enter'); pg.wait_for_timeout(600)
        if not pg.evaluate(inside, '#restore-confirm'): out.append(f'{label}: focus did not move into the panel ({pg.evaluate(focused)})')
        pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
        if pg.is_visible('#restore-confirm'): out.append(f'{label}: Escape did not close it')
        if pg.evaluate(focused) != btn[1:]: out.append(f'{label}: focus went to {pg.evaluate(focused)!r}, not back to its button')
    # backup compare: Escape is Cancel; Apply puts focus back too
    bk = copy.deepcopy(DATA); bk['app'] = 'long-salvage-log'; bk['version'] = 1; bk['saved'] = '2026-11-20T10:00:00Z'
    bk['gangs']['kyn']['player'] = 'Someone else'; bk['gangs']['kyn']['updated'] = '2099-01-01T00:00:00Z'
    path = '/tmp/kb-backup.json'; open(path, 'w').write(json.dumps(bk))
    for how in ('Escape', 'apply'):
        # Enter on Load backup must ask for the file picker; the file is then handed to it directly (headless Chromium
        # sometimes doesn't report the picker opening, though the page asked for it correctly).
        pg.evaluate("() => { const fi = document.getElementById('backup-file'); if (fi.__asked !== undefined) return; fi.__asked = 0; const oc = fi.click.bind(fi); fi.click = () => { fi.__asked++; if (navigator.userActivation.isActive) oc(); }; }")
        pg.focus('[data-act=loadBackup]'); before = pg.evaluate("document.getElementById('backup-file').__asked")
        pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
        if pg.evaluate("document.getElementById('backup-file').__asked") != before + 1: out.append(f'backup ({how}): Enter on Load backup did not open the file picker')
        pg.set_input_files('#backup-file', path); pg.wait_for_timeout(500)
        if not pg.evaluate(inside, '#restore-confirm'): out.append(f'backup ({how}): focus did not move into the compare screen')
        if how == 'Escape':
            pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
            if pg.evaluate('pendingRestore !== null') or pg.is_visible('#restore-confirm'): out.append('backup: Escape did not cancel')
        else:
            pg.focus('#restore-confirm [data-act=confirmRestore]'); pg.keyboard.press('Enter'); pg.wait_for_timeout(300)
        if pg.evaluate(focused) != 'loadBackup': out.append(f'backup ({how}): focus went to {pg.evaluate(focused)!r}, not back to Load backup')
    # print preview
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(200)
    pg.focus('#view [data-act=openPrint]'); pg.keyboard.press('Enter'); pg.wait_for_timeout(300)
    for k in ['Tab'] * 5 + ['Shift+Tab'] * 5:
        pg.keyboard.press(k)
        if not pg.evaluate(inside, '#print-overlay'): out.append(f'print: {k} left the preview ({pg.evaluate(focused)})'); break
    pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
    if pg.is_visible('#print-overlay'): out.append('print: Escape did not close it')
    if pg.evaluate(focused) != 'openPrint': out.append(f'print: focus went to {pg.evaluate(focused)!r}, not back to Print report')
    out += pg.errors; close(pg)
    return out


ON_TOP = "sel => { const t = document.querySelector(sel); if (!t || !t.getClientRects().length) return 'not shown'; const r = t.getBoundingClientRect(); const e = document.elementFromPoint(r.left + r.width / 2, Math.min(r.top + r.height / 2, innerHeight - 2)); return e === t || t.contains(e) ? 'on top' : 'hidden behind ' + ((e && (e.id || e.className)) || '?'); }"


def t_print_feedback():
    """From the print preview: messages show on top of it, and when the browser blocks copying, Copy as text shows the report
    text, selected, inside the preview. Reopening the preview starts without it. Printing leaves it out."""
    out = []
    for mode in ('claude', 'hosted'):
        pg = page(mode)
        bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
        pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(200)
        pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(200)
        pg.evaluate('toast("A message")'); pg.wait_for_timeout(100)
        if pg.evaluate(ON_TOP, '#toast') != 'on top': out.append(f'{mode}: a message is {pg.evaluate(ON_TOP, "#toast")} over the print preview')
        pg.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(new Error('blocked')); }")
        pg.click('#print-overlay [data-act=copyReport]'); pg.wait_for_timeout(300)
        where = pg.evaluate(ON_TOP, '#print-copybox')
        if where != 'on top': out.append(f'{mode}: copying blocked, the report text is {where}')
        else:
            if pg.evaluate("document.activeElement.id") != 'print-copybox': out.append(f'{mode}: the report text box was not focused')
            sel = pg.evaluate("(() => { const t = document.getElementById('print-copybox'); return t.selectionEnd - t.selectionStart; })()")
            if sel < 50 or sel != pg.evaluate("document.getElementById('print-copybox').value.length"): out.append(f'{mode}: the report text was not all selected ({sel})')
            if 'PRE BATTLE' not in pg.evaluate("document.getElementById('print-copybox').value"): out.append(f'{mode}: the box does not hold the report text')
        pg.emulate_media(media='print')
        if pg.evaluate("(() => { const e = document.getElementById('print-copy'); return e.getClientRects().length > 0; })()"): out.append(f'{mode}: the copy box would be printed')
        pg.emulate_media(media='screen')
        pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
        pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(200)
        if pg.is_visible('#print-copy'): out.append(f'{mode}: the copy box was still there when the preview was reopened')
        out += pg.errors; close(pg)
    return out


def t_message_size():
    """A long message uses the screen's width on a phone (not half of it) and stays a readable width on a large screen."""
    out = []
    clash = "Someone else edited this at the same time. Their other changes were merged in; where you both changed the same thing, yours was kept."
    for w, h in ((320, 640), (390, 844), (1400, 900)):
        pg = page('claude', width=w, height=h)
        pg.evaluate('m => toast(m)', clash); pg.wait_for_timeout(100)
        r = pg.evaluate("(() => { const r = document.getElementById('toast').getBoundingClientRect(); return [r.left, r.right, r.width, r.height]; })()")
        if r[0] < 8 or r[1] > w - 8: out.append(f'{w}px: the message runs off the screen ({r})')
        if w < 600 and r[2] < w - 60: out.append(f'{w}px: the message is only {round(r[2])}px wide')
        if w < 600 and r[3] > 120: out.append(f'{w}px: the message is {round(r[3])}px tall')
        if w >= 600 and r[2] > 600: out.append(f'{w}px: the message is {round(r[2])}px wide, too wide to read comfortably')
        out += pg.errors; close(pg)
    return out


def t_sign_out():
    """Live site: signing out (and Use a different account) clears the copy of the log the browser keeps, then signs out."""
    out = []
    pg = page('hosted')
    pg.evaluate("sessionStorage.removeItem('__fbcalls')")
    pg.evaluate("document.querySelector('[data-act=signOut]').click()"); pg.wait_for_timeout(1500)
    calls = pg.evaluate("JSON.parse(sessionStorage.getItem('__fbcalls') || '[]')")
    if calls[:3] != ['terminate', 'clearPersistence', 'signOut']: out.append(f'Sign out did: {calls}')
    pg.evaluate("sessionStorage.removeItem('__fbcalls')")
    pg.evaluate("document.getElementById('gate-other').onclick()"); pg.wait_for_timeout(1500)
    calls = pg.evaluate("JSON.parse(sessionStorage.getItem('__fbcalls') || '[]')")
    if calls[:3] != ['terminate', 'clearPersistence', 'signOut']: out.append(f'Use a different account did: {calls}')
    # clearing fails (another tab still open): signing out still happens
    pg.evaluate("sessionStorage.removeItem('__fbcalls')")
    pg.evaluate("() => { const fs = window.firebase.firestore(); fs.clearPersistence = async () => { throw Object.assign(new Error('open elsewhere'), { code: 'failed-precondition' }); }; document.querySelector('[data-act=signOut]').click(); }"); pg.wait_for_timeout(1500)
    calls = pg.evaluate("JSON.parse(sessionStorage.getItem('__fbcalls') || '[]')")
    if 'signOut' not in calls: out.append(f'when clearing failed, signing out did not happen: {calls}')
    out += [e for e in pg.errors if 'open elsewhere' not in e]; close(pg)
    return out


def t_claude_no_db():
    """Claude copy that can't reach its database (not signed in, not allowed, or no answer in time): a clear screen with a
    Reload button, never an empty log that saves in this browser. The live site's own offline screen has Reload too."""
    out = []
    for label, use in (('database refused', 'async n => null'), ('no answer for a while', 'n => new Promise(ok => setTimeout(() => ok(null), 1500))'),
                       ('asking failed', 'async n => { throw new Error("not served"); }')):
        pg = page('claude', extra=f'window.claude = {{ use: {use} }};'); pg.wait_for_timeout(1800)
        if not pg.is_visible('#gate'): out.append(f'{label}: no screen saying the log can\'t be reached (mode {pg.evaluate("S.mode")})')
        else:
            t = pg.inner_text('#gate-text')
            if 'shared database' not in t or 'signed in to Claude' not in t: out.append(f'{label}: the screen says {t!r}')
            if not pg.is_visible('#gate-reload'): out.append(f'{label}: no Reload button')
            if pg.is_visible('#gate-signin') or pg.is_visible('#gate-other'): out.append(f'{label}: Google sign-in buttons shown')
        if pg.evaluate('S.mode') == 'local' or pg.evaluate('localStorage.getItem("long-salvage-log-v1")'): out.append(f'{label}: fell back to saving in this browser')
        if label == 'database refused' and pg.is_visible('#gate-reload'):
            pg.evaluate("sessionStorage.setItem('reloaded', '1')"); pg.click('#gate-reload'); pg.wait_for_timeout(800)
            if pg.evaluate("performance.getEntriesByType('navigation')[0].type") != 'reload': out.append('Reload did not reload the page')
        out += pg.errors; close(pg)
    # the laptop copy (no Claude, no Firebase) still works from the browser
    pg = page('local')
    if pg.is_visible('#gate') or pg.evaluate('S.mode') != 'local' or not pg.evaluate('Object.keys(S.battles).length'): out.append('the laptop copy no longer opens on its own')
    out += pg.errors; close(pg)
    # live site offline screen offers Reload
    pg = page('hosted', extra='window.firebase.firestore = () => { throw new Error("offline"); };'); pg.wait_for_timeout(500)
    if not pg.is_visible('#gate'): out.append('live site without its database: no screen')
    elif not pg.is_visible('#gate-reload') or pg.is_visible('#gate-signin'): out.append('live site offline screen: Reload missing or sign-in shown')
    close(pg)
    return out


def t_no_access():
    """Claude copy refused access before the log loaded: a screen saying so with Reload, not "Loading…" for ever. Losing access
    once the log is showing keeps it on screen, marked read-only."""
    out = []
    refuse = """const __c = __fs.collection.bind(__fs); __fs.collection = n => { const q = __c(n); q.onSnapshot = (ok, bad) => { setTimeout(() => bad(Object.assign(new Error('no'), { code: '%s' })), 50); return () => {}; }; return q; };"""
    for code in ('not_granted', 'revoked'):
        pg = page('claude', extra=refuse % code); pg.wait_for_timeout(800)
        if not pg.is_visible('#gate'): out.append(f'{code} on opening: no screen ({pg.inner_text("#view")[:40]!r}, status {pg.inner_text("#save-text")!r})')
        else:
            if "don't have access" not in pg.inner_text('#gate-text'): out.append(f'{code}: the screen says {pg.inner_text("#gate-text")!r}')
            if not pg.is_visible('#gate-reload') or pg.is_visible('#gate-signin'): out.append(f'{code}: Reload missing or sign-in shown')
        out += pg.errors; close(pg)
    pg = page('claude'); pg.evaluate("window.__endListeners('battles', 'revoked')"); pg.wait_for_timeout(500)
    if pg.is_visible('#gate'): out.append('losing access part-way through hid the log')
    if 'Read-only' not in pg.inner_text('#save-text'): out.append(f'losing access part-way through: status {pg.inner_text("#save-text")!r}')
    out += pg.errors; close(pg)
    return out


def t_tab_keys():
    """The tab bar behaves like tabs: Left/Right (wrapping) and Home/End move between tabs and open them, only the selected tab
    is a Tab stop, and the content is labelled by the selected tab. Clicking still works."""
    out = []
    pg = page('claude')
    names = pg.evaluate("[...document.querySelectorAll('#tabs [role=tab]')].map(b => b.dataset.tab)")
    state = lambda: pg.evaluate("[S.tab, document.activeElement.dataset.tab, document.getElementById('view').getAttribute('aria-labelledby'), [...document.querySelectorAll('#tabs [role=tab]')].filter(b => b.tabIndex === 0).map(b => b.dataset.tab), document.querySelector('#tabs [aria-selected=true]').dataset.tab]")
    def expect(t, how):
        st = state()
        if st != [t, t, 'tab-' + t, [t], t]: out.append(f'{how}: expected {t}, got {st}')
    pg.evaluate("openTab('battles')"); pg.focus('#tab-battles')
    pg.keyboard.press('ArrowRight'); expect(names[1], 'Right')
    pg.keyboard.press('ArrowLeft'); expect(names[0], 'Left')
    pg.keyboard.press('ArrowLeft'); expect(names[-1], 'Left from the first wraps')
    pg.keyboard.press('ArrowRight'); expect(names[0], 'Right from the last wraps')
    pg.keyboard.press('End'); expect(names[-1], 'End')
    pg.keyboard.press('Home'); expect(names[0], 'Home')
    if pg.evaluate("document.getElementById('view').getAttribute('role')") != 'tabpanel': out.append('the content is not marked as the tab panel')
    if pg.evaluate("[...document.querySelectorAll('#tabs [role=tab]')].some(b => b.getAttribute('aria-controls') !== 'view' || !document.getElementById(b.id) || b.id !== 'tab-' + b.dataset.tab)"): out.append('a tab is not linked to the content')
    pg.click('#tab-territories'); pg.wait_for_timeout(100)
    if pg.evaluate('S.tab') != 'territories' or pg.evaluate("document.getElementById('view').getAttribute('aria-labelledby')") != 'tab-territories': out.append('clicking a tab no longer opens it')
    # arrow keys inside the content don't move tabs
    pg.evaluate("openTab('gangs')"); pg.focus('#view input, #view textarea, #view select'); pg.keyboard.press('ArrowRight')
    if pg.evaluate('S.tab') != 'gangs': out.append('arrow keys in a field changed the tab')
    out += pg.errors; close(pg)
    return out


def t_firestore_restart():
    """Live site, with the stand-in behaving like Firebase keeping its copy in the browser: after a live connection is cut off
    and started again with nothing changed meanwhile, the status goes back to "All changes saved"; changes still arrive and
    saves still work. The Claude copy is unaffected."""
    out = []
    pg = page('hosted', extra='window.__firestoreCache = true;')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    for coll in ('battles', 'gangs'):
        pg.evaluate('c => window.__endListeners(c, "internal")', coll); pg.wait_for_timeout(300)
        if 'Not up to date' not in pg.inner_text('#save-text'): out.append(f'{coll}: cut off, the status says {pg.inner_text("#save-text")!r}')
        pg.wait_for_timeout(4000)
        if pg.inner_text('#save-text') != 'All changes saved' or not pg.evaluate('c => live[c]', coll): out.append(f'{coll}: 4 s after starting again the status says {pg.inner_text("#save-text")!r}')
    pg.evaluate("""id => { const d = JSON.parse(JSON.stringify(window.__store['battles/' + id])); d.pre = 'THEIRS-AFTER'; window.__remoteWrite('battles/' + id, d); }""", bid); pg.wait_for_timeout(300)
    if pg.evaluate('id => S.battles[id].pre', bid) != 'THEIRS-AFTER': out.append("someone else's change didn't arrive after starting again")
    pg.evaluate('id => { S.battles[id].post = "MINE-AFTER"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
    if pg.evaluate("id => window.__store['battles/' + id].post", bid) != 'MINE-AFTER': out.append("a save after starting again didn't reach the database")
    if pg.inner_text('#save-text') != 'All changes saved': out.append(f'after saving: {pg.inner_text("#save-text")!r}')
    out += pg.errors; close(pg)
    return out


def t_old_safari_restore():
    """A browser that can't unpack restore points (Safari before 16.4) says so plainly instead of a bare "Couldn't open"."""
    out = []
    pg = page('hosted')
    pg.evaluate('async () => { rpMade = false; await makeRestorePoint(); }')
    rid = pg.evaluate('Object.keys(window.__store).find(k => k.startsWith("restorepoints/"))')
    if not rid or 'gz' not in pg.evaluate('k => window.__store[k]', rid): out.append('no packed restore point to try'); close(pg); return out
    pg.evaluate('() => { delete window.DecompressionStream; }')
    pg.evaluate('showRestorePoints()'); pg.wait_for_timeout(500)
    pg.click('#restore-confirm [data-act=rpLoad]'); pg.wait_for_timeout(400)
    t = pg.inner_text('#toast')
    if 'too old to open restore points' not in t: out.append(f'the message was {t!r}')
    if pg.evaluate('pendingRestore !== null'): out.append('a restore was set up anyway')
    out += pg.errors; close(pg)
    return out


def t_stale_browser_copy():
    """Live site opened on a slow connection with an out-of-date copy in the browser: the log shows straight away (Log record
    and Restore points buttons too), but the day's restore point and one-time data fixes wait for the database's own version."""
    import gzip, base64
    out = []
    extra = """
    const __fsx = window.firebase.firestore(), __col = __fsx.collection.bind(__fsx); window.__serverAfter = 12000;
    __fsx.collection = n => { const q = __col(n); if (!['gangs','battles','territories'].includes(n)) return q;
      q.onSnapshot = (...a) => { const fn = a.find(x => typeof x === 'function');
        const docs = () => Object.entries(window.__store).filter(([p]) => p.split('/')[0] === n).map(([p, d]) => ({ id: p.split('/')[1], exists: true, data: () => { const c = JSON.parse(JSON.stringify(d)); if (p === 'battles/b-2026-03-08' && !window.__serverIn) c.post = 'OLD COPY IN THE BROWSER'; return c; } }));
        setTimeout(() => { const all = docs(); fn({ docs: all, metadata: { fromCache: true }, docChanges: () => all.map(doc => ({ type: 'added', doc })) }); }, 20);
        setTimeout(() => { window.__serverIn = true; const all = docs(); fn({ docs: all, metadata: { fromCache: false }, docChanges: () => all.filter(d => d.id === 'b-2026-03-08').map(doc => ({ type: 'modified', doc })) }); }, window.__serverAfter);
        return () => {}; };
      return q; };
    """
    pg = page('hosted', extra=extra)
    if not pg.evaluate('S.loaded'): out.append('the log did not show from the browser copy')
    if not pg.is_visible('#act-btn') or not pg.is_visible('#rp-btn'): out.append('Log record / Restore points buttons waited for the database')
    pg.wait_for_timeout(10000)
    if pg.evaluate("Object.keys(window.__store).some(k => k.startsWith('restorepoints/'))"): out.append('a restore point was made before the database answered')
    if pg.evaluate('onlinePatched'): out.append('one-time data fixes ran on the browser copy')
    pg.wait_for_timeout(11000)
    if not pg.evaluate('onlinePatched'): out.append('one-time data fixes never ran after the database answered')
    rp = pg.evaluate("Object.entries(window.__store).filter(([k]) => k.startsWith('restorepoints/')).map(([k, v]) => v)")
    if not rp: out.append('no restore point after the database answered')
    else:
        r = rp[0]; data = json.loads(gzip.decompress(base64.b64decode(r['gz'])) if r.get('gz') else r['json'])
        if data['battles']['b-2026-03-08'].get('post') != DATA['battles']['b-2026-03-08'].get('post'): out.append(f"the restore point holds {data['battles']['b-2026-03-08'].get('post')!r}")
    out += pg.errors; close(pg)
    return out


def t_random_edits():
    """Two people editing the same battles at once, at random moments and with a slow database: my edits and theirs (to
    different fields) all survive, in the database and on screen, on the live site and in the Claude copy. "They" save the
    way another copy of the log does (a transaction on the live site, a lease in the Claude copy)."""
    import random
    out = []
    MINE, THEIRS = ['post', 'pre'], ['notes', 'treachResult']
    for mode in ('hosted', 'claude'):
        for seed in (10, 11, 12):
            rnd = random.Random(seed); pg = page(mode); pg.evaluate(f'window.__lat = {rnd.choice([200, 400])}')
            bids = pg.evaluate('Object.keys(S.battles).filter(id => !isPC(S.battles[id])).slice(0, 3)')
            want = {}
            for step in range(36):
                b = rnd.choice(bids)
                if rnd.random() < 0.5:
                    f = rnd.choice(MINE); want[(b, f)] = v = f'L{step}'
                    pg.evaluate('([b, f, v]) => { S.battles[b][f] = v; save("battles", b); }', [b, f, v])
                else:
                    f = rnd.choice(THEIRS); want[(b, f)] = v = f'R{step}'
                    pg.evaluate('([b, f, v, how]) => { window.__remoteSave("battles/" + b, d => { d[f] = v; d.updated = new Date().toISOString(); }, how); }', [b, f, v, 'lease' if mode == 'claude' else 'tx'])
                pg.wait_for_timeout(rnd.choice([0, 5, 30, 120, 400, 700]))
            # let both sides finish saving (the test saves far faster than people type, so queues build up)
            for _ in range(60):
                if pg.evaluate('window.__remotePending === 0 && !Object.values(dirty).some(Boolean)'): break
                pg.wait_for_timeout(1000)
            pg.wait_for_timeout(1500)
            lost = []
            for (b, f), v in want.items():
                got_db = pg.evaluate('([b, f]) => window.__store["battles/" + b][f]', [b, f]); got_screen = pg.evaluate('([b, f]) => S.battles[b][f]', [b, f])
                if got_db != v or got_screen != v: lost.append(f'{b}.{f} wanted {v}: database {got_db}, screen {got_screen}')
            if lost: out.append(f'{mode} seed {seed}: {len(lost)} edit(s) lost: {lost[:3]}')
            if pg.inner_text('#save-text') != 'All changes saved': out.append(f'{mode} seed {seed}: status {pg.inner_text("#save-text")!r}')
            out += pg.errors; close(pg)
    # Claude copy where leases aren't offered: saving still works, as a plain write; a brand-new record is written straight away
    pg = page('claude', extra='const __d = __fs.doc.bind(__fs); __fs.doc = p => { const r = __d(p); delete r.acquire; return r; };')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.battles[id].post = "NO LEASE"; save("battles", id); }', bid); pg.wait_for_timeout(1500)
    if pg.evaluate('id => window.__store["battles/" + id].post', bid) != 'NO LEASE': out.append('without leases, a save did not reach the database')
    out += pg.errors; close(pg)
    # hiding the page right after a save still saves at once (no waiting for this browser's own lease to lapse)
    pg = page('claude')
    bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
    pg.evaluate('id => { S.battles[id].post = "FIRST"; save("battles", id); }', bid); pg.wait_for_timeout(900)
    pg.evaluate('id => { S.battles[id].post = "THEN HIDDEN"; save("battles", id); Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true }); Object.defineProperty(document, "hidden", { value: true, configurable: true }); document.dispatchEvent(new Event("visibilitychange")); }', bid)
    pg.wait_for_timeout(500)
    if pg.evaluate('id => window.__store["battles/" + id].post', bid) != 'THEN HIDDEN': out.append('hiding the page right after a save did not save at once')
    out += pg.errors; close(pg)
    pg = page('claude')
    pg.evaluate('() => { S.battles["b-brand-new"] = { id: "b-brand-new", date: "2026-11-27", gangs: ["kyn", "fangs"], events: [] }; save("battles", "b-brand-new"); }'); pg.wait_for_timeout(1500)
    if not pg.evaluate('!!window.__store["battles/b-brand-new"]'): out.append('a new battle was not saved')
    out += pg.errors; close(pg)
    return out


def t_lease_clock():
    """Claude copy on a device whose clock is 10 minutes behind or ahead of the database's: saves to the same battle, one
    after another and with someone else saving it too, each go through within a couple of seconds."""
    out = []
    for label, shift in (('device clock 10 min behind', 600000), ('device clock 10 min ahead', -600000)):
        extra = "const __d = __fs.doc.bind(__fs); __fs.doc = p => { const r = __d(p); const a = r.acquire; r.acquire = async o => { const x = await a(o); if (x.expiresAt) x.expiresAt = new Date(Date.parse(x.expiresAt) + %d).toISOString(); return x; }; return r; };" % shift
        pg = page('claude', extra=extra)
        bid = pg.evaluate('Object.keys(S.battles).find(id => !isPC(S.battles[id]))')
        for i, v in enumerate(('ONE', 'TWO', 'THREE')):
            if i == 2: pg.evaluate('id => { window.__remoteSave("battles/" + id, d => { d.notes = "THEIRS"; }, "lease"); }', bid)
            pg.evaluate('([id, v]) => { S.battles[id].post = v; save("battles", id); }', [bid, v]); pg.wait_for_timeout(2500)
            if pg.evaluate('id => window.__store["battles/" + id].post', bid) != v: out.append(f'{label}: save {v} still waiting after 2.5 s ({pg.inner_text("#save-text")!r})')
        pg.wait_for_timeout(1500)
        if pg.evaluate('id => window.__store["battles/" + id].notes', bid) != 'THEIRS': out.append(f"{label}: someone else's save was lost")
        out += pg.errors; close(pg)
    return out


CONTRAST_JS = r"""() => {
  const parse = c => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number); return [p[0], p[1], p[2], p[3] ?? 1]; };
  const lum = ([r, g, b]) => { const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }; return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const bgOf = el => { let layers = []; for (let e = el; e; e = e.parentElement) { const s = getComputedStyle(e); if (s.backgroundImage !== 'none') return null; const c = parse(s.backgroundColor); if (c && c[3] > 0) { layers.push(c); if (c[3] >= 1) break; } }
    let out = [255, 255, 255]; for (const c of layers.reverse()) out = out.map((v, i) => v * (1 - c[3]) + c[i] * c[3]); return out; };
  const res = {};
  for (const el of document.querySelectorAll('#view *, header *, nav *')) {
    if (!el.offsetParent) continue;
    const own = [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()); if (!own) continue;
    const s = getComputedStyle(el); const fg = parse(s.color); const bg = bgOf(el); if (!fg || !bg) continue;
    const f = fg.slice(0, 3).map((v, i) => v * fg[3] + bg[i] * (1 - fg[3]));
    const L1 = lum(f), L2 = lum(bg), ratio = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
    const size = parseFloat(s.fontSize), bold = parseInt(s.fontWeight) >= 700, large = size >= 24 || (bold && size >= 18.66);
    const need = large ? 3 : 4.5;
    if (ratio < need) { const k = (el.className && typeof el.className === 'string' ? el.tagName.toLowerCase() + '.' + el.className.split(' ')[0] : el.tagName.toLowerCase()) + ' ' + s.color + ' on rgb(' + bg.map(Math.round).join(',') + ')';
      res[k] ||= { ratio: Math.round(ratio * 100) / 100, need, n: 0, eg: el.textContent.trim().slice(0, 40), size }; res[k].n++; }
  }
  return res;
}"""


def t_contrast():
    """Every piece of visible text on every tab, a battle and a post-cycle meets the usual contrast standard against its
    background (4.5 to 1, or 3 to 1 for large text), in the light and the dark theme."""
    out = []
    for scheme in ('light', 'dark'):
        pg = page('claude'); pg.emulate_media(color_scheme=scheme); pg.evaluate('render()')
        views = pg.evaluate("() => { const v = []; for (const t of ['battles','gangs','npcs','env','territories','equipment','skills','rules']) v.push([t, null]); for (const id of Object.keys(S.battles)) v.push(['battles', id]); return v; }")
        seen = {}
        for t, sel in views:
            pg.evaluate('([t, s]) => { S.tab = t; S.sel = s; render(); }', [t, sel]); pg.wait_for_timeout(60)
            for k, v in pg.evaluate(CONTRAST_JS).items(): seen.setdefault(k, dict(v, where=f'{t}/{sel}'))
        for k, v in sorted(seen.items(), key=lambda kv: kv[1]['ratio']):
            out.append(f"{scheme}: {k}: contrast {v['ratio']} (needs {v['need']}), e.g. {v['eg']!r} on {v['where']}")
        out += pg.errors; close(pg)
    return out


def t_custom_sequence():
    """Campaign Battle sequence: Custom can be chosen for Deployment, Objective, each gang's Side Job and Crew; a box to write
    the rules appears where the description goes; it saves, survives a reload, shows in the battle's name and both reports;
    a D6 roll still takes precedence. All D6 boxes and dropdowns, side jobs included, line up."""
    out = []
    pg = page('claude')
    bid = pg.evaluate("Object.keys(S.battles).find(id => usesConflictSeq(S.battles[id]))")
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(200)
    lefts = lambda sel: pg.evaluate(f"[...document.querySelectorAll('#view .conflict {sel}')].map(s => Math.round(s.getBoundingClientRect().left))")
    for sel in ('.cs-pick', '.dice'):
        l = lefts(sel)
        if len(l) < 5 or len(set(l)) != 1: out.append(f'{sel} not lined up: {l}')
    gids = pg.evaluate('id => conflictGangs(S.battles[id])', bid)
    texts = {'b-deployPick': ('b-deployCustom', 'deployCustom', 'Deploy within 4" of the bridge'), 'b-objectivePick': ('b-objectiveCustom', 'objectiveCustom', 'Hold the reactor for two rounds'),
             'b-crewPick': ('b-crewCustom', 'crewCustom', 'Five fighters each, chosen')}
    for sel, (box, field, text) in texts.items():
        if 'custom' not in pg.eval_on_selector(f'#{sel}', 'e => [...e.options].map(o => o.value)'): out.append(f'{sel}: no Custom choice'); continue
        pg.select_option(f'#{sel}', 'custom'); pg.wait_for_timeout(150)
        if not pg.is_visible(f'#{box}'): out.append(f'{sel}: no box for the custom rules'); continue
        pg.fill(f'#{box}', text)
    for gid in gids:
        pg.select_option(f'#sj-{gid}-pick', 'custom'); pg.wait_for_timeout(150)
        if not pg.is_visible(f'#sj-{gid}-custom'): out.append(f'side job {gid}: no box for the custom rules'); continue
        pg.fill(f'#sj-{gid}-custom', f'Custom job for {gid}')
    for l in (lefts('.cs-pick'),):
        if len(set(l)) != 1: out.append(f'dropdowns not lined up with Custom chosen: {l}')
    pg.wait_for_timeout(1500)
    rec = pg.evaluate('id => window.__store["battles/" + id]', bid)
    for sel, (box, field, text) in texts.items():
        if rec.get(field) != text or rec.get(sel[2:]) != 'custom': out.append(f'{field} not saved: {rec.get(sel[2:])!r} {rec.get(field)!r}')
    for gid in gids:
        j = (rec.get('sideJobs') or {}).get(gid) or {}
        if j.get('pick') != 'custom' or j.get('custom') != f'Custom job for {gid}': out.append(f'side job {gid} not saved: {j}')
    if pg.evaluate('id => battleTitle(S.battles[id])', bid) != ('Hold the reactor for two rounds · Deploy within 4" of the bridge' if not rec.get('scenario') else rec['scenario']): out.append(f'battle name: {pg.evaluate("id => battleTitle(S.battles[id])", bid)!r}')
    txt = pg.evaluate('id => reportText(S.battles[id])', bid) if pg.evaluate('typeof reportText === "function"') else ''
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    paper = pg.inner_text('#print-paper')
    for t in [v[2] for v in texts.values()] + [f'Custom job for {g}' for g in gids]:
        if t not in paper: out.append(f'print report lacks {t!r}')
    pg.keyboard.press('Escape')
    # opening the log afresh from what was saved: still there
    import copy
    d = copy.deepcopy(DATA); d['battles'][bid] = rec; close(pg); pg = page('claude', data=d)
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(200)
    if not pg.is_visible('#b-deployCustom') or pg.input_value('#b-deployCustom') != texts['b-deployPick'][2]: out.append('custom deployment gone when the log is opened again')
    elif pg.input_value(f'#sj-{gids[0]}-custom') != f'Custom job for {gids[0]}': out.append('custom side job gone when the log is opened again')
    # a D6 roll takes precedence, and the written rules are kept for if Custom is chosen again
    pg.click('#b-deployD6'); pg.wait_for_timeout(150); pg.fill('#name-dlg-input', '3'); pg.keyboard.press('Enter'); pg.wait_for_timeout(300)   # the D6 is dice: entered in a pop-up
    if pg.is_visible('#b-deployCustom') or 'Stand Off' not in pg.inner_text('#view .conflict'): out.append('a D6 roll did not take precedence over Custom')
    pg.click('#b-deployD6'); pg.wait_for_timeout(150); pg.click('#name-dlg-remove'); pg.wait_for_timeout(200); pg.select_option('#b-deployPick', 'custom'); pg.wait_for_timeout(200)
    if pg.input_value('#b-deployCustom') != texts['b-deployPick'][2]: out.append('the written rules were lost after rolling')
    out += pg.errors; close(pg)
    # phone width: still lined up
    pg = page('claude', width=390, height=844); pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(200)
    l = lefts('.cs-pick')
    if len(set(l)) != 1: out.append(f'phone: dropdowns not lined up: {l}')
    out += pg.errors; close(pg)
    return out


def new_battle(pg, gangs=('kyn', 'fangs'), tag=True):
    """Start a new campaign battle with these gangs, the way the New battle button does. With tag, every fighter of those gangs
    who can play is chosen under Who is taking part (the XP log lists only those)."""
    pg.evaluate("() => { S.tab = 'battles'; render(); const el = document.createElement('button'); el.dataset.act = 'newBattle'; document.body.appendChild(el); el.click(); el.remove(); }")
    pg.wait_for_timeout(200); bid = pg.evaluate('S.sel')
    pg.evaluate('([id, g, tag]) => { const b = S.battles[id]; b.gangs = g; b.attacker = [g[0]]; b.defender = [g[1]]; if (tag) b.participants = g.flatMap(gid => S.gangs[gid].fighters.filter(f => !isGone(f) && !unavailIn(b, f.id)).map(f => f.id)); touch(b); render(); }', [bid, list(gangs), tag]); pg.wait_for_timeout(200)
    return bid


def t_objectives_objects():
    """Controls Objective / Interacts: the target starts as "＋ Add an objective" (object), which opens a small pop-up to name
    it; afterwards the dropdown lists this battle's objectives plus "Add…" and "Rename…". Renaming renames it on every event.
    Objectives and objects in play show as tags under the XP log (click to rename; an unused one can be removed). Each battle
    has its own. Interacts gives no XP. Older "Objective N" events still show, and can be renamed into a named objective."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    fs = pg.evaluate("id => S.gangs.kyn.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).slice(0, 2).map(f => f.id)", bid)
    other = pg.evaluate("S.gangs.fangs.fighters.find(f => !isGone(f) && canEarnXp(f.id)).id")
    for kind, action, word, res in (('objective', 'Control Objective', 'objective', 'Objective Controlled'), ('object', 'Interact', 'object', 'Succeeded')):
        pg.select_option('#c-action', action); pg.wait_for_timeout(150)
        if pg.evaluate(f"document.getElementById('c-{kind}')?.textContent.trim()") != f'＋ Add an {word}': out.append(f'{action}: target does not start as "Add an {word}"'); continue
        if pg.evaluate("document.getElementById('c-result').value") != res or (kind == 'object' and pg.evaluate("[...document.querySelectorAll('#c-result option')].map(o => o.value).filter(Boolean)") != ['Succeeded', 'Failed', 'Opened', 'Closed', 'Activated', 'Deactivated']): out.append(f'{action}: results {pg.evaluate("[...document.querySelectorAll(`#c-result option`)].map(o => o.value)")}')
        pg.click(f'#c-{kind}'); pg.wait_for_timeout(200)
        if not pg.evaluate("document.getElementById('name-dlg').open"): out.append(f'{action}: no pop-up'); continue
        if pg.evaluate('document.activeElement.id') != 'name-dlg-input': out.append(f'{action}: pop-up input not focused')
        pg.keyboard.press('Escape'); pg.wait_for_timeout(150)
        if pg.evaluate("document.getElementById('name-dlg').open") or pg.evaluate(f"(S.battles['{bid}'].{THINGS_LIST[kind]} || []).length"): out.append(f'{action}: Escape did not cancel')
        pg.click(f'#c-{kind}'); pg.wait_for_timeout(150); pg.keyboard.type('First ' + word); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
        opts = pg.evaluate(f"[...document.querySelectorAll('#c-{kind} option')].map(o => o.textContent)")
        if opts != ['First ' + word, f'＋ Add an {word}…', f'✎ Rename the {word}…']: out.append(f'{action}: dropdown after adding: {opts}')
        pg.select_option('#c-by', fs[0]); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
        pg.select_option('#c-action', action); pg.wait_for_timeout(150)   # the add row starts again after each event
        pg.select_option(f'#c-{kind}', '__add'); pg.wait_for_timeout(150); pg.keyboard.type('Second ' + word); pg.click('#name-dlg-ok'); pg.wait_for_timeout(250)
        if pg.evaluate(f"document.getElementById('c-{kind}').selectedOptions[0].textContent") != 'Second ' + word: out.append(f'{action}: the add row did not move to the new {word}')
        pg.select_option('#c-by', other); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
        # a third event on the first one, picked from the dropdown
        firstId = pg.evaluate(f"S.battles['{bid}'].{THINGS_LIST[kind]}[0].id")
        pg.select_option('#c-action', action); pg.wait_for_timeout(150)
        pg.select_option(f'#c-{kind}', firstId); pg.select_option('#c-by', fs[1]); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
        evs = pg.evaluate(f"S.battles['{bid}'].events.filter(e => e.action === '{action}').map(e => e.id)")
        if len(evs) != 3: out.append(f'{action}: {len(evs)} events logged'); continue
        pg.select_option(f'#ev-{evs[0]}-{kind}', '__rename'); pg.wait_for_timeout(200)
        if pg.input_value('#name-dlg-input') != 'First ' + word: out.append(f'{action}: rename pop-up not filled in')
        pg.fill('#name-dlg-input', 'Renamed ' + word); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
        shown = [pg.evaluate(f"document.getElementById('ev-{e}-{kind}').selectedOptions[0].textContent") for e in evs]
        if shown != ['Renamed ' + word, 'Second ' + word, 'Renamed ' + word]: out.append(f'{action}: events show {shown}')
    tags = pg.evaluate("[...document.querySelectorAll('#view .thing-tags')].map(t => [...t.querySelectorAll('.thing-tag')].map(x => x.textContent))")
    if tags != [['Renamed objective', 'Second objective'], ['Renamed object', 'Second object']]: out.append(f'tags: {tags}')
    # a tag renames; an unused one can be removed
    pg.click('#view .thing-tag >> nth=0'); pg.wait_for_timeout(200)
    if not pg.evaluate("document.getElementById('name-dlg').open") or pg.is_visible('#name-dlg-remove'): out.append('tag: pop-up missing, or offered Remove for a used objective')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
    pg.select_option('#c-action', 'Control Objective'); pg.select_option('#c-objective', '__add'); pg.wait_for_timeout(150); pg.keyboard.type('Never used'); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    pg.click("#view .thing-tag:has-text('Never used')"); pg.wait_for_timeout(200)
    if not pg.is_visible('#name-dlg-remove'): out.append('an unused objective cannot be removed')
    else:
        pg.click('#name-dlg-remove'); pg.wait_for_timeout(250)
        if 'Never used' in pg.inner_text('#view'): out.append('removing an unused objective did not remove it')
    # XP: objectives give it (once per fighter), objects don't
    xp = pg.evaluate(f"S.battles['{bid}'].events.map(e => [e.action, eventXp(e, S.battles['{bid}']).xp])")
    if [x for a, x in xp if a == 'Interact'] != [0, 0, 0]: out.append(f'Interacts gave XP: {xp}')
    if [x for a, x in xp if a == 'Control Objective'] != [1, 1, 1]: out.append(f'Controls Objective XP: {xp}')
    pg.wait_for_timeout(1300)
    rec = pg.evaluate(f"window.__store['battles/{bid}']")
    if [t['name'] for t in rec.get('objectives', [])] != ['Renamed objective', 'Second objective'] or [t['name'] for t in rec.get('objects', [])] != ['Renamed object', 'Second object']: out.append(f"saved: {rec.get('objectives')} {rec.get('objects')}")
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    paper = pg.inner_text('#print-paper')
    for t in ('Renamed objective', 'Second object', 'Interacts With'):
        if t not in paper: out.append(f'print report lacks {t!r}')
    pg.keyboard.press('Escape')
    # another battle has its own (none yet)
    b2 = pg.evaluate("Object.keys(S.battles).find(id => !isPC(S.battles[id]) && newXpRules(S.battles[id]) && id !== arguments[0])".replace('arguments[0]', repr(bid)))
    pg.evaluate('id => { S.sel = id; S.composer = null; render(); }', b2); pg.select_option('#c-action', 'Control Objective'); pg.wait_for_timeout(150)
    if pg.evaluate("document.getElementById('c-objective').tagName") != 'BUTTON': out.append("another battle shows this battle's objectives")
    out += pg.errors; close(pg)
    # an older event on "Objective 2" still shows (by its old name) and renaming makes it a named objective
    import copy
    d = copy.deepcopy(DATA); ob = next(b for b in d['battles'].values() if b.get('events') and (b.get('date') or '') >= '2026-10-24' and not b.get('type'))
    ob['events'].append({'id': 'e-old-obj', 'action': 'Control Objective', 'by': ob['events'][0]['by'], 'target': '', 'result': 'Objective Controlled', 'objective': 'Objective 2', 'round': ob['events'][-1].get('round')})
    ob['objNames'] = {'2': 'Old shrine'}
    pg = page('claude', data=d); pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', ob['id']); pg.wait_for_timeout(200)
    if pg.evaluate("document.getElementById('ev-e-old-obj-objective').selectedOptions[0].textContent") != 'Old shrine': out.append('an older objective event does not show its name')
    pg.select_option('#ev-e-old-obj-objective', '__rename'); pg.wait_for_timeout(200); pg.fill('#name-dlg-input', 'New shrine'); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    e = pg.evaluate("id => S.battles[id].events.find(e => e.id === 'e-old-obj')", ob['id'])
    if pg.evaluate("document.getElementById('ev-e-old-obj-objective').selectedOptions[0].textContent") != 'New shrine' or e['objective'] == 'Objective 2': out.append(f'renaming an older objective: {e}')
    out += pg.errors; close(pg)
    return out


THINGS_LIST = {'objective': 'objectives', 'object': 'objects'}


def t_taking_part():
    """Who is taking part sits in the Pre-battle sequence (under Crew in the Campaign Battle sequence, otherwise after the crew
    fields), not in the Post-battle sequence. A chosen fighter gets their gang's colour square (not bold). The XP log then
    offers only those fighters (action taker and target); until anyone is chosen it offers everyone."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, tag=False)
    if not pg.evaluate("!!document.querySelector('#view .conflict .taking-part')"): out.append('not inside the Campaign Battle sequence')
    elif pg.evaluate("(() => { const c = document.querySelector('#view .conflict'); const tp = c.querySelector('.taking-part'); const crew = c.querySelector('#b-crewPick'); return !(crew.compareDocumentPosition(tp) & Node.DOCUMENT_POSITION_FOLLOWING); })()"): out.append('not under Crew')
    if 'Who is taking part' not in pg.inner_text('#view .conflict'): out.append('not named "Who is taking part"')
    if 'taking part' in pg.evaluate("document.getElementById('h-post').closest('section').innerText").lower().replace('+1 xp for every fighter who took part', ''): out.append('still in the Post-battle sequence')
    everyone = pg.evaluate("S.gangs.kyn.fighters.length + S.gangs.fangs.fighters.length")
    for sel in ('#c-by', '#c-target'):
        o = pg.evaluate(f"[...document.querySelectorAll('{sel} option')].map(o => [o.value, o.textContent])")
        o = [x for x in o if not x[0].startswith('tactic:')]   # each player gang's Gang Tactic is offered from the start
        if o != [['', 'Select participating gangers']]: out.append(f'{sel} before anyone is chosen: {o[:3]}')
    if not pg.query_selector('#view .pick-part-hint'): out.append('no hint to select participating gangers')
    for i in (0, 1, -1):
        n = pg.locator('#view .taking-part .part-chip').count(); pg.locator('#view .taking-part .part-chip').nth(i if i >= 0 else n - 1).click(); pg.wait_for_timeout(120)
    chosen = pg.evaluate("[...document.querySelectorAll('#view .taking-part .part-chip[aria-pressed=true]')].map(c => [!!c.querySelector('.gdot'), getComputedStyle(c).fontWeight, c.querySelector('.gdot')?.style.background])")
    if len(chosen) < 3 or not all(c[0] for c in chosen) or any(c[1] not in ('500', 'normal', '400') for c in chosen): out.append(f'chosen fighters: {chosen}')
    if pg.evaluate("[...document.querySelectorAll('#view .taking-part .part-chip[aria-pressed=false] .gdot')].length"): out.append('unchosen fighters have colour squares')
    by = pg.evaluate("[...document.querySelectorAll('#c-by option')].filter(o => o.value && !o.value.startsWith('tactic:')).map(o => o.value)")
    tg = pg.evaluate("[...document.querySelectorAll('#c-target option')].filter(o => o.value).map(o => o.value)")
    want = sorted(pg.evaluate('id => S.battles[id].participants', bid))
    if sorted(by) != want or sorted(tg) != want: out.append(f'XP log offers {len(by)} action takers / {len(tg)} targets, not the {len(want)} taking part (everyone: {everyone})')
    if everyone <= len(want): out.append('test needs more fighters than were chosen')
    out += pg.errors; close(pg)
    # a battle without the Campaign Battle sequence: after the crew fields in the Pre-battle sequence
    pg = page('claude')
    old = pg.evaluate("Object.keys(S.battles).find(id => !isPC(S.battles[id]) && !usesConflictSeq(S.battles[id]) && (S.battles[id].gangs || []).length)")
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', old); pg.wait_for_timeout(200)
    if not pg.evaluate("(() => { const tp = document.querySelector('#view .taking-part'); return !!tp && !!tp.closest('section').querySelector('#h-pre, [id^=h-pre]') || (tp && !tp.closest('section').querySelector('#h-post')); })()"): out.append('older battle: not in the Pre-battle sequence')
    out += pg.errors; close(pg)
    return out


def t_coup_de_grace():
    """Coup de Grâce offers only fighters who are Seriously Injured at that point (either gang), plus "Choose another
    fighter…", which adds everyone else taking part who isn't."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a, a2 = pg.evaluate("S.gangs.kyn.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).slice(0, 2).map(f => f.id)")
    v1, v2 = pg.evaluate("S.gangs.fangs.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).slice(0, 2).map(f => f.id)")
    def log(by, tg, res):
        pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-by', by); pg.select_option('#c-target', tg); pg.select_option('#c-result', res); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    log(a, v1, 'Seriously Injured'); log(v2, a, 'Seriously Injured')
    pg.select_option('#c-action', 'Coup de Grâce'); pg.wait_for_timeout(150)
    vals = pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)")
    if sorted(v for v in vals if v and not v.startswith('__')) != sorted([v1, a]) or vals[-1] != '__other': out.append(f'Coup de Grâce offers {vals}')
    if pg.evaluate("[...document.querySelectorAll('#c-target optgroup')].some(g => !g.children.length)"): out.append('empty gang heading')
    pg.select_option('#c-target', '__other'); pg.wait_for_timeout(200)
    vals2 = pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)")
    if v2 not in vals2 or '__other' in vals2: out.append(f'after "Choose another fighter": {vals2}')
    # once taken Out of Action, no longer Seriously Injured
    pg.select_option('#c-by', a2); pg.select_option('#c-action', 'Coup de Grâce'); pg.select_option('#c-target', v1); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    vals3 = pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)")
    if v1 in vals3 and '__other' in vals3: out.append('a fighter taken Out of Action is still offered as Seriously Injured')
    out += pg.errors; close(pg)
    return out


def t_action_groups():
    """The action dropdowns (XP log rows and the add row) group actions under headings: Melee, Shooting, Tactical,
    Desperation, Vehicle (with the new Rams), Misc. (Hazard is only for hazards). Rams can be logged and gives XP like other attacks."""
    out = []
    want = [['Melee', ['Fights', 'Charges', 'Coup de Grâce']], ['Shooting', ['Shoots', 'Overwatches']], ['Tactical', ['Assists', 'Controls Objective', 'Interacts With', 'Medicates']],
            ['Desperation', ['Falls On', 'Crushes']], ['Test', ['Takes a Nerve Test', 'Takes a Leadership Test', 'Takes a Cool Test', 'Takes a Willpower Test', 'Takes an Intelligence Test', 'Takes an Agility Test']], ['Vehicle', ['Runs Over', 'Rams']], ['Misc.', ['Other']]]
    pg = page('claude')
    bid = pg.evaluate("Object.keys(S.battles).find(id => !isPC(S.battles[id]) && newXpRules(S.battles[id]) && (S.battles[id].events || []).length)")
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; S.composer = null; render(); }', bid); pg.wait_for_timeout(200)
    groups = lambda sel: pg.evaluate(f"[...document.querySelector('{sel}').querySelectorAll('optgroup')].map(g => [g.label, [...g.children].map(o => o.textContent)])")
    if groups('#c-action') != want: out.append(f'add row groups: {groups("#c-action")}')
    eid = pg.evaluate('id => S.battles[id].events[0].id', bid)
    if groups(f'#ev-{eid}-action') != want: out.append(f'event row groups: {groups(f"#ev-{eid}-action")}')
    if pg.evaluate("getComputedStyle(document.querySelector('#c-action optgroup')).fontWeight") not in ('700', 'bold'): out.append('group headings are not bold')
    # an older battle still offers Webs and Rallies (under Misc. and Tactical)
    old = pg.evaluate("Object.keys(S.battles).find(id => !isPC(S.battles[id]) && !newXpRules(S.battles[id]) && !isReport(S.battles[id]))")
    if old:
        pg.evaluate('id => { S.sel = id; S.composer = null; render(); }', old); pg.wait_for_timeout(150)
        g = dict(groups('#c-action'))
        if 'Rallies' not in g.get('Tactical', []) or 'Webs' not in g.get('Misc.', []): out.append(f'older battle groups: {g}')
    # Rams: log one from a vehicle-free fighter at someone and check XP like a normal attack
    pg.evaluate('id => { S.sel = id; S.composer = null; render(); }', bid); pg.wait_for_timeout(150)
    pg.select_option('#c-action', 'Ram'); pg.wait_for_timeout(100)
    opts = pg.evaluate("[...document.querySelectorAll('#c-by option')].map(o => o.value).filter(v => v && !v.startsWith('tactic:'))")
    pg.select_option('#c-by', opts[0])
    tg = pg.evaluate("by => [...document.querySelectorAll('#c-target option')].map(o => o.value).filter(v => v && gangOf(v)?.id !== gangOf(by)?.id)[0]", opts[0])
    pg.select_option('#c-target', tg); pg.select_option('#c-result', 'Seriously Injured')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(1500)
    e = pg.evaluate('id => window.__store["battles/" + id].events.slice(-1)[0]', bid)
    if e.get('action') != 'Ram': out.append(f'Rams not saved: {e.get("action")}')
    if pg.evaluate('([id, eid]) => eventXp(S.battles[id].events.find(e => e.id === eid), S.battles[id]).xp', [bid, e['id']]) < 1 and pg.evaluate('by => canEarnXp(by)', opts[0]): out.append('Rams gave no XP for a Seriously Injured result')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    if 'Rams' not in pg.inner_text('#print-paper'): out.append('print report does not show Rams')
    pg.keyboard.press('Escape')
    out += pg.errors; close(pg)
    return out


def t_log_buttons():
    """"Fighter missing? Add one" and "Rounds not recorded" are drawn as buttons, with a border."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    for act in ('toggleQuickFighter', 'toggleRounds'):
        st = pg.evaluate(f"(() => {{ const b = document.querySelector('#view [data-act={act}]'); if (!b) return null; const c = getComputedStyle(b); const a = (c.borderTopColor.match(/rgba\\([^)]*,\\s*([\\d.]+)\\)/) || [])[1]; return [c.borderTopStyle, parseFloat(c.borderTopWidth), b.textContent.trim(), a === undefined ? 1 : +a, c.borderTopColor]; }})()")
        if not st: out.append(f'{act}: not found'); continue
        if st[0] == 'none' or st[1] < 1 or st[3] < 0.2: out.append(f'{st[2]!r} has no visible border: {st}')
    # "End round · start round" sits in the middle of its round's card
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.select_option('#c-by', a); pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', v); pg.select_option('#c-result', 'Seriously Injured'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    lbl = pg.evaluate("document.querySelector('#view [data-act=nextRound]')?.textContent.trim()")
    if lbl != 'End round 1 · Start round 2': out.append(f'round button reads {lbl!r}')
    off = pg.evaluate("(() => { const b = document.querySelector('#view [data-act=nextRound]')?.getBoundingClientRect(), c = document.querySelector('#view .round.current')?.getBoundingClientRect(); return b && c ? Math.abs((b.left + b.right) / 2 - (c.left + c.right) / 2) : null; })()")
    if off is None or off > 2: out.append(f'"End round" is not centred in its card (off by {off}px)')
    out += pg.errors; close(pg)
    return out


def t_avail_note_spacing():
    """"Not available for this battle": the gang's colour square sits a small gap away from the fighter's name, as elsewhere."""
    out = []
    for w in (1400, 390):
        pg = page('claude', width=w, height=900)
        pg.evaluate("() => { S.tab = 'battles'; render(); const el = document.createElement('button'); el.dataset.act = 'newBattle'; document.body.appendChild(el); el.click(); el.remove(); }"); pg.wait_for_timeout(200)
        pg.evaluate("() => { const b = cur(); b.gangs = ['kyn', 'fangs']; touch(b); const ids = new Set([S.gangs.kyn.fighters[1].id, S.gangs.fangs.fighters[0].id]); const u = unavailIn; window.unavailIn = (bb, id) => ids.has(id) ? { s: 'captured', from: '' } : u(bb, id); render(); }"); pg.wait_for_timeout(200)
        gaps = pg.evaluate("[...document.querySelectorAll('#view .avail-note > div')].map(d => { const g = d.querySelector('.gdot').getBoundingClientRect(), n = d.querySelector('b').getBoundingClientRect(); return Math.round(n.left - g.right); })")
        if len(gaps) != 2 or any(g < 4 for g in gaps): out.append(f'{w}px: gaps after the squares {gaps}')
        out += pg.errors; close(pg)
    return out


def t_unavailable_chips():
    """Who is taking part: fighters who can't take part (In Recovery and the like) are listed with a red cross after the name,
    can't be chosen (clicking says why), and aren't offered in the XP log. Leaving Interacts with resets the add row's result."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, tag=False)
    rec_id, cap_id = pg.evaluate("[S.gangs.kyn.fighters[1].id, S.gangs.fangs.fighters[0].id]")
    pg.evaluate("([r, c]) => { const u = unavailIn; window.unavailIn = (bb, id) => id === r ? { s: 'recovery', why: 'Out Cold', from: '' } : id === c ? { s: 'captured', from: '' } : u(bb, id); render(); }", [rec_id, cap_id]); pg.wait_for_timeout(200)
    for fid in (rec_id, cap_id):
        st = pg.evaluate("id => { const c = document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`); if (!c) return null; const x = c.querySelector('.unavail-x'); return [!!x, x && getComputedStyle(x).color, c.getAttribute('aria-disabled'), c.title, x && (x.getBoundingClientRect().left > c.querySelector('.unavail-x').previousSibling ? 1 : 1)]; }", fid)
        if not st: out.append(f'{fid}: not listed'); continue
        if not st[0] or st[2] != 'true' or not st[3]: out.append(f'{fid}: chip {st}')
        r, g, bl = [int(v) for v in st[1][st[1].index('(') + 1:st[1].index(')')].split(',')[:3]]
        if not (r > 150 and g < 120 and bl < 120): out.append(f'{fid}: cross is not red ({st[1]})')
        pg.evaluate("id => document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`).click()", fid); pg.wait_for_timeout(150)
        if fid in (pg.evaluate('id => S.battles[id].participants || []', bid) or []): out.append(f'{fid}: could be chosen')
        if "can't take part" not in pg.inner_text('#toast'): out.append(f'{fid}: clicking said {pg.inner_text("#toast")!r}')
    # the cross comes after the name
    order = pg.evaluate("id => { const c = document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`); return c.lastElementChild.previousElementSibling?.className || c.children[0].className; }", rec_id)
    if pg.evaluate("id => { const c = document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`); const x = c.querySelector('.unavail-x').getBoundingClientRect(); const r = document.createRange(); r.setStart(c.firstChild, 0); r.setEnd(c.firstChild, c.firstChild.length); return r.getBoundingClientRect().right <= x.left + 1; }", rec_id) is not True: out.append('the cross is not to the right of the name')
    offered = pg.evaluate("[...document.querySelectorAll('#c-by option, #c-target option')].map(o => o.value)")
    if rec_id in offered or cap_id in offered: out.append('an unavailable fighter is offered in the XP log')
    # Interacts with → Shoots: the result goes back to an attack result
    pg.select_option('#c-action', 'Interact'); pg.wait_for_timeout(100); pg.select_option('#c-result', 'Opened'); pg.select_option('#c-action', 'Shoot'); pg.wait_for_timeout(100)
    if pg.evaluate('S.composer.result') in ('Succeeded', 'Failed', 'Opened', 'Closed', 'Activated', 'Deactivated'): out.append(f'leaving Interacts with kept the result {pg.evaluate("S.composer.result")!r}')
    if pg.evaluate("[...document.querySelectorAll('#c-action option')].find(o => o.value === 'Interact').textContent") != 'Interacts With': out.append('not called "Interacts with"')
    out += pg.errors; close(pg)
    return out


def t_history_out():
    """Who was out stays with each battle: a fighter set to In Recovery on the Gangs tab while a battle is logged stays out of
    that battle after their status changes back; battles still being logged follow status changes; older battles can mark who
    was out by hand ("Mark who was out…"), which shows the same red cross and in "Not available for this battle". Also the
    renames: Campaign Battle Sequence, Crew Selection."""
    out = []
    pg = page('claude')
    H = pg.evaluate('S.gangs.kyn.fighters[1].id'); W = pg.evaluate('S.gangs.kyn.fighters[2].id')
    # set In Recovery on the Gangs tab, then start a battle
    pg.evaluate('id => { S.tab = "gangs"; render(); }', H); pg.wait_for_timeout(200)
    pg.select_option(f'#f-{H}-status', 'convalescing'); pg.wait_for_timeout(200)
    bid = new_battle(pg)
    if 'Campaign Battle Sequence' not in pg.inner_text('#view .conflict') or 'Crew Selection' not in pg.inner_text('#view .conflict'): out.append('renames missing')
    crossed = lambda fid: pg.evaluate("id => !!document.querySelector(`#view .taking-part .part-chip.unavail[data-id='${id}'] .unavail-x`)", fid)
    if not crossed(H): out.append('a fighter In Recovery on the Gangs tab is not crossed out in a new battle')
    # while today's battle is open, a status change shows straight away
    pg.evaluate('id => { S.tab = "gangs"; render(); }', W); pg.select_option(f'#f-{W}-status', 'captured'); pg.wait_for_timeout(200)
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(150)
    if not crossed(W): out.append("a status change didn't reach today's battle")
    # the battle is now in the past; statuses go back to Active: the battle keeps who was out
    pg.evaluate('id => { const b = S.battles[id]; b.date = "2026-12-01"; touch(b); AVAIL = null; }', bid)
    for fid in (H, W):
        pg.evaluate('id => { S.tab = "gangs"; render(); }', fid); pg.select_option(f'#f-{fid}-status', 'active'); pg.wait_for_timeout(150)
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', bid); pg.wait_for_timeout(150)
    if not crossed(H) or not crossed(W): out.append('after the statuses went back to Active, the past battle forgot who was out')
    note = pg.inner_text('#view .avail-note') if pg.query_selector('#view .avail-note') else ''
    if 'set on the Gangs tab at the time' not in note: out.append(f'note: {note!r}')
    # a new battle today: they are available again
    b2 = new_battle(pg)
    if crossed(H) or crossed(W): out.append("today's battle still shows them out")
    pg.wait_for_timeout(1300)
    if pg.evaluate('id => window.__store["battles/" + id].rosterOut', bid) != {H: 'convalescing', W: 'captured'}: out.append(f'not saved: {pg.evaluate("id => window.__store[`battles/` + id].rosterOut", bid)}')
    # an older battle: mark who was out by hand
    old = 'b-mvvjlpx2gfd3'
    pg.evaluate('id => { S.tab = "battles"; S.sel = id; render(); }', old); pg.wait_for_timeout(150)
    gid = pg.evaluate('id => S.battles[id].gangs[0]', old)
    cand = pg.evaluate("([id, g]) => S.gangs[g].fighters.filter(f => !isGone(f) && !participants(S.battles[id]).includes(f.id)).map(f => f.id)", [old, gid])
    took = pg.evaluate('id => participants(S.battles[id])[0]', old)
    pg.click('#view .taking-part [data-act=markOut]'); pg.wait_for_timeout(150)
    if pg.evaluate('document.activeElement.id') != 'mark-out-why': out.append('marking: the reason dropdown is not focused')
    pg.select_option('#mark-out-why', 'captured')
    pg.click(f"#view .taking-part .part-chip[data-id='{cand[0]}']"); pg.wait_for_timeout(150)
    pg.click(f"#view .taking-part .part-chip[data-id='{took}']"); pg.wait_for_timeout(150)
    if 'taking part' not in pg.inner_text('#toast'): out.append('someone taking part could be marked out')
    pg.click('#view .taking-part [data-act=markOut]'); pg.wait_for_timeout(150)
    if not crossed(cand[0]): out.append('a fighter marked out has no red cross')
    note = pg.inner_text('#view .avail-note') if pg.query_selector('#view .avail-note') else ''
    if 'Captured (marked on this battle)' not in note: out.append(f'older battle note: {note!r}')
    offered = pg.evaluate("[...document.querySelectorAll('#c-by option, #c-target option')].map(o => o.value)")
    if cand[0] in offered: out.append('a fighter marked out is offered in the XP log')
    # unmarking
    pg.click('#view .taking-part [data-act=markOut]'); pg.evaluate("id => document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`).click()", cand[0]); pg.wait_for_timeout(150)
    pg.click('#view .taking-part [data-act=markOut]'); pg.wait_for_timeout(150)
    if crossed(cand[0]): out.append('unmarking did not work')
    pg.click('#view .taking-part [data-act=markOut]'); pg.click(f"#view .taking-part .part-chip[data-id='{cand[0]}']"); pg.click('#view .taking-part [data-act=markOut]'); pg.wait_for_timeout(1300)
    if pg.evaluate('id => window.__store["battles/" + id].outByHand', old) != {cand[0]: 'captured'}: out.append(f'hand marks not saved: {pg.evaluate("id => window.__store[`battles/` + id].outByHand", old)}')
    # a post-cycle follows the statuses remembered for it, not today's
    pg.evaluate("H => { const pc = { type: 'postcycle', avail: true, id: 'pc-test', date: '2026-12-02', cycle: '', sheets: {}, rosterOut: { [H]: 'convalescing' } }; S.battles[pc.id] = pc; AVAIL = null; }", H)
    if not pg.evaluate("H => pcBlocked(FIDX[H], S.battles['pc-test'])", H): out.append('a post-cycle forgot the status at the time')
    if pg.evaluate("H => pcBlocked(FIDX[H], { ...S.battles['pc-test'], id: 'pc-test2', rosterOut: {} })", H): out.append('a post-cycle used a status from another time')
    out += pg.errors; close(pg)
    return out


def t_wounded():
    """Shoots and Overwatches offer Suppressed and Wounded, Fights and Charges offer Wounded (neither gives XP). Choosing Wounded asks "How many wounds
    were lost?" in a small pop-up; the number shows as −N beside the result (click to change) and in both reports. Cancelling
    puts the result back. Leaving Wounded drops the number."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a = pg.evaluate("S.gangs.kyn.fighters.find(f => !isGone(f) && canEarnXp(f.id)).id"); v = pg.evaluate("S.gangs.fangs.fighters.find(f => !isGone(f) && canEarnXp(f.id)).id")
    res = lambda: pg.evaluate("[...document.querySelectorAll('#c-result option')].map(o => o.value)")
    pg.select_option('#c-action', 'Shoot'); pg.wait_for_timeout(100)
    if res()[-2:] != ['Suppressed', 'Wounded']: out.append(f'Shoots results: {res()}')
    pg.select_option('#c-action', 'Fight'); pg.wait_for_timeout(100)
    if 'Wounded' not in res() or 'Suppressed' in res(): out.append(f'Fights results: {res()}')
    pg.select_option('#c-action', 'Charge'); pg.wait_for_timeout(100)
    if 'Wounded' not in res() or 'Suppressed' in res(): out.append(f'Charges results: {res()}')   # Charges can wound from 24 Oct
    pg.select_option('#c-action', 'Overwatch'); pg.wait_for_timeout(100)
    if res()[-2:] != ['Suppressed', 'Wounded']: out.append(f'Overwatches results: {res()}')
    # add row: Wounded asks; cancel puts it back
    pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-by', a); pg.select_option('#c-target', v); pg.wait_for_timeout(100)
    pg.select_option('#c-result', 'Wounded'); pg.wait_for_timeout(250)
    if not pg.evaluate("document.getElementById('name-dlg').open") or pg.inner_text('#name-dlg-title') != 'How many wounds were lost?': out.append('no "How many wounds were lost?" pop-up')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(200)
    if pg.evaluate('S.composer.result') == 'Wounded': out.append('cancelling kept Wounded')
    pg.select_option('#c-result', 'Wounded'); pg.wait_for_timeout(250); pg.keyboard.type('2'); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if pg.evaluate("document.querySelector('#view .composer .wounds-btn')?.textContent") != '−2': out.append('add row does not show −2')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(300)
    e = pg.evaluate('id => S.battles[id].events.slice(-1)[0]', bid)
    if e.get('result') != 'Wounded' or e.get('wounds') != 2: out.append(f'event saved as {e}')
    btn = lambda: pg.evaluate(f"document.querySelector('[data-ev=\"{e['id']}\"] .wounds-btn')?.textContent")
    if btn() != '−2': out.append(f'row shows {btn()!r}')
    if pg.evaluate('S.composer.result') == 'Wounded': out.append('the add row stayed on Wounded for the next event')
    # change the number from the row
    pg.click(f"[data-ev='{e['id']}'] .wounds-btn"); pg.wait_for_timeout(200)
    if pg.input_value('#name-dlg-input') != '2': out.append('pop-up not filled in with 2')
    pg.fill('#name-dlg-input', '3'); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if btn() != '−3': out.append(f'after changing: {btn()!r}')
    if pg.evaluate('([id, eid]) => eventXp(S.battles[id].events.find(e => e.id === eid), S.battles[id]).xp', [bid, e['id']]) != 0: out.append('Wounded gave XP')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    if 'Wounded −3' not in pg.inner_text('#print-paper'): out.append('print report lacks "Wounded −3"')
    pg.keyboard.press('Escape')
    # a Fight row: picking Wounded asks; a non-number is ignored and the result goes back
    pg.select_option('#c-action', 'Fight'); pg.select_option('#c-by', a); pg.select_option('#c-target', v); pg.select_option('#c-result', 'Seriously Injured'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(300)
    e2 = pg.evaluate('id => S.battles[id].events.slice(-1)[0].id', bid)
    pg.select_option(f'#ev-{e2}-result', 'Wounded'); pg.wait_for_timeout(250); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if pg.evaluate('([id, eid]) => S.battles[id].events.find(e => e.id === eid).result', [bid, e2]) != 'Seriously Injured': out.append('an empty answer kept Wounded')
    pg.select_option(f'#ev-{e2}-result', 'Wounded'); pg.wait_for_timeout(250); pg.keyboard.type('1'); pg.click('#name-dlg-ok'); pg.wait_for_timeout(250)
    pg.select_option(f'#ev-{e2}-result', 'Out of Action'); pg.wait_for_timeout(250)
    if 'wounds' in pg.evaluate('([id, eid]) => S.battles[id].events.find(e => e.id === eid)', [bid, e2]): out.append('leaving Wounded kept the wounds')
    # Suppressed on a Shoot, then switching the add row to Charges resets the result
    pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-result', 'Suppressed'); pg.select_option('#c-action', 'Charge'); pg.wait_for_timeout(100)
    if pg.evaluate('S.composer.result') == 'Suppressed': out.append('switching to Charges kept Suppressed')
    pg.wait_for_timeout(1300)
    if pg.evaluate("([id, eid]) => window.__store['battles/' + id].events.find(e => e.id === eid).wounds", [bid, e['id']]) != 3: out.append('wounds not saved')
    out += pg.errors; close(pg)
    return out


def t_medicate_recovery():
    """Medicates (Tactical): targets only the action taker's own gang; results Wound Recovered / Failed to Heal; no XP.
    A Seriously Injured action taker can only Attempt Recovery (no target): Recovered / Failed to Recover / Out of Action, no
    XP; Recovered ends Seriously Injured (no longer a Coup de Grâce target, full actions again); Out of Action adds an injury
    roll for them. Nobody else is offered Attempts Recovery. (Seriously Injured fighters may also take the Tests.)"""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    k1, k2 = pg.evaluate("S.gangs.kyn.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).slice(0, 2).map(f => f.id)")
    f1 = pg.evaluate("S.gangs.fangs.fighters.find(f => !isGone(f) && canEarnXp(f.id)).id")
    acts = lambda: pg.evaluate("[...document.querySelectorAll('#c-action option')].map(o => o.value).filter(Boolean)")   # leaving out the "Action" / "Result" placeholders
    res = lambda: pg.evaluate("[...document.querySelectorAll('#c-result option')].map(o => o.value).filter(Boolean)")
    pg.select_option('#c-by', k1); pg.wait_for_timeout(100)
    if 'Medicate' not in acts() or 'Attempt Recovery' in acts(): out.append(f'actions for a fit fighter: {acts()}')
    pg.select_option('#c-action', 'Medicate'); pg.wait_for_timeout(100)
    tg = pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value).filter(Boolean)")
    if not tg or any(pg.evaluate('id => FIDX[id].gang', t) != 'kyn' for t in tg): out.append(f'Medicates targets other gangs: {tg}')
    if res() != ['Wound Recovered', 'Failed to Heal']: out.append(f'Medicates results: {res()}')
    pg.select_option('#c-target', k2); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    m = pg.evaluate('id => S.battles[id].events.slice(-1)[0]', bid)
    if m['action'] != 'Medicate' or m['result'] != 'Wound Recovered' or pg.evaluate('([id, eid]) => eventXp(S.battles[id].events.find(e => e.id === eid), S.battles[id]).xp', [bid, m['id']]) != 0: out.append(f'Medicates logged as {m}')
    # k1 gets Seriously Injured by the Fangs
    pg.select_option('#c-by', f1); pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', k1); pg.select_option('#c-result', 'Seriously Injured'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    pg.select_option('#c-by', k1); pg.wait_for_timeout(150)
    if acts() != ['Attempt Recovery', 'Nerve Test', 'Leadership Test', 'Cool Test', 'Willpower Test', 'Intelligence Test', 'Agility Test'] or pg.evaluate("document.getElementById('c-action').selectedOptions[0].textContent") != 'Attempts Recovery': out.append(f'a Seriously Injured action taker is offered {acts()}')
    if res() != ['Recovered', 'Failed to Recover', 'Out of Action']: out.append(f'recovery results: {res()}')
    if pg.query_selector('#c-target') or 'Themselves' not in pg.inner_text('#view .composer'): out.append('recovery shows a target')
    pg.select_option('#c-result', 'Failed to Recover'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    pg.select_option('#c-by', k1); pg.wait_for_timeout(100)   # the add row starts again after each event
    if acts() != ['Attempt Recovery', 'Nerve Test', 'Leadership Test', 'Cool Test', 'Willpower Test', 'Intelligence Test', 'Agility Test']: out.append(f'after failing to recover, offered {acts()}')
    pg.select_option('#c-by', f1); pg.select_option('#c-action', 'Coup de Grâce'); pg.wait_for_timeout(100)
    if k1 not in pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)"): out.append('still Seriously Injured, but not offered for Coup de Grâce')
    pg.select_option('#c-by', k1); pg.wait_for_timeout(100); pg.select_option('#c-result', 'Recovered'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    ev = pg.evaluate('id => S.battles[id].events.slice(-2)', bid)
    if [e['action'] for e in ev] != ['Attempt Recovery'] * 2 or [e['result'] for e in ev] != ['Failed to Recover', 'Recovered'] or any(e['target'] for e in ev): out.append(f'recovery events: {ev}')
    if any(pg.evaluate('([id, eid]) => eventXp(S.battles[id].events.find(e => e.id === eid), S.battles[id]).xp', [bid, e['id']]) for e in ev): out.append('a recovery attempt gave XP')
    if 'Attempt Recovery' in acts() or 'Shoot' not in acts(): out.append(f'after recovering: {acts()}')
    pg.select_option('#c-by', f1); pg.select_option('#c-action', 'Coup de Grâce'); pg.wait_for_timeout(100)
    if k1 in [v for v in pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)")][:-1] and '__other' in pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)"): out.append('after recovering, still offered as Seriously Injured for Coup de Grâce')
    # Out of Action on a recovery attempt: an injury roll for them
    pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', k2); pg.select_option('#c-result', 'Seriously Injured'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    pg.select_option('#c-by', k2); pg.wait_for_timeout(100); pg.select_option('#c-result', 'Out of Action'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(250)
    last = pg.evaluate('id => S.battles[id].events.slice(-1)[0]', bid)
    if not pg.evaluate('([id, eid, v]) => (S.battles[id].injuries || []).some(i => i.cause === eid && i.victim === v)', [bid, last['id'], k2]): out.append('Out of Action on a recovery attempt added no injury roll for them')
    # the event row offers the same
    if pg.evaluate(f"[...document.querySelectorAll('#ev-{last['id']}-action option')].map(o => o.value).filter(Boolean)") != ['Attempt Recovery', 'Nerve Test', 'Leadership Test', 'Cool Test', 'Willpower Test', 'Intelligence Test', 'Agility Test']: out.append('the logged recovery row offers other actions than recovery and the tests')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    paper = pg.inner_text('#print-paper')
    for t in ('Medicates', 'Attempts Recovery', 'Failed to Recover'):
        if t not in paper: out.append(f'print report lacks {t!r}')
    pg.keyboard.press('Escape')
    out += pg.errors; close(pg)
    return out


def t_medicate_targets():
    """Medicates can only target fighters of the action taker's own gang who are still up (active or Suppressed): not someone
    Seriously Injured (until they recover) or taken Out of Action at that point."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    k = pg.evaluate("S.gangs.kyn.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).slice(0, 4).map(f => f.id)")
    f1 = pg.evaluate("S.gangs.fangs.fighters.find(f => !isGone(f) && canEarnXp(f.id)).id")
    def shoot(tg, res):
        pg.select_option('#c-by', f1); pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', tg); pg.select_option('#c-result', res); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    shoot(k[1], 'Seriously Injured'); shoot(k[2], 'Suppressed'); shoot(k[3], 'Out of Action')
    pg.select_option('#c-by', k[0]); pg.select_option('#c-action', 'Medicate'); pg.wait_for_timeout(150)
    tg = pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value).filter(Boolean)")
    if k[1] in tg: out.append('a Seriously Injured fighter can be medicated')
    if k[3] in tg: out.append('a fighter Out of Action can be medicated')
    if k[2] not in tg: out.append('a Suppressed fighter cannot be medicated')
    if k[0] not in tg: out.append('an active fighter of the gang cannot be medicated')
    if f1 in tg: out.append('a fighter of another gang can be medicated')
    # once recovered, they can be medicated again
    pg.select_option('#c-by', k[1]); pg.wait_for_timeout(100); pg.select_option('#c-result', 'Recovered'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    pg.select_option('#c-by', k[0]); pg.select_option('#c-action', 'Medicate'); pg.wait_for_timeout(150)
    if k[1] not in pg.evaluate("[...document.querySelectorAll('#c-target option')].map(o => o.value)"): out.append('a fighter who recovered still cannot be medicated')
    # a chosen target who is then Seriously Injured is dropped from the add row
    pg.select_option('#c-target', k[2]); shoot(k[2], 'Seriously Injured')
    pg.select_option('#c-by', k[0]); pg.select_option('#c-action', 'Medicate'); pg.wait_for_timeout(150)
    if pg.evaluate('S.composer.target') == k[2]: out.append('the add row kept a target who is now Seriously Injured')
    out += pg.errors; close(pg)
    return out


SHEET_JS = r"""() => { const d = document.createElement('div'); d.id = 'dice-sheet'; d.style.cssText = 'position:fixed;top:0;left:0;z-index:99;background:#fbfaf8;padding:16px;display:flex;gap:22px;font:600 14px system-ui;color:#555';
  for (const n of [1, 2, 3, 4, 5, 6]) { const c = document.createElement('div'); c.style.textAlign = 'center'; c.innerHTML = dieSvg(n, 84) + '<div>' + n + '</div>'; d.appendChild(c); }
  document.body.appendChild(d); }"""


def t_priority_picker():
    """Priority is logged per round, two gangs as well as more: above each round's "Round N" tag sits a "Priority" tag
    (bordered like the round tag and as wide, as tall as the buttons) with Roll for me, Enter rolls and Set order. Rolls go
    in the Dice Log pop-up. With two gangs a tied roll goes to the gang that lost priority the round before (no roll-off),
    noted in the Dice Log and the reports (not in the log row); in round 1 a tie is rolled off. Without rounds there is one line above
    the log. Saved, in the reports, and older battles (one gang, no roll) show as round 1."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    sec = "document.getElementById('h-log').closest('section')"
    place = pg.evaluate(f"(() => {{ const s = {sec}, rd = s.querySelector('.round'), p = rd?.querySelector('.prio-pick'), h = rd?.querySelector('.round-head'); if (!p) return 'missing'; if (s.querySelectorAll('.prio-pick').length !== 1) return 'more than one'; return p.nextElementSibling === h ? 'ok' : 'not right above the round tag'; }})()")
    if place != 'ok': out.append(f'Priority in round 1: {place}')
    look = pg.evaluate("""(() => { const p = document.querySelector('#view .round .prio-tag'), r = document.querySelector('#view .round .round-head .round-tag'); if (!p || !r) return null;
      const a = getComputedStyle(p), b = getComputedStyle(r); return { text: p.textContent, w: [Math.round(p.getBoundingClientRect().width), Math.round(r.getBoundingClientRect().width)], border: [a.borderTopStyle, a.borderTopColor, b.borderTopStyle, b.borderTopColor] }; })()""")
    if not look or look['text'] != 'Priority': out.append(f'Priority tag: {look}')
    else:
        if abs(look['w'][0] - look['w'][1]) > 1: out.append(f'Priority and Round tags differ in width: {look["w"]}')
        if look['border'][0] == 'none' or look['border'][:2] != look['border'][2:]: out.append(f'Priority tag border unlike the round tag: {look["border"]}')
    hs = pg.evaluate("(() => { const p = document.querySelector('#view .round .prio-tag'), c = document.querySelector('#view .round .prio-act'); const a = p.getBoundingClientRect(), b = c.getBoundingClientRect(); return [Math.round(a.height), Math.round(b.height), Math.round(a.top), Math.round(b.top)]; })()")
    if abs(hs[0] - hs[1]) > 1 or abs(hs[2] - hs[3]) > 1: out.append(f'Priority tag not as tall as the buttons (height, top): {hs}')
    btns = lambda r=1: pg.eval_on_selector_all(f'#view .prio-multi[data-round="{r}"] button', 'els => els.map(e => e.textContent.trim())')
    if btns() != ['Roll for me', 'Enter rolls', 'Set order']: out.append(f'buttons: {btns()}')
    prio = lambda: pg.evaluate('id => JSON.parse(JSON.stringify(S.battles[id].prio || {}))', bid)
    def die(r, stage, g, v):
        pg.click(f'#prio-dlg .prio-roll[data-stage="{stage}"][data-id="{g}"]'); pg.wait_for_timeout(120)
        pg.fill('#name-dlg-input', str(v)); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    # round 1: a tie is rolled off
    pg.click('#view .prio-multi[data-round="1"] [data-act=prioMode][data-mode=rolls]'); pg.wait_for_timeout(250)
    die(1, 0, 'kyn', 3); die(1, 0, 'fangs', 3)
    if pg.eval_on_selector_all('#prio-dlg .prio-sec-h', 'els => els.map(e => e.textContent)') != ['Everyone rolls', 'Roll-off for 1st–2nd']: out.append('round 1 tie not rolled off')
    die(1, 1, 'kyn', 2); die(1, 1, 'fangs', 5)
    pg.click('#prio-dlg [data-act=prioDlgClose]'); pg.wait_for_timeout(200)
    if prio().get('1', {}).get('order') != ['fangs', 'kyn'] or prio()['1'].get('tie'): out.append(f'round 1: {prio().get("1")}')
    top = pg.evaluate("document.querySelector('#view .prio-multi[data-round=\"1\"] .prio-place.first svg.prio-die .die-face')?.querySelectorAll('circle').length")
    if top != 5: out.append(f'the winner shows {top}, not its final roll 5')
    # round 2: tied, the Kyn lost round 1, so the Kyn go first
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.select_option('#c-by', a); pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', v); pg.select_option('#c-result', 'Seriously Injured')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(150); pg.click('#view [data-act=nextRound]'); pg.wait_for_timeout(200)
    if pg.evaluate("document.querySelectorAll('#view .round .prio-pick').length") != 2: out.append('round 2 has no Priority line')
    pg.click('#view .prio-multi[data-round="2"] [data-act=prioMode][data-mode=rolls]'); pg.wait_for_timeout(250)
    die(2, 0, 'kyn', 4); die(2, 0, 'fangs', 4)
    if len(pg.query_selector_all('#prio-dlg .prio-sec')) != 2: out.append('round 2 tie asked for a roll-off')
    note = pg.evaluate("() => document.querySelector('#prio-dlg .prio-tie-note')?.textContent || ''")
    if 'Tied on 4' not in note or 'Kyn goes first' not in note or 'lost priority last round' not in note: out.append(f'Dice Log tie note {note!r}')
    pg.click('#prio-dlg [data-act=prioDlgClose]'); pg.wait_for_timeout(200)
    p2 = prio().get('2', {})
    if p2.get('order') != ['kyn', 'fangs'] or p2.get('tie') != 'kyn' or p2.get('gang') != 'kyn': out.append(f'round 2: {p2}')
    row = pg.evaluate("() => document.querySelector('#view .prio-multi[data-round=\"2\"]')?.innerText || ''")
    if 'Tie' in row or 'lost priority' in row: out.append(f'tie noted in the log row: {row!r}')
    pg.wait_for_timeout(1300)
    if pg.evaluate('id => window.__store["battles/" + id].prio?.[2]?.tie', bid) != 'kyn': out.append('priority not saved')
    txt = pg.evaluate('id => reportText(S.battles[id])', bid).replace(pg.evaluate("S.gangs.kyn.name"), "Kyn").replace(pg.evaluate("S.gangs.fangs.name"), "Fangs")
    want = 'Priority: Round 1: 1st Fangs (3, then 5), 2nd Kyn (3, then 2); Round 2: 1st Kyn (4) – won the tie, having lost priority last round, 2nd Fangs (4)'
    if want not in txt: out.append(f'text report: {[l for l in txt.splitlines() if "riority" in l]}')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    # the print report puts each round's priority above that round (only if the round is in the XP table; else in the summary)
    pp = pg.evaluate("() => [[...document.querySelectorAll('#print-paper tr.prio-row')].map(t => t.textContent), document.querySelector('#print-paper').innerText]")
    if not ((len(pp[0]) == 2 and 'won the tie' in pp[0][1]) or ('Round 2:' in pp[1] and 'won the tie' in pp[1])): out.append(f'print report lacks the per-round priority: {pp[0]}')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
    pg.click('#view [data-act=dropRound]'); pg.wait_for_timeout(150)
    if '2' in prio(): out.append('removing round 2 kept its priority')
    # every die faces the screen and shows just the roll
    faces = pg.evaluate("[1,2,3,4,5,6].map(n => { const t = document.createElement('div'); t.innerHTML = dieSvg(n); return [n, t.querySelector('.die-face').querySelectorAll('circle').length, t.querySelectorAll('circle').length, t.querySelector('svg').dataset.face]; })")
    for n, fc, allc, f in faces:
        if fc != n or allc != n or f != str(n): out.append(f'die {n}: {fc} pips on its face, {allc} in all')
    if len(set(pg.evaluate("[...document.querySelectorAll('svg.prio-die linearGradient')].map(g => g.id)"))) != pg.evaluate("document.querySelectorAll('svg.prio-die linearGradient').length"): out.append('dice share gradient ids')
    # without rounds: one line above the log
    pg.evaluate('id => { S.battles[id].noRounds = true; render(); }', bid); pg.wait_for_timeout(150)
    loc = pg.evaluate(f"(() => {{ const s = {sec}, ps = s.querySelectorAll('.prio-pick'); return ps.length === 1 && !ps[0].closest('.round') && (ps[0].compareDocumentPosition(s.querySelector('.rows')) & 4) ? 'ok' : ps.length + ' lines'; }})()")
    if loc != 'ok': out.append(f'without rounds: {loc}')
    # an older battle: one gang, no roll, shows as round 1's winner
    pg.evaluate('id => { const b = S.battles[id]; delete b.noRounds; delete b.prio; b.priority = "kyn"; render(); }', bid); pg.wait_for_timeout(150)
    old = pg.evaluate("() => document.querySelector('#view .prio-multi[data-round=\"1\"] .prio-place')?.innerText.replace(/\\s+/g, ' ').trim()")
    if old != '1st Kyn': out.append(f'older battle: {old!r}')
    out += pg.errors; close(pg)
    return out

def t_beasts_go_with_owner():
    """Who is taking part: a beast, pet or familiar always goes with its owner. Choosing the owner chooses their beasts;
    choosing a beast chooses its owner (and the owner's other beasts); un-choosing either un-chooses them all. A beast can't be
    chosen if its owner can't take part."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, gangs=('kyn', 'gsc'), tag=False)
    pairs = pg.evaluate("Object.values(S.gangs).flatMap(g => g.fighters.filter(f => isBeast(f) && f.owner && ['kyn', 'gsc'].includes(g.id)).map(f => [f.id, f.owner]))")
    if not pairs: out.append('no beasts with owners to test'); close(pg); return out
    beast, owner = pairs[0]
    chosen = lambda: set(pg.evaluate('id => S.battles[id].participants || []', bid))
    click = lambda fid: pg.evaluate("id => document.querySelector(`#view .taking-part .part-chip[data-id='${id}']`).click()", fid)
    grp = "o => { const c = document.querySelector(`#view .taking-part .part-chip[data-id='${o}']`).closest('.part-group'); return c && { joined: c.classList.contains('joined'), ids: [...c.querySelectorAll('.part-chip')].map(x => x.dataset.id), dots: c.querySelectorAll('.gdot').length, border: getComputedStyle(c).borderTopColor, inner: [...c.querySelectorAll('.part-chip')].map(x => getComputedStyle(x).borderTopColor) }; }"
    gi = pg.evaluate(grp, owner)
    if not gi: out.append('owner and beast are not grouped together')
    elif gi['ids'][:1] != [owner] or beast not in gi['ids']: out.append(f'group order: {gi["ids"]}')
    elif gi['joined']: out.append('group joined before anyone was chosen')
    else:
        # before anyone is chosen the group already has one shared, plain border (like an unchosen fighter's), none inside
        plain = pg.evaluate("(() => { const c = [...document.querySelectorAll('#view .taking-part .part-chip[aria-pressed=false]')].find(x => !x.closest('.part-group') && !x.classList.contains('unavail')); return c ? getComputedStyle(c).borderTopColor : null; })()")
        if gi['border'] != plain or any(c != 'rgba(0, 0, 0, 0)' for c in gi['inner']) or gi['dots']: out.append(f'unchosen group: border {gi["border"]} (plain chips {plain}), inside {gi["inner"]}, squares {gi["dots"]}')
        if pg.evaluate("o => { const g = document.querySelector(`#view .taking-part .part-chip[data-id='${o}']`).closest('.part-group'); const r = [...g.querySelectorAll('.part-chip')].map(c => c.getBoundingClientRect().top); return Math.max(...r) - Math.min(...r) > 2; }", owner): out.append('the group wraps onto two lines')
    marks = pg.evaluate("[...document.querySelectorAll('#view .taking-part .part-chip')].map(c => [c.dataset.id, !!c.querySelector('.beast-mark'), c.querySelector('.beast-mark')?.textContent, (c.querySelector('.beast-mark')?.previousSibling?.textContent || '')])")
    beasts = pg.evaluate("Object.fromEntries(Object.values(FIDX).filter(isBeast).map(f => [f.id, (f.type || '') + ' ' + f.name]))")
    kinds = set()
    for fid, has, txt, before in marks:
        if has != (fid in beasts): out.append(f'{fid}: mark shown={has}, beast={fid in beasts}')
        elif has:
            t = beasts[fid].lower(); want_icon = '👺' if 'familiar' in t else '🤖' if 'techmite' in t else '🐕'; kinds.add(want_icon)
            if txt != want_icon or before != pg.evaluate("id => nameAt(FIDX[id])", fid): out.append(f'{fid}: mark {txt!r} (want {want_icon}) not right after the name ({before!r})')
    if not {'👺', '🤖'} <= kinds: out.append(f'test data lacks a familiar and a Techmite: {kinds}')
    if pg.evaluate("beastIcon({ type: 'Cyber-mastiff (Beast)', name: 'Rex' })") != '🐕': out.append('other beasts do not get the dog')
    count = lambda: pg.evaluate("o => { const tp = document.querySelector(`#view .taking-part .part-chip[data-id='${o}']`).closest('.chips').previousElementSibling; return tp.querySelector('.mono').textContent.trim(); }", owner)
    click(owner); pg.wait_for_timeout(150)
    if beast not in chosen(): out.append('choosing the owner did not choose their beast')
    if count() != '1 taking part': out.append(f'owner and beast counted as {count()!r}, not one unit')
    gi = pg.evaluate(grp, owner)
    if not (gi and gi['joined']): out.append('chosen owner and beast do not share one border')
    elif gi['dots'] != 1 or gi['border'] == 'rgba(0, 0, 0, 0)' or any(c != 'rgba(0, 0, 0, 0)' for c in gi['inner']): out.append(f'joined group look: {gi}')
    if os.environ.get('SHOT'): pg.locator('#view .taking-part').screenshot(path=os.environ['SHOT'])
    click(owner); pg.wait_for_timeout(150)
    if beast in chosen() or owner in chosen(): out.append('un-choosing the owner left the beast chosen')
    click(beast); pg.wait_for_timeout(150)
    if owner not in chosen(): out.append('choosing a beast did not choose its owner')
    others = [b for b, o in pairs if o == owner and b != beast]
    if others and not set(others) <= chosen(): out.append("choosing a beast did not choose the owner's other beasts")
    click(beast); pg.wait_for_timeout(150)
    if owner in chosen() or beast in chosen(): out.append('un-choosing a beast left its owner chosen')
    if not pg.evaluate("id => document.querySelector(`#view .taking-part .part-chip[data-id='${id}'] .gdot`) === null", beast): out.append('beast chip still marked')
    # owner can't take part: neither can the beast
    pg.evaluate("o => { const u = unavailIn; window.unavailIn = (bb, id) => id === o ? { s: 'recovery', from: '' } : u(bb, id); render(); }", owner); pg.wait_for_timeout(150)
    click(beast); pg.wait_for_timeout(150)
    if beast in chosen(): out.append("a beast was chosen while its owner can't take part")
    if 'so neither can' not in pg.inner_text('#toast'): out.append(f'message: {pg.inner_text("#toast")!r}')
    out += pg.errors; close(pg)
    return out


def t_gang_tactics():
    """XP log: under each player gang (not NPC sides) the action taker list offers "Gang Tactic 🃏", even before anyone is
    chosen to take part. Choosing it turns the action into a list of that gang's Gang Tactics. Logging one gives no XP and
    changes nothing else; it shows in the log, the print report and the text report."""
    out = []
    pg = page('claude')
    npc = pg.evaluate("Object.values(S.gangs).find(g => g.npc)?.id || null")
    gangs = ('kyn', 'fangs') + ((npc,) if npc else ())
    bid = new_battle(pg, gangs=gangs, tag=False)
    groups = pg.evaluate("[...document.querySelectorAll('#c-by optgroup')].map(g => [g.label, [...g.querySelectorAll('option')].map(o => [o.value, o.textContent])])")
    tac = {lbl: [o for o in opts if o[0].startswith('tactic:')] for lbl, opts in groups}
    for gid in ('kyn', 'fangs'):
        lbl = pg.evaluate("id => S.gangs[id].short || S.gangs[id].name", gid)
        if tac.get(lbl) != [[f'tactic:{gid}', 'Gang Tactic 🃏']]: out.append(f'{gid}: {tac.get(lbl)}')
        else:
            first = dict(groups)[lbl][0]
            if first[0] != f'tactic:{gid}': out.append(f'{gid}: Gang Tactic is not the first option under the gang')
    if npc:
        lbl = pg.evaluate("id => S.gangs[id].short || S.gangs[id].name", npc)
        if any(o for o in tac.get(lbl, [])): out.append('an NPC side offers a Gang Tactic')
    if pg.evaluate("[...document.querySelectorAll('#c-target option')].some(o => o.value.startsWith('tactic:'))"): out.append('targets offer Gang Tactics')
    # choose it: the action becomes the gang's tactics
    pg.select_option('#c-by', 'tactic:kyn'); pg.wait_for_timeout(150)
    have = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].filter(o => o.value).map(o => o.value)")
    want = pg.evaluate("id => [...new Set(gangTactics('kyn').filter(t => !t.pc || (S.battles[t.pc]?.date || '') <= S.battles[id].date).map(t => t.name))]", bid)
    if not want: out.append('kyn has no gang tactics to test with')
    if sorted(have) != sorted(want): out.append(f'tactics offered {have}, gang has {want}')
    if pg.query_selector('#c-action') or pg.query_selector('#c-target') or pg.query_selector('#c-result'): out.append('action/target/result lists still shown for a Gang Tactic')
    if pg.inner_text('#view .composer .c-xp').strip() != 'N/A': out.append(f'composer XP: {pg.inner_text("#view .composer .c-xp")!r}')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(150)
    if pg.evaluate('id => (S.battles[id].events || []).length', bid): out.append('logged a Gang Tactic without choosing one')
    if want:
        pg.select_option('#c-tactic', want[0]); pg.wait_for_timeout(150)
        pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
        evs = pg.evaluate('id => S.battles[id].events', bid)
        e = evs[0] if evs else {}
        if not (len(evs) == 1 and e.get('action') == 'Gang Tactic' and e.get('gang') == 'kyn' and e.get('tactic') == want[0] and not e.get('by')): out.append(f'event: {evs}')
        if pg.evaluate('id => S.battles[id].participants || []', bid): out.append('logging a tactic chose someone to take part')
        if pg.evaluate('id => (S.battles[id].injuries || []).length', bid): out.append('logging a tactic added an injury')
        if pg.evaluate('id => Object.values(battleXp(S.battles[id])).some(r => r.log)', bid): out.append('a Gang Tactic gave XP')
        if pg.evaluate("document.getElementById('c-by').value") != '' or pg.query_selector('#c-tactic'): out.append('add row did not go back to a fighter action')
        row = f"#view .row[data-ev='{e.get('id')}']"
        if os.environ.get('SHOT'):
            pg.select_option('#c-by', 'tactic:fangs'); pg.wait_for_timeout(150)
            pg.locator("xpath=//h2[@id='h-log']/ancestor::section").screenshot(path=os.environ['SHOT'])
        if pg.evaluate(f"document.querySelector(\"{row} select[data-bind$='.by']\").value") != 'tactic:kyn': out.append('logged row does not show the Gang Tactic')
        if pg.evaluate(f"document.querySelector(\"{row} select[data-bind$='.tactic']\").value") != want[0]: out.append('logged row does not show the tactic')
        if pg.inner_text(f"{row} .c-xp").strip().split()[0] != 'N/A': out.append('logged row XP is not N/A')
        pg.wait_for_timeout(1200)
        if pg.evaluate("id => window.__store['battles/' + id].events?.[0]?.tactic", bid) != want[0]: out.append('not saved')
        txt = pg.evaluate("id => reportText(S.battles[id])", bid)
        if f'Gang Tactic: {want[0]}' not in txt: out.append('text report lacks the Gang Tactic')
        pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
        if want[0] not in pg.inner_text('#print-paper'): out.append('print report lacks the Gang Tactic')
        pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
        # each tactic once per gang per battle: the logged one is gone from the add row, but stays on its own row
        pg.select_option('#c-by', 'tactic:kyn'); pg.wait_for_timeout(150)
        left = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].filter(o => o.value).map(o => o.value)")
        if want[0] in left or sorted(left) != sorted(want[1:]): out.append(f'after playing {want[0]}, the add row offers {left}')
        rowt = pg.evaluate(f"[...document.querySelectorAll(\"{row} select[data-bind$='.tactic'] option\")].filter(o => o.value).map(o => o.value)")
        if want[0] not in rowt: out.append('the logged row no longer lists its own tactic')
        if len(want) > 1:
            pg.select_option('#c-tactic', want[1]); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
            pg.select_option('#c-by', 'tactic:kyn'); pg.wait_for_timeout(150)
            r1 = pg.evaluate(f"[...document.querySelectorAll(\"{row} select[data-bind$='.tactic'] option\")].filter(o => o.value).map(o => o.value)")
            if want[1] in r1: out.append("a row offers a tactic another row already played")
            left = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].filter(o => o.value).map(o => o.value)")
            if want[0] in left or want[1] in left: out.append(f'after two tactics the add row offers {left}')
            fl = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].map(o => o.textContent)")
            if len(want) == 2 and fl != ['All played this battle']: out.append(f'all played: {fl}')
            pg.evaluate("id => { S.battles[id].events = S.battles[id].events.slice(0, 1); render(); }", bid); pg.wait_for_timeout(150)
        # the other gang can still play the same tactic
        pg.select_option('#c-by', 'tactic:fangs'); pg.wait_for_timeout(150)
        fw = pg.evaluate("[...new Set(gangTactics('fangs').map(t => t.name))]")
        fo = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].filter(o => o.value).map(o => o.value)")
        if sorted(fo) != sorted(pg.evaluate("id => [...new Set(gangTactics('fangs').filter(t => !t.pc || (S.battles[t.pc]?.date || '') <= S.battles[id].date).map(t => t.name))]", bid)): out.append(f'fangs offered {fo} of {fw}')
        pg.select_option('#c-by', ''); pg.wait_for_timeout(100)
        # turning the row into a fighter's action and back
        fid = pg.evaluate("Object.values(FIDX).find(f => f.gang === 'kyn' && !isGone(f) && canEarnXp(f.id))?.id")
        pg.evaluate("([id, f]) => { S.battles[id].participants = [f]; render(); }", [bid, fid]); pg.wait_for_timeout(150)
        pg.select_option(f"{row} select[data-bind$='.by']", fid); pg.wait_for_timeout(150)
        e2 = pg.evaluate('id => S.battles[id].events[0]', bid)
        if e2.get('by') != fid or e2.get('gang') or e2.get('tactic') or e2.get('action') == 'Gang Tactic': out.append(f'to a fighter: {e2}')
        pg.select_option(f"{row} select[data-bind$='.by']", 'tactic:fangs'); pg.wait_for_timeout(150)
        e3 = pg.evaluate('id => S.battles[id].events[0]', bid)
        if e3.get('by') or e3.get('gang') != 'fangs' or e3.get('action') != 'Gang Tactic' or e3.get('tactic'): out.append(f'back to a tactic: {e3}')
    out += pg.errors; close(pg)
    return out


def t_gang_box_player():
    """Gangs in this battle: the player's name lines up with the gang name, not with the colour square (wide and narrow)."""
    out = []
    for w in (1400, 400):
        pg = page('claude', width=w)
        new_battle(pg, tag=False)
        rows = pg.evaluate("[...document.querySelectorAll('#view .gang-box .gb-gang')].map(b => { const n = b.querySelector('.gb-name > span:not(.sr-only):not(.gdot)'), d = b.querySelector('.gdot'), p = b.querySelector('.gb-sub'); return p ? [n.textContent, Math.round(n.getBoundingClientRect().left), Math.round(p.getBoundingClientRect().left), Math.round(d.getBoundingClientRect().left), Math.round(d.getBoundingClientRect().right), Math.round(n.getBoundingClientRect().top), Math.round(p.getBoundingClientRect().top)] : null; }).filter(Boolean)")
        if not rows: out.append(f'{w}px: no gang with a player name to check')
        for name, nl, pl, dl, dr, nt, pt in rows:
            if abs(nl - pl) > 1: out.append(f'{w}px {name}: player starts at {pl}, gang name at {nl}')
            if pl <= dr: out.append(f'{w}px {name}: player name sits under the colour square')
            if pt <= nt: out.append(f'{w}px {name}: player name is not below the gang name')
        if w == 1400 and os.environ.get('SHOT'): pg.locator('#view .gangs-field').screenshot(path=os.environ['SHOT'])
        out += pg.errors; close(pg)
    return out


def t_location_icons():
    """Pre-battle sequence, Location: Hive carries a gear (⚙️) and Ash Wastes the radioactive sign (☢️), after the name; choosing one still works."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, tag=False)
    chips = pg.evaluate("[...document.querySelectorAll('#view [data-act=setLocation]')].map(c => [c.dataset.id, c.textContent.trim(), c.lastElementChild?.className, c.lastElementChild?.getAttribute('aria-hidden')])")
    want = [['hive', 'Hive⚙️', 'loc-ico', 'true'], ['wastes', 'Ash Wastes☢️', 'loc-ico', 'true']]
    if chips != want: out.append(f'location buttons: {chips}')
    pg.click("#view [data-act=setLocation][data-id=wastes]"); pg.wait_for_timeout(150)
    if pg.evaluate('id => S.battles[id].location', bid) != 'wastes': out.append('choosing Ash Wastes did not set the location')
    if pg.get_attribute("#view [data-act=setLocation][data-id=wastes]", 'aria-pressed') != 'true': out.append('Ash Wastes not shown as chosen')
    if os.environ.get('SHOT'): pg.locator("#view [data-act=setLocation][data-id=wastes]").locator('xpath=..').screenshot(path=os.environ['SHOT'])
    out += pg.errors; close(pg)
    return out


def t_xp_log_zero():
    """No dotted zeros: IBM Plex Mono's 0 has a dot inside, so the embedded "LS Plain Zero" font (Plex Mono's 0 without the
    dot, regular and semi-bold, only U+0030) comes first wherever Plex Mono is used: the app, the print preview and the
    saved report."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a = pg.evaluate("[...document.querySelectorAll('#c-by option')].map(o => o.value).find(v => v && !v.startsWith('tactic:'))")
    pg.select_option('#c-by', a); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    # every font stack that names Plex Mono puts the plain zero first (stylesheets, incl. --font-mono and the report CSS)
    bad = pg.evaluate("""() => { const bad = [];
      for (const sh of document.styleSheets) { let rules; try { rules = sh.cssRules; } catch (e) { continue; }
        for (const r of rules) { const t = r.cssText || ''; for (const m of t.matchAll(/(font-family|--font-mono)\\s*:\\s*([^;}]*)/g)) if (/Plex Mono/.test(m[2]) && !/^\\s*"LS Plain Zero"/.test(m[2])) bad.push(m[0].slice(0, 80)); } }
      return bad; }""")
    if bad: out.append(f'font stacks without the plain zero first: {bad[:4]}')
    for sel in ('#view .rows .c-xp .tag', '#view .rows .row .n', '.mono, .num'):
        f = pg.evaluate(f"(() => {{ const e = document.querySelector('{sel}'); return e ? getComputedStyle(e).fontFamily : null; }})()")
        if f and not f.replace(' ', '').startswith('"LSPlainZero"'): out.append(f'{sel}: font {f!r}')
    # the faces: only the digit 0, and the drawn 0 is hollow (no dot) at both weights
    r = pg.evaluate("""async () => { const res = {};
      for (const w of [400, 600]) {
        const zero = await document.fonts.load(`${w} 40px "LS Plain Zero"`, '0'), one = await document.fonts.load(`${w} 40px "LS Plain Zero"`, '1');
        const c = document.createElement('canvas'); c.width = 300; c.height = 300; const x = c.getContext('2d');
        x.font = `${w} 240px "LS Plain Zero", serif`; x.textBaseline = 'alphabetic'; x.fillStyle = '#000';
        const m = x.measureText('0'); const left = 150 - m.width / 2; x.fillText('0', left, 250);
        const a = (px, py) => x.getImageData(Math.round(px), Math.round(py), 1, 1).data[3];
        const cx = left + m.width / 2, cy = 250 - 240 * 0.349;   // middle of the 0 (cap height ~0.698 em)
        const ring = Math.max(...Array.from({ length: Math.ceil(m.width / 2) }, (_, i) => a(left + i, cy)));
        res[w] = { faces: zero.length, facesFor1: one.length, centre: a(cx, cy), ring, width: Math.round(m.width) };
      } return res; }""")
    for w, v in r.items():
        if v['faces'] != 1 or v['facesFor1'] != 0: out.append(f'{w}: faces {v}')
        elif v['centre'] != 0 or v['ring'] < 200: out.append(f'{w}: the 0 is not hollow: {v}')
        elif v['width'] != 144: out.append(f'{w}: 0 is not Plex Mono width (0.6 em): {v}')
    # the saved report file carries the face and puts it first
    rf = pg.evaluate("id => reportFile(S.battles[id])", bid)
    if '@font-face{font-family:"LS Plain Zero"' not in rf: out.append('saved report lacks the plain zero font')
    import re as _re
    if _re.search(r'font-family:\s*"IBM Plex Mono"', rf): out.append('saved report names Plex Mono without the plain zero first')
    out += pg.errors; close(pg)
    return out

def t_add_row_fresh():
    """XP log: column titles (Action Taker, Action, Target, Result, XP) are centred over their columns. The add row starts
    with each list showing its column's name ("Select participating gangers" while no one is taking part), needs an action
    and a result to add, and goes back to the column names after every event added (it doesn't remember the last one)."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    head = pg.evaluate("""() => { const h = [...document.querySelectorAll('#view .row.head > span')], c = [...document.querySelector('#view .row.composer').children];
      return h.map((s, i) => [s.textContent, getComputedStyle(s).textAlign, Math.round(s.getBoundingClientRect().left - c[i].getBoundingClientRect().left), Math.round(s.getBoundingClientRect().width - c[i].getBoundingClientRect().width)]).filter(x => x[0]); }""")
    if [h[0] for h in head] != ['Action Taker', 'Action', 'Target', 'Result', 'XP']: out.append(f'titles: {[h[0] for h in head]}')
    for t, al, dl, dw in head:
        if al != 'center' or abs(dl) > 1 or abs(dw) > 1: out.append(f'{t!r} not centred over its column: align={al} offset={dl} width diff={dw}')
    # the text's middle is over the middle of its list (Action Taker and Target lists come after a gang colour square)
    mids = pg.evaluate("""() => { const h = [...document.querySelectorAll('#view .row.head > span')], c = [...document.querySelector('#view .row.composer').children];
      return h.map((s, i) => { if (!s.textContent) return null; const r = document.createRange(); r.selectNodeContents(s); const t = r.getBoundingClientRect();
        const f = c[i].querySelector('select') || c[i]; const fr = f.getBoundingClientRect();
        return [s.textContent, Math.round((t.left + t.right) / 2 - (fr.left + fr.right) / 2)]; }).filter(Boolean); }""")
    for t, off in mids:
        if abs(off) > 2: out.append(f'{t!r} is {off}px off the middle of its list')
    shown = lambda: pg.evaluate("['c-by', 'c-action', 'c-target', 'c-result'].map(id => { const s = document.getElementById(id); return s ? s.options[s.selectedIndex].text : null; })")
    want = ['Action Taker', 'Action', 'Target', 'Result']
    if shown() != want: out.append(f'add row starts on {shown()}')
    if pg.inner_text('#view .composer .c-xp').strip() != '–': out.append('XP preview not blank at the start')
    if pg.evaluate("[...document.querySelectorAll('#c-result option')].length") != 1: out.append('results offered before an action is chosen')
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    n = lambda: pg.evaluate('id => (S.battles[id].events || []).length', bid)
    toast = lambda: pg.evaluate("document.getElementById('toast')?.textContent || ''")
    pg.select_option('#c-by', a); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(150)
    if n() or 'action' not in toast(): out.append(f'added without an action (toast {toast()!r})')
    pg.select_option('#c-action', 'Shoot'); pg.wait_for_timeout(100)
    if shown()[3] != 'Result': out.append(f'choosing Shoot filled in the result: {shown()[3]}')
    pg.select_option('#c-target', v); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(150)
    if n() or 'result' not in toast(): out.append(f'added without a result (toast {toast()!r})')
    pg.select_option('#c-result', 'Out of Action'); pg.wait_for_timeout(100)
    if pg.inner_text('#view .composer .c-xp').strip() in ('–', ''): out.append('no XP preview once the row is filled in')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    evs = pg.evaluate('id => S.battles[id].events', bid)
    if len(evs) != 1 or evs[0]['by'] != a or evs[0]['action'] != 'Shoot' or evs[0]['target'] != v or evs[0]['result'] != 'Out of Action': out.append(f'event: {evs}')
    if shown() != want: out.append(f'after adding, the add row shows {shown()} (remembered the last event)')
    if pg.evaluate("document.activeElement?.id") != 'c-by': out.append('focus not back on Action Taker')
    if os.environ.get('SHOT'): pg.locator("xpath=//h2[@id='h-log']/ancestor::section").screenshot(path=os.environ['SHOT'])
    # an action with a set result still fills it in when chosen
    pg.select_option('#c-action', 'Medicate'); pg.wait_for_timeout(100)
    if shown()[3] != 'Wound Recovered': out.append(f'Medicate result: {shown()[3]}')
    pg.select_option('#c-action', ''); pg.wait_for_timeout(100)
    if shown()[1:] != ['Action', 'Target', 'Result']: out.append(f'back to no action: {shown()}')
    out += pg.errors; close(pg)
    return out


def t_themselves_aligned():
    """XP log: "Themselves" (the target of Attempt Recovery) lines up with the target lists above and below it, not with the
    gang colour square in front of them, in logged rows and in the add row."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.evaluate("([id, a, v]) => { const b = S.battles[id]; b.events = [{ id: 'e1', action: 'Shoot', by: a, target: v, result: 'Seriously Injured', round: 1, xp: null, bonus: null, note: '' }, { id: 'e2', action: 'Attempt Recovery', by: v, target: '', result: 'Failed to Recover', round: 1, xp: null, bonus: null, note: '' }]; render(); }", [bid, a, v])
    pg.wait_for_timeout(150)
    pg.select_option('#c-by', v); pg.wait_for_timeout(150)   # still Seriously Injured: the add row offers only Attempt Recovery
    pg.select_option('#c-action', 'Attempt Recovery'); pg.wait_for_timeout(150)
    r = pg.evaluate("""() => { const sel = document.querySelector("#view .row[data-ev='e1'] .c-tg select").getBoundingClientRect().left;
      const them = [...document.querySelectorAll('#view .c-tg .self-tg')].map(s => [s.textContent, Math.round(s.getBoundingClientRect().left - sel)]);
      const dot = document.querySelector("#view .row[data-ev='e1'] .c-tg .gdot").getBoundingClientRect().left;
      return { them, dotOff: Math.round(dot - sel) }; }""")
    if len([t for t in r['them'] if t[0] == 'Themselves']) != 2: out.append(f'expected Themselves in the logged row and the add row: {r}')
    for t, off in r['them']:
        if t == 'Themselves' and abs(off) > 1: out.append(f'Themselves starts {off}px from the target list (the colour square is at {r["dotOff"]}px)')
    if os.environ.get('SHOT'): pg.locator('#view .rows').screenshot(path=os.environ['SHOT'])
    out += pg.errors; close(pg)
    return out


def t_xp_box_steady():
    """XP log: the add row's XP box sits where it will be once the event is added (in line with the logged rows' XP boxes),
    for a fighter's action and for a Gang Tactic."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.select_option('#c-by', a); pg.select_option('#c-action', 'Shoot'); pg.select_option('#c-target', v); pg.select_option('#c-result', 'Seriously Injured'); pg.wait_for_timeout(100)
    pos = "sel => { const t = document.querySelector(sel + ' .c-xp .tag').getBoundingClientRect(); return [Math.round(t.left), Math.round(t.right)]; }"
    before = pg.evaluate(pos, '#view .row.composer')
    pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    eid = pg.evaluate('id => S.battles[id].events[0].id', bid)
    after = pg.evaluate(pos, f"#view .row[data-ev='{eid}']")
    if abs(before[1] - after[1]) > 1: out.append(f'XP box moved when added: add row {before}, logged {after}')
    if pg.evaluate("[...document.querySelectorAll('#view .xp-spacer')].some(b => getComputedStyle(b).visibility !== 'hidden' || b.tabIndex !== -1 || b.dataset.act)"): out.append('the spacer is visible, focusable or does something')
    # a Gang Tactic too
    pg.select_option('#c-by', 'tactic:kyn'); pg.wait_for_timeout(150)
    t = pg.evaluate("[...document.querySelectorAll('#c-tactic option')].map(o => o.value).find(Boolean)")
    if t:
        pg.select_option('#c-tactic', t); before = pg.evaluate(pos, '#view .row.composer')
        pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
        eid = pg.evaluate('id => S.battles[id].events.at(-1).id', bid)
        after = pg.evaluate(pos, f"#view .row[data-ev='{eid}']")
        if abs(before[1] - after[1]) > 1: out.append(f'Gang Tactic XP box moved when added: add row {before}, logged {after}')
    out += pg.errors; close(pg)
    return out


def t_injury_dice():
    """Lasting injuries: the D66 roll shows as two dice facing the screen, as tall as the field and lined up under the "D66 roll"
    text: blank until a roll is in, then the right faces (from the pop-up or the Roll button). Clicking them enters, changes
    or clears the whole roll. "Fighter" sits over the name in the list. "Caused by" names events by their XP log number and in words, e.g.
    "#1 Renascor shooting Walter"."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    an, vn = pg.evaluate("([a, v]) => [fname(a), fname(v)]", [a, v])
    pg.evaluate("([id, a, v]) => { const b = S.battles[id]; b.events = [{ id: 'e1', action: 'Shoot', by: a, target: v, result: 'Out of Action', round: 1, xp: null, bonus: null, note: '' }, { id: 'e2', action: 'Charge', by: v, target: a, result: 'Out of Action', round: 1, xp: null, bonus: null, note: '' }, { id: 'e3', action: 'Shoot', by: a, target: v, result: 'Out of Action', round: 2, xp: null, bonus: null, note: '' }]; b.roundCount = 2; b.injuries = [{ id: 'i1', victim: v, roll: '', result: '', cause: 'e1', d3: '', extra: '', outcome: '', note: '' }]; render(); }", [bid, a, v])
    pg.wait_for_timeout(150)
    faces = lambda: pg.evaluate("[...document.querySelectorAll(\"#view .inj-dice svg.prio-die\")].map(d => d.dataset.face)")
    if pg.query_selector('input#in-i1-roll'): out.append('the roll is still a text field')
    if faces() != ['blank', 'blank']: out.append(f'no roll yet shows {faces()}, not two blank dice')
    if pg.evaluate("document.querySelectorAll('#view .inj-dice svg circle').length"): out.append('blank dice have pips')
    # the dice line up under the "D66 roll" text, and are as tall as the field
    m = pg.evaluate("""() => { const b = document.querySelector('#view .inj-dice'), lab = b.closest('label.field'), t = document.createRange(); t.setStart(lab.firstChild, 0); t.setEnd(lab.firstChild, lab.firstChild.textContent.length);
      const d = b.querySelector('svg').getBoundingClientRect(), r = document.querySelector("#view [data-act=rollD66]").getBoundingClientRect();
      return { text: Math.round(t.getBoundingClientRect().left), face: Math.round(d.left + d.width * 3 / 63), top: Math.round(d.top + d.height * 3 / 64), bottom: Math.round(d.top + d.height * 59 / 64), field: [Math.round(r.top), Math.round(r.bottom)] }; }""")
    if abs(m['text'] - m['face']) > 1: out.append(f'the dice start at {m["face"]}, the "D66 roll" text at {m["text"]}')
    if abs(m['top'] - m['field'][0]) > 2 or abs(m['bottom'] - m['field'][1]) > 2: out.append(f'dice not the size of the field: {m}')
    # "Fighter" over the name in the list
    f = pg.evaluate("""() => { const l = document.querySelector('#view .victim-field'), s = l.querySelector('select'), t = l.querySelector('.lbl'), d = l.querySelector('.gdot');
      const r = document.createRange(); r.selectNodeContents(t); return { text: Math.round(r.getBoundingClientRect().left), list: Math.round(s.getBoundingClientRect().left), dot: Math.round(d.getBoundingClientRect().left), dotBelow: d.getBoundingClientRect().top > t.getBoundingClientRect().bottom - 2 }; }""")
    if f['text'] - f['list'] != 12 or f['dot'] >= f['list'] or not f['dotBelow']: out.append(f'"Fighter" not over the name in the list: {f}')
    # enter a roll
    pg.click('#view .inj-dice svg:last-child'); pg.wait_for_timeout(150)
    d = pg.evaluate("document.getElementById('name-dlg').open ? [document.getElementById('name-dlg-title').textContent, document.getElementById('name-dlg-input').value, !document.getElementById('name-dlg-remove').hidden] : null")
    if not d or d[1] != '' or d[2] or 'Enter' not in d[0]: out.append(f'clicking the blank dice: pop-up {d}')
    pg.fill('#name-dlg-input', '35'); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if faces() != ['3', '5']: out.append(f'entering 35 shows {faces()}')
    if pg.evaluate("document.activeElement?.classList.contains('inj-dice')") is not True: out.append('focus not back on the dice')
    pg.click('#view .inj-dice'); pg.wait_for_timeout(150)
    d = pg.evaluate("[document.getElementById('name-dlg-input').value, !document.getElementById('name-dlg-remove').hidden]")
    if d != ['35', True]: out.append(f'changing the roll: pop-up {d}')
    pg.fill('#name-dlg-input', '71'); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if pg.evaluate('id => S.battles[id].injuries[0].roll', bid) != '35': out.append('a roll of 71 was accepted')
    pg.click('#view .inj-dice'); pg.wait_for_timeout(150); pg.fill('#name-dlg-input', '6 2'); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if pg.evaluate('id => S.battles[id].injuries[0].roll', bid) != '62' or faces() != ['6', '2']: out.append(f'changed to 62: {faces()}')
    res = pg.evaluate("document.querySelector('#view .inj .res-line .tag')?.textContent")
    if not res or 'Awaiting' in res: out.append(f'no result for the roll: {res!r}')
    for _ in range(3):
        pg.click('#view [data-act=rollD66]'); pg.wait_for_timeout(150)
        r = pg.evaluate('id => S.battles[id].injuries[0].roll', bid)
        if faces() != [r[0], r[1]]: out.append(f'rolled {r}, dice show {faces()}')
    pg.click('#view .inj-dice'); pg.wait_for_timeout(150); pg.click('#name-dlg-remove'); pg.wait_for_timeout(200)
    if pg.evaluate('id => S.battles[id].injuries[0].roll', bid) != '' or faces() != ['blank', 'blank']: out.append('Remove did not go back to blank dice')
    # Caused by: the event's number in the XP log, then the event in words
    cause = pg.evaluate("[...document.querySelectorAll('#in-i1-cause option')].map(o => [o.value, o.textContent])")
    want = {'e1': f'#1 {an} shooting {vn}', 'e2': f'#2 {vn} charging {an}', 'e3': f'#3 {an} shooting {vn}'}
    got = {k: t for k, t in cause if k.startswith('e')}
    if got != want: out.append(f'Caused by options: {got}')
    if pg.evaluate("document.getElementById('in-i1-cause').value") != 'e1': out.append('Caused by lost its choice')
    if os.environ.get('SHOT'): pg.locator('#view .inj').first.screenshot(path=os.environ['SHOT'])
    out += pg.errors; close(pg)
    return out

def t_ooa_off_table():
    """XP log: a fighter taken Out of Action (or Wrecked, or Out of Action on their own recovery roll) is off the battlefield:
    from then on they aren't offered as action taker or target (add row, later rows, Coup de Grâce's other fighters). Rows
    before it still offer them, and removing the event brings them back."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    a, a2 = pg.evaluate("Object.values(FIDX).filter(f => f.gang === 'kyn' && !isGone(f) && !isBeast(f) && !['crew','vehicle'].includes(f.role)).slice(0, 2).map(f => f.id)")
    v, w, x = pg.evaluate("Object.values(FIDX).filter(f => f.gang === 'fangs' && !isGone(f) && !isBeast(f) && !['crew','vehicle'].includes(f.role)).slice(0, 3).map(f => f.id)")
    offered = lambda sel: pg.evaluate(f"[...document.querySelectorAll('{sel} option')].map(o => o.value).filter(v => v && !v.startsWith('tactic:') && !v.startsWith('__'))")
    def log(by, action, target, result):
        pg.select_option('#c-by', by); pg.select_option('#c-action', action)
        if target: pg.select_option('#c-target', target)
        pg.select_option('#c-result', result); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    if v not in offered('#c-by') or v not in offered('#c-target') if pg.query_selector('#c-target') else False: out.append('fighter not offered before going Out of Action')
    log(a, 'Shoot', v, 'Out of Action')
    if v in offered('#c-by'): out.append('Out of Action fighter still offered as action taker')
    pg.select_option('#c-action', 'Shoot'); pg.wait_for_timeout(100)
    if v in offered('#c-target'): out.append('Out of Action fighter still offered as target')
    pg.select_option('#c-action', 'Coup de Grâce'); pg.wait_for_timeout(100)
    pg.select_option('#c-target', '__other'); pg.wait_for_timeout(150)
    if v in offered('#c-target'): out.append("Out of Action fighter offered under Coup de Grâce's other fighters")
    pg.select_option('#c-action', ''); pg.wait_for_timeout(100)
    e1 = pg.evaluate('id => S.battles[id].events[0].id', bid)
    if pg.evaluate(f"document.getElementById('ev-{e1}-target').value") != v: out.append('the row that took them out no longer shows them')
    # a later row doesn't offer them, the earlier row does
    log(w, 'Shoot', a, 'Seriously Injured')
    e2 = pg.evaluate('id => S.battles[id].events[1].id', bid)
    if v in offered(f'#ev-{e2}-by') or v in offered(f'#ev-{e2}-target'): out.append('a later row still offers the Out of Action fighter')
    if v not in offered(f'#ev-{e1}-by'): out.append('the earlier row no longer offers them as action taker')
    # Out of Action on their own recovery roll
    log(a2, 'Shoot', x, 'Seriously Injured')
    pg.select_option('#c-by', x); pg.wait_for_timeout(100); pg.select_option('#c-action', 'Attempt Recovery'); pg.select_option('#c-result', 'Out of Action'); pg.click('#view [data-act=addEvent]'); pg.wait_for_timeout(200)
    if x in offered('#c-by') or x in offered('#c-target'): out.append('fighter Out of Action from a recovery roll still offered')
    # Wrecked vehicle
    veh = pg.evaluate("Object.values(FIDX).find(f => (f.gang === 'kyn' || f.gang === 'fangs') && ['crew', 'vehicle'].includes(f.role) && !isGone(f))?.id")
    if not veh: out.append('no vehicle in the test gangs, so Wrecked was not checked')
    else:
        pg.evaluate("([id, f]) => { const b = S.battles[id]; b.location = 'wastes'; b.participants = [...new Set([...(b.participants || []), f])]; render(); }", [bid, veh]); pg.wait_for_timeout(150)
        if veh not in offered('#c-by'): out.append(f'vehicle {veh} not offered in the Ash Wastes, so Wrecked was not checked')
        else:
            log(w if pg.evaluate(f"FIDX['{veh}'].gang") == 'kyn' else a2, 'Shoot', veh, 'Wrecked')   # (a is Seriously Injured by now)
            if veh in offered('#c-by') or veh in offered('#c-target'): out.append('Wrecked vehicle still offered')
            if pg.evaluate("id => S.battles[id].events.at(-1).result", bid) != 'Wrecked': out.append('could not log the vehicle as Wrecked')
    # removing the event brings them back
    pg.click(f"#view .row[data-ev='{e1}'] [data-act=delEvent]"); pg.wait_for_timeout(200)
    if v not in offered('#c-by'): out.append('removing the Out of Action event did not bring them back')
    out += pg.errors; close(pg)
    return out


def t_dice_fields():
    """Every D6, D3 and D66 field is dice (two for a D66) facing the screen: blank until a roll is in, the faces as tall as a
    field. Clicking opens a pop-up that only takes rolls the dice can give (D6 one digit 1–6, D3 1–3, D66 two digits each
    1–6), and the Roll buttons show their result as dice. Lists of D66 rolls are one pair per roll plus a blank pair to add.
    Post-cycle actions with a D3/D6/D66 roll type use dice; a custom roll type keeps a text box. No dice text box is left
    anywhere in the campaign's battles."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    faces = lambda sel: pg.evaluate(f"(() => {{ const b = document.querySelector('{sel}'); return b ? [...b.querySelectorAll('svg.prio-die')].map(d => d.dataset.face) : null; }})()")
    dlg = lambda: pg.evaluate("(() => { const d = document.getElementById('name-dlg'), i = document.getElementById('name-dlg-input'); return d.open ? { title: document.getElementById('name-dlg-title').textContent, value: i.value, max: i.maxLength, mode: i.inputMode, remove: !document.getElementById('name-dlg-remove').hidden } : null; })()")
    def enter(sel, value, button='ok'):
        pg.click(sel); pg.wait_for_timeout(150); d = dlg()
        if d is None: return None
        if button == 'remove': pg.click('#name-dlg-remove')
        else: pg.fill('#name-dlg-input', value); pg.keyboard.press('Enter')
        pg.wait_for_timeout(200); return d
    val = lambda expr: pg.evaluate(f"id => {{ const b = S.battles[id]; return {expr}; }}", bid)
    # campaign battle sequence D6 and Treacherous conditions D66
    if faces('#b-deployD6') != ['blank']: out.append(f'deployment D6 starts as {faces("#b-deployD6")}')
    if faces('#b-troll') != ['blank', 'blank']: out.append(f'treacherous conditions D66 starts as {faces("#b-troll")}')
    d = enter('#b-deployD6', '7')
    if not d or d['max'] != 1 or d['mode'] != 'numeric' or d['remove']: out.append(f'D6 pop-up: {d}')
    if val('b.deployD6'): out.append('a D6 of 7 was accepted')
    enter('#b-deployD6', '4')
    if val('b.deployD6') != '4' or faces('#b-deployD6') != ['4']: out.append(f'D6 of 4: {val("b.deployD6")} / {faces("#b-deployD6")}')
    d = enter('#b-deployD6', '', 'remove')
    if not d or not d['remove'] or val('b.deployD6') or faces('#b-deployD6') != ['blank']: out.append('removing the D6 did not blank it')
    for bad in ('17', '39', '70', '5'):
        d = enter('#b-troll', bad)
        if bad == '17' and (not d or d['max'] != 2): out.append(f'D66 pop-up: {d}')
        if val('b.treachRoll'): out.append(f'a D66 of {bad} was accepted')
    enter('#b-troll', '35')
    if val('b.treachRoll') != '35' or faces('#b-troll') != ['3', '5']: out.append(f'D66 of 35: {faces("#b-troll")}')
    pg.click('#view [data-act=rollConf][data-field=deployD6]'); pg.wait_for_timeout(150)
    if faces('#b-deployD6') != [val('b.deployD6')]: out.append('rolled deployment D6 not shown as dice')
    pg.click('#view [data-act=rollTreach]'); pg.wait_for_timeout(150)
    r = val('b.treachRoll')
    if faces('#b-troll') != [r[0], r[1]]: out.append(f'rolled treacherous conditions {r}, dice show {faces("#b-troll")}')
    # side job D6
    sj = pg.evaluate("document.querySelector('#view .dice-box[id^=sj-]')?.id")
    if not sj: out.append('no Side Job dice')
    else:
        enter('#' + sj, '6')
        if faces('#' + sj) != ['6']: out.append(f'Side Job D6: {faces("#" + sj)}')
    # sizes: every dice face as tall as a field
    sizes = pg.evaluate("[...document.querySelectorAll('#view .dice-box')].map(b => { const d = b.querySelector('svg').getBoundingClientRect(); return [b.id, Math.round(d.height * 56 / 64)]; })")
    for i, h in sizes:
        if abs(h - 34) > 1: out.append(f'{i}: dice face {h}px tall, not the field height (34px)')
    # lasting injuries: D3, a list of D66 rolls, escape/ransom D6
    v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.evaluate("([id, v]) => { const b = S.battles[id]; b.injuries = [{ id: 'i1', victim: v, roll: '11', result: '', cause: null, d3: '', extra: '', outcome: '', note: '' }, { id: 'i2', victim: v, roll: '', result: '', cause: null, d3: '', extra: '', outcome: '', note: '' }]; b.injuryTable = 'n23'; const t = INJURY_TABLES[injTableFor(b.injuries[1], b)].rows.find(r => r[2] === 'Multiple Injuries'); b.injuries[1].roll = String(t[0]); render(); }", [bid, v])
    pg.wait_for_timeout(150)
    if faces('#in-i1-d3') != ['blank']: out.append(f'Lesson Learnt D3 starts as {faces("#in-i1-d3")}')
    d = enter('#in-i1-d3', '4')
    if not d or d['max'] != 1 or pg.evaluate("S.battles[cur().id].injuries[0].d3"): out.append('a D3 of 4 was accepted')
    enter('#in-i1-d3', '2')
    if faces('#in-i1-d3') != ['2']: out.append(f'D3 of 2: {faces("#in-i1-d3")}')
    pg.click('#view [data-act=rollD3]'); pg.wait_for_timeout(150)
    if faces('#in-i1-d3') != [pg.evaluate("S.battles[cur().id].injuries[0].d3")]: out.append('rolled D3 not shown as dice')
    ex = lambda: pg.evaluate("S.battles[cur().id].injuries[1].extra")
    pairs = lambda: pg.evaluate("[...document.querySelectorAll('#view .dice-list .dice-box[id^=in-i2-extra]')].map(b => [...b.querySelectorAll('svg')].map(d => d.dataset.face).join(''))")
    if pairs() != ['blankblank']: out.append(f'extra rolls start as {pairs()}')
    enter('#in-i2-extra-0', '44'); enter('#in-i2-extra-1', '52')
    if ex() != '44, 52' or pairs() != ['44', '52', 'blankblank']: out.append(f'two extra rolls: {ex()!r} {pairs()}')
    enter('#in-i2-extra-0', '61')
    if ex() != '61, 52': out.append(f'changing the first extra roll: {ex()!r}')
    enter('#in-i2-extra-2', '07')
    if ex() != '61, 52': out.append(f'an extra roll of 07 was accepted: {ex()!r}')
    enter('#in-i2-extra-1', '', 'remove')
    if ex() != '61' or pairs() != ['61', 'blankblank']: out.append(f'removing an extra roll: {ex()!r} {pairs()}')
    # post-battle actions: D6 / D66 roll types are dice, 2D6 stays a text box
    pg.evaluate("id => { const b = S.battles[id]; b.actions = [{ id: 'pa1', fighter: '', name: 'Test', rollType: 'D6', rollCustom: '', roll: '', result: '', steps: [] }]; render(); }", bid); pg.wait_for_timeout(150)
    if faces('#pa-pa1-roll') != ['blank']: out.append(f'D6 action roll: {faces("#pa-pa1-roll")}')
    enter('#pa-pa1-roll', '5')
    if pg.evaluate("S.battles[cur().id].actions[0].roll") != '5': out.append('D6 action roll not saved')
    pg.select_option('#pa-pa1-rollType', 'D66'); pg.wait_for_timeout(150)
    if faces('#pa-pa1-roll') != ['blank', 'blank']: out.append(f'D66 action roll with an old value of 5: {faces("#pa-pa1-roll")}')
    pg.select_option('#pa-pa1-rollType', 'custom'); pg.wait_for_timeout(150)
    if pg.evaluate("document.getElementById('pa-pa1-roll')?.tagName") != 'INPUT': out.append('a custom roll type is not a text box')
    if os.environ.get('SHOT'):
        pg.evaluate("id => { const b = S.battles[id]; b.injuries[0].d3 = '2'; render(); }", bid); pg.wait_for_timeout(100)
        pg.locator('#view .conflict').screenshot(path=os.environ['SHOT']); pg.locator('#view .inj').nth(1).screenshot(path=os.environ['SHOT'].replace('.png', '-inj.png'))
    # every battle in the campaign: no dice text box left
    left = pg.evaluate("""() => { const bad = [];
      for (const id of Object.keys(S.battles)) { S.sel = id; render();
        for (const i of document.querySelectorAll('#view input')) { const p = (i.placeholder || '') + ' ' + (i.getAttribute('aria-label') || ''); if (/\\b(D6|D3|D66)\\b|11–66/.test(p) && !/×|e\\.g\\. D6|Custom roll|Note/.test(p)) bad.push(id + ': ' + p.trim()); } }
      return [...new Set(bad)].slice(0, 6); }""")
    if left: out.append(f'dice text boxes left: {left}')
    out += pg.errors; close(pg)
    return out


def t_dice_2d6():
    """Post-battle actions and steps with a 2D6 roll type (2D6 and the Leadership, Cool, Willpower and Intelligence tests)
    show two blank dice, 3D6 three. Clicking opens a pop-up with a box per dice (Dice 1, Dice 2…) that only takes a single
    digit 1–6; the end result is the total (2–12, 3–18), shown after the dice and in the reports. A total logged before
    without the dice still shows."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { const b = S.battles[id]; b.actions = [{ id: 'pa1', fighter: '', name: 'Test', rollType: '2D6', rollCustom: '', roll: '', result: '', steps: [{ id: 's1', name: 'Step', rollType: '3D6', rollCustom: '', roll: '', result: '' }] }, { id: 'pa2', fighter: '', name: 'Old', rollType: 'Leadership test (2D6)', rollCustom: '', roll: '5', result: '', steps: [] }]; render(); }", bid)
    pg.wait_for_timeout(150)
    faces = lambda sel: pg.evaluate(f"[...document.querySelectorAll('{sel} svg.prio-die')].map(d => d.dataset.face)")
    total = lambda sel: pg.evaluate(f"(() => {{ const t = document.querySelector('{sel}')?.closest('.pa-roll')?.querySelector('.dice-total'); return t ? t.textContent : null; }})()")
    roll = lambda: pg.evaluate("id => [S.battles[id].actions[0].roll, S.battles[id].actions[0].steps[0].roll]", bid)
    if faces('#pa-pa1-roll') != ['blank', 'blank'] or total('#pa-pa1-roll') is not None: out.append(f'2D6 starts as {faces("#pa-pa1-roll")} {total("#pa-pa1-roll")}')
    if faces('#pas-pa1-s1-roll') != ['blank'] * 3: out.append(f'3D6 step starts as {faces("#pas-pa1-s1-roll")}')
    for t in ('Leadership test (2D6)', 'Cool test (2D6)', 'Willpower test (2D6)', 'Intelligence test (2D6)'):
        pg.select_option('#pa-pa2-rollType', t); pg.wait_for_timeout(120)
        if len(faces('#pa-pa2-roll')) != 2: out.append(f'{t}: {faces("#pa-pa2-roll")}')
    if total('#pa-pa2-roll') != '= 5': out.append(f'an old total of 5 shows as {total("#pa-pa2-roll")}')
    # the pop-up: two boxes
    pg.click('#pa-pa1-roll'); pg.wait_for_timeout(150)
    d = pg.evaluate("(() => { const d = document.getElementById('dice-dlg'); return d.open ? [...d.querySelectorAll('.dice-dlg-fields label')].map(l => [l.firstChild.textContent.trim(), l.querySelector('input').maxLength, l.querySelector('input').inputMode]) : null; })()")
    if d != [['Dice 1', 1, 'numeric'], ['Dice 2', 1, 'numeric']]: out.append(f'2D6 pop-up boxes: {d}')
    pg.keyboard.type('7a0'); pg.wait_for_timeout(50)
    if pg.input_value('#dice-dlg-1') != '': out.append(f'Dice 1 took {pg.input_value("#dice-dlg-1")!r}')
    pg.keyboard.type('3'); pg.wait_for_timeout(50)
    if pg.evaluate("document.activeElement.id") != 'dice-dlg-2': out.append('focus did not move on to Dice 2')
    pg.keyboard.press('Enter'); pg.wait_for_timeout(100)
    if not pg.evaluate("document.getElementById('dice-dlg').open") or 'Dice 2' not in pg.inner_text('#dice-dlg-hint'): out.append('saved without Dice 2')
    pg.keyboard.type('4'); pg.wait_for_timeout(50)
    if 'Total: 7' not in pg.inner_text('#dice-dlg-hint'): out.append(f'pop-up total: {pg.inner_text("#dice-dlg-hint")!r}')
    pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if roll()[0] != '3, 4' or faces('#pa-pa1-roll') != ['3', '4'] or total('#pa-pa1-roll') != '= 7': out.append(f'2D6 of 3 and 4: {roll()} {faces("#pa-pa1-roll")} {total("#pa-pa1-roll")}')
    # 3D6
    pg.click('#pas-pa1-s1-roll'); pg.wait_for_timeout(150)
    if pg.evaluate("document.querySelectorAll('#dice-dlg-fields input').length") != 3: out.append('3D6 pop-up has not three boxes')
    pg.keyboard.type('666'); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if roll()[1] != '6, 6, 6' or total('#pas-pa1-s1-roll') != '= 18': out.append(f'3D6 of 6s: {roll()} {total("#pas-pa1-s1-roll")}')
    pg.click('#pas-pa1-s1-roll'); pg.wait_for_timeout(150); pg.keyboard.type('11'); pg.wait_for_timeout(50)
    if [pg.input_value(f'#dice-dlg-{i}') for i in (1, 2, 3)] != ['1', '1', '6']: out.append(f'changing: {[pg.input_value(f"#dice-dlg-{i}") for i in (1, 2, 3)]}')
    pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if total('#pas-pa1-s1-roll') != '= 8': out.append(f'3D6 of 1, 1, 6: {total("#pas-pa1-s1-roll")}')
    # reports
    txt = pg.evaluate('id => reportText(S.battles[id])', bid)
    if '2D6: 7 (3 + 4)' not in txt or '3D6: 8 (1 + 1 + 6)' not in txt: out.append('text report lacks the totals')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    if '7 (3 + 4)' not in pg.inner_text('#print-paper'): out.append('print report lacks the total')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(100)
    # the dice and total fit in the Rolled column (nothing runs into the result box)
    fit = pg.evaluate("[...document.querySelectorAll('#view .pa-roll.dice')].map(c => { const r = c.querySelector('textarea, .pa-res') ; const res = c.parentElement.querySelector('.pa-res').getBoundingClientRect(); const last = [...c.children].at(-1).getBoundingClientRect(); return Math.round(res.left - last.right); })")
    if any(g < 0 for g in fit): out.append(f'dice or total run into the result box: gaps {fit}')
    if os.environ.get('SHOT'):
        pg.locator('#pa-pa1-roll').locator('xpath=ancestor::section[1]').screenshot(path=os.environ['SHOT'])
        pg.click('#pa-pa1-roll'); pg.wait_for_timeout(150); pg.locator('#dice-dlg').screenshot(path=os.environ['SHOT'].replace('.png', '-dlg.png')); pg.keyboard.press('Escape'); pg.wait_for_timeout(150)
    # remove, and Escape changes nothing
    pg.click('#pa-pa1-roll'); pg.wait_for_timeout(150); pg.keyboard.press('Escape'); pg.wait_for_timeout(150)
    if roll()[0] != '3, 4': out.append('Escape changed the roll')
    pg.click('#pa-pa1-roll'); pg.wait_for_timeout(150); pg.click('#dice-dlg-remove'); pg.wait_for_timeout(200)
    if roll()[0] != '' or faces('#pa-pa1-roll') != ['blank', 'blank']: out.append('Remove did not blank the dice')
    out += pg.errors; close(pg)
    return out


def t_prebattle_order():
    """Pre-battle sequence: Battle type, then Add a gang (and Gangs in this battle), then Territory at stake, then Location
    (a Special Battle: Battle type, Add a gang, Location). Once a player gang attacks, the Territory list shows only what it
    may attack by the attack rules and the battle's phase; with no attacker yet it shows every Territory and says to add one.
    A Territory already chosen outside the rules stays in the list, marked."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    order = lambda: pg.evaluate("""() => { const sec = document.getElementById('h-pre').closest('section'), at = el => el ? [...sec.querySelectorAll('*')].indexOf(el) : -1;
      const fld = t => [...sec.querySelectorAll('.field')].find(f => f.firstChild?.textContent?.trim().startsWith(t));
      return { kind: at(sec.querySelector('[data-act=setKind]')), add: at(fld('Add a gang')), gangs: at(fld('Gangs in this battle')), stake: at(sec.querySelector('#b-stake')), loc: at(sec.querySelector('[data-act=setLocation]')) }; }""")
    o = order()
    if not (0 <= o['kind'] < o['add'] < o['gangs'] < o['stake'] < o['loc']): out.append(f'campaign battle order: {o}')
    # the list follows the attacker's attack rules
    offered = lambda: pg.evaluate("[...document.querySelectorAll('#b-stake option')].map(o => o.value).filter(Boolean)")
    want = pg.evaluate("id => { const b = S.battles[id], ch = stakeChoices(b); return ch ? [...ch.ids] : null; }", bid)
    if want is None: out.append('no attack rules for the new battle')
    elif sorted(offered()) != sorted(want): out.append(f'Territory list: {len(offered())} offered, {len(want)} attackable')
    allNon = pg.evaluate("terrList().filter(t => !isSettlement(t)).length")
    if want is not None and len(want) >= allNon: out.append('test needs a gang that cannot attack everything')
    hint = pg.evaluate("document.querySelector('#view .stake-hint')?.textContent || ''")
    if 'can attack in' not in hint: out.append(f'hint: {hint!r}')
    # no attacker yet: every Territory, and a hint to add one
    pg.evaluate("id => { const b = S.battles[id]; b.attacker = []; render(); }", bid); pg.wait_for_timeout(150)
    if len(offered()) != allNon: out.append(f'with no attacker {len(offered())} offered, not all {allNon}')
    if 'Add the attacker' not in pg.evaluate("document.querySelector('#view .stake-hint')?.textContent || ''"): out.append('no hint to add the attacker')
    # a choice outside the rules stays, marked
    outside = pg.evaluate("id => { const b = S.battles[id]; b.attacker = ['kyn']; const ch = stakeChoices(b); return terrList().find(t => !isSettlement(t) && !ch.ids.has(t.id))?.id; }", bid)
    pg.evaluate("([id, t]) => { S.battles[id].stake = t; render(); }", [bid, outside]); pg.wait_for_timeout(150)
    lab = pg.evaluate("document.querySelector('#b-stake').selectedOptions[0]?.textContent || ''")
    if '(outside the attack rules)' not in lab: out.append(f'outside choice shows as {lab!r}')
    # a Special Battle: Battle type, Add a gang, Location
    pg.click("#view [data-act=setKind][data-id=special]"); pg.wait_for_timeout(200)
    o = order()
    if not (0 <= o['kind'] < o['add'] < o['loc']) or o['stake'] != -1: out.append(f'special battle order: {o}')
    if os.environ.get('SHOT'):
        pg.click("#view [data-act=setKind][data-id=conflict]"); pg.wait_for_timeout(200)
        pg.evaluate("id => { S.battles[id].stake = ''; render(); }", bid); pg.wait_for_timeout(150)
        pg.locator('#view section').first.screenshot(path=os.environ['SHOT'])
    out += pg.errors; close(pg)
    return out


def t_select_keys():
    """Dropdowns walked with the arrow keys keep their place: the Territory list steps through every option, up and down,
    without being redrawn under the keys; the choice is saved (and the page redrawn) once it settles: Enter, Tab, a pause,
    or a click elsewhere (which still lands). Choosing with the mouse applies at once."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { S.battles[id].attacker = []; render(); }", bid); pg.wait_for_timeout(150)   # every Territory listed
    opts = pg.evaluate("[...document.querySelectorAll('#b-stake option')].map(o => o.value)")
    if len(opts) < 6: out.append(f'test needs more Territories: {len(opts)}')
    val = lambda: pg.evaluate("document.getElementById('b-stake').value")
    saved = lambda: pg.evaluate("id => S.battles[id].stake || ''", bid)
    pg.evaluate("document.getElementById('b-stake').dataset.mark = 'same'"); pg.focus('#b-stake')
    seq, desc = [], []
    live = "(() => { const b = document.getElementById('b-stake-live'); return b ? b.innerText.replace(/\\s+/g, ' ').trim() : null; })()"
    for k in ['ArrowDown'] * 5:
        pg.keyboard.press(k); pg.wait_for_timeout(120); seq.append(val()); desc.append(pg.evaluate(live))
    if seq != opts[1:6]: out.append(f'ArrowDown walked {seq}, not {opts[1:6]}')
    names = pg.evaluate("ids => ids.map(id => S.territories[id].name)", seq)
    for n, d in zip(names, desc):
        if not d or n not in d: out.append(f'description did not follow the keys: under {n!r} it shows {d!r}')
    if pg.evaluate("document.getElementById('b-stake').dataset.mark") != 'same': out.append('the dropdown was redrawn while walking it')
    if saved(): out.append('saved before the choice settled')
    up = []
    for k in ['ArrowUp'] * 2:
        pg.keyboard.press(k); pg.wait_for_timeout(120); up.append(val())
    if up != [opts[4], opts[3]]: out.append(f'ArrowUp walked {up}, not {[opts[4], opts[3]]}')
    before = pg.evaluate(live)
    pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if saved() != opts[3]: out.append(f'Enter did not save the choice: {saved()!r}')
    if pg.evaluate(live) != before: out.append(f'the description shown while walking differs from the saved one: {before!r} / {pg.evaluate(live)!r}')
    if pg.evaluate("document.activeElement?.id") != 'b-stake': out.append('focus left the Territory list after Enter')
    # a pause saves; slow presses keep walking (nothing snaps back)
    slow = []
    for _ in range(2):
        pg.keyboard.press('ArrowDown'); pg.wait_for_timeout(1500); slow.append((val(), saved()))
    if slow != [(opts[4], opts[4]), (opts[5], opts[5])]: out.append(f'slow arrow presses: {slow}')
    # Tab saves
    pg.keyboard.press('ArrowUp'); pg.keyboard.press('Tab'); pg.wait_for_timeout(250)
    if saved() != opts[4]: out.append(f'Tab did not save the choice: {saved()!r}')
    # a click right after: the choice is saved and the click still lands
    pg.focus('#b-stake'); pg.keyboard.press('ArrowDown'); pg.wait_for_timeout(100)
    pg.click('#view [data-act=rollConf][data-field=deployD6]'); pg.wait_for_timeout(300)
    if saved() != opts[5] or not pg.evaluate("id => S.battles[id].deployD6", bid): out.append(f'click after an arrow change: stake {saved()!r}, deployment {pg.evaluate("id => S.battles[id].deployD6", bid)!r}')
    # the mouse applies at once
    pg.select_option('#b-stake', opts[2]); pg.wait_for_timeout(100)
    if saved() != opts[2]: out.append('choosing with the mouse did not apply at once')
    out += pg.errors; close(pg)
    return out


def t_rolltype_keys():
    """Post-battle actions: walking the Roll type list with the arrow keys shows the matching Rolled box at once (a die for
    D3/D6, two for D66/2D6/tests, three for 3D6, a text box otherwise, and the custom roll type box for Custom…), without
    redrawing the list; the roll type is saved once the choice settles, and the page then looks the same."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { const b = S.battles[id]; b.actions = [{ id: 'pa1', fighter: '', name: 'Test', rollType: '', rollCustom: '', roll: '', result: '', steps: [] }]; render(); }", bid)
    pg.wait_for_timeout(150)
    types = pg.evaluate("[...document.querySelectorAll('#pa-pa1-rollType option')].map(o => o.value)")
    want = {'': 'text', 'D3': 1, 'D6': 1, '2D6': 2, '3D6': 3, 'D66': 2, 'Leadership test (2D6)': 2, 'Cool test (2D6)': 2, 'Willpower test (2D6)': 2, 'Intelligence test (2D6)': 2, 'custom': 'text'}
    shown = lambda: pg.evaluate("(() => { const r = document.getElementById('pa-pa1-roll'); if (!r) return null; return r.tagName === 'INPUT' ? 'text' : r.querySelectorAll('svg.prio-die').length; })()")
    pg.evaluate("document.getElementById('pa-pa1-rollType').dataset.mark = 'same'"); pg.focus('#pa-pa1-rollType')
    for tval in types[1:]:
        pg.keyboard.press('ArrowDown'); pg.wait_for_timeout(120)
        v = pg.evaluate("document.getElementById('pa-pa1-rollType').value")
        if v != tval: out.append(f'arrow keys reached {v!r}, expected {tval!r}'); break
        if shown() != want.get(tval): out.append(f'{tval}: Rolled shows {shown()!r} at once, want {want.get(tval)!r}')
        if (tval == 'custom') != bool(pg.query_selector('#pa-pa1-rollCustom')): out.append(f'{tval}: custom roll type box shown={bool(pg.query_selector("#pa-pa1-rollCustom"))}')
    if pg.evaluate("document.getElementById('pa-pa1-rollType').dataset.mark") != 'same': out.append('the Roll type list was redrawn while walking it')
    if pg.evaluate("id => S.battles[id].actions[0].rollType", bid): out.append('roll type saved before the choice settled')
    pg.keyboard.press('ArrowUp'); pg.wait_for_timeout(120)   # back to Intelligence test (2D6)
    before = pg.evaluate("document.querySelector('#pa-pa1-roll').closest('.pa-row').innerHTML.replace(/die\\d+-/g, 'die-')")
    pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if pg.evaluate("id => S.battles[id].actions[0].rollType", bid) != 'Intelligence test (2D6)': out.append('Enter did not save the roll type')
    after = pg.evaluate("document.querySelector('#pa-pa1-roll').closest('.pa-row').innerHTML.replace(/die\\d+-/g, 'die-')")
    if shown() != 2 or before.count('prio-die') != after.count('prio-die'): out.append('the saved row looks different from the preview')
    out += pg.errors; close(pg)
    return out


def t_dice_random():
    """Dice use the browser's cryptographic random source (crypto.getRandomValues), not Math.random: every face of a D6 / D3
    comes up evenly, raw values past the last whole multiple are drawn again (no bias), Roll buttons work without
    Math.random, and a browser without crypto falls back to Math.random."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    r = pg.evaluate("""() => { const mr = Math.random; Math.random = () => { throw new Error('Math.random used'); };
      try { const c6 = [0,0,0,0,0,0], c3 = [0,0,0]; for (let i = 0; i < 60000; i++) { const v = d6(); if (!(v >= 1 && v <= 6)) return { bad: v }; c6[v - 1]++; }
        for (let i = 0; i < 30000; i++) { const v = d3(); if (!(v >= 1 && v <= 3)) return { bad3: v }; c3[v - 1]++; }
        return { c6, c3 }; } catch (e) { return { err: String(e) }; } finally { Math.random = mr; } }""")
    if 'err' in r or 'bad' in r or 'bad3' in r: out.append(f'dice: {r}')
    else:
        if any(abs(c - 10000) > 500 for c in r['c6']): out.append(f'D6 faces uneven over 60,000 rolls: {r["c6"]}')
        if any(abs(c - 10000) > 500 for c in r['c3']): out.append(f'D3 faces uneven over 30,000 rolls: {r["c3"]}')
    # rejection: a raw value past the last whole multiple of 6 is drawn again
    rej = pg.evaluate("""() => { const g = crypto.getRandomValues.bind(crypto), seq = [0xFFFFFFFF, 7]; let calls = 0;
      crypto.getRandomValues = a => { a[0] = seq[calls++]; return a; };
      try { return [d6(), calls]; } finally { crypto.getRandomValues = g; } }""")
    if rej != [2, 2]: out.append(f'out-of-range raw value not drawn again: d6 gave {rej[0]} after {rej[1]} draws (want 2 after 2)')
    # the Roll buttons work without Math.random
    # the Roll buttons don't use Math.random: pinned to one value, the rolls still vary
    pg.evaluate("() => { window.__mr = Math.random; Math.random = () => 0.5; return true; }")
    seen = set()
    for _ in range(20):
        pg.click('#view [data-act=rollConf][data-field=deployD6]'); pg.wait_for_timeout(60)
        seen.add(pg.evaluate("id => S.battles[id].deployD6", bid))
    pg.click('#view [data-act=rollTreach]'); pg.wait_for_timeout(100)
    pg.evaluate("() => { Math.random = window.__mr; return true; }")
    tr = pg.evaluate("id => S.battles[id].treachRoll", bid)
    if len(seen) < 3 or not all(x in list('123456') for x in seen): out.append(f'Roll button results with Math.random pinned: {sorted(seen)}')
    if not (len(tr) == 2 and all(ch in '123456' for ch in tr)): out.append(f'D66 Roll button: {tr!r}')
    # fallback without crypto
    fb = pg.evaluate("""() => { const d = Object.getOwnPropertyDescriptor(globalThis, 'crypto'); try { Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true });
      const vs = Array.from({ length: 200 }, () => d6()); return vs.every(x => x >= 1 && x <= 6) && new Set(vs).size === 6; } catch (e) { return String(e); } finally { if (d) Object.defineProperty(globalThis, 'crypto', d); } }""")
    if fb is not True: out.append(f'fallback without crypto: {fb}')
    out += [e for e in pg.errors if 'Math.random used' not in e]; close(pg)
    return out


def t_treach_groups():
    """Treacherous conditions: "or choose…" lists the conditions under bold headings by the first dice: 11–16 Ash, 21–26
    Wind, 31–36 Light, 41–46 Temperature, 51–56 Storm, 61–66 Miscellaneous Conditions. Choosing one still works."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { S.battles[id].location = 'wastes'; render(); }", bid); pg.wait_for_timeout(150)
    g = pg.evaluate("[...document.querySelectorAll('#b-treachPick optgroup')].map(x => [x.label, [...x.querySelectorAll('option')].map(o => o.value)])")
    want = ['Ash Conditions', 'Wind Conditions', 'Light Conditions', 'Temperature Conditions', 'Storm Conditions', 'Miscellaneous Conditions']
    if [x[0] for x in g] != want: out.append(f'groups: {[x[0] for x in g]}')
    for k, (lbl, vals) in enumerate(g):
        if vals != [f'{k + 1}{d}' for d in range(1, 7)]: out.append(f'{lbl}: {vals}')
    first = pg.evaluate("document.querySelector('#b-treachPick > option')?.textContent")
    if first != 'or choose…': out.append(f'first option: {first!r}')
    if pg.evaluate("getComputedStyle(document.querySelector('#b-treachPick optgroup')).fontWeight") not in ('700', 'bold'): out.append('headings not bold')
    # arrow keys: the condition's card and the dice follow at once, without redrawing the list; saved once it settles
    pg.evaluate("document.getElementById('b-treachPick').dataset.mark = 'same'"); pg.focus('#b-treachPick')
    shown = "(() => { const t = document.querySelector('#view .treach'); return [document.getElementById('b-treachPick').value, t.querySelector('.treach-row .tag')?.textContent || '', [...document.querySelectorAll('#b-troll svg')].map(d => d.dataset.face).join('')]; })()"
    for _ in range(4):
        pg.keyboard.press('ArrowDown'); pg.wait_for_timeout(120)
        v, card, dice = pg.evaluate(shown)
        if not card.startswith(v) or dice != v: out.append(f'under {v}: card {card!r}, dice {dice!r}')
    if pg.evaluate("document.getElementById('b-treachPick').dataset.mark") != 'same': out.append('the list was redrawn while walking it')
    if pg.evaluate("id => S.battles[id].treachRoll || ''", bid): out.append('saved before the choice settled')
    v = pg.evaluate("document.getElementById('b-treachPick').value")
    pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    if pg.evaluate("id => S.battles[id].treachRoll", bid) != v: out.append(f'Enter did not save {v}')
    if pg.evaluate(shown)[1:] != [pg.evaluate(shown)[1], v]: out.append('the saved condition looks different')
    pg.select_option('#b-treachPick', '34'); pg.wait_for_timeout(200)
    if pg.evaluate("id => S.battles[id].treachRoll", bid) != '34': out.append('choosing 34 did not set the roll')
    if pg.evaluate("document.getElementById('b-treachPick').value") != '34': out.append('the list does not show the chosen condition')
    out += pg.errors; close(pg)
    return out


def t_preview_all():
    """Every dropdown walked with the arrow keys shows its choice at once (a trial run on a copy of the data, the page
    redrawn around the dropdown), saves nothing, shows no messages, keeps focus, and once the choice settles the page is
    the same as the preview. Checked on the Deployment list, the XP log's Action (Result/Target follow) and Action Taker
    (incl. a Gang Tactic), and a Lasting injury's Fighter."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    v = pg.evaluate("S.gangs.fangs.fighters[0].id")
    pg.evaluate("([id, v]) => { const b = S.battles[id]; b.injuries = [{ id: 'i1', victim: v, roll: '', result: '', cause: null, d3: '', extra: '', outcome: '', note: '' }]; render(); }", [bid, v])
    pg.wait_for_timeout(1300)
    data = lambda: pg.evaluate("id => JSON.stringify(S.battles[id]) + JSON.stringify(S.composer)", bid)
    store = lambda: pg.evaluate("id => JSON.stringify(window.__store['battles/' + id])", bid)
    def walk(sel, keys, check, region):
        pg.wait_for_timeout(1500)   # earlier saves finish first
        d0, s0 = data(), store()
        pg.evaluate(f"document.querySelector('{sel}').dataset.mark = 'same'"); pg.focus(sel)
        for k in keys:
            pg.keyboard.press(k); pg.wait_for_timeout(150)
            msg = check()
            if msg: out.append(f'{sel}: {msg}')
            if pg.evaluate("document.activeElement?.id") != sel[1:]: out.append(f'{sel}: focus moved to {pg.evaluate("document.activeElement?.id")!r}')
            if pg.evaluate("!document.getElementById('toast').hidden && document.getElementById('toast').textContent"): out.append(f'{sel}: a message showed while walking: {pg.inner_text("#toast")!r}')
            if pg.evaluate("document.getElementById('name-dlg').open || document.getElementById('dice-dlg').open"): out.append(f'{sel}: a pop-up opened while walking')
        if pg.evaluate(f"document.querySelector('{sel}').dataset.mark") != 'same': out.append(f'{sel}: redrawn while walking')
        if data() != d0 or store() != s0:
            d1 = data(); k = next((i for i in range(min(len(d0), len(d1))) if d0[i] != d1[i]), 0)
            out.append(f'{sel}: data changed before the choice settled (store changed: {store() != s0}) near {d0[max(0,k-80):k+80]!r} -> {d1[max(0,k-80):k+80]!r}')
        before = pg.evaluate(f"(() => {{ const r = document.querySelector('{sel}').closest('{region}'); return r.innerText.replace(/\\s+/g, ' ').trim(); }})()")
        pg.keyboard.press('Enter'); pg.wait_for_timeout(300)
        after = pg.evaluate(f"(() => {{ const r = document.querySelector('{sel}')?.closest('{region}'); return r ? r.innerText.replace(/\\s+/g, ' ').trim() : null; }})()")
        if before != after: out.append(f'{sel}: the preview differs from the saved page:\n   {before[:160]!r}\n   {after[:160] if after else after!r}')
        if data() == d0: out.append(f'{sel}: Enter saved nothing')
    # Deployment "or choose…": the card follows
    walk('#b-deployPick', ['ArrowDown'] * 3, lambda: None if pg.evaluate("(() => { const s = document.getElementById('b-deployPick'), row = s.closest('.cs-row'); return !!s.value && row.innerText.includes(s.selectedOptions[0].textContent.replace(/^\\d+\\s*/, '').trim()); })()") else 'card does not follow', '.cs-row')
    # XP log: Action → Result list follows
    a = pg.evaluate("S.gangs.kyn.fighters[0].id"); pg.select_option('#c-by', a); pg.wait_for_timeout(150)
    chk = lambda: None if pg.evaluate("(() => { const a = document.getElementById('c-action').value, want = resultsFor(cur(), null, a), got = [...document.querySelectorAll('#c-result option')].map(o => o.value).filter(Boolean); return a && JSON.stringify(want) === JSON.stringify(got); })()") else 'Result list does not follow the Action'
    walk('#c-action', ['ArrowDown'] * 4, chk, '.row.composer')
    # Action Taker, onto the Gang Tactic options too
    walk('#c-by', ['Home', 'ArrowDown'], lambda: None if pg.evaluate("document.getElementById('c-by').value.startsWith('tactic:') ? !!document.getElementById('c-tactic') : true") else 'Gang Tactic list did not appear', '.row.composer')
    # Lasting injuries: Fighter
    walk('#in-i1-victim', ['ArrowDown'] * 2, lambda: None if pg.evaluate("(() => { const s = document.getElementById('in-i1-victim'), f = FIDX[s.value]; const dot = s.closest('label').querySelector('.gdot'); return !f || dot.style.background === S.gangs[f.gang].color || getComputedStyle(dot).backgroundColor; })()") else 'colour square does not follow', '.inj')
    out += pg.errors; close(pg)
    return out


def t_treach_66():
    """Treacherous conditions, 66 (Multiple Conditions!): a row with one blank D6 for how many more conditions (enter it or
    Roll); then that many rows, Condition 1, 2…, each with its own blank D66 and Roll, showing its condition. A 66 among them
    says "Reroll this result" (and isn't counted). Changing the D6 changes the rows; the reports show it all."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { S.battles[id].location = 'wastes'; S.battles[id].treachRoll = '66'; render(); }", bid); pg.wait_for_timeout(150)
    faces = lambda sel: pg.evaluate(f"[...document.querySelectorAll('{sel} svg.prio-die')].map(d => d.dataset.face).join('')")
    rows = lambda: pg.evaluate("[...document.querySelectorAll('#view .treach-extra .tx-row')].map(r => [r.querySelector('.tx-label').textContent, [...r.querySelectorAll('svg.prio-die')].map(d => d.dataset.face).join(''), r.querySelector('.tx-reroll')?.textContent || ''])")
    if faces('#b-treachN') != 'blank': out.append(f'D6 row starts as {faces("#b-treachN")!r}')
    if rows(): out.append(f'condition rows before the D6: {rows()}')
    def enter(sel, v):
        pg.click(sel); pg.wait_for_timeout(150); pg.fill('#name-dlg-input', v); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    enter('#b-treachN', '3')
    if [r[:2] for r in rows()] != [['Condition 1', 'blankblank'], ['Condition 2', 'blankblank'], ['Condition 3', 'blankblank']]: out.append(f'after a D6 of 3: {rows()}')
    enter('#b-treachX-0', '23'); enter('#b-treachX-2', '66')
    r = rows()
    if r[0][1] != '23' or r[1][1] != 'blankblank' or r[2][1] != '66' or r[2][2] != 'Reroll this result' or r[0][2]: out.append(f'rolls by position: {r}')
    if pg.evaluate("id => S.battles[id].treachExtra", bid) != '23, , 66': out.append(f'stored {pg.evaluate("id => S.battles[id].treachExtra", bid)!r}')
    cards = pg.evaluate("[...document.querySelectorAll('#view .treach-extra .treach-row .tag')].map(t => t.textContent)")
    if len(cards) != 1 or not cards[0].startswith('23'): out.append(f'condition cards: {cards}')
    names = pg.evaluate("id => treachConditions(S.battles[id]).map(r => r[0])", bid)
    if names != [66, 23]: out.append(f'conditions in force: {names}')
    pg.click("#view [data-act=rollTreachItem][data-idx='1']"); pg.wait_for_timeout(200)
    v = pg.evaluate("id => treachSlots(S.battles[id])[1]", bid)
    if not (v and len(v) == 2) or rows()[1][1] != v: out.append(f'Roll on condition 2: {v!r} / {rows()[1]}')
    lefts = pg.evaluate("['#b-troll', '#b-treachN', '#b-treachX-0', '#b-treachX-1', '#b-treachX-2'].map(s => Math.round(document.querySelector(s).getBoundingClientRect().left))")
    if max(lefts) - min(lefts) > 1: out.append(f'dice not lined up: {lefts}')
    if os.environ.get('SHOT'): pg.locator('#view .treach').screenshot(path=os.environ['SHOT'])
    # fewer: the extra rows go
    enter('#b-treachN', '1')
    if len(rows()) != 1 or pg.evaluate("id => S.battles[id].treachExtra", bid) != '23': out.append(f'after a D6 of 1: {rows()} {pg.evaluate("id => S.battles[id].treachExtra", bid)!r}')
    pg.click('#view [data-act=rollTreachN]'); pg.wait_for_timeout(200)
    n = pg.evaluate("id => +S.battles[id].treachExtraN", bid)
    if not (1 <= n <= 6) or len(rows()) != n or faces('#b-treachN') != str(n): out.append(f'Roll for the D6: {n} → {len(rows())} rows')
    txt = pg.evaluate("id => reportText(S.battles[id])", bid)
    if f'D6: {n}' not in txt: out.append('text report lacks the D6')
    # a main roll other than 66 clears the extras
    pg.click('#b-troll'); pg.wait_for_timeout(150); pg.fill('#name-dlg-input', '34'); pg.keyboard.press('Enter'); pg.wait_for_timeout(200)
    if pg.evaluate("id => [S.battles[id].treachExtra, S.battles[id].treachExtraN]", bid) != ['', ''] or pg.query_selector('#b-treachN'): out.append('extras kept after the main roll changed from 66')
    # an older battle: the list's length stands in for the D6
    pg.evaluate("id => { const b = S.battles[id]; b.treachRoll = '66'; b.treachExtraN = undefined; b.treachExtra = '44, 52'; render(); }", bid); pg.wait_for_timeout(150)
    if [r[1] for r in rows()] != ['44', '52']: out.append(f'older battle: {rows()}')
    out += pg.errors; close(pg)
    return out


def t_rules_field():
    """Special Battle: "Rules and Objectives", a free-text box right above Crew selection, keeps pasted rules (line breaks
    included), saves, and shows in the print and text reports. A Campaign Battle has no such box."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    if pg.query_selector('#b-rules'): out.append('a Campaign Battle shows Rules and Objectives')
    pg.click("#view [data-act=setKind][data-id=special]"); pg.wait_for_timeout(200)
    if not pg.query_selector('#b-rules'): out.append('no Rules and Objectives box'); close(pg); return out
    lab = pg.evaluate("document.getElementById('b-rules').closest('label').firstChild.textContent.trim()")
    if lab != 'Rules and Objectives': out.append(f'label: {lab!r}')
    order = pg.evaluate("""() => { const sec = document.getElementById('h-pre').closest('section'), all = [...sec.querySelectorAll('*')], r = all.indexOf(document.getElementById('b-rules'));
      const crew = [...sec.querySelectorAll('*')].find(e => /^Crew selection/i.test((e.firstChild?.textContent || '').trim()) || e.classList?.contains('crews')); return [r, crew ? all.indexOf(crew) : -1]; }""")
    if not (0 <= order[0] < order[1]): out.append(f'not above Crew selection: {order}')
    text = "Objective: hold the Bone Shrine.\nSpecial rule: Pitch Black.\n- Reinforcements arrive turn 3"
    pg.fill('#b-rules', text); pg.wait_for_timeout(1500)
    if pg.evaluate("id => S.battles[id].rules", bid) != text: out.append('rules not kept as pasted')
    if pg.evaluate("id => window.__store['battles/' + id].rules", bid) != text: out.append('rules not saved')
    if pg.evaluate("document.activeElement?.id") != 'b-rules': out.append('focus left the box while typing')
    if 'Pitch Black' not in pg.evaluate("id => reportText(S.battles[id])", bid): out.append('text report lacks the rules')
    pg.click('#view [data-act=openPrint]'); pg.wait_for_timeout(300)
    if 'Reinforcements arrive turn 3' not in pg.inner_text('#print-paper'): out.append('print report lacks the rules')
    pg.keyboard.press('Escape')
    out += pg.errors; close(pg)
    return out


def t_hazards():
    """Environment & Hazards: its own tab (add hazards, role Hazard, Battles / OOA dealt / Note, no status), not on the NPCs tab.
    In a battle: "Add a gang" lists player gangs only, "Add an NPC gang" the NPC gangs, and "Environmental Hazards?" has a Hazards
    chip that shows "There are dangerous environmental hazards present in this match" with the hazards. The action-taker list
    then has a bold "Environmental Hazards" group; targets don't list hazards; a hazard's action is Hazard and its results are
    Seriously Injured, Out of Action or Wrecked only. The same in a Special Battle."""
    out = []
    pg = page('claude')
    tabs = pg.eval_on_selector_all('[data-tab]', 'els => els.map(e => [e.dataset.tab, e.textContent.trim()])')
    if ['env', 'Environment & Hazards'] not in tabs: out.append(f'no Environment & Hazards tab: {tabs}'); close(pg); return out
    pg.click('[data-tab="npcs"]'); pg.wait_for_timeout(200)
    if 'Hazards' in ''.join(pg.eval_on_selector_all('[data-act="gangView"]', 'els => els.map(e => e.textContent)')): out.append('hazards still on the NPCs tab')
    pg.click('[data-tab="env"]'); pg.wait_for_timeout(200)
    heads = pg.eval_on_selector_all('.hz-table th', 'els => els.map(e => e.textContent.trim())')
    if heads[:5] != ['Hazard', 'Role', 'Battles', 'OOA dealt', 'Note']: out.append(f'hazard columns: {heads}')
    if pg.query_selector('.hz-table select'): out.append('hazards have a role/status dropdown')
    pg.fill('#hz-new', 'Acid Rain'); pg.click('[data-act="addHazard"]'); pg.wait_for_timeout(300)
    hid = pg.evaluate("() => S.gangs.env.fighters.find(f => f.name === 'Acid Rain')?.id")
    if not hid: out.append('hazard not added'); close(pg); return out
    if pg.evaluate("id => FIDX[id]?.role", hid) != 'hazard': out.append('new hazard role is not hazard')
    if 'Acid Rain' not in pg.eval_on_selector_all('.hz-table input', 'els => els.map(e => e.value)'): out.append('new hazard not listed')
    for kind in ('conflict', 'special'):
        bid = new_battle(pg)
        if kind == 'special': pg.click("#view [data-act=setKind][data-id=special]"); pg.wait_for_timeout(200)
        pg.evaluate("id => { S.battles[id].gangs = ['kyn']; S.battles[id].defender = []; touch(S.battles[id]); render(); }", bid); pg.wait_for_timeout(200)
        fld = lambda t: pg.evaluate("""t => { const f = [...document.querySelectorAll('#view .field')].find(e => (e.firstChild?.textContent || '').trim() === t);
          return f ? [...f.querySelectorAll('[data-act]')].map(b => [b.dataset.act, b.dataset.id || '', b.textContent.trim()]) : null; }""", t)
        add, npc, hz = fld('Add a gang'), fld('Add an NPC gang'), fld('Environmental Hazards?')
        if add is None or npc is None or hz is None: out.append(f'{kind}: sections missing {[add is None, npc is None, hz is None]}'); continue
        isnpc = lambda g: pg.evaluate("g => !!S.gangs[g]?.npc", g)
        if any(isnpc(x[1]) for x in add): out.append(f'{kind}: Add a gang lists NPC gangs')
        if 'env' in [x[1] for x in add + npc]: out.append(f'{kind}: hazards offered as a gang')
        want_npc = pg.evaluate("() => gangList().filter(g => g.npc && g.id !== 'env').map(g => g.id)")
        if sorted(x[1] for x in npc if x[0] == 'pickGang') != sorted(want_npc): out.append(f'{kind}: Add an NPC gang lists {npc}')
        if [x[0] for x in hz] != ['toggleHazards'] or 'Hazards' not in hz[0][2]: out.append(f'{kind}: hazards chip {hz}')
        # NPC gang picker opens under its own section
        if want_npc:
            pg.click(f'#add-npc [data-act=pickGang][data-id="{want_npc[0]}"]'); pg.wait_for_timeout(150)
            if not pg.query_selector('#add-npc .gang-picker'): out.append(f'{kind}: NPC picker not under Add an NPC gang')
            if pg.query_selector('.gang-picker [data-side=env]'): out.append(f'{kind}: Environment still a gang role')
            pg.click('.gang-picker [data-act=pickGang][data-id=""]'); pg.wait_for_timeout(150)
        look = lambda sel: pg.evaluate("s => { const c = getComputedStyle(document.querySelector(s)); return [c.borderStyle, c.color, c.backgroundColor, c.borderColor]; }", sel)
        gang_chip = '#view .chip.add[data-act=pickGang]'
        if pg.query_selector(gang_chip) and look('[data-act=toggleHazards]') != look(gang_chip): out.append(f'{kind}: hazards chip off {look("[data-act=toggleHazards]")} vs gang chips {look(gang_chip)}')
        pg.click('[data-act=toggleHazards]'); pg.wait_for_timeout(300)
        if pg.evaluate("() => document.querySelector('[data-act=toggleHazards]').getAttribute('aria-pressed')") != 'true': out.append(f'{kind}: chip not pressed')
        if look('[data-act=toggleHazards]')[0] == 'dashed': out.append(f'{kind}: hazards chip still dashed when on')
        box = pg.evaluate("() => document.querySelector('.hz-box')?.innerText || ''")
        if 'There are dangerous environmental hazards present in this match' not in box or 'Acid Rain' not in box: out.append(f'{kind}: hazard box {box!r}')
        if pg.evaluate("() => [...document.querySelectorAll('.gang-boxes .gb-gang')].some(e => e.dataset.id === 'env')"): out.append(f'{kind}: hazards shown as a gang box')
        if pg.query_selector('.prio-pick [data-id="env"]'): out.append(f'{kind}: hazards can win priority')
        groups = pg.eval_on_selector_all('#c-by optgroup', 'els => els.map(e => e.label)')
        if not groups or groups[-1] != 'Environmental Hazards': out.append(f'{kind}: action-taker groups {groups}')
        if pg.evaluate("() => getComputedStyle(document.querySelector('#c-by optgroup[label=\"Environmental Hazards\"]')).fontWeight") not in ('700', 'bold'): out.append(f'{kind}: group title not bold')
        hz_opts = pg.eval_on_selector_all('#c-by optgroup[label="Environmental Hazards"] option', 'els => els.map(e => e.value)')
        want_hz = pg.evaluate("() => hazardList().map(f => f.id)")
        if sorted(hz_opts) != sorted(want_hz): out.append(f'{kind}: hazards listed {hz_opts} vs {want_hz}')
        pg.select_option('#c-by', hid); pg.wait_for_timeout(1500)
        acts = pg.eval_on_selector_all('#c-action option', 'els => els.map(e => e.value).filter(Boolean)')
        if acts != ['Hazard']: out.append(f'{kind}: hazard actions {acts}')
        res = pg.eval_on_selector_all('#c-result option', 'els => els.map(e => e.value).filter(Boolean)')
        if res != ['Seriously Injured', 'Out of Action', 'Wrecked']: out.append(f'{kind}: hazard results {res}')
        tg = pg.eval_on_selector_all('#c-target option', 'els => els.map(e => e.value).filter(Boolean)')
        if any(pg.evaluate("id => isHazard(id)", t) for t in tg): out.append(f'{kind}: targets list hazards')
        want_tg = pg.evaluate("id => participants(S.battles[id]).filter(x => !isHazard(x))", bid)
        if not tg or not set(tg) <= set(want_tg) | set(pg.evaluate("id => [...takingPart(S.battles[id])]", bid)): out.append(f'{kind}: targets {tg[:4]}')
        # log it, and the hazard can't then be switched off
        pg.select_option('#c-target', tg[0]); pg.wait_for_timeout(1500); pg.select_option('#c-result', 'Out of Action'); pg.wait_for_timeout(1500)
        pg.click('[data-act=addEvent]'); pg.wait_for_timeout(400)
        ev = pg.evaluate("id => S.battles[id].events.at(-1)", bid)
        if not ev or ev['by'] != hid or ev['action'] != 'Hazard' or ev['result'] != 'Out of Action': out.append(f'{kind}: logged {ev}')
        res = pg.eval_on_selector_all(f'#ev-{ev["id"]}-result option', 'els => els.map(e => e.value).filter(Boolean)') if ev else []
        if res != ['Seriously Injured', 'Out of Action', 'Wrecked']: out.append(f'{kind}: logged row results {res}')
        pg.click('[data-act=toggleHazards]'); pg.wait_for_timeout(300)
        if 'env' not in pg.evaluate("id => S.battles[id].gangs", bid): out.append(f'{kind}: hazards switched off with a hazard event logged')
        pg.evaluate("id => { const b = S.battles[id]; b.events = []; touch(b); render(); }", bid); pg.wait_for_timeout(200)
        pg.click('[data-act=toggleHazards]'); pg.wait_for_timeout(300)
        if 'env' in pg.evaluate("id => S.battles[id].gangs", bid) or pg.query_selector('.hz-box'): out.append(f'{kind}: hazards not switched off')
        if pg.query_selector('#c-by optgroup[label="Environmental Hazards"]'): out.append(f'{kind}: hazards still action takers when off')
    pg.click('[data-tab="env"]'); pg.wait_for_timeout(200)
    out += pg.errors; close(pg)
    return out


def t_action_results():
    """From 24 Oct each action offers only its own results (the campaign's mapping; Assists can also fail, for no XP). Battles
    before 24 Oct keep their older lists exactly. A logged event whose result isn't on its action's list keeps it."""
    out = []
    G3 = ['Seriously Injured', 'Out of Action', 'Wrecked']
    want = {'Attempts Recovery': ['Recovered', 'Failed to Recover', 'Out of Action'], 'Fights': G3 + ['Wounded'], 'Charges': G3 + ['Wounded'],
            'Coup de Grâce': ['Out of Action'], 'Shoots': G3 + ['Suppressed', 'Wounded'], 'Overwatches': G3 + ['Suppressed', 'Wounded'],
            'Assists': ['Recovered', 'Failed'], 'Controls Objective': ['Objective Controlled'],
            'Interacts With': ['Succeeded', 'Failed', 'Opened', 'Closed', 'Activated', 'Deactivated'], 'Medicates': ['Wound Recovered', 'Failed to Heal'],
            'Falls On': G3, 'Crushes': G3, 'Runs Over': G3, 'Rams': G3,
            'Other': G3 + ['Recovered', 'Objective Controlled', 'Succeeded', 'Failed', 'Opened', 'Closed', 'Activated', 'Deactivated']}
    pg = page('claude')
    bid = new_battle(pg)
    pg.evaluate("id => { S.battles[id].date = '2026-12-01'; touch(S.battles[id]); render(); }", bid); pg.wait_for_timeout(200)
    # the add row, action by action
    for lab, res in want.items():
        if lab == 'Attempts Recovery': continue
        val = pg.evaluate("l => [...document.querySelectorAll('#c-action option')].find(o => o.textContent === l)?.value", lab)
        if not val: out.append(f'no {lab} in the add row'); continue
        pg.select_option('#c-action', val); pg.wait_for_timeout(1400)
        got = pg.eval_on_selector_all('#c-result option', 'els => els.map(e => e.value).filter(Boolean)')
        if got != res: out.append(f'{lab}: {got}')
    # Rallies, Webs, Attempt Recovery and Hazard via the app's own lists (they only show for older battles / SI fighters / hazards)
    b = "S.battles['%s']" % bid
    for a, res in [('Rally', G3 + ['Recovered', 'Objective Controlled']), ('Webbed', G3 + ['Recovered', 'Objective Controlled']), ('Attempt Recovery', want['Attempts Recovery']), ('Hazard', G3)]:
        got = pg.evaluate(f"a => resultsFor({b}, null, a)", a)
        if got != res: out.append(f'{a}: {got}')
    # a Charge can be Wounded: it asks for the wounds
    val = pg.evaluate("() => [...document.querySelectorAll('#c-action option')].find(o => o.textContent === 'Charges').value")
    pg.select_option('#c-action', val); pg.wait_for_timeout(1400); pg.select_option('#c-result', 'Wounded'); pg.wait_for_timeout(500)
    if not pg.query_selector('#name-dlg[open], dialog[open]'): out.append('Charges → Wounded asks no wounds')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(200)
    # a failed Assist gives no XP; a logged event keeps a result that's no longer listed
    fs = pg.evaluate(f"() => participants({b}).filter(id => FIDX[id].gang === 'kyn' && canEarnXp(id))")
    x = pg.evaluate(f"f => eventXp({{ action: 'Assist', by: f, target: f, result: 'Failed' }}, {b})", fs[0])
    if x['xp'] != 0: out.append(f'failed Assist gives {x}')
    pg.evaluate(f"f => {{ const bb = {b}; bb.events = [{{ id: 'e-old', action: 'Shoot', by: f[0], target: '', result: 'Recovered', xp: null, bonus: null, note: '' }}]; touch(bb); render(); }}", fs)
    pg.wait_for_timeout(300)
    if pg.evaluate("() => document.getElementById('ev-e-old-result')?.value") != 'Recovered': out.append('logged result outside the list not kept')
    # older battles: exactly as before
    OLD = ['Seriously Injured', 'Out of Action', 'Webbed', 'Wrecked', 'Recovered', 'Rallied', 'Objective Controlled', 'Flesh Wound', 'Pinned', 'No effect']
    old = {'Fight': OLD + ['Wounded'], 'Shoot': OLD + ['Suppressed', 'Wounded'], 'Charge': OLD, 'Coup de Grâce': OLD, 'Assist': OLD, 'Control Objective': OLD,
           'Rally': OLD, 'Webbed': OLD, 'Other': OLD, 'Run Over': OLD, 'Ram': OLD, 'Overwatch': OLD, 'Fall': G3, 'Crushed': G3, 'Hazard': G3,
           'Interact': want['Interacts With'], 'Medicate': want['Medicates'], 'Attempt Recovery': ['Recovered', 'Failed to Recover', 'Out of Action']}
    for a, res in old.items():
        got = pg.evaluate("a => resultsFor({ date: '2026-10-01' }, null, a)", a)
        if got != res: out.append(f'older battle {a}: {got}')
    out += pg.errors; close(pg)
    return out


def t_select_all_part():
    """Who is taking part: each gang has "Select all gangers", which chooses everyone who can take part (not those who are out,
    e.g. In Recovery). One can then be deselected as usual. Once all are in it reads "Deselect all", which clears the gang
    except those the XP log puts in."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, tag=False)
    b = "S.battles['%s']" % bid
    ua = pg.evaluate(f"() => {{ const f = S.gangs.kyn.fighters.find(f => !isGone(f) && !isBeast(f) && !partyOf(f.id).slice(1).length); {b}.avail = true; f.status = 'active'; return f.id; }}")
    pg.evaluate(f"id => {{ const bb = {b}; bb.outByHand = {{ ...(bb.outByHand || {{}}), [id]: 'recovery' }}; touch(bb); render(); }}", ua); pg.wait_for_timeout(200)
    btn = '#view .taking-part [data-act=partAll][data-gang=kyn]'
    if not pg.query_selector(btn): out.append('no Select all button'); close(pg); return out
    if pg.inner_text(btn).strip() != 'Select all gangers': out.append(f'label {pg.inner_text(btn)!r}')
    pg.click(btn); pg.wait_for_timeout(300)
    want = pg.evaluate(f"() => partSelectable({b}, 'kyn')")
    got = pg.evaluate(f"() => ({b}.participants || []).filter(id => FIDX[id].gang === 'kyn')")
    if sorted(got) != sorted(want) or not want: out.append(f'selected {got} vs {want}')
    if not pg.evaluate(f"id => !!unavailIn({b}, id)", ua): out.append('test setup: fighter not out')
    if ua in got: out.append('an unavailable fighter was selected')
    if any(pg.evaluate(f"() => ({b}.participants || []).filter(id => FIDX[id].gang === 'fangs')")): out.append('the other gang was selected too')
    if pg.inner_text(btn).strip() != 'Deselect all': out.append(f'after: {pg.inner_text(btn)!r}')
    if pg.evaluate(f"id => window.__store['battles/' + {b}.id]?.participants?.length", None) != len(want): pass
    # deselect one as usual
    one = want[0]
    pg.click(f'#view .taking-part [data-act=togglePart][data-id="{one}"]'); pg.wait_for_timeout(300)
    if one in pg.evaluate(f"() => {b}.participants"): out.append('could not deselect one after Select all')
    if pg.inner_text(btn).strip() != 'Select all gangers': out.append('button not back to Select all with one out')
    pg.click(btn); pg.wait_for_timeout(300)
    # deselect all keeps anyone the XP log puts in
    keep = want[1]
    pg.evaluate(f"f => {{ const bb = {b}; bb.events = [{{ id: 'e1', action: 'Shoot', by: f, target: '', result: 'Suppressed', xp: null, bonus: null, note: '' }}]; touch(bb); render(); }}", keep); pg.wait_for_timeout(300)
    pg.click(btn); pg.wait_for_timeout(300)
    left = pg.evaluate(f"() => participants({b}).filter(id => FIDX[id].gang === 'kyn')")
    if set(left) - set(pg.evaluate(f"f => partyOf(f)", keep)): out.append(f'Deselect all left {left}')
    if keep not in left: out.append('Deselect all removed a fighter in the XP log')
    out += pg.errors; close(pg)
    return out


def t_nerve_test():
    """The Test group starts with "Takes a Nerve Test": the target is "Themselves", the result Passed, Failed or Suppressed, and none gives XP
    (in older battles too). An older nerve test's Stays cool reads as Passed; Suppressed stays Suppressed."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    b = "S.battles['%s']" % bid
    grp = pg.evaluate("() => [...document.querySelectorAll('#c-action optgroup')].map(g => [g.label, [...g.children].map(o => o.textContent)]).find(g => g[0] === 'Test')")
    if not grp or grp[1][0] != 'Takes a Nerve Test': out.append(f'Test group: {grp}'); close(pg); return out
    by = pg.evaluate(f"() => participants({b}).find(id => FIDX[id].gang === 'kyn' && canEarnXp(id))")
    pg.select_option('#c-by', by); pg.wait_for_timeout(1400)
    pg.select_option('#c-action', 'Nerve Test'); pg.wait_for_timeout(1400)
    if pg.query_selector('#c-target'): out.append('a target list for a nerve test')
    if pg.evaluate("() => document.querySelector('.composer .c-tg')?.innerText.trim()") != 'Themselves': out.append('target not Themselves')
    res = pg.eval_on_selector_all('#c-result option', 'els => els.map(e => e.value).filter(Boolean)')
    if res != ['Passed', 'Failed', 'Suppressed']: out.append(f'results {res}')
    for r in res:
        pg.select_option('#c-result', r); pg.wait_for_timeout(1400)
        pv = pg.evaluate("() => document.querySelector('.composer .c-xp .tag')?.textContent")
        if pv != '0 XP': out.append(f'{r} preview {pv}')
    pg.click('[data-act=addEvent]'); pg.wait_for_timeout(400)
    e = pg.evaluate(f"() => {b}.events.at(-1)")
    if not e or e['action'] != 'Nerve Test' or e['target'] != '' or e['by'] != by or e['result'] != 'Suppressed': out.append(f'logged {e}')
    else:
        if pg.evaluate(f"() => document.querySelector('[data-ev=\"{e['id']}\"] .c-tg')?.innerText.trim()") != 'Themselves': out.append('logged row target not Themselves')
        x = pg.evaluate(f"() => eventXp({b}.events.at(-1), {b})")
        if x['xp'] != 0 or 'nerve' not in x.get('why', ''): out.append(f'xp {x}')
        rr = pg.eval_on_selector_all(f"#ev-{e['id']}-result option", 'els => els.map(e => e.value).filter(Boolean)')
        if rr != ['Passed', 'Failed', 'Suppressed']: out.append(f'logged row results {rr}')
    # switching a logged Shoots row to a nerve test clears its target
    t = pg.evaluate(f"() => participants({b}).find(id => FIDX[id].gang === 'fangs')")
    pg.evaluate(f"([f, t]) => {{ const bb = {b}; bb.events.push({{ id: 'e-s', action: 'Shoot', by: f, target: t, result: 'Seriously Injured', xp: null, bonus: null, note: '' }}); touch(bb); render(); }}", [by, t]); pg.wait_for_timeout(300)
    pg.select_option('#ev-e-s-action', 'Nerve Test'); pg.wait_for_timeout(1500)
    e2 = pg.evaluate(f"() => {b}.events.find(e => e.id === 'e-s')")
    if e2['target'] or e2['result'] not in ('Passed', 'Failed', 'Suppressed'): out.append(f'switched row {e2}')
    old = pg.evaluate("() => [actionsFor({ date: '2026-10-01' }, null, false).includes('Nerve Test'), resultsFor({ date: '2026-10-01' }, null, 'Nerve Test')]")
    if old != [True, ['Passed', 'Failed', 'Suppressed']]: out.append(f'older battle {old}')
    # an older nerve test's result is brought over as it loads
    conv = pg.evaluate("() => { const r = { events: [{ action: 'Nerve Test', result: 'Stays cool' }, { action: 'Nerve Test', result: 'Suppressed' }, { action: 'Shoot', result: 'Suppressed' }] }; const ch = tidyRec(r); return [ch, r.events.map(e => e.result)]; }")
    if conv != [True, ['Passed', 'Suppressed', 'Suppressed']]: out.append(f'older nerve results {conv}')
    out += pg.errors; close(pg)
    return out


def t_prio_multi():
    """Priority with 3+ gangs: everyone rolls, ties roll off among themselves for the places they share (a high roll-off never
    beats an earlier higher roll). In the log only the order shows, each gang with its final roll; "Dice rolls" opens the full
    breakdown in a pop-up (the Dice Log: each stage's gangs in a column, each with a blank die to fill in or a Roll button; who
    rolled shows at the top, the help at the bottom).
    Changing an early roll drops roll-offs that no longer apply. "Set order" has no dice. Two-gang battles get the same options."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    b = "S.battles['%s']" % bid
    G4 = ['kyn', 'gsc', 'fangs', 'delaque']
    pg.evaluate(f"g => {{ const bb = {b}; bb.gangs = g; bb.roles = Object.fromEntries(g.map((x, i) => [x, i ? 'defender' : 'attacker'])); bb.prio = {{}}; touch(bb); render(); }}", G4); pg.wait_for_timeout(300)
    box = '#view .prio-multi[data-round="1"]'
    dlg = '#prio-dlg'
    if not pg.query_selector(box): out.append('no multi-gang priority'); close(pg); return out
    acts = pg.eval_on_selector_all(box + ' button', 'els => els.map(e => e.dataset.act + ":" + (e.dataset.mode || ""))')
    if acts != ['prioAuto:', 'prioMode:rolls', 'prioMode:order']: out.append(f'start buttons {acts}')
    if pg.inner_text(box + ' [data-act=prioAuto]').strip() != 'Roll for me': out.append('Roll for me label')
    def die(stage, g, v):
        pg.click(f'{dlg} .prio-roll[data-stage="{stage}"][data-id="{g}"]'); pg.wait_for_timeout(120)
        pg.fill('#name-dlg-input', str(v)); pg.keyboard.press('Enter'); pg.wait_for_timeout(250)
    labels = lambda: pg.eval_on_selector_all(dlg + ' .prio-sec-h', 'els => els.map(e => e.textContent)')
    src = lambda: pg.evaluate("() => document.querySelector('#prio-dlg .prio-src')?.textContent || ''")
    is_open = lambda: pg.evaluate("() => document.getElementById('prio-dlg').open")
    pg.click(f'{box} [data-act=prioMode][data-mode=rolls]'); pg.wait_for_timeout(250)
    if not is_open(): out.append('Enter rolls did not open the pop-up'); close(pg); return out
    if pg.query_selector(box + ' .prio-roll, ' + box + ' .prio-sec-h'): out.append('roll stages shown in the log')
    if labels() != ['Everyone rolls']: out.append(f'first stage {labels()}')
    rows = pg.eval_on_selector_all(dlg + ' .prio-line', 'els => els.map(e => [e.querySelector(".cs-label").innerText.trim(), e.querySelector("svg").dataset.face, !!e.querySelector("[data-act=prioRollOne]")])')
    if rows != [['Kyn', 'blank', True], ['Star Father', 'blank', True], ['Fangs', 'blank', True], ['Sand Fish', 'blank', True]]: out.append(f'gang rows {rows}')
    tops = pg.eval_on_selector_all(dlg + ' .prio-line', 'els => els.map(e => Math.round(e.getBoundingClientRect().left))')
    if len(set(tops)) != 1: out.append('gangs not in one column')
    help_after = pg.evaluate("() => { const h = document.querySelector('#prio-dlg .prio-help'), l = [...document.querySelectorAll('#prio-dlg .prio-line')].at(-1); return !!h && h.getBoundingClientRect().top > l.getBoundingClientRect().bottom; }")
    if not help_after: out.append('help text not at the bottom')
    for g, v in zip(G4, [2, 2, 1, 1]): die(0, g, v)
    if labels() != ['Everyone rolls', 'Roll-off for 1st–2nd']: out.append(f'after first rolls {labels()}')
    die(1, 'kyn', 5); die(1, 'gsc', 3)
    if labels() != ['Everyone rolls', 'Roll-off for 1st–2nd', 'Roll-off for 3rd–4th', 'So far']: out.append(f'after roll-off {labels()}')
    die(2, 'fangs', 6); die(2, 'delaque', 5)
    p = pg.evaluate(f"() => {b}.prio[1]")
    if p.get('order') != G4 or p.get('gang') != 'kyn' or p.get('roll') != 2: out.append(f'saved {p}')
    if src() != 'Filled in by player': out.append(f'source {src()!r}')
    trail = pg.eval_on_selector_all(dlg + ' .prio-place', 'els => els.map(e => [...e.querySelectorAll("svg")].map(s => s.dataset.face).join(","))')
    if trail != ['2,5', '2,3', '1,6', '1,5']: out.append(f'breakdown order {trail}')
    pg.click(f'{dlg} [data-act=prioDlgClose]'); pg.wait_for_timeout(250)
    if is_open(): out.append('pop-up did not close')
    places = pg.eval_on_selector_all(box + ' .prio-place', 'els => els.map(e => e.innerText.split("(")[0].replace(/\\s+/g, " ").trim() + "|" + [...e.querySelectorAll("svg")].map(s => s.dataset.face).join(","))')
    if places != ['1st Kyn|5', '2nd Star Father|3', '3rd Fangs|6', '4th Sand Fish|5']: out.append(f'order shown {places}')
    if not pg.query_selector(box + ' [data-act=prioDice]') or pg.inner_text(box + ' [data-act=prioDice]').strip() != 'Dice Log 📜': out.append('no Dice Log button')
    rep = pg.evaluate(f"() => reportText({b})")
    gn = pg.evaluate("g => g.map(x => gName(x))", G4)
    want = f'1st {gn[0]} (2, then 5), 2nd {gn[1]} (2, then 3), 3rd {gn[2]} (1, then 6), 4th {gn[3]} (1, then 5)'
    if want not in rep or 'Priority: ' not in rep: out.append(f'report lacks the order: {[l for l in rep.splitlines() if "riority" in l]}')
    # change an early roll in the breakdown: the 3rd–4th roll-off no longer applies
    pg.click(f'{box} [data-act=prioDice]'); pg.wait_for_timeout(250)
    die(0, 'fangs', 3)
    p = pg.evaluate(f"() => {b}.prio[1]")
    if p.get('order') != ['fangs', 'kyn', 'gsc', 'delaque'] or len(p.get('rolls', [])) != 2: out.append(f'after change {p}')
    pg.click(f'{dlg} [data-act=prioClear]'); pg.wait_for_timeout(250)
    if pg.evaluate(f"() => !!{b}.prio[1]") or is_open(): out.append('Clear left priority or the pop-up open')
    # the app rolls everything: compact in the log, full breakdown under Dice rolls, consistent
    for k in range(5):
        pg.click(f'{box} [data-act=prioAuto]'); pg.wait_for_timeout(200)
        p = pg.evaluate(f"() => {b}.prio[1]")
        def resolve(group, stages, i, order):
            st = stages[i[0]]; i[0] += 1
            for v in sorted({st[g] for g in group}, reverse=True):
                t = [g for g in group if st[g] == v]
                if len(t) == 1: order.append(t[0])
                else: resolve(t, stages, i, order)
        order, i = [], [0]
        resolve(G4, p['rolls'], i, order)
        if order != p['order'] or i[0] != len(p['rolls']) or sorted(order) != sorted(G4): out.append(f'app roll inconsistent {p}')
        if k == 0:
            if is_open(): out.append('Roll for me opened the pop-up')
            finals = pg.eval_on_selector_all(box + ' .prio-place', 'els => els.map(e => e.querySelectorAll("svg").length)')
            if finals != [1, 1, 1, 1]: out.append(f'log shows more than the final roll: {finals}')
            pg.click(f'{box} [data-act=prioDice]'); pg.wait_for_timeout(250)
            if len(pg.query_selector_all(dlg + ' .prio-sec')) != len(p['rolls']) + 1: out.append('app rolls not broken down in the pop-up')
            if src() != 'Rolled by the app': out.append(f'app source {src()!r}')
            pg.click(f'{dlg} [data-act=prioDlgClose]'); pg.wait_for_timeout(200)
        pg.evaluate(f"() => {{ delete {b}.prio[1]; touch({b}); render(); }}"); pg.wait_for_timeout(150)
    # a gang's die rolled by the app, from the pop-up (the rest filled in)
    pg.click(f'{box} [data-act=prioMode][data-mode=rolls]'); pg.wait_for_timeout(250)
    for g, v in zip(G4[:3], [4, 4, 4]): die(0, g, v)
    pg.click(f'{dlg} [data-act=prioRollOne][data-stage="0"][data-id="delaque"]'); pg.wait_for_timeout(250)
    st = pg.evaluate(f"() => {b}.prio[1].rolls[0]")
    if sorted(st or {}) != sorted(G4) or not 1 <= st['delaque'] <= 6: out.append(f'one die by the app {st}')
    if src() != 'Partly filled in by player, partly rolled by the app': out.append(f'mixed source {src()!r}')
    if not is_open(): out.append('pop-up closed after rolling a die')
    pg.click(f'{dlg} [data-act=prioClear]'); pg.wait_for_timeout(200)
    # set the order by hand: no dice, no Dice rolls button
    pg.click(f'{box} [data-act=prioMode][data-mode=order]'); pg.wait_for_timeout(200)
    for g in ['delaque', 'kyn', 'gsc']:
        pg.click(f'{box} [data-act=prioPick][data-id="{g}"]'); pg.wait_for_timeout(150)
    p = pg.evaluate(f"() => {b}.prio[1]")
    if p.get('order') != ['delaque', 'kyn', 'gsc', 'fangs'] or p.get('gang') != 'delaque': out.append(f'hand order {p}')
    if pg.eval_on_selector_all(box + ' .prio-place b', 'els => els.map(e => e.textContent)') != ['1st', '2nd', '3rd', '4th']: out.append('hand order not shown')
    if pg.query_selector(box + ' [data-act=prioDice]') or pg.query_selector(box + ' svg.prio-die'): out.append('hand order shows dice')
    pg.click(f'{box} [data-act=prioOpen]'); pg.wait_for_timeout(150)
    pg.click(f'{box} [data-act=prioPick][data-id="kyn"]'); pg.wait_for_timeout(150)
    if pg.evaluate(f"() => {b}.prio[1].handOrder") != ['delaque']: out.append('taking a gang back out did not drop those after it')
    # two gangs: the same options
    pg.evaluate(f"() => {{ const bb = {b}; bb.gangs = ['kyn', 'gsc']; delete bb.prio[1]; touch(bb); render(); }}"); pg.wait_for_timeout(200)
    if not pg.query_selector('#view .prio-multi [data-act=prioAuto]') or pg.query_selector('#view .prio-chip[data-act=setPriority]'): out.append('two gangs lack the new options')
    out += pg.errors; close(pg)
    return out

def t_dice_throw():
    """Roll buttons throw the dice: after the roll is saved, each die that changed is tossed as a 3D die on a layer above
    the page (the real die hidden meanwhile), lands on the rolled face and is gone after about a second, leaving the real die.
    Only the dice of the field rolled are thrown, all of them on every roll (also a die that comes up the same again);
    typed-in rolls aren't; reduced motion throws nothing."""
    out = []
    pg = page('claude'); pg.set_viewport_size({'width': 1280, 'height': 900})
    bid = new_battle(pg)
    pg.evaluate("() => { window.__thrown = []; const o = throwDie; throwDie = (sv, d) => { window.__thrown.push([diceKey(sv), sv.dataset.face]); return o(sv, d); }; }")
    want = {'rollConf': ['b-deployD6'], 'rollSideJob': ['sj-'], 'rollTreach': ['b-troll', 'b-troll'], 'prioAuto': ['prio-1-', 'prio-1-']}
    for a, keys in want.items():
        sel = f'#view [data-act="{a}"]'
        if not pg.query_selector(sel): out.append(f'no {a} button'); continue
        pg.evaluate("() => window.__thrown = []")
        pg.locator(sel).first.scroll_into_view_if_needed(); pg.click(sel); pg.wait_for_timeout(250)
        th = pg.evaluate("() => window.__thrown")
        if len(th) != len(keys) or not all(k in t[0] for k, t in zip(keys, th)): out.append(f'{a} threw {th}')
        fly = pg.evaluate("""() => { const f = document.querySelector('.die-fly'); if (!f) return null; const st = getComputedStyle(f);
          return { pos: st.position, hidden: [...document.querySelectorAll('svg.prio-die')].filter(s => s.style.visibility === 'hidden').length, inBody: f.parentElement === document.body }; }""")
        if not fly or fly['pos'] != 'fixed' or fly['hidden'] != len(keys) or not fly['inBody']: out.append(f'{a} flying die {fly}')
        pg.wait_for_timeout(1300)
        left = pg.evaluate("() => [document.querySelectorAll('.die-fly').length, [...document.querySelectorAll('svg.prio-die')].filter(s => s.style.visibility === 'hidden').length]")
        if left != [0, 0]: out.append(f'{a} left behind {left}')
    # rolling again throws every die of the field, even one that comes up the same
    for k in range(6):
        pg.evaluate("() => window.__thrown = []")
        pg.locator('#view [data-act="rollTreach"]').scroll_into_view_if_needed(); pg.click('#view [data-act="rollTreach"]'); pg.wait_for_timeout(200)
        if len(pg.evaluate("() => window.__thrown")) != 2: out.append(f're-roll {k} threw {pg.evaluate("() => window.__thrown")}'); break
        pg.evaluate("() => window.__thrown = []")
        pg.locator('#view [data-act="rollConf"]').first.scroll_into_view_if_needed(); pg.click('#view [data-act="rollConf"]'); pg.wait_for_timeout(200)
        if len(pg.evaluate("() => window.__thrown")) != 1: out.append(f'deploy re-roll {k} threw {pg.evaluate("() => window.__thrown")}'); break
    pg.wait_for_timeout(1300)
    # in the Dice Log pop-up the die is thrown inside the dialog (above the page's top layer)
    pg.evaluate(f"() => {{ const b = S.battles['{bid}']; delete b.prio; touch(b); render(); }}"); pg.wait_for_timeout(200)
    pg.click('#view .prio-multi[data-round="1"] [data-act=prioMode][data-mode=rolls]'); pg.wait_for_timeout(250)
    pg.evaluate("() => window.__thrown = []")
    pg.click('#prio-dlg [data-act=prioRollOne][data-id="kyn"]'); pg.wait_for_timeout(250)
    th = pg.evaluate("() => window.__thrown")
    if len(th) != 1 or 'prioDie' not in th[0][0] or not pg.evaluate("() => document.querySelector('#prio-dlg .die-fly') !== null"): out.append(f'Dice Log throw {th}')
    pg.wait_for_timeout(1300)
    # typing a roll in throws nothing
    pg.evaluate("() => window.__thrown = []")
    pg.click('#prio-dlg .prio-roll[data-id="fangs"]'); pg.wait_for_timeout(120); pg.fill('#name-dlg-input', '4'); pg.keyboard.press('Enter'); pg.wait_for_timeout(300)
    if pg.evaluate("() => window.__thrown.length"): out.append('a typed roll was thrown')
    pg.keyboard.press('Escape'); pg.wait_for_timeout(200)
    out += pg.errors; close(pg)
    # reduced motion: no throw
    pg = page('claude'); pg.emulate_media(reduced_motion='reduce')
    bid = new_battle(pg)
    pg.click('#view [data-act="rollConf"]'); pg.wait_for_timeout(250)
    if pg.query_selector('.die-fly'): out.append('thrown with reduced motion')
    out += pg.errors; close(pg)
    return out


def t_skills():
    """Skills tab, right of Equipment: every skill from NecroRAW "Skills" (N26), the two D6 tables of the six Skill Sets,
    each set's skills numbered with who may use them and their rules (Sprint/Heal Ally/Distribute Ammo as actions, the
    Headbutt weapon profile), then the Inherent skills. Search narrows it. The list matches data/skills.json, and the app
    can look a skill up by name or id for gangers and actions later."""
    import json, re
    out = []
    data = json.load(open(os.path.join(ROOT, 'data', 'skills.json'), encoding='utf-8'))
    pg = page('claude')
    tabs = pg.eval_on_selector_all('#tabs [data-tab]', 'els => els.map(e => e.dataset.tab)')
    if 'skills' not in tabs or tabs.index('skills') != tabs.index('equipment') + 1: out.append(f'tab order {tabs}')
    if pg.text_content('#tab-skills').strip() != 'Skills': out.append('tab label')
    pg.click('#tab-skills'); pg.wait_for_timeout(300)
    if pg.evaluate("() => JSON.stringify(SKILLS)") != json.dumps(data, ensure_ascii=False, separators=(',', ':')): out.append('page and data/skills.json differ')
    secs = pg.eval_on_selector_all('#view .sk section[data-eqsec] h2', 'els => els.map(e => e.textContent)')
    if secs != ['Agility', 'Brawn', 'Combat', 'Cunning', 'Savant', 'Shooting', 'Inherent']: out.append(f'sections {secs}')
    cards = pg.eval_on_selector_all('#view .sk-item', 'els => els.map(e => [e.querySelector("strong").textContent, e.querySelector(".tag").textContent])')
    want = [(s['name'], s['who']) for st in data['sets'] for s in st['skills']]
    if [tuple(c) for c in cards] != want or len(cards) != 39: out.append(f'{len(cards)} skill cards')
    d6 = pg.eval_on_selector_all('#view .sk-d6', 'ts => ts.map(t => [...t.querySelectorAll("tr")].map(r => [...r.children].map(c => c.textContent.trim())))')
    if d6[0][0] != ['D6', 'Agility', 'Brawn', 'Combat'] or d6[0][1] != ['1', 'Catfall', 'Bull Charge', 'Berserker'] or d6[1][6] != ['6', 'Overwatch', 'Munitioneer', 'Sharpshooter']: out.append(f'D6 tables {d6[0][:2]} {d6[1][-1:]}')
    sprint = pg.inner_text('#sk-sprint')
    if 'Sprint (Double):' not in sprint or 'two times their Initiative' not in sprint: out.append('Sprint action')
    hb = pg.eval_on_selector_all('#sk-headbutt .sk-weap td', 'els => els.map(e => e.textContent)')
    if hb != ['Headbutt', 'E', '-', 'S+1', '-', '1', 'Additional Attack (1), Melee']: out.append(f'Headbutt profile {hb}')
    if 'Heal Ally (Single):' not in pg.inner_text('#sk-medicate'): out.append('Heal Ally action')
    box = pg.evaluate("() => { const c = getComputedStyle(document.querySelector('#sk-sprint .sk-act')); return ['Top','Right','Bottom','Left'].map(k => c['border' + k + 'Style'] + ' ' + c['border' + k + 'Width']); }")
    if any(b.startswith('none') or b.endswith(' 0px') for b in box): out.append(f'action not boxed all round: {box}')
    cells = pg.evaluate("() => [...document.querySelectorAll('#sk-headbutt .sk-weap th, #sk-headbutt .sk-weap td')].map(e => { const c = getComputedStyle(e); return ['Top','Right','Bottom','Left'].every(k => c['border' + k + 'Style'] !== 'none' && c['border' + k + 'Width'] !== '0px'); })")
    if not cells or not all(cells): out.append('weapon profile cells lack full borders')
    shades = pg.evaluate("""() => { const bg = e => getComputedStyle(e).backgroundColor, card = document.getElementById('sk-sprint'), hb = document.getElementById('sk-headbutt');
      return { card: bg(card), act: bg(card.querySelector('.sk-act')), sunk: getComputedStyle(document.documentElement).getPropertyValue('--sunk').trim(),
               th: bg(hb.querySelector('.sk-weap thead th')), td: bg(hb.querySelector('.sk-weap tbody td')), hbcard: bg(hb) }; }""")
    lum = lambda c: sum(int(x) for x in re.findall(r'\d+', c)[:3])
    if not lum(shades['act']) < lum(shades['card']): out.append(f'action box not darker than its card: {shades}')
    if not lum(shades['th']) < lum(shades['hbcard']): out.append(f'weapon titles not darker: {shades}')
    if shades['td'] not in ('rgba(0, 0, 0, 0)', 'transparent', shades['hbcard']): out.append(f'weapon profile row changed shade: {shades}')
    # search
    pg.fill('#sk-q', 'suppressed agility'); pg.wait_for_timeout(200)
    vis = pg.eval_on_selector_all('#view .sk-item:not([hidden]) strong', 'els => els.map(e => e.textContent)')
    if vis != ['Catfall', 'Spring Up']: out.append(f'search found {vis}')
    pg.fill('#sk-q', 'zzzz'); pg.wait_for_timeout(200)
    if pg.evaluate("() => document.querySelector('.sk .eq-empty').hidden"): out.append('no "nothing matches" note')
    pg.fill('#sk-q', ''); pg.wait_for_timeout(200)
    # D6 table links jump to the skill
    pg.click('.sk-d6 a[data-id="sk-munitioneer"]'); pg.wait_for_timeout(700)
    if not pg.evaluate("() => { const r = document.getElementById('sk-munitioneer').getBoundingClientRect(); return r.top >= -2 && r.top < innerHeight; }"): out.append('table link did not jump')
    # Walker / Vehicle filter (right of the intro): others go blank in place, also in the D6 tables
    if pg.eval_on_selector_all('#view .sk-intro .sk-filter [data-act=skTag]', 'els => els.map(e => e.textContent)') != ['Walker', 'Vehicle'] or pg.text_content('#sk-filter-h') != 'Filter': out.append('filter tags')
    fpos = lambda: pg.evaluate("() => { const r = document.querySelector('.sk-filter').getBoundingClientRect(), m = document.querySelector('.sk-intro-main').getBoundingClientRect(); return r.left > m.right - 1; }")
    if not fpos(): out.append('filter not to the right')
    def shown():
        return pg.evaluate("() => [...document.querySelectorAll('.sk-item')].filter(e => getComputedStyle(e).visibility !== 'hidden' && !e.closest('[hidden]')).map(e => e.id.slice(3))")
    def table():
        return pg.evaluate("() => [...document.querySelectorAll('.sk-d6 td a')].filter(a => getComputedStyle(a).visibility !== 'hidden').map(a => a.textContent)")
    for tags in (['walker'], ['vehicle'], ['walker', 'vehicle']):
        for t in tags: pg.click(f'#view [data-act=skTag][data-id={t}]'); pg.wait_for_timeout(150)
        want = [s['id'] for st in data['sets'] for s in st['skills'] if any(t in s['models'] for t in tags)]
        if shown() != want: out.append(f'{tags}: shown {shown()}')
        wt = [s['name'] for st in data['sets'] if not st.get('inherent') for s in st['skills'] if any(t in s['models'] for t in tags)]
        if sorted(table()) != sorted(wt): out.append(f'{tags}: table {table()}')
        if not all(pg.evaluate(f"t => document.querySelector('[data-act=skTag][data-id=' + t + ']').getAttribute('aria-pressed') === 'true'", t) for t in tags): out.append('tag not pressed')
        for t in tags: pg.click(f'#view [data-act=skTag][data-id={t}]'); pg.wait_for_timeout(150)
    # within a set, cards keep their places (Walker: Agility keeps Catfall in slot 1 and Mighty Leap in slot 4)
    pg.click('#view [data-act=skTag][data-id=walker]'); pg.wait_for_timeout(150)
    ag = pg.evaluate("() => { const r = id => document.getElementById(id).getBoundingClientRect(); return [r('sk-catfall').left, r('sk-mighty-leap').left, r('sk-clamber').left] }")
    pg.click('#view [data-act=skTag][data-id=walker]'); pg.wait_for_timeout(150)
    ag2 = pg.evaluate("() => { const r = id => document.getElementById(id).getBoundingClientRect(); return [r('sk-catfall').left, r('sk-mighty-leap').left, r('sk-clamber').left] }")
    if ag != ag2: out.append(f'cards moved when filtered: {ag} vs {ag2}')
    pg.click('#view [data-act=skTag][data-id=walker]'); pg.wait_for_timeout(150)
    if not pg.evaluate("() => !document.querySelector('#sks-brawn .sk-none').hidden && document.querySelector('#sks-brawn .eq-gear').hidden"): out.append('Brawn (no Walker skills) not noted')
    pg.click('#view [data-act=skTag][data-id=walker]'); pg.wait_for_timeout(150)
    if len(shown()) != 39 or len(table()) != 36: out.append('clearing the filter did not bring everything back')
    # lookup for later use
    look = pg.evaluate("() => [skill('Catfall')?.set, skill('two-weapon fighter')?.id, skill('Hit & Run')?.setName, skill('nope')]")
    if look != ['agility', 'two-weapon-fighter', 'Inherent', None]: out.append(f'lookup {look}')
    out += pg.errors; close(pg)
    return out


def t_weapon_traits():
    """Equipment Lists & Trading Post → "Weapon Traits" (right of All items): every trait from NecroRAW "Weapon Traits"
    (N26) as a database (data/weapon_traits.json, in the page). Every trait on every weapon is found in it, and in the weapon
    profiles each trait can be hovered (or focused) to show its rules, with the value of X."""
    import json
    out = []
    r = subprocess.run([sys.executable, os.path.join(ROOT, 'tools', 'weapon_traits.py'), 'check'], capture_output=True, text=True)
    if r.returncode: out.append(r.stdout.strip())
    data = json.load(open(os.path.join(ROOT, 'data', 'weapon_traits.json'), encoding='utf-8'))
    if len(data['traits']) != 46: out.append(f'{len(data["traits"])} traits')
    pg = page('claude'); pg.set_viewport_size({'width': 1280, 'height': 900})
    pg.click('#tab-equipment'); pg.wait_for_timeout(300)
    chips = pg.eval_on_selector_all('#view .eq-views .chip', 'els => els.map(e => e.textContent.trim())')
    if chips[-2:] != ['All items', 'Weapon Traits']: out.append(f'views {chips}')
    missing = pg.evaluate("""() => { const miss = new Set();
      for (const it of Object.values(EQUIPMENT.items)) for (const p of [it.profile, ...(it.modes || []).map(m => m.profile), ...(it.parts || []).map(x => x.profile)].filter(Boolean))
        for (const t of p.traits || []) if (!traitOf(t)) miss.add(t);
      return [...miss]; }""")
    if missing: out.append(f'traits not in the database: {missing}')
    # every trait in the Trading Post profiles is hoverable
    plain = pg.evaluate("() => [...document.querySelectorAll('#view .eq-weap tbody tr td:nth-child(7)')].filter(td => td.textContent.trim() !== '–' && !td.querySelector('.eq-trait')).length")
    if plain: out.append(f'{plain} trait cells without hover')
    for txt, want in [('Rapid Fire (2)', ['Some weapons fire a huge quantity of shots', 'cannot be used again this battle', 'the Firepower dice is never rolled when using them in this manner.', 'Here X = 2']), ('Knockback (6+)', ['moved 1" directly away', 'Here X = 6']), ('Melee', ['used to make attacks whilst Engaged'])]:
        el = pg.query_selector(f'#view .eq-trait[data-trait="{txt}"]') if '"' not in txt else None
        if not el: out.append(f'no hoverable {txt}'); continue
        el.scroll_into_view_if_needed(); el.hover(); pg.wait_for_timeout(150)
        tip = pg.evaluate("() => { const t = document.getElementById('eq-tip'); return t && !t.hidden ? t.innerText : ''; }")
        if not tip.startswith(txt) or not all(w in tip for w in want): out.append(f'{txt} card: {tip[:120]!r}')
        pg.mouse.move(2, 2); pg.wait_for_timeout(100)
    if not pg.evaluate("() => document.getElementById('eq-tip').hidden"): out.append('trait card stays open')
    el = pg.query_selector('#view .eq-trait[data-trait="Unwieldy"]'); el.focus(); pg.wait_for_timeout(150)
    if 'Initiative is set to 1' not in pg.evaluate("() => document.getElementById('eq-tip').innerText"): out.append('trait card on keyboard focus')
    # the Weapon Traits view
    pg.click('#view [data-act=eqView][data-id=traits]'); pg.wait_for_timeout(300)
    cards = pg.eval_on_selector_all('#view .sk-item strong', 'els => els.map(e => e.textContent)')
    want = [t['name'] + (f" ({t['param']})" if t.get('param') else '') for t in data['traits']]
    if cards != want: out.append(f'trait cards {cards[:5]}')
    rk = pg.inner_text('#tr-reckless')
    if 'Before making a shooting attack' not in rk or pg.evaluate("() => document.querySelectorAll('#tr-reckless li').length") != 2: out.append('Reckless list')
    if 'On ' not in pg.inner_text('#tr-melee') or 'On no weapon' not in pg.inner_text('#tr-lance'): out.append('weapon counts')
    pg.fill('#eq-q', 'firepower re-rolled'); pg.wait_for_timeout(200)
    vis = pg.eval_on_selector_all('#view .sk-item:not([hidden]) strong', 'els => els.map(e => e.textContent)')
    if vis != ['Twin-linked']: out.append(f'search {vis}')
    pg.fill('#eq-q', ''); pg.wait_for_timeout(100)
    # the Headbutt skill's traits too
    pg.click('#tab-skills'); pg.wait_for_timeout(300)
    if pg.eval_on_selector_all('#sk-headbutt .eq-trait', 'els => els.map(e => e.dataset.trait)') != ['Additional Attack (1)', 'Melee']: out.append('Headbutt traits not hoverable')
    out += pg.errors; close(pg)
    return out



def t_rewards_part():
    """Post-battle rewards: the fighter list offers only the fighters of that gang who took part in this battle (a fighter
    already chosen in an older battle stays listed), and a "Whole gang" XP reward gives its XP to each of that gang's fighters
    who took part, not to the whole roster nor to the other gang."""
    out = []
    pg = page('claude')
    bid = new_battle(pg, tag=False)
    b = "S.battles['%s']" % bid
    ids = pg.evaluate("() => ({ kyn: S.gangs.kyn.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).map(f => f.id), fangs: S.gangs.fangs.fighters.filter(f => !isGone(f) && canEarnXp(f.id)).map(f => f.id) })")
    part = ids['kyn'][:2] + ids['fangs'][:1]
    pg.evaluate(f"p => {{ const bb = {b}; bb.participants = p; bb.winner = 'kyn'; touch(bb); render(); }}", part); pg.wait_for_timeout(200)
    pg.click('#view [data-act=addReward][data-kind=xp]'); pg.wait_for_timeout(200)
    rid = pg.evaluate(f"() => {b}.rewards[0].id")
    opts = pg.eval_on_selector_all(f'#rw-{rid}-fighter option', 'els => els.map(o => o.value)')
    if opts != [''] + ids['kyn'][:2]: out.append(f'fighter options {opts} (want whole gang + {ids["kyn"][:2]})')
    if pg.eval_on_selector(f'#rw-{rid}-fighter option', 'o => o.textContent') != 'Whole gang': out.append('first option is not Whole gang')
    pg.fill(f'#rw-{rid}-amount', '2'); pg.press(f'#rw-{rid}-amount', 'Tab'); pg.wait_for_timeout(300)
    xp = pg.evaluate(f"() => Object.fromEntries(Object.values(battleXp({b})).map(r => [r.id, r.reward]))")
    for fid in ids['kyn'][:2]:
        if xp.get(fid) != 2: out.append(f'whole-gang XP: {fid} got {xp.get(fid)} (want 2)')
    for fid in ids['kyn'][2:] + ids['fangs']:
        if xp.get(fid): out.append(f'whole-gang XP reached {fid}, who did not take part or is in the other gang')
    # an older reward on someone who wasn't marked as taking part keeps its fighter
    other = ids['kyn'][3]
    pg.evaluate(f"f => {{ const bb = {b}; bb.rewards[0].fighter = f; touch(bb); render(); }}", other); pg.wait_for_timeout(200)
    if other not in pg.eval_on_selector_all(f'#rw-{rid}-fighter option', 'els => els.map(o => o.value)'): out.append('an already chosen fighter dropped out of the list')
    out += pg.errors; close(pg)
    return out


def t_prio_last():
    """"Always goes last" beside Select all gangers, for NPC sides only (player gangs have no such button): that NPC side doesn't roll for priority; the overview lists it at the
    end with a blank die (as "Last" until the order is known), the Dice Log has an "Always goes last" section saying why, and
    the reports add "– always goes last". Rolls already made are kept for the gangs still rolling. With one gang left rolling,
    it goes first without a roll. Turning it off lets the gang roll again."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    b = "S.battles['%s']" % bid
    pg.evaluate(f"() => {{ const bb = {b}; bb.gangs = ['kyn', 'fangs', 'escher']; bb.participants = ['kyn','fangs','escher'].flatMap(g => S.gangs[g].fighters.filter(f => !isGone(f) && !unavailIn(bb, f.id)).map(f => f.id)); bb.prio = {{}}; touch(bb); render(); }}"); pg.wait_for_timeout(300)
    heads = pg.evaluate("() => [...document.querySelectorAll('#view .taking-part .part-last')].map(e => { const a = e.parentElement.querySelector('.part-all'); return [e.dataset.id, e.textContent, !!a && !!(a.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING)]; })")
    if [h[0] for h in heads] != ['escher'] or any(h[1] != 'Always goes last' or not h[2] for h in heads): out.append(f'toggles {heads}')
    # rolls first, then the toggle: the two still rolling keep their rolls
    pg.evaluate(f"() => {{ const bb = {b}; savePrioRolls(bb, 1, ['kyn','fangs','escher'], [{{ kyn: 5, fangs: 3, escher: 6 }}], 'rolls'); render(); }}"); pg.wait_for_timeout(200)
    pg.click('#view .part-last[data-id="escher"]'); pg.wait_for_timeout(300)
    if pg.evaluate(f"() => {b}.lastAlways") != ['escher']: out.append(f'lastAlways {pg.evaluate(f"() => {b}.lastAlways")}')
    if pg.get_attribute('#view .part-last[data-id="escher"]', 'aria-pressed') != 'true': out.append('toggle not shown as on')
    box = '#view .prio-multi[data-round="1"]'
    chips = lambda: pg.eval_on_selector_all(box + ' .prio-place', 'els => els.map(e => [e.querySelector("b").textContent, e.innerText.replace(/\\s+/g, " ").trim(), [...e.querySelectorAll("svg")].map(s => s.dataset.face).join(",")])')
    c = chips()
    if [x[0] for x in c] != ['1st', '2nd', '3rd'] or 'Escher NPC' not in c[2][1] or c[2][2] != 'blank' or c[0][2] != '5': out.append(f'overview after toggle {c}')
    if pg.evaluate(f"() => {b}.prio[1].order") != ['kyn', 'fangs']: out.append(f'rolls not kept: {pg.evaluate(f"() => {b}.prio[1]")}')
    last_btn = pg.evaluate(f"() => {{ const els = [...document.querySelectorAll('{box} > *')]; return els.at(-1).dataset.act; }}")
    if last_btn != 'prioDice': out.append(f'Dice Log button not last ({last_btn})')
    pg.click(box + ' [data-act=prioDice]'); pg.wait_for_timeout(300)
    secs = pg.eval_on_selector_all('#prio-dlg .prio-sec-h', 'els => els.map(e => e.textContent)')
    if secs != ['Everyone rolls', 'Always goes last', 'Order']: out.append(f'dice log sections {secs}')
    rollers = pg.eval_on_selector_all('#prio-dlg .prio-sec:first-child .prio-line .cs-label', 'els => els.map(e => e.innerText.trim())')
    if rollers != ['Kyn', 'Fangs']: out.append(f'rolling gangs in the dice log {rollers}')
    note = pg.evaluate("() => document.querySelector('#prio-dlg .prio-last-note')?.textContent || ''")
    if 'Escher NPC always goes last' not in note or "doesn't roll for priority" not in note: out.append(f'dice log note {note!r}')
    if pg.query_selector('#prio-dlg .prio-last-sec [data-act]'): out.append('the always-last die can be clicked')
    order = pg.eval_on_selector_all('#prio-dlg .prio-order .prio-place', 'els => els.map(e => e.innerText.replace(/\\s+/g, " ").trim())')
    if len(order) != 3 or 'Escher NPC' not in order[2]: out.append(f'dice log order {order}')
    pg.click('#prio-dlg [data-act=prioDlgClose]'); pg.wait_for_timeout(200)
    summ = pg.evaluate(f"() => prioSummary({b}, g => S.gangs[g].short || S.gangs[g].name)")
    if '3rd Escher NPC – always goes last' not in summ or '1st Kyn (5), 2nd Fangs (3)' not in summ: out.append(f'report {summ!r}')
    # before any rolls: "Last" with a blank die after the three ways in
    pg.evaluate(f"() => {{ const bb = {b}; bb.prio = {{}}; touch(bb); render(); }}"); pg.wait_for_timeout(200)
    c = chips()
    if c != [['Last', c[0][1], 'blank']] or 'Escher NPC' not in c[0][1]: out.append(f'before rolls {c}')
    # Roll for me with one side last: only two dice
    pg.click(box + ' [data-act=prioAuto]'); pg.wait_for_timeout(400)
    st = pg.evaluate(f"() => {b}.prio[1].rolls[0]")
    if 'escher' in st or set(st) != {'kyn', 'fangs'}: out.append(f'Roll for me rolled {st}')
    # one gang left rolling: it goes first, unrolled
    pg.evaluate(f"() => {{ const bb = {b}; bb.gangs = ['kyn', 'escher', 'hivescum']; bb.lastAlways = ['escher']; bb.prio = {{}}; touch(bb); render(); }}"); pg.wait_for_timeout(300)
    if pg.query_selector('#view .part-last[data-id="kyn"]'): out.append('a player gang has the Always goes last button')
    pg.click('#view .part-last[data-id="hivescum"]'); pg.wait_for_timeout(300)
    c = chips()
    if [x[0] for x in c] != ['1st', '2nd', '3rd'] or 'Kyn' not in c[0][1] or c[0][2] != '' or [x[2] for x in c[1:]] != ['blank', 'blank']: out.append(f'one gang rolling {c}')
    pg.click(box + ' [data-act=prioDice]'); pg.wait_for_timeout(300)
    note = pg.evaluate("() => document.querySelector('#prio-dlg .prio-last-note')?.textContent || ''")
    if 'Escher NPC and Hive Scum always go last' not in note or 'Kyn is the only gang left to roll' not in note: out.append(f'one-gang note {note!r}')
    pg.click('#prio-dlg [data-act=prioDlgClose]'); pg.wait_for_timeout(200)
    # off again: rolls again
    pg.click('#view .part-last[data-id="hivescum"]'); pg.click('#view .part-last[data-id="escher"]'); pg.wait_for_timeout(300)
    if pg.evaluate(f"() => {b}.lastAlways") != [] or pg.query_selector(box + ' .prio-last'): out.append('turning it off did not bring the sides back into the roll')
    # a player gang marked before this rule still rolls
    pg.evaluate(f"() => {{ const bb = {b}; bb.lastAlways = ['kyn']; touch(bb); render(); }}"); pg.wait_for_timeout(200)
    if pg.evaluate(f"() => prioLastGangs({b})") != []: out.append('a player gang can still be made to go last')
    out += pg.errors; close(pg)
    return out


def t_test_actions():
    """XP log: a "Test" group of actions read as "Takes a Nerve Test", "Takes a Leadership Test", … "Takes an Agility Test" (no
    "2D6"), taken by the fighter themselves ("Themselves" as target), results Passed or Failed, no XP. A Seriously Injured
    fighter can take them as well as Attempt Recovery; a fighter Out of Action can't act at all. A round with two or more
    tests gets the "Mind over Matter" tag (one test doesn't)."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    b = "S.battles['%s']" % bid
    TESTS_ = ['Nerve Test', 'Leadership Test', 'Cool Test', 'Willpower Test', 'Intelligence Test', 'Agility Test']
    LABELS = ['Takes a Nerve Test', 'Takes a Leadership Test', 'Takes a Cool Test', 'Takes a Willpower Test', 'Takes an Intelligence Test', 'Takes an Agility Test']
    grp = pg.evaluate("() => { const g = [...document.querySelectorAll('#c-action optgroup')].find(o => o.label === 'Test'); return g ? [...g.querySelectorAll('option')].map(o => [o.value, o.textContent]) : null; }")
    if grp != [list(x) for x in zip(TESTS_, LABELS)]: out.append(f'Test group {grp}')
    fid = pg.evaluate("S.gangs.kyn.fighters.find(f => !isGone(f) && canEarnXp(f.id) && takingPart(cur()).has(f.id)).id")
    pg.select_option('#c-by', fid); pg.wait_for_timeout(150)
    pg.select_option('#c-action', 'Agility Test'); pg.wait_for_timeout(200)
    res = pg.eval_on_selector_all('#c-result option', 'els => els.map(o => o.value).filter(Boolean)')
    if res != ['Passed', 'Failed']: out.append(f'results {res}')
    for t_, want_ in (('Cool Test', ['Passed', 'Failed', 'Suppressed']), ('Leadership Test', ['Passed', 'Failed']), ('Willpower Test', ['Passed', 'Failed']), ('Intelligence Test', ['Passed', 'Failed'])):
        got_ = pg.evaluate(f"() => resultsFor(cur(), null, '{t_}')")
        if got_ != want_: out.append(f'{t_} results {got_}')
    if pg.evaluate("document.getElementById('c-result').value") != 'Passed': out.append('result does not start on Passed')
    tg = pg.evaluate("() => document.querySelector('#view .row.composer .c-tg')?.textContent.trim()")
    if tg != 'Themselves': out.append(f'target {tg!r}')
    pg.select_option('#c-result', 'Failed'); pg.wait_for_timeout(150)
    pg.click('#view .row.composer [data-act=addEvent]'); pg.wait_for_timeout(300)
    ev = pg.evaluate(f"() => {b}.events.at(-1)")
    if not ev or ev['action'] != 'Agility Test' or ev['result'] != 'Failed' or ev['target'] != '' or ev['by'] != fid: out.append(f'logged {ev}')
    elif pg.evaluate(f"() => eventXp({b}.events.at(-1), {b}).xp") != 0: out.append('a test gave XP')
    tags = lambda: pg.evaluate("() => [...document.querySelectorAll('#view .round-head .rtag')].map(e => e.textContent)")
    if 'Mind over Matter' in tags(): out.append('Mind over Matter after a single test')
    if pg.evaluate(f"() => document.querySelector('[data-ev=\"' + {b}.events.at(-1).id + '\"] .c-act select').selectedOptions[0].textContent") != 'Takes an Agility Test': out.append('logged row does not read "Takes an Agility Test"')
    pg.select_option('#c-by', fid); pg.select_option('#c-action', 'Nerve Test'); pg.wait_for_timeout(200)
    pg.click('#view .row.composer [data-act=addEvent]'); pg.wait_for_timeout(300)
    if 'Mind over Matter' not in tags(): out.append(f'no Mind over Matter after two tests: {tags()}')
    # Seriously Injured: Attempt Recovery and the tests
    tgt = pg.evaluate("S.gangs.fangs.fighters.find(f => !isGone(f) && canEarnXp(f.id) && takingPart(cur()).has(f.id)).id")
    pg.evaluate(f"([by, tg]) => {{ const bb = {b}; bb.events.push({{ id: uid('e'), action: 'Shoot', by, target: tg, result: 'Seriously Injured', xp: null, bonus: null, note: '' }}); touch(bb); render(); }}", [fid, tgt]); pg.wait_for_timeout(300)
    pg.select_option('#c-by', tgt); pg.wait_for_timeout(200)
    acts = pg.eval_on_selector_all('#c-action option', 'els => els.map(o => o.value).filter(Boolean)')
    if acts != ['Attempt Recovery'] + TESTS_: out.append(f'Seriously Injured actions {acts}')
    pg.select_option('#c-action', 'Willpower Test'); pg.wait_for_timeout(200)
    if pg.evaluate("document.getElementById('c-action').value") != 'Willpower Test': out.append('a Seriously Injured fighter was pushed off the test')
    if pg.evaluate("() => document.querySelector('#view .row.composer .c-tg')?.textContent.trim()") != 'Themselves': out.append('Seriously Injured test target is not Themselves')
    # Out of Action: can't be picked to act
    pg.evaluate(f"([by, tg]) => {{ const bb = {b}; bb.events.push({{ id: uid('e'), action: 'Coup de Grâce', by, target: tg, result: 'Out of Action', xp: null, bonus: null, note: '' }}); S.composer = freshComposer(); touch(bb); render(); }}", [fid, tgt]); pg.wait_for_timeout(300)
    if tgt in pg.eval_on_selector_all('#c-by option', 'els => els.map(o => o.value)'): out.append('a fighter Out of Action can still act')
    out += pg.errors; close(pg)
    return out


def t_report_prio_rounds():
    """Printed battle report: each round's priority sits just above that round in the XP table (as in the Battle XP Log), not in
    the summary at the top. A battle without rounds keeps priority in the summary."""
    out = []
    pg = page('claude')
    bid = new_battle(pg)
    b = "S.battles['%s']" % bid
    pg.evaluate(f"""() => {{ const bb = {b}; const k = participants(bb).find(id => FIDX[id].gang === 'kyn'), f = participants(bb).find(id => FIDX[id].gang === 'fangs');
      bb.gangs = ['kyn', 'fangs']; bb.roundCount = 2; bb.prio = {{}};
      bb.events = [{{ id: 'e1', round: 1, action: 'Shoot', by: k, target: f, result: 'Suppressed', xp: null, bonus: null, note: '' }}, {{ id: 'e2', round: 2, action: 'Fight', by: f, target: k, result: 'Wounded', xp: null, bonus: null, note: '' }}];
      savePrioRolls(bb, 1, ['kyn', 'fangs'], [{{ kyn: 5, fangs: 3 }}], 'rolls'); savePrioRolls(bb, 2, ['kyn', 'fangs'], [{{ kyn: 2, fangs: 6 }}], 'rolls'); touch(bb); }}""")
    rows = pg.evaluate(f"""() => {{ const d = new DOMParser().parseFromString(reportBody({b}), 'text/html');
      return {{ rows: [...d.querySelectorAll('tr.prio-row, tr.round-row')].map(t => [t.className, t.textContent.replace(/\\s+/g, ' ').trim()]),
        top: [...d.querySelectorAll('body *')].filter(e => !e.closest('tr.prio-row') && !e.children.length && /^(Priority|Won priority)$/.test(e.textContent.trim())).length }}; }}""")
    want = [['prio-row', 'Priority: 1st Weight of the Kyn (5), 2nd The Fangs (3)'], ['round-row', 'Round 1 – Shootout'], ['prio-row', 'Priority: 1st The Fangs (6), 2nd Weight of the Kyn (2)'], ['round-row', 'Round 2 – Brawl']]
    if rows['rows'] != want: out.append(f'rows {rows["rows"]}')
    if rows['top']: out.append('priority still listed in the summary at the top')
    # no rounds: priority stays in the summary
    pg.evaluate(f"() => {{ const bb = {b}; bb.noRounds = true; bb.events.forEach(e => delete e.round); touch(bb); }}")
    nr = pg.evaluate(f"""() => {{ const d = new DOMParser().parseFromString(reportBody({b}), 'text/html');
      return [d.querySelectorAll('tr.prio-row').length, [...d.querySelectorAll('body *')].some(e => !e.children.length && /^(Priority|Won priority)$/.test(e.textContent.trim()))]; }}""")
    if nr != [0, True]: out.append(f'battle without rounds {nr}')
    out += pg.errors; close(pg)
    return out


def t_sidejob_notdone():
    """Side jobs: under "Completed" there's a "Not completed" tick; ticking one clears the other, and re-rolling clears both.
    The printed report says COMPLETED or NOT COMPLETED (nothing when neither is ticked), and the text report says so too."""
    out = []
    pg = page('claude')
    bid = pg.evaluate("Object.keys(S.battles).find(id => usesConflictSeq(S.battles[id]) && conflictGangs(S.battles[id]).length)")
    if not bid: out.append('no campaign battle with the battle sequence in the data'); close(pg); return out
    pg.evaluate("id => { S.sel = id; render(); }", bid); pg.wait_for_timeout(300)
    b = "S.battles['%s']" % bid
    g = pg.evaluate(f"() => conflictGangs({b})[0]")
    pg.evaluate(f"g => {{ const bb = {b}; bb.sideJobs = {{ [g]: {{ d6: '3', pick: '', done: false }} }}; touch(bb); render(); }}", g); pg.wait_for_timeout(300)
    labs = pg.evaluate(f"() => [...document.querySelectorAll('#view .sj-status label')].filter(l => l.querySelector('input').id.startsWith('sj-{g}-')).map(l => [l.textContent.trim(), Math.round(l.getBoundingClientRect().top)])")
    if [x[0] for x in labs] != ['Completed', 'Not completed'] or not labs[1][1] > labs[0][1]: out.append(f'ticks {labs}')
    rep_ = lambda: pg.evaluate(f"() => {{ const d = new DOMParser().parseFromString(reportBody({b}), 'text/html'); return [...d.querySelectorAll('.t')].map(e => e.textContent).filter(t => /COMPLETED/.test(t)); }}")
    txt = lambda: pg.evaluate(f"() => reportText({b})") if pg.evaluate("typeof reportText === 'function'") else ''
    if rep_(): out.append(f'report shows {rep_()} with nothing ticked')
    pg.check(f'#sj-{g}-notdone'); pg.wait_for_timeout(300)
    j = pg.evaluate(f"g => sideJobOf({b}, g)", g)
    if not j.get('notDone') or j.get('done'): out.append(f'not completed: {j}')
    if rep_() != ['NOT COMPLETED']: out.append(f'report {rep_()}')
    pg.check(f'#sj-{g}-done'); pg.wait_for_timeout(300)
    j = pg.evaluate(f"g => sideJobOf({b}, g)", g)
    if not j.get('done') or j.get('notDone'): out.append(f'completed did not clear not completed: {j}')
    if pg.is_checked(f'#sj-{g}-notdone'): out.append('Not completed still ticked')
    if rep_() != ['COMPLETED']: out.append(f'report {rep_()}')
    pg.check(f'#sj-{g}-notdone'); pg.wait_for_timeout(300)
    if pg.is_checked(f'#sj-{g}-done'): out.append('Completed still ticked')
    pg.click(f'#view [data-act=rollSideJob][data-id="{g}"]'); pg.wait_for_timeout(300)
    j = pg.evaluate(f"g => sideJobOf({b}, g)", g)
    if j.get('done') or j.get('notDone'): out.append(f're-roll kept a tick: {j}')
    out += pg.errors; close(pg)
    return out


def t_eq_filters():
    """Trading Post: every main group and sub group in the quick links has a tick; ticked ones are the only parts shown (a ticked
    main group shows all of it). "Filter weapons by trait" opens a menu of Ranged, Melee and each trait; only weapons with every
    chosen one stay (no gear). Clear buttons undo each, and ticks and traits combine with each other."""
    out = []
    pg = page('claude')
    pg.click('[data-tab="equipment"]'); pg.wait_for_timeout(300)
    pg.click('[data-act=eqView][data-id=tp]'); pg.wait_for_timeout(300)
    info = pg.evaluate("() => ({ secs: EQUIPMENT.tradingPost.map(s => 'eq-' + s.id), subs: EQUIPMENT.tradingPost.flatMap(s => eqSubgroups(s).map(g => eqGroupId(s.id, g))), ticks: [...document.querySelectorAll('.eq-jtab .eq-pick')].map(e => e.dataset.id) })")
    if sorted(info['ticks']) != sorted(info['secs'] + info['subs']): out.append(f"ticks {len(info['ticks'])} for {len(info['secs'])} groups + {len(info['subs'])} sub groups")
    vis = lambda: pg.evaluate("() => ({ secs: [...document.querySelectorAll('.eq [data-eqsec]')].filter(e => !e.hidden && e.id).map(e => e.id), groups: [...document.querySelectorAll('.eq [data-eqgroup][id]')].filter(e => !e.hidden && !e.closest('[data-eqsec]').hidden).map(e => e.id) })")
    sub = info['subs'][0]; sub_sec = pg.evaluate(f"() => document.getElementById('{sub}').closest('[data-eqsec]').id")
    pg.check(f'.eq-pick[data-id="{sub}"]'); pg.wait_for_timeout(200)
    v = vis()
    if v['secs'] != [sub_sec] or v['groups'] != [sub]: out.append(f'one sub group ticked: {v}')
    other = [x for x in info['secs'] if x != sub_sec][-1]
    pg.check(f'.eq-pick[data-id="{other}"]'); pg.wait_for_timeout(200)
    v = vis()
    want_groups = [sub] + pg.evaluate(f"() => [...document.getElementById('{other}').querySelectorAll('[data-eqgroup][id]')].map(e => e.id)")
    if sorted(v['secs']) != sorted([sub_sec, other]) or sorted(v['groups']) != sorted(want_groups): out.append(f'plus a main group: {v}')
    if pg.is_hidden('.eq-pick-clear'): out.append('no Clear ticks button')
    pg.click('.eq-pick-clear'); pg.wait_for_timeout(300)
    if len(vis()['secs']) != len(info['secs']): out.append('Clear ticks did not show everything again')
    # trait menu
    if pg.evaluate("() => document.querySelector('details.eq-trf').open"): out.append('trait menu starts open')
    pg.click('details.eq-trf summary'); pg.wait_for_timeout(200)
    chips = pg.eval_on_selector_all('.eq-trf-chips .chip', 'els => els.map(e => [e.dataset.id, e.textContent])')
    if chips[:2] != [['_ranged', 'Ranged'], ['_melee', 'Melee']] or len(chips) < 20 or any(c[1] == 'Melee' for c in chips[2:]): out.append(f'trait chips {chips[:5]}… ({len(chips)})')
    rows = lambda: pg.evaluate("() => [...document.querySelectorAll('.eq tr.eq-main[data-q]')].filter(r => !r.hidden && !r.closest('[data-eqsec]').hidden && !r.closest('[data-eqgroup]').hidden).map(r => r.dataset.tr)")
    gear = lambda: pg.evaluate("() => [...document.querySelectorAll('.eq .eq-item[data-q]')].filter(r => !r.hidden && !r.closest('[data-eqsec]')?.hidden && !r.closest('[data-eqgroup]')?.hidden).length")
    all_rows = len(rows())
    pg.click('.eq-trf-chips .chip[data-id="_melee"]'); pg.wait_for_timeout(200)
    r1 = rows()
    if not r1 or any(' _melee ' not in t for t in r1) or len(r1) >= all_rows: out.append(f'Melee: {len(r1)} of {all_rows}')
    if gear(): out.append('gear still shown with a trait chosen')
    pg.click('.eq-trf-chips .chip[data-id="parry"]'); pg.wait_for_timeout(200)
    r2 = rows()
    if not r2 or any(' parry ' not in t or ' _melee ' not in t for t in r2) or len(r2) >= len(r1): out.append(f'Melee + Parry: {len(r2)}')
    if pg.evaluate("() => document.querySelector('.eq-trf-n').textContent") != '2 chosen': out.append('count of chosen traits')
    pg.click('.eq-trf-chips .chip[data-id="_ranged"]'); pg.wait_for_timeout(200)
    if rows() or pg.is_hidden('.eq-empty'): out.append('Ranged + Melee + Parry should leave nothing, with the empty note')
    pg.click('.eq-trf-chips .chip[data-id="_ranged"]'); pg.click('.eq-trf-chips .chip[data-id="parry"]'); pg.wait_for_timeout(200)
    # traits with a number: "(X)" by default (any value); the picker narrows to one value
    lab = lambda k: pg.evaluate(f"() => document.querySelector('.eq-trf-chips .chip[data-id=\"{k}\"]').textContent")
    vals = lambda k: pg.eval_on_selector_all(f'.eq-trv[data-id="{k}"] option', 'els => els.map(o => [o.value, o.textContent])')
    if lab('rapid-fire') != 'Rapid Fire (X)' or vals('rapid-fire') != [['', 'X'], ['1', '1'], ['2', '2'], ['3', '3']]: out.append(f"Rapid Fire: {lab('rapid-fire')} {vals('rapid-fire')}")
    if lab('shred') != 'Shred (X+)' or [v[1] for v in vals('shred')] != ['X+', '5+', '6+']: out.append(f"Shred: {lab('shred')} {vals('shred')}")
    if pg.query_selector('.eq-trv[data-id="parry"]') or lab('parry') != 'Parry': out.append('a trait without a number has a picker or an X')
    # one value only on the Trading Post: shown, no picker
    for k, t in (('arc', 'Arc (Front)'), ('scarce', 'Scarce (4+)'), ('blaze', 'Blaze (5+)')):
        if pg.query_selector(f'.eq-trv[data-id="{k}"]') or lab(k) != t: out.append(f'{k}: {lab(k)!r} or a picker for a single value')
    hs = pg.evaluate("() => [...document.querySelectorAll('.eq-trx')].map(x => [x.querySelector('.chip').getBoundingClientRect(), x.querySelector('select').getBoundingClientRect()]).filter(([c, s]) => Math.abs(c.height - s.height) > 1 || Math.abs(c.top - s.top) > 1).length")
    if hs: out.append(f'{hs} pickers not as tall as their chip')
    # the chips show the trait hover cards
    for k, want_name in (('parry', 'Parry'), ('_melee', 'Melee'), ('rapid-fire', 'Rapid Fire'), ('arc', 'Arc (Front)')):
        pg.hover(f'.eq-trf-chips .chip[data-id="{k}"]'); pg.wait_for_timeout(250)
        tip = pg.evaluate("() => { const t = document.querySelector('#eq-tip'); return t && !t.hidden ? [t.querySelector('.eq-tip-name')?.textContent, t.querySelector('.eq-tip-sub')?.textContent] : null; }")
        if not tip or tip[0] != want_name or 'Weapon trait' not in (tip[1] or ''): out.append(f'{k} chip hover card {tip}')
        pg.mouse.move(5, 5); pg.wait_for_timeout(120)
    pg.hover('.eq-trf-chips .chip[data-id="_ranged"]'); pg.wait_for_timeout(250)
    if pg.evaluate("() => !document.querySelector('#eq-tip')?.hidden"): out.append('Ranged (not a trait) shows a hover card')
    pg.mouse.move(5, 5)
    pg.click('.eq-trf-chips .chip[data-id="_melee"]'); pg.wait_for_timeout(200)   # off again
    pg.click('.eq-trf-chips .chip[data-id="rapid-fire"]'); pg.wait_for_timeout(200)
    rx = rows()
    if not rx or any(' rapid-fire ' not in t for t in rx): out.append(f'Rapid Fire (X): {len(rx)}')
    pg.select_option('.eq-trv[data-id="rapid-fire"]', '3'); pg.wait_for_timeout(300)
    r3_ = rows()
    if lab('rapid-fire') != 'Rapid Fire (3)' or pg.get_attribute('.eq-trf-chips .chip[data-id="rapid-fire"]', 'aria-pressed') != 'true': out.append(f"after picking 3: {lab('rapid-fire')}")
    pg.hover('.eq-trf-chips .chip[data-id="rapid-fire"]'); pg.wait_for_timeout(250)
    if 'Here X = 3' not in pg.evaluate("() => document.querySelector('#eq-tip')?.textContent || ''"): out.append('Rapid Fire (3) chip hover card lacks "Here X = 3"')
    pg.mouse.move(5, 5)
    if not r3_ or len(r3_) >= len(rx) or any(' rapid-fire=3 ' not in t for t in r3_): out.append(f'Rapid Fire (3): {len(r3_)} of {len(rx)}')
    pg.select_option('.eq-trv[data-id="rapid-fire"]', ''); pg.wait_for_timeout(300)
    if lab('rapid-fire') != 'Rapid Fire (X)' or len(rows()) != len(rx): out.append('back to X did not show every Rapid Fire weapon')
    pg.click('.eq-trf-chips .chip[data-id="rapid-fire"]'); pg.wait_for_timeout(200)
    # a value with an inch mark, picked without clicking the chip first (picking turns it on)
    pg.select_option('.eq-trv[data-id="blast"]', '5"'); pg.wait_for_timeout(300)
    rb = rows()
    if lab('blast') != 'Blast (5")' or not rb or any(' blast=5" ' not in t for t in rb): out.append(f"Blast (5\"): {lab('blast')} {len(rb)}")
    pg.select_option('.eq-trv[data-id="damage"]', '3'); pg.wait_for_timeout(300)
    if any(' blast=5" ' not in t or ' damage=3 ' not in t for t in rows()): out.append('Blast (5") + Damage (3) not both required')
    pg.click('.eq-trf-clear'); pg.wait_for_timeout(300)
    if lab('blast') != 'Blast (X)' or lab('damage') != 'Damage (X)' or len(rows()) != all_rows: out.append('Clear traits did not reset the numbers')
    pg.click('details.eq-trf summary') if not pg.evaluate("() => document.querySelector('details.eq-trf').open") else None
    pg.click('.eq-trf-chips .chip[data-id="_melee"]'); pg.wait_for_timeout(200)
    # ticks and traits together: Melee in one ticked main group only
    melee_sec = pg.evaluate("() => document.querySelector('.eq tr.eq-main[data-tr*=\" _melee \"]').closest('[data-eqsec]').id")
    pg.check(f'.eq-pick[data-id="{melee_sec}"]'); pg.wait_for_timeout(200)
    r3 = pg.evaluate("() => [...document.querySelectorAll('.eq tr.eq-main[data-q]')].filter(r => !r.hidden && !r.closest('[data-eqsec]').hidden && !r.closest('[data-eqgroup]').hidden).map(r => r.closest('[data-eqsec]').id)")
    if not r3 or set(r3) != {melee_sec}: out.append(f'ticks + traits: {set(r3)}')
    # survives a redraw, and clears
    pg.click('[data-act=eqView][data-id=all]'); pg.click('[data-act=eqView][data-id=tp]'); pg.wait_for_timeout(300)
    if not pg.is_checked(f'.eq-pick[data-id="{melee_sec}"]') or pg.get_attribute('.eq-trf-chips .chip[data-id="_melee"]', 'aria-pressed') != 'true': out.append('ticks or traits lost on a redraw')
    pg.click('.eq-trf-clear'); pg.wait_for_timeout(300); pg.click('.eq-pick-clear'); pg.wait_for_timeout(300)
    if len(rows()) != all_rows: out.append('clearing did not bring every weapon back')
    # other views are unaffected by Trading Post filters
    pg.click('.eq-trf-chips .chip[data-id="_melee"]') if pg.is_visible('.eq-trf-chips') else pg.click('details.eq-trf summary')
    pg.click('[data-act=eqView][data-id=all]'); pg.wait_for_timeout(300)
    if pg.evaluate("() => [...document.querySelectorAll('.eq [data-q]')].some(r => r.hidden)"): out.append('a Trading Post trait filter hides rows on All items')
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.click('[data-act=eqView][data-id=tp]'); pg.wait_for_timeout(300)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out


def t_pc_once():
    """Post-cycle actions are added once each: Work Territory, Train, Visit Trading Post and Develop Tactics take more fighters
    on their card; Medical Escort, Fit Bionics and Visit Chop Shop take more trips on theirs ("+ Add Leader or Champion" /
    "+ Add vehicle"). The Add button greys out, there's no "+ another", another card can't be switched to it, and trying again
    goes to the existing card. Claim Jump and Other action can still be added again."""
    out = []
    pg = page('claude')
    pc = pg.evaluate("Object.keys(S.battles).find(id => isPC(S.battles[id]))")
    pg.evaluate("id => { S.sel = id; render(); const b = cur(); b.actions = []; touch(b); render(); }", pc); pg.wait_for_timeout(300)
    btn = lambda k: f'#view .toolbar [data-act=pcAdd][data-id="{k}"]'
    kinds = lambda: pg.evaluate("() => cur().actions.map(a => a.kind)")
    for k in ('work', 'train', 'trade', 'tactics', 'medical', 'bionics', 'chop'):
        if pg.is_disabled(btn(k)): out.append(f'{k}: Add disabled before adding')
        pg.click(btn(k)); pg.wait_for_timeout(250)
        if not pg.is_disabled(btn(k)): out.append(f'{k}: Add button still active after adding')
        aid = pg.evaluate(f"() => cur().actions.find(a => a.kind === '{k}').id")
        if pg.query_selector(f'#view .pca[data-id="{aid}"] .pca-more'): out.append(f'{k}: card still offers + another')
        pg.evaluate(f"() => {{ const e = document.createElement('button'); e.dataset.id = '{k}'; act('pcAdd', e); }}"); pg.wait_for_timeout(250)
        if kinds().count(k) != 1: out.append(f'{k}: added twice ({kinds()})')
    pg.click(btn('other')); pg.wait_for_timeout(250); pg.click(btn('other')); pg.wait_for_timeout(250)
    if kinds().count('other') != 2 or pg.is_disabled(btn('other')): out.append(f'Other action could not be added twice: {kinds()}')
    oid = pg.evaluate("() => cur().actions.find(a => a.kind === 'other').id")
    if not pg.query_selector(f'#view .pca[data-id="{oid}"] .pca-more'): out.append('Other action card lost its + another')
    opts_ = pg.eval_on_selector_all(f'#pca-{oid}-kind option', 'els => els.map(o => o.value)')
    if any(k in opts_ for k in ('work', 'train', 'trade', 'tactics', 'medical', 'bionics', 'chop')) or 'other' not in opts_: out.append(f'kind switch on another card offers {opts_}')
    wid = pg.evaluate("() => cur().actions.find(a => a.kind === 'work').id")
    if 'work' not in pg.eval_on_selector_all(f'#pca-{wid}-kind option', 'els => els.map(o => o.value)'): out.append('a card lost its own kind from its list')
    pg.click(f'#view [data-act=pcDel][data-id="{wid}"]'); pg.wait_for_timeout(250)
    if pg.is_disabled(btn('work')): out.append('Work Territory still greyed out after removing its card')
    out += pg.errors; close(pg)
    return out


def t_pc_trips():
    """Medical Escort, Fit Bionics and Visit Chop Shop: one card with several trips. Under the Leader or Champion (vehicle for the
    Chop Shop) is "+ Add Leader or Champion"; each trip then reads "X escorts this fighter" with its own target, "X pays the Doc
    30 credits" with its Good Stuff, and its own roll row with X's name on the left. Credits add up over the trips; an extra
    trip can be removed; the card's ✕ removes every trip."""
    out = []
    pg = page('claude')
    pc = pg.evaluate("Object.keys(S.battles).find(id => isPC(S.battles[id]))")
    pg.evaluate("id => { S.sel = id; render(); const b = cur(); b.actions = []; touch(b); render(); }", pc); pg.wait_for_timeout(300)
    pg.click('#view .toolbar [data-act=pcAdd][data-id="medical"]'); pg.wait_for_timeout(300)
    card = '#view .pca-trips'
    if pg.inner_text(card + ' .pca-addtrip').strip() != '+ Add Leader or Champion': out.append(f"add button {pg.inner_text(card + ' .pca-addtrip')!r}")
    ids = lambda: pg.evaluate("() => cur().actions.filter(a => a.kind === 'medical').map(a => a.id)")
    a1 = ids()[0]
    lc = [o for o in pg.eval_on_selector_all(f'#pca-{a1}-fighter option', 'els => els.map(o => [o.value, o.textContent])') if o[0]]
    pg.select_option(f'#pca-{a1}-fighter', lc[0][0]); pg.wait_for_timeout(200)
    t1 = [o for o in pg.eval_on_selector_all(f'#pca-{a1}-target option', 'els => els.map(o => o.value)') if o and not o.startswith('__') and o not in [x[0] for x in lc]][0]
    pg.select_option(f'#pca-{a1}-target', t1); pg.wait_for_timeout(200)
    first = pg.evaluate(f"() => {{ const l = document.getElementById('pca-{a1}-target').closest('.pca-line'); return l.firstElementChild.contains(document.getElementById('pca-{a1}-target')); }}")
    if not first: out.append('the fighter dropdown is not first on its line')
    # "Other": the whole gang, and back
    short_list = [o for o in pg.eval_on_selector_all(f'#pca-{a1}-target option', 'els => els.map(o => o.value)')]
    if short_list[-1] != '__other' or pg.evaluate(f"() => document.querySelector('#pca-{a1}-target option[value=__other]').textContent") != 'Other': out.append(f'no Other option: {short_list[-3:]}')
    pg.select_option(f'#pca-{a1}-target', '__other'); pg.wait_for_timeout(300)
    whole = pg.eval_on_selector_all(f'#pca-{a1}-target option', 'els => els.map(o => o.value)')
    gang_n = pg.evaluate(f"() => pcGang(cur()).fighters.filter(f => !isGone(f) && !['vehicle', 'hazard'].includes(f.role) && f.id !== cur().actions[0].fighter).length")
    if whole[-1] != '__valid' or len([v for v in whole if v and not v.startswith('__')]) != gang_n: out.append(f'Other does not list the whole gang ({len(whole) - 2} of {gang_n})')
    pg.select_option(f'#pca-{a1}-target', whole[1]); pg.wait_for_timeout(300)
    if pg.evaluate("() => cur().actions[0].target") != whole[1]: out.append('picking from the whole gang did not stick')
    pg.select_option(f'#pca-{a1}-target', '__valid'); pg.wait_for_timeout(300)
    if pg.eval_on_selector_all(f'#pca-{a1}-target option', 'els => els.map(o => o.value)')[-1] != '__other': out.append('could not go back to the short list')
    pg.select_option(f'#pca-{a1}-target', t1); pg.wait_for_timeout(300)
    pg.click(card + ' .pca-addtrip'); pg.wait_for_timeout(300)
    if len(ids()) != 2 or len(pg.query_selector_all('#view .pca-trips')) != 1: out.append(f'second trip: {len(ids())} trips, {len(pg.query_selector_all("#view .pca-trips"))} cards')
    a2 = ids()[1]
    if pg.evaluate("() => document.activeElement.id") != f'pca-{a2}-fighter': out.append('focus not on the new Leader or Champion')
    pg.select_option(f'#pca-{a2}-fighter', lc[1][0]); pg.wait_for_timeout(200)
    t2 = [o for o in pg.eval_on_selector_all(f'#pca-{a2}-target option', 'els => els.map(o => o.value)') if o and not o.startswith('__') and o not in [x[0] for x in lc] and o != t1][0]
    pg.select_option(f'#pca-{a2}-target', t2); pg.wait_for_timeout(200)
    if t1 in pg.eval_on_selector_all(f'#pca-{a2}-target option', 'els => els.map(o => o.value)'): out.append("the second trip can pick the first trip's fighter")
    # a long name doesn't push the dropdowns out of line
    pg.evaluate(f"() => {{ FIDX['{lc[0][0]}'].name = 'Archmagos ' + FIDX['{lc[0][0]}'].name + ' the Unyielding of the Deep Sump'; reindex(); render(); }}"); pg.wait_for_timeout(300)
    lc = [(lc[0][0], pg.evaluate(f"() => nameAt(FIDX['{lc[0][0]}'])")), lc[1]]
    n1 = lc[0][1]
    al = pg.evaluate(f"() => ['{a1}', '{a2}'].flatMap(id => ['fighter', 'target'].map(k => document.getElementById(`pca-${{id}}-${{k}}`).getBoundingClientRect())).map(r => [Math.round(r.left), Math.round(r.width)])")
    if len({tuple(x) for x in al}) != 1: out.append(f'dropdowns not lined up with a long name: {al}')
    n2 = lc[1][1]
    labs = pg.eval_on_selector_all(card + ' .pca-who-lab', 'els => els.map(e => e.textContent)')
    for want in (f'Is being escorted by {n1}', f'Is being escorted by {n2}', n1, n2):
        if want not in labs: out.append(f'missing line {want!r} in {labs}')
    pays = pg.eval_on_selector_all(card + ' label.check', 'els => els.map(e => e.textContent.trim())')
    if pays != [f'{n1} pays the Doc 30 credits', f'{n2} pays the Doc 30 credits']: out.append(f'pay lines {pays}')
    pg.fill(f'#pca-{a1}-extra', '1'); pg.press(f'#pca-{a1}-extra', 'Tab'); pg.wait_for_timeout(800)
    tot = pg.evaluate("() => cur().actions.filter(a => a.kind === 'medical').reduce((t, a) => t + pcCredits(a), 0)")
    if tot != -110 or '-110' not in pg.inner_text(card + ' .pca-tags'): out.append(f'credits {tot} / {pg.inner_text(card + " .pca-tags")!r}')
    pg.click(f'{card} [data-act=pcRoll][data-id="{a2}"][data-field="d6"]'); pg.wait_for_timeout(300)
    if not pg.evaluate(f"() => cur().actions.find(a => a.id === '{a2}').d6") or pg.evaluate(f"() => cur().actions.find(a => a.id === '{a1}').d6"): out.append('rolling one trip rolled the other')
    pg.uncheck(f'#pca-{a2}-pay'); pg.wait_for_timeout(300)
    if pg.query_selector(f'#pca-{a2}-d6'): out.append('an unpaid trip still has a roll')
    pg.click(f'{card} [data-act=pcDel][data-id="{a2}"]'); pg.wait_for_timeout(300)
    if ids() != [a1]: out.append(f'removing a trip left {ids()}')
    if pg.query_selector(f'{card} [data-act=pcDel][data-id="{a1}"]'): out.append('the first trip has its own ✕')
    pg.click(card + ' [data-act=pcDelKind]'); pg.wait_for_timeout(300)
    if ids() or pg.query_selector(card): out.append('the card ✕ did not remove every trip')
    for k, add in (('bionics', '+ Add Leader or Champion'), ('chop', '+ Add vehicle')):
        pg.click(f'#view .toolbar [data-act=pcAdd][data-id="{k}"]'); pg.wait_for_timeout(300)
        pg.click('#view .pca-trips .pca-addtrip'); pg.wait_for_timeout(300)
        n = pg.evaluate(f"() => cur().actions.filter(a => a.kind === '{k}').length")
        if n != 2 or pg.inner_text('#view .pca-trips .pca-addtrip').strip() != add: out.append(f'{k}: {n} trips, button {pg.inner_text("#view .pca-trips .pca-addtrip")!r}')
        if k == 'bionics':
            b1, b2 = pg.evaluate("() => cur().actions.filter(a => a.kind === 'bionics').map(a => a.id)")
            bl = [o for o in pg.eval_on_selector_all(f'#pca-{b1}-fighter option', 'els => els.map(o => [o.value, o.textContent])') if o[0]]
            pg.select_option(f'#pca-{b1}-fighter', bl[0][0]); pg.wait_for_timeout(200)
            tg = [o for o in pg.eval_on_selector_all(f'#pca-{b1}-target option', 'els => els.map(o => [o.value, o.textContent])') if o[0] and not o[0].startswith('__')]
            pg.select_option(f'#pca-{b1}-target', tg[0][0]); pg.wait_for_timeout(300)
            labs_b = pg.eval_on_selector_all('#view .pca-trips .pca-who-lab', 'els => els.map(e => e.textContent)')
            for want in (f'Is being escorted by {bl[0][1]}', f'{bl[0][1]} removes', f'from {tg[0][1]}', f'{bl[0][1]} removes other injuries not listed from {tg[0][1]}'):
                if want not in labs_b: out.append(f'Fit Bionics: missing {want!r} in {labs_b}')
            first = pg.evaluate(f"() => {{ const l = document.getElementById('pca-{b1}-target').closest('.pca-line'); return l.firstElementChild.contains(document.getElementById('pca-{b1}-target')); }}")
            if not first: out.append('Fit Bionics: the fighter dropdown is not first on its line')
        if k == 'chop':
            c1 = pg.evaluate("() => cur().actions.find(a => a.kind === 'chop').id")
            vs = [o for o in pg.eval_on_selector_all(f'#pca-{c1}-fighter option', 'els => els.map(o => [o.value, o.textContent])') if o[0]]
            if vs:
                pg.select_option(f'#pca-{c1}-fighter', vs[0][0]); pg.wait_for_timeout(300)
                labs_c = pg.eval_on_selector_all('#view .pca-trips .pca-who-lab', 'els => els.map(e => e.textContent)')
                for want in (f'{vs[0][1]} has', 'repaired', f'{vs[0][1]} has other damage not listed repaired'):
                    if want not in labs_c: out.append(f'Chop Shop: missing {want!r} in {labs_c}')
            else: out.append('Chop Shop: no vehicle to pick in this gang')
        pg.click('#view .pca-trips [data-act=pcDelKind]'); pg.wait_for_timeout(300)
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.click('#view .toolbar [data-act=pcAdd][data-id="medical"]'); pg.wait_for_timeout(300)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out


def t_pc_recruits():
    """A fighter or Champion recruited during a post-cycle (Trading Post or a Territory's recruit) can't perform a Post-cycle
    Action in that post-cycle: not offered for any action, left out of "Everyone else trains", and warned about if already
    picked. In another post-cycle they can act."""
    out = []
    pg = page('claude')
    pc = pg.evaluate("Object.keys(S.battles).find(id => isPC(S.battles[id]))")
    pg.evaluate("id => { S.sel = id; render(); const b = cur(); b.actions = []; touch(b); render(); }", pc); pg.wait_for_timeout(300)
    pg.click('#view .toolbar [data-act=pcAdd][data-id="trade"]'); pg.wait_for_timeout(300)
    aid = pg.evaluate("() => cur().actions[0].id")
    pg.click(f'#view [data-act=pcLine][data-id="{aid}"][data-type="recruit"]'); pg.wait_for_timeout(300)
    lid = pg.evaluate("() => cur().actions[0].lines[0].id")
    pg.fill(f'#pctl-{aid}-{lid}-name', 'Fresh Blood'); pg.press(f'#pctl-{aid}-{lid}-name', 'Tab'); pg.wait_for_timeout(600)
    pg.select_option(f'#pctl-{aid}-{lid}-role', 'champion'); pg.wait_for_timeout(300)
    pg.click(f'#view [data-act=pcRecruit][data-line="{lid}"]'); pg.wait_for_timeout(400)
    fid = pg.evaluate("() => cur().actions[0].lines[0].added")
    if not fid or not pg.evaluate(f"() => !!FIDX['{fid}']"): out.append('recruit not added'); close(pg); return out
    if pg.evaluate(f"() => FIDX['{fid}'].role") != 'champion': out.append('recruit is not a Champion')
    opts_ = lambda sel: pg.eval_on_selector_all(sel + ' option', 'els => els.map(o => o.value)')
    if fid in opts_(f'#pca-{aid}-fighter'): out.append('offered for the Trading Post visit')
    for k in ('work', 'medical', 'tactics', 'bionics'):
        pg.click(f'#view .toolbar [data-act=pcAdd][data-id="{k}"]'); pg.wait_for_timeout(250)
        kid = pg.evaluate(f"() => cur().actions.find(a => a.kind === '{k}').id")
        if fid in opts_(f'#pca-{kid}-fighter'): out.append(f'offered for {k}')
    if pg.query_selector('#view [data-act=pcTrainAll]'):
        pg.click('#view [data-act=pcTrainAll]'); pg.wait_for_timeout(300)
    if fid in pg.evaluate("() => cur().actions.flatMap(a => pcWho(a))"): out.append('"Everyone else trains" took the recruit')
    # picked anyway (older data): a warning
    pg.evaluate(f"() => {{ const b = cur(); b.actions.find(a => a.kind === 'work').fighter = '{fid}'; touch(b); render(); }}"); pg.wait_for_timeout(300)
    w = pg.evaluate("() => [...document.querySelectorAll('#view .pca-warn')].map(e => e.textContent).join(' | ')")
    if 'Fresh Blood joined the gang during this post-cycle' not in w: out.append(f'no warning: {w!r}')
    # another post-cycle: free to act
    other = pg.evaluate(f"() => Object.keys(S.battles).find(id => isPC(S.battles[id]) && id !== '{pc}')")
    if other and pg.evaluate(f"() => pcRecruits(pcView(S.battles['{other}'], FIDX['{fid}'].gang)).has('{fid}')"): out.append('blocked in another post-cycle too')
    out += pg.errors; close(pg)
    return out


def t_rules_advance():
    """Rules reference: an "Advance Models" card with the Post-cycle rules for advancing, the Model Ranks (titles spanning their
    XP rows), the 2D6 Advancement table with its credit increases, and the Maximum Characteristics; it can be picked on its own."""
    out = []
    pg = page('claude')
    pg.click('[data-tab="rules"]'); pg.wait_for_timeout(300)
    sec = pg.query_selector('.rules section.adv-rules')
    if not sec: out.append('no Advance Models card'); close(pg); return out
    got = pg.evaluate("""() => { const s = document.querySelector('.rules section.adv-rules');
      return { h: s.querySelector('h2').textContent, ranks: [...s.querySelectorAll('.adv-ranks tbody tr')].map(r => r.firstElementChild.textContent),
        titles: [...s.querySelectorAll('.adv-ranks td[rowspan]')].map(t => [t.textContent, +t.rowSpan]),
        adv: [...s.querySelectorAll('.adv-table tbody tr')].map(r => [...r.cells].map(c => c.textContent)),
        max: [...s.querySelectorAll('.adv-max td')].map(c => c.textContent), text: s.textContent }; }""")
    if got['h'] != 'Advance Models': out.append(f"heading {got['h']!r}")
    if len(got['ranks']) != 21 or got['ranks'][0] != '1–3' or got['ranks'][-1] != '229+': out.append(f"ranks {got['ranks']}")
    if got['titles'] != [['Rookie', 4], ['Gang Member', 4], ['Gang Exemplar', 4], ['Gang Hero', 4], ['Gang Legend', 4], ['Legend of the Underhive', 1]]: out.append(f"titles {got['titles']}")
    if len(got['adv']) != 9 or got['adv'][0] != ['2', '+1 Leadership, +1 Intelligence or generate a random Primary skill', '+5 credits'] or got['adv'][-1] != ['12', 'Select any skill', '+30 credits']: out.append(f"advancement table {got['adv'][:1]}…{got['adv'][-1:]}")
    if got['max'][1:] != ['12"', '2+', '2+', '10', '10', '10', '10', '10', '3+', '10', '10', '10', '10']: out.append(f"maximums {got['max']}")
    for bit in ('starting XP does not generate Advancements', 'Vehicles & Improving Characteristics', 'Unable to Gain an Advancement', 'If an Advancement roll for a model is a 12'):
        if bit not in got['text']: out.append(f'missing text: {bit}')
    pg.select_option('#rules-pick', 'Advance Models'); pg.wait_for_timeout(200)
    shown = pg.evaluate("() => [...document.querySelectorAll('.rules section.block')].filter(s => !s.hidden).map(s => s.querySelector('h2').textContent)")
    if shown != ['Advance Models']: out.append(f'picked on its own: {shown}')
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.wait_for_timeout(200)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out

def t_npc_card():
    """NPCs tab: an NPC fighter whose type has a stat profile (the Corpse Horror) is shown as a Munda Manager style character
    card in place of its table row (stat line with the terracotta Ld-Int block, weapon table, Skills and Special Rules), with
    skill and trait hover cards; name, role, status and note stay editable beside it; player gangs keep their rows."""
    import copy
    out = []
    data = copy.deepcopy(DATA)
    data['gangs']['g-mon'] = {'id': 'g-mon', 'name': 'Monsters', 'short': 'Monsters', 'npc': True, 'color': '#556b2f', 'type': 'NPC', 'player': '-', 'order': 9,
                              'fighters': [{'id': 'g-mon-ch', 'name': 'The Corpse Horror', 'type': 'Corpse Horror', 'role': 'brute', 'status': 'active', 'note': ''}]}
    pg = page('local', data=data)
    pg.click('[data-tab="npcs"]'); pg.wait_for_timeout(200)
    pg.click('[data-act="gangView"][data-id="g-mon"]'); pg.wait_for_timeout(200)
    c = pg.query_selector('#view .fcard')
    if not c: out.append('no character card'); close(pg); return out
    got = pg.evaluate("""() => { const c = document.querySelector('#view .fcard'), cs = e => getComputedStyle(e);
      return { name: c.querySelector('.fc-name').textContent, sub: c.querySelector('.fc-sub').textContent,
        td: [...c.querySelectorAll('.fc-stats td')].map(e => e.textContent), ld: cs(c.querySelector('td.fc-ld')).backgroundColor,
        wpn: [...c.querySelectorAll('.fc-wpn tbody td')].map(e => e.textContent), trait: !!c.querySelector('.fc-wpn .eq-trait[data-trait="Melee"]'),
        skills: [...c.querySelectorAll('.fc-extra .eq-skill')].map(e => e.dataset.skill), head: !!c.closest('table.ftable').querySelector(':scope > thead') }; }""")
    want = {'name': 'The Corpse Horror', 'sub': 'Corpse Horror (Brute)', 'td': ['4"', '4+', '6+', '7', '6', '8', '3', '4', '4+', '12', '8', '10', '12', '-'],
            'ld': 'rgb(227, 203, 194)', 'wpn': ['Monstrous appendages', 'E', '-', 'S', '-3', '2', 'Melee'], 'trait': True, 'skills': ['Nerves of Steel', 'Spring Up'], 'head': False}
    for k, v in want.items():
        if got.get(k) != v: out.append(f'{k}: {got.get(k)!r} (want {v!r})')
    pg.hover('#view .fcard .eq-skill[data-skill="Spring Up"]'); pg.wait_for_timeout(250)
    if pg.evaluate("() => document.querySelector('#eq-tip .eq-tip-name')?.textContent") != 'Spring Up': out.append('no skill hover card')
    for sel in ('#f-g-mon-ch-name', '#f-g-mon-ch-role', '#f-g-mon-ch-status', '#f-g-mon-ch-note'):
        if not pg.query_selector('#view .fc-ctrl ' + sel): out.append(f'{sel} missing beside the card')
    pg.fill('#f-g-mon-ch-name', 'Old Rotgut'); pg.press('#f-g-mon-ch-name', 'Tab'); pg.wait_for_timeout(300)
    if pg.evaluate("() => document.querySelector('#view .fcard .fc-name')?.textContent") != 'Old Rotgut': out.append('card name does not follow a rename')
    pg.click('[data-act="gangView"][data-id="escher"]'); pg.wait_for_timeout(200)
    if pg.query_selector('#view .fcard') or not pg.query_selector('#view table.ftable thead'): out.append('an NPC side with no profiles lost its table')
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.click('[data-tab="npcs"]'); pg.wait_for_timeout(300)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out



def t_munda_sheets():
    """30 Dec 2026 Munda Manager rosters: every fighter gets a full sheet (profile, weapons, wargear, skills, rules) shown as a
    character card on Gangs & fighters, with Munda XP dated the gang's Last Updated day, roster injuries, and the gangs' rating,
    reputation, credits and wealth. Fighters missing from the log are added; dead ones and placeholder entries are left out."""
    out = []
    pg = page('claude')
    got = pg.evaluate("""() => { const F = (g, n) => S.gangs[g].fighters.find(f => f.name === n), ids = g => S.gangs[g].fighters.map(f => f.name);
      const h = F('kyn', 'Hypertrophus'), lg = F('kyn', 'Le Graise'), th = F('delaque', "Run'N'Gun Thomson");
      return { kyn: [S.gangs.kyn.rosterSynced, S.gangs.kyn.rating, S.gangs.kyn.rep, S.gangs.kyn.credits, S.gangs.kyn.wealth],
        h: [h.sheet.stats.WS, h.sheet.stats.BS, h.sheet.credits, h.sheet.weapons[0][0], h.sheet.weapons[0][6], h.sheet.wargear, h.sheet.skills, h.mundaXp, h.mundaDate, h.injuries],
        lg: [!!lg.sheet.recovery, lg.sheet.stats, lg.mundaXp, lg.mundaDate], th: th.injuries,
        rup: !!F('gsc', 'Rupturis').sheet, bil: ids('kyn').includes('BILKLUMP'),
        added: [['fangs', 'Miriam'], ['gsc', 'Esuriens'], ['gsc', 'Seismos']].map(([g, n]) => { const f = F(g, n); return f && [f.role, f.type, f.mundaXp]; }),
        order: ids('gsc').indexOf('Seismos') === ids('gsc').indexOf('Esuriens') + 1,
        veh: F('delaque', 'The ShoptyQuick - Ft. Senior').sheet, applied: (S.territories._meta.applied || []).includes('2026-12-30-munda-rosters') }; }""")
    if got['kyn'] != ['2026-12-30', 1660, 3, 175, 1835]: out.append(f"Kyn gang numbers {got['kyn']}")
    if got['h'] != ['4+', '2+', '205', 'Ironhead heavy stubber', ['Heavy', 'Rapid Fire (2)', 'Reliable'], ['Las-projector'], ['Bulging Biceps', 'Inspiring'], 44, '2026-12-18', ['Bitter Enmity (Sand Fish Cult)']]: out.append(f"Hypertrophus {got['h']}")
    if got['lg'][0] is not True or got['lg'][1] is not None or got['lg'][3] == '2026-12-18': out.append(f"Le Graise (in Recovery) {got['lg']}")
    if got['th'] != ['Hobbled', 'Bitter Enmity (Voice of the Star Father)']: out.append(f"Thomson injuries {got['th']}")
    if got['rup']: out.append('dead Rupturis got a sheet')
    if got['bil']: out.append('placeholder BILKLUMP was added')
    if got['added'] != [['champion', 'Archeotek (Champion, Loner)', 49], ['hired', 'Slopper (Hanger-on, Support)', 13], ['champion', 'Hybrid Acolyte (Champion)', 39]]: out.append(f"added {got['added']}")
    if not got['order']: out.append('new fighters not in roster order')
    if not got['veh'] or not got['veh'].get('noProfile') or got['veh']['weapons'][0][0] != 'Archeotech pistol': out.append(f"vehicle placeholder sheet {got['veh']}")
    if not got['applied']: out.append('patch not recorded as applied')
    pg.click('[data-tab="gangs"]'); pg.wait_for_timeout(200)
    pg.click('[data-act="gangView"][data-id="gsc"]'); pg.wait_for_timeout(300)
    ui = pg.evaluate("""() => { const card = n => [...document.querySelectorAll('#view .fcard')].find(c => c.querySelector('.fc-name').textContent === n);
      const r = card('Renascor'), live = S.gangs.gsc.fighters.filter(f => !inGraveyard(f)).length;
      return { cards: document.querySelectorAll('#view .gang-cards > section.block:first-child .fcard').length, live,
        stats: [...r.querySelectorAll('.fc-stats td')].map(e => e.textContent), cr: r.querySelector('.fc-cost b').textContent,
        rend: !!r.querySelector('.fc-wpn .eq-trait[data-trait="Rending (6+)"]'), dl: [...r.querySelectorAll('.fc-extra dt')].map(e => e.textContent),
        inj: [...r.querySelectorAll('.fc-extra .fc-inj')].map(e => e.textContent), mx: document.querySelector('#mx-gsc-gofftrug')?.value,
        multi: [...card('Araneum').querySelectorAll('.fc-wpn tbody tr')].map(t => t.className + ':' + t.cells[0].textContent),
        gy: !!document.querySelector('#view .graveyard table.ftable thead') }; }""")
    if ui['cards'] != ui['live']: out.append(f"{ui['cards']} cards for {ui['live']} fighters")
    if ui['stats'] != ['5"', '3+', '2+', '4', '3', '3', '4', '2', '5+', '9', '8', '8', '7', '72']: out.append(f"Renascor stat line {ui['stats']}")
    if ui['cr'] != '460': out.append(f"credits {ui['cr']}")
    if not ui['rend']: out.append('no trait hover card on the weapon')
    if ui['dl'] != ['Wargear', 'Skills', 'Special Rules', 'Lasting Injuries']: out.append(f"card rows {ui['dl']}")
    if ui['inj'] != ['Horrid Scars']: out.append(f"card injuries {ui['inj']}")
    if ui['mx'] != '72': out.append(f"Munda XP box {ui['mx']}")
    if ui['multi'][:3] != ['fc-multi:Shotgun', 'fc-mode:- scatter ammo', 'fc-mode:- solid ammo']: out.append(f"multi-profile weapon {ui['multi']}")
    if not ui['gy']: out.append('Graveyard lost its table')
    pg.hover('#view .fcard .eq-skill[data-skill="Inspiring"]'); pg.wait_for_timeout(250)
    if pg.evaluate("() => document.querySelector('#eq-tip .eq-tip-name')?.textContent") != 'Inspiring': out.append('no skill hover card')
    pg.click('[data-act="gangView"][data-id="kyn"]'); pg.wait_for_timeout(300)
    why = pg.evaluate("() => [...document.querySelectorAll('#view .fcard')].map(c => [c.querySelector('.fc-name').textContent, c.querySelector('.fc-why')?.textContent || ''])")
    w = dict(why)
    if 'In Recovery' not in w.get('Le Graise', ''): out.append(f"Le Graise card {w.get('Le Graise')!r}")
    if "isn't on the last Munda Manager roster" not in w.get('Crew', ''): out.append(f"Crew card {w.get('Crew')!r}")
    pg.fill('#f-kyn-hypertrophus-name', 'Hyper'); pg.press('#f-kyn-hypertrophus-name', 'Tab'); pg.wait_for_timeout(300)
    if 'Hyper' not in pg.evaluate("() => [...document.querySelectorAll('#view .fcard .fc-name')].map(e => e.textContent)"): out.append('card name does not follow a rename')
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.wait_for_timeout(300)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out


def t_card_hovers():
    """Character cards: a beast's card lines up under its owner's, joined by a solid line, and says "(Owner: X)"; lasting
    injuries are plain red names (no tag border) with a hover card of the injury's rules and when and how it was got; wargear
    and special rules have hover cards too. Ilse, the crew of the Cargo-Hoover X286, takes its sheet."""
    out = []
    pg = page('claude')
    pg.click('[data-tab="gangs"]'); pg.wait_for_timeout(200)
    pg.click('[data-act="gangView"][data-id="gsc"]'); pg.wait_for_timeout(300)
    got = pg.evaluate("""() => { const rows = [...document.querySelectorAll('#view tr.fc-row')], a = rows[0].querySelector('.fcard'), b = rows[1].querySelector('.fcard');
      const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect(), ln = getComputedStyle(b, '::before'), inj = a.querySelector('.fc-inj'), cs = getComputedStyle(inj);
      return { left: [ra.left, rb.left], gap: rb.top - ra.bottom, line: [ln.borderLeftStyle, parseFloat(ln.height)], mid: rb.left + 1.6 + parseFloat(ln.left) + 1.5 - (rb.left + rb.width / 2), widths: [ra.width, rb.width], t: b.querySelector('.fc-name').textContent,
        inj: [inj.textContent, cs.color, cs.borderTopStyle, inj.closest('dd').getBoundingClientRect().top - inj.closest('dd').previousElementSibling.getBoundingClientRect().top] }; }""")
    if abs(got['left'][0] - got['left'][1]) > 0.5: out.append(f"beast card not under its owner {got['left']}")
    if got['line'][0] != 'solid' or abs(got['line'][1] - got['gap']) > 1.5: out.append(f"no solid line joining the cards {got['line']} gap {got['gap']}")
    if abs(got['mid']) > 2 or abs(got['widths'][0] - got['widths'][1]) > 0.5: out.append(f"joining line not in the middle of the cards ({got['mid']:.1f}px off, widths {got['widths']})")
    if got['t'] != 'Renmiliar (Owner: Renascor)': out.append(f"beast title {got['t']!r}")
    if got['inj'][:3] != ['Horrid Scars', 'rgb(179, 53, 42)', 'none'] or abs(got['inj'][3]) > 1: out.append(f"lasting injury style {got['inj']}")
    def tip(sel):
        pg.mouse.move(1, 1); pg.query_selector('#view ' + sel).scroll_into_view_if_needed(); pg.wait_for_timeout(150)
        pg.hover('#view ' + sel); pg.wait_for_timeout(250)
        return pg.evaluate("() => document.querySelector('#eq-tip:not([hidden])')?.innerText || ''")
    t = tip('.fc-gear[data-gear="Hazard suit"]')
    if 'immune to the Blaze' not in t: out.append(f'wargear hover {t[:80]!r}')
    t = tip('.fc-rule[data-rule="Fearsome"]')
    if 'Fearsome Condition' not in t: out.append(f'special rule hover {t[:80]!r}')
    t = tip('.fc-rule[data-rule^="Long las"]')
    if 'Long las has the Toxin (3+) trait' not in t: out.append(f'weapon-trait rule hover {t[:120]!r}')
    t = tip('.fc-rule[data-rule="Transport Area"]')
    if "isn't in the log yet" not in t: out.append(f'unknown rule hover {t[:80]!r}')
    t = tip('.fc-rule[data-rule="Extra Arm"]')
    if 'Braced Shot action as a Single action' not in t or 'Clawed arm' not in t or 'Rending (6+)' not in t: out.append(f'Extra Arm hover {t[:120]!r}')
    t = tip('.fc-rule[data-rule="Early Gen Hybrid"]')
    if not t.startswith('Early Generation Hybrid') or 'benefits from the Extra Arm rule' not in t or 'four weapons' not in t: out.append(f'Early Gen Hybrid hover {t[:120]!r}')
    t = tip('.fc-rule[data-rule^="Leash Range"]')
    if '3" Leash range' not in t or 'Panicked' not in t: out.append(f'Leash Range hover {t[:120]!r}')
    t = tip('.fc-rule[data-rule="Omen of Fortune"]')
    if '4+ Invulnerable save' not in t: out.append(f'Omen of Fortune hover {t[:120]!r}')
    if pg.query_selector('#view .fc-gear[data-gear="Psychic Familiar"]'): out.append('a pet listed as wargear has a hover card')
    t = tip('.fc-gear[data-gear="Photo-goggles"]')
    if 'Visibility' not in t: out.append(f'Photo-goggles hover {t[:80]!r}')
    pg.click('[data-act="gangView"][data-id="delaque"]'); pg.wait_for_timeout(300)
    t = tip('.fc-inj[data-inj="delaque-thomson|0"]')
    if not t.startswith('Bitter Enmity (Voice of the Star Father)') or 'Hatred' not in t or 'Turf War at Mess Shack, 25 Oct 2026: Out of Action by Squalus (Fight)' not in t or 'Lasting injury roll 13' not in t: out.append(f'injury hover {t!r}')
    t = tip('.fc-inj[data-inj="delaque-thomson|1"]')
    if 'No battle in the log gives it' not in t: out.append(f'roster-only injury hover {t!r}')
    pg.click('[data-act="gangView"][data-id="gsc"]'); pg.wait_for_timeout(300)
    pg.fill('#f-gsc-gofftrugs-psychic-familiar-name', 'Renny'); pg.press('#f-gsc-gofftrugs-psychic-familiar-name', 'Tab'); pg.wait_for_timeout(300)
    t = pg.evaluate("() => [...document.querySelectorAll('#view .fc-name')].map(e => e.textContent).find(x => x.startsWith('Renny'))")
    if t != 'Renny (Owner: Renascor)': out.append(f'rename lost the owner {t!r}')
    pg.click('[data-act="gangView"][data-id="fangs"]'); pg.wait_for_timeout(300)
    t = tip('.fc-gear[data-gear="Infra-sight"]')
    if 'Smoke trait' not in t: out.append(f'Infra-sight hover {t[:80]!r}')
    pg.click('[data-act="gangView"][data-id="kyn"]'); pg.wait_for_timeout(300)
    t = tip('.fc-rule[data-rule="Seize the Prize"]')
    if 'Claim Jump' not in t or '5+' not in t: out.append(f'Seize the Prize hover {t[:120]!r}')
    t = tip('.fc-gear[data-gear="Las-projector"]')
    if "within the weapon's Short Range" not in t: out.append(f'Las-projector hover {t[:80]!r}')
    pg.click('[data-tab="equipment"]'); pg.wait_for_timeout(300); pg.click('[data-act=eqView][data-id=tp]'); pg.wait_for_timeout(300)
    acc = pg.evaluate("""() => { const s = document.querySelector('#eq-accessories'); return s && { src: s.querySelector('.rule-src')?.textContent, rule: s.querySelector('.eq-rule')?.textContent,
      items: [...s.querySelectorAll('.eq-item')].map(i => i.querySelector('.eq-item-head').textContent.replace(/\\s+/g, ' ').trim()), restr: [...s.querySelectorAll('.eq-restr-line')].map(e => e.textContent), jump: !!document.querySelector('.eq-jtab [data-id=eq-accessories]') }; }""")
    want = ['Focusing crystal25 creditsTP 1', 'Hotshot las pack25 creditsTP 1', 'Infra-sight10 creditsTP 0', 'Las-projector20 creditsTP 1', 'Mono-sight20 creditsTP 0', 'Suspensors40 creditsTP 0', 'Telescopic sight20 creditsTP 1']
    if not acc or acc['src'] != 'Core Rulebook (2026), p161' or acc['rule'] != 'Each weapon may only have one weapon accessory attached.' or acc['items'] != want or acc['restr'] != ['Las Weapons Only', 'Las Weapons Only', 'Weapons Marked With * Only'] or not acc['jump']: out.append(f'Trading Post accessories {acc}')
    if not pg.evaluate("() => buyOptions('fangs', 'tp').some(o => o.item === 'focusing-crystal' && o.credits === 25 && o.tp === 1)"): out.append('accessories not buyable at the Trading Post')
    il = pg.evaluate("() => { const fs = S.gangs.fangs.fighters, i = fs.find(f => f.name === 'Ilse'); return [i.vehicle, i.type, i.sheet?.stats?.T, i.mundaXp, fs.some(f => f.name === 'Cargo-Hoover X286')]; }")
    if il != ['Cargo-Hoover X286', 'Guild of Coin Ridgehauler (Wheeled)', '8', 13, False]: out.append(f'Ilse {il}')
    out += pg.errors; close(pg)
    return out


def t_conditions():
    """Rules reference: a "Conditions" card (Core Rulebook 2026 p48-49) with every Condition and the Insanity table; hover cards
    that name a Condition (the Fearsome skill or special rule, Horrid Scars, Bitter Enmity's Hatred (X)) add its rules."""
    out = []
    pg = page('claude')
    pg.click('[data-tab="rules"]'); pg.wait_for_timeout(300)
    got = pg.evaluate("""() => { const s = [...document.querySelectorAll('.rules section.block')].find(x => x.querySelector('h2')?.textContent === 'Conditions');
      return s && { src: s.querySelector('.rule-src').textContent, h3: [...s.querySelectorAll('h3')].map(h => h.textContent),
        ins: [...s.querySelectorAll('.cond-insanity tbody tr')].map(r => r.cells[0].textContent + ' ' + r.cells[1].textContent), fear: s.textContent.includes("set the attacking model's WS to 6+") }; }""")
    if not got: out.append('no Conditions card'); close(pg); return out
    if got['src'] != 'Source: Core Rulebook (2026), p48-49': out.append(f"source {got['src']}")
    if got['h3'] != ['Fearsome', 'Frenzy', 'Hatred (X)', 'Injured/Damaged', 'Intoxicated', 'Terrifying', 'Webbed', 'Insanity', 'Insanity Table']: out.append(f"headings {got['h3']}")
    if len(got['ins']) != 6 or got['ins'][0] != '1 "You\'ll never take me alive!"' or got['ins'][5] != '6 "Hide!"': out.append(f"Insanity table {got['ins']}")
    if not got['fear']: out.append('Fearsome text missing')
    pg.select_option('#rules-pick', 'Conditions'); pg.wait_for_timeout(200)
    if pg.evaluate("() => [...document.querySelectorAll('.rules section.block')].filter(s => !s.hidden).map(s => s.querySelector('h2').textContent)") != ['Conditions']: out.append('not pickable on its own')
    def tip(sel):
        pg.mouse.move(1, 1); pg.query_selector('#view ' + sel).scroll_into_view_if_needed(); pg.wait_for_timeout(150)
        pg.hover('#view ' + sel); pg.wait_for_timeout(250)
        return pg.evaluate("() => document.querySelector('#eq-tip:not([hidden])')?.innerText || ''")
    pg.click('[data-tab="gangs"]'); pg.wait_for_timeout(200); pg.click('[data-act="gangView"][data-id="gsc"]'); pg.wait_for_timeout(300)
    t = tip('.fc-rule[data-rule="Fearsome"]')
    if "Fearsome Condition: If a model subject" not in t or 'WS to 6+' not in t: out.append(f'Fearsome hover {t!r}')
    t = tip('.fc-inj[data-inj="gsc-gofftrug|0"]')
    if not t.startswith('Horrid Scars') or 'WS to 6+' not in t: out.append(f'Horrid Scars hover {t!r}')
    pg.click('[data-act="gangView"][data-id="delaque"]'); pg.wait_for_timeout(300)
    t = tip('.fc-inj[data-inj="delaque-thomson|0"]')
    if 'Hatred (X) Condition: When a model' not in t or 're-roll any failed Hit rolls' not in t: out.append(f'Bitter Enmity hover {t!r}')
    pg.set_viewport_size({'width': 390, 'height': 800}); pg.click('[data-tab="rules"]'); pg.wait_for_timeout(300)
    if pg.evaluate('document.documentElement.scrollWidth') > 390: out.append('overflows a phone')
    out += pg.errors; close(pg)
    return out


def t_roster_resync():
    """Live site, 30 Dec 2026: the roster update was recorded as done but its gang saves never arrived. On the next load the
    gangs that aren't on the 30 Dec rosters are synced anyway (and saved); Ilse, crew of the Cargo-Hoover X286, takes its
    sheet; once everything is synced, loading again changes nothing."""
    import copy
    out = []
    data = copy.deepcopy(DATA)
    ids = ['2026-12-30-munda-rosters', '2026-12-30-ilse-cargo-hoover']
    data['territories'].setdefault('_meta', {'id': '_meta'})
    for holder in (data['territories']['_meta'], data.setdefault('config', {})):
        holder['applied'] = list(dict.fromkeys((holder.get('applied') or []) + ids))
    il = next(f for f in data['gangs']['fangs']['fighters'] if f['name'] == 'Ilse')
    il.update({'vehicle': 'Cargo-Hoover X286', 'type': 'Guild of Coin Ridgehauler (Wheeled)'})
    pg = page('hosted', data=data); pg.wait_for_timeout(3500)
    got = pg.evaluate("""() => ({ synced: ['kyn', 'delaque', 'fangs', 'gsc'].map(g => S.gangs[g].rosterSynced),
      sheets: ['kyn', 'delaque', 'fangs', 'gsc'].map(g => S.gangs[g].fighters.filter(f => f.sheet).length),
      stored: ['kyn', 'delaque', 'fangs', 'gsc'].map(g => (window.__store['gangs/' + g]?.fighters || []).filter(f => f.sheet).length),
      ilse: (f => [f.type, f.sheet?.stats?.T, f.mundaXp])(S.gangs.fangs.fighters.find(f => f.name === 'Ilse')),
      cargo: S.gangs.fangs.fighters.filter(f => /cargo/i.test(f.name)).length, again: applyRosterPatches() })""")
    if got['synced'] != ['2026-12-30'] * 4: out.append(f"gangs not synced {got['synced']}")
    if got['sheets'] != [11, 13, 11, 14] and min(got['sheets']) < 10: out.append(f"sheets {got['sheets']}")
    if got['stored'] != got['sheets']: out.append(f"sheets not saved to the database {got['stored']} vs {got['sheets']}")
    if got['ilse'] != ['Guild of Coin Ridgehauler (Wheeled)', '8', 13]: out.append(f"Ilse {got['ilse']}")
    if got['cargo']: out.append('a separate Cargo-Hoover fighter was added')
    if got['again']: out.append('a second run still changes things')
    out += pg.errors; close(pg)
    return out

TESTS = {'syntax': t_syntax, 'roster-resync': t_roster_resync, 'conditions': t_conditions, 'card-hovers': t_card_hovers, 'munda-sheets': t_munda_sheets, 'npc-card': t_npc_card, 'rules-advance': t_rules_advance, 'pc-recruits': t_pc_recruits, 'pc-trips': t_pc_trips, 'pc-once': t_pc_once, 'eq-filters': t_eq_filters, 'sidejob-notdone': t_sidejob_notdone, 'report-prio-rounds': t_report_prio_rounds, 'test-actions': t_test_actions, 'rewards-part': t_rewards_part, 'prio-last': t_prio_last, 'equipment': t_equipment, 'every-view': t_every_view, 'injection': t_injection,
         'typing-during-save': t_typing_during_save, 'two-editors': t_two_editors, 'critical-injury': t_critical_injury,
         'map-setup': t_map_setup, 'missing-gang': t_missing_gang, 'log-record-purchases': t_log_record_purchases, 'laptop-build': t_laptop_build,
         'change-back': t_change_back, 'restore-point': t_restore_point, 'munda-same-day': t_munda_same_day,
         'failed-save': t_failed_save, 'report-text': t_report_text, 'every-button': t_every_button, 'every-field': t_every_field,
         'reconnect': t_reconnect, 'save-error-codes': t_save_error_codes, 'redraw-speed': t_redraw_speed,
         'status-while-saving': t_status_while_saving,
         'odd-records': t_odd_records, 'activity-owner': t_activity_owner,
         'messages': t_messages, 'panels-keyboard': t_panels_keyboard,
         'print-feedback': t_print_feedback, 'message-size': t_message_size, 'sign-out': t_sign_out,
         'claude-no-db': t_claude_no_db, 'no-access': t_no_access, 'tab-keys': t_tab_keys,
         'firestore-restart': t_firestore_restart, 'old-safari-restore': t_old_safari_restore,
         'stale-browser-copy': t_stale_browser_copy, 'random-edits': t_random_edits,
         'lease-clock': t_lease_clock, 'contrast': t_contrast,
         'custom-sequence': t_custom_sequence, 'objectives-objects': t_objectives_objects, 'action-groups': t_action_groups,
         'taking-part': t_taking_part, 'coup-de-grace': t_coup_de_grace, 'log-buttons': t_log_buttons,
         'avail-note-spacing': t_avail_note_spacing, 'unavailable-chips': t_unavailable_chips,
         'history-out': t_history_out, 'wounded': t_wounded, 'medicate-recovery': t_medicate_recovery,
         'medicate-targets': t_medicate_targets, 'priority-picker': t_priority_picker,
         'beasts-go-with-owner': t_beasts_go_with_owner, 'gang-tactics': t_gang_tactics, 'gang-box-player': t_gang_box_player, 'location-icons': t_location_icons, 'xp-log-zero': t_xp_log_zero, 'add-row-fresh': t_add_row_fresh, 'themselves-aligned': t_themselves_aligned, 'xp-box-steady': t_xp_box_steady, 'injury-dice': t_injury_dice, 'ooa-off-table': t_ooa_off_table, 'dice-fields': t_dice_fields, 'dice-2d6': t_dice_2d6, 'prebattle-order': t_prebattle_order, 'select-keys': t_select_keys, 'rolltype-keys': t_rolltype_keys, 'dice-random': t_dice_random, 'treach-groups': t_treach_groups, 'preview-all': t_preview_all, 'treach-66': t_treach_66, 'rules-field': t_rules_field, 'hazards': t_hazards, 'action-results': t_action_results, 'select-all-part': t_select_all_part, 'nerve-test': t_nerve_test, 'prio-multi': t_prio_multi, 'dice-throw': t_dice_throw, 'skills': t_skills, 'weapon-traits': t_weapon_traits}

failed = 0
for name, fn in TESTS.items():
    if ONLY and name not in ONLY:
        continue
    try:
        problems = fn()
    except Exception:
        problems = ['test crashed: ' + traceback.format_exc(limit=3)]
    failed += bool(problems)
    print(('FAIL ' if problems else 'ok   ') + name)
    for p in problems[:15]:
        print('       - ' + p)
BROWSER.close(); PW.stop(); shutil.rmtree(TMP, ignore_errors=True)
print(f'\n{len([n for n in TESTS if not ONLY or n in ONLY]) - failed} passed, {failed} failed')
sys.exit(1 if failed else 0)
