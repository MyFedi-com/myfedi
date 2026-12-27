/**
 * Choosing a server to join (modern UI): searches the servers, times each one's answer from this browser, and lists
 * the fastest first. A card is a copy of the page's <template>; a server's own words are only ever set as text,
 * never as HTML, its terms link only when it is http or https, and its logo as an image's address.
 */

const TIMEOUT = 3000;

/** What a card shows, by the name in its data-text. `plain` turns a server's HTML into text. */
export function cardWords(server, words, plain) {
    const months = server.monthsmonitored;
    return {
        name: server.name || server.domain,
        domain: server.domain,
        elevator_pitch: server.elevator_pitch || '',
        maturity: server.maturity || words.unknown,
        newbie: server.newbie_friendly ? words.yes : words.no,
        age: months == null ? words.unknown : months ? words.months.replace('{n}', months) : words.new,
        description: server.description || '',
        about: plain(server.about || ''),
        sidebar: plain(server.sidebar || ''),
        uptime: server.uptime ? `${server.uptime}%` : words.unknown,
        language: server.language || words.unknown,
        registration: server.registration_mode === 'RequireApplication' ? words.open : server.registration_mode || words.unknown,
    };
}

/** A server's speed among the others': the fastest third, the middle one, the slowest. */
export function speedWord(ping, pings, words) {
    if (ping === undefined) {
        return words.testing;
    }
    if (typeof ping !== 'number') {
        return words[ping];
    }
    const sorted = Object.values(pings).filter((other) => typeof other === 'number').sort((a, b) => a - b);
    const place = sorted.indexOf(ping) / sorted.length;
    const word = place < 1 / 3 ? words.fast : place < 2 / 3 ? words.medium : words.slow;
    return `${word} (${ping} ms)`;
}

/** A server without a time sorts last. */
const order = (ping) => (typeof ping === 'number' ? ping : Infinity);

/** The servers, fastest first, in a new array. */
export function bySpeed(servers, pings) {
    const rank = (server) => order(pings[server.domain]);
    return [...servers].sort((a, b) => (rank(a) === rank(b) ? 0 : rank(a) - rank(b)));
}

/** How many milliseconds a server takes to answer this browser, or 'timeout' or 'failed'. */
export async function timeServer(domain, { fetch, now, timeout }) {
    const ask = (path) => fetch(`https://${domain}/${path}`, { method: 'HEAD', mode: 'no-cors', signal: timeout(TIMEOUT) });
    try {
        await ask('health');   // the first answer includes connecting, so only the second is timed
        const start = now();
        await ask('health2');
        return Math.round(now() - start);
    } catch (error) {
        return error.name === 'TimeoutError' ? 'timeout' : 'failed';
    }
}

/**
 * Puts one server's words, links and logo in its card. What the server wrote is untrusted: text goes in as text, and
 * its own link only when it is http or https.
 */
function fill(card, server, words, plain) {
    const shown = cardWords(server, words, plain);
    for (const place of card.querySelectorAll('[data-text]')) {
        if (place.dataset.text !== 'speed') {
            place.textContent = shown[place.dataset.text];
            place.hidden = !place.textContent;
        }
    }
    for (const link of card.querySelectorAll('[data-link]')) {
        link.href = `https://${server.domain}${link.dataset.link}`;
    }
    const terms = card.querySelector('[data-href]');
    terms.hidden = !/^https?:\/\//i.test(server[terms.dataset.href] || '');
    if (!terms.hidden) {
        terms.href = server[terms.dataset.href];
    }
    const logo = card.querySelector('img');
    logo.hidden = !server.logo_url;
    logo.addEventListener('error', () => { logo.hidden = true; });
    if (server.logo_url) {
        logo.src = server.logo_url;
    }
}

/**
 * Wires the search form and runs the first search. `tools` holds the browser's functions, so the tests can pass their
 * own. Returns null where the page has no form.
 */
export function setupInstanceChooser(document, tools) {
    const form = document.getElementById('begin_searching');
    if (!form) {
        return null;
    }
    const list = document.getElementById('search-results');
    const status = document.getElementById('chooser-status');
    const template = document.getElementById('server-card');
    const words = template.dataset;
    const pings = {};
    let shown = [];
    let asked = 0;
    let waiting;

    const arrange = () => {
        for (const server of bySpeed(shown, pings)) {
            server.card.querySelector('[data-text="speed"]').textContent = speedWord(pings[server.domain], pings, words);
            list.append(server.card);
        }
    };
    const time = async () => {
        const unknown = shown.map((server) => server.domain).filter((domain) => !(domain in pings));
        const found = await Promise.all(unknown.map((domain) => timeServer(domain, tools)));
        unknown.forEach((domain, i) => { pings[domain] = found[i]; });
        arrange();
    };
    const search = async () => {
        const turn = ++asked;
        const query = new URLSearchParams(tools.entries(form).filter(([, value]) => value && value !== 'all'));
        status.textContent = status.dataset.loading;
        try {
            const response = await tools.fetch(`${list.dataset.search}?${query}`);
            if (!response.ok) {
                throw new Error(String(response.status));
            }
            const { result = [] } = await response.json();
            if (turn !== asked) {
                return;   // a later search has been asked for
            }
            shown = result.map((server) => {
                const card = template.content.firstElementChild.cloneNode(true);
                fill(card, server, words, tools.plain);
                return { domain: server.domain, card };
            });
            list.replaceChildren();
            status.textContent = shown.length ? '' : status.dataset.none;
            arrange();
            await time();
        } catch {
            if (turn === asked) {
                status.textContent = status.dataset.error;
            }
        }
    };
    form.addEventListener('input', () => {
        tools.clearTimeout(waiting);
        waiting = tools.setTimeout(search, 300);
    });
    form.addEventListener('submit', (event) => {
        event.preventDefault();
        return search();
    });
    return search();
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupInstanceChooser(window.document, {
        fetch: window.fetch.bind(window),
        now: () => window.performance.now(),
        timeout: (ms) => AbortSignal.timeout(ms),
        entries: (form) => [...new FormData(form).entries()],
        plain: (html) => new DOMParser().parseFromString(html, 'text/html').body.textContent.trim(),
        setTimeout: window.setTimeout.bind(window),
        clearTimeout: window.clearTimeout.bind(window),
    });
}
/* node:coverage enable */
