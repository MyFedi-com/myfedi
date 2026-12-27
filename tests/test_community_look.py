"""A local community's appearance (app/community_look.py): checking and reading it, the appearance page and its sidebar
buttons, and the community page honouring the header, banner, sidebar order, sort and mode.
"""
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app import db
from app import community_look as look
from app.community_look import HEADER_STYLES
from app.models import File
from tests import test_token_sets
from tests.factories import make_post
from tests.test_modern_ui import configure
from tests.test_profile_customization import signed_in

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def world(app, db_session):
    """The communities and users of test_token_sets' `world`, on the modern UI."""
    made = test_token_sets.world.__wrapped__(app, db_session)
    configure(default_ui='modern')
    return made


def page(response):
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser')


class TestReading:
    """The stored appearance is not trusted: what is not allowed reads as the default, and long text is cut."""
    def test_defaults_and_untrusted_values(self, world):
        community = world['community']
        assert look.look_of(community) == look.DEFAULT_LOOK
        community.appearance = {'header': 'neon', 'banner_alt': 7, 'banner_decorative': 'yes',
                                'banner_focus': [50, 101], 'sidebar': ['x']}
        assert look.look_of(community) == look.DEFAULT_LOOK
        community.appearance = 'not a dict'
        assert look.look_of(community) == look.DEFAULT_LOOK
        community.appearance = {'header': 'plain', 'banner_alt': 'a' * 600, 'banner_decorative': True,
                                'banner_focus': [0, 100], 'sidebar': 'x' * 500}
        read = look.look_of(community)
        assert read['header'] == 'plain' and len(read['banner_alt']) == 500 and read['banner_decorative'] is True
        assert read['banner_focus'] == [0, 100] and len(read['sidebar']) == 400
        assert look._focus([True, 1]) is None and look._focus((3, 4)) == [3, 4] and look._focus([1]) is None

    @pytest.mark.parametrize('changes', [{'header': 'neon'}, {'banner_alt': 'a' * 501}, {'banner_alt': 3},
                                         {'banner_decorative': 'yes'}, {'banner_focus': [1, 200]},
                                         {'sidebar': 1}, {'sidebar': 'x' * 401}, {'colour': 'red'}])
    def test_with_look_refuses_what_is_not_allowed(self, world, changes):
        with pytest.raises(ValueError):
            look.with_look(world['community'], **changes)

    def test_the_sidebar_order(self, world):
        community = world['community']
        assert look.sidebar_of(community) == [(name, True) for name in look.SIDEBAR_BOXES]
        community.appearance = {'sidebar': 'community_feeds,-about_community,community_feeds,nonsense'}
        assert look.sidebar_of(community)[:2] == [('community_feeds', True), ('about_community', False)]
        assert look.shown_boxes(community)[0] == 'community_feeds' and 'about_community' not in look.shown_boxes(community)
        assert look.sidebar_changed(community, 'up', 'about_community').startswith('-about_community,community_feeds')
        assert look.sidebar_changed(community, 'toggle', 'about_community').startswith('community_feeds,about_community')
        assert look.sidebar_changed(community, 'jump', 'about_community') is None
        assert look.sidebar_changed(community, 'up', 'actions') is None

    def test_defaults_read_only_known_values(self, world):
        community = world['community']
        community.default_sort, community.default_mode = 'sideways', 'radio'
        assert look.default_sort(community) is None and look.default_mode(community) is None
        community.default_sort, community.default_mode = 'new', 'tube'
        assert look.default_sort(community) == 'new' and look.default_mode(community) == 'tube'


