// Tests of app/static/js/captcha_refresh.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupCaptchaRefresh } from '../../app/static/js/captcha_refresh.js';

/** A registration form with a captcha, whose refresh button, audio and answer box can each be left out. */
function page({ button = true, audio = true, answer = true } = {}) {
    const listeners = {};
    const elements = {
        'captcha-refresh-button': button ? {
            hidden: true, disabled: false,
            dataset: { url: '/auth/captcha', done: 'New code shown.', failed: 'Could not get a new code.' },
            addEventListener: (name, handler) => { listeners[name] = handler; },
        } : null,
        'captcha-status': { textContent: '' },
        'captcha-image': { src: 'data:old-image' },
        'captcha-uuid': { value: 'old-uuid' },
    };
    const audioElement = { src: 'data:old-audio' };
    const answerElement = { value: '4592', focused: 0, focus() { this.focused += 1; } };
    const document = {
        getElementById: id => elements[id],
        querySelector: selector => {
            if (selector === '#registration_captcha audio') return audio ? audioElement : null;
            assert.equal(selector, '#registration_captcha input[name="captcha"]');
            return answer ? answerElement : null;
        },
    };
    return { document, elements, audioElement, answerElement, click: () => listeners.click() };
}

const fresh = { uuid: 'new-uuid', image: 'data:new-image', audio: 'data:new-audio' };

function fetchReturning(body, ok = true, calls = []) {
    return async (url, options) => {
        calls.push({ url, options });
        return { ok, status: ok ? 200 : 429, json: async () => body };
    };
}

test('the button is shown, and a click puts a new code in place of the old', async () => {
    const calls = [];
    const p = page();
    assert.equal(setupCaptchaRefresh({ document: p.document, fetch: fetchReturning(fresh, true, calls) }), true);
    const button = p.elements['captcha-refresh-button'];
    assert.equal(button.hidden, false);
    await p.click();
    assert.deepEqual(calls, [{ url: '/auth/captcha', options: { credentials: 'same-origin', cache: 'no-store' } }]);
    assert.equal(p.elements['captcha-uuid'].value, 'new-uuid');
    assert.equal(p.elements['captcha-image'].src, 'data:new-image');
    assert.equal(p.audioElement.src, 'data:new-audio');
    assert.equal(p.answerElement.value, '');
    assert.equal(p.answerElement.focused, 1);
    assert.equal(p.elements['captcha-status'].textContent, 'New code shown.');
    assert.equal(button.disabled, false);
});

test('a refused request keeps the old code and says so', async () => {
    const p = page();
    setupCaptchaRefresh({ document: p.document, fetch: fetchReturning(fresh, false) });
    await p.click();
    assert.equal(p.elements['captcha-uuid'].value, 'old-uuid');
    assert.equal(p.answerElement.value, '4592');
    assert.equal(p.elements['captcha-status'].textContent, 'Could not get a new code.');
    assert.equal(p.elements['captcha-refresh-button'].disabled, false);
});

test('a network failure says so too', async () => {
    const p = page();
    setupCaptchaRefresh({ document: p.document, fetch: async () => { throw new TypeError('offline'); } });
    await p.click();
    assert.equal(p.elements['captcha-status'].textContent, 'Could not get a new code.');
});

test('a page without audio or an answer box still swaps the code', async () => {
    const p = page({ audio: false, answer: false });
    setupCaptchaRefresh({ document: p.document, fetch: fetchReturning(fresh) });
    await p.click();
    assert.equal(p.elements['captcha-image'].src, 'data:new-image');
    assert.equal(p.audioElement.src, 'data:old-audio');
});

test('a page without the button is left alone', () => {
    assert.equal(setupCaptchaRefresh({ document: page({ button: false }).document, fetch: fetchReturning(fresh) }), false);
});
