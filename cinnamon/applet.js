/* Cinnamon 6.4 (Linux Mint 22.1) */
'use strict';

const { Gio } = imports.gi;
const Applet = imports.ui.applet;
const PopupMenu = imports.ui.popupMenu;
const { QuotaMeters } = require('./shared/indicator');

function makeMenuItem(child) {
    const item = new PopupMenu.PopupBaseMenuItem({ reactive: false });
    item.addActor(child, { expand: true });
    return item;
}

class QuotaApplet extends Applet.Applet {
    constructor(metadata, orientation, panelHeight, instanceId) {
        super(orientation, panelHeight, instanceId);
        this.menu = new Applet.AppletPopupMenu(this, orientation);
        this._menuManager.addMenu(this.menu);
        const sharedDir = Gio.File.new_for_path(metadata.path).get_child('shared');
        this.meters = new QuotaMeters(this.actor, this.menu, sharedDir, makeMenuItem);
    }

    on_applet_clicked() {
        this.menu.toggle();
    }

    on_applet_removed_from_panel() {
        this.meters.destroy();
        this.menu.destroy();
    }
}

function main(metadata, orientation, panelHeight, instanceId) {
    return new QuotaApplet(metadata, orientation, panelHeight, instanceId);
}
