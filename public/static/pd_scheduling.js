(function (global) {
    'use strict';

    const SUNDAY_MSG = '❌ ஞாயிற்றுக்கிழமைகளில் பிக்கப் & டிராப் வசதி கிடையாது (Sundays Blocked). வேறு நாளைத் தேர்ந்தெடுக்கவும்.';

    function parseIsoDateLocal(dateStr) {
        const s = String(dateStr || '').trim().slice(0, 10);
        if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return null;
        const d = new Date(s + 'T00:00:00');
        return Number.isNaN(d.getTime()) ? null : d;
    }

    function isSundayDate(dateStr) {
        const d = parseIsoDateLocal(dateStr);
        return Boolean(d && d.getDay() === 0);
    }

    function skipSundayIfNeeded(dateObj) {
        const copy = new Date(dateObj.getTime());
        if (copy.getDay() === 0) copy.setDate(copy.getDate() + 1);
        return copy;
    }

    function toIsoDate(d) {
        const y = d.getFullYear();
        const m = String(d.getMonth() + 1).padStart(2, '0');
        const day = String(d.getDate()).padStart(2, '0');
        return `${y}-${m}-${day}`;
    }

    function slotToMinutes(lbl) {
        const m = String(lbl || '').trim().match(/^(\d{1,2}):(\d{2})\s*(AM|PM)$/i);
        if (!m) return -1;
        let hr = parseInt(m[1], 10);
        const mn = parseInt(m[2], 10);
        const ap = m[3].toUpperCase();
        if (ap === 'PM' && hr < 12) hr += 12;
        if (ap === 'AM' && hr === 12) hr = 0;
        return hr * 60 + mn;
    }

    async function fetchBookedSlots(dateStr, branch, excludeRowIndex, forPd = true) {
        const out = {
            is_sunday: isSundayDate(dateStr),
            sunday_blocked: isSundayDate(dateStr),
            booked_slots: [],
            available_slots: null,
            all_slots: null,
            message: '',
        };
        if (!dateStr) return out;
        try {
            const params = new URLSearchParams({
                date: String(dateStr).slice(0, 10),
                branch: branch || '',
                for_pd: forPd ? '1' : '0',
                _t: String(Date.now()),
            });
            if (excludeRowIndex) params.set('exclude_row_index', String(excludeRowIndex));
            const res = await fetch(`/api/pickup_drop/booked_slots?${params.toString()}`, { cache: 'no-store' });
            const d = await res.json();
            if (res.ok && d && d.status === 'success') {
                return {
                    is_sunday: Boolean(d.is_sunday || isSundayDate(dateStr)),
                    sunday_blocked: Boolean(d.sunday_blocked || d.is_sunday || isSundayDate(dateStr)),
                    booked_slots: d.booked_slots || d.booked_pickup_slots || [],
                    available_slots: Array.isArray(d.available_slots) ? d.available_slots : null,
                    all_slots: Array.isArray(d.all_slots) ? d.all_slots : null,
                    message: d.message || '',
                };
            }
        } catch (e) {}
        return out;
    }

    function guardDateNotSunday(dateInputEl, msgEl, slotSelectEl) {
        if (!dateInputEl) return false;
        const val = String(dateInputEl.value || '').trim();
        if (!isSundayDate(val)) {
            if (msgEl) msgEl.style.display = 'none';
            return false;
        }
        dateInputEl.value = '';
        if (slotSelectEl) {
            slotSelectEl.innerHTML = '<option value="">-- ஞாயிறு விடுமுறை (Sunday Blocked) --</option>';
            slotSelectEl.value = '';
        }
        if (msgEl) {
            msgEl.textContent = SUNDAY_MSG;
            msgEl.style.display = 'block';
        } else {
            alert(SUNDAY_MSG);
        }
        return true;
    }

    async function populateOpenSlots({ dateStr, branch, selectEl, placeholder, excludeRowIndex, defaultSlots, minMinutesFilter, msgEl }) {
        if (!selectEl) return [];
        const prevVal = selectEl.value || '';
        const sun = isSundayDate(dateStr);
        if (sun) {
            if (msgEl) { msgEl.textContent = SUNDAY_MSG; msgEl.style.display = 'block'; }
            selectEl.innerHTML = '<option value="">-- ஞாயிறு விடுமுறை (Sunday Blocked) --</option>';
            selectEl.value = '';
            return [];
        }
        if (msgEl) msgEl.style.display = 'none';

        let slots = Array.isArray(defaultSlots) ? defaultSlots.slice() : [];
        let bookedSet = new Set();
        if (dateStr) {
            const info = await fetchBookedSlots(dateStr, branch, excludeRowIndex, true);
            if (info.is_sunday || info.sunday_blocked) {
                if (msgEl) { msgEl.textContent = info.message || SUNDAY_MSG; msgEl.style.display = 'block'; }
                selectEl.innerHTML = '<option value="">-- ஞாயிறு விடுமுறை (Sunday Blocked) --</option>';
                selectEl.value = '';
                return [];
            }
            bookedSet = new Set(info.booked_slots || []);
            if (Array.isArray(info.all_slots) && info.all_slots.length) slots = info.all_slots;
        }

        const todayIso = toIsoDate(new Date());
        let curMin = -1;
        if (String(dateStr || '').slice(0, 10) === todayIso) {
            const now = new Date();
            curMin = now.getHours() * 60 + now.getMinutes();
        }
        const openSlots = slots.filter(lbl => {
            if (bookedSet.has(lbl)) return false;
            const totM = slotToMinutes(lbl);
            if (curMin >= 0 && totM >= 0 && totM < curMin) return false;
            if (minMinutesFilter !== null && minMinutesFilter !== undefined && totM >= 0 && totM < minMinutesFilter) return false;
            return true;
        });
        selectEl.innerHTML = `<option value="">${placeholder || '-- Open Slot --'}</option>` +
            openSlots.map(s => `<option value="${s}" ${s === prevVal ? 'selected' : ''}>${s}</option>`).join('');
        return openSlots;
    }

    global.PdScheduling = {
        SUNDAY_MSG,
        isSundayDate,
        skipSundayIfNeeded,
        toIsoDate,
        slotToMinutes,
        fetchBookedSlots,
        guardDateNotSunday,
        populateOpenSlots,
    };
})(window);
