// Tests of app/static/js/link_details.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupLinkDetails } from '../../app/static/js/link_details.js';

/** A post form after htmx has swapped in the link's details: `found` is that answer, `boxes` the form's fields. */
function page(found, boxes) {
    let swapped;
    const place = { addEventListener: (type, listener) => { assert.equal(type, 'htmx:afterSwap'); swapped = listener; }, querySelector: () => found };
    assert.equal(setupLinkDetails({ getElementById: (id) => (id === 'urlUsed' ? place : boxes[id]) }), true);
    swapped();
    return boxes;
}
const found = { dataset: { linkTitle: 'A bench', linkDescription: 'Of oak', linkImage: 'https://a.example/i.png' } };

test('only what is still empty is filled', () => {
    const boxes = page(found, { title: { value: 'Mine' }, body: { value: '' } });
    assert.deepEqual([boxes.title.value, boxes.body.value], ['Mine', 'Of oak']);
    assert.equal(page(found, { og_image_url: { value: '' } }).og_image_url.value, 'https://a.example/i.png');
});

test('an answer without details fills nothing', () => {
    assert.equal(page(null, { title: { value: '' } }).title.value, '');
});

test('any other page is left alone', () => {
    assert.equal(setupLinkDetails({ getElementById: () => null }), false);
});
