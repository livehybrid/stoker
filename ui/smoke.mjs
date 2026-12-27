/*
 * A smoke test for the built console.
 *
 * It builds the app into one IIFE, loads it into jsdom against a stubbed API,
 * walks every route, and fails on the first React error, unhandled rejection
 * or console.error. That is deliberately a build rather than the sources: the
 * failures worth catching here (a component imported from the wrong path, a
 * prop the library rejects, an undefined read while rendering a table) only
 * appear once it runs.
 *
 * It is a single-file build, not the shipped one. The shipped build is ES
 * modules with per-route code splitting, and jsdom has no module-script
 * support, so it cannot evaluate that entry at all. The trade-off is explicit:
 * this exercises the same code, not the same chunking, and will not catch a
 * broken dynamic import.
 *
 *   npm run smoke
 *
 * It is not a substitute for opening the page. It is the check that stops a
 * broken build reaching someone who then has to open the page to find out.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { JSDOM, VirtualConsole } from 'jsdom';

const here = path.dirname(fileURLToPath(import.meta.url));
const dist = path.join(here, 'dist-smoke');
const bundlePath = path.join(dist, 'smoke-bundle.js');

if (!fs.existsSync(bundlePath)) {
    console.error('no dist-smoke/smoke-bundle.js: run `npm run build:smoke` first');
    process.exit(1);
}
const bundle = fs.readFileSync(bundlePath, 'utf8');
const html = '<!doctype html><html><head></head><body><div id="root"></div></body></html>';

/* ------------------------------------------------------------- fixtures */

const now = '2026-09-09T07:00:00Z';
const USER = { id: 1, username: 'will', role: 'admin', created_at: now };
const TARGET = {
    id: 1,
    name: 'lab-hec',
    hec_url: 'https://splunk.lab:8088/services/collector',
    env_tag: 'lab',
    health_state: 'green',
    default_index: 'main',
    verify_tls: true,
    max_concurrent_gb_day: 250,
    created_at: now,
};
const SPEC = {
    id: 3,
    name: 'steady-2k',
    engine: 'eventgen',
    fleet: 'docker',
    workers: 4,
    target_id: 1,
    pack_id: 5,
    rate_mode: 'eps',
    rate_value: 2000,
    duration_s: 600,
    overrides: {},
    created_at: now,
};
const PACK = {
    id: 5,
    name: 'apache-access',
    repo_id: 2,
    kind: 'eventgen',
    stanza_count: 4,
    // One stanza replays a recording, so a backfill must leave it out.
    replay_stanzas: ['recorded.log'],
    description: 'Apache access logs',
    created_at: now,
    lint_ok: true,
};
const REPO = {
    id: 2,
    url: 'https://github.com/livehybrid/packs',
    head_sha: 'abcdef1234567890',
    last_synced_at: now,
    trusted_code: false,
    created_at: now,
};
const RUN = {
    id: 7,
    spec_id: 3,
    state: 'running',
    degraded: false,
    created_at: now,
    t0: now,
    ended_at: null,
    end_reason: null,
    resolved_sha: 'abcdef1',
    totals_json: {
        events_total: 1200000,
        bytes_total: 900000000,
        hec_2xx: 12000,
        hec_4xx: 2,
        hec_5xx: 0,
        hec_timeouts: 1,
        retries: 3,
    },
};
/*
 * Four metric samples a minute apart: enough for the charts to have something
 * to draw, which is what proves the Splunk chart library loaded, accepted the
 * dataSource and rendered.
 */
const SAMPLES = [0, 60, 120, 180].map((d, i) => ({
    id: i + 1,
    run_id: 7,
    slot: 0,
    ts: new Date(Date.parse(now) + d * 1000).toISOString(),
    eps: 1900 + d,
    bps: 1_400_000 + d * 100,
    lag_s: 2,
    queue_depth: 0,
    rss_mb: 180,
    hec_2xx: 1000 * (i + 1),
    hec_4xx: i,
    hec_5xx: 0,
    hec_timeouts: 0,
}));

const LEASE = {
    id: 11,
    run_id: 7,
    slot: 0,
    state: 'running',
    holder: 'worker-a',
    node: 'node-1',
    restarts: 1,
    assigned_json: { eps: 500 },
};

