"""Keep one process and the existing timeout; let navigation run beside Cron.

No extra scheduler or service: context-local request budgets and SQLite
connections stay separate for each request. CLI settings remain authoritative.
"""
worker_class = 'gthread'
threads = 2


def post_worker_init(worker):
    """Compile the initial client shell before accepting traffic, without rendering."""
    app = worker.wsgi
    for name in (
        'home.html', 'base.html', 'components/v936_product.html',
        'components/v933_ui.html', 'components/v937_sports_lifecycle.html',
        'components/v933_shells.html', 'partials/brand_logo.html',
        'components/navigation_contracts.html', 'components/v933_navigation.html',
        'components/app_navigation.html', 'components/home_competition_groups.html',
        'components/home_league_badge.html', 'components/home_featured.html',
        'components/shark_workspace.html',
        'components/provider_jornada.html', 'components/provider_opportunities.html',
        'components/provider_proposals.html',
        'client_app_center.html', 'components/sports_search.html',
    ):
        app.jinja_env.get_template(name)
