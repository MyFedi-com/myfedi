"""app/plugins: the loader, the hook registry and the example plugin.

The registries are module globals that survive between tests, so every test here takes `clean_hooks` or
`clean_registry`, which empty them and put the application's own entries back afterwards.
"""
import os

import pytest
from unittest.mock import patch

from app.plugins import hooks


@pytest.fixture
def clean_hooks():
    """An empty hook registry for the test, and the app's own hooks restored after."""
    saved_hooks = {name: list(handlers) for name, handlers in hooks._hooks.items()}
    saved_plugin_hooks = {plugin: {hook: list(names) for hook, names in registered.items()}
                          for plugin, registered in hooks._plugin_hooks.items()}
    hooks.clear_hooks()
    yield
    hooks.clear_hooks()
    hooks._hooks.update(saved_hooks)
    hooks._plugin_hooks.update(saved_plugin_hooks)


@pytest.mark.parametrize('value', ['1', 'true', 'True', 'yes', 'TRUE'])
def test_a_debug_flag_in_any_common_spelling_registers_a_hook(app, clean_hooks, value):
    """Registration happens while a plugin is being imported, so an exception from reading the flag would make
    load_plugins skip every plugin, with only a log line to say so.
    """
    with patch.dict(os.environ, {'FLASK_DEBUG': value}):
        @hooks.hook('pinned_hook')
        def handler(data):
            return data

    assert hooks.get_registered_hooks()['pinned_hook'] == ['handler']


@pytest.mark.parametrize('value', ['0', '', 'false', 'no', 'nonsense'])
def test_a_flag_that_is_not_set_leaves_the_logging_off(app, clean_hooks, value):
    """A value nobody defined reads as off; it must not raise."""
    from app.plugins.hooks import debug_logging_enabled

    with patch.dict(os.environ, {'FLASK_DEBUG': value}):
        assert debug_logging_enabled() is False

        @hooks.hook('quiet_hook')
        def handler(data):
            return data

    assert hooks.get_registered_hooks()['quiet_hook'] == ['handler']


def test_the_flag_is_off_when_it_is_not_set_at_all(app, clean_hooks):
    from app.plugins.hooks import debug_logging_enabled
    environment = {key: value for key, value in os.environ.items() if key != 'FLASK_DEBUG'}

    with patch.dict(os.environ, environment, clear=True):
        assert debug_logging_enabled() is False


def test_a_plugin_loads_with_the_flag_in_a_word(app, clean_registry, example_dir):
    """The same through the loader, whose exception handler would hide a failure to read the flag."""
    from app import plugins

    with patch.dict(os.environ, {'FLASK_DEBUG': 'true'}):
        loaded = plugins.load_plugins(example_dir)

    assert 'example_plugin' in loaded
    assert loaded['example_plugin']['info']['name'] == 'Example Plugin'


def test_handlers_run_in_alphabetical_order_by_function_name(app, clean_hooks):
    """The handlers are registered in reverse, so registration order cannot pass."""
    order = []

    @hooks.hook('ordered')
    def zulu(data):
        order.append('zulu')
        return data + ['zulu']

    @hooks.hook('ordered')
    def alpha(data):
        order.append('alpha')
        return data + ['alpha']

    result = hooks.fire_hook('ordered', [])

    assert order == ['alpha', 'zulu']
    assert result == ['alpha', 'zulu']


def test_each_handler_receives_what_the_last_one_returned(app, clean_hooks):
    @hooks.hook('chained')
    def a_first(data):
        return data + '-first'

    @hooks.hook('chained')
    def b_second(data):
        return data + '-second'

    assert hooks.fire_hook('chained', 'start') == 'start-first-second'


def test_keyword_arguments_reach_every_handler(app, clean_hooks):
    seen = []

    @hooks.hook('kwargs')
    def handler(data, **kwargs):
        seen.append(kwargs)
        return data

    hooks.fire_hook('kwargs', 'x', source='api', user_id=7)

    assert seen == [{'source': 'api', 'user_id': 7}]


