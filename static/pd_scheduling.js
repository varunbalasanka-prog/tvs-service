(function (global) {
    'use strict';

    const DEFAULT_POLICY = {
        mode: 'half_day',
        appt_start: '09:00',
        appt_end: '12:00',
        workshop_end: '14:00',
        pd_allowed: false,
    };

    function getPolicy() {
        const raw = global.ACTIVE_SUNDAY_POLICY;
        if (!raw || typeof raw !== 'object') return Object.assign({}, DEFAULT_POLICY);
        const m = String(raw.mode || raw.sunday_working_mode || 'half_day').trim().toLowerCase();
        const mode = (m === 'closed' || m === 'half_day' || m === 'full_day') ? m : 'half_day';
        const pdRaw = (raw.pd_allowed !== undefined) ? raw.pd_allowed : raw.sunday_pd_allowed;
        return {
            mode,
            appt_start: String(raw.appt_start || raw.sunday_appt_start || '09:00').trim().slice(0, 5),
            appt_end: String(raw.appt_end || raw.sunday_appt_end || '12:00').trim().slice(0, 5),
            workshop_end: String(raw.workshop_end || raw.sunday_workshop_end || '14:00').trim().slice(0, 5),
            pd_allowed: Boolean(Number(pdRaw) || pdRaw === true || pdRaw === 'true' || pdRaw === 'yes'),
        };
    }

    function hhmmToMinutes(str, fallback) {
        const m = String(str || '').trim().match(/^(\d{1,2}):(\d{2})(?:\s*([AP]M))?$/i);
        if (!m) return fallback;
        let hr = parseInt(m[1], 10);
        const mn = parseInt(m[2], 10);
        const ap = (m[3] || '').toUpperCase();
        if (ap === 'PM' && hr < 12) hr += 12;
        if (ap === 'AM' && hr === 12) hr = 0;
        return hr * 60 + mn;
    }

    function sundayMessage(forPd = true, polOverride = null) {
        const pol = polOverride || getPolicy();
        if (pol.mode === 'closed') {
            return 'ஞாயிற்றுக்கிழமைகளில் ஒர்க்ஷாப் விடுமுறை — சர்வீஸ் அப்பாயின்ட்மென்ட் மற்றும் பிக்கப் & டிராப் வசதி கிடையாது (Sundays Closed).';
        }
        if (forPd && !pol.pd_allowed) {
            return `ஞாயிற்றுக்கிழமைகளில் பிக்கப் & டிராப் வசதி கிடையாது; சர்வீஸ் அப்பாயின்ட்மென்ட் மட்டும் (${pol.appt_start} – ${pol.appt_end}, ஒர்க்ஷாப் ${pol.workshop_end} வரை) உண்டு.`;
        }
        if (pol.mode === 'half_day') {
            return `ஞாயிற்றுக்கிழமை சர்வீஸ் அப்பாயின்ட்மென்ட் காலை ${pol.appt_start} முதல் ${pol.appt_end} வரை மட்டுமே (ஒர்க்ஷாப் ${pol.workshop_end} வரை திறந்திருக்கும்).`;
        }
        return '';
    }

    const SUNDAY_MSG = sundayMessage(true);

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

    function isSundayBlocked(forPd = true, polOverride = null) {
        const pol = polOverride || getPolicy();
        if (pol.mode === 'closed') return true;
        if (forPd && !pol.pd_allowed) return true;
        return false;
    }

    function skipSundayIfNeeded(dateObj, forPd = true) {
        const copy = new Date(dateObj.getTime());
        if (copy.getDay() === 0 && isSundayBlocked(forPd)) copy.setDate(copy.getDate() + 1);
        return copy;
    }

    function toIsoDate(d) {
        const y = d.getFullYear();
        const m = String(d.getMonth() + 1).padStart(2, '0');
        const day = String(d.getDate()).padStart(2, '0');
        return `${y}-${m}-${day}`;
    }

    function slotToMinutes(lbl) {
        const part = String(lbl || '').split('-')[0].trim();
        return hhmmToMinutes(part, -1);
    }

    function filterSundaySlots(slots, forPd = true, polOverride = null) {
        const pol = polOverride || getPolicy();
        if (!Array.isArray(slots)) return [];
        if (pol.mode === 'closed') return [];
        if (forPd && !pol.pd_allowed) return [];
        if (pol.mode === 'full_day') return slots.slice();
        const sMin = hhmmToMinutes(pol.appt_start, 540);
        const eMin = hhmmToMinutes(pol.appt_end, 720);
        return slots.filter(lbl => {
            const sm = slotToMinutes(typeof lbl === 'object' ? lbl.label : lbl);
            return sm < 0 || (sm >= sMin && sm < eMin);
        });
    }

    async function fetchBookedSlots(dateStr, branch, excludeRowIndex, forPd = true) {
        const pol = getPolicy();
        const sun = isSundayDate(dateStr);
        const out = {
            is_sunday: sun,
            sunday_blocked: sun && isSundayBlocked(forPd, pol),
            sunday_policy: pol,
            booked_slots: [],
            available_slots: null,
            all_slots: null,
            message: sun ? sundayMessage(forPd, pol) : '',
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
                if (d.sunday_policy) global.ACTIVE_SUNDAY_POLICY = d.sunday_policy;
                const serverPol = d.sunday_policy || pol;
                const serverSun = Boolean(d.is_sunday || sun);
                return {
                    is_sunday: serverSun,
                    sunday_blocked: Boolean(d.sunday_blocked !== undefined ? d.sunday_blocked : (serverSun && isSundayBlocked(forPd, serverPol))),
                    sunday_policy: serverPol,
                    booked_slots: d.booked_slots || d.booked_pickup_slots || [],
                    available_slots: Array.isArray(d.available_slots) ? d.available_slots : null,
                    all_slots: Array.isArray(d.all_slots) ? d.all_slots : null,
                    message: d.message || (serverSun ? sundayMessage(forPd, serverPol) : ''),
                };
            }
        } catch (e) {}
        return out;
    }

    function guardDateNotSunday(dateInputEl, msgEl, slotSelectEl, forPd = true) {
        if (!dateInputEl) return false;
        const val = String(dateInputEl.value || '').trim();
        if (!isSundayDate(val)) {
            if (msgEl) msgEl.style.display = 'none';
            return false;
        }
        const pol = getPolicy();
        const blocked = isSundayBlocked(forPd, pol);
        const msg = sundayMessage(forPd, pol);
        if (!blocked) {
            if (msgEl && msg) {
                msgEl.textContent = msg;
                msgEl.style.display = 'block';
            } else if (msgEl) {
                msgEl.style.display = 'none';
            }
            return false;
        }
        dateInputEl.value = '';
        if (slotSelectEl) {
            slotSelectEl.innerHTML = `<option value="">-- ${pol.mode === 'closed' ? 'ஞாயிறு விடுமுறை (Sunday Closed)' : 'ஞாயிறு பிக்கப்/டிராப் இல்லை'} --</option>`;
            slotSelectEl.value = '';
        }
        if (msgEl) {
            msgEl.textContent = msg;
            msgEl.style.display = 'block';
        } else {
            alert(msg);
        }
        return true;
    }

    async function populateOpenSlots({ dateStr, branch, selectEl, placeholder, excludeRowIndex, defaultSlots, minMinutesFilter, msgEl, forPd = true }) {
        if (!selectEl) return [];
        const prevVal = selectEl.value || '';
        const sun = isSundayDate(dateStr);
        let pol = getPolicy();

        let slots = Array.isArray(defaultSlots) ? defaultSlots.slice() : [];
        let bookedSet = new Set();
        let blocked = sun && isSundayBlocked(forPd, pol);
        let msg = sun ? sundayMessage(forPd, pol) : '';

        if (dateStr) {
            const info = await fetchBookedSlots(dateStr, branch, excludeRowIndex, forPd);
            pol = info.sunday_policy || pol;
            blocked = Boolean(info.sunday_blocked);
            msg = info.message || (sun ? sundayMessage(forPd, pol) : '');
            bookedSet = new Set(info.booked_slots || []);
            if (Array.isArray(info.all_slots) && info.all_slots.length) slots = info.all_slots;
            if (sun && Array.isArray(info.available_slots) && !blocked) {
                slots = filterSundaySlots(slots, forPd, pol);
            }
        } else if (sun) {
            slots = filterSundaySlots(slots, forPd, pol);
        }

        if (sun && blocked) {
            if (msgEl) { msgEl.textContent = msg; msgEl.style.display = 'block'; }
            selectEl.innerHTML = `<option value="">-- ${pol.mode === 'closed' ? 'ஞாயிறு விடுமுறை (Sunday Closed)' : 'ஞாயிறு பிக்கப்/டிராப் இல்லை'} --</option>`;
            selectEl.value = '';
            return [];
        }

        if (msgEl) {
            if (sun && msg) { msgEl.textContent = msg; msgEl.style.display = 'block'; }
            else { msgEl.style.display = 'none'; }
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
        const existingVals = Array.from(selectEl.options || []).slice(1).map(o => o.value);
        const sameList = (existingVals.length === openSlots.length) && openSlots.every((v, idx) => v === existingVals[idx]);
        if (!sameList) {
            selectEl.innerHTML = `<option value="">${placeholder || '-- Open Slot --'}</option>` +
                openSlots.map(s => `<option value="${s}" ${s === prevVal ? 'selected' : ''}>${s}</option>`).join('');
        } else if (prevVal && openSlots.includes(prevVal)) {
            selectEl.value = prevVal;
        }
        return openSlots;
    }

    global.PdScheduling = {
        get SUNDAY_MSG() { return sundayMessage(true); },
        getPolicy,
        hhmmToMinutes,
        sundayMessage,
        isSundayDate,
        isSundayBlocked,
        skipSundayIfNeeded,
        filterSundaySlots,
        toIsoDate,
        slotToMinutes,
        fetchBookedSlots,
        guardDateNotSunday,
        populateOpenSlots,
    };
})(window);
