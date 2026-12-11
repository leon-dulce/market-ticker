from crypto_ticker.config import UIState, load_config, load_state, save_state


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
