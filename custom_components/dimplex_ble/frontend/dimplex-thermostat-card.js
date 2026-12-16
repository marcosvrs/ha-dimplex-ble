const tag = "dimplex-thermostat-card";

// The programme attribute is always °C. Core's standard climate attributes
// and the set_temperature action use the user's configured temperature unit.
function temperatureControls(state, fahrenheit) {
  const { programme_target_temperature: programme, temperature, min_temp, max_temp } =
    state.attributes;
  const scheduled = state.state === "auto" && Number.isFinite(programme);
  const toDisplay = (value) => fahrenheit ? (value * 18 + 320) / 10 : value;
  const target = scheduled ? toDisplay(programme) : temperature;
  if (!Number.isFinite(target)) return {};
  const native = scheduled ? programme : fahrenheit ? ((target - 32) * 5) / 9 : target;
  const rounded = Math.round(native * 100) / 100;
  const inRange = (value) => {
    if (!Number.isFinite(min_temp) || !Number.isFinite(max_temp)) return undefined;
    const shown = toDisplay(value);
    return shown >= min_temp && shown <= max_temp ? shown : undefined;
  };
  return {
    target,
    down: inRange(Math.ceil(rounded) - 1),
    up: inRange(Math.floor(rounded) + 1),
  };
}

class DimplexThermostatCard extends HTMLElement {
  #hass;
  #config;
  #state;
  #unit;
  #language;
  #format;
  #pending = false;
  #error;
  #controls;
  #ui;

  constructor() {
    super();
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 14px 16px 16px; }
        header, .controls { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
        header { color: var(--secondary-text-color); }
        header button { font: inherit; color: var(--primary-text-color); background: none; border: 0; padding: 6px 0; text-align: start; }
        .controls { padding-top: 12px; }
        .temperature { font-size: 1.65rem; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .controls button { min-width: 44px; min-height: 44px; border: 1px solid var(--divider-color); border-radius: 50%; color: var(--primary-text-color); background: transparent; font-size: 1.4rem; }
        button:not(:disabled) { cursor: pointer; }
        button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 3px; }
        button:disabled { opacity: 0.45; }
        .status { color: var(--secondary-text-color); font-size: 0.9rem; margin-top: 8px; }
        .error { color: var(--error-color); margin-top: 8px; }
      </style>
      <ha-card>
        <header><button type="button" class="name"></button><span class="mode"></span></header>
        <div class="controls">
          <button type="button" class="minus" aria-label="Decrease target temperature">−</button>
          <output class="temperature" aria-label="Target temperature"></output>
          <button type="button" class="plus" aria-label="Increase target temperature">+</button>
        </div>
        <div class="status" role="status" hidden></div>
        <div class="error" role="alert" hidden></div>
      </ha-card>`;
    this.#ui = Object.fromEntries(
      ["name", "mode", "temperature", "minus", "plus", "status", "error"].map(
        (part) => [part, root.querySelector(`.${part}`)],
      ),
    );
    this.#ui.minus.addEventListener("click", () => this.#adjust("down"));
    this.#ui.plus.addEventListener("click", () => this.#adjust("up"));
    this.#ui.name.addEventListener("click", () => {
      this.dispatchEvent(new CustomEvent("hass-more-info", {
        bubbles: true,
        composed: true,
        detail: { entityId: this.#config.entity },
      }));
    });
  }

  setConfig(config) {
    if (typeof config?.entity !== "string" || !/^climate\.[a-z0-9_]+$/.test(config.entity)) {
      throw new Error("Select a Dimplex climate entity");
    }
    this.#config = config;
    this.#error = undefined;
    this.#update();
  }

  set hass(hass) {
    this.#hass = hass;
    const state = hass.states[this.#config?.entity];
    const unit = hass.config.unit_system.temperature;
    const language = hass.locale.language;
    if (state !== this.#state || unit !== this.#unit || language !== this.#language) {
      this.#update();
    }
  }

  getCardSize() { return 2; }

  getGridOptions() { return { columns: 12, rows: "auto", min_columns: 6 }; }

  #update() {
    const { name, mode, temperature, minus, plus, status, error } = this.#ui;
    const config = this.#config;
    const hass = this.#hass;
    if (!config || !hass) return;
    const state = this.#state = hass.states[config.entity];
    const unit = this.#unit = hass.config.unit_system.temperature;
    if (this.#language !== hass.locale.language) {
      this.#language = hass.locale.language;
      this.#format = new Intl.NumberFormat(this.#language, { maximumFractionDigits: 1 });
    }
    const available = state && state.state !== "unknown" && state.state !== "unavailable";
    this.#controls = available ? temperatureControls(state, unit === "°F") : {};
    const { target, down, up } = this.#controls;

    name.textContent = config.name ?? (state ? hass.formatEntityName(state) : config.entity);
    name.disabled = !state;
    name.title = "More info";
    mode.textContent = state ? hass.formatEntityState(state) : "";
    if (available && state.state !== "auto" && state.attributes.preset_mode) {
      mode.textContent = hass.formatEntityAttributeValue(state, "preset_mode");
    }
    temperature.textContent = target === undefined ? "—" : `${this.#format.format(target)} ${unit}`;
    minus.disabled = this.#pending || down === undefined;
    plus.disabled = this.#pending || up === undefined;
    status.textContent = this.#pending ? "Setting temperature…" : !state ? "Heater not found" : available && target === undefined ? "No active target" : "";
    status.hidden = !status.textContent;
    error.textContent = this.#error ?? "";
    error.hidden = !this.#error;
  }

  async #adjust(direction) {
    const temperature = this.#controls?.[direction];
    if (this.#pending || temperature === undefined) return;
    const config = this.#config;
    this.#pending = true;
    this.#error = undefined;
    this.#update();
    try {
      await this.#hass.callService("climate", "set_temperature", {
        entity_id: config.entity,
        temperature,
      });
    } catch (error) {
      if (this.#config === config) this.#error = error?.message || "Could not set temperature";
    } finally {
      this.#pending = false;
      this.#update();
    }
  }
}

if (!customElements.get(tag)) {
  customElements.define(tag, DimplexThermostatCard);
  (window.customCards ??= []).push({
    type: tag,
    name: "Dimplex thermostat",
    description: "See the Auto target and adjust it with minus and plus",
  });
}