def test_firing_a_hook_nobody_registered_returns_the_data_unchanged(app, clean_hooks):
    """So a call site can fire its hook without asking whether any plugin is installed."""
    assert hooks.fire_hook('nobody_listens', {'title': 'x'}) == {'title': 'x'}
    assert hooks.fire_hook('nobody_listens') is None


def test_a_handler_that_raises_is_isolated_and_logged(app, clean_hooks, caplog):
    """One failing plugin must not stop the others: the value carries on from the last handler that worked, and the
    log tells the operator which one failed.
    """
    @hooks.hook('explosive')
    def a_first(data):
        return data + ['first']

    @hooks.hook('explosive')
    def b_boom(data):
        raise RuntimeError('plugin exploded')

    @hooks.hook('explosive')
    def c_last(data):
        return data + ['last']

    with caplog.at_level('ERROR', logger='app.plugins.hooks'):
        assert hooks.fire_hook('explosive', []) == ['first', 'last']

    assert 'b_boom' in caplog.text
    assert 'plugin exploded' in caplog.text


def test_a_handler_that_returns_nothing_leaves_the_data_unchanged(app, clean_hooks):
    """A handler that forgets to return must not hand None to every later handler and to the caller."""
    seen = []

    @hooks.hook('forgetful')
    def a_forgets(data):
        return None

    @hooks.hook('forgetful')
    def b_after(data):
        seen.append(data)
        return data

    assert hooks.fire_hook('forgetful', {'title': 'x'}) == {'title': 'x'}
    assert seen == [{'title': 'x'}]


def test_the_decorator_returns_a_wrapper_that_still_calls_the_function(app, clean_hooks):
    """The decorated name stays callable in the plugin's own module and keeps its name."""
    @hooks.hook('wrapped')
    def handler(data):
        return data.upper()

    assert handler('x') == 'X'
    assert handler.__name__ == 'handler'
    assert hooks.get_registered_hooks()['wrapped'] == ['handler']


def test_a_hook_registered_from_a_plugin_module_is_attributed_to_it(app, clean_hooks):
    """The plugin's name is read from the function's `__module__`, so the test sets the one a real plugin would have."""
    def handler(data):
        return data

    handler.__module__ = 'app.plugins.some_plugin'
    hooks.hook('attributed')(handler)

    assert hooks.get_plugin_hooks() == {'some_plugin': {'attributed': ['handler']}}


@pytest.mark.parametrize('module_name', ['tests.test_plugins', 'app.plugins', None,
                                         'app.pluginsmore.thing'])
def test_a_hook_registered_from_anywhere_else_is_attributed_to_nobody(app, clean_hooks,
                                                                      module_name):
    """The last name merely starts with the same letters. The hook registers all the same."""
    def handler(data):
        return data

    handler.__module__ = module_name
    hooks.hook('unattributed')(handler)

    assert hooks.get_plugin_hooks() == {}
    assert hooks.get_registered_hooks()['unattributed'] == ['handler']


def test_a_plugin_registering_several_hooks_is_recorded_once(app, clean_hooks):
    hooks.register_plugin_hook('a_plugin', 'first_hook', 'one')
    hooks.register_plugin_hook('a_plugin', 'first_hook', 'two')
    hooks.register_plugin_hook('a_plugin', 'second_hook', 'three')
    hooks.register_plugin_hook('other_plugin', 'first_hook', 'four')

    assert hooks.get_plugin_hooks() == {
        'a_plugin': {'first_hook': ['one', 'two'], 'second_hook': ['three']},
        'other_plugin': {'first_hook': ['four']},
    }


def test_the_registries_are_handed_out_as_copies(app, clean_hooks):
    """A caller that changes what it gets back must not change the registry."""
    hooks.register_plugin_hook('a_plugin', 'a_hook', 'one')

    handed_out = hooks.get_plugin_hooks()
    handed_out['a_plugin'] = {'tampered': ['x']}

    assert hooks.get_plugin_hooks() == {'a_plugin': {'a_hook': ['one']}}


