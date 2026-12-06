// app.js — Carte Leaflet, profil d'altitude et liaison avec les fragments htmx
//
// Les fragments HTML (arborescence, résultats, fiche) viennent du serveur via htmx ; ce script
// s'occupe de ce qui vit dans le navigateur : la carte, le cache des géométries (un fichier
// déjà affiché n'est jamais retéléchargé) et le profil d'altitude.
// Les textes venant des fichiers GPX sont toujours insérés comme texte (textContent), jamais
// comme HTML.
(function () {
  'use strict';

  const cfg = JSON.parse(document.getElementById('map-config').textContent);
  const PALETTE = ['#1f77b4', '#d62728', '#2ca02c', '#ff7f0e', '#9467bd', '#8c564b', '#e377c2',
    '#17becf', '#bcbd22', '#393b79', '#ad494a', '#637939', '#7b4173', '#3182bd', '#e6550d',
    '#31a354', '#756bb1', '#843c39', '#d6616b', '#636363'];
  const GEOMETRY_CHUNK = 200;
  const url = (name, id) => cfg.urls[name].replace('{id}', encodeURIComponent(id));

  const state = {
    ids: [],                 // Fichiers du résultat courant, dans l'ordre de la liste
    records: new Map(),      // id → résumé (nom, dossier, emprise…)
    geom: new Map(),         // id → géométries (cache)
    colors: new Map(),       // id → couleur
    lines: new Map(),        // id → polylignes affichées
    display: loadDisplay(),
    fitNext: true,
    selected: null,
    syncToken: 0,
  };

  // -- Utilitaires ---------------------------------------------------------------------------

  function el(tag, props, children) {
    const node = document.createElement(tag);
    Object.assign(node, props || {});
    (children || []).forEach((c) => node.append(c));
    return node;
  }

  let toastTimer = null;
  function toast(text, kind) {
    const box = document.getElementById('toast');
    box.textContent = text;
    box.className = 'toast ' + (kind || '');
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, 5000);
  }

  function loadDisplay() {
    const defaults = { tracks: true, routes: true, waypoints: true, cluster: true, color: 'folder' };
    try {
      return Object.assign(defaults, JSON.parse(localStorage.getItem('geocoucou.display') || '{}'));
    } catch (e) {
      return defaults;
    }
  }

  // -- Carte ---------------------------------------------------------------------------------

  const map = L.map('map', { zoomControl: true }).setView([45.7772, 3.087], 6);
  const bases = {};
  const savedBase = localStorage.getItem('geocoucou.basemap');
  cfg.basemaps.forEach((b) => {
    bases[b.name] = L.tileLayer(b.url, { attribution: b.attr, maxZoom: b.max_zoom, subdomains: 'abc' });
  });
  (bases[savedBase] || bases[cfg.basemaps[0].name]).addTo(map);
  map.on('baselayerchange', (e) => localStorage.setItem('geocoucou.basemap', e.name));
  L.control.layers(bases, null, { position: 'topright' }).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);

  const linesLayer = L.featureGroup().addTo(map);
  let waypointLayer = null;
  let placeMarker = null;
  let profileMarker = null;

  function assignColors() {
    state.colors.clear();
    const byFolder = state.display.color === 'folder';
    const keys = [...new Set(state.ids.map((id) => (byFolder ? state.records.get(id).folder : id)))];
    if (byFolder) keys.sort();
    const keyColor = new Map(keys.map((k, i) => [k, PALETTE[i % PALETTE.length]]));
    state.ids.forEach((id) => {
      state.colors.set(id, keyColor.get(byFolder ? state.records.get(id).folder : id));
    });
    document.querySelectorAll('[data-swatch]').forEach((s) => {
      s.style.background = state.colors.get(Number(s.dataset.swatch)) || 'transparent';
    });
  }

  function popupFor(rec, title, description) {
    return el('div', { className: 'popup' }, [
      el('strong', { textContent: title }),
      el('div', { className: 'hint', textContent: rec.folder || '(racine)' }),
      ...(description ? [el('p', { textContent: description })] : []),
      el('button', { type: 'button', className: 'link', textContent: 'Fiche →',
        onclick: () => openDetail(rec.id) }),
    ]);
  }

  function lineStyle(id, kind) {
    const strong = id === state.selected;
    return { color: state.colors.get(id), weight: (kind === 'route' ? 2 : 3) + (strong ? 3 : 0),
      opacity: 0.9, dashArray: kind === 'route' ? '6 6' : null };
  }

  function render() {
    assignColors();
    linesLayer.clearLayers();
    state.lines.clear();
    if (waypointLayer) map.removeLayer(waypointLayer);
    waypointLayer = state.display.cluster
      ? L.markerClusterGroup({ maxClusterRadius: 50, disableClusteringAtZoom: 10,
        spiderfyOnMaxZoom: true, showCoverageOnHover: false })
      : L.layerGroup();

    state.ids.forEach((id) => {
      const rec = state.records.get(id);
      const g = state.geom.get(id);
      if (!g) return;
      const lines = [];
      [['tracks', 'track'], ['routes', 'route']].forEach(([key, kind]) => {
        if (!state.display[key]) return;
        g[key].forEach((line) => {
          const pl = L.polyline(line.geometry, lineStyle(id, kind));
          pl.kind = kind;
          pl.bindTooltip(el('span', { textContent: rec.title }), { sticky: true });
          pl.on('click', () => openDetail(id));
          pl.addTo(linesLayer);
          lines.push(pl);
        });
      });
      state.lines.set(id, lines);
      if (state.display.waypoints) {
        g.waypoints.forEach((w) => {
          const icon = L.divIcon({ className: 'wpt-icon', html: el('span', { textContent: w.emoji }),
            iconSize: [22, 22], iconAnchor: [11, 11] });
          L.marker([w.lat, w.lon], { icon })
            .bindPopup(popupFor(rec, (w.emoji + ' ' + (w.name || '')).trim(), w.description), { maxWidth: 400 })
            .addTo(waypointLayer);
        });
      }
    });
    waypointLayer.addTo(map);
    if (state.selected && state.lines.has(state.selected)) {
      state.lines.get(state.selected).forEach((pl) => pl.bringToFront());
    }
  }

  function boundsOf(ids) {
    let b = null;
    ids.forEach((id) => {
      const r = state.records.get(id);
      if (!r || !r.bounds) return;
      const lb = L.latLngBounds([r.bounds[0], r.bounds[1]], [r.bounds[2], r.bounds[3]]);
      b = b ? b.extend(lb) : lb;
    });
    return b;
  }

  function fitTo(ids, maxZoom) {
    const b = boundsOf(ids);
    if (b && b.isValid()) map.fitBounds(b, { padding: [30, 30], maxZoom: maxZoom || 15 });
  }

  function highlight(id, on) {
    (state.lines.get(id) || []).forEach((pl) => {
      pl.setStyle(on ? { weight: 7, opacity: 1 } : lineStyle(id, pl.kind));
      if (on) pl.bringToFront();
    });
  }

  // -- Résultats -----------------------------------------------------------------------------

  async function syncResults() {
    const data = document.getElementById('results-data');
    if (!data) return;
    const records = JSON.parse(data.textContent);
    const token = ++state.syncToken;
    state.records = new Map(records.map((r) => [r.id, r]));
    state.ids = records.map((r) => r.id);
    const fit = state.fitNext;
    state.fitNext = true;
    render();  // Affiche tout de suite ce qui est déjà en cache
    if (fit) fitTo(state.ids);

    const missing = state.ids.filter((id) => !state.geom.has(id));
    for (let i = 0; i < missing.length; i += GEOMETRY_CHUNK) {
      const chunk = missing.slice(i, i + GEOMETRY_CHUNK);
      try {
        const resp = await fetch(cfg.urls.geometry + '?ids=' + chunk.join(','), { credentials: 'same-origin' });
        if (!resp.ok) throw new Error(resp.status);
        const geoms = await resp.json();
        Object.entries(geoms).forEach(([id, g]) => state.geom.set(Number(id), g));
      } catch (e) {
        toast('Impossible de charger les traces (' + e.message + ')', 'error');
        break;
      }
      if (token !== state.syncToken) return;  // Une recherche plus récente a pris le relais
      render();
    }
  }

  const results = document.getElementById('results');
  results.addEventListener('mouseover', (e) => {
    const li = e.target.closest('.result');
    if (li) highlight(Number(li.dataset.id), true);
  });
  results.addEventListener('mouseout', (e) => {
    const li = e.target.closest('.result');
    if (li && !li.contains(e.relatedTarget)) highlight(Number(li.dataset.id), false);
  });

  // -- Fiche d'un fichier --------------------------------------------------------------------

  const detail = document.getElementById('detail');

  function openDetail(id) {
    htmx.ajax('GET', url('file', id), { target: '#detail-body', swap: 'innerHTML' });
  }

  function select(id) {
    const previous = state.selected;
    state.selected = id;
    if (previous) highlight(previous, false);
    if (id) highlight(id, false);  // Style « sélectionné » (plus épais)
    document.querySelectorAll('.result.selected').forEach((li) => li.classList.remove('selected'));
    if (id) {
      const li = document.querySelector('.result[data-id="' + id + '"]');
      if (li) li.classList.add('selected');
    }
  }

  document.getElementById('detail-close').addEventListener('click', () => {
    detail.hidden = true;
    select(null);
    map.invalidateSize();
  });

  detail.addEventListener('click', (e) => {
    const zoom = e.target.closest('[data-zoom-id]');
    if (zoom) {
      const id = Number(zoom.dataset.zoomId);
      if (state.records.has(id)) fitTo([id]);
      else toast("Cette trace n'est pas dans les résultats affichés.");
    }
    const prof = e.target.closest('[data-profile-id]');
    if (prof) showProfile(Number(prof.dataset.profileId));
  });

  // -- Profil d'altitude ---------------------------------------------------------------------

  const profilePanel = document.getElementById('profile');
  const profileChart = document.getElementById('profile-chart');
  let profileData = null;

  async function showProfile(id) {
    let data;
    try {
      const resp = await fetch(url('profile', id), { credentials: 'same-origin' });
      data = await resp.json();
      if (!resp.ok) throw new Error(data.error || resp.status);
    } catch (e) {
      toast('Profil indisponible : ' + e.message, 'error');
      return;
    }
    profileData = data;
    document.getElementById('profile-title').textContent = data.name;
    document.getElementById('profile-stats').textContent = data.elevations.length
      ? `${data.total_km.toFixed(1).replace('.', ',')} km · D+ ${data.gain} m · ${Math.round(data.min)} → ${Math.round(data.max)} m`
      : "Pas d'altitude dans cette trace";
    profilePanel.hidden = false;
    map.invalidateSize();
    drawProfile();
  }

  function drawProfile() {
    const d = profileData;
    profileChart.textContent = '';
    if (!d || !d.elevations.length) return;
    const NS = 'http://www.w3.org/2000/svg';
    const W = profileChart.clientWidth || 600, H = 150, L_ = 48, R = 12, T = 10, B = 22;
    const maxX = d.distances[d.distances.length - 1] || 1;
    let minY = Math.min(...d.elevations), maxY = Math.max(...d.elevations);
    const pad = Math.max(10, (maxY - minY) * 0.08);
    minY = Math.floor((minY - pad) / 10) * 10;
    maxY = Math.ceil((maxY + pad) / 10) * 10;
    const x = (v) => L_ + (v / maxX) * (W - L_ - R);
    const y = (v) => T + (1 - (v - minY) / (maxY - minY)) * (H - T - B);
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.setAttribute('width', W);
    svg.setAttribute('height', H);
    const add = (tag, attrs, text) => {
      const n = document.createElementNS(NS, tag);
      Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
      if (text !== undefined) n.textContent = text;
      svg.appendChild(n);
      return n;
    };
    // Graduations
    for (let i = 0; i <= 4; i++) {
      const v = minY + ((maxY - minY) * i) / 4;
      add('line', { x1: L_, x2: W - R, y1: y(v), y2: y(v), class: 'grid' });
      add('text', { x: L_ - 6, y: y(v) + 4, class: 'axis', 'text-anchor': 'end' }, Math.round(v) + ' m');
    }
    for (let i = 0; i <= 5; i++) {
      const v = (maxX * i) / 5;
      add('text', { x: x(v), y: H - 6, class: 'axis', 'text-anchor': 'middle' }, v.toFixed(v < 10 ? 1 : 0) + ' km');
    }
    let path = `M${x(0)},${y(minY)}`;
    d.distances.forEach((dist, i) => { path += ` L${x(dist).toFixed(1)},${y(d.elevations[i]).toFixed(1)}`; });
    path += ` L${x(maxX)},${y(minY)} Z`;
    add('path', { d: path, class: 'area' });
    const cursor = add('line', { y1: T, y2: H - B, class: 'cursor', visibility: 'hidden' });
    const label = add('text', { y: T + 12, class: 'cursor-label', visibility: 'hidden' });
    const overlay = add('rect', { x: L_, y: T, width: W - L_ - R, height: H - T - B, fill: 'transparent' });

    overlay.addEventListener('mousemove', (e) => {
      const rect = svg.getBoundingClientRect();
      const dist = ((e.clientX - rect.left) * (W / rect.width) - L_) / (W - L_ - R) * maxX;
      let lo = 0, hi = d.distances.length - 1;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (d.distances[mid] < dist) lo = mid + 1; else hi = mid; }
      const i = lo;
      const px = x(d.distances[i]);
      cursor.setAttribute('x1', px); cursor.setAttribute('x2', px);
      cursor.setAttribute('visibility', 'visible');
      label.textContent = `${d.distances[i].toFixed(1).replace('.', ',')} km · ${Math.round(d.elevations[i])} m`;
      label.setAttribute('x', Math.min(px + 6, W - 120));
      label.setAttribute('visibility', 'visible');
      const ll = d.coords[i];
      if (!profileMarker) {
        profileMarker = L.circleMarker(ll, { radius: 7, color: '#fff', weight: 2, fillColor: '#e4572e', fillOpacity: 1 }).addTo(map);
      } else profileMarker.setLatLng(ll);
    });
    overlay.addEventListener('mouseleave', () => {
      cursor.setAttribute('visibility', 'hidden');
      label.setAttribute('visibility', 'hidden');
      if (profileMarker) { map.removeLayer(profileMarker); profileMarker = null; }
    });
    profileChart.appendChild(svg);
  }

  document.getElementById('profile-close').addEventListener('click', () => {
    profilePanel.hidden = true;
    profileData = null;
    map.invalidateSize();
  });
  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(drawProfile, 150);
  });

  // -- Recherche de lieu ---------------------------------------------------------------------

  document.getElementById('geocode').addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = e.target.q.value.trim();
    if (!q) return;
    try {
      const resp = await fetch(cfg.urls.geocode + '?q=' + encodeURIComponent(q), { credentials: 'same-origin' });
      const data = await resp.json();
      if (!data.found) { toast('Lieu introuvable : ' + q); return; }
      map.setView([data.lat, data.lon], 12);
      if (placeMarker) map.removeLayer(placeMarker);
      placeMarker = L.marker([data.lat, data.lon]).bindTooltip(el('span', { textContent: q })).addTo(map);
    } catch (err) {
      toast('Recherche impossible', 'error');
    }
  });

  // -- Options d'affichage (sans requête au serveur) -------------------------------------------

  document.querySelectorAll('[data-display]').forEach((input) => {
    const key = input.dataset.display;
    if (input.type === 'checkbox') input.checked = !!state.display[key];
    else input.value = state.display[key];
    input.addEventListener('change', () => {
      state.display[key] = input.type === 'checkbox' ? input.checked : input.value;
      localStorage.setItem('geocoucou.display', JSON.stringify(state.display));
      render();
    });
  });

  // -- Arborescence, étiquettes et filtres -----------------------------------------------------

  const filters = document.getElementById('filters');
  const tree = document.getElementById('tree');
  const tags = document.getElementById('tags');

  function reloadPanel(container, name) {
    const params = new URLSearchParams();
    container.querySelectorAll('input[name="' + name + '"]:checked').forEach((i) => params.append(name, i.value));
    return htmx.ajax('GET', container.dataset.url + '?' + params, { target: container, swap: 'innerHTML' });
  }

  function refreshFolderSelects(preferred) {
    const folders = [...tree.querySelectorAll('[data-writable]')].map((i) => i.dataset.writable);
    if (!folders.length) return;
    document.querySelectorAll('select.js-folders').forEach((select) => {
      const current = preferred !== undefined && folders.includes(preferred) ? preferred : select.value;
      select.textContent = '';
      folders.forEach((f) => select.append(el('option', { value: f, textContent: f || '(racine)' })));
      if (folders.includes(current)) select.value = current;
    });
  }

  // Cocher un dossier coche (ou décoche) aussi tous ses sous-dossiers
  tree.addEventListener('change', (e) => {
    const box = e.target;
    if (box.name !== 'folder' && !box.dataset.container) return;
    const node = box.closest('details.node');
    if (node && node.querySelector('summary input') === box) {
      node.querySelectorAll('input[type="checkbox"]').forEach((i) => { i.checked = box.checked; });
    }
  });

  document.getElementById('folders-clear').addEventListener('click', (e) => {
    e.preventDefault();
    tree.querySelectorAll('input[type="checkbox"]').forEach((i) => { i.checked = false; });
    htmx.trigger(filters, 'change');
  });

  filters.addEventListener('reset', () => setTimeout(() => htmx.trigger(filters, 'change'), 0));

  document.body.addEventListener('htmx:configRequest', (e) => {
    if (e.detail.elt === filters) {
      const ev = e.detail.triggeringEvent;
      state.fitNext = !(ev && ev.type === 'library-changed');
    }
  });

  document.body.addEventListener('htmx:afterSwap', (e) => {
    const target = e.detail.target;
    if (target.id === 'results') {
      syncResults();
    } else if (target.id === 'detail-body') {
      detail.hidden = false;
      map.invalidateSize();
      const art = target.querySelector('[data-file-id]');
      select(art ? Number(art.dataset.fileId) : null);
    }
  });

  document.body.addEventListener('library-changed', (e) => {
    const info = e.detail || {};
    reloadPanel(tree, 'folder').then(() => refreshFolderSelects(info.folder));
    reloadPanel(tags, 'tag');
    const status = document.getElementById('status');
    if (status && !info.refresh) {
      htmx.ajax('GET', cfg.urls.status, { target: '#status', swap: 'outerHTML' });
    }
    if (info.file_id && !detail.hidden) {
      openDetail(info.file_id);
      toast('Étiquettes enregistrées.', 'ok');
    }
  });

  document.body.addEventListener('htmx:responseError', (e) => {
    const xhr = e.detail.xhr;
    const messages = { 400: 'Requête refusée (rechargez la page)', 403: 'Connexion nécessaire',
      404: 'Introuvable (fichier déplacé ou supprimé ?)', 413: 'Envoi trop volumineux' };
    toast(messages[xhr.status] || 'Erreur du serveur (' + xhr.status + ')', 'error');
  });
  document.body.addEventListener('htmx:sendError', () => toast('Serveur injoignable', 'error'));

  // Première ouverture : dossier ou trace d'un lien secret
  const initial = cfg.initial || {};
  if (initial.folders && initial.folders.length) {
    const params = new URLSearchParams();
    initial.folders.forEach((f) => params.append('folder', f));
    htmx.ajax('GET', tree.dataset.url + '?' + params, { target: tree, swap: 'innerHTML' })
      .then(() => htmx.trigger(filters, 'change'));
  } else {
    reloadPanel(tree, 'folder');
  }
  if (initial.file_id) {
    const once = (e) => {
      if (e.detail.target.id !== 'results') return;
      document.body.removeEventListener('htmx:afterSwap', once);
      setTimeout(() => { openDetail(initial.file_id); fitTo([initial.file_id]); }, 0);
    };
    document.body.addEventListener('htmx:afterSwap', once);
  }
})();
