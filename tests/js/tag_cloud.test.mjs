// Tests of app/static/js/tag_cloud.js: a tag's name is federated text (an inbound Hashtag's name keeps any markup in
// it), so the panel that loads a tag's posts must show it as text, never parse it as markup or put it in an inline
// handler.
// Run: npm run test:js.
//
// The file is a classic script, not a module, so it runs in a vm context with a small fake document, as
// scripts_compat.test.mjs runs scripts.js. The fake records every innerHTML assignment and every element created.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../../app/static/js/tag_cloud.js', import.meta.url), 'utf8');

const MARKUP = `<b>x</b><img src=x onerror="alert(1)">'); alert(2); //`;

/** A page with two tags, the first named MARKUP; `fetchAnswers` are the replies in order (an Error is thrown). */
function page({ fetchAnswers = [] } = {}) {
    const created = [];
    const innerHTML = [];

    class Node {
        constructor(tagName) {
            this.tagName = tagName.toUpperCase();
            this.children = [];
            this.attributes = {};
            this.listeners = {};
            this.style = {};
            this.dataset = {};
            this.className = '';
            this.ownText = '';
            this.offsetWidth = 600;
            this.offsetHeight = 400;
            const node = this;
            this.classList = { contains: name => node.className.split(' ').includes(name) };
        }
        get textContent() { return this.ownText + this.children.map(child => child.textContent).join(''); }
        set textContent(value) { this.children = []; this.ownText = String(value); }
        set innerHTML(value) { innerHTML.push(String(value)); this.children = []; this.ownText = ''; }
        appendChild(child) { this.children.push(child); return child; }
        replaceChildren(...children) { this.children = children; this.ownText = ''; }
        setAttribute(name, value) { this.attributes[name] = String(value); }
        getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
        addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
        fire(type, event = {}) { for (const handler of this.listeners[type] || []) handler(event); }
        setPointerCapture() {}
        releasePointerCapture() {}
        scrollIntoView() {}
        all() { return [this, ...this.children.flatMap(child => (child.all ? child.all() : [child]))]; }
    }

    const cloud = new Node('div');
    const posts = new Node('div');
    const document = {
        getElementById: id => ({ tagCloud: cloud, tagPosts: posts })[id] || null,
        createElement: name => { const node = new Node(name); created.push(node.tagName); return node; },
        createTextNode: text => ({ textContent: String(text), tagName: '#text' }),
    };
    const fetched = [];
    const answers = [...fetchAnswers];
    const context = vm.createContext({
        document,
        window: { innerWidth: 1024, innerHeight: 768, addEventListener() {} },
        requestAnimationFrame() {},
        console: { ...console, error() {} },
        fetch: async url => {
            fetched.push(url);
            const answer = answers.shift();
            if (answer instanceof Error) throw answer;
            return answer;
        },
        Math, Date, parseInt,
        tags: [{ id: 7, text: MARKUP, numPosts: 3 }, { id: 8, text: 'plain', numPosts: 1 }],
        tagRelationships: { 7: { 8: 2 } },
        linkSuffix: '?topic_id=4',
    });
    vm.runInContext(source, context);
    return { context, cloud, posts, created, innerHTML, fetched };
}

/** Press and release on the tag at `index`, without a drag. */
function clickTag(world, index) {
    const tag = world.cloud.children[index];
    world.cloud.fire('pointerdown', { target: tag, clientX: 10, clientY: 10, pointerId: 1, preventDefault() {} });
    world.cloud.fire('pointerup', { pointerId: 1 });
}

const settle = () => new Promise(resolve => setImmediate(resolve));

function assertNoMarkupParsed(world) {
    assert.ok(!world.innerHTML.some(html => html.includes('<b>x</b>') || html.includes('alert(')),
              'the tag name reached innerHTML');
    for (const name of ['B', 'IMG']) assert.ok(!world.created.includes(name), `a <${name}> was created`);
}

test('the cloud shows a tag name as text', () => {
    const world = page();
    assert.equal(world.cloud.children[0].textContent, MARKUP);
    assertNoMarkupParsed(world);
});

test('loading a tag with markup in its name shows the name as text', async () => {
    const world = page({ fetchAnswers: [new Promise(() => {})] });   // still loading
    clickTag(world, 0);
    await settle();
    assert.ok(world.posts.textContent.includes(`Loading posts for "${MARKUP}"...`));
    assert.deepEqual(world.fetched, ['/tags/posts/7?topic_id=4']);
    assertNoMarkupParsed(world);
});

test('a failed load shows the name as text and retries through a listener, not an inline handler', async () => {
    const failure = new Error('HTTP 502: Bad Gateway <i>');
    const world = page({ fetchAnswers: [failure, failure] });
    clickTag(world, 0);
    await settle();
    const nodes = world.posts.all();
    assert.ok(world.posts.textContent.includes(`Failed to load posts for "${MARKUP}"`));
    assert.ok(world.posts.textContent.includes('HTTP 502: Bad Gateway <i>'));
    assert.ok(!world.created.includes('I'));
    const button = nodes.find(node => node.tagName === 'BUTTON');
    assert.ok(button, 'no Try Again button');
    assert.equal(button.textContent, 'Try Again');
    assert.equal(button.getAttribute('onclick'), null);
    assertNoMarkupParsed(world);

    button.fire('click');
    await settle();
    assert.deepEqual(world.fetched, ['/tags/posts/7?topic_id=4', '/tags/posts/7?topic_id=4']);
    assertNoMarkupParsed(world);
});

test('a non-OK answer is a failure too', async () => {
    const world = page({ fetchAnswers: [{ ok: false, status: 404, statusText: 'Not Found' }] });
    clickTag(world, 1);
    await settle();
    assert.ok(world.posts.textContent.includes('Failed to load posts for "plain"'));
    assert.ok(world.posts.textContent.includes('HTTP 404: Not Found'));
});

test('a loaded tag shows the server-rendered posts', async () => {
    const world = page({ fetchAnswers: [{ ok: true, text: async () => '<div class="post">rendered</div>' }] });
    clickTag(world, 1);
    await settle();
    assert.deepEqual(world.innerHTML, ['<div class="post">rendered</div>']);   // the server's page, escaped by Jinja
    assert.equal(world.cloud.children[1].style.color, '#ff6b35');   // the chosen tag is highlighted
    assert.equal(world.cloud.children[0].style.color, '#007bff');
});
