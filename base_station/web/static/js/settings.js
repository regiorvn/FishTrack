let originalSettings = {};

async function loadSettings() {
    try {
        const response = await fetch('/api/settings');
        const settings = await response.json();
        originalSettings = JSON.parse(JSON.stringify(settings));

        document.getElementById('discovery_interval').value = settings.discovery_interval || 60;
        document.getElementById('neighbor_timeout').value   = settings.neighbor_timeout   || 300;
        const activeList = settings.active_list || [];
        document.getElementById('active_list').value = Array.isArray(activeList) ? activeList.join('\n') : '';

        renderBuoyMetadataCards(settings.buoy_metadata || {});
    } catch (e) {
        console.error('Error loading settings:', e);
        showMessage(`Error loading settings: ${e.message}`, 'error');
    }
}

function renderBuoyMetadataCards(buoyMetadata) {
    const container = document.getElementById('buoyMetadataList');
    if (!container) return;
    container.innerHTML = '';

    const keys = Object.keys(buoyMetadata);
    if (keys.length === 0) {
        addBuoyCard("BUOY-POSEIDON", { lat: 13.435, lon: 121.890, location_desc: "Central Marinduque Pass", water_body: "Marine Pass", max_depth_m: 60 });
        addBuoyCard("BUOY-TRITON", { lat: 13.250, lon: 122.100, location_desc: "Southern Marinduque Shelf", water_body: "Coastal Shelf", max_depth_m: 45 });
    } else {
        keys.forEach(buoyName => {
            addBuoyCard(buoyName, buoyMetadata[buoyName]);
        });
    }
}

function addBuoyCard(buoyName = '', data = {}) {
    const container = document.getElementById('buoyMetadataList');
    if (!container) return;

    const card = document.createElement('div');
    card.className = 'buoy-metadata-card';

    const lat = data.lat !== undefined ? data.lat : 13.400;
    const lon = data.lon !== undefined ? data.lon : 121.900;
    const desc = data.location_desc || `${buoyName || 'New Station'}`;
    const waterBody = data.water_body || 'Coastal Shelf';
    const maxDepth = data.max_depth_m !== undefined ? data.max_depth_m : 50;

    card.innerHTML = `
        <div class="buoy-card-header">
            <div style="font-weight: 700; color: var(--dark); display: flex; align-items: center; gap: 0.5rem;">
                <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>
                <span class="buoy-card-title">${buoyName ? buoyName : 'New Buoy Station'}</span>
            </div>
            <button type="button" class="btn-delete-card" onclick="removeBuoyCard(this)">
                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
                Delete Station
            </button>
        </div>
        <div class="buoy-card-grid">
            <div class="buoy-field-group">
                <label class="buoy-field-label">Buoy Codename</label>
                <input type="text" class="buoy-card-input buoy-input-name" value="${buoyName}" placeholder="e.g. BUOY-TRITON" oninput="updateCardTitle(this)">
            </div>
            <div class="buoy-field-group">
                <label class="buoy-field-label">Latitude (°N)</label>
                <input type="number" step="0.000001" min="-90" max="90" class="buoy-card-input buoy-input-lat" value="${lat}">
            </div>
            <div class="buoy-field-group">
                <label class="buoy-field-label">Longitude (°E)</label>
                <input type="number" step="0.000001" min="-180" max="180" class="buoy-card-input buoy-input-lon" value="${lon}">
            </div>
        </div>
        <div class="buoy-card-grid">
            <div class="buoy-field-group">
                <label class="buoy-field-label">Location Description</label>
                <input type="text" class="buoy-card-input buoy-input-desc" value="${desc}" placeholder="e.g. Southern Marinduque Shelf">
            </div>
            <div class="buoy-field-group">
                <label class="buoy-field-label">Water Body Zone</label>
                <select class="buoy-card-select buoy-input-zone">
                    <option value="Coastal Shelf" ${waterBody === 'Coastal Shelf' ? 'selected' : ''}>Coastal Shelf</option>
                    <option value="Marine Pass" ${waterBody === 'Marine Pass' ? 'selected' : ''}>Marine Pass</option>
                    <option value="Offshore Deep" ${waterBody === 'Offshore Deep' ? 'selected' : ''}>Offshore Deep</option>
                </select>
            </div>
            <div class="buoy-field-group">
                <label class="buoy-field-label">Max Rating Depth (m)</label>
                <input type="number" step="1" min="1" max="10000" class="buoy-card-input buoy-input-depth" value="${maxDepth}">
            </div>
        </div>
    `;

    container.appendChild(card);
}

