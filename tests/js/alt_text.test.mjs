// Tests of app/static/js/alt_text.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { countUndescribed, setupAltTextNudge, undescribed } from '../../app/static/js/alt_text.js';

test('undescribed: empty, "image" or a file name says nothing', () => {
    for (const alt of ['', '   ', 'image', 'Image', 'IMG_2041.JPG', 'cat.png', 'scan.jpeg', 'a.webp', 'x.heic']) {
        assert.equal(undescribed(alt), true, alt);
    }
    for (const alt of ['a cat asleep on a keyboard', 'image of a cat', 'chart.png showing growth', 'v2.0 release']) {
        assert.equal(undescribed(alt), false, alt);
    }
});

test('countUndescribed counts the Markdown images without a real description', () => {
    assert.equal(countUndescribed('no images here'), 0);
    assert.equal(countUndescribed('![](https://e.example/a.png)'), 1);
    assert.equal(countUndescribed('![image](/static/media/a.png) and ![a dog](/b.png)'), 1);
    assert.equal(countUndescribed('![a.png](/a.png)\n![b.jpg](/b.jpg "title")\n![two cats](/c.png)'), 2);
    assert.equal(countUndescribed('[not an image](/a.png)'), 0, 'a link is not an image');
});

/** A form whose body textareas hold `bodies`. */
class Form {
    constructor(bodies) {
        this.fields = bodies.map(value => ({ value }));
        this.dataset = {};
    }
    querySelectorAll(selector) {
        assert.equal(selector, 'textarea#body');
        return this.fields;
    }
}

/** A document with the element that carries the question's words, unless `words` is null. */
class Doc {
    constructor(words = { one: 'One?', many: '{num} images?' }) {
        this.words = words === null ? null : { dataset: words };
        this.listeners = {};
    }
    getElementById(id) { return id === 'alt_text_words' ? this.words : null; }
    addEventListener(type, fn, capture) { this.listeners[type] = fn; this.capture = capture; }
}

/** Send a submit event to the script's listener; returns the event, with what was done to it. */
function submit(doc, form) {
    const event = { target: form, prevented: false, stopped: false,
                    preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
    doc.listeners.submit(event);
    return event;
}

test('a form with an undescribed image asks first, before other submit handlers', () => {
    const doc = new Doc();
    const asked = [];
    assert.equal(setupAltTextNudge(doc, message => { asked.push(message); return false; }), true);
    assert.equal(doc.capture, true);

    const event = submit(doc, new Form(['![](/a.png)']));

    assert.deepEqual(asked, ['One?']);
    assert.equal(event.prevented, true);
    assert.equal(event.stopped, true, 'the draft is not forgotten, the spinner does not start');
});

test('the count goes into the question for several images, across fields', () => {
    const doc = new Doc();
    const asked = [];
    setupAltTextNudge(doc, message => { asked.push(message); return true; });

    const event = submit(doc, new Form(['![](/a.png) ![image](/b.png)', '![c.jpg](/c.jpg)']));

    assert.deepEqual(asked, ['3 images?']);
    assert.equal(event.prevented, false, '"OK" sends it as it is');
});

test('it asks once per form: the second submit goes through', () => {
    const doc = new Doc();
    let asked = 0;
    setupAltTextNudge(doc, () => { asked += 1; return false; });
    const form = new Form(['![](/a.png)']);

    submit(doc, form);
    const second = submit(doc, form);

    assert.equal(asked, 1);
    assert.equal(second.prevented, false);
});

test('described images and forms without a body are not asked about', () => {
    const doc = new Doc();
    let asked = 0;
    setupAltTextNudge(doc, () => { asked += 1; return false; });

    assert.equal(submit(doc, new Form(['![a red bicycle](/a.png)'])).prevented, false);
    assert.equal(submit(doc, new Form([])).prevented, false);
    doc.listeners.submit({ target: null });
    doc.listeners.submit({ target: {} });
    assert.equal(asked, 0);
});

test('without the words on the page it does nothing', () => {
    const doc = new Doc(null);
    assert.equal(setupAltTextNudge(doc, () => false), false);
    assert.equal(doc.listeners.submit, undefined);
});
