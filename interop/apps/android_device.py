"""The emulator as the apps-runner sees it: adb over the network (android-emulator:5037, ANDROID_ADB_SERVER_HOST and
_PORT, which adbutils reads), UI automation through uiautomator2. Every wait is bounded."""
import functools
import re
import time
from pathlib import Path

import adbutils
import uiautomator2

try:
    from adbutils._device_base import BaseDevice as _AdbDevice
except ImportError:   # the unit suite's stand-in adbutils has no device class
    _AdbDevice = None

# Commands that only read: asking again after adb cut their output short changes nothing. Anything else (typing, a
# tap, an install) has already run when its output is lost, and running it again would do it twice.
READ_ONLY = ('ime list', 'dumpsys', 'pm list', 'pm path', 'getprop', 'settings get', 'wm size', 'ps ', 'ls ', 'cat ')


def retrying_reads(shell_v1, attempts: int = 3):
    """adbutils' v1 shell, asked again when adb cut a read's output short: it appends `; echo X4EXIT:$?` and raises
    "shell output invalid" when that marker never arrives, which a loaded host does now and then (uiautomator2 reads
    `ime list` before typing)."""
    @functools.wraps(shell_v1)
    def shell(device, cmdargs, *args, **kwargs):
        for attempt in range(attempts):
            try:
                return shell_v1(device, cmdargs, *args, **kwargs)
            except Exception as error:
                if 'shell output invalid' not in str(error) or not str(cmdargs).lstrip().startswith(READ_ONLY) \
                        or attempt == attempts - 1:
                    raise
                time.sleep(0.5)
    shell.retries_reads = True
    return shell


def install_read_retry() -> None:
    """Put `retrying_reads` on adbutils' device class, once."""
    if _AdbDevice is not None and not getattr(_AdbDevice._shell_v1, 'retries_reads', False):
        _AdbDevice._shell_v1 = retrying_reads(_AdbDevice._shell_v1)