def test_registered_hooks_are_reported_sorted_by_name(app, clean_hooks):
    @hooks.hook('reported')
    def zulu(data):
        return data

    @hooks.hook('reported')
    def alpha(data):
        return data

    assert hooks.get_registered_hooks() == {'reported': ['alpha', 'zulu']}


def test_clearing_empties_both_registries(app, clean_hooks):
    @hooks.hook('cleared')
    def handler(data):
        return data

    hooks.register_plugin_hook('a_plugin', 'cleared', 'handler')
    hooks.clear_hooks()

    assert hooks.get_registered_hooks() == {}
    assert hooks.get_plugin_hooks() == {}


@pytest.fixture
def clean_registry(clean_hooks):
    """The app.plugins module with no plugins loaded and no hooks, both restored after. load_plugins adds to the
    registry, so a test's plugins would otherwise stay visible to later tests.
    """
    from app import plugins
    saved = dict(plugins._loaded_plugins)
    plugins._loaded_plugins.clear()
    yield plugins
    plugins._loaded_plugins.clear()
    plugins._loaded_plugins.update(saved)


@pytest.fixture
def example_dir(tmp_path):
    """A plugins directory holding the example plugin under a name the loader takes. In the tree its folder starts
    with an underscore, which the loader skips: it is there for authors to copy, not to run.
    """
    import shutil
    from pathlib import Path
    import app.plugins
    source = Path(app.plugins.__file__).parent / '_example_plugin' / '__init__.py'
    (tmp_path / 'example_plugin').mkdir()
    shutil.copy(source, tmp_path / 'example_plugin' / '__init__.py')
    return str(tmp_path)


def _write_plugin(directory, name, body):
    """Make a plugin folder whose `__init__.py` is `body`."""
    plugin_dir = directory / name
    plugin_dir.mkdir()
    (plugin_dir / '__init__.py').write_text(body)
    return plugin_dir


def test_the_loader_finds_the_example_plugin_and_reads_its_metadata(app, clean_registry, example_dir):
    plugins = clean_registry

    loaded = plugins.load_plugins(example_dir)

    assert 'example_plugin' in loaded
    info = plugins.get_plugin_info('example_plugin')
    assert info['name'] == 'Example Plugin'
    assert info['license'] == 'AGPL-3.0'
    assert loaded['example_plugin']['path'].endswith('example_plugin')
    # the example in the tree is the source of that copy
    from app.plugins import _example_plugin
    assert _example_plugin.plugin_info() == info


def test_a_missing_plugins_directory_is_reported_and_empty(app, clean_registry, tmp_path):
    plugins = clean_registry

    assert plugins.load_plugins(str(tmp_path / 'does-not-exist')) == {}


def test_files_and_underscored_directories_are_not_plugins(app, clean_registry, tmp_path):
    """The underscore rule is also what keeps __pycache__ out."""
    plugins = clean_registry
    (tmp_path / 'notaplugin.py').write_text('raise RuntimeError("should not run")')
    # A working plugin: one that raised would be skipped by the loader's exception handler instead
    _write_plugin(tmp_path, '_private', 'def plugin_info():\n    return {"name": "Private"}\n')
    _write_plugin(tmp_path, 'real_plugin', 'def plugin_info():\n    return {"name": "Real"}\n')

    loaded = plugins.load_plugins(str(tmp_path))

    assert sorted(loaded) == ['real_plugin']


def test_a_directory_without_an_init_is_not_a_plugin(app, clean_registry, tmp_path):
    plugins = clean_registry
    (tmp_path / 'empty_plugin').mkdir()

    assert plugins.load_plugins(str(tmp_path)) == {}