class TestTheAppearancePage:
    """/community/<id>/appearance, where a moderator changes the look."""
    def url(self, world):
        return f"/community/{world['community'].id}/appearance"

    def test_only_its_moderators(self, app, world):
        client, token = signed_in(app, world['member'])
        assert client.get(self.url(world)).status_code == 404
        assert client.post(self.url(world) + '/sidebar', data={'csrf_token': token, 'op': 'up',
                                                                'box': 'community_feeds'}).status_code == 404
        assert client.get(f"/community/{world['remote'].id}/appearance").status_code == 404
        assert client.get('/community/99999999999/appearance').status_code == 404

    def test_saving_the_appearance(self, app, world):
        client, token = signed_in(app, world['mod'])
        shown = page(client.get(self.url(world)))
        assert shown.find(id='theme-link')['href'] == f"/community/{world['community'].id}/appearance/theme"
        response = client.post(self.url(world), data={
            'csrf_token': token, 'header': 'compact', 'banner_alt': ' Oak shavings ', 'banner_focus_x': '20',
            'banner_focus_y': '80', 'default_sort': 'new', 'default_layout': 'masonry', 'default_mode': 'tube'})
        assert response.status_code == 302
        db.session.expire_all()
        community = world['community']
        assert look.look_of(community)['header'] == 'compact' and look.look_of(community)['banner_alt'] == 'Oak shavings'
        assert look.look_of(community)['banner_focus'] == [20, 80]
        assert (community.default_sort, community.default_layout, community.default_mode) == ('new', 'masonry', 'tube')
        response = client.post(self.url(world), data={'csrf_token': token, 'header': 'banner', 'banner_focus_x': '50',
                                                      'banner_focus_y': '50'})
        db.session.expire_all()
        assert (community.default_sort, community.default_layout, community.default_mode) == (None, '', None)

    def test_mistakes_are_named_and_nothing_is_saved(self, app, world):
        world['community'].image = File(source_url='https://cdn.example/banner.jpg')
        db.session.commit()
        client, token = signed_in(app, world['mod'])
        response = client.post(self.url(world), data={
            'csrf_token': token, 'header': 'neon', 'banner_alt': '', 'banner_focus_x': 'x', 'banner_focus_y': '101',
            'default_sort': 'sideways', 'default_layout': 'grid', 'default_mode': 'radio'})
        assert response.status_code == 400
        errors = page(response).find(class_='m-error-summary').get_text()
        for message in ('Choose a header style.', 'Describe the banner, or say it is only decoration.',
                        'Each is a whole number from 0 to 100.', 'Choose one of the options.'):
            assert message in errors
        long = client.post(self.url(world), data={'csrf_token': token, 'header': 'banner', 'banner_alt': 'a' * 501,
                                                  'banner_focus_x': '1', 'banner_focus_y': '1'})
        assert 'At most 500 characters.' in long.get_data(as_text=True)
        db.session.expire_all()
        assert world['community'].appearance is None
        decorative = client.post(self.url(world), data={'csrf_token': token, 'header': 'banner', 'banner_decorative': '1',
                                                        'banner_focus_x': '1', 'banner_focus_y': '1'})
        assert decorative.status_code == 302

    def test_the_sidebar_buttons(self, app, world):
        client, token = signed_in(app, world['mod'])
        url = self.url(world) + '/sidebar'
        assert client.post(url, data={'csrf_token': token, 'op': 'up', 'box': 'community_feeds'}).status_code == 302
        assert client.post(url, data={'csrf_token': token, 'op': 'toggle', 'box': 'about_community'}).status_code == 302
        db.session.expire_all()
        assert look.sidebar_of(world['community'])[2:4] == [('community_feeds', True), ('about_community', False)] or \
            ('about_community', False) in look.sidebar_of(world['community'])
        for bad in ({'op': 'jump', 'box': 'about_community'}, {'op': 'up', 'box': 'actions'}, {}):
            assert client.post(url, data=dict(bad, csrf_token=token)).status_code == 400
        shown = page(client.get(self.url(world)))
        rows = shown.find(id='sidebar').find_all('li')
        assert 'Move up' not in rows[0].get_text() and 'Move down' not in rows[-1].get_text()
        assert 'Hidden' in shown.find(id='sidebar').get_text()


class TestTheCommunityPage:
    """What a visitor sees at /c/<name>."""
    def test_the_header_banner_and_link(self, app, world):
        community = world['community']
        community.image = File(source_url='https://cdn.example/banner.jpg')
        community.appearance = {'header': 'compact', 'banner_alt': 'Oak shavings', 'banner_focus': [20, 80]}
        db.session.commit()
        client, _token = signed_in(app, world['mod'])
        shown = page(client.get(f'/c/{community.name}'))
        assert 'm-front-header-compact' in shown.find('header', class_='m-front')['class']
        banner = shown.find('img', class_='m-front-banner')
        assert banner['alt'] == 'Oak shavings' and banner['style'] == 'object-position: 20% 80%'
        assert shown.find(id='appearance-link')['href'] == f'/community/{community.id}/appearance'
        community.appearance = {'header': 'plain', 'banner_alt': 'x', 'banner_decorative': True}
        db.session.commit()
        assert page(client.get(f'/c/{community.name}')).find('img', class_='m-front-banner') is None
        member, _token = signed_in(app, world['member'])
        assert page(member.get(f'/c/{community.name}')).find(id='appearance-link') is None

    @pytest.mark.parametrize('style', HEADER_STYLES)
    def test_the_header_style_class_is_not_a_class_inside_it(self, app, world, style):
        """If the header's style modifier were also the class of something inside it, such as m-front-banner, the
        header would take the banner image's max-height and its text would spill under the tabs.
        """
        community = world['community']
        community.image = File(source_url='https://cdn.example/banner.jpg')
        community.appearance = {'header': style}
        db.session.commit()
        client, _token = signed_in(app, world['mod'])
        header = page(client.get(f'/c/{community.name}')).find('header', class_='m-front')
        assert f'm-front-header-{style}' in header['class']
        inside = {name for tag in header.find_all(class_=True) for name in tag['class']}
        assert not (set(header['class']) & inside)
        css = (Path(app.static_folder) / 'css' / 'modern' / 'components.css').read_text()
        assert '.m-front-header-compact .m-front-banner' in css and '.m-front-compact' not in css

    def test_the_sidebar_follows_the_moderators_order(self, app, world):
        community = world['community']
        community.appearance = {'sidebar': '-about_community'}
        db.session.commit()
        client, _token = signed_in(app, world['member'])
        assert page(client.get(f'/c/{community.name}')).find(id='about_community') is None
        community.appearance = {}
        db.session.commit()
        assert page(client.get(f'/c/{community.name}')).find(id='about_community') is not None

    def test_the_default_sort_and_mode(self, app, world):
        community = world['community']
        post = make_post(community, world['mod'], 'https://test.piefed.local/post/look1', title='Shavings everywhere')
        community.default_sort, community.default_mode = 'new', 'microblog'
        db.session.commit()
        client, _token = signed_in(app, world['member'])
        shown = page(client.get(f'/c/{community.name}'))
        assert shown.find('ol', class_='m-timeline') is not None
        assert shown.find('a', attrs={'aria-current': True}, string='New') or 'sort=new' in str(shown.find(class_='m-toolbar'))
        community.default_mode = 'tube'
        db.session.commit()
        assert page(client.get(f'/c/{community.name}')).find('ol', class_='m-tube-grid') is not None
        assert post.id

    def test_a_remote_community_keeps_the_plain_look(self, app, world):
        from app.modern_globals import community_look
        world['remote'].appearance = {'header': 'plain'}
        world['remote'].default_mode = 'tube'
        assert community_look(world['remote'])['header'] == 'banner' and community_look(world['remote'])['mode'] is None

    def test_the_classic_page_keeps_the_viewers_sort(self, app, world):
        from app.community.routes import _community_sort
        world['community'].default_sort = 'new'
        configure(default_ui='classic')
        with app.test_request_context('/'):
            assert _community_sort(world['community']) is None
            assert _community_sort(world['remote']) is None


