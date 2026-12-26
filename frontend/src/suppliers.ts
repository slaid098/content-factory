/** Supplier tab: read-only refill status with pause, reset and run actions. */

import type { StepRunResult, SupplierSummary, SupplierVariantStock } from "./api";
import { supplierPrompts } from "./api";
import { el } from "./dom";
import { errorMessage } from "./lib/errors";
import type { ToastView } from "./toast";

export interface SupplierViewElements {
  list: HTMLElement;
}

export interface SupplierViewOptions {
  toast: ToastView;
  onToggle: (supplier: SupplierSummary) => Promise<void>;
  onReset: (supplier: SupplierSummary) => Promise<void>;
  onRun: (supplier: SupplierSummary, stepId: string) => Promise<StepRunResult>;
}

export interface SupplierView {
  render: (suppliers: SupplierSummary[]) => void;
}

/** Build the supplier tab around the mockup shell. */
export function createSupplierView(
  elements: SupplierViewElements,
  options: SupplierViewOptions,
): SupplierView {
  let current: SupplierSummary[] = [];

  function render(suppliers: SupplierSummary[]): void {
    current = suppliers;
    if (suppliers.length === 0) {
      elements.list.replaceChildren(el("div", "empty", "Поставщиков нет"));
      return;
    }
    elements.list.replaceChildren(...suppliers.map((supplier) => buildCard(supplier)));
  }

  function buildCard(supplier: SupplierSummary): HTMLElement {
    const card = el("div", "supplier-card");
    card.dataset.supplier = supplier.id;
    card.dataset.mode = supplier.status.mode;

    const head = el("div", "supplier-head");
    const titleBlock = el("div");
    titleBlock.append(el("div", "profile-num", "Поставщик"));
    const titleRow = el("div", "title-row");
    titleRow.append(
      el("span", "card-title", supplier.id),
      el("span", "type-tag", supplierTypeLabel(supplier)),
      el(
        "span",
        supplier.status.mode === "manual" ? "mode-tag manual" : "mode-tag auto",
        supplier.status.mode,
      ),
    );
    titleBlock.append(titleRow);
    if (supplier.description !== "") {
      titleBlock.append(el("div", "sub", supplier.description));
    }

    const actions = el("div", "supplier-actions");
    const stock = el("div", "card-stock");
    stock.append(
      el("span", "spec-label", "Цель добора"),
      el("span", "stock", `target ${supplier.target}`),
    );
    const toggle = el(
      "button",
      `btn mode-btn ${supplier.status.mode}`,
      supplier.status.mode === "manual" ? "▶ Запустить" : "⏸ Пауза",
    );
    toggle.type = "button";
    toggle.dataset.supplierToggle = supplier.id;
    toggle.addEventListener("click", () => {
      const target = supplier.status.mode === "manual" ? "auto" : "manual";
      void runAction(card, toggle, () => options.onToggle(supplier), `Режим: ${target}`);
    });
    actions.append(stock, toggle);
    head.append(titleBlock, actions);
    card.append(head);

    if (supplier.status.tripReason !== null) {
      const trip = el("div", "trip-line", `предохранитель: ${supplier.status.tripReason}`);
      const reset = el("button", "btn tiny", "Сбросить");
      reset.type = "button";
      reset.dataset.supplierReset = supplier.id;
      reset.addEventListener("click", () => {
        void runAction(card, reset, () => options.onReset(supplier), "Предохранитель сброшен");
      });
      trip.append(reset);
      card.append(trip);
    }

    const specs = el("div", "spec-grid");
    appendSpec(specs, "Режим", supplier.status.mode);
    appendSpec(specs, "Цель добора", `target ${supplier.target}`);
    appendSpec(specs, "Порог добора", `refill_at ${supplier.refillAt}`);
    appendSpec(specs, "Варианты", String(supplier.variants.length));
    card.append(specs);

    const variants = el("div", "supplier-variants");
    variants.append(el("div", "mini-label", "Варианты"));
    for (const variant of supplier.variants) {
      const stockRow = findStock(supplier, variant.id);
      const row = el("div", "variant-row");
      row.dataset.variant = variant.id;
      const value = stockRow === null ? "raw 0 · claimed 0 · pending 0" : stockText(stockRow);
      row.append(el("b", "", variant.id), el("span", "sub", `${variant.type} · ${value}`));
      variants.append(row);
    }
    card.append(variants);

    const prompts = el("div", "supplier-prompts");
    prompts.append(el("div", "mini-label", "Промпты и правила"));
    const promptItems = supplierPrompts(supplier);
    if (promptItems.length === 0) {
      prompts.append(el("p", "sub", "Промптов нет"));
    }
    for (const item of promptItems) {
      const line = el("div", "prompt-line");
      line.dataset.variant = item.variantId;
      line.dataset.step = item.stepId;
      line.append(el("b", "", `${item.variantId} / ${item.stepId} · ${item.cube}`));
      for (const text of item.lines) {
        line.append(el("div", "prompt-text", text));
      }
      prompts.append(line);
    }
    card.append(prompts);

    const steps = el("div", "supplier-steps");
    steps.append(el("div", "mini-label", "Шаги"));
    if (supplier.status.steps.length === 0) {
      steps.append(el("p", "sub", "Шагов нет"));
    }
    for (const step of supplier.status.steps) {
      const line = el("div", "check-line");
      line.dataset.supplierStep = step.step;
      line.append(el("b", "", step.step));
      const cell = el("span", "", `${step.mode} · limit ${step.limit} `);
      const run = el("button", "btn tiny", "Выполнить");
      run.type = "button";
      run.dataset.runSupplierStep = step.step;
      const result = el("span", "sub", "");
      result.dataset.runResult = step.step;
      run.addEventListener("click", () => {
        void runStep(card, run, result, supplier, step.step);
      });
      cell.append(run, result);
      line.append(cell);
      steps.append(line);
    }
    card.append(steps);
    return card;
  }

  async function runStep(
    card: HTMLElement,
    button: HTMLButtonElement,
    result: HTMLElement,
    supplier: SupplierSummary,
    stepId: string,
  ): Promise<void> {
    setBusy(card, button, true);
    result.textContent = "Запуск…";
    try {
      const run = await options.onRun(supplier, stepId);
      result.textContent = run.flowRunId === null ? "Запущено" : `Запущено · ${run.flowRunId}`;
    } catch (error) {
      result.textContent = errorMessage(error);
      options.toast.show(errorMessage(error));
    } finally {
      setBusy(card, button, false);
    }
  }

  async function runAction(
    card: HTMLElement,
    button: HTMLButtonElement,
    action: () => Promise<void>,
    okMessage: string,
  ): Promise<void> {
    setBusy(card, button, true);
    try {
      await action();
      options.toast.show(okMessage);
    } catch (error) {
      options.toast.show(errorMessage(error));
    } finally {
      setBusy(card, button, false);
      render(current);
    }
  }

  return { render };
}

function setBusy(card: HTMLElement, button: HTMLButtonElement, busy: boolean): void {
  button.disabled = busy;
  button.classList.toggle("busy", busy);
  for (const other of card.querySelectorAll<HTMLButtonElement>("button")) {
    other.disabled = busy;
  }
}

function supplierTypeLabel(supplier: SupplierSummary): string {
  const variant = supplier.variants[0];
  return variant === undefined ? "—" : variant.type;
}

function findStock(supplier: SupplierSummary, variantId: string): SupplierVariantStock | null {
  return supplier.status.variants.find((item) => item.variantId === variantId) ?? null;
}

function stockText(stock: SupplierVariantStock): string {
  return `raw ${stock.raw} · claimed ${stock.claimed} · pending ${stock.pending}`;
}

function appendSpec(parent: HTMLElement, label: string, value: string): void {
  const block = el("div", "spec");
  block.append(el("span", "spec-label", label), el("span", "spec-val", value));
  parent.append(block);
}
