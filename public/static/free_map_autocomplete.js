(function () {
    if (window.__freeMapAutocompleteLoaded) return;
    window.__freeMapAutocompleteLoaded = true;

    const STYLE_ID = 'free-map-ac-styles';
    if (!document.getElementById(STYLE_ID)) {
        const st = document.createElement('style');
        st.id = STYLE_ID;
        st.textContent = `
            .fm-ac-wrap { position: relative; flex: 1; }
            .fm-ac-dropdown {
                position: absolute; left: 0; right: 0; top: 100%; z-index: 9999;
                background: #ffffff; border: 1px solid #cbd5e1; border-top: none;
                border-radius: 0 0 8px 8px; box-shadow: 0 8px 20px rgba(15,23,42,0.14);
                max-height: 220px; overflow-y: auto; display: none; text-align: left;
            }
            .fm-ac-item {
                padding: 7px 10px; cursor: pointer; border-bottom: 1px solid #f1f5f9;
                font-size: 12px; color: #0f172a; display: flex; justify-content: space-between; align-items: center; gap: 8px;
            }
            .fm-ac-item:hover { background: #eff6ff; }
            .fm-ac-item:last-child { border-bottom: none; }
            .fm-ac-name { font-weight: 700; color: #1e3a8a; }
            .fm-ac-sub { font-size: 10.5px; color: #64748b; display: block; }
            .fm-ac-badge {
                font-size: 9.5px; font-weight: 800; padding: 2px 6px; border-radius: 999px; white-space: nowrap; flex-shrink: 0;
            }
            .fm-ac-badge.local { background: #dcfce7; color: #166534; }
            .fm-ac-badge.photon { background: #dbeafe; color: #1e40af; }
            .fm-ac-badge.osm { background: #f1f5f9; color: #475569; }
            .fm-pin-bar {
                display: flex; flex-wrap: wrap; gap: 5px; align-items: center;
                background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px;
                padding: 5px 8px; margin: 6px 0; font-size: 11px;
            }
            .fm-pin-bar input {
                border: 1px solid #cbd5e1; border-radius: 4px; padding: 3px 6px;
                font-size: 11px; background: #fff; color: #0f172a;
            }
            .fm-pin-btn {
                border: none; border-radius: 4px; padding: 4px 8px; font-size: 11px;
                font-weight: 700; cursor: pointer; color: #fff; background: #0f766e;
            }
            .fm-pin-btn.save { background: #1d4ed8; }
        `;
        document.head.appendChild(st);
    }

    async function _searchLocalVillages(q) {
        try {
            const res = await fetch(`/api/locations/search?q=${encodeURIComponent(q)}`);
            if (!res.ok) return [];
            const d = await res.json();
            return Array.isArray(d.results) ? d.results.map(r => ({
                name: r.name,
                label: r.label || r.name,
                sub: [r.district, r.state].filter(Boolean).join(', '),
                lat: parseFloat(r.lat),
                lng: parseFloat(r.lng),
                source: 'local'
            })) : [];
        } catch (e) {
            return [];
        }
    }

    async function _searchPhoton(q) {
        try {
            const url = `https://photon.komoot.io/api/?q=${encodeURIComponent(q)}&lat=10.0104&lon=77.4768&limit=6&lang=en`;
            const res = await fetch(url);
            if (!res.ok) return [];
            const d = await res.json();
            const feats = Array.isArray(d.features) ? d.features : [];
            const out = [];
            for (const f of feats) {
                const coords = (f.geometry && f.geometry.coordinates) || [];
                const props = f.properties || {};
                if (coords.length < 2) continue;
                const cc = String(props.countrycode || '').toUpperCase();
                if (cc && cc !== 'IN') continue;
                const name = props.name || props.locality || props.city || props.county || q;
                const subParts = [props.district || props.county, props.state, props.country].filter(Boolean);
                out.push({
                    name: name,
                    label: [name, ...subParts].filter(Boolean).join(', '),
                    sub: subParts.join(', '),
                    lat: parseFloat(coords[1]),
                    lng: parseFloat(coords[0]),
                    source: 'photon'
                });
            }
            return out;
        } catch (e) {
            return [];
        }
    }

    async function _searchNominatim(q) {
        try {
            const url = `https://nominatim.openstreetmap.org/search?format=json&countrycodes=in&viewbox=76.2,13.5,80.4,8.0&bounded=0&addressdetails=1&limit=6&q=${encodeURIComponent(q + ' Tamil Nadu')}`;
            const res = await fetch(url);
            if (!res.ok) return [];
            const list = await res.json();
            if (!Array.isArray(list)) return [];
            return list.map(it => {
                const a = it.address || {};
                const nm = a.village || a.town || a.suburb || a.neighbourhood || a.city || String(it.display_name || '').split(',')[0];
                const sub = [a.county || a.state_district, a.state].filter(Boolean).join(', ');
                return {
                    name: nm,
                    label: it.display_name || nm,
                    sub: sub || 'Tamil Nadu, India',
                    lat: parseFloat(it.lat),
                    lng: parseFloat(it.lon),
                    source: 'osm'
                };
            });
        } catch (e) {
            return [];
        }
    }

    async function queryFreePlaces(q) {
        const cleanQ = String(q || '').trim();
        if (cleanQ.length < 2) return [];
        const [localRes, photonRes] = await Promise.all([
            _searchLocalVillages(cleanQ),
            _searchPhoton(cleanQ),
        ]);
        let combined = [...localRes, ...photonRes];
        if (combined.length < 2) {
            const nomRes = await _searchNominatim(cleanQ);
            combined = combined.concat(nomRes);
        }
        const seen = new Set();
        const deduped = [];
        for (const item of combined) {
            if (!Number.isFinite(item.lat) || !Number.isFinite(item.lng)) continue;
            const k = `${item.lat.toFixed(4)},${item.lng.toFixed(4)}`;
            if (seen.has(k)) continue;
            seen.add(k);
            deduped.push(item);
        }
        return deduped.slice(0, 10);
    }

    window.queryFreePlaces = queryFreePlaces;

    window.attachFreeMapAutocomplete = function (opts) {
        const inputEl = document.getElementById(opts.inputId);
        if (!inputEl || inputEl.dataset.fmAcAttached === '1') return;
        inputEl.dataset.fmAcAttached = '1';

        const wrap = document.createElement('div');
        wrap.className = 'fm-ac-wrap';
        inputEl.parentNode.insertBefore(wrap, inputEl);
        wrap.appendChild(inputEl);

        const dd = document.createElement('div');
        dd.className = 'fm-ac-dropdown';
        wrap.appendChild(dd);

        // Optional Pin on Map / Manual Lat-Lng bar below map canvas
        let latInput = null, lngInput = null, nameInput = null, msgSpan = null;
        const mapEl = opts.mapCanvasId ? document.getElementById(opts.mapCanvasId) : null;
        if (mapEl && mapEl.parentNode) {
            const pinBar = document.createElement('div');
            pinBar.className = 'fm-pin-bar';
            pinBar.innerHTML = `
                <span style="font-weight:700; color:#334155;">📌 Pin:</span>
                <input type="number" step="0.000001" placeholder="Lat" style="width:86px;" class="fm-lat-in">
                <input type="number" step="0.000001" placeholder="Lng" style="width:86px;" class="fm-lng-in">
                <button type="button" class="fm-pin-btn" title="Move marker to Lat/Lng">Pin on Map</button>
                <input type="text" placeholder="Save Village Name (e.g. Kodangipatti)" style="flex:1; min-width:130px;" class="fm-vname-in">
                <button type="button" class="fm-pin-btn save" title="Save to local villages">💾 Save</button>
                <span class="fm-pin-msg" style="font-size:10.5px; font-weight:700; color:#15803d;"></span>
            `;
            mapEl.parentNode.insertBefore(pinBar, mapEl.nextSibling);
            latInput = pinBar.querySelector('.fm-lat-in');
            lngInput = pinBar.querySelector('.fm-lng-in');
            nameInput = pinBar.querySelector('.fm-vname-in');
            msgSpan = pinBar.querySelector('.fm-pin-msg');

            pinBar.querySelector('.fm-pin-btn:not(.save)').addEventListener('click', () => {
                const lt = parseFloat(latInput.value);
                const ln = parseFloat(lngInput.value);
                if (!Number.isFinite(lt) || !Number.isFinite(ln)) return;
                const m = opts.getMap && opts.getMap();
                const mk = opts.getMarker && opts.getMarker();
                if (m && mk) {
                    m.setView([lt, ln], 15);
                    mk.setLatLng([lt, ln]);
                }
                if (typeof opts.onSelect === 'function') {
                    opts.onSelect({ name: nameInput.value.trim() || `${lt.toFixed(5)},${ln.toFixed(5)}`, label: nameInput.value.trim(), lat: lt, lng: ln, source: 'pin' });
                }
            });

            pinBar.querySelector('.fm-pin-btn.save').addEventListener('click', async () => {
                const mk = opts.getMarker && opts.getMarker();
                const pos = mk ? mk.getLatLng() : null;
                const lt = parseFloat(latInput.value) || (pos ? pos.lat : NaN);
                const ln = parseFloat(lngInput.value) || (pos ? pos.lng : NaN);
                const vname = (nameInput.value || inputEl.value || '').trim();
                if (!vname || !Number.isFinite(lt) || !Number.isFinite(ln)) {
                    if (msgSpan) { msgSpan.style.color = '#b91c1c'; msgSpan.textContent = 'Enter village name & pin!'; }
                    return;
                }
                try {
                    const res = await fetch('/api/locations/save', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name: vname, lat: lt, lng: ln, district: 'Theni' })
                    });
                    const d = await res.json();
                    if (res.ok && d.status === 'success') {
                        if (msgSpan) { msgSpan.style.color = '#15803d'; msgSpan.textContent = '✅ Saved!'; }
                        setTimeout(() => { if (msgSpan) msgSpan.textContent = ''; }, 3000);
                    } else if (msgSpan) {
                        msgSpan.style.color = '#b91c1c';
                        msgSpan.textContent = d.message || 'Save failed';
                    }
                } catch (e) {
                    if (msgSpan) { msgSpan.style.color = '#b91c1c'; msgSpan.textContent = 'Network error'; }
                }
            });

            // Sync marker drag/click to Lat/Lng inputs periodically when map exists
            const syncLatLngFromMarker = () => {
                const mk = opts.getMarker && opts.getMarker();
                if (!mk) return;
                const p = mk.getLatLng();
                if (document.activeElement !== latInput && document.activeElement !== lngInput) {
                    latInput.value = p.lat.toFixed(6);
                    lngInput.value = p.lng.toFixed(6);
                }
            };
            mapEl.addEventListener('click', () => setTimeout(syncLatLngFromMarker, 60));
            mapEl.addEventListener('mouseup', () => setTimeout(syncLatLngFromMarker, 60));
        }

        function applySelection(item) {
            dd.style.display = 'none';
            inputEl.value = item.name || item.label || '';
            if (latInput) latInput.value = item.lat.toFixed(6);
            if (lngInput) lngInput.value = item.lng.toFixed(6);
            if (nameInput && !nameInput.value) nameInput.value = item.name || '';
            const m = opts.getMap && opts.getMap();
            const mk = opts.getMarker && opts.getMarker();
            if (m && mk) {
                m.setView([item.lat, item.lng], 15);
                mk.setLatLng([item.lat, item.lng]);
            }
            if (opts.addressInputId) {
                const addrEl = document.getElementById(opts.addressInputId);
                if (addrEl) addrEl.value = item.label || item.name || '';
            }
            if (typeof opts.onSelect === 'function') {
                opts.onSelect(item);
            }
        }

        let timer = null;
        let lastReqId = 0;
        inputEl.addEventListener('input', () => {
            clearTimeout(timer);
            const q = inputEl.value.trim();
            if (q.length < 2) {
                dd.style.display = 'none';
                dd.innerHTML = '';
                return;
            }
            timer = setTimeout(async () => {
                const reqId = ++lastReqId;
                const items = await queryFreePlaces(q);
                if (reqId !== lastReqId) return;
                if (!items.length) {
                    dd.innerHTML = '<div class="fm-ac-item" style="color:#64748b; cursor:default;">No matches found — drag pin on map or use Pin Lat/Lng below</div>';
                    dd.style.display = 'block';
                    return;
                }
                dd.innerHTML = '';
                items.forEach(item => {
                    const row = document.createElement('div');
                    row.className = 'fm-ac-item';
                    const badgeCls = item.source === 'local' ? 'local' : (item.source === 'photon' ? 'photon' : 'osm');
                    const badgeTxt = item.source === 'local' ? 'Local Village' : (item.source === 'photon' ? 'Photon' : 'OSM');
                    row.innerHTML = `
                        <div style="min-width:0; flex:1;">
                            <span class="fm-ac-name">${String(item.name || '').replace(/</g, '&lt;')}</span>
                            <span class="fm-ac-sub">${String(item.sub || item.label || '').replace(/</g, '&lt;')}</span>
                        </div>
                        <span class="fm-ac-badge ${badgeCls}">${badgeTxt}</span>
                    `;
                    row.addEventListener('mousedown', (e) => {
                        e.preventDefault();
                        applySelection(item);
                    });
                    dd.appendChild(row);
                });
                dd.style.display = 'block';
            }, 300);
        });

        inputEl.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') dd.style.display = 'none';
        });
        document.addEventListener('click', (e) => {
            if (!wrap.contains(e.target)) dd.style.display = 'none';
        });
    };
})();
