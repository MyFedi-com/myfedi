/**
 * Live view of a feed: new posts arrive without a reload. It runs the home, tag and microblogs community feeds
 * (#live_feed), the sidebar's box of short titles (config.compact), and Microblog mode's timelines over their own list,
 * marked data-live-feed, whose entries are its items (data-live-item, config.itemClass).
 *
 * Every browser dependency is passed in, so tests/js/live_feed.test.mjs drives all of it under node with fakes. Only
 * the bootstrap at the bottom touches real globals.
 */

export const TOP_THRESHOLD_PX = 100;
export const MAX_TEASERS = 200;
export const POLL_MS = 15000;
export const SAFETY_POLL_MS = 60000;    // with SSE: Redis pub/sub is not durable, so a wake-up can be lost
export const COALESCE_MS = 5000;
export const MAX_BACKOFF_MS = 120000;
export const SSE_ERROR_LIMIT = 3;
export const HIGHLIGHT_MS = 2000;
export const COMPACT_MAX_ITEMS = 10;
// The held count is announced through its own polite status region at most this often: a busy feed
// would otherwise talk over the reader on every poll.
export const ANNOUNCE_MS = 15000;
// scripts.js setups that are safe to re-run over the whole page: some skip what they already
// bound; setupVotableElements and setupVideoSpoilers re-bind their listeners on every call, but
// the effect is idempotent. setupDynamicContent needs no call: scripts.js's
// MutationObserver runs it for inserted nodes.
export const TEASER_SETUPS = ['setupTeaserClick', 'setupPostTeaserHandler', 'setupBlurredPostImages',
                              'setupVideoSpoilers', 'setupVotableElements'];

/** Whether the reader is far enough down that new posts should wait rather than move the page. */
export function shouldHold(scrollY) {
    return scrollY > TOP_THRESHOLD_PX;
}

/** The next wait after a failed fetch: double, up to MAX_BACKOFF_MS. */
export function nextBackoff(ms) {
    return Math.min(ms * 2, MAX_BACKOFF_MS);
}

/** The nodes of `incoming` whose id is neither in `seenIds` nor earlier in `incoming`. */
export function dedupeNodes(seenIds, incoming) {
    const ids = new Set(seenIds);
    return incoming.filter(node => {
        if (!node.id || ids.has(node.id)) return false;
        ids.add(node.id);
        return true;
    });
}

/**
 * The top-level nodes that carry `className` (post teasers by default), in order. (`:scope` matches nothing on a
 * DocumentFragment.)
 */
export function teaserNodes(nodes, className = 'post_teaser') {
    return Array.from(nodes).filter(node => node.classList.contains(className));
}

/** How many of `length` entries are over the maximum. */
export function trimCount(length, max = MAX_TEASERS) {
    return Math.max(0, length - max);
}

/**
 * The cursor a response names, when it is one: a post id, or Following's `<post id>.<reply id>`; else the old one.
 */
export function nextCursor(header, cursor) {
    return /^[0-9]+(\.[0-9]+)?$/.test(header ?? '') ? header : cursor;
}

/** The fragment URL for the cursor: a timeline's URL already carries its tab (?timeline=...). */
export function liveUrl(postsUrl, cursor) {
    return `${postsUrl}${postsUrl.includes('?') ? '&' : '?'}after=${cursor}`;
}

/** The Live list: #live_feed, or a list that keeps its own id (a timeline's #m-timeline) and says data-live-feed. */
export function findLiveList(document) {
    return document.getElementById('live_feed') ?? document.querySelector('[data-live-feed]');
}

/** The class of the list's posts: its own data-live-item, else a modern page's cards or classic's teasers. */
export function itemClassOf(list, ui) {
    return list?.dataset.liveItem || (ui ? 'm-post' : 'post_teaser');
}

/**
 * One live list; call `start()` to run it. It polls `config.postsUrl`, or waits for the server's wake-ups when there
 * is a `config.sseUrl`, with a slow poll behind them. Posts that arrive while the reader is scrolled down are held
 * behind `pill`; it pauses while the page is hidden, and stops for good on a redirect, a 403 or a 404.
 */