class TestFlairPalette:
    """A flair keeps its own colours only when they are valid and their contrast is at least 4.5:1. Otherwise it gets
    one of the palette's slots.
    """

    @pytest.mark.parametrize('text, background, kept', [
        ('#000000', '#ffffff', True), ('#000', '#fff', True), (' #111111 ', '#eeeeee', True),
        ('#777777', '#888888', False),   # too faint
        ('red', '#ffffff', False), ('#000000', None, False), ('#000000;background-image:url(x)', '#fff', False),
        ('#00000g', '#ffffff', False),
    ])
    def test_own_colours_or_a_palette_slot(self, text, background, kept):
        from app.models import CommunityFlair
        from app.modern_globals import flair_look
        flair = CommunityFlair(id=11, flair='Help', text_color=text, background_color=background)
        colours = flair_look(flair)
        if kept:
            assert colours['class'] == '' and colours['style'].startswith(f'color: {text.strip()};')
        else:
            assert colours == {'class': ' m-flair-4', 'style': ''}
        assert flair_look(CommunityFlair(flair='New', text_color=None, background_color=None))['class'] == ' m-flair-1'

    def test_the_chip_on_the_page(self, app, world):
        from app.models import CommunityFlair
        community = world['community']
        post = make_post(community, world['mod'], 'https://test.piefed.local/post/flair1', title='Glue-up')
        faint = CommunityFlair(community_id=community.id, flair='Faint', text_color='#777777', background_color='#888888')
        strong = CommunityFlair(community_id=community.id, flair='Strong', text_color='#000000',
                                background_color='#ffffff')
        db.session.add_all([faint, strong])
        db.session.flush()
        post.flair.extend([faint, strong])
        db.session.commit()
        client, _token = signed_in(app, world['member'])
        for url in (f'/c/{community.name}', f'/post/{post.id}'):
            chips = {chip.get_text(): chip for chip in page(client.get(url)).find_all('a', class_='m-flair')}
            assert f'm-flair-{faint.id % 8 + 1}' in chips['Faint']['class'] and not chips['Faint'].get('style')
            assert chips['Strong']['style'] == 'color: #000000; background-color: #ffffff'


class TestAViewersOwnOrder:
    """A viewer's own arrangement of the community sidebar orders the modern page's boxes. A box is hidden when either
    the viewer or the community hides it.
    """

    def test_their_order_and_either_ones_hiding(self, world):
        community, member = world['community'], world['member']
        community.appearance = {'sidebar': 'related_communities,-upcoming_events'}
        assert look.shown_boxes(community, None)[0] == 'related_communities'
        assert look.shown_boxes(community, member)[0] == 'related_communities'   # no arrangement of their own
        member.community_sidebar = 'community_feeds,actions,-about_community,live_feed'
        boxes = look.shown_boxes(community, member)
        assert boxes[0] == 'community_feeds' and 'about_community' not in boxes and 'upcoming_events' not in boxes
        assert boxes[1] == look.LIVE_BOX   # the reader's own optional box, where they put it; `actions` always leads the page
        assert set(boxes) <= {*look.SIDEBAR_BOXES, look.LIVE_BOX}

    def test_the_page_follows_it_and_links_the_settings(self, app, world):
        community, member = world['community'], world['member']
        member.community_sidebar = '-about_community'
        db.session.commit()
        client, _token = signed_in(app, member)
        shown = page(client.get(f'/c/{community.name}'))
        assert shown.find(id='about_community') is None
        assert shown.find(id='arrange-sidebar-link')['href'] == '/user/settings/sidebar#sidebar-community'