def test_a_plugin_that_raises_on_import_is_logged_and_skipped(app, clean_registry, tmp_path):
    """One bad plugin must not stop the good one beside it."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'broken_plugin', 'raise RuntimeError("bad plugin")')
    _write_plugin(tmp_path, 'good_plugin', 'def plugin_info():\n    return {"name": "Good"}\n')

    loaded = plugins.load_plugins(str(tmp_path))

    assert sorted(loaded) == ['good_plugin']


def test_a_plugin_with_no_metadata_still_loads(app, clean_registry, tmp_path):
    """`plugin_info` is optional."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'bare_plugin', 'VALUE = 1\n')

    loaded = plugins.load_plugins(str(tmp_path))

    assert loaded['bare_plugin']['info'] == {}
    assert plugins.get_plugin_info('bare_plugin') == {}


def test_asking_about_a_plugin_that_is_not_loaded_gives_nothing(app, clean_registry):
    plugins = clean_registry

    assert plugins.get_plugin_info('no_such_plugin') == {}


def test_the_loaded_plugin_list_is_handed_out_as_a_copy(app, clean_registry, tmp_path):
    """Neither load_plugins nor get_loaded_plugins may let a caller edit the registry."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'a_plugin', 'def plugin_info():\n    return {"name": "A"}\n')
    returned = plugins.load_plugins(str(tmp_path))

    copy = plugins.get_loaded_plugins()
    copy['tampered'] = {}
    returned['tampered_too'] = {}

    assert returned is not plugins._loaded_plugins
    assert sorted(plugins.get_loaded_plugins()) == ['a_plugin']


def test_loading_twice_accumulates_rather_than_replacing(app, clean_registry, tmp_path):
    plugins = clean_registry
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    _write_plugin(first, 'one_plugin', 'def plugin_info():\n    return {"name": "One"}\n')
    _write_plugin(second, 'two_plugin', 'def plugin_info():\n    return {"name": "Two"}\n')

    plugins.load_plugins(str(first))
    loaded = plugins.load_plugins(str(second))

    assert sorted(loaded) == ['one_plugin', 'two_plugin']


def test_reloading_a_plugin_that_was_never_loaded_answers_false(app, clean_registry):
    plugins = clean_registry

    assert plugins.reload_plugin('no_such_plugin') is False


def test_reloading_picks_up_the_new_code_and_the_new_metadata(app, clean_registry, tmp_path):
    plugins = clean_registry
    plugin_dir = _write_plugin(tmp_path, 'changing_plugin',
                               'VALUE = "before"\n'
                               'def plugin_info():\n    return {"name": "Before"}\n')
    plugins.load_plugins(str(tmp_path))
    assert plugins.get_plugin_info('changing_plugin') == {'name': 'Before'}

    (plugin_dir / '__init__.py').write_text(
        'VALUE = "after"\n'
        'def plugin_info():\n    return {"name": "After"}\n')

    assert plugins.reload_plugin('changing_plugin') is True
    assert plugins.get_plugin_info('changing_plugin') == {'name': 'After'}
    assert plugins.get_loaded_plugins()['changing_plugin']['module'].VALUE == 'after'


def test_reloading_replaces_a_plugins_hooks_rather_than_doubling_them(app, clean_registry, tmp_path):
    """The reloaded module registers its hooks again, so without a cleanup each handler would run twice."""
    plugins = clean_registry
    body = ('from app.plugins.hooks import hook\n'
            '@hook("reloaded_hook")\n'
            'def a_handler(data):\n'
            '    return data\n'
            'def plugin_info():\n    return {"name": "Hooked"}\n')
    _write_plugin(tmp_path, 'hooked_plugin', body)
    plugins.load_plugins(str(tmp_path))
    assert hooks.get_registered_hooks()['reloaded_hook'] == ['a_handler']

    assert plugins.reload_plugin('hooked_plugin') is True

    assert hooks.get_registered_hooks()['reloaded_hook'] == ['a_handler']
    assert hooks.get_plugin_hooks()['hooked_plugin'] == {'reloaded_hook': ['a_handler']}


def test_reloading_a_plugin_whose_last_hook_goes_removes_the_hook_entirely(app,
                                                                           clean_registry,
                                                                           tmp_path):
    """The plugin is the hook's only registrant and its new version drops it."""
    plugins = clean_registry
    plugin_dir = _write_plugin(tmp_path, 'shrinking_plugin',
                               'from app.plugins.hooks import hook\n'
                               '@hook("going_away")\n'
                               'def a_handler(data):\n'
                               '    return data\n')
    plugins.load_plugins(str(tmp_path))
    assert 'going_away' in hooks.get_registered_hooks()

    (plugin_dir / '__init__.py').write_text('VALUE = 1\n')

    assert plugins.reload_plugin('shrinking_plugin') is True
    assert 'going_away' not in hooks.get_registered_hooks()


