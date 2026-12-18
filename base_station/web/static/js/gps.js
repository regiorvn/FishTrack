const BUOY_COLORS = [
    '#6366f1',
    '#10b981',
    '#f59e0b',
    '#ef4444',
    '#3b82f6',
    '#8b5cf6',
    '#ec4899',
    '#14b8a6',
];

const map = L.map('map').setView([0, 0], 2);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '© OpenStreetMap contributors',
    maxZoom: 19
}).addTo(map);

let buoyLayers = {};

let selectedBuoy = null;

let latestBuoyData = {};

function getFixQualityText(quality) {
    const q = { 0: 'No Fix', 1: '2D Fix', 2: '3D Fix', 3: 'DGPS', 4: 'RTK Fixed', 5: 'RTK Float' };
    return q[quality] || 'Unknown';
}

function updateFixQualityBadge(quality) {
    const badge = document.getElementById('fix-quality');
    if (!badge) return;
    const text = getFixQualityText(quality);
    let color = 'var(--success)';
    if (quality === 0) color = 'var(--danger)';
    else if (quality === 1) color = 'var(--warning)';
    badge.innerHTML = `<span class="pulse status-dot" style="background:${color}; margin-right:6px;"></span><span>${text}</span>`;
    badge.style.color = color;
}

function focusPoint(lat, lon, buoyName, idx) {
    map.setView([lat, lon], 15, { animate: true, duration: 1 });
    const layer = buoyLayers[buoyName];
    if (layer && layer.markers[idx]) layer.markers[idx].openPopup();
}

function buildBuoySelector(buoyNames) {
    const container = document.getElementById('buoy-selector');
    if (!container) return;

    const buttons = [
        `<button class="buoy-btn ${selectedBuoy === null ? 'active' : ''}"
                 onclick="selectBuoy(null)"
                 style="border-color:#94a3b8; color:#94a3b8;">
            All Buoys
        </button>`
    ];

    buoyNames.forEach((name, idx) => {
        const color = BUOY_COLORS[idx % BUOY_COLORS.length];
        buttons.push(
            `<button class="buoy-btn ${selectedBuoy === name ? 'active' : ''}"
                     onclick="selectBuoy('${name}')"
                     style="border-color:${color}; color:${color};">
                <span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:${color};margin-right:5px;vertical-align:middle;"></span>
                ${name}
            </button>`
        );
    });

    container.innerHTML = buttons.join('');
}

function selectBuoy(name) {
    selectedBuoy = name;

    Object.entries(buoyLayers).forEach(([codename, layer]) => {
        const visible = name === null || name === codename;
        if (layer.polyline) {
            if (visible) map.addLayer(layer.polyline);
            else map.removeLayer(layer.polyline);
        }
        layer.markers.forEach(m => {
            if (visible) map.addLayer(m);
            else map.removeLayer(m);
        });
    });

    const allLatLngs = [];
    Object.entries(buoyLayers).forEach(([codename, layer]) => {
        if (name === null || name === codename) {
            layer.points.forEach(p => allLatLngs.push([p.lat, p.lon]));
        }
    });
    if (allLatLngs.length > 0) {
        map.fitBounds(allLatLngs, { padding: [40, 40] });
    }

    updateStatsPanel(name);

    buildBuoySelector(Object.keys(latestBuoyData));
    buildTimeline(name);
}

