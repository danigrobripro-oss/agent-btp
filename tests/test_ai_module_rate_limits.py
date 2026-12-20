from functools import wraps

from flask import Blueprint, Flask

from ai_module_routes import register_module_routes


def test_registered_ai_module_routes_receive_user_rate_limit() -> None:
    rate_limited_views = []

    def user_rate_limit(limit):
        assert limit == "30 per hour"

        def decorate(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                return view(*args, **kwargs)

            wrapped.rate_limit_for_test = limit
            rate_limited_views.append(wrapped)
            return wrapped

        return decorate

    blueprint = Blueprint("test_ai_module_limits", __name__)
    register_module_routes(
        blueprint,
        require_artisan_func=lambda view: view,
        require_ai_module=lambda _module_id: lambda view: view,
        services={"user_rate_limit": user_rate_limit},
    )

    app = Flask("test_ai_module_limits")
    app.register_blueprint(blueprint, url_prefix="/api/ai")
    module_views = [
        view
        for endpoint, view in app.view_functions.items()
        if endpoint.startswith("test_ai_module_limits.")
    ]

    assert rate_limited_views
    assert len(module_views) == len(rate_limited_views)
    assert all(view.rate_limit_for_test == "30 per hour" for view in module_views)
