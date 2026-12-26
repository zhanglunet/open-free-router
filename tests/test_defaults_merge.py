"""`merge-defaults`: newer shipped evidence reaches an existing install.

The registry template is copied once, so an old install's `auto/free` went empty
when the copied evidence expired, with no command that could fix it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from open_free_router import cli
from open_free_router.registry import Registry
from open_free_router.routing import RoutePlanner

OLD = {"type": "recurring_quota", "evidence_url": "https://example.com/pricing",
       "verified_at": "2020-01-01T00:00:00Z", "expires_at": "2020-02-01T00:00:00Z"}
NEW = dict(OLD, verified_at="2026-01-01T00:00:00Z", expires_at="2999-01-01T00:00:00Z")
NEWEST = dict(NEW, verified_at="2026-02-01T00:00:00Z", terms_warning_zh="用户自己核对的")


def _provider(models, url="https://api.example.com/v1", **extra):
    return {"upstream_url": url, "models": models, **extra}


@pytest.fixture
def install(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "registry": str(tmp_path / "registry.yaml"), "data_dir": str(tmp_path / "data"),
    }))
    monkeypatch.setenv("OPEN_FREE_ROUTER_CONFIG", str(config))
    monkeypatch.setattr(cli, "TEMPLATE", tmp_path / "template.yaml")

    def write(local=None, shipped=None):
        if local is not None:
            (tmp_path / "registry.yaml").write_text(yaml.safe_dump(local))
        if shipped is not None:
            (tmp_path / "template.yaml").write_text(yaml.safe_dump(shipped))

    def run(apply=True, evidence_only=False):
        cli.cmd_merge_defaults(SimpleNamespace(apply=apply, evidence_only=evidence_only))
        return Registry.load(tmp_path / "registry.yaml")

    return SimpleNamespace(write=write, run=run, path=tmp_path)


def _ids(registry, provider="p"):
    return [model.id for model in registry.providers[provider].models]


def test_expired_evidence_is_renewed_and_auto_free_works_again(install):
    # The local model uses the full upstream ID; the template uses a short one.
    install.write(
        {"p": _provider([{"id": "vendor/a", "context_window": 7, "free_tier": OLD}],
                        api_key="secret", prefix="mine")},
        {"p": _provider([{"id": "a", "upstream_id": "vendor/a", "context_window": 9,
                          "free_tier": NEW}])},
    )
    before = Registry.load(install.path / "registry.yaml")
    assert RoutePlanner(before).plan("auto/free").candidates == ()
    after = install.run()
    assert [t.model.id for t in RoutePlanner(after).plan("auto/free").candidates] == ["vendor/a"]
    provider = after.providers["p"]
    assert (provider.api_key, provider.prefix, provider.models[0].context_window) == ("secret", "mine", 7)


def test_preview_writes_nothing(install, capsys):
    install.write({"p": _provider([])}, {"p": _provider([{"id": "a"}])})
    before = (install.path / "registry.yaml").read_bytes()
    install.run(apply=False)
    assert (install.path / "registry.yaml").read_bytes() == before
    assert not (install.path / "registry.yaml.defaults-offered.json").exists()
    assert "p/a" in capsys.readouterr().out


def test_newer_user_evidence_and_user_models_are_kept(install):
    install.write(
        {"p": _provider([{"id": "a", "free_tier": NEWEST}, {"id": "own"}]), "own-p": _provider([])},
        {"p": _provider([{"id": "a", "free_tier": NEW}])},
    )
    after = install.run()
    assert _ids(after) == ["a", "own"]
    assert after.providers["p"].models[0].free_tier.terms_warning_zh == "用户自己核对的"
    assert "own-p" in after.providers


@pytest.mark.parametrize("local, expected", [
    # Checked after the shipped evidence, but already expired: still the newer check.
    (dict(NEW, verified_at="2026-02-01T00:00:00Z", expires_at="2026-02-02T00:00:00Z"), "2026-02-01T00:00:00Z"),
    # A future check date proves nothing and must not block renewal forever.
    (dict(NEW, verified_at="2998-01-01T00:00:00Z"), NEW["verified_at"]),
])
def test_only_a_real_newer_check_outranks_shipped_evidence(install, local, expected):
    install.write(
        {"p": _provider([{"id": "a", "free_tier": local}])},
        {"p": _provider([{"id": "a", "free_tier": NEW}])},
    )
    assert install.run().providers["p"].models[0].free_tier.verified_at == expected


def test_removed_entries_do_not_come_back_but_new_ones_arrive(install):
    shipped = {"p": _provider([{"id": "a"}, {"id": "b"}]), "q": _provider([{"id": "c"}])}
    install.write({"p": _provider([{"id": "a"}])}, shipped)
    after = install.run()
    assert _ids(after) == ["a", "b"] and "q" in after.providers

    shipped["p"]["models"].append({"id": "new"})
    install.write({"p": _provider([{"id": "a"}])}, shipped)
    after = install.run()
    assert _ids(after) == ["a", "new"] and "q" not in after.providers


def test_dropped_defaults_are_reported_and_kept(install, capsys):
    install.write({"p": _provider([])}, {"p": _provider([{"id": "a"}])})
    install.run()
    install.write(shipped={"p": _provider([])})
    assert _ids(install.run()) == ["a"]
    assert "no longer in the defaults, kept in yours: 1" in capsys.readouterr().out


def test_evidence_only_adds_nothing(install):
    install.write(
        {"p": _provider([{"id": "a", "free_tier": OLD}])},
        {"p": _provider([{"id": "a", "free_tier": NEW}, {"id": "b"}]), "q": _provider([])},
    )
    after = install.run(evidence_only=True)
    assert _ids(after) == ["a"] and "q" not in after.providers
    assert after.providers["p"].models[0].free_tier.status() == "verified"
    # Nothing was offered, so a later full merge still adds the rest.
    assert _ids(install.run()) == ["a", "b"]


def test_shipped_evidence_never_vouches_for_another_service(install):
    install.write(
        {"p": _provider([{"id": "a"}], url="https://paid.example.net/v1")},
        {"p": _provider([{"id": "a", "free_tier": NEW}, {"id": "b"}])},
    )
    after = install.run()
    assert _ids(after) == ["a"]
    assert after.providers["p"].models[0].free_tier.status() == "unknown"


def test_damaged_history_stops_instead_of_restoring_removed_models(install):
    install.write({"p": _provider([])}, {"p": _provider([{"id": "a"}])})
    (install.path / "registry.yaml.defaults-offered.json").write_text("{broken")
    with pytest.raises(SystemExit):
        install.run()
    assert _ids(Registry.load(install.path / "registry.yaml")) == []


def test_history_belongs_to_one_registry(install, monkeypatch):
    # Two configs with the default, shared data_dir.
    install.write({"p": _provider([])}, {"p": _provider([{"id": "a"}])})
    install.run()
    other = install.path / "other.yaml"
    other.write_text(yaml.safe_dump({"p": _provider([])}))
    config = install.path / "config-other.yaml"
    config.write_text(yaml.safe_dump({"registry": str(other), "data_dir": str(install.path / "data")}))
    monkeypatch.setenv("OPEN_FREE_ROUTER_CONFIG", str(config))
    install.run()
    assert _ids(Registry.load(other)) == ["a"]


def test_real_template_merges_into_itself_without_changes(install, capsys):
    from pathlib import Path
    import open_free_router

    real = yaml.safe_load(
        (Path(open_free_router.__file__).parent / "registry.default.yaml").read_text())
    install.write(real, real)
    install.run()
    assert "already up to date" in capsys.readouterr().out
