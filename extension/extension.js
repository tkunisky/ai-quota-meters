/* AI Quota Meters — GNOME Shell 3.36 extension
 *
 * Shows monochrome logos for Claude, OpenAI, and Gemini in the Ubuntu top bar,
 * each followed by full-height glued vertical quota bars ordered by decreasing
 * time span and increasing specificity (e.g. 1w > 1w Fable > 1d > 5h).
 * Hovering shows a focused tooltip; clicking opens a detailed breakdown menu.
 */

'use strict';

const { Clutter, Gio, GLib, GObject, St } = imports.gi;
const ByteArray = imports.byteArray;

const Main = imports.ui.main;
const PanelMenu = imports.ui.panelMenu;
const PopupMenu = imports.ui.popupMenu;
const ExtensionUtils = imports.misc.extensionUtils;

const Me = ExtensionUtils.getCurrentExtension();

const REFRESH_INTERVAL_SEC = 300;   // Probe CLIs every 5 minutes
const TICK_INTERVAL_SEC = 60;       // Update relative times / staleness every minute
const STALE_AFTER_SEC = 20 * 60;    // Dim readings older than 20 minutes
const CACHE_WARM_SEC = 120;         // Trigger background refresh on startup if cache older than 2m
const BAR_WIDTH = 7;                // Logical px width of each vertical bar
const BAR_SEP = 1;                  // Logical px dark glue hairline between adjacent bars
const FRAME_BORDER = 1;             // Logical px outer frame around a service's glued bars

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

