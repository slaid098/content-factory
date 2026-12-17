/** Read-only settings: six ordered groups with masked values and sources. */

import type { SettingGroup } from "./api";
import { el } from "./dom";

export interface SettingsElements {
  groups: HTMLDetailsElement[];
}

export interface SettingsView {
  render: (groups: SettingGroup[]) => void;
}

/** Fill the six mockup details blocks from the ordered API groups. */
export function createSettingsView(elements: SettingsElements): SettingsView {
  function render(groups: SettingGroup[]): void {
    elements.groups.forEach((details, index) => {
      const group = groups[index];
      if (!group) {
        return;
      }
      const summary = details.querySelector("summary");
      if (summary) {
        const source = el("span", "sum-src", group.source);
        summary.replaceChildren(document.createTextNode(`${group.title} `), source);
      }
      details.open = group.open;
      const list = details.querySelector(".set-list");
      if (!list) {
        return;
      }
      const rows = group.rows.map((row) => {
        const node = el("div", "set-row");
        const keyBlock = el("div");
        keyBlock.append(el("div", "set-key", row.key), el("div", "set-desc", row.description));
        const valueBlock = el("div", "set-val");
        valueBlock.append(document.createTextNode(`${row.value} `), el("span", "src", row.src));
        node.append(keyBlock, valueBlock);
        return node;
      });
      list.replaceChildren(...rows);
    });
  }

  return { render };
}
