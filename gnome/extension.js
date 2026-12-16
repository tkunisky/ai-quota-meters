/* GNOME Shell 3.36 (Ubuntu 20.04) */
'use strict';

const Main = imports.ui.main;
const PanelMenu = imports.ui.panelMenu;
const PopupMenu = imports.ui.popupMenu;
const Me = imports.misc.extensionUtils.getCurrentExtension();
const { QuotaMeters } = Me.imports.shared.indicator;

let button = null;
let meters = null;

function makeMenuItem(child) {
    const item = new PopupMenu.PopupBaseMenuItem({ reactive: false, can_focus: false });
    item.add_child(child);
    return item;
}

function init() {
}

function enable() {
    button = new PanelMenu.Button(0.5, 'AI Quota Meters', false);
    meters = new QuotaMeters(button, button.menu, Me.dir.get_child('shared'), makeMenuItem);
    Main.panel.addToStatusArea('quota-meters', button, 0, 'right');
}

function disable() {
    if (meters)
        meters.destroy();
    if (button)
        button.destroy();
    meters = null;
    button = null;
}
