(() => {
  const initAskFilters = () => {
    const list = document.querySelector("#list");
    const controls = document.querySelector("#controls");
    if (!list || !controls) return;

    const asks = Array.from(list.querySelectorAll(".event"));
    const categories = document.querySelector("#cats");
    const search = document.querySelector("#q");
    const city = document.querySelector("#city");
    const from = document.querySelector("#from");
    const sort = document.querySelector("#sort");
    const count = document.querySelector("#count");
    const empty = document.querySelector("#empty");

    controls.hidden = false;
    if (categories) categories.hidden = false;

    const isoDate = (ask) => (ask.dataset.date || "").slice(0, 10);

    const update = () => {
      const query = search.value.trim().toLocaleLowerCase();
      const selectedCity = city.value;
      const earliestDate = from.value;
      const selectedCategory = categories
        ? categories.querySelector('[aria-pressed="true"]')?.dataset.cat || ""
        : "";

      const filtered = asks.filter((ask) => {
        const matchesSearch = (ask.dataset.text || "").toLocaleLowerCase().includes(query);
        const matchesCity = !selectedCity || ask.dataset.city === selectedCity;
        const matchesDate = !earliestDate || isoDate(ask) >= earliestDate;
        const matchesCategory = !selectedCategory || ask.dataset.cat === selectedCategory;
        return matchesSearch && matchesCity && matchesDate && matchesCategory;
      });

      filtered.sort((a, b) => {
        if (sort.value === "low") {
          return Number(a.dataset.price) - Number(b.dataset.price)
            || isoDate(a).localeCompare(isoDate(b));
        }
        return isoDate(a).localeCompare(isoDate(b))
          || Number(a.dataset.price) - Number(b.dataset.price);
      });

      const visible = new Set(filtered);
      for (const ask of filtered) list.append(ask);
      for (const ask of asks) ask.hidden = !visible.has(ask);

      count.textContent = `${filtered.length} open ask${filtered.length === 1 ? "" : "s"}`;
      empty.hidden = filtered.length > 0;
    };

    controls.querySelectorAll("input").forEach((input) => {
      input.addEventListener("input", update);
    });
    controls.querySelectorAll("select").forEach((select) => {
      select.addEventListener("change", update);
    });
    categories?.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-cat]");
      if (!button) return;
      categories.querySelectorAll("button[data-cat]").forEach((chip) => {
        chip.setAttribute("aria-pressed", String(chip === button));
      });
      update();
    });

    update();
  };

  const initAdminTabs = () => {
    const tabs = document.querySelector("#tabs");
    if (!tabs) return;
    const buttons = Array.from(tabs.querySelectorAll("[role=tab]"));
    const panels = buttons.map((button) => (
      document.getElementById(button.getAttribute("aria-controls"))
    ));
    if (!buttons.length || panels.some((panel) => !panel)) return;

    const activate = (selected, focus = false) => {
      buttons.forEach((button, index) => {
        const active = button === selected;
        button.setAttribute("aria-selected", String(active));
        button.tabIndex = active ? 0 : -1;
        panels[index].hidden = !active;
      });
      if (focus) selected.focus();
    };

    tabs.hidden = false;
    buttons.forEach((button) => {
      button.addEventListener("click", () => activate(button));
    });
    tabs.addEventListener("keydown", (event) => {
      const index = buttons.indexOf(event.target.closest("[role=tab]"));
      if (index < 0) return;
      let nextIndex;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        nextIndex = (index + 1) % buttons.length;
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        nextIndex = (index - 1 + buttons.length) % buttons.length;
      } else if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = buttons.length - 1;
      } else {
        return;
      }
      event.preventDefault();
      activate(buttons[nextIndex], true);
    });
    activate(buttons.find((button) => button.getAttribute("aria-selected") === "true") || buttons[0]);
  };

  initAskFilters();
  initAdminTabs();
})();
