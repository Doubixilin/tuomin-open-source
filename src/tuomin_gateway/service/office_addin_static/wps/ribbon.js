/*
 * WPS 加载项入口：功能区回调。WPS 启动时加载 index.html，并按 ribbon.xml 里
 * 写的名字调用这里的全局函数。
 */
var TUOMIN_PANE_KEY = "tuomin_taskpane_id";

function tuominHost() {
    if (typeof wps !== "undefined" && wps) {
        return wps;
    }
    return window.Application;
}

function tuominPaneUrl() {
    /* 本页在 …/office-addin/t/<配对令牌>/wps/index.html，侧栏页面在上一级。 */
    var href = window.location.href.split("#")[0].split("?")[0];
    var folder = href.substring(0, href.lastIndexOf("/"));
    var root = folder.substring(0, folder.lastIndexOf("/") + 1);
    return root + "taskpane.html?host=wps";
}

function tuominTogglePane() {
    var host = tuominHost();
    var pane = null;
    var id = null;
    try {
        id = host.PluginStorage.getItem(TUOMIN_PANE_KEY);
    } catch (e) {}
    if (id) {
        try {
            pane = host.GetTaskPane(id);
            /* 存下的编号可能来自上一次运行：读一下属性确认它还活着。 */
            pane.Visible = !pane.Visible;
            return;
        } catch (e2) {
            pane = null;
        }
    }
    pane = host.CreateTaskPane(tuominPaneUrl());
    try {
        host.PluginStorage.setItem(TUOMIN_PANE_KEY, pane.ID);
    } catch (e3) {}
    try {
        pane.DockPosition = 2; /* 靠右 */
        pane.Width = 360;
    } catch (e4) {}
    pane.Visible = true;
}

function OnAddinLoad(ribbonUI) {
    var host = tuominHost();
    try {
        if (host && typeof host.ribbonUI !== "object") {
            host.ribbonUI = ribbonUI;
        }
    } catch (e) {}
    return true;
}

function OnAction(control) {
    var id = control && (control.Id || (typeof control.get_Id === "function" ? control.get_Id() : ""));
    if (id === "btnTuominPane") {
        try {
            tuominTogglePane();
        } catch (e) {
            try {
                alert("打不开脱敏侧栏：请确认 Tuomin 正在运行");
            } catch (e2) {}
        }
    }
    return true;
}

function GetImage(control) {
    return "icon.png";
}

window.OnAddinLoad = OnAddinLoad;
window.OnAction = OnAction;
window.GetImage = GetImage;
