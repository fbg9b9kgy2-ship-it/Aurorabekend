import pytest
from app.config import settings

@pytest.fixture(autouse=True)
def legacy_feature_isolation(monkeypatch,request):
    """Existing feature tests isolate their own permissions; the closed-beta suite uses the real gate."""
    if request.node.path.name != "test_closed_beta.py":
        monkeypatch.setattr(settings,"closed_beta_enabled",False)