export function createLiveFeed({ list, pill, status, announcer, fetch, EventSource, document, window, setTimeout,
                                 clearTimeout, now, parse, config }) {
    let cursor = config.cursor;
    let held = [];
    let interval = POLL_MS;
    let source = null;
    let sseErrors = 0;
    let sseFailed = false;
    let timer = null;
    let coalesceTimer = null;
    let lastFetch = -Infinity;
    let inFlight = false;
    let paused = false;
    let stopped = false;
    let announced = 0;              // the count the announcer last said
    let lastAnnounce = -Infinity;
    let announceTimer = null;
    // compact: the sidebar box. Nothing is held back while the reader scrolls (it is not the page they
    // read), the list keeps the newest few, and its items are titles, with no teaser behaviour to set up.
    const compact = Boolean(config.compact);
    const maxItems = compact ? COMPACT_MAX_ITEMS : MAX_TEASERS;

    function setStatus(live) {
        status.textContent = live ? config.strings.live : config.strings.paused;
        status.classList.toggle('text-bg-success', live);
        status.classList.toggle('text-bg-secondary', !live);
    }

    function schedule(ms) {
        clearTimeout(timer);
        timer = setTimeout(fetchNow, ms);
    }

    function initTeasers(nodes) {
        if (compact) return;
        for (const node of nodes) window.htmx?.process(node);
        const setups = config.lowBandwidth ? TEASER_SETUPS : TEASER_SETUPS.concat('setupLightboxTeaser');
        for (const name of setups) window[name]?.();
    }

    function insert(nodes) {
        list.prepend(...nodes);
        for (const node of nodes) {
            node.classList.add('bg-warning-subtle');
            setTimeout(() => node.classList.remove('bg-warning-subtle'), HIGHLIGHT_MS);
        }
        initTeasers(nodes);
        if (config.itemClass) {   // only items go: the list's other children (Show older posts) stay
            const items = Array.from(list.children).filter(node => node.classList.contains(config.itemClass));
            for (const node of items.slice(maxItems)) node.remove();
            return;
        }
        for (let extra = trimCount(list.children.length, maxItems); extra > 0; extra--) list.lastElementChild.remove();
    }

    // Say the held count, once per count: the pill is a button, not a live region, so this is what a screen reader hears.
    function announce() {
        announceTimer = null;
        if (held.length === announced) return;
        announced = held.length;
        lastAnnounce = now();
        announcer.textContent = config.strings.newPosts.replace('%d', held.length);
    }

    function scheduleAnnounce() {
        if (!announcer || announceTimer !== null) return;
        const wait = Math.max(0, lastAnnounce + ANNOUNCE_MS - now());
        if (wait === 0) announce();
        else announceTimer = setTimeout(announce, wait);
    }

    function flush() {
        pill.hidden = true;
        if (announcer) {   // the posts are in: nothing is waiting to be said
            clearTimeout(announceTimer);
            announceTimer = null;
            announced = 0;
            if (announcer.textContent) announcer.textContent = '';
        }
        if (held.length === 0) return;
        const nodes = held;
        held = [];
        insert(nodes);
    }

    function receive(html) {
        const seen = Array.from(list.children, node => node.id).concat(held.map(node => node.id));
        const nodes = dedupeNodes(seen, parse(html));
        if (nodes.length === 0) return;
        if (!compact && shouldHold(window.scrollY)) {
            held = nodes.concat(held).slice(0, MAX_TEASERS);
            pill.textContent = config.strings.newPosts.replace('%d', held.length);
            pill.hidden = false;
            scheduleAnnounce();
        } else {
            insert(nodes);
        }
    }

    async function fetchNow() {
        if (inFlight) return;
        inFlight = true;
        lastFetch = now();
        try {
            const response = await fetch(liveUrl(config.postsUrl, cursor), { credentials: 'same-origin' });
            if (response.redirected || response.status === 403 || response.status === 404) {
                stop();           // logged out (login_required redirects) or Live is gone
            } else if (response.status === 200) {
                receive(await response.text());
                cursor = nextCursor(response.headers.get('X-Live-Cursor'), cursor);
                interval = POLL_MS;
            } else if (response.status === 204) {
                interval = POLL_MS;
            } else {
                interval = nextBackoff(interval);
            }
        } catch (error) {
            interval = nextBackoff(interval);
        } finally {
            inFlight = false;
        }
        if (!paused) schedule(source ? SAFETY_POLL_MS : interval);
    }

    // How long until a fetch is allowed. While backing off (429, errors) a wake-up must not fetch
    // sooner than the backoff allows.
    function fetchWait() {
        const gap = interval > POLL_MS ? interval : COALESCE_MS;
        return Math.max(0, lastFetch + gap - now());
    }

    function requestFetch() {
        if (coalesceTimer !== null) return;
        coalesceTimer = setTimeout(() => { coalesceTimer = null; fetchNow(); }, fetchWait());
    }

    function closeSse() {
        if (source) source.close();
        source = null;
    }

    function openSse() {
        source = new EventSource(config.sseUrl);
        source.onopen = () => { sseErrors = 0; };
        source.onmessage = () => { sseErrors = 0; requestFetch(); };
        source.onerror = () => {
            sseErrors += 1;
            // readyState 2 (CLOSED): the browser gave up for good (non-200 or wrong content type)
            // and will not retry, so waiting for more errors would leave us on the safety poll.
            if (source.readyState === 2 || sseErrors >= SSE_ERROR_LIMIT) {
                sseFailed = true;
                closeSse();
                schedule(interval);
            }
        };
    }

    function pause() {
        paused = true;
        clearTimeout(timer);
        clearTimeout(coalesceTimer);
        coalesceTimer = null;
        closeSse();
        setStatus(false);
    }

    function resume() {
        paused = false;
        setStatus(true);
        if (config.sseUrl && EventSource && !sseFailed) openSse();
        if (fetchWait() === 0) fetchNow();
        else requestFetch();
    }

    function stop() {
        stopped = true;
        pause();
    }

    function start() {
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) pause();
            else if (!stopped) resume();
        });
        if (!compact) {
            window.addEventListener('scroll', () => {
                if (held.length > 0 && !shouldHold(window.scrollY)) flush();
            }, { passive: true });
            pill.addEventListener('click', () => {
                window.scrollTo({ top: 0 });
                flush();
            });
        }
        if (document.hidden) pause();
        else resume();
    }

    return { start };
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    // A modern page says so, so the route answers with its modern cards (app.ui.page_is_modern)
    const ui = window.document.querySelector('meta[name="pf-ui"]')?.content;
    const fetchPage = ui ? (url, options) => window.fetch(url, { ...options, headers: { 'X-PF-UI': ui } })
                         : window.fetch.bind(window);
    const boot = (list, pill, status, className, compact, itemClass, announcer) => {
        if (!list) return;
        createLiveFeed({
            list, pill, status, announcer,
            fetch: fetchPage,
            EventSource: window.EventSource,
            document: window.document,
            window,
            setTimeout: window.setTimeout.bind(window),
            clearTimeout: window.clearTimeout.bind(window),
            now: () => Date.now(),
            parse: html => {
                const template = window.document.createElement('template');
                template.innerHTML = html;
                return teaserNodes(Array.from(template.content.children), className);
            },
            config: {
                postsUrl: list.dataset.postsUrl,
                cursor: list.dataset.cursor,
                sseUrl: list.dataset.sseUrl,
                compact,
                itemClass,
                lowBandwidth: window.document.body.classList.contains('low_bandwidth'),
                strings: { live: list.dataset.strLive, paused: list.dataset.strPaused,
                           newPosts: list.dataset.strNewPosts },
            },
        }).start();
    };
    const page = window.document;
    // One module run serves both: a page with the Live view and the sidebar box loads this file once.
    const list = findLiveList(page);
    boot(list, page.getElementById('live_pill'), page.getElementById('live_status'), itemClassOf(list, ui), false,
         list?.dataset.liveItem, page.getElementById('live_announce'));
    boot(page.getElementById('sidebar_live_feed'), null, page.getElementById('sidebar_live_status'),
         'live_item', true);
}
/* node:coverage enable */
