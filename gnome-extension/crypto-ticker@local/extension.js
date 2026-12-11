// Crypto Ticker top-bar indicator. Reads the snapshot that the crypto-ticker
// Python app writes to $XDG_RUNTIME_DIR/crypto-ticker/prices.json.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

Gio._promisify(Gio.File.prototype, 'load_contents_async');

const POLL_SEC = 2;
const STALE_SEC = 30;        // whole snapshot (app heartbeat)
const QUOTE_STALE_SEC = 90;  // single coin, matches store.QUOTE_STALE_SEC
const UP = '#3ddc84';
const DOWN = '#ff5c5c';
const MUTED = '#9a9a9a';
const STATUS_TEXT = {live: '即時', fallback: '備援（CoinGecko）', offline: '離線', connecting: '連線中'};

function fmtPrice(v, currency) {
    if (v === null || v === undefined)
        return '—';
    let digits;
    if (currency === 'TWD')
        digits = v >= 1000 ? 0 : 2;
    else
        digits = v >= 1000 ? 1 : 2;
    if (v < 1)
        return v.toPrecision(4);
    return v.toLocaleString('en-US', {minimumFractionDigits: digits, maximumFractionDigits: digits});
}

function esc(s) {
    return GLib.markup_escape_text(String(s), -1);
}

