import pytest
from html.parser import HTMLParser
from jinja2 import ChoiceLoader, DictLoader


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


@pytest.mark.parametrize('saved', [False, True])
def test_favorites_help_does_not_replace_existing_sports_content(app_module, saved):
    env=app_module.app.jinja_env.overlay(loader=ChoiceLoader([
        DictLoader({'base.html':'{% block content %}{% endblock %}'}),
        app_module.app.jinja_env.loader,
    ]))
    data={'favorite_insights':{'by_kind':{'team':[{'name':'QA'}] if saved else [],'league':[],'match':[]}},
          'favorite_feed':[],'favorite_bundle':{'live':[],'picks':[]},'favorites':[]}
    with app_module.app.test_request_context('/favoritos'):
        context={'data':data}
        # Include the same security/context helpers as Flask.render_template.
        app_module.app.update_template_context(context)
        html=env.get_template('favorites.html').render(**context)
    nodes=Elements(html).nodes
    help_node=next(attrs for tag,attrs in nodes if tag=='details' and attrs.get('class')=='ns-favorites-help')
    assert ('open' in help_node) is not saved
    assert html.index('</details>') < html.index('id="related-favorites"')
    assert any(tag=='form' and attrs.get('action')=='/favoritos' and attrs.get('method')=='post' for tag,attrs in nodes)
    assert any(tag=='input' and attrs.get('name')=='csrf_token' and attrs.get('value') for tag,attrs in nodes)
    assert 'Crea tu primer favorito' not in html


def test_access_form_preserves_destination_and_fields(app_module):
    env=app_module.app.jinja_env.overlay(loader=ChoiceLoader([
        DictLoader({'base.html':'{% block content %}{% endblock %}'}),
        app_module.app.jinja_env.loader,
    ]))
    with app_module.app.test_request_context('/cliente-login?next=/favoritos'):
        data=app_module.auth_shell_data(next_url=app_module._safe_client_next('/favoritos'))
        html=env.get_template('client_login.html').render(data=data, ui_languages=app_module.LANGUAGE_NAMES, ui_locale='es')
    nodes=Elements(html).nodes
    form=next(attrs for tag,attrs in nodes if tag=='form' and attrs.get('action')=='/cliente-login')
    assert form['action']=='/cliente-login' and form['method']=='post'
    inputs=[attrs for tag,attrs in nodes if tag=='input']
    assert {n.get('name') for n in inputs} >= {'login','password','next','plan'}
    assert any(n.get('name')=='next' and n.get('value')=='/favoritos' for n in inputs)