function updateCardTitle(inputEl) {
    const card = inputEl.closest('.buoy-metadata-card');
    if (!card) return;
    const titleEl = card.querySelector('.buoy-card-title');
    if (titleEl) {
        const val = inputEl.value.trim().toUpperCase();
        titleEl.textContent = val ? val : 'New Buoy Station';
    }
}

function removeBuoyCard(btnEl) {
    const card = btnEl.closest('.buoy-metadata-card');
    if (card) {
        card.remove();
        syncActiveListTextarea();
    }
}

function syncActiveListTextarea() {
    const cards = document.querySelectorAll('.buoy-metadata-card');
    const names = [];
    cards.forEach(card => {
        const input = card.querySelector('.buoy-input-name');
        if (input && input.value.trim().length > 0) {
            const code = input.value.trim().toUpperCase();
            if (!names.includes(code)) names.push(code);
        }
    });

    const activeListArea = document.getElementById('active_list');
    if (activeListArea) {
        const existingLines = activeListArea.value.split('\n').map(s => s.trim().toUpperCase()).filter(s => s.length > 0);
        names.forEach(n => {
            if (!existingLines.includes(n)) existingLines.push(n);
        });
        activeListArea.value = existingLines.join('\n');
    }
}

function collectBuoyMetadataFromCards() {
    const buoyMetadata = {};
    const cards = document.querySelectorAll('.buoy-metadata-card');
    let hasError = false;
    let errorMessage = '';

    const seenNames = new Set();

    cards.forEach((card, index) => {
        if (hasError) return;

        const nameInput = card.querySelector('.buoy-input-name');
        const latInput = card.querySelector('.buoy-input-lat');
        const lonInput = card.querySelector('.buoy-input-lon');
        const descInput = card.querySelector('.buoy-input-desc');
        const zoneInput = card.querySelector('.buoy-input-zone');
        const depthInput = card.querySelector('.buoy-input-depth');

        const rawName = nameInput ? nameInput.value.trim() : '';
        if (!rawName) {
            hasError = true;
            errorMessage = `Station #${index + 1}: Buoy codename cannot be empty`;
            return;
        }

        const buoyName = rawName.toUpperCase();
        if (seenNames.has(buoyName)) {
            hasError = true;
            errorMessage = `Duplicate station codename detected: "${buoyName}". Each buoy station must have a unique codename.`;
            return;
        }
        seenNames.add(buoyName);

        const latVal = parseFloat(latInput ? latInput.value : 0);
        if (isNaN(latVal) || latVal < -90 || latVal > 90) {
            hasError = true;
            errorMessage = `Station "${buoyName}": Latitude must be a valid number between -90 and 90°`;
            return;
        }

        const lonVal = parseFloat(lonInput ? lonInput.value : 0);
        if (isNaN(lonVal) || lonVal < -180 || lonVal > 180) {
            hasError = true;
            errorMessage = `Station "${buoyName}": Longitude must be a valid number between -180 and 180°`;
            return;
        }

        const depthVal = parseFloat(depthInput ? depthInput.value : 0);
        if (isNaN(depthVal) || depthVal <= 0) {
            hasError = true;
            errorMessage = `Station "${buoyName}": Maximum rating depth must be greater than 0 meters`;
            return;
        }

        buoyMetadata[buoyName] = {
            lat: latVal,
            lon: lonVal,
            location_desc: (descInput ? descInput.value.trim() : '') || `${buoyName} Station`,
            water_body: (zoneInput ? zoneInput.value : '') || 'Coastal Shelf',
            max_depth_m: depthVal
        };
    });

    if (hasError) {
        throw new Error(errorMessage);
    }

    return buoyMetadata;
}

