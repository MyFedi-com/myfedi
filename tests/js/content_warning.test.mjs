// Tests of app/static/js/content_warning.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupContentWarning } from '../../app/static/js/content_warning.js';

test('Continue remembers the answer and goes on', () => {
    let click;
    const button = { dataset: { next: '/c/oak' }, addEventListener: (type, listener) => { click = listener; } };
    const document = { cookie: '', getElementById: () => button };
    const location = { href: '' };
    assert.equal(setupContentWarning(document, location), true);
    click();
    assert.match(document.cookie, /^warned=yes; max-age=\d+; path=\/$/);
    assert.equal(location.href, '/c/oak');
});

test('any other page is left alone', () => {
    assert.equal(setupContentWarning({ getElementById: () => null }, {}), false);
});
