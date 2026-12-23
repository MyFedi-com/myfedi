// The forms that start and change a community (modern UI; classic's are in scripts.js): the address follows the name
// until it is typed by hand, Private is offered only with Local only, and the joining process only with Private.
export function addressFrom(name) {
    return name.trim().toLowerCase().replace(/\s+/g, '_');
}

export function setupAddress(document) {
    const name = document.getElementById('community_name');
    const address = document.getElementById('url');
    if (!name || !address) {
        return false;
    }
    let own = address.value !== '' && address.value !== addressFrom(name.value);
    address.addEventListener('input', () => { own = address.value !== ''; });
    name.addEventListener('input', () => {
        if (!own) {
            address.value = addressFrom(name.value);
        }
    });
    return true;
}

export function setupAccess(document) {
    const localOnly = document.getElementById('local_only');
    const privately = document.getElementById('private');
    const joining = document.getElementById('invitations_field');
    if (!localOnly || !privately || !joining) {
        return false;
    }
    const update = () => {
        privately.disabled = !localOnly.checked;
        if (privately.disabled) {
            privately.checked = false;
        }
        joining.hidden = !privately.checked;
        if (joining.hidden) {
            joining.querySelector('select').selectedIndex = 0;   // anyone can join
        }
    };
    localOnly.addEventListener('change', update);
    privately.addEventListener('change', update);
    update();
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupAddress(window.document);
    setupAccess(window.document);
}
/* node:coverage enable */
