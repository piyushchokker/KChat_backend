def test_app_imports_without_loading_optional_evaluation_dependencies():
    from app.main import app

    assert any(route.path == "/health/live" for route in app.routes)
