"""Finding a community's rules in its description (app/rules_text.py)."""
import os
import time

import pytest

from app.rules_text import RULE_WORDS, rules_section, without_rules
from app.utils import markdown_to_html


@pytest.mark.parametrize('level', range(1, 7))
def test_a_heading_of_any_level_starts_the_rules(level):
    html = f'<p>About us.</p><h{level}>Rules</h{level}><ol><li>Be kind</li></ol>'
    assert rules_section(html) == '<ol><li>Be kind</li></ol>'


@pytest.mark.parametrize('heading', ['Rules', 'RULES:', 'Community rules', 'The Rules', '1. Rule list', 'Rules &amp; tips',
                                     '<em>Rules</em>', 'Our\nrules'])
def test_headings_that_name_the_rules(heading):
    assert rules_section(f'<h2>{heading}</h2><p>Be kind</p>') == '<p>Be kind</p>'


@pytest.mark.parametrize('heading', ['Ruler', 'Unruly', 'Rulebreakers', 'About', '', '规'])
def test_headings_that_do_not(heading):
    assert rules_section(f'<h2>{heading}</h2><p>Be kind</p>') is None


@pytest.mark.parametrize('bold', ['<p><strong>Rules</strong></p>', '<p><b>Rules:</b></p>', '<p><strong>Rules</strong>:</p>',
                                  '<p> <strong>Community <em>rules</em></strong> </p>'])
def test_a_paragraph_that_is_all_bold_is_a_heading(bold):
    assert rules_section(f'<p>Hi</p>{bold}<ul><li>Be kind</li></ul>') == '<ul><li>Be kind</li></ul>'


@pytest.mark.parametrize('paragraph', ['<p><strong>Rules</strong> are few</p>', '<p>Rules</p>', '<p></p>',
                                       '<blockquote><h2>Rules</h2></blockquote>', '<ul><li><strong>Rules</strong></li></ul>'])
def test_other_text_is_not_a_heading(paragraph):
    assert rules_section(f'{paragraph}<p>Be kind</p>') is None


def test_the_section_keeps_deeper_headings_and_ends_at_its_own_level():
    html = '<h2>Rules</h2><p>a</p><h3>Bans</h3><p>b</p><p><strong>Bold</strong></p><p>c</p><h2>Links</h2><p>d</p>'
    assert rules_section(html) == '<p>a</p><h3>Bans</h3><p>b</p><p><strong>Bold</strong></p><p>c</p>'


def test_the_section_ends_at_a_higher_heading():
    assert rules_section('<h3>Rules</h3><p>a</p><h1>Links</h1><p>b</p>') == '<p>a</p>'


@pytest.mark.parametrize('after', ['<p><strong>Links</strong></p>', '<h6>Links</h6>'])
def test_a_bold_section_ends_at_the_next_bold_paragraph_or_heading(after):
    assert rules_section(f'<p><strong>Rules</strong></p><p>a</p>{after}<p>b</p>') == '<p>a</p>'


def test_several_sections_come_in_order_with_their_headings():
    html = '<h2>Rules</h2><p>a</p><h2>Links</h2><p>b</p><h2>Posting rules</h2><p>c</p>'
    assert rules_section(html) == '<h2>Rules</h2><p>a</p><h2>Posting rules</h2><p>c</p>'


def test_a_rules_heading_inside_the_rules_does_not_start_another_section():
    assert rules_section('<h2>Rules</h2><h3>Rule 1</h3><p>a</p>') == '<h3>Rule 1</h3><p>a</p>'


@pytest.mark.parametrize('html', ['<h2>Rules</h2>', '<h2>Rules</h2> \n', '<p><strong>Rules</strong></p><p><strong>1. Be kind</strong></p>'])
def test_a_heading_with_nothing_under_it_is_no_section(html):
    assert rules_section(html) is None
    assert without_rules(html) == html


def test_a_picture_alone_is_content():
    assert rules_section('<h2>Rules</h2><p><img src="https://a.example/rules.png"/></p>') is not None


@pytest.mark.parametrize('html', ['', None, 'plain text'])
def test_nothing_to_find(html):
    assert rules_section(html) is None
    assert without_rules(html) == (html or '')


def test_a_description_wrapped_in_one_element_is_looked_into():
    assert rules_section('<div>\n<div><h2>Rules</h2><p>a</p></div></div>') == '<p>a</p>'


def test_mbins_form(app):
    """Mbin federates the description with `### Rules` and the rules appended (its GroupFactory)."""
    with app.test_request_context('/'):
        html = markdown_to_html('We talk about tea.\r\n\r\n### Rules\r\n\r\n1. Be kind\r\n2. No coffee')
    section = rules_section(html)
    assert 'Be kind' in section and 'No coffee' in section and 'about tea' not in section
    assert 'about tea' in without_rules(html) and 'Be kind' not in without_rules(html)


def test_without_rules_leaves_the_rest_as_it_was():
    html = '<p>a &amp; b</p><h2>Rules</h2><p>c</p><h2>Links</h2><p><a href="https://a.example/">d</a></p>'
    assert without_rules(html) == '<p>a &amp; b</p><h2>Links</h2><p><a href="https://a.example/">d</a></p>'
    assert without_rules('<h2>Rules</h2><p>c</p>') == ''


def test_every_language_of_the_interface_has_its_words(app):
    shipped = {name for name in os.listdir(os.path.join(app.root_path, 'translations'))
               if os.path.isdir(os.path.join(app.root_path, 'translations', name))}
    assert shipped and shipped <= set(RULE_WORDS)


@pytest.mark.parametrize('word', [word for words in RULE_WORDS.values() for word in words])
def test_each_word_is_found(word):
    assert rules_section(f'<h2>{word.upper()}</h2><p>a</p>') == '<p>a</p>'


@pytest.mark.parametrize('heading', ['コミュニティのルール', '本版规则', 'Les règles du groupe', 'Quy tắc cộng đồng'])
def test_words_inside_a_longer_heading(heading):
    assert rules_section(f'<h2>{heading}</h2><p>a</p>') == '<p>a</p>'


@pytest.mark.parametrize('piece', ['<h2>Rules</h2><p>a</p>', '<h2>x</h2>', '<p><strong>x</strong></p>', '<p><b>', '<div>'])
def test_time_grows_with_the_length_and_no_faster(piece):
    def seconds(count):
        html = piece * count
        started = time.process_time()
        rules_section(html)
        without_rules(html)
        return time.process_time() - started
    seconds(100)
    small, large = min(seconds(1000) for _ in range(3)), min(seconds(8000) for _ in range(3))
    assert large < max(small, 0.005) * 8 * 4   # quadratic would be 64 times