function updateStatsPanel(buoyName) {
    let totalPoints = 0;
    let satellites = '—';
    let altitude = '—';
    let speed = '—';
    let fixQuality = 0;

    if (buoyName && latestBuoyData[buoyName]) {
        const pts = buoyLayers[buoyName]?.points || [];
        totalPoints = pts.length;
        if (pts.length > 0) {
            const last = pts[pts.length - 1];
            satellites = last.satellites ?? '—';
            altitude = `${last.altitude ?? 0}m`;
            speed = `${parseFloat(last.speed || 0).toFixed(2)} km/h`;
            fixQuality = last.fix_quality || 0;
        }
    } else {

        let totalSats = 0, satCount = 0;
        Object.values(buoyLayers).forEach(layer => {
            totalPoints += layer.points.length;
            if (layer.points.length > 0) {
                const last = layer.points[layer.points.length - 1];
                if (last.satellites != null) { totalSats += last.satellites; satCount++; }
            }
        });
        if (satCount > 0) satellites = Math.round(totalSats / satCount);
    }

    const elPoints = document.getElementById('stat-points');
    const elSats   = document.getElementById('stat-satellites');
    const elAlt    = document.getElementById('stat-altitude');
    const elSpeed  = document.getElementById('stat-speed');
    const elCount  = document.getElementById('point-count');

    if (elPoints) elPoints.textContent = totalPoints;
    if (elSats)   elSats.textContent   = satellites;
    if (elAlt)    elAlt.textContent    = altitude;
    if (elSpeed)  elSpeed.textContent  = speed;
    if (elCount)  elCount.textContent  = totalPoints;

    if (buoyName) updateFixQualityBadge(fixQuality);
}

function normalisePoint(p) {
    const numSats = p.num_satellites != null
        ? parseInt(p.num_satellites)
        : (p.satellites || 0);
    return {
        lat:         p.latitude,
        lon:         p.longitude,
        timestamp:   p.recorded_at_utc || p.timestamp || new Date().toISOString(),
        speed:       p.speed_kmh || 0,
        satellites:  numSats,
        altitude:    p.altitude_m || 0,
        fix_quality: p.fix_quality || 0,
    };
}

function renderBuoyLayer(codename, records, colorIdx) {
    const color = BUOY_COLORS[colorIdx % BUOY_COLORS.length];

    const old = buoyLayers[codename];
    if (old) {
        if (old.polyline) map.removeLayer(old.polyline);
        old.markers.forEach(m => map.removeLayer(m));
    }

    const rawPoints = records
        .filter(r => r.latitude != null && r.longitude != null);
    const points = rawPoints.map(normalisePoint);

    if (points.length === 0) {
        buoyLayers[codename] = { color, polyline: null, markers: [], points: [] };
        return;
    }

    const latLngs = points.map(p => [p.lat, p.lon]);

    const polyline = L.polyline(latLngs, {
        color, weight: 4, opacity: 0.85, smoothFactor: 1, dashArray: '10, 5'
    }).addTo(map);

    const markers = points.map((point, idx) => {
        const isFirst = idx === 0;
        const isLast  = idx === points.length - 1;
        let dotColor  = color;
        if (isFirst) dotColor = '#10b981';
        if (isLast)  dotColor = '#ef4444';

        const icon = L.divIcon({
            html: `<div style="width:14px;height:14px;border-radius:50%;border:2px solid white;box-shadow:0 2px 4px rgba(0,0,0,0.35);background:${dotColor};"></div>`,
            className: 'custom-marker-dot',
            iconSize: [14, 14],
            iconAnchor: [7, 7]
        });

        const marker = L.marker([point.lat, point.lon], { icon }).addTo(map);
        marker.bindPopup(`
            <div style="min-width:230px;font-family:'Inter',sans-serif;">
                <div style="font-weight:700;font-size:1rem;margin-bottom:0.5rem;color:${color};">
                    ${codename}
                    <span style="font-size:0.75rem;color:#64748b;font-weight:400;margin-left:6px;">
                        Point ${idx + 1}
                        ${isFirst ? '<span style="color:#10b981;">(Start)</span>' : isLast ? '<span style="color:#ef4444;">(Latest)</span>' : ''}
                    </span>
                </div>
                <div style="font-size:0.82rem;color:#64748b;margin-bottom:0.75rem;">${new Date(point.timestamp).toLocaleString()}</div>
                <div style="display:grid;gap:0.5rem;font-size:0.85rem;">
                    <div style="background:#f1f5f9;padding:0.4rem 0.6rem;border-radius:6px;">
                        <strong>Coordinates:</strong><br>
                        <span style="font-family:monospace;">${point.lat.toFixed(6)}, ${point.lon.toFixed(6)}</span>
                    </div>
                    <div style="background:#f1f5f9;padding:0.4rem 0.6rem;border-radius:6px;">
                        <strong>Altitude:</strong> <span style="font-family:monospace;">${point.altitude ?? 'N/A'}m</span>
                    </div>
                    <div style="background:#f1f5f9;padding:0.4rem 0.6rem;border-radius:6px;">
                        <strong>Speed:</strong> <span style="font-family:monospace;">${parseFloat(point.speed || 0).toFixed(2)} km/h</span>
                    </div>
                    <div style="background:#f1f5f9;padding:0.4rem 0.6rem;border-radius:6px;">
                        <strong>Satellites:</strong> <span style="font-family:monospace;">${point.satellites ?? 'N/A'}</span>
                    </div>
                    <div style="background:#f1f5f9;padding:0.4rem 0.6rem;border-radius:6px;">
                        <strong>Fix Quality:</strong> <span style="font-family:monospace;">${getFixQualityText(point.fix_quality)}</span>
                    </div>
                </div>
            </div>
        `);
        return marker;
    });

    buoyLayers[codename] = { color, polyline, markers, points };
}

