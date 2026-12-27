"""Re-exports the sanitizer checks of tests/fuzz/targets/sanitizers.py under a second module name. Nothing in this
repository imports it: use tests.fuzz.targets.
"""

from tests.fuzz.targets.sanitizers import (check_allowlist_html,
                                           check_is_valid_xml_utf8,
                                           check_sanitize_svg_bytes)

__all__ = ['check_allowlist_html', 'check_is_valid_xml_utf8', 'check_sanitize_svg_bytes']