const TRIGGER = {
    id: 3,
    name: 'ssh-brute-force',
    description: 'Excessive failed SSH logins',
    pack_id: 5,
    pack_name: 'apache-access',
    has_events: false,
    events_count: 0,
    target_id: 1,
    target_name: 'lab-hec',
    overrides: { index: 'sec_demo' },
    options: { count: 1, window_s: null, backdate_s: 0, rewrite_timestamps: true,
               tag_events: true, replacements: [] },
    created_by: 'will',
    created_at: now,
    fire_count: 2,
    last_fire: {
        fire_id: '42377805d0884f1d', trigger_id: 3, trigger: 'ssh-brute-force', ok: false,
        status: 'partial', fired_at: now, fired_by: 'will', events_total: 74, events_sent: 40,
        bytes_sent: 5120, earliest_s: 1788937140, latest_s: 1788937187, duration_ms: 18,
        http_status: 503, error: 'HEC answered HTTP 503: Server is busy (code 9)',
        kind: 'replay', payload: 'apache-access', target_id: 1, target: 'lab-hec',
        index: 'sec_demo', sourcetype: 'linux_secure', source: null, host: null, tagged: true,
        search: 'index="sec_demo" stoker_fire_id::42377805d0884f1d',
    },
};

const ROUTES = {
    '/auth/status': { authenticated: true, setup_needed: false, sso_enabled: false, user: USER },
    '/auth/me': USER,
    '/targets': [TARGET],
    '/specs': [SPEC],
    '/packs': [PACK],
    '/triggers': [TRIGGER],
    '/repos': [REPO],
    '/runs': [RUN],
    '/users': [USER],
    '/fleets': [{ kind: 'docker', available: true, detail: 'local docker' }],
    '/config/source': {
        configured: true, writable: true, kind: 's3', location: 's3://stoker-config/lab',
        object: 'stoker-config.json', error: null, carried: 1,
        last_pull: { at: '2026-10-28T09:00:00Z', ok: true, found: true,
                     created: { targets: 2, repos: 1, specs: 3 }, skipped: 1 },
        last_push: null,
    },
    '/runs/7': {
        ...RUN,
        leases: [LEASE],
        spec_snapshot_json: { engine: 'eventgen', overrides: { index: 'main' } },
    },
    // A backfill run of July: a clone of it carries the range over.
    '/runs/8': {
        ...RUN,
        id: 8,
        leases: [LEASE],
        spec_snapshot_json: {
            engine: 'eventgen', rate_mode: 'eps', rate_value: 200000,
            backfill: { start_s: 1782864000, end_s: 1785542400, resolution_s: null, density_eps: 1666 },
            backfill_plan: { events: 4461148800,
                             request: { window_s: null, start_s: 1782864000, end_s: 1785542400,
                                        cap_eps: 200000, resolution_s: null } },
        },
    },
    '/runs/7/progress': {
        run_id: 7, state: 'running', kind: 'backfill', started_at: now,
        target_eps: 200000, rate_window_s: 300,
        planned_events: 4461148800, done_events: 1200000000, remaining_events: 3261148800,
        fraction: 0.269, recent_eps: 180000, stale: false, eta_s: 18117,
        expected_end: new Date(Date.parse(now) + 18117000).toISOString(),
        target_end: new Date(Date.parse(now) + 16305000).toISOString(),
        series: [0, 60, 120, 180].map((d, i) => ({ ts: Date.parse(now) + d * 1000, done: 300000000 * (i + 1) })),
    },
    '/packs/5/preview': { stanzas: [], sample_lines: {}, lint_status: 'ok', lint_errors: [] },
    '/runs/7/metrics': { samples: SAMPLES },
    '/runs/7/events': { events: [] },
    '/pack-builder/wordlists': [
        { name: 'identities', title: 'Identities', description: 'People', kind: 'table', custom: false,
          columns: ['username', 'email', 'city'], count: 300, sample: ['ada.smith,ada.smith@example.com,Leeds'] },
        { name: 'cities', title: 'Cities', description: 'World cities', kind: 'list', custom: false, count: 150, sample: ['London', 'Paris'] },
        { name: 'usernames', title: 'Usernames', description: 'Accounts', kind: 'list', custom: false, count: 300, sample: ['ada.smith'] },
        { name: 'store_ids', title: 'Store IDs', description: '', kind: 'list', custom: true, count: 3, sample: ['S-001'] },
    ],
    '/pack-builder/pseudonym-key': {
        exists: true, name: 'default', fingerprint: '3fa1c2d9',
        algorithm: 'hmac-sha256-v1', created_at: '2026-10-02T00:00:00Z',
    },
    '/pack-builder/analyse': {
        events: 2,
        event_list: ['user=alice city=London', 'user=bob city=Paris'],
        format: 'lines',
        breaker: null,
        header: null,
        suggestions: [
            {
                id: 'f1_user', field: 'user', kind: 'kv', pattern: '\\buser=([^\\s]+)', enabled: true,
                replacement: { kind: 'pseudonym', widen: null, rotate: false, rewrite_residuals: false },
                why: 'an account identifier rather than a name',
                examples: ['alice', 'bob'], matches: 2,
            },
            {
                id: 'f2_city', field: 'city', kind: 'kv', pattern: '\\bcity=([^\\s]+)', enabled: true,
                replacement: { kind: 'linked', table: 'identities', column: 'city' },
                alternative: { kind: 'list', list: 'cities' }, why: 'found in the cities list; linked to one identities row per event',
                examples: ['London', 'Paris'], matches: 2,
            },
        ],
        highlights: [[[5, 10, 'f1_user'], [16, 22, 'f2_city']], [[5, 8, 'f1_user'], [14, 19, 'f2_city']]],
    },
    '/pack-builder/preview': {
        events: ['user=ada.smith city=Leeds-preview', 'user=bob.jones city=York-preview'],
        warnings: [],
        bytes_per_event: 30,
        highlights: [[[5, 10, 'f1_user']], []],
    },
};