def test_another_plugins_handler_survives_a_reload(app, clean_registry, tmp_path):
    """The cleanup must remove only the reloaded plugin's handlers from a shared hook."""
    plugins = clean_registry
    shared = ('from app.plugins.hooks import hook\n'
              '@hook("shared_hook")\n'
              'def {name}(data):\n'
              '    return data\n')
    _write_plugin(tmp_path, 'first_plugin', shared.format(name='a_first'))
    _write_plugin(tmp_path, 'second_plugin', shared.format(name='b_second'))
    plugins.load_plugins(str(tmp_path))
    assert hooks.get_registered_hooks()['shared_hook'] == ['a_first', 'b_second']

    assert plugins.reload_plugin('first_plugin') is True

    assert hooks.get_registered_hooks()['shared_hook'] == ['a_first', 'b_second']


def test_a_reload_that_fails_answers_false_and_does_not_restore_the_plugin(app,
                                                                           clean_registry,
                                                                           tmp_path):
    """The plugin leaves the registry before it is imported again, so one that no longer imports is gone rather than
    stale.
    """
    plugins = clean_registry
    plugin_dir = _write_plugin(tmp_path, 'doomed_plugin',
                               'def plugin_info():\n    return {"name": "Fine"}\n')
    plugins.load_plugins(str(tmp_path))

    (plugin_dir / '__init__.py').write_text('raise RuntimeError("no longer importable")')

    assert plugins.reload_plugin('doomed_plugin') is False
    assert plugins.get_plugin_info('doomed_plugin') == {}


def test_a_reload_whose_file_has_vanished_answers_false(app, clean_registry, tmp_path):
    plugins = clean_registry
    plugin_dir = _write_plugin(tmp_path, 'vanishing_plugin', 'VALUE = 1\n')
    plugins.load_plugins(str(tmp_path))

    (plugin_dir / '__init__.py').unlink()

    assert plugins.reload_plugin('vanishing_plugin') is False


def test_the_default_load_skips_the_example_plugin(app, clean_registry):
    """The example must run on no instance: under FLASK_DEBUG it prints user names, post titles and webhook payloads
    to the log.
    """
    plugins = clean_registry

    loaded = plugins.load_plugins()

    assert 'example_plugin' not in loaded
    assert '_example_plugin' not in loaded
    assert hooks.get_registered_hooks() == {}


def test_the_example_plugin_registers_every_hook_it_documents(app, clean_registry, example_dir):
    """Plugin authors copy this file, so a hook dropped from it is a hook no new plugin knows about."""
    from app import plugins

    plugins.load_plugins(example_dir)

    assert hooks.get_registered_hooks() == {
        'after_post_create': ['example_after_post_creation'],
        'before_post_create': ['example_before_post_creation'],
        'new_local_community': ['example_new_local_community'],
        'new_modlog_item': ['example_new_modlog_item'],
        'new_registration_for_approval': ['example_new_registration_for_approval'],
        'new_remote_community': ['example_new_remote_community'],
        'new_user': ['example_new_user'],
        'webhook': ['example_webhook'],
    }


