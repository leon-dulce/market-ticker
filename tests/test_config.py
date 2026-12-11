from market_ticker.config import UIState, load_config, load_state, save_state


def test_creates_default_config(tmp_path):
    p = tmp_path / "config.toml"
    cfg = load_config(p)
    assert p.exists()
    assert cfg.symbols == ["BTC", "ETH"]
    assert cfg.gecko_id("BTC") == "bitcoin"


def test_parses_and_clamps(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('symbols = ["sol", "btc", "SOL", ""]\nopacity = 5\nfont_size = 2\n'
                 'fx_refresh_sec = 1\n[coingecko_ids]\npepe = "pepe"\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.symbols == ["SOL", "BTC"]
    assert cfg.opacity == 1.0
    assert cfg.font_size == 7
    assert cfg.fx_refresh_sec == 60
    assert cfg.gecko_id("PEPE") == "pepe"


def test_broken_config_falls_back(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text("symbols = [", encoding="utf-8")
    assert load_config(p).symbols == ["BTC", "ETH"]


def test_state_roundtrip_and_validation(tmp_path):
    p = tmp_path / "state.json"
    save_state(UIState(x=10, y=20, currency="TWD", always_on_top=False), p)
    st = load_state(p)
    assert (st.x, st.y, st.currency, st.always_on_top) == (10, 20, "TWD", False)
    p.write_text('{"x": "a", "currency": "EUR"}')
    st = load_state(p)
    assert st.x is None and st.currency == "USDT"


def test_migrate_legacy_dirs_copies_once_and_keeps_modes(tmp_path):
    import os
    import stat
    from market_ticker.config import migrate_legacy_dirs

    old_cfg = tmp_path / "config" / "crypto-ticker"
    old_state = tmp_path / "state" / "crypto-ticker"
    old_cfg.mkdir(parents=True)
    old_state.mkdir(parents=True)
    (old_cfg / "settings.json").write_text('{"positions": []}')
    tok = old_state / "web_token"
    tok.write_text("secret")
    tok.chmod(0o600)
    new_cfg, new_state = tmp_path / "config" / "market-ticker", tmp_path / "state" / "market-ticker"

    done = migrate_legacy_dirs((new_cfg, new_state))
    assert len(done) == 2
    assert (new_cfg / "settings.json").read_text() == '{"positions": []}'
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(new_state / "web_token").st_mode) == 0o600
    assert old_cfg.exists()                                   # old folder kept
    assert not list((tmp_path / "config").glob(".market-ticker.migrating-*"))

    (new_cfg / "settings.json").write_text("{}")              # new data is never overwritten
    assert migrate_legacy_dirs((new_cfg, new_state)) == []
    assert (new_cfg / "settings.json").read_text() == "{}"


def test_migrate_legacy_dirs_without_old_data(tmp_path):
    from market_ticker.config import migrate_legacy_dirs
    assert migrate_legacy_dirs((tmp_path / "market-ticker",)) == []
    assert not (tmp_path / "market-ticker").exists()


def test_migrate_legacy_dirs_failed_copy_leaves_no_partial_dir(tmp_path, monkeypatch):
    import shutil
    from market_ticker import config
    (tmp_path / "crypto-ticker").mkdir()
    (tmp_path / "crypto-ticker" / "a").write_text("x")

    def boom(src, dst, **kw):
        (tmp_path / dst).mkdir()
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copytree", boom)
    import pytest
    with pytest.raises(config.MigrationError):           # main refuses to start on this
        config.migrate_legacy_dirs((tmp_path / "market-ticker",))
    assert not (tmp_path / "market-ticker").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["crypto-ticker"]   # nothing blocks a retry


def test_legacy_lock_path_matches_old_app(monkeypatch):
    import os
    import sys
    import pytest
    from market_ticker.config import legacy_lock_path
    if not sys.platform.startswith("linux"):
        assert legacy_lock_path() is None
        pytest.skip("the old app only ever ran on Linux")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    assert str(legacy_lock_path()) == "/run/user/1000/crypto-ticker/instance.lock"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert str(legacy_lock_path()) == f"/tmp/crypto-ticker-{os.getuid()}/crypto-ticker/instance.lock"