function lookup(url) {
    const route = url.replace(/^\/api/, '').split('?')[0];
    if (route in ROUTES) {
        return ROUTES[route];
    }
    if (/^\/runs\/\d+$/.test(route)) {
        return ROUTES['/runs/7'];
    }
    if (/^\/specs\/\d+$/.test(route)) {
        return SPEC;
    }
    if (route.endsWith('/leases')) {
        return [LEASE];
    }
    if (route.endsWith('/metrics') || route.endsWith('/samples')) {
        return { samples: SAMPLES };
    }
    if (route.endsWith('/events')) {
        return { events: [] };
    }
    return [];
}

/* -------------------------------------------------------------- harness */

const problems = [];

/*
 * jsdom implements no canvas and no layout engine. The chart library touches
 * both, and neither is a defect in the console: nothing here asserts on pixels,
 * and the accelerated canvas render path is off. Everything else still fails
 * the run, so this stays a short, named list rather than a blanket ignore.
 */
const EXPECTED_IN_JSDOM = [
    'Not implemented: HTMLCanvasElement.prototype.getContext',
    'Could not parse CSS stylesheet',
    'Not implemented: window.scrollTo',
];
const expected = (m) => EXPECTED_IN_JSDOM.some((known) => String(m).includes(known));

const virtualConsole = new VirtualConsole();
virtualConsole.on('error', (m) => {
    if (!expected(m)) {
        problems.push(`console.error: ${String(m).slice(0, 300)}`);
    }
});
virtualConsole.on('jsdomError', (e) => {
    if (!expected(e.message)) {
        problems.push(`jsdom: ${e.message.slice(0, 300)}`);
    }
});

const dom = new JSDOM(html, {
    url: 'http://localhost/',
    runScripts: 'outside-only',
    pretendToBeVisual: true,
    virtualConsole,
});
const { window } = dom;

// Pieces of a browser jsdom does not implement but the libraries legitimately use.
window.SVGElement.prototype.getBBox =
    window.SVGElement.prototype.getBBox || (() => ({ x: 0, y: 0, width: 0, height: 0 }));
window.ResizeObserver = class {
    constructor(callback) {
        this.callback = callback;
    }

    observe(target) {
        this.callback([{ target, contentRect: { width: 640, height: 240 } }], this);
    }

    unobserve() {}

    disconnect() {}
};
Object.defineProperty(window.HTMLElement.prototype, 'clientWidth', {
    configurable: true,
    get: () => 640,
});
Object.defineProperty(window.HTMLElement.prototype, 'clientHeight', {
    configurable: true,
    get: () => 240,
});
window.HTMLElement.prototype.getBoundingClientRect = () => ({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 640,
    bottom: 240,
    width: 640,
    height: 240,
});
window.matchMedia = (q) => ({
    matches: false,
    media: q,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
});
window.scrollTo = () => {};
window.HTMLElement.prototype.scrollIntoView = () => {};

