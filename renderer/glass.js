// Liquid Glass edge refraction. Glass that floats over content (section header,
// record action bar, settings sheet) gets a displacement map shaped like its own
// rounded rect, fed to an SVG filter inside backdrop-filter: near the rim the
// backdrop is sampled further inward, so what passes under the edge bends.
// lensDisplacement is pure and exported for tests; the DOM part runs only in the page.
(function () {
  // RGBA pixels, R/G = x/y shift (128 = none). Inside a `bezel`-wide band along the
  // edge the shift points inward, strongest right at the rim.
  function lensDisplacement(w, h, radius, bezel) {
    const d = new Uint8ClampedArray(w * h * 4);
    const r = Math.min(radius, w / 2, h / 2);
    const hx = w / 2 - r, hy = h / 2 - r;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const lx = x + 0.5 - w / 2, ly = y + 0.5 - h / 2;
        const px = Math.abs(lx) - hx, py = Math.abs(ly) - hy;
        const ox = Math.max(px, 0), oy = Math.max(py, 0);
        const depth = r - Math.hypot(ox, oy) - Math.min(Math.max(px, py), 0);
        let dx = 0, dy = 0;
        if (depth >= 0 && depth < bezel) {
          let nx, ny;
          if (ox > 0 || oy > 0) { const l = Math.hypot(ox, oy); nx = ox / l; ny = oy / l; }
          else if (px > py) { nx = 1; ny = 0; } else { nx = 0; ny = 1; }
          const t = 1 - depth / bezel;
          dx = -nx * (Math.sign(lx) || 1) * t * t;
          dy = -ny * (Math.sign(ly) || 1) * t * t;
        }
        const i = (y * w + x) * 4;
        d[i] = 128 + Math.round(dx * 127);
        d[i + 1] = 128 + Math.round(dy * 127);
        d[i + 2] = 128;
        d[i + 3] = 255;
      }
    }
    return d;
  }

  if (typeof module === "object" && module.exports) {
    module.exports = { lensDisplacement };
    return;
  }

  const NS = "http://www.w3.org/2000/svg";
  let svg = null;
  let count = 0;

  function mapUrl(w, h, radius, bezel) {
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    const ctx = c.getContext("2d");
    const img = ctx.createImageData(w, h);
    img.data.set(lensDisplacement(w, h, radius, bezel));
    ctx.putImageData(img, 0, 0);
    return c.toDataURL();
  }

  // Puts the refraction in front of the element's own CSS backdrop-filter. style.css
  // stays the source of truth: where it gives none (narrow action bar, «Reduce
  // transparency») there is no refraction either. Returns the update function.
  function attach(el, { bezel, shift }) {
    if (!svg) {
      svg = document.createElementNS(NS, "svg");
      svg.setAttribute("width", "0");
      svg.setAttribute("height", "0");
      svg.setAttribute("aria-hidden", "true");
      svg.style.position = "absolute";
      document.body.appendChild(svg);
    }
    const id = "glass-lens-" + (++count);
    const filter = document.createElementNS(NS, "filter");
    filter.setAttribute("id", id);
    filter.setAttribute("filterUnits", "userSpaceOnUse");
    filter.setAttribute("primitiveUnits", "userSpaceOnUse");
    filter.setAttribute("color-interpolation-filters", "sRGB");
    const image = document.createElementNS(NS, "feImage");
    image.setAttribute("result", "map");
    image.setAttribute("preserveAspectRatio", "none");
    const displace = document.createElementNS(NS, "feDisplacementMap");
    displace.setAttribute("in", "SourceGraphic");
    displace.setAttribute("in2", "map");
    displace.setAttribute("scale", String(shift * 2));
    displace.setAttribute("xChannelSelector", "R");
    displace.setAttribute("yChannelSelector", "G");
    filter.append(image, displace);
    svg.appendChild(filter);

    let size = "";    // size the inline style was last worked out for
    let mapSize = ""; // size the current displacement map was drawn for
    const update = (force) => {
      const w = el.offsetWidth, h = el.offsetHeight;
      if (!w || !h) { size = ""; return; } // hidden: recompute in full once shown
      const key = w + "x" + h;
      if (!force && key === size) return;
      size = key;
      el.style.backdropFilter = "";
      const base = getComputedStyle(el).backdropFilter;
      if (!base || base === "none") return;
      if (key !== mapSize) {
        mapSize = key;
        for (const node of [filter, image]) {
          node.setAttribute("x", "0"); node.setAttribute("y", "0");
          node.setAttribute("width", String(w)); node.setAttribute("height", String(h));
        }
        const radius = parseFloat(getComputedStyle(el).borderTopLeftRadius) || 0;
        image.setAttribute("href", mapUrl(w, h, radius, bezel));
      }
      el.style.backdropFilter = `url(#${id}) ${base}`;
    };
    new ResizeObserver(() => update(false)).observe(el);
    update(false);
    return update;
  }

  const updates = [
    ...[...document.querySelectorAll(".content-header")].map((el) => attach(el, { bezel: 18, shift: 14 })),
    ...[...document.querySelectorAll(".record-action-bar")].map((el) => attach(el, { bezel: 20, shift: 16 })),
    ...[...document.querySelectorAll(".modal")].map((el) => attach(el, { bezel: 26, shift: 20 })),
  ];
  // the CSS backdrop-filter changes with these without the element changing size
  for (const query of ["(prefers-reduced-transparency: reduce)", "(min-width: 1100px)"]) {
    window.matchMedia(query).addEventListener("change", () => updates.forEach((u) => u(true)));
  }
})();