@pytest.mark.parametrize('flag', ['1', '0'])
def test_every_example_handler_returns_what_it_was_given(app, clean_hooks, flag):
    """Under FLASK_DEBUG the handlers also print. One that swallowed its argument would break every plugin after it."""
    from types import SimpleNamespace
    from app.plugins import _example_plugin as example_plugin

    post_data = {'title': 'a post', 'content': 'x' * 80}
    post = SimpleNamespace(title='a post')
    user = SimpleNamespace(user_name='alice')
    application = SimpleNamespace(user=SimpleNamespace(user_name='alice'))
    community = SimpleNamespace(lemmy_link=lambda: '!c@remote.example')
    modlog_item = SimpleNamespace(type='mod', action_to_str=lambda: 'Removed A Post')

    with patch.dict(os.environ, {'FLASK_DEBUG': flag}):
        assert example_plugin.example_new_modlog_item(modlog_item) is modlog_item
        assert example_plugin.example_before_post_creation(post_data) is post_data
        assert example_plugin.example_after_post_creation(post) is post
        assert example_plugin.example_new_user(user) is user
        assert example_plugin.example_new_registration_for_approval(application) is application
        assert example_plugin.example_new_remote_community(community) is community
        assert example_plugin.example_new_local_community(community) is community
        assert example_plugin.example_webhook({'event': 'x'}) == {'event': 'x'}


def test_the_after_post_handler_tolerates_being_given_nothing(app, clean_hooks):
    """Neither no data nor data without a title may raise, with printing on."""
    from app.plugins import _example_plugin as example_plugin

    with patch.dict(os.environ, {'FLASK_DEBUG': '1'}):
        assert example_plugin.example_after_post_creation(None) is None
        titleless = object()
        assert example_plugin.example_after_post_creation(titleless) is titleless


def test_a_plugin_spec_that_cannot_be_built_is_skipped(app, clean_registry, tmp_path):
    """importlib is patched because no file a test can write gives a None spec."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'unspeccable_plugin', 'VALUE = 1\n')

    with patch('app.plugins.importlib.util.spec_from_file_location', return_value=None):
        assert plugins.load_plugins(str(tmp_path)) == {}


def test_a_reload_whose_spec_cannot_be_built_answers_false(app, clean_registry, tmp_path):
    """reload_plugin has its own copy of the loader's guard."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'unspeccable_plugin', 'VALUE = 1\n')
    plugins.load_plugins(str(tmp_path))

    with patch('app.plugins.importlib.util.spec_from_file_location', return_value=None):
        assert plugins.reload_plugin('unspeccable_plugin') is False


def test_a_reload_skips_a_recorded_hook_that_is_no_longer_registered(app, clean_registry,
                                                                     tmp_path):
    """`_plugin_hooks` remembers what a plugin registered and `_hooks` holds what is registered now. Nothing public
    makes them disagree, so the test removes the handler from `_hooks` directly.
    """
    plugins = clean_registry
    body = ('from app.plugins.hooks import hook\n'
            '@hook("recorded_hook")\n'
            'def a_handler(data):\n'
            '    return data\n')
    _write_plugin(tmp_path, 'disagreeing_plugin', body)
    plugins.load_plugins(str(tmp_path))
    assert hooks.get_plugin_hooks()['disagreeing_plugin'] == {'recorded_hook': ['a_handler']}

    del hooks._hooks['recorded_hook']

    assert plugins.reload_plugin('disagreeing_plugin') is True
    assert hooks.get_registered_hooks()['recorded_hook'] == ['a_handler']


def test_a_hook_registers_even_when_its_attribution_fails(app, clean_hooks):
    """Only the bookkeeping fails here. The registration call is made to raise because a callable whose `__module__`
    raises would fail later, in `functools.wraps`.
    """
    with patch('app.plugins.hooks.register_plugin_hook',
               side_effect=RuntimeError('registry unavailable')):
        def handler(data):
            return data

        handler.__module__ = 'app.plugins.some_plugin'
        hooks.hook('attribution_fails')(handler)

    assert hooks.get_registered_hooks()['attribution_fails'] == ['handler']
    assert hooks.get_plugin_hooks() == {}