function buildTimeline(filterBuoy) {
    const container = document.getElementById('timeline-container');
    if (!container) return;

    const names = filterBuoy ? [filterBuoy] : Object.keys(buoyLayers);

    if (names.length === 0 || names.every(n => (buoyLayers[n]?.points || []).length === 0)) {
        container.innerHTML = `
            <div class="no-data" style="padding:2.5rem 1rem;text-align:center;">
                <svg xmlns="http://www.w3.org/2000/svg" width="36" height="36" viewBox="0 0 24 24" fill="none"
                     stroke="var(--text-muted)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"
                     style="margin-bottom:.75rem;"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>
                <p style="color:var(--text-muted);font-size:.9rem;">No GPS tracking data available</p>
            </div>`;
        return;
    }

    let html = '';
    names.forEach(codename => {
        const layer = buoyLayers[codename];
        if (!layer || layer.points.length === 0) return;
        const color = layer.color;
        const points = layer.points;

        const rows = points.map((point, idx) => {
            const isFirst = idx === 0;
            const isLast  = idx === points.length - 1;
            let badge = '';
            if (isFirst) badge = `<span class="dt-badge dt-badge--start">Start</span>`;
            else if (isLast) badge = `<span class="dt-badge dt-badge--latest"><span class="dt-pulse"></span>Latest</span>`;

            const dotColor = isFirst ? 'var(--success)' : isLast ? 'var(--danger)' : color;
            const rowCls   = isLast ? 'dt-row dt-row--latest' : 'dt-row';
            const fixLabel = getFixQualityText(point.fix_quality || 0);

            return `
            <tr class="${rowCls}" onclick="focusPoint(${point.lat}, ${point.lon}, '${codename}', ${idx})">
                <td class="dt-cell dt-cell--num">
                    <span class="dt-dot" style="background:${dotColor};"></span>
                    <span class="dt-num">${idx + 1}</span>
                    ${badge}
                </td>
                <td class="dt-cell dt-cell--time">${new Date(point.timestamp).toLocaleString()}</td>
                <td class="dt-cell dt-cell--coord">${point.lat.toFixed(6)}, ${point.lon.toFixed(6)}</td>
                <td class="dt-cell dt-cell--val">${point.altitude || 0} m</td>
                <td class="dt-cell dt-cell--val">${point.satellites || 0}</td>
                <td class="dt-cell dt-cell--val">${parseFloat(point.speed || 0).toFixed(2)} km/h</td>
                <td class="dt-cell dt-cell--fix">${fixLabel}</td>
            </tr>`;
        }).join('');

        html += `
        <div class="buoy-track-section" style="margin-bottom:1.5rem;">
            <div style="display:flex;align-items:center;gap:0.6rem;margin-bottom:0.5rem;padding:0.4rem 0.75rem;
                        background:var(--bg-surface);border-radius:var(--radius-md);border-left:4px solid ${color};">
                <span style="width:12px;height:12px;border-radius:50%;background:${color};flex-shrink:0;"></span>
                <strong style="font-size:0.875rem;color:${color};">${codename}</strong>
                <span style="font-size:0.75rem;color:var(--text-muted);">${points.length} point${points.length !== 1 ? 's' : ''}</span>
            </div>
            <div class="drift-table-wrap">
                <table class="drift-table" role="table" aria-label="Geographic Drift Timeline — ${codename}">
                    <thead>
                        <tr>
                            <th class="dt-th">#</th>
                            <th class="dt-th">Time</th>
                            <th class="dt-th">Coordinates</th>
                            <th class="dt-th">Alt</th>
                            <th class="dt-th">Sats</th>
                            <th class="dt-th">Speed</th>
                            <th class="dt-th">Fix</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        </div>`;
    });

    container.innerHTML = html || '<p style="color:var(--text-muted);text-align:center;padding:2rem;">No data for selected buoy.</p>';
}

