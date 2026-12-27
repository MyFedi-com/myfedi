/**
 * The watch page's player. Times in the description, the comments, the chapters and the transcript are links to
 * ?t=<seconds>, which start the player there with scripts off; with this module a click seeks the player in place. No
 * autoplay: nothing plays until the viewer asks.
 */

/**
 * The time a link names, or null. The text around it is a member's or a remote server's, so only up to six digits
 * count.
 */
export function seconds(link) {
    const raw = link.dataset.t;
    return typeof raw === 'string' && /^\d{1,6}$/.test(raw) ? Number(raw) : null;
}

/** Moves the player to `at`, starts it (the viewer asked) and moves focus to it. */
export function seek(player, at) {
    player.currentTime = at;
    const playing = player.play();
    if (playing && typeof playing.catch === 'function') {
        playing.catch(() => {});   // a browser may refuse to start; the seek still holds
    }
    player.focus();
}

/** The last chapter that has started by `time`, or null. The chapters are in order. */
export function currentChapter(chapters, time) {
    let found = null;
    for (const chapter of chapters) {
        if (chapter.at <= time) {
            found = chapter;
        }
    }
    return found;
}

/** Marks the chapter playing with aria-current, and only that one. Returns it. */
export function markChapter(chapters, time) {
    const playing = currentChapter(chapters, time);
    for (const chapter of chapters) {
        if (chapter === playing) {
            chapter.link.setAttribute('aria-current', 'true');
        } else {
            chapter.link.removeAttribute('aria-current');
        }
    }
    return playing;
}

/** Wires the time links and the chapters. Returns false on a page without the player. */
export function setupPlayer(document) {
    const player = document.getElementById('m-player');
    if (!player) {
        return false;
    }
    document.addEventListener('click', event => {
        const link = event.target && event.target.closest ? event.target.closest('a[data-t]') : null;
        const at = link ? seconds(link) : null;
        if (at === null) {
            return;
        }
        event.preventDefault();
        seek(player, at);
    });
    const chapters = [...document.querySelectorAll('.m-chapter-list a[data-t]')]
        .map(link => ({ link, at: seconds(link) })).filter(chapter => chapter.at !== null);
    if (chapters.length) {
        player.addEventListener('timeupdate', () => markChapter(chapters, player.currentTime));
    }
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupPlayer(window.document);
}
/* node:coverage enable */
