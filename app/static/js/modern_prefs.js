/**
 * The modern UI's stored display choices, applied before the page paints, so it never flashes the wrong scheme or a
 * wide menu: it is a plain blocking script in the head. The colour scheme is the classic UI's `theme` key, so a choice
 * made in either UI holds in both; modern_chrome.js changes these and reapplies them.
 */

(function () {
    try {
        var root = document.documentElement;
        var scheme = localStorage.getItem('theme');
        if (scheme === 'light' || scheme === 'dark') {
            root.setAttribute('data-scheme', scheme);
        }
        if (localStorage.getItem('m-rail') === 'collapsed') {
            root.setAttribute('data-rail', 'collapsed');
        }
    } catch (e) {
        // storage blocked (a private window, a sandbox): the page follows the system and shows the full menu
    }
})();