window.fetch = async (url) => {
    const body = lookup(String(url));
    return {
        ok: true,
        status: 200,
        statusText: 'OK',
        headers: { get: () => 'application/json' },
        json: async () => body,
        text: async () => JSON.stringify(body),
    };
};

window.addEventListener('error', (e) => problems.push(`window error: ${e.message}`));
window.addEventListener('unhandledrejection', (e) =>
    problems.push(`unhandled rejection: ${e.reason}`)
);

window.eval(bundle);

const settle = (ms = 60) => new Promise((r) => setTimeout(r, ms));

/*
 * Wait for text rather than sleeping for a fixed time. Every page here fetches
 * before it can render anything, and the route chunks are loaded on demand, so
 * a fixed sleep is a race that passes on a quiet machine and fails on a busy
 * one, which is the worst kind of test.
 */
const check = async (label, needle, timeoutMs = 15000) => {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
        if ((window.document.body.textContent || '').includes(needle)) {
            process.stdout.write(`  ok  ${label}\n`);
            return;
        }
        if (Date.now() > deadline) {
            problems.push(`${label}: expected to find ${JSON.stringify(needle)} on the page`);
            return;
        }
        await settle(); // eslint-disable-line no-await-in-loop
    }
};

/** The same wait, for a condition that is not a piece of text. */
const waitFor = async (label, predicate, timeoutMs = 15000) => {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
        if (predicate()) {
            process.stdout.write(`  ok  ${label}\n`);
            return;
        }
        if (Date.now() > deadline) {
            problems.push(`${label}: the condition never became true`);
            return;
        }
        await settle(); // eslint-disable-line no-await-in-loop
    }
};

/** Navigate with the router's own history, as a link click would. */
const go = async (pathname) => {
    window.history.pushState({}, '', pathname);
    window.dispatchEvent(new window.PopStateEvent('popstate'));
    await settle(200);
};

