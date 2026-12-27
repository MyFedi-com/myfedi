"""Collects every fuzz target into REGISTRY, keyed by target name.

There is one module per input surface, each with property checks and a TARGETS list. run_campaign, the corpus replay
(tests/test_utils_fuzz_corpus.py), the smoke campaign and the registry gate (tests/test_fuzz_registry.py) all read
REGISTRY. A new surface module must be added to SURFACE_MODULES; the gate fails if one is left out.

Nothing here imports atheris, because the corpus replay runs in the ordinary suite, under coverage.
"""

from tests.fuzz.targets import (ap_json, ap_models, api, branding, discovery, images, imports, markdown, nntp,
                                onion_media, podcasts, project_links, routes, sanitizers, sidebar, signatures, streaming,
                                theme_archives, tokens, urls, video_channels)
from tests.fuzz.targets._target import Target

SURFACE_MODULES = [sanitizers, signatures, ap_json, ap_models, markdown, urls, discovery, nntp, api, imports, images,
                  video_channels, podcasts, onion_media, branding, sidebar, project_links, routes, theme_archives,
                  streaming, tokens]


def collect(modules) -> dict[str, Target]:
    """name -> Target over every module's TARGETS.

    A duplicate name is an error: the two targets would share a corpus directory and replay against the wrong check.
    """
    registry = {}
    for module in modules:
        for target in module.TARGETS:
            if target.name in registry:
                raise ValueError(
                    f'fuzz target {target.name!r} is registered twice '
                    f'(again in {module.__name__})')
            registry[target.name] = target
    return registry


REGISTRY = collect(SURFACE_MODULES)

__all__ = ['REGISTRY', 'SURFACE_MODULES', 'Target', 'collect']
