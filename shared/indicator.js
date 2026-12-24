/* AI Quota Meters — shared GNOME Shell and Cinnamon panel display
 *
 * Shows monochrome logos for Claude, OpenAI, and Gemini in the panel,
 * each followed by full-height glued vertical quota bars ordered by decreasing
 * time span and increasing specificity (e.g. 1w > 1w Fable > 1d > 5h).
 * When tailnet scanning is enabled, distinct subscriptions for the same provider
 * are shown as separate bar sets divided by a faint vertical line.
 * Hovering shows a focused tooltip; clicking opens a detailed breakdown menu.
 */

'use strict';

const { Clutter, Gio, GLib, St } = imports.gi;
const ByteArray = imports.byteArray;

const Main = imports.ui.main;
const PopupMenu = imports.ui.popupMenu;

const REFRESH_INTERVAL_SEC = 300;   // Probe CLIs every 5 minutes
const TICK_INTERVAL_SEC = 60;       // Update relative times / staleness every minute
const STALE_AFTER_SEC = 20 * 60;    // Dim readings older than 20 minutes
const CACHE_WARM_SEC = 120;         // Trigger background refresh on startup if cache older than 2m
const BAR_WIDTH = 7;                // Logical px width of each vertical bar
const BAR_SEP = 1;                  // Logical px dark glue hairline between adjacent bars
const ACCOUNT_SEP = 9;              // Logical px divider slot (with faint vertical line) between accounts
const SIDE_BORDER = 1;              // Logical px on the left and right of each service

const SERVICES = [
    { id: 'claude', name: 'Anthropic', harness: 'Claude Code', icon: 'claude.svg', darkIcon: 'claude-dark.svg', iconSize: 15 },
    { id: 'openai', name: 'OpenAI', harness: 'Codex', icon: 'openai.svg', darkIcon: 'openai-dark.svg', iconSize: 15 },
    { id: 'gemini', name: 'Google Gemini', harness: 'Antigravity', icon: 'gemini.svg', darkIcon: 'gemini-dark.svg', iconSize: 17 },
];

function displayBarLabel(bar) {
    const shortLabel = (bar.short || '').trim();
    const raw = (bar.window || '').trim();
    if (!raw || raw.toLowerCase() === shortLabel.toLowerCase())
        return shortLabel || 'Quota';
    if (/^current session$/i.test(raw))
        return `${shortLabel} · session`;
    const mWeek = raw.match(/week(?:ly)?\s*\(([^)]+)\)/i);
    if (mWeek) {
        const scope = mWeek[1].trim();
        return `1w · ${scope}`;
    }
    if (/^(7-day window|weekly)$/i.test(raw))
        return shortLabel || '1w';
    return shortLabel ? `${shortLabel} · ${raw}` : raw;
}

function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
}

// Five levels from most urgent to least, shared by the bars and the reset badges.
const LEVEL_COLORS = [
    { r: 0.78, g: 0.22, b: 0.20, hex: '#c73833' },
    { r: 0.89, g: 0.34, b: 0.32, hex: '#e35752' },
    { r: 0.90, g: 0.67, b: 0.24, hex: '#e6ab3d' },
    { r: 0.64, g: 0.78, b: 0.24, hex: '#a3c73d' },
    { r: 0.26, g: 0.72, b: 0.51, hex: '#42b883' },
];

function levelColor(percent) {
    if (percent <= 5) return LEVEL_COLORS[0];
    if (percent <= 15) return LEVEL_COLORS[1];
    if (percent <= 25) return LEVEL_COLORS[2];
    if (percent <= 50) return LEVEL_COLORS[3];
    return LEVEL_COLORS[4];
}

// Color a held limit reset by the time left to use it; null when its expiry is unknown.
function resetExpiryColor(expiresEpoch) {
    if (!expiresEpoch || !isFinite(expiresEpoch))
        return null;
    const hours = (expiresEpoch - Date.now() / 1000) / 3600;
    if (hours < 6) return LEVEL_COLORS[0];
    if (hours < 24) return LEVEL_COLORS[1];
    if (hours < 72) return LEVEL_COLORS[2];
    if (hours < 168) return LEVEL_COLORS[3];
    return LEVEL_COLORS[4];
}

function resetIconFile(color, fallback) {
    return color ? `reset-${color.hex.slice(1)}.svg` : fallback;
}

function resetTextStyle(color) {
    return color ? `color: ${color.hex};` : '';
}

function formatReset(resetEpoch) {
    if (!resetEpoch || !isFinite(resetEpoch))
        return '';
    const nowSec = Date.now() / 1000;
    const diffMin = Math.max(0, Math.round((resetEpoch - nowSec) / 60));
    const days = Math.floor(diffMin / 1440);
    const hours = Math.floor((diffMin % 1440) / 60);
    const mins = diffMin % 60;

    let soon;
    if (diffMin <= 0)
        soon = 'now';
    else if (days > 0)
        soon = `${days}d ${hours}h`;
    else if (hours > 0)
        soon = `${hours}h ${mins}m`;
    else
        soon = `${mins}m`;

    let dateStr = '';
    try {
        const dt = GLib.DateTime.new_from_unix_local(Math.round(resetEpoch));
        if (dt)
            dateStr = dt.format('%a %b %-d, %-I:%M %p');
    } catch (_e) {
        dateStr = '';
    }
    return dateStr ? `Resets ${dateStr} (in ${soon})` : `Resets in ${soon}`;
}

function formatAge(epochSec) {
    if (!epochSec || !isFinite(epochSec))
        return 'never';
    const diffSec = Math.max(0, Math.round(Date.now() / 1000 - epochSec));
    if (diffSec < 45)
        return 'just now';
    const mins = Math.round(diffSec / 60);
    if (mins < 60)
        return `${mins}m ago`;
    const hours = Math.floor(mins / 60);
    const rem = mins % 60;
    return rem > 0 ? `${hours}h ${rem}m ago` : `${hours}h ago`;
}

function formatClock(epochSec) {
    if (!epochSec || !isFinite(epochSec))
        return '';
    try {
        const dt = GLib.DateTime.new_from_unix_local(Math.round(epochSec));
        return dt ? dt.format('%-I:%M %p') : '';
    } catch (_e) {
        return '';
    }
}

