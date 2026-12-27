/**
 * The sign-in and registration pages' extras in the modern UI; classic's are in scripts.js. Both forms work without
 * any of it.
 */

const DAYS = 60 * 60 * 24;

/** The value of one cookie in a document.cookie string, or ''. */
export function cookieValue(cookies, name) {
    const found = cookies.split(';').map((cookie) => cookie.trim()).find((cookie) => cookie.startsWith(`${name}=`));
    return found ? decodeURIComponent(found.slice(name.length + 1)) : '';
}

/** Puts the browser's time zone in the form's hidden field. */
export function setupTimezone(document, zone) {
    const field = document.querySelector('input[type="hidden"][name="timezone"]');
    if (field && zone) {
        field.value = zone;
    }
}

/** The button that shows the password being typed. */
export function setupReveal(document) {
    const button = document.querySelector('[data-reveal]');
    if (!button) {
        return;
    }
    const password = document.getElementById(button.dataset.reveal);
    button.addEventListener('click', () => {
        const show = password.type === 'password';
        password.type = show ? 'text' : 'password';
        button.setAttribute('aria-pressed', String(show));
    });
}

/** The JSON answer to `body` posted as JSON. */
async function posted(fetch, url, body) {
    const response = await fetch(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    return response.json();
}

/** Signs in with a passkey and resolves to where to go next. A refusal the server worded is thrown as `said`. */
export async function signIn(box, username, redirect, { fetch, startAuthentication }) {
    const options = await posted(fetch, box.dataset.options, { username });
    if (options.error) {
        throw Object.assign(new Error('refused'), { said: options.error });
    }
    const response = await startAuthentication({ optionsJSON: options, useBrowserAutofill: false });
    const answer = await posted(fetch, box.dataset.verify, { username, redirect, response });
    if (answer.verified !== true) {
        throw Object.assign(new Error('refused'), { said: answer.message });
    }
    return answer.redirectTo;
}

/**
 * Wires the passkey button. The account is the name typed, else the one in the `passkey` cookie. What goes wrong is
 * said in the page, in the button's alert region.
 */
export function setupPasskey(document, location, tools) {
    const box = document.getElementById('passkey_login');
    if (!box) {
        return;
    }
    const button = box.querySelector('button');
    const status = box.querySelector('[role="alert"]');
    const name = document.getElementById('user_name');
    button.addEventListener('click', async () => {
        const username = name.value.trim() || cookieValue(document.cookie, 'passkey');
        status.textContent = '';
        if (!username) {
            status.textContent = status.dataset.name;
            name.focus();
            return;
        }
        button.disabled = true;
        try {
            const next = new URLSearchParams(location.search).get('next');
            const target = await signIn(box, username, next, tools);
            document.cookie = `passkey=${encodeURIComponent(username)}; max-age=${1000 * DAYS}; path=/`;
            location.href = target;
        } catch (error) {
            status.textContent = error.said || status.dataset.failed;
            button.disabled = false;
        }
    });
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupTimezone(window.document, Intl.DateTimeFormat().resolvedOptions().timeZone);
    setupReveal(window.document);
    setupPasskey(window.document, window.location, {
        fetch: window.fetch.bind(window),
        startAuthentication: (options) => window.SimpleWebAuthnBrowser.startAuthentication(options),
    });
}
/* node:coverage enable */
