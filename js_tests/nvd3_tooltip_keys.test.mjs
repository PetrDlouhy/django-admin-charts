// nvd3 1.8 writes each tooltip row as .html(keyFormatter(series.key)). The fake
// nv.models.tooltip keeps nvd3's chainable keyFormatter option with its
// identity default; the tests write the formatted key with innerHTML the way
// nvd3 does.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import { JSDOM } from "jsdom";

const source = fs.readFileSync(
    path.join(
        path.dirname(fileURLToPath(import.meta.url)),
        "..", "admin_tools_stats", "static", "admin_tools_stats", "nvd3_tooltip_keys.js"
    ),
    "utf8"
);

const PAYLOAD = '<img src=x onerror="window.pwned=true">';

function page() {
    const dom = new JSDOM("<!doctype html><html><body></body></html>", { runScripts: "outside-only" });
    const win = dom.window;
    win.nv = {
        models: {
            tooltip() {
                let keyFormatter = (key) => key;
                const tooltip = {
                    keyFormatter(formatter) {
                        if (!arguments.length) return keyFormatter;
                        keyFormatter = formatter;
                        return tooltip;
                    },
                };
                return tooltip;
            },
        },
    };
    win.eval(source);
    return win;
}

function renderKey(win, key) {
    const cell = win.document.createElement("td");
    cell.innerHTML = win.nv.models.tooltip().keyFormatter()(key, 0);
    return cell;
}

describe("nvd3 tooltip keys", () => {
    it("renders a series name with markup as text", () => {
        const cell = renderKey(page(), PAYLOAD);
        assert.equal(cell.querySelector("img"), null);
        assert.equal(cell.textContent, PAYLOAD);
    });

    it("keeps plain series names as they are", () => {
        assert.equal(renderKey(page(), "Blender 4.2 & older").textContent, "Blender 4.2 & older");
    });

    it("renders a numeric key as its text", () => {
        assert.equal(renderKey(page(), 42).textContent, "42");
    });
});