function resetCountOf(entry) {
    const raw = entry && entry.meta && entry.meta.resets_available;
    return (typeof raw === 'number' && isFinite(raw) && raw > 0) ? Math.floor(raw) : 0;
}

function resetExpiryOf(entry) {
    const raw = entry && entry.meta && entry.meta.reset_expires_epoch;
    return (resetCountOf(entry) > 0 && typeof raw === 'number' && isFinite(raw) && raw > 0) ? raw : null;
}

function formatResetCount(count) {
    return count === 1 ? '1 reset available' : `${count} resets available`;
}

function accountsOf(svc) {
    if (!svc)
        return [];
    if (Array.isArray(svc.accounts) && svc.accounts.length > 0)
        return svc.accounts;
    if (Array.isArray(svc.bars) && svc.bars.length > 0) {
        return [{
            key: svc.id || 'default',
            account: svc.account || null,
            hosts: [],
            primary_host: null,
            is_local: true,
            bars: svc.bars,
            read: svc.read,
            read_epoch: svc.read_epoch,
            error: svc.error,
            meta: svc.meta,
        }];
    }
    return [];
}

function totalResetCountOf(svc) {
    const accounts = accountsOf(svc);
    if (!accounts.length)
        return resetCountOf(svc);
    let total = 0;
    for (const acct of accounts)
        total += resetCountOf(acct);
    return total;
}

function earliestResetExpiryOf(svc) {
    const accounts = accountsOf(svc);
    let earliest = null;
    for (const entry of (accounts.length ? accounts : [svc])) {
        const expires = resetExpiryOf(entry);
        if (expires && (earliest === null || expires < earliest))
            earliest = expires;
    }
    return earliest;
}

function accountDisplayLabel(acct) {
    const info = acct && acct.account;
    if (info) {
        if (info.email)
            return String(info.email);
        if (info.label)
            return String(info.label);
        if (info.workspace)
            return String(info.workspace);
        if (info.id)
            return String(info.id).slice(0, 8);
    }
    if (acct && acct.primary_host)
        return String(acct.primary_host);
    if (acct && Array.isArray(acct.hosts) && acct.hosts.length)
        return String(acct.hosts[0]);
    return 'Account';
}

function accountHostsLabel(acct) {
    if (!acct)
        return '';
    if (Array.isArray(acct.hosts) && acct.hosts.length)
        return acct.hosts.join(', ');
    if (acct.primary_host)
        return String(acct.primary_host);
    return '';
}

function cacheFilePath() {
    const cacheRoot = GLib.get_user_cache_dir();
    return GLib.build_filenamev([cacheRoot, 'quota-meters', 'snapshot.json']);
}

function configFilePath() {
    const configRoot = GLib.get_user_config_dir();
    return GLib.build_filenamev([configRoot, 'quota-meters', 'config.json']);
}

