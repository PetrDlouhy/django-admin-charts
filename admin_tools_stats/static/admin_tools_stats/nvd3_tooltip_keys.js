// nvd3 writes tooltip keys with innerHTML, and chart series are named after
// database values, so a stored "<img onerror>" would run in the viewer's
// browser. Every nvd3 tooltip (interactive guidelines too) comes from
// nv.models.tooltip; make its default key formatter escape the key.
(function () {
    var createTooltip = nv.models.tooltip;

    function escapeHtml(text) {
        var cell = document.createElement("div");
        cell.textContent = String(text);
        return cell.innerHTML;
    }

    nv.models.tooltip = function () {
        return createTooltip().keyFormatter(escapeHtml);
    };
})();