@pytest.mark.parametrize('value, logs', [
    ('1', True), ('true', True), ('True', True), ('YES', True), ('on', True),
    ('0', False), ('false', False), ('nonsense', False), ('', False),
])
def test_the_debug_flag_decides_whether_registration_is_logged(app, clean_hooks, caplog,
                                                               value, logs):
    """The logging is all the flag controls: the hook registers either way."""
    caplog.set_level('INFO', logger='app.plugins.hooks')

    with patch.dict(os.environ, {'FLASK_DEBUG': value}):
        @hooks.hook('logged_hook')
        def handler(data):
            return data

    logged = any("Registered hook 'logged_hook'" in record.message for record in caplog.records)
    assert logged is logs


def test_the_loader_says_which_plugin_has_no_init_file(app, clean_registry, tmp_path, caplog):
    """Without the check the log would report a failed import, which sends the reader looking in the wrong place."""
    plugins = clean_registry
    caplog.set_level('WARNING', logger='app.plugins')
    (tmp_path / 'empty_plugin').mkdir()

    assert plugins.load_plugins(str(tmp_path)) == {}

    assert any('missing __init__.py' in record.message for record in caplog.records)
    assert not any('Failed to load plugin' in record.message for record in caplog.records)


def test_the_loader_says_when_a_spec_cannot_be_built(app, clean_registry, tmp_path, caplog):
    """Only the message tells whether the import machinery refused or the plugin's own code raised."""
    plugins = clean_registry
    caplog.set_level('ERROR', logger='app.plugins')
    _write_plugin(tmp_path, 'unspeccable_plugin', 'VALUE = 1\n')

    with patch('app.plugins.importlib.util.spec_from_file_location', return_value=None):
        assert plugins.load_plugins(str(tmp_path)) == {}

    assert any('Could not load plugin spec' in record.message for record in caplog.records)
    assert not any('Failed to load plugin' in record.message for record in caplog.records)


def test_a_reload_whose_spec_cannot_be_built_says_nothing_about_a_failure(app, clean_registry,
                                                                          tmp_path, caplog):
    """Nothing went wrong in the plugin's code, so no failure is logged."""
    plugins = clean_registry
    _write_plugin(tmp_path, 'unspeccable_plugin', 'VALUE = 1\n')
    plugins.load_plugins(str(tmp_path))
    caplog.set_level('ERROR', logger='app.plugins')

    with patch('app.plugins.importlib.util.spec_from_file_location', return_value=None):
        assert plugins.reload_plugin('unspeccable_plugin') is False

    assert not any('Failed to reload plugin' in record.message for record in caplog.records)


def test_four_guards_in_this_package_are_belt_and_braces(app, clean_registry, tmp_path):
    """Each of these guards has a second line of defence with the same visible result, so removing one alone changes
    nothing. The behaviour is asserted for the last three, so losing both is caught. For the name check only the reason
    it is redundant is asserted.
    """
    plugins = clean_registry

    # The name check: a module name with the prefix always has the two dots
    assert 'app.plugins.'.count('.') == 2

    # The directory check: a file has no __init__.py either
    (tmp_path / 'notaplugin.py').write_text('VALUE = 1\n')
    assert plugins.load_plugins(str(tmp_path)) == {}
    assert not (tmp_path / 'notaplugin.py' / '__init__.py').exists()

    # The not-loaded check in reload_plugin: its exception handler also answers False
    assert plugins.reload_plugin('never_loaded') is False

    # The no-data check in the example's after-create handler: None has no title either
    from app.plugins import _example_plugin as example_plugin
    with patch.dict(os.environ, {'FLASK_DEBUG': '1'}):
        assert example_plugin.example_after_post_creation(None) is None