// Each desktop provides a panel actor, its popup menu and a way to wrap menu content.
var QuotaMeters = class QuotaMeters {
    constructor(actor, menu, sharedDir, makeMenuItem) {
        this.menu = menu;
        this._dir = sharedDir;
        this._makeMenuItem = makeMenuItem;
        actor.add_style_class_name('quota-meters-button');

        this._destroyed = false;
        this._refreshing = false;
        this._proc = null;
        this._cancellable = null;
        this._refreshTimerId = 0;
        this._tickTimerId = 0;
        this._hideTipTimerId = 0;
        this._themeContext = St.ThemeContext.get_for_stage(global.stage);
        this._scaleSignalId = this._themeContext.connect('notify::scale-factor', () => {
            if (!this._destroyed)
                this._applyData();
        });

        this._config = { tailnet_scan: false };
        this._data = { read: null, read_epoch: null, attempt_epoch: null, tailnet: null, services: [] };
        this._serviceById = {};
        this._widgets = {};
        this._hoveredServiceId = null;
        this._hoveredAccountIndex = -1;
        this._hoveredBarIndex = -1;

        this._panelBox = new St.BoxLayout({
            style_class: 'quota-meters-panel-box',
            y_expand: true,
            y_align: Clutter.ActorAlign.FILL,
        });
        actor.add_child(this._panelBox);

        for (const spec of SERVICES) {
            const widget = this._buildServiceWidget(spec);
            this._widgets[spec.id] = widget;
            this._panelBox.add_child(widget.group);
        }

        // Floating hover tooltip (non-reactive so clicks go straight to the panel button)
        this._tooltip = new St.BoxLayout({
            style_class: 'quota-tooltip',
            vertical: true,
            visible: false,
            reactive: false,
        });
        Main.uiGroup.add_child(this._tooltip);

        this._menuSignalId = this.menu.connect('open-state-changed', (_menu, isOpen) => {
            if (isOpen) {
                this._hideTooltipNow();
                this._rebuildMenu();
            }
        });

        this._loadConfigSync();
        this._loadCacheSync();
        this._applyData();
        // Populate menu immediately so GNOME 3.36's PopupMenu.open() does not skip opening on isEmpty()
        this._rebuildMenu();

        const age = this._data.read_epoch ? (Date.now() / 1000 - this._data.read_epoch) : Infinity;
        const cachedTailnet = Boolean(this._data.tailnet && this._data.tailnet.enabled);
        if (age > CACHE_WARM_SEC || cachedTailnet !== Boolean(this._config.tailnet_scan))
            this._triggerRefresh();

        this._refreshTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT,
            REFRESH_INTERVAL_SEC,
            () => {
                if (this._destroyed)
                    return GLib.SOURCE_REMOVE;
                this._triggerRefresh();
                return GLib.SOURCE_CONTINUE;
            }
        );

        this._tickTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT,
            TICK_INTERVAL_SEC,
            () => {
                if (this._destroyed)
                    return GLib.SOURCE_REMOVE;
                this._updateStaleVisuals();
                if (this.menu.isOpen)
                    this._rebuildMenu();
                else if (this._tooltip.visible && this._hoveredServiceId)
                    this._showTooltip(this._hoveredServiceId, this._hoveredAccountIndex, this._hoveredBarIndex);
                return GLib.SOURCE_CONTINUE;
            }
        );
    }

    _iconForFile(filename) {
        return new Gio.FileIcon({ file: this._dir.get_child('icons').get_child(filename) });
    }

    _scale() {
        return Math.max(1, this._themeContext ? this._themeContext.scale_factor : 1);
    }

    _metrics() {
        const sf = this._scale();
        const lineW = Math.max(1, Math.round(sf));
        const rawAcctSep = Math.max(7, Math.round(ACCOUNT_SEP * sf));
        const acctSepW = ((rawAcctSep - lineW) % 2 === 0) ? rawAcctSep : (rawAcctSep + 1);
        return {
            sf,
            barW: Math.round(BAR_WIDTH * sf),
            sepW: Math.max(1, Math.round(BAR_SEP * sf)),
            acctSepW,
            lineW,
            border: Math.max(1, Math.round(SIDE_BORDER * sf)),
        };
    }

    _setHovered(serviceId, accountIndex, barIndex) {
        const prevService = this._hoveredServiceId;
        const prevAcct = this._hoveredAccountIndex;
        const prevBar = this._hoveredBarIndex;
        if (prevService === serviceId && prevAcct === accountIndex && prevBar === barIndex)
            return;

        this._hoveredServiceId = serviceId;
        this._hoveredAccountIndex = accountIndex;
        this._hoveredBarIndex = barIndex;

        if (prevService && prevService !== serviceId && this._widgets[prevService])
            this._widgets[prevService].area.queue_repaint();
        if (serviceId && this._widgets[serviceId])
            this._widgets[serviceId].area.queue_repaint();
    }

    _buildServiceWidget(spec) {
        const group = new St.BoxLayout({
            style_class: 'quota-service-group',
            reactive: true,
            track_hover: true,
            y_expand: true,
            y_align: Clutter.ActorAlign.FILL,
        });

        const icon = new St.Icon({
            gicon: this._iconForFile(spec.icon),
            icon_size: spec.iconSize,
            style_class: 'quota-service-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });

        const area = new St.DrawingArea({
            style_class: 'quota-bars-area',
            reactive: true,
            y_expand: true,
            y_align: Clutter.ActorAlign.FILL,
        });
        const m = this._metrics();
        area.set_width(m.border * 2 + m.barW);

        const resetBadge = new St.BoxLayout({
            style_class: 'quota-reset-badge',
            visible: false,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const resetIcon = new St.Icon({
            gicon: this._iconForFile('reset.svg'),
            icon_size: 12,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const resetCountLabel = new St.Label({
            text: '',
            style_class: 'quota-reset-count',
            y_align: Clutter.ActorAlign.CENTER,
        });
        resetBadge.add_child(resetIcon);
        resetBadge.add_child(resetCountLabel);

        const widget = { spec, group, icon, area, resetBadge, resetIcon, resetCountLabel };

        area.connect('repaint', (drawingArea) => {
            this._drawBars(drawingArea, spec.id);
        });

        // notify::hover avoids enter/leave flicker when crossing between icon and bars
        group.connect('notify::hover', () => {
            if (group.hover) {
                this._cancelHideTooltip();
                if (!this.menu.isOpen) {
                    const acctIdx = (this._hoveredServiceId === spec.id) ? this._hoveredAccountIndex : -1;
                    const barIdx = (this._hoveredServiceId === spec.id) ? this._hoveredBarIndex : -1;
                    this._setHovered(spec.id, acctIdx, barIdx);
                    this._showTooltip(spec.id, acctIdx, barIdx);
                }
            } else if (this._hoveredServiceId === spec.id) {
                this._scheduleHideTooltip();
            }
        });

        area.connect('motion-event', (_actor, event) => {
            if (this.menu.isOpen)
                return Clutter.EVENT_PROPAGATE;
            this._cancelHideTooltip();
            const [stageX] = event.get_coords();
            const [areaX] = area.get_transformed_position();
            const hit = this._barHitAt(spec.id, stageX - areaX);
            if (
                this._hoveredServiceId !== spec.id ||
                this._hoveredAccountIndex !== hit.accountIndex ||
                this._hoveredBarIndex !== hit.barIndex
            ) {
                this._setHovered(spec.id, hit.accountIndex, hit.barIndex);
                this._showTooltip(spec.id, hit.accountIndex, hit.barIndex);
            }
            return Clutter.EVENT_PROPAGATE;
        });

        area.connect('leave-event', () => {
            if (this._hoveredServiceId === spec.id && (this._hoveredAccountIndex !== -1 || this._hoveredBarIndex !== -1)) {
                this._setHovered(spec.id, -1, -1);
                if (this._tooltip.visible && !this.menu.isOpen)
                    this._showTooltip(spec.id, -1, -1);
            }
            return Clutter.EVENT_PROPAGATE;
        });

        group.add_child(icon);
        group.add_child(area);
        group.add_child(resetBadge);
        return widget;
    }

    _barLayout(serviceId) {
        const m = this._metrics();
        const svc = this._serviceById[serviceId];
        const accounts = accountsOf(svc);
        const groups = [];
        const dividers = [];
        let x = m.border;

        if (!accounts.length) {
            return { m, width: m.border * 2 + m.barW, groups, dividers };
        }

        for (let ai = 0; ai < accounts.length; ai++) {
            const acct = accounts[ai];
            const bars = Array.isArray(acct.bars) ? acct.bars : [];
            const count = Math.max(1, bars.length);
            if (ai > 0) {
                dividers.push({ x, w: m.acctSepW });
                x += m.acctSepW;
            }
            const groupX = x;
            const barRects = [];
            for (let bi = 0; bi < bars.length; bi++) {
                const bx = groupX + bi * (m.barW + m.sepW);
                barRects.push({ x: bx, w: m.barW, bar: bars[bi], barIndex: bi });
            }
            const groupW = count * m.barW + Math.max(0, count - 1) * m.sepW;
            groups.push({ accountIndex: ai, acct, x: groupX, w: groupW, bars: barRects });
            x += groupW;
        }
        return { m, width: x + m.border, groups, dividers };
    }

    _barHitAt(serviceId, localX) {
        const layout = this._barLayout(serviceId);
        const m = layout.m;
        for (const grp of layout.groups) {
            if (localX >= grp.x && localX < grp.x + grp.w) {
                for (let bi = 0; bi < grp.bars.length; bi++) {
                    const br = grp.bars[bi];
                    const right = (bi < grp.bars.length - 1) ? (br.x + br.w + m.sepW) : (br.x + br.w);
                    if (localX >= br.x && localX < right)
                        return { accountIndex: grp.accountIndex, barIndex: br.barIndex };
                }
                return { accountIndex: grp.accountIndex, barIndex: -1 };
            }
        }
        return { accountIndex: -1, barIndex: -1 };
    }

    _drawBars(drawingArea, serviceId) {
        const cr = drawingArea.get_context();
        try {
            const [width, height] = drawingArea.get_surface_size();
            if (width <= 0 || height <= 0)
                return;

            const layout = this._barLayout(serviceId);
            const m = layout.m;
            const svc = this._serviceById[serviceId];
            const isHoveredService = this._hoveredServiceId === serviceId;
            const innerW = Math.max(1, width - m.border * 2);

            if (!layout.groups.length) {
                // A missing CLI gets one empty dark track, with the usual sides and icon.
                const missing = svc && svc.cli_missing;
                if (missing)
                    cr.setSourceRGBA(0.06, 0.06, 0.06, 1.0);
                else
                    cr.setSourceRGBA(1.0, 1.0, 1.0, 0.13);
                cr.rectangle(m.border, 0, innerW, height);
                cr.fill();

                if (!missing) {
                    cr.setSourceRGBA(1.0, 1.0, 1.0, 0.22);
                    const ph = Math.max(2, Math.round(height * 0.25));
                    cr.rectangle(m.border, height - ph, innerW, ph);
                    cr.fill();
                }
            } else {
                const now = Date.now() / 1000;
                const allStale = layout.groups.every(
                    g => !g.acct.read_epoch || (now - g.acct.read_epoch) > STALE_AFTER_SEC
                );

                for (const grp of layout.groups) {
                    const acctStale = !grp.acct.read_epoch || (now - grp.acct.read_epoch) > STALE_AFTER_SEC;
                    // When only some accounts are stale, dim those accounts individually.
                    const alphaScale = (!allStale && acctStale) ? 0.52 : 1.0;

                    cr.setSourceRGBA(1.0, 1.0, 1.0, 0.13 * alphaScale);
                    cr.rectangle(grp.x, 0, grp.w, height);
                    cr.fill();

                    const count = grp.bars.length;
                    for (let i = 0; i < count; i++) {
                        const br = grp.bars[i];
                        const pct = clamp(Number(br.bar.percent) || 0, 0, 100);
                        const col = levelColor(pct);

                        if (pct > 0) {
                            const minFill = Math.max(2, Math.round(2 * m.sf));
                            const fillH = Math.max(minFill, Math.round((pct / 100) * height));
                            const by = height - fillH;
                            cr.setSourceRGBA(col.r, col.g, col.b, 0.96 * alphaScale);
                            cr.rectangle(br.x, by, br.w, fillH);
                            cr.fill();
                        } else {
                            const emptyH = Math.max(2, Math.round(2 * m.sf));
                            cr.setSourceRGBA(col.r, col.g, col.b, 0.90 * alphaScale);
                            cr.rectangle(br.x, height - emptyH, br.w, emptyH);
                            cr.fill();
                        }

                        // Subtle highlight on the specific hovered bar
                        if (
                            isHoveredService &&
                            this._hoveredAccountIndex === grp.accountIndex &&
                            this._hoveredBarIndex === br.barIndex
                        ) {
                            cr.setSourceRGBA(1.0, 1.0, 1.0, 0.24);
                            cr.rectangle(br.x, 0, br.w, height);
                            cr.fill();
                        }

                        // Dark glue divider between adjacent bars in the same account
                        if (i < count - 1) {
                            cr.setSourceRGBA(0.0, 0.0, 0.0, 0.65);
                            cr.rectangle(br.x + br.w, 0, m.sepW, height);
                            cr.fill();
                        }
                    }
                }

                // Faint solid vertical line separating distinct subscriptions for the same provider
                if (layout.dividers.length > 0) {
                    const lineW = m.lineW;
                    cr.setSourceRGBA(1.0, 1.0, 1.0, isHoveredService ? 0.48 : 0.28);
                    for (const div of layout.dividers) {
                        const lineX = div.x + Math.floor((div.w - lineW) / 2);
                        cr.rectangle(lineX, 0, lineW, height);
                    }
                    cr.fill();
                }
            }

            // Keep only the vertical edges so tracks and fills meet the panel edges.
            cr.setSourceRGBA(1.0, 1.0, 1.0, isHoveredService ? 0.48 : 0.24);
            cr.rectangle(0, 0, m.border, height);
            cr.rectangle(width - m.border, 0, m.border, height);
            cr.fill();
        } finally {
            cr.$dispose();
        }
    }

    _loadConfigSync() {
        const path = configFilePath();
        try {
            const [ok, bytes] = GLib.file_get_contents(path);
            if (!ok || !bytes)
                return;
            const parsed = JSON.parse(ByteArray.toString(bytes));
            if (parsed && typeof parsed === 'object')
                this._config.tailnet_scan = Boolean(parsed.tailnet_scan);
        } catch (_e) {
            // Config does not exist yet; keep defaults.
        }
    }

    _saveConfigSync() {
        const path = configFilePath();
        try {
            const dir = GLib.path_get_dirname(path);
            GLib.mkdir_with_parents(dir, 0o755);
            GLib.file_set_contents(path, `${JSON.stringify(this._config, null, 2)}\n`);
        } catch (err) {
            log(`[quota-meters] could not save config: ${err}`);
        }
    }

    _loadCacheSync() {
        const path = cacheFilePath();
        try {
            const [ok, bytes] = GLib.file_get_contents(path);
            if (!ok || !bytes)
                return;
            const parsed = JSON.parse(ByteArray.toString(bytes));
            if (parsed && Array.isArray(parsed.services))
                this._data = parsed;
        } catch (_e) {
            // No cache yet; background probe will populate it.
        }
    }

    _cancelInFlightRefresh() {
        if (this._proc) {
            const proc = this._proc;
            this._proc = null;
            try {
                proc.send_signal(15);
            } catch (_e) {
                try {
                    proc.force_exit();
                } catch (_e2) {
                    // Already exited
                }
            }
        }
        if (this._cancellable) {
            const cancellable = this._cancellable;
            this._cancellable = null;
            cancellable.cancel();
        }
        this._refreshing = false;
    }

    _toggleTailnetScan() {
        this._config.tailnet_scan = !this._config.tailnet_scan;
        this._saveConfigSync();

        // When turning off, drop remote-only accounts immediately for instant visual feedback.
        if (!this._config.tailnet_scan && Array.isArray(this._data.services)) {
            const nextServices = this._data.services.map((svc) => {
                if (!svc || !Array.isArray(svc.accounts))
                    return svc;
                const localOnly = svc.accounts.filter(a => a && a.is_local);
                if (!localOnly.length) {
                    return Object.assign({}, svc, { accounts: [], bars: [] });
                }
                const primary = localOnly[0];
                return Object.assign({}, svc, {
                    accounts: localOnly,
                    bars: primary.bars || [],
                    meta: primary.meta,
                    account: primary.account,
                    read: primary.read,
                    read_epoch: primary.read_epoch,
                    error: primary.error,
                });
            });
            this._data = Object.assign({}, this._data, {
                tailnet: Object.assign({}, this._data.tailnet || {}, { enabled: false }),
                services: nextServices,
            });
            this._applyData();
        }

        this._triggerRefresh(true);
    }

    _triggerRefresh(restart) {
        if (this._destroyed)
            return;
        if (this._refreshing) {
            if (!restart)
                return;
            this._cancelInFlightRefresh();
        }
        this._refreshing = true;
        this._rebuildMenu();

        const script = this._dir.get_child('quota_fetch.py').get_path();
        const argv = ['python3', script, this._config.tailnet_scan ? '--tailnet' : '--no-tailnet'];
        try {
            const cancellable = new Gio.Cancellable();
            this._cancellable = cancellable;
            const proc = Gio.Subprocess.new(
                argv,
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
            );
            this._proc = proc;
            proc.communicate_utf8_async(null, cancellable, (p, res) => {
                const isCurrent = (this._proc === p);
                if (isCurrent) {
                    this._proc = null;
                    this._cancellable = null;
                    this._refreshing = false;
                }
                if (this._destroyed || !isCurrent)
                    return;
                try {
                    const [, stdout, stderr] = p.communicate_utf8_finish(res);
                    if (stdout && stdout.trim()) {
                        const parsed = JSON.parse(stdout);
                        if (parsed && Array.isArray(parsed.services)) {
                            this._data = parsed;
                            this._applyData();
                        }
                    } else if (stderr && stderr.trim()) {
                        log(`[quota-meters] fetcher stderr: ${stderr.trim()}`);
                    }
                } catch (err) {
                    if (!err.matches || !err.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        log(`[quota-meters] refresh failed: ${err}`);
                }
                this._rebuildMenu();
                if (this._tooltip.visible && this._hoveredServiceId)
                    this._showTooltip(this._hoveredServiceId, this._hoveredAccountIndex, this._hoveredBarIndex);
            });
        } catch (err) {
            this._refreshing = false;
            this._proc = null;
            this._cancellable = null;
            log(`[quota-meters] could not launch quota_fetch.py: ${err}`);
            this._rebuildMenu();
        }
    }

    _applyData() {
        this._serviceById = {};
        for (const svc of (this._data.services || [])) {
            if (svc && svc.id)
                this._serviceById[svc.id] = svc;
        }
        for (const spec of SERVICES) {
            const widget = this._widgets[spec.id];
            const svc = this._serviceById[spec.id];
            const layout = this._barLayout(spec.id);
            widget.area.set_width(layout.width);
            widget.area.queue_repaint();

            const resets = totalResetCountOf(svc);
            if (resets > 0) {
                const color = resetExpiryColor(earliestResetExpiryOf(svc));
                widget.resetIcon.set_gicon(this._iconForFile(resetIconFile(color, 'reset.svg')));
                widget.resetCountLabel.set_style(resetTextStyle(color));
                widget.resetCountLabel.set_text(String(resets));
                widget.resetBadge.show();
            } else {
                widget.resetBadge.hide();
            }
        }
        this._updateStaleVisuals();
    }

    _updateStaleVisuals() {
        const now = Date.now() / 1000;
        for (const spec of SERVICES) {
            const widget = this._widgets[spec.id];
            const svc = this._serviceById[spec.id];
            const accounts = accountsOf(svc);
            let isStale;
            if (accounts.length > 0) {
                isStale = accounts.every(a => !a.read_epoch || (now - a.read_epoch) > STALE_AFTER_SEC);
            } else {
                isStale = !svc || !svc.read_epoch || (now - svc.read_epoch) > STALE_AFTER_SEC;
            }
            widget.group.opacity = isStale ? 145 : 255;
            widget.area.queue_repaint();
        }
    }

    _cancelHideTooltip() {
        if (this._hideTipTimerId) {
            GLib.source_remove(this._hideTipTimerId);
            this._hideTipTimerId = 0;
        }
    }

    _scheduleHideTooltip() {
        this._cancelHideTooltip();
        this._hideTipTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, () => {
            this._hideTipTimerId = 0;
            this._hideTooltipNow();
            return GLib.SOURCE_REMOVE;
        });
    }

    _hideTooltipNow() {
        this._cancelHideTooltip();
        this._setHovered(null, -1, -1);
        if (this._tooltip)
            this._tooltip.hide();
    }

    _appendTooltipNodesRow(acct) {
        if (!this._config.tailnet_scan)
            return;
        const hosts = accountHostsLabel(acct);
        const text = hosts ? `Nodes: ${hosts}` : (this._refreshing ? 'Nodes: scanning…' : '');
        if (!text)
            return;
        const label = new St.Label({
            text,
            style_class: 'quota-tip-nodes',
        });
        if (label.clutter_text)
            label.clutter_text.line_wrap = true;
        this._tooltip.add_child(label);
    }

    _appendTooltipAccountRows(acct, accountIndex, hoveredAccountIndex, hoveredBarIndex, multiAccount) {
        if (multiAccount) {
            if (accountIndex > 0) {
                this._tooltip.add_child(new St.Bin({ style_class: 'quota-tip-account-divider', x_expand: true }));
            }
            const subHead = new St.BoxLayout({ style_class: 'quota-tip-account-header', y_align: Clutter.ActorAlign.CENTER });
            subHead.add_child(new St.Label({
                text: accountDisplayLabel(acct),
                style_class: 'quota-tip-account-name',
                x_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            if (acct.meta && acct.meta.plan) {
                subHead.add_child(new St.Label({
                    text: String(acct.meta.plan),
                    style_class: 'quota-tip-sub',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            this._tooltip.add_child(subHead);
            this._appendTooltipNodesRow(acct);
        } else if (this._config.tailnet_scan) {
            if (acct.account && acct.account.label) {
                this._tooltip.add_child(new St.Label({
                    text: String(acct.account.label),
                    style_class: 'quota-tip-account-meta',
                }));
            }
            this._appendTooltipNodesRow(acct);
        }

        const bars = Array.isArray(acct.bars) ? acct.bars : [];
        bars.forEach((bar, bi) => {
            const isHighlighted = (accountIndex === hoveredAccountIndex && bi === hoveredBarIndex);
            const row = new St.BoxLayout({
                style_class: isHighlighted ? 'quota-tip-row highlighted' : 'quota-tip-row',
                vertical: true,
            });
            const top = new St.BoxLayout({ style_class: 'quota-tip-row-top' });
            const col = levelColor(bar.percent);
            const swatch = new St.Bin({
                style: `width: 7px; height: 11px; border-radius: 2px; background-color: ${col.hex};`,
                y_align: Clutter.ActorAlign.CENTER,
            });
            const labelText = displayBarLabel(bar);
            top.add_child(swatch);
            top.add_child(new St.Label({
                text: labelText,
                style_class: 'quota-tip-label',
                x_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            top.add_child(new St.Label({
                text: `${Math.round(bar.percent)}%`,
                style_class: 'quota-tip-pct',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            row.add_child(top);

            const resetStr = formatReset(bar.reset_epoch);
            if (resetStr)
                row.add_child(new St.Label({ text: resetStr, style_class: 'quota-tip-reset' }));
            this._tooltip.add_child(row);
        });

        const tipResets = resetCountOf(acct);
        if (tipResets > 0) {
            const color = resetExpiryColor(resetExpiryOf(acct));
            const resetRow = new St.BoxLayout({ style_class: 'quota-tip-resets', y_align: Clutter.ActorAlign.CENTER });
            resetRow.add_child(new St.Icon({
                gicon: this._iconForFile(resetIconFile(color, 'reset.svg')),
                icon_size: 13,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            resetRow.add_child(new St.Label({
                text: formatResetCount(tipResets),
                style_class: 'quota-tip-resets-text',
                style: resetTextStyle(color),
                y_align: Clutter.ActorAlign.CENTER,
            }));
            this._tooltip.add_child(resetRow);
            const details = (acct.meta && Array.isArray(acct.meta.reset_details)) ? acct.meta.reset_details : [];
            for (const line of details)
                this._tooltip.add_child(new St.Label({ text: String(line), style_class: 'quota-tip-resets-detail' }));
        }

        if (acct.error && bars.length) {
            this._tooltip.add_child(new St.Label({
                text: `Last refresh failed: ${acct.error}`,
                style_class: 'quota-tip-error',
            }));
        }
    }

    _showTooltip(serviceId, hoveredAccountIndex, hoveredBarIndex) {
        if (this._destroyed || this.menu.isOpen)
            return;
        const spec = SERVICES.find(s => s.id === serviceId);
        const widget = this._widgets[serviceId];
        if (!spec || !widget)
            return;

        const svc = this._serviceById[serviceId];
        const accounts = accountsOf(svc);
        const multiAccount = accounts.length > 1;
        this._tooltip.destroy_all_children();

        const header = new St.BoxLayout({ style_class: 'quota-tip-header', y_align: Clutter.ActorAlign.CENTER });
        header.add_child(new St.Icon({
            gicon: this._iconForFile(spec.icon),
            icon_size: 14,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        header.add_child(new St.Label({ text: spec.name, style_class: 'quota-tip-title', y_align: Clutter.ActorAlign.CENTER }));
        let subText = spec.harness;
        if (multiAccount) {
            subText = `${spec.harness} · ${accounts.length} accounts`;
        } else if (accounts.length === 1 && accounts[0].meta && accounts[0].meta.plan) {
            subText = `${spec.harness} · ${accounts[0].meta.plan}`;
        } else if (svc && svc.meta && svc.meta.plan) {
            subText = `${spec.harness} · ${svc.meta.plan}`;
        }
        header.add_child(new St.Label({
            text: subText,
            style_class: 'quota-tip-sub',
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        this._tooltip.add_child(header);

        if (!accounts.length) {
            const msg = (svc && svc.error) ? svc.error : (this._refreshing ? 'Loading quotas…' : 'No reading yet');
            this._tooltip.add_child(new St.Label({ text: msg, style_class: 'quota-tip-sub' }));
        } else {
            accounts.forEach((acct, ai) => {
                this._appendTooltipAccountRows(acct, ai, hoveredAccountIndex, hoveredBarIndex, multiAccount);
            });
        }

        const updatedEpoch = svc && svc.read_epoch;
        const footText = updatedEpoch
            ? `Updated ${formatClock(updatedEpoch)} (${formatAge(updatedEpoch)}) · Click for details`
            : 'Click for details';
        this._tooltip.add_child(new St.Label({ text: footText, style_class: 'quota-tip-footer' }));

        this._tooltip.show();
        const [gx, gy] = widget.group.get_transformed_position();
        const [gw, gh] = widget.group.get_transformed_size();
        const [, natW] = this._tooltip.get_preferred_width(-1);
        const [, natH] = this._tooltip.get_preferred_height(natW);

        const monitor = Main.layoutManager.findMonitorForActor(widget.group) || Main.layoutManager.primaryMonitor;
        const margin = Math.round(8 * this._scale());
        const gap = Math.round(6 * this._scale());
        let tx = Math.round(gx + gw / 2 - natW / 2);
        let ty = Math.round(gy + gh + gap);
        if (monitor) {
            tx = clamp(tx, monitor.x + margin, monitor.x + monitor.width - natW - margin);
            if (ty + natH > monitor.y + monitor.height - margin)
                ty = Math.max(monitor.y + margin, gy - natH - gap);
        }
        this._tooltip.set_position(tx, ty);
    }

    _buildMenuBarRow(bar) {
        const box = new St.BoxLayout({ style_class: 'quota-menu-bar-row', vertical: true });
        const head = new St.BoxLayout({ style_class: 'quota-menu-bar-head' });

        const labelText = displayBarLabel(bar);
        head.add_child(new St.Label({ text: labelText, style_class: 'quota-menu-bar-name', x_expand: true }));
        head.add_child(new St.Label({ text: `${Math.round(bar.percent)}% left`, style_class: 'quota-menu-bar-pct' }));
        box.add_child(head);

        const pct = clamp(Number(bar.percent) || 0, 0, 100);
        const col = levelColor(pct);
        const barArea = new St.DrawingArea({
            style_class: 'quota-menu-bar-canvas',
            x_expand: true,
        });
        barArea.set_height(Math.max(5, Math.round(5 * this._scale())));
        barArea.connect('repaint', (area) => {
            const cr = area.get_context();
            try {
                const [w, h] = area.get_surface_size();
                if (w <= 0 || h <= 0)
                    return;
                const r = h / 2.0;
                const roundedRect = (x, y, rw, rh, rad) => {
                    const rr = Math.min(rad, rw / 2.0, rh / 2.0);
                    cr.newSubPath();
                    cr.arc(x + rw - rr, y + rr, rr, -Math.PI / 2, 0);
                    cr.arc(x + rw - rr, y + rh - rr, rr, 0, Math.PI / 2);
                    cr.arc(x + rr, y + rh - rr, rr, Math.PI / 2, Math.PI);
                    cr.arc(x + rr, y + rr, rr, Math.PI, 1.5 * Math.PI);
                    cr.closePath();
                };
                cr.setSourceRGBA(0.0, 0.0, 0.0, 0.11);
                roundedRect(0, 0, w, h, r);
                cr.fill();

                if (pct > 0) {
                    const fw = Math.max(h, Math.round((pct / 100) * w));
                    cr.setSourceRGBA(col.r, col.g, col.b, 1.0);
                    roundedRect(0, 0, fw, h, r);
                    cr.fill();
                }
            } finally {
                cr.$dispose();
            }
        });
        box.add_child(barArea);

        const resetStr = formatReset(bar.reset_epoch);
        if (resetStr)
            box.add_child(new St.Label({ text: resetStr, style_class: 'quota-menu-reset' }));

        return box;
    }

    _appendMenuAccountBody(section, acct, dark, multiAccount, accountIndex) {
        if (multiAccount) {
            if (accountIndex > 0) {
                section.add_child(new St.Bin({ style_class: 'quota-menu-account-divider', x_expand: true }));
            }
            const subHeader = new St.BoxLayout({ style_class: 'quota-menu-account-header', y_align: Clutter.ActorAlign.CENTER });
            const titleText = accountDisplayLabel(acct);
            const workspace = acct.account && acct.account.workspace ? String(acct.account.workspace) : '';
            const showWorkspace = workspace && workspace.toLowerCase() !== titleText.toLowerCase();
            subHeader.add_child(new St.Label({
                text: showWorkspace ? `${titleText} · ${workspace}` : titleText,
                style_class: 'quota-menu-account-name',
                x_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            const hosts = accountHostsLabel(acct);
            if (hosts) {
                subHeader.add_child(new St.Label({
                    text: hosts,
                    style_class: 'quota-menu-account-host',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            if (acct.meta && acct.meta.plan) {
                subHeader.add_child(new St.Label({
                    text: String(acct.meta.plan),
                    style_class: 'quota-menu-plan',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            section.add_child(subHeader);
        } else if (this._config.tailnet_scan) {
            const parts = [];
            if (acct.account && acct.account.label)
                parts.push(String(acct.account.label));
            const hosts = accountHostsLabel(acct);
            if (hosts)
                parts.push(hosts);
            if (parts.length) {
                section.add_child(new St.Label({
                    text: parts.join(' · '),
                    style_class: 'quota-menu-account-sub',
                }));
            }
        }

        const bars = Array.isArray(acct.bars) ? acct.bars : [];
        for (const bar of bars)
            section.add_child(this._buildMenuBarRow(bar));

        const menuResets = resetCountOf(acct);
        if (menuResets > 0) {
            const color = resetExpiryColor(resetExpiryOf(acct));
            const resetRow = new St.BoxLayout({ style_class: 'quota-menu-resets', y_align: Clutter.ActorAlign.CENTER });
            resetRow.add_child(new St.Icon({
                gicon: this._iconForFile(resetIconFile(color, dark ? 'reset.svg' : 'reset-dark.svg')),
                icon_size: 13,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            resetRow.add_child(new St.Label({
                text: formatResetCount(menuResets),
                style_class: 'quota-menu-resets-text',
                style: resetTextStyle(color),
                y_align: Clutter.ActorAlign.CENTER,
            }));
            section.add_child(resetRow);
            const details = (acct.meta && Array.isArray(acct.meta.reset_details)) ? acct.meta.reset_details : [];
            for (const line of details)
                section.add_child(new St.Label({ text: String(line), style_class: 'quota-menu-resets-detail' }));
        }

        if (acct.meta) {
            if (acct.meta.credits)
                section.add_child(new St.Label({ text: String(acct.meta.credits), style_class: 'quota-menu-reset' }));

            if (Array.isArray(acct.meta.secondary_bars) && acct.meta.secondary_bars.length) {
                section.add_child(new St.Label({
                    text: acct.meta.secondary_label || 'Other pool',
                    style_class: 'quota-menu-secondary-title',
                }));
                for (const sbar of acct.meta.secondary_bars)
                    section.add_child(this._buildMenuBarRow(sbar));
            }
        }

        if (acct.error && bars.length) {
            section.add_child(new St.Label({
                text: `Refresh error: ${acct.error}`,
                style_class: 'quota-menu-error',
            }));
        }
    }

    _tailnetSubtitle() {
        if (!this._config.tailnet_scan)
            return 'Local machine only';
        if (this._refreshing)
            return 'Scanning tailnet…';
        const tn = this._data.tailnet;
        if (!tn || !tn.enabled)
            return 'Enabled · waiting for scan';
        if (tn.error)
            return String(tn.error);
        const hosts = Array.isArray(tn.hosts_ok) ? tn.hosts_ok : [];
        if (!hosts.length)
            return 'No reachable hosts';
        if (hosts.length <= 3)
            return `${hosts.length === 1 ? '1 host' : `${hosts.length} hosts`}: ${hosts.join(', ')}`;
        return `${hosts.length} hosts scanned`;
    }

    _rebuildMenu() {
        this.menu.removeAll();

        // Follow the popup's text color independently of the panel theme.
        const actor = this.menu.actor;
        const fg = actor.get_stage() && actor.get_theme_node().get_foreground_color();
        const dark = fg && (fg.red + fg.green + fg.blue > 3 * 128);
        const scroll = new St.ScrollView({
            style_class: 'quota-menu-scroll',
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
            overlay_scrollbars: true,
        });
        const listBox = new St.BoxLayout({ style_class: 'quota-menu-list', vertical: true });
        if (dark)
            listBox.add_style_class_name('quota-menu-dark');

        SERVICES.forEach((spec, idx) => {
            if (idx > 0)
                listBox.add_child(new St.Bin({ style_class: 'quota-menu-divider', x_expand: true }));

            const svc = this._serviceById[spec.id];
            const accounts = accountsOf(svc);
            const multiAccount = accounts.length > 1;
            const section = new St.BoxLayout({ style_class: 'quota-menu-section', vertical: true, x_expand: true });

            const header = new St.BoxLayout({ style_class: 'quota-menu-header', y_align: Clutter.ActorAlign.CENTER });
            header.add_child(new St.Icon({
                gicon: this._iconForFile(dark ? spec.icon : spec.darkIcon),
                icon_size: 15,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            header.add_child(new St.Label({ text: spec.name, style_class: 'quota-menu-title', y_align: Clutter.ActorAlign.CENTER }));
            header.add_child(new St.Label({
                text: spec.harness,
                style_class: 'quota-menu-harness',
                x_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            if (multiAccount) {
                header.add_child(new St.Label({
                    text: `${accounts.length} accounts`,
                    style_class: 'quota-menu-plan',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            } else if (accounts.length === 1 && accounts[0].meta && accounts[0].meta.plan) {
                header.add_child(new St.Label({
                    text: String(accounts[0].meta.plan),
                    style_class: 'quota-menu-plan',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            } else if (svc && svc.meta && svc.meta.plan) {
                header.add_child(new St.Label({
                    text: String(svc.meta.plan),
                    style_class: 'quota-menu-plan',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            section.add_child(header);

            if (!accounts.length) {
                const msg = (svc && svc.error) ? svc.error : (this._refreshing ? 'Loading…' : 'No reading available');
                section.add_child(new St.Label({ text: msg, style_class: 'quota-menu-reset' }));
            } else {
                accounts.forEach((acct, ai) => {
                    this._appendMenuAccountBody(section, acct, dark, multiAccount, ai);
                });
            }

            listBox.add_child(section);
        });

        scroll.add_actor(listBox);
        this.menu.addMenuItem(this._makeMenuItem(scroll));

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // Tailnet scan option row
        const settingRow = new St.BoxLayout({
            style_class: 'quota-menu-setting',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        if (dark)
            settingRow.add_style_class_name('quota-menu-dark');

        const settingText = new St.BoxLayout({
            style_class: 'quota-menu-setting-text',
            vertical: true,
            x_expand: true,
        });
        settingText.add_child(new St.Label({
            text: 'Scan tailnet',
            style_class: 'quota-menu-setting-title',
        }));
        settingText.add_child(new St.Label({
            text: this._tailnetSubtitle(),
            style_class: 'quota-menu-setting-sub',
        }));
        settingRow.add_child(settingText);

        const toggleBtn = new St.Button({
            label: this._config.tailnet_scan ? 'On' : 'Off',
            style_class: this._config.tailnet_scan ? 'quota-toggle-button active' : 'quota-toggle-button',
            reactive: true,
            can_focus: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        toggleBtn.connect('clicked', () => {
            this._toggleTailnetScan();
        });
        settingRow.add_child(toggleBtn);
        this.menu.addMenuItem(this._makeMenuItem(settingRow));

        const footer = new St.BoxLayout({ style_class: 'quota-menu-footer', x_expand: true, y_align: Clutter.ActorAlign.CENTER });
        if (dark)
            footer.add_style_class_name('quota-menu-dark');
        let updatedText;
        if (this._refreshing) {
            updatedText = 'Refreshing quotas…';
        } else if (this._data.read_epoch) {
            updatedText = `Updated ${formatClock(this._data.read_epoch)} (${formatAge(this._data.read_epoch)})`;
        } else if (this._data.attempt_epoch) {
            updatedText = `Last checked ${formatAge(this._data.attempt_epoch)} (failed)`;
        } else {
            updatedText = 'Not yet updated';
        }
        footer.add_child(new St.Label({
            text: updatedText,
            style_class: 'quota-menu-updated',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        }));

        const refreshBtn = new St.Button({
            label: this._refreshing ? 'Refreshing…' : 'Refresh',
            style_class: 'quota-refresh-button',
            reactive: !this._refreshing,
            can_focus: true,
        });
        refreshBtn.connect('clicked', () => {
            this._triggerRefresh();
        });
        footer.add_child(refreshBtn);

        this.menu.addMenuItem(this._makeMenuItem(footer));
    }

    destroy() {
        this._destroyed = true;
        this.menu.disconnect(this._menuSignalId);
        this._cancelHideTooltip();
        if (this._scaleSignalId && this._themeContext) {
            this._themeContext.disconnect(this._scaleSignalId);
            this._scaleSignalId = 0;
        }
        if (this._refreshTimerId) {
            GLib.source_remove(this._refreshTimerId);
            this._refreshTimerId = 0;
        }
        if (this._tickTimerId) {
            GLib.source_remove(this._tickTimerId);
            this._tickTimerId = 0;
        }
        this._cancelInFlightRefresh();
        if (this._tooltip) {
            this._tooltip.destroy();
            this._tooltip = null;
        }
        this._panelBox.destroy();
    }
};