class Device:
    """The one emulator, for the app drivers: installs and starts apps, finds and taps what the screen shows, and saves
    what it showed. An app's own screens belong in its driver (test_android_apps.py), not here."""
    def __init__(self):
        install_read_retry()
        devices = adbutils.adb.device_list()
        if not devices:
            raise RuntimeError('android: the emulator has no device on its adb server')
        self.adb = devices[0]
        self.ui = uiautomator2.connect(self.adb.serial)
        self.ui.implicitly_wait(20)

    def install(self, apk: Path, package: str) -> None:
        """A clean install: no data from an earlier run (an app remembering a login would hide a broken login)."""
        if package in self.adb.list_packages():
            self.adb.uninstall(package)
        self.adb.install(str(apk), nolaunch=True, flags=['-r', '-g'])

    def reset(self, keep: set[str]) -> None:
        """The device as the session found it: every app not in `keep` (the packages it had then) uninstalled, with
        its data and accounts; Chrome's data (the PieFed session an app's OAuth login signed in) cleared; the media a
        driver pushed for a photo picker removed. Chrome's trust in the harness root and its command line are outside
        its data (android/boot.sh) and stay."""
        for package in sorted(set(self.adb.list_packages()) - keep):
            self.adb.uninstall(package)
        self.adb.shell(['pm', 'clear', 'com.android.chrome'])
        self.adb.shell(['sh', '-c', 'rm -f /sdcard/Pictures/interop-* /sdcard/Movies/interop-*'])
        self.scan_media()
        self.adb.shell(['logcat', '-c'])

    def scan_media(self) -> None:
        """The media store indexed again: Android's photo picker lists what it has indexed."""
        self.adb.shell(['content', 'call', '--uri', 'content://media', '--method', 'scan_volume', '--arg',
                        'external_primary'])

    def launch(self, package: str, timeout: float = 30.0) -> None:
        """Start `package` afresh and wait until it is in front. Not uiautomator2's own wait: it reads `ps -A`,
        whose output adb can cut short, and it raises on that. A failed look here is
        looked at again until `timeout`."""
        self.adb.shell(['logcat', '-c'])
        self.ui.app_start(package, stop=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.ui.app_current().get('package') == package:
                    return
            except Exception:   # adb's transient errors: the device answers the next look
                pass
            time.sleep(0.5)
        raise AssertionError(f'android: {package} is not in front after {timeout:.0f}s')

    def stop(self, package: str) -> None:
        """Close `package`."""
        self.ui.app_stop(package)

    def version(self, package: str) -> str:
        """The installed version of `package`, for the results; '?' when the package does not say."""
        return self.ui.app_info(package).get('versionName') or '?'

    def wait_text(self, *texts: str, timeout: float = 30.0, contains: bool = True):
        """The first element showing any of `texts` (as text or as content description, ignoring case: Material
        buttons show their labels in capitals), or AssertionError."""
        deadline = time.monotonic() + timeout
        while True:
            for text in texts:
                pattern = f'(?is).*{re.escape(text)}.*' if contains else f'(?is){re.escape(text)}'
                for found in (self.ui(textMatches=pattern), self.ui(descriptionMatches=pattern)):
                    if found.exists:
                        return found
            if time.monotonic() > deadline:
                raise AssertionError(f'android: none of {texts!r} showed in {timeout}s; on screen: {self.screen_text()[:600]}')
            time.sleep(0.5)

    def tap(self, *texts: str, timeout: float = 30.0, exact: bool = False) -> None:
        """Tap the first element showing any of `texts`. A list that redraws (a pull to refresh) can take the element
        found away before the click looks it up again: it is found again, until `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            found = self.wait_text(*texts, timeout=max(deadline - time.monotonic(), 0.5), contains=not exact)
            try:
                found.click(timeout=2)
                return
            except uiautomator2.UiObjectNotFoundError:
                if time.monotonic() > deadline:
                    raise AssertionError(f'android: {texts!r} kept going away before a tap; on screen: '
                                         f'{self.screen_text()[:600]}')

    def showing(self, text: str, exact: bool = False) -> bool:
        """Whether `text` shows now (no waiting), as wait_text matches it."""
        pattern = f'(?is){re.escape(text)}' if exact else f'(?is).*{re.escape(text)}.*'
        return self.ui(textMatches=pattern).exists or self.ui(descriptionMatches=pattern).exists

    def tap_tab(self, label: str, timeout: float = 30.0) -> None:
        """Tap the lowest element labelled `label`: a bottom tab bar's, when a page shows the same label higher up."""
        pattern = f'(?is){re.escape(label)}(\\s.*)?'   # Flutter appends to a tab's label ("Search\nTab 2 of 5")
        deadline = time.monotonic() + timeout
        while True:
            # read again each round: a WebView re-renders under us, and an element listed a moment ago can be gone
            bounds = []
            for selector in (self.ui(textMatches=pattern), self.ui(descriptionMatches=pattern)):
                try:
                    bounds += [element.info['bounds'] for element in selector]
                except uiautomator2.UiObjectNotFoundError:
                    pass
            if bounds:
                lowest = max(bounds, key=lambda b: b['bottom'])
                self.ui.click((lowest['left'] + lowest['right']) // 2, (lowest['top'] + lowest['bottom']) // 2)
                return
            if time.monotonic() > deadline:
                raise AssertionError(f'android: no tab {label!r} in {timeout}s; on screen: {self.screen_text()[:600]}')
            time.sleep(0.5)

    def tap_until(self, tap, *expected: str, attempts: int = 3, wait: float = 10.0):
        """`tap()`, then wait for any of `expected`; tap again if it does not show. An app that has just started, or
        whose keyboard is still animating, can swallow a tap: the second lands. Bounded, and the last failure says
        what the screen showed."""
        for attempt in range(attempts):
            tap()
            try:
                return self.wait_text(*expected, timeout=wait)
            except AssertionError:
                if attempt == attempts - 1:
                    raise

    def wait_foreground(self, package: str, timeout: float = 30.0) -> None:
        """Until `package` is the app on screen: back from a browser it sent somewhere, say."""
        deadline = time.monotonic() + timeout
        while self.ui.app_current().get('package') != package:
            if time.monotonic() > deadline:
                raise AssertionError(f'android: {package} never came back to the screen in {timeout}s; on screen: '
                                     f'{self.ui.app_current().get("package")}: {self.screen_text()[:400]}')
            time.sleep(0.5)

    def type_focused(self, text: str) -> None:
        """Type into whatever has focus, through the keyboard: for a field the hierarchy does not show (Flutter leaves
        one under the keyboard out). `input text` takes %s for a space."""
        self.adb.shell(['input', 'text', text.replace(' ', '%s')])

    def next_field(self) -> None:
        """Tab: focus moves to the next field, as Flutter's focus traversal does on a hardware keyboard."""
        self.adb.shell(['input', 'keyevent', 'KEYCODE_TAB'])
        time.sleep(0.5)

    def reveal(self, text: str, swipes: int = 4, exact: bool = False, above: float = 1.0) -> None:
        """Scroll `text` into view by swiping up: Flutter leaves a control under the keyboard out of the hierarchy, and
        its sheets close on back, so hiding the keyboard is not an option there. With `above` below 1, it must also
        end above that share of the screen's height: a page's fixed bottom bar covers what is shown behind it."""
        for _ in range(swipes):
            if self.showing(text, exact=exact) and (above >= 1.0 or self._bottom(text, exact) <= above * self.ui.info[
                    'displayHeight']):
                return
            self.ui.swipe_ext('up', scale=0.4)
            time.sleep(0.8)
        self.wait_text(text, timeout=5, contains=not exact)

    def _bottom(self, text: str, exact: bool) -> int:
        """The lower edge, in pixels, of the element showing `text`."""
        pattern = f'(?is){re.escape(text)}' if exact else f'(?is).*{re.escape(text)}.*'
        found = self.ui(textMatches=pattern)
        found = found if found.exists else self.ui(descriptionMatches=pattern)
        return found.info['bounds']['bottom']

    def hide_keyboard(self) -> None:
        """Back, only while the keyboard shows: with no keyboard, back closes the app's sheet or screen instead."""
        # the keyboard's own window is in the hierarchy uiautomator dumps while it shows (dumpsys input_method's
        # mInputShown is gone from Android 17)
        if self._keyboard_shows():
            self.ui.press('back')
            # until it has gone: a tap while it slides away lands on whatever is under it (Fedilab's instance list)
            deadline = time.monotonic() + 5
            while self._keyboard_shows() and time.monotonic() < deadline:
                time.sleep(0.25)

    def _keyboard_shows(self) -> bool:
        """Whether the on-screen keyboard is up."""
        return bool(re.search(r'package="[^"]*inputmethod[^"]*"', self.ui.dump_hierarchy()))

    def type_into(self, field, text: str) -> None:
        """Replace what `field` holds with `text`."""
        field.click()
        field.clear_text()
        field.set_text(text)

    def screen_text(self) -> str:
        """What the screen shows, for a failure's detail: every text and content description in the hierarchy."""
        xml = self.ui.dump_hierarchy()
        parts = []
        for attribute in ('text="', 'content-desc="'):
            for chunk in xml.split(attribute)[1:]:
                value = chunk.split('"', 1)[0]
                if value:
                    parts.append(value)
        return ' | '.join(parts)

    def screenshot(self, path: Path) -> None:
        """The screen, and beside it the device log since the app launched and the view hierarchy: what went wrong
        underneath it, and what each control is called."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.ui.screenshot(str(path))
        path.with_suffix('.log').write_text(self.adb.shell(['logcat', '-d', '-v', 'time']))
        path.with_suffix('.xml').write_text(self.ui.dump_hierarchy())