const Indicator = GObject.registerClass(
class Indicator extends PanelMenu.Button {
    _init(snapshotPath) {
        super._init(0.0, 'Crypto Ticker');
        this._file = Gio.File.new_for_path(snapshotPath);
        this._label = new St.Label({
            text: '₿ —',
            y_align: Clutter.ActorAlign.CENTER,
            style_class: 'crypto-ticker-label',
        });
        this.add_child(this._label);

        this._statusItem = new PopupMenu.PopupMenuItem('', {reactive: false});
        this._coinSection = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._coinSection);
        this._posSection = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._posSection);
        this._twSection = new PopupMenu.PopupMenuSection();
        this.menu.addMenuItem(this._twSection);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this.menu.addMenuItem(this._statusItem);
        const show = new PopupMenu.PopupMenuItem('顯示浮動小卡片');
        show.connect('activate', () => {
            const bin = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'crypto-ticker']);
            try {
                Gio.Subprocess.new([bin], Gio.SubprocessFlags.NONE);
            } catch (e) {
                logError(e, 'crypto-ticker: cannot launch app');
            }
        });
        this.menu.addMenuItem(show);
    }

    async refresh() {
        let snap = null;
        try {
            const [bytes] = await this._file.load_contents_async(null);
            snap = JSON.parse(new TextDecoder().decode(bytes));
        } catch (e) {
            snap = null;  // app not running yet, or file mid-replace
        }
        if (!this._label)  // destroyed while awaiting
            return;
        this._render(snap);
    }

    _render(snap) {
        const now = Date.now() / 1000;
        if (!snap || !Array.isArray(snap.coins) || now - (snap.updated || 0) > STALE_SEC) {
            this._label.clutter_text.set_markup(`<span foreground="${MUTED}">₿ —</span>`);
            this._statusItem.label.text = 'crypto-ticker 未執行或沒有資料';
            this._coinSection.removeAll();
            this._posSection.removeAll();
            this._twSection.removeAll();
            return;
        }
        const cur = snap.currency === 'TWD' ? 'TWD' : 'USDT';
        const key = cur === 'TWD' ? 'twd' : 'usdt';
        const parts = [];
        this._coinSection.removeAll();
        for (const c of snap.coins) {
            const ch = Number(c.change) || 0;
            const stale = c.stale === true || now - (Number(c.ts) || 0) > QUOTE_STALE_SEC;
            const color = stale ? MUTED : ch > 0 ? UP : ch < 0 ? DOWN : MUTED;
            const arrow = ch > 0 ? '▲' : ch < 0 ? '▼' : '•';
            const priceText = `${esc(c.symbol)} ${fmtPrice(c[key], cur)}`;
            parts.push((stale ? `<span foreground="${MUTED}">${priceText}</span> ` : `${priceText} `) +
                `<span foreground="${color}">${arrow}${Math.abs(ch).toFixed(2)}%</span>`);
            const usdt = fmtPrice(c.usdt, 'USDT');
            const twd = c.twd ? fmtPrice(c.twd, 'TWD') : '—';
            const item = new PopupMenu.PopupMenuItem(
                `${c.symbol}   ${usdt} USDT   ${twd} TWD   ${arrow}${Math.abs(ch).toFixed(2)}%${stale ? '   （資料過舊）' : ''}`,
                {reactive: false});
            this._coinSection.addMenuItem(item);
        }
        this._renderPositions(snap, cur, now);
        this._renderTw(snap);
        const dot = snap.status === 'live' ? UP : snap.status === 'fallback' ? '#f5c542' : DOWN;
        const prefix = snap.status === 'live' ? '' : `<span foreground="${dot}">●</span> `;
        this._label.clutter_text.set_markup(prefix + parts.join('   '));
        const fx = snap.fx && snap.fx.rate ? `USDT/TWD ${Number(snap.fx.rate).toFixed(3)}` : '匯率未取得';
        this._statusItem.label.text = `${STATUS_TEXT[snap.status] ?? snap.status} · ${fx}`;
    }

    _renderPositions(snap, cur, now) {
        this._posSection.removeAll();
        const positions = Array.isArray(snap.positions) ? snap.positions : [];
        if (!positions.length)
            return;
        this._posSection.addMenuItem(new PopupMenu.PopupSeparatorMenuItem('倉位損益'));
        const rate = snap.fx && snap.fx.rate ? Number(snap.fx.rate) : null;
        const toCur = v => (cur === 'TWD' && rate ? v * rate : v);
        let total = 0;
        let counted = 0;
        for (const p of positions) {
            const side = p.side === 'long' ? '多' : '空';
            const lev = Number(p.leverage) !== 1 ? ` ${p.leverage}x` : '';
            let text = `${esc(p.symbol)} ${side}${lev}  ${esc(p.qty)} @ ${fmtPrice(toCur(Number(p.entry)), cur)}`;
            if (p.price === null || p.price === undefined || !Number.isFinite(Number(p.pnl))) {
                text += `   <span foreground="${MUTED}">無報價</span>`;
            } else {
                const pnl = Number(p.pnl);
                total += pnl;
                counted++;
                const color = p.stale ? MUTED : pnl > 0 ? UP : pnl < 0 ? DOWN : MUTED;
                const sign = pnl > 0 ? '+' : pnl < 0 ? '-' : '';
                const roe = Number(p.roe) || 0;
                text += `   <span foreground="${color}">${sign}${fmtPrice(Math.abs(toCur(pnl)), cur)} ${cur}` +
                    ` (${roe > 0 ? '+' : ''}${roe.toFixed(2)}%)</span>`;
            }
            const item = new PopupMenu.PopupMenuItem('', {reactive: false});
            item.label.clutter_text.set_markup(text);
            this._posSection.addMenuItem(item);
        }
        if (counted > 1) {
            const color = total > 0 ? UP : total < 0 ? DOWN : MUTED;
            const sign = total > 0 ? '+' : total < 0 ? '-' : '';
            const item = new PopupMenu.PopupMenuItem('', {reactive: false});
            item.label.clutter_text.set_markup(
                `合計   <span foreground="${color}">${sign}${fmtPrice(Math.abs(toCur(total)), cur)} ${cur}</span>`);
            this._posSection.addMenuItem(item);
        }
    }

    _renderTw(snap) {
        this._twSection.removeAll();
        const tw = snap.tw;
        if (!tw || !Array.isArray(tw.quotes) || !tw.quotes.length)
            return;
        // Taiwan convention: red up, green down.
        const twColor = v => (v > 0 ? DOWN : v < 0 ? UP : MUTED);
        const state = tw.state === 'open' ? '盤中' : '已收盤';
        this._twSection.addMenuItem(new PopupMenu.PopupSeparatorMenuItem(`台股 · ${state}`));
        const fmt = v => Number(v).toLocaleString('en-US', {
            minimumFractionDigits: v >= 1000 ? 0 : 2, maximumFractionDigits: v >= 1000 ? 0 : 2});
        for (const q of tw.quotes) {
            const ch = Number(q.change) || 0;
            const color = q.stale ? MUTED : twColor(ch);
            const item = new PopupMenu.PopupMenuItem('', {reactive: false});
            item.label.clutter_text.set_markup(
                `${esc(q.code)} ${esc(q.name)}   ${fmt(Number(q.price))}   ` +
                `<span foreground="${color}">${ch > 0 ? '▲' : ch < 0 ? '▼' : '•'}${Math.abs(ch).toFixed(2)}%</span>`);
            this._twSection.addMenuItem(item);
        }
        let total = 0;
        let counted = 0;
        for (const p of Array.isArray(tw.positions) ? tw.positions : []) {
            const side = p.side === 'long' ? '多' : '空';
            const qty = Number(p.qty) % 1000 === 0 ? `${Number(p.qty) / 1000}張` : `${Number(p.qty)}股`;
            let text = `${esc(p.symbol)} ${side} ${qty} @ ${fmt(Number(p.entry))}`;
            if (p.price === null || p.price === undefined || !Number.isFinite(Number(p.pnl))) {
                text += `   <span foreground="${MUTED}">無報價</span>`;
            } else {
                const pnl = Number(p.pnl);
                total += pnl;
                counted++;
                const sign = pnl > 0 ? '+' : pnl < 0 ? '-' : '';
                const roe = Number(p.roe) || 0;
                text += `   <span foreground="${p.stale ? MUTED : twColor(pnl)}">${sign}${Math.round(Math.abs(pnl)).toLocaleString('en-US')} 元` +
                    ` (${roe > 0 ? '+' : ''}${roe.toFixed(2)}%)</span>`;
            }
            const item = new PopupMenu.PopupMenuItem('', {reactive: false});
            item.label.clutter_text.set_markup(text);
            this._twSection.addMenuItem(item);
        }
        if (counted > 1) {
            const sign = total > 0 ? '+' : total < 0 ? '-' : '';
            const item = new PopupMenu.PopupMenuItem('', {reactive: false});
            item.label.clutter_text.set_markup(
                `台股合計（淨）   <span foreground="${twColor(total)}">${sign}${Math.round(Math.abs(total)).toLocaleString('en-US')} 元</span>`);
            this._twSection.addMenuItem(item);
        }
    }

    destroy() {
        this._label = null;
        super.destroy();
    }
});

export default class CryptoTickerExtension extends Extension {
    enable() {
        const path = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'crypto-ticker', 'prices.json']);
        this._indicator = new Indicator(path);
        Main.panel.addToStatusArea(this.uuid, this._indicator, 0, 'right');
        this._indicator.refresh();
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, POLL_SEC, () => {
            this._indicator?.refresh();
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timer) {
            GLib.source_remove(this._timer);
            this._timer = null;
        }
        this._indicator?.destroy();
        this._indicator = null;
    }
}
