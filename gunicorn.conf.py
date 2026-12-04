"""Keep one process and the existing timeout; let navigation run beside Cron.

No extra scheduler or service: context-local request budgets and SQLite
connections stay separate for each request. CLI settings remain authoritative.
"""
worker_class = 'gthread'
threads = 2


def post_worker_init(worker):
    """Prepare templates and the existing initializer before accepting traffic."""
    app = worker.wsgi
    for name in (
        'home.html', 'base.html', 'components/v936_product.html',
        'components/v933_ui.html', 'components/v937_sports_lifecycle.html',
        'components/v933_shells.html', 'partials/brand_logo.html',
        'components/navigation_contracts.html', 'components/v933_navigation.html',
        'components/app_navigation.html', 'components/home_competition_groups.html',
        'components/home_league_badge.html', 'components/home_featured.html',
        'components/shark_workspace.html',
        'client_app_center.html', 'components/sports_search.html',
    ):
        app.jinja_env.get_template(name)

    # Reuse the complete existing initializer, never a partial init_db call.
    # Only the actual app:app object loaded by this worker may be initialized.
    # Exceptions retain the request fallback. Slow boot still faces the master timeout.
    import sys
    module = sys.modules.get("app")
    if module is None or getattr(module, "app", None) is not app:
        return
    try:
        module.initialize_once()
    except Exception:
        try:
            worker.log.warning("Application initialization deferred to existing request fallback")
        except Exception:
            pass
