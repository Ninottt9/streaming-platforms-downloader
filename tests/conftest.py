import pytest


@pytest.fixture(autouse=True)
def no_network_enrichment(monkeypatch):
    """Unit tests never call Deezer or LRCLIB unless they pass an enricher themselves."""
    monkeypatch.setattr("spd.core.service.build_enricher", lambda config: None)
