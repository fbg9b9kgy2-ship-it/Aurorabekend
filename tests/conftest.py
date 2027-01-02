import pytest

@pytest.fixture(autouse=True)
def legacy_feature_isolation(monkeypatch,request):
    """Existing feature tests isolate their own permissions; the closed-beta suite uses the real gate."""
    if request.node.path.name != "test_closed_beta.py":
        # Isolate the route gate in legacy component tests, not the production
        # startup configuration validator. The dedicated beta suite covers both.
        from app import beta_access, main
        monkeypatch.setattr(beta_access,"required",lambda:False)
        monkeypatch.setattr(main,"closed_beta_required",lambda:False)