(async () => {
    await settle(600);
    await check('shell', 'Stoker');
    await check('dashboard', 'Dashboard');

    await go('/runs');
    await check('runs', 'steady-2k');
    await check('runs: row lifecycle actions', 'Force stop');

    await go('/specs/new?cloneRun=7');
    await check('clone run: wizard', 'Clone run #7');
    // The backfill card names the replay stanzas a backfill leaves out.
    {
        // The innermost element carrying the switch's label, once the pack has
        // loaded and the card has rendered.
        const findToggle = () =>
            Array.from(window.document.querySelectorAll('*'))
                .filter((n) => (n.textContent || '').includes('Backfill historical data'))
                .pop();
        await waitFor('backfill: the card renders', () => Boolean(findToggle()));
        const toggle = findToggle();
        if (!toggle) {
            problems.push('backfill: no switch to turn a backfill on');
        } else {
            toggle.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
            await check('backfill: replay stanzas are named as left out', 'Left out of a backfill');
            await check('backfill: which ones', 'recorded.log');
        }
    }

    // Leave the wizard first: it prefills once per visit.
    await go('/runs');
    await go('/specs/new?cloneRun=8');
    await check('clone backfill run: settings carried over', 'Carried over from run #8');
    {
        const dates = Array.from(window.document.querySelectorAll('input')).map((i) => i.value);
        if (!dates.includes('2026-07-01') || !dates.includes('2026-08-01')) {
            problems.push(`clone backfill run: range not carried over (saw ${JSON.stringify(dates)})`);
        } else {
            console.log('  ok  clone backfill run: range 2026-07-01 to 2026-08-01');
        }
    }

    await go('/runs/7');
    await check('run detail: totals', 'Events');
    await check('run detail: backfill progress', 'Backfill progress');
    await check('run detail: estimated finish', 'estimated finish');
    await check('run detail: actual rate against target', '90% of the 200,000 target');
    await check('run detail: lease roster', 'worker-a');
    await check('run detail: tabs', 'Spec snapshot');
    await check('run detail: pause action', 'Pause');
    await check('run detail: clone action', 'Clone');

    /*
     * The charts are Splunk Line components, and this is the assertion that
     * they actually drew rather than that a container exists: the series names
     * only appear once the chart library has loaded, taken the dataSource and
     * laid out a legend.
     */
    await waitFor(
        'run detail: charts drew',
        () => window.document.querySelectorAll('svg').length > 0,
        30000
    );
    const svgText = () =>
        Array.from(window.document.querySelectorAll('svg text')).map((t) =>
            (t.textContent || '').trim()
        );
    await waitFor('run detail: chart series', () => svgText().includes('Actual ev/s'));
    await waitFor('run detail: chart overlay axis', () => svgText().includes('Bytes/s'));
    await waitFor('run detail: burn-down drew', () => svgText().includes('Events left'));
    await waitFor('run detail: burn-down projection', () => svgText().includes('Projected at the actual rate'));

    await go('/specs');
    await check('specs', 'steady-2k');
    {
        // Newest first by spec number, and the headers can be sorted.
        const sortable = window.document.querySelectorAll('[aria-sort]').length;
        if (!sortable) problems.push('specs: no sortable column headers');
        else console.log(`  ok  specs: ${sortable} sortable headers`);
        const desc = window.document.querySelector('[aria-sort="descending"]');
        if (!desc || !(desc.textContent || '').includes('#')) {
            problems.push('specs: not sorted by spec number, newest first');
        } else {
            console.log('  ok  specs: sorted by number, newest first');
        }
    }

    await go('/packs');
    await check('packs', 'apache-access');
    await check('packs: builder entry point', 'Build pack from events');
    await check('packs: export entry point', 'Download');
    // The download is a plain link so the browser saves the file; assert the
    // href points at the export endpoint rather than being a no-op button.
    {
        const hrefs = Array.from(window.document.querySelectorAll('a[download]')).map((a) => a.getAttribute('href'));
        if (!hrefs.some((h) => /\/api\/packs\/\d+\/export$/.test(h || ''))) {
            problems.push(`packs: no pack export download link (saw ${JSON.stringify(hrefs)})`);
        } else {
            console.log('  ok  packs: export link href');
        }
    }

    await go('/pack-builder');
    await check('pack builder', 'Build a pack from events');
    // Drive the flow: type events, analyse, see fields + highlights + preview.
    // Splunk's TextArea also renders an aria-hidden "shadow" textarea to size
    // itself; type into the real one.
    const area = Array.from(window.document.querySelectorAll('textarea')).find(
        (t) => t.getAttribute('aria-hidden') !== 'true' && t.tabIndex !== -1
    );
    if (!area) {
        problems.push('pack builder: no events textarea');
    } else {
        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
        setter.call(area, 'user=alice city=London\nuser=bob city=Paris');
        area.dispatchEvent(new window.Event('input', { bubbles: true }));
        await settle(200);
        const analyseButton = Array.from(window.document.querySelectorAll('button')).find(
            (b) => (b.textContent || '').includes('Analyse events')
        );
        if (!analyseButton) {
            problems.push('pack builder: no Analyse button');
        } else {
            analyseButton.click();
            await check('pack builder: fields listed', 'Fields to vary (2 of 2 on)');
            await check('pack builder: pseudonym offered', 'Consistent pseudonym (keyed hash)');
            await check('pack builder: pseudonym notice', 'not anonymisation');
            await check('pack builder: key fingerprint shown', '3fa1c2d9');
            await check('pack builder: linked field', 'Linked: Identities');
            await check('pack builder: split described', 'One event per line.');
            await check('pack builder: custom lists', 'Your word lists (1)');
            await waitFor('pack builder: highlights', () => window.document.querySelectorAll('mark').length >= 2);
            await check('pack builder: live preview', 'city=Leeds-preview', 5000);
        }
    }

    await go('/repos');
    await check('repos', 'livehybrid/packs');

    await go('/triggers');
    await check('triggers', 'ssh-brute-force');
    await check('triggers: last fire outcome', 'partial');
    await check('triggers: new trigger form', 'New trigger');
    await waitFor('triggers: a fire button per trigger', () =>
        Array.from(window.document.querySelectorAll('button')).some(
            (b) => (b.textContent || '').trim() === 'Fire'));

    await go('/targets');
    await check('targets', 'lab-hec');

    await go('/users');
    await check('users', 'will');

    await go('/config');
    await check('config: shared copy location', 's3://stoker-config/lab/stoker-config.json');
    await check('config: shared copy writes', 'pushes changes');
    await check('config: carried rows explained', 'kept in every push');

    await settle(200);

    if (problems.length) {
        console.error('\nsmoke FAILED:');
        problems.forEach((p) => console.error(`  - ${p}`));
        process.exit(1);
    }
    console.log('\nsmoke passed');
    process.exit(0);
})();
