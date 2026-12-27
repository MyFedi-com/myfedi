"""Re-exports the sanitizer checks of tests/fuzz/targets/sanitizers.py under their old module name.

New code should import from tests.fuzz.targets instead.
"""

from tests.fuzz.targets.sanitizers import (check_allowlist_html,
                                           check_is_valid_xml_utf8,
                                           check_sanitize_svg_bytes)

__all__ = ['check_allowlist_html', 'check_is_valid_xml_utf8', 'check_sanitize_svg_bytes']