async function saveSettings() {
    const saveBtn = document.getElementById('saveBtn');
    const originalHTML = saveBtn.innerHTML;

    try {
        const discoveryInterval = parseInt(document.getElementById('discovery_interval').value);
        const neighborTimeout   = parseInt(document.getElementById('neighbor_timeout').value);

        if (isNaN(discoveryInterval) || discoveryInterval < 10 || discoveryInterval > 600) {
            showMessage('Discovery interval must be a valid number between 10 and 600 seconds', 'error');
            return;
        }
        if (isNaN(neighborTimeout) || neighborTimeout < 60 || neighborTimeout > 1800) {
            showMessage('Neighbor timeout must be a valid number between 60 and 1800 seconds', 'error');
            return;
        }

        let buoyMetadata;
        try {
            buoyMetadata = collectBuoyMetadataFromCards();
        } catch (validationErr) {
            showMessage(validationErr.message, 'error');
            return;
        }

        saveBtn.classList.add('loading');
        saveBtn.innerHTML = '<span class="loading"></span> <span>Saving Settings...</span>';

        const buoyNamesFromCards = Object.keys(buoyMetadata);

        let activeListArray = document.getElementById('active_list').value
            .split('\n').map(s => s.trim().toUpperCase()).filter(s => s.length > 0);

        buoyNamesFromCards.forEach(name => {
            if (!activeListArray.includes(name)) {
                activeListArray.push(name);
            }
        });

        document.getElementById('active_list').value = activeListArray.join('\n');

        const settingsPayload = {
            discovery_interval: discoveryInterval,
            neighbor_timeout:   neighborTimeout,
            active_list: activeListArray,
            buoy_metadata: buoyMetadata
        };

        if (settingsPayload.active_list.length === 0) {
            showMessage('Please add at least one expected BUOY station codename', 'error');
            return;
        }

        const response = await fetch('/api/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(settingsPayload)
        });
        const result = await response.json();

        if (response.ok && result.success) {
            originalSettings = JSON.parse(JSON.stringify(settingsPayload));
            showMessage('✓ Settings saved successfully! Active node list, radio parameters, and station telemetry metadata updated.', 'success');
        } else {
            showMessage(`Failed to save settings: ${result.error || 'Server error'}`, 'error');
        }
    } catch (e) {
        console.error('Error saving settings:', e);
        showMessage(`Error saving settings: ${e.message}`, 'error');
    } finally {
        saveBtn.classList.remove('loading');
        saveBtn.innerHTML = originalHTML;
    }
}

function resetForm() {
    document.getElementById('discovery_interval').value = originalSettings.discovery_interval || 60;
    document.getElementById('neighbor_timeout').value   = originalSettings.neighbor_timeout   || 300;
    const activeList = originalSettings.active_list || [];
    document.getElementById('active_list').value = Array.isArray(activeList) ? activeList.join('\n') : '';

    renderBuoyMetadataCards(originalSettings.buoy_metadata || {});
    showMessage('Settings reset to last saved values.', 'success');
}

function showMessage(text, type) {
    const msg = document.getElementById('message');
    if (!msg) return;
    msg.textContent = text;
    msg.className = `message ${type} show`;
    msg.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    setTimeout(() => msg.classList.remove('show'), 8000);
}

loadSettings();

document.addEventListener('keydown', e => {
    if (e.ctrlKey && e.key === 's') { e.preventDefault(); saveSettings(); }
});