async function updateGPSData() {
    try {
        const response = await fetch('/api/gps_data');
        const data = await response.json();

        if (!data || !data.success) {
            throw new Error(data?.error || 'Failed to fetch GPS data');
        }

        let buoyMap = data.buoys;
        if (!buoyMap || Object.keys(buoyMap).length === 0) {

            if (data.history && data.history.length > 0) {
                buoyMap = { 'UNKNOWN': { current: data.current, history: data.history } };
            } else {
                buoyMap = {};
            }
        }

        latestBuoyData = buoyMap;
        let buoyNames = Object.keys(buoyMap);

        if (buoyMap['UNKNOWN']) {
            const unknownEntry = buoyMap['UNKNOWN'];
            const firstRecord = (unknownEntry.history || [])[0] || unknownEntry.current || {};
            const fn = firstRecord._filename || '';
            if (fn) {
                const parts = fn.replace('.json', '').split('_');
                const nameParts = [];
                for (const p of parts) {
                    if (/^\d{8}$/.test(p)) break;
                    nameParts.push(p);
                }
                const resolved = nameParts.join('_');
                if (resolved && resolved !== 'UNKNOWN') {
                    buoyMap[resolved] = unknownEntry;
                    delete buoyMap['UNKNOWN'];
                    buoyNames = Object.keys(buoyMap);
                    latestBuoyData = buoyMap;
                }
            }
        }

        buoyNames.forEach((codename, idx) => {
            const buoy = buoyMap[codename];
            const history = buoy.history || [];

            const validHistory = history.filter(r => r.latitude != null && r.longitude != null);
            renderBuoyLayer(codename, validHistory, idx);
        });

        Object.keys(buoyLayers).forEach(codename => {
            if (!buoyNames.includes(codename)) {
                const old = buoyLayers[codename];
                if (old.polyline) map.removeLayer(old.polyline);
                old.markers.forEach(m => map.removeLayer(m));
                delete buoyLayers[codename];
            }
        });

        if (selectedBuoy && !buoyNames.includes(selectedBuoy)) {
            selectedBuoy = null;
        }

        const allLatLngs = [];
        Object.entries(buoyLayers).forEach(([codename, layer]) => {
            if (selectedBuoy === null || selectedBuoy === codename) {
                layer.points.forEach(p => allLatLngs.push([p.lat, p.lon]));
            }
        });
        if (allLatLngs.length > 0) {
            map.fitBounds(allLatLngs, { padding: [50, 50] });
        }

        buildBuoySelector(buoyNames);
        buildTimeline(selectedBuoy);
        updateStatsPanel(selectedBuoy);

        document.getElementById('timestamp').textContent =
            `Last updated: ${new Date().toLocaleString()} • ${buoyNames.length} buoy(s)`;

    } catch (error) {
        console.error('Error fetching GPS data:', error);
        document.getElementById('timeline-container').innerHTML = `
            <div class="no-data">
                <div class="no-data-icon" style="color:var(--danger);">
                    <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none"
                         stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/>
                    </svg>
                </div>
                <p class="no-data-text">Error loading GPS data: ${error.message}</p>
            </div>`;
    }
}

updateGPSData();
setInterval(updateGPSData, 30000);
