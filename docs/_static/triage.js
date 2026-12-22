// The triage explorer: looks up the label for what's chosen. The answers were
// worked out by Stratum's own triage code when the site was built (_ext/stratum_docs.py).
document.addEventListener("DOMContentLoaded", () => {
  for (const box of document.querySelectorAll(".triage-explorer")) {
    const { sizes, index, results } = JSON.parse(box.querySelector("script").textContent);
    const selects = [...box.querySelectorAll("select")];
    const out = box.querySelector(".triage-result");

    // Text with `code` in it, as elements: nothing is read as HTML.
    const line = (tag, text) => {
      const element = document.createElement(tag);
      text.split("`").forEach((part, i) => {
        if (i % 2) element.appendChild(document.createElement("code")).textContent = part;
        else element.append(part);
      });
      return element;
    };
    const list = (title, items) => {
      if (!items.length) return [];
      const ul = document.createElement("ul");
      items.forEach((item) => ul.append(line("li", item)));
      return [line("p", title), ul];
    };

    const show = () => {
      const at = selects.reduce((sum, select, i) => sum * sizes[i] + Number(select.value), 0);
      const { label, key, reasons, evidence } = results[index[at]];
      const badge = document.createElement("span");
      badge.className = `triage-label triage-${key}`;
      badge.textContent = label;
      out.replaceChildren(badge, ...list("Why:", reasons), ...list("In its favour:", evidence));
    };
    selects.forEach((select) => select.addEventListener("change", show));
    show();
  }
});