function levelColor(percent) {
    if (percent <= 5) return { r: 0.78, g: 0.22, b: 0.20, hex: '#c73833' };
    if (percent <= 15) return { r: 0.89, g: 0.34, b: 0.32, hex: '#e35752' };
    if (percent <= 25) return { r: 0.90, g: 0.67, b: 0.24, hex: '#e6ab3d' };
    if (percent <= 50) return { r: 0.64, g: 0.78, b: 0.24, hex: '#a3c73d' };
    return { r: 0.26, g: 0.72, b: 0.51, hex: '#42b883' };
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

function resetCountOf(svc) {
    const raw = svc && svc.meta && svc.meta.resets_available;
    return (typeof raw === 'number' && isFinite(raw) && raw > 0) ? Math.floor(raw) : 0;
}

function formatResetCount(count) {
    return count === 1 ? '1 reset available' : `${count} resets available`;
}

function cacheFilePath() {
    const cacheRoot = GLib.get_user_cache_dir();
    return GLib.build_filenamev([cacheRoot, 'quota-meters', 'snapshot.json']);
}

function iconForFile(filename) {
    const file = Me.dir.get_child('icons').get_child(filename);
    return new Gio.FileIcon({ file });
}

function fetcherScriptPath() {
    const inside = Me.dir.get_child('quota_fetch.py');
    if (inside.query_exists(null))
        return inside.get_path();
    const fallback = Me.dir.get_parent().get_child('quota_fetch.py');
    return fallback.get_path();
}

var QuotaMetersIndicator = GObject.registerClass(
class QuotaMetersIndicator extends PanelMenu.Button {
    _init() {
        super._init(0.5, 'AI Quota Meters', false);
        this.add_style_class_name('quota-meters-button');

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

        this._data = { read: null, read_epoch: null, attempt_epoch: null, services: [] };
        this._serviceById = {};
        this._widgets = {};
        this._hoveredServiceId = null;
        this._hoveredBarIndex = -1;

        this._panelBox = new St.BoxLayout({
            style_class: 'quota-meters-panel-box',
            y_expand: true,
            y_align: Clutter.ActorAlign.FILL,
        });
        this.add_child(this._panelBox);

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

        this.menu.connect('open-state-changed', (_menu, isOpen) => {
            if (isOpen) {
                this._hideTooltipNow();
                this._rebuildMenu();
            }
        });

        this._loadCacheSync();
        this._applyData();
        // Populate menu immediately so GNOME 3.36's PopupMenu.open() does not skip opening on isEmpty()
        this._rebuildMenu();

        const age = this._data.read_epoch ? (Date.now() / 1000 - this._data.read_epoch) : Infinity;
        if (age > CACHE_WARM_SEC)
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
                    this._showTooltip(this._hoveredServiceId, this._hoveredBarIndex);
                return GLib.SOURCE_CONTINUE;
            }
        );
    }

    _scale() {
        return Math.max(1, this._themeContext ? this._themeContext.scale_factor : 1);
    }

    _metrics() {
        const sf = this._scale();
        return {
            sf,
            barW: Math.round(BAR_WIDTH * sf),
            sepW: Math.max(1, Math.round(BAR_SEP * sf)),
            border: Math.max(1, Math.round(FRAME_BORDER * sf)),
        };
    }

    _setHovered(serviceId, barIndex) {
        const prevService = this._hoveredServiceId;
        const prevBar = this._hoveredBarIndex;
        if (prevService === serviceId && prevBar === barIndex)
            return;

        this._hoveredServiceId = serviceId;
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
            gicon: iconForFile(spec.icon),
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
            gicon: iconForFile('reset.svg'),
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

        const widget = { spec, group, icon, area, resetBadge, resetCountLabel };

        area.connect('repaint', (drawingArea) => {
            this._drawBars(drawingArea, spec.id);
        });

        // notify::hover avoids enter/leave flicker when crossing between icon and bars
        group.connect('notify::hover', () => {
            if (group.hover) {
                this._cancelHideTooltip();
                if (!this.menu.isOpen) {
                    const barIdx = (this._hoveredServiceId === spec.id) ? this._hoveredBarIndex : -1;
                    this._setHovered(spec.id, barIdx);
                    this._showTooltip(spec.id, barIdx);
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
            const idx = this._barIndexAt(spec.id, stageX - areaX);
            if (this._hoveredServiceId !== spec.id || this._hoveredBarIndex !== idx) {
                this._setHovered(spec.id, idx);
                this._showTooltip(spec.id, idx);
            }
            return Clutter.EVENT_PROPAGATE;
        });

        area.connect('leave-event', () => {
            if (this._hoveredServiceId === spec.id && this._hoveredBarIndex !== -1) {
                this._setHovered(spec.id, -1);
                if (this._tooltip.visible && !this.menu.isOpen)
                    this._showTooltip(spec.id, -1);
            }
            return Clutter.EVENT_PROPAGATE;
        });

        group.add_child(icon);
        group.add_child(area);
        group.add_child(resetBadge);
        return widget;
    }

    _barIndexAt(serviceId, localX) {
        const svc = this._serviceById[serviceId];
        const bars = (svc && Array.isArray(svc.bars)) ? svc.bars : [];
        if (!bars.length)
            return -1;
        const m = this._metrics();
        const rel = localX - m.border;
        if (rel < 0)
            return -1;
        const idx = Math.floor(rel / (m.barW + m.sepW));
        return (idx >= 0 && idx < bars.length) ? idx : -1;
    }

    _drawBars(drawingArea, serviceId) {
        const cr = drawingArea.get_context();
        try {
            const [width, height] = drawingArea.get_surface_size();
            if (width <= 0 || height <= 0)
                return;

            const m = this._metrics();
            const svc = this._serviceById[serviceId];
            const bars = (svc && Array.isArray(svc.bars)) ? svc.bars : [];
            const isHoveredService = this._hoveredServiceId === serviceId;
            const innerH = Math.max(1, height - m.border * 2);
            const innerW = Math.max(1, width - m.border * 2);

            // Background track covering full height inside the crisp outer frame
            cr.setSourceRGBA(1.0, 1.0, 1.0, 0.13);
            cr.rectangle(m.border, m.border, innerW, innerH);
            cr.fill();

            if (!bars.length) {
                cr.setSourceRGBA(1.0, 1.0, 1.0, 0.22);
                const ph = Math.max(2, Math.round(innerH * 0.25));
                cr.rectangle(m.border, m.border + innerH - ph, innerW, ph);
                cr.fill();
            } else {
                const count = bars.length;
                for (let i = 0; i < count; i++) {
                    const bar = bars[i];
                    const bx = m.border + i * (m.barW + m.sepW);
                    const pct = clamp(Number(bar.percent) || 0, 0, 100);
                    const col = levelColor(pct);

                    if (pct > 0) {
                        const minFill = Math.max(2, Math.round(2 * m.sf));
                        const fillH = Math.max(minFill, Math.round((pct / 100) * innerH));
                        const by = m.border + innerH - fillH;
                        cr.setSourceRGBA(col.r, col.g, col.b, 0.96);
                        cr.rectangle(bx, by, m.barW, fillH);
                        cr.fill();
                    } else {
                        const emptyH = Math.max(2, Math.round(2 * m.sf));
                        cr.setSourceRGBA(col.r, col.g, col.b, 0.90);
                        cr.rectangle(bx, m.border + innerH - emptyH, m.barW, emptyH);
                        cr.fill();
                    }

                    // Subtle highlight on the specific hovered bar
                    if (isHoveredService && this._hoveredBarIndex === i) {
                        cr.setSourceRGBA(1.0, 1.0, 1.0, 0.24);
                        cr.rectangle(bx, m.border, m.barW, innerH);
                        cr.fill();
                    }

                    // Dark glue divider between adjacent bars in this service
                    if (i < count - 1) {
                        cr.setSourceRGBA(0.0, 0.0, 0.0, 0.65);
                        cr.rectangle(bx + m.barW, m.border, m.sepW, innerH);
                        cr.fill();
                    }
                }
            }

            // Crisp outer frame around the glued bar block
            cr.setSourceRGBA(1.0, 1.0, 1.0, isHoveredService ? 0.48 : 0.24);
            cr.setLineWidth(m.border);
            const half = m.border / 2.0;
            cr.rectangle(half, half, width - m.border, height - m.border);
            cr.stroke();
        } finally {
            cr.$dispose();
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

    _triggerRefresh() {
        if (this._refreshing || this._destroyed)
            return;
        this._refreshing = true;
        this._rebuildMenu();

        const script = fetcherScriptPath();
        try {
            this._cancellable = new Gio.Cancellable();
            const proc = Gio.Subprocess.new(
                ['python3', script],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE
            );
            this._proc = proc;
            proc.communicate_utf8_async(null, this._cancellable, (p, res) => {
                if (this._proc === p)
                    this._proc = null;
                this._refreshing = false;
                this._cancellable = null;
                if (this._destroyed)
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
                    this._showTooltip(this._hoveredServiceId, this._hoveredBarIndex);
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
        const m = this._metrics();
        for (const spec of SERVICES) {
            const widget = this._widgets[spec.id];
            const svc = this._serviceById[spec.id];
            const bars = (svc && Array.isArray(svc.bars)) ? svc.bars : [];
            const count = Math.max(1, bars.length);
            const width = m.border * 2 + count * m.barW + Math.max(0, count - 1) * m.sepW;
            widget.area.set_width(width);
            widget.area.queue_repaint();

            const resets = resetCountOf(svc);
            if (resets > 0) {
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
            const isStale = !svc || !svc.read_epoch || (now - svc.read_epoch) > STALE_AFTER_SEC;
            widget.group.opacity = isStale ? 145 : 255;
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
        this._setHovered(null, -1);
        if (this._tooltip)
            this._tooltip.hide();
    }

    _showTooltip(serviceId, hoveredBarIndex) {
        if (this._destroyed || this.menu.isOpen)
            return;
        const spec = SERVICES.find(s => s.id === serviceId);
        const widget = this._widgets[serviceId];
        if (!spec || !widget)
            return;

        const svc = this._serviceById[serviceId];
        this._tooltip.destroy_all_children();

        const header = new St.BoxLayout({ style_class: 'quota-tip-header', y_align: Clutter.ActorAlign.CENTER });
        header.add_child(new St.Icon({
            gicon: iconForFile(spec.icon),
            icon_size: 14,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        header.add_child(new St.Label({ text: spec.name, style_class: 'quota-tip-title', y_align: Clutter.ActorAlign.CENTER }));
        const plan = svc && svc.meta && svc.meta.plan ? ` · ${svc.meta.plan}` : '';
        header.add_child(new St.Label({
            text: `${spec.harness}${plan}`,
            style_class: 'quota-tip-sub',
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        this._tooltip.add_child(header);

        const bars = (svc && Array.isArray(svc.bars)) ? svc.bars : [];
        if (!bars.length) {
            const msg = (svc && svc.error) ? svc.error : (this._refreshing ? 'Loading quotas…' : 'No reading yet');
            this._tooltip.add_child(new St.Label({ text: msg, style_class: 'quota-tip-sub' }));
        } else {
            bars.forEach((bar, i) => {
                const row = new St.BoxLayout({
                    style_class: (i === hoveredBarIndex) ? 'quota-tip-row highlighted' : 'quota-tip-row',
                    vertical: true,
                });
                const top = new St.BoxLayout({ style_class: 'quota-tip-row-top' });
                const col = levelColor(bar.percent);
                const swatch = new St.Widget({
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
        }

        const tipResets = resetCountOf(svc);
        if (tipResets > 0) {
            const resetRow = new St.BoxLayout({ style_class: 'quota-tip-resets', y_align: Clutter.ActorAlign.CENTER });
            resetRow.add_child(new St.Icon({
                gicon: iconForFile('reset.svg'),
                icon_size: 13,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            resetRow.add_child(new St.Label({
                text: formatResetCount(tipResets),
                style_class: 'quota-tip-resets-text',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            this._tooltip.add_child(resetRow);
            const details = (svc.meta && Array.isArray(svc.meta.reset_details)) ? svc.meta.reset_details : [];
            for (const line of details)
                this._tooltip.add_child(new St.Label({ text: String(line), style_class: 'quota-tip-resets-detail' }));
        }

        if (svc && svc.error && bars.length) {
            this._tooltip.add_child(new St.Label({
                text: `Last refresh failed: ${svc.error}`,
                style_class: 'quota-tip-error',
            }));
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

    _rebuildMenu() {
        this.menu.removeAll();

        const scroll = new St.ScrollView({
            style_class: 'quota-menu-scroll',
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
            overlay_scrollbars: true,
        });
        const listBox = new St.BoxLayout({ style_class: 'quota-menu-list', vertical: true });

        SERVICES.forEach((spec, idx) => {
            if (idx > 0)
                listBox.add_child(new St.Widget({ style_class: 'quota-menu-divider', x_expand: true }));

            const svc = this._serviceById[spec.id];
            const section = new St.BoxLayout({ style_class: 'quota-menu-section', vertical: true, x_expand: true });

            const header = new St.BoxLayout({ style_class: 'quota-menu-header', y_align: Clutter.ActorAlign.CENTER });
            header.add_child(new St.Icon({
                gicon: iconForFile(spec.darkIcon),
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
            if (svc && svc.meta && svc.meta.plan) {
                header.add_child(new St.Label({
                    text: String(svc.meta.plan),
                    style_class: 'quota-menu-plan',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            section.add_child(header);

            const bars = (svc && Array.isArray(svc.bars)) ? svc.bars : [];
            if (!bars.length) {
                const msg = (svc && svc.error) ? svc.error : (this._refreshing ? 'Loading…' : 'No reading available');
                section.add_child(new St.Label({ text: msg, style_class: 'quota-menu-reset' }));
            } else {
                for (const bar of bars)
                    section.add_child(this._buildMenuBarRow(bar));
            }

            const menuResets = resetCountOf(svc);
            if (menuResets > 0) {
                const resetRow = new St.BoxLayout({ style_class: 'quota-menu-resets', y_align: Clutter.ActorAlign.CENTER });
                resetRow.add_child(new St.Icon({
                    gicon: iconForFile('reset-dark.svg'),
                    icon_size: 13,
                    y_align: Clutter.ActorAlign.CENTER,
                }));
                resetRow.add_child(new St.Label({
                    text: formatResetCount(menuResets),
                    style_class: 'quota-menu-resets-text',
                    y_align: Clutter.ActorAlign.CENTER,
                }));
                section.add_child(resetRow);
                const details = (svc.meta && Array.isArray(svc.meta.reset_details)) ? svc.meta.reset_details : [];
                for (const line of details)
                    section.add_child(new St.Label({ text: String(line), style_class: 'quota-menu-resets-detail' }));
            }

            if (svc && svc.meta) {
                if (svc.meta.credits)
                    section.add_child(new St.Label({ text: String(svc.meta.credits), style_class: 'quota-menu-reset' }));

                if (Array.isArray(svc.meta.secondary_bars) && svc.meta.secondary_bars.length) {
                    section.add_child(new St.Label({
                        text: svc.meta.secondary_label || 'Other pool',
                        style_class: 'quota-menu-secondary-title',
                    }));
                    for (const sbar of svc.meta.secondary_bars)
                        section.add_child(this._buildMenuBarRow(sbar));
                }
            }

            const tipResets = resetCountOf(svc);
        if (tipResets > 0) {
            const resetRow = new St.BoxLayout({ style_class: 'quota-tip-resets', y_align: Clutter.ActorAlign.CENTER });
            resetRow.add_child(new St.Icon({
                gicon: iconForFile('reset.svg'),
                icon_size: 13,
                y_align: Clutter.ActorAlign.CENTER,
            }));
            resetRow.add_child(new St.Label({
                text: formatResetCount(tipResets),
                style_class: 'quota-tip-resets-text',
                y_align: Clutter.ActorAlign.CENTER,
            }));
            this._tooltip.add_child(resetRow);
            const details = (svc.meta && Array.isArray(svc.meta.reset_details)) ? svc.meta.reset_details : [];
            for (const line of details)
                this._tooltip.add_child(new St.Label({ text: String(line), style_class: 'quota-tip-resets-detail' }));
        }

        if (svc && svc.error && bars.length) {
                section.add_child(new St.Label({
                    text: `Refresh error: ${svc.error}`,
                    style_class: 'quota-menu-error',
                }));
            }

            listBox.add_child(section);
        });

        scroll.add_actor(listBox);
        const scrollItem = new PopupMenu.PopupBaseMenuItem({ reactive: false, can_focus: false });
        scrollItem.add_child(scroll);
        this.menu.addMenuItem(scrollItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const footerItem = new PopupMenu.PopupBaseMenuItem({ reactive: false, can_focus: false });
        const footer = new St.BoxLayout({ style_class: 'quota-menu-footer', x_expand: true, y_align: Clutter.ActorAlign.CENTER });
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

        footerItem.add_child(footer);
        this.menu.addMenuItem(footerItem);
    }

    destroy() {
        this._destroyed = true;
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
        if (this._proc) {
            try {
                this._proc.send_signal(15);
            } catch (_e) {
                try {
                    this._proc.force_exit();
                } catch (_e2) {
                    // Already exited
                }
            }
            this._proc = null;
        }
        if (this._cancellable) {
            this._cancellable.cancel();
            this._cancellable = null;
        }
        if (this._tooltip) {
            this._tooltip.destroy();
            this._tooltip = null;
        }
        super.destroy();
    }
});

let _indicator = null;

function init() {
}

function enable() {
    _indicator = new QuotaMetersIndicator();
    Main.panel.addToStatusArea('quota-meters', _indicator, 0, 'right');
}

function disable() {
    if (_indicator) {
        _indicator.destroy();
        _indicator = null;
    }
}
