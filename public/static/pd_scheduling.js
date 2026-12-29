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
            ok: true,
            error: '',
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
            const d = await res.json().catch(() => null);
            if (res.ok && d && d.status === 'success') {
                if (d.sunday_policy) global.ACTIVE_SUNDAY_POLICY = d.sunday_policy;
                const serverPol = d.sunday_policy || pol;
                const serverSun = Boolean(d.is_sunday || sun);
                const bookedArr = Array.isArray(d.booked_slots)
                    ? d.booked_slots
                    : (Array.isArray(d.booked_pickup_slots) ? d.booked_pickup_slots : []);
                return {
                    ok: true,
                    error: '',
                    is_sunday: serverSun,
                    sunday_blocked: Boolean(d.sunday_blocked !== undefined ? d.sunday_blocked : (serverSun && isSundayBlocked(forPd, serverPol))),
                    sunday_policy: serverPol,
                    booked_slots: bookedArr,
                    available_slots: Array.isArray(d.available_slots) ? d.available_slots : null,
                    all_slots: Array.isArray(d.all_slots) ? d.all_slots : null,
                    message: d.message || (serverSun ? sundayMessage(forPd, serverPol) : ''),
                };
            }
            return Object.assign({}, out, {
                ok: false,
                error: (d && d.message) ? String(d.message) : `HTTP ${res.status}`,
            });
        } catch (e) {
            return Object.assign({}, out, {
                ok: false,
                error: (e && e.message) ? String(e.message) : 'Network error',
            });
        }
    }

    function computeEarliestDrop(pDateStr, pSlotLabel, leadHours = 4) {
        const d = parseIsoDateLocal(pDateStr);
        const startMin = slotToMinutes(pSlotLabel);
        if (!d || startMin < 0) return { dateStr: pDateStr || '', minutes: 600 };
        let total = startMin + Math.round((Number(leadHours) || 4) * 60);
        let target = new Date(d.getTime());
        if (total >= 18 * 60) {
            target.setDate(target.getDate() + 1);
            target = skipSundayIfNeeded(target, true);
            return { dateStr: toIsoDate(target), minutes: 10 * 60 };
        }
        if (target.getDay() === 0 && isSundayBlocked(true)) {
            target = skipSundayIfNeeded(target, true);
            return { dateStr: toIsoDate(target), minutes: 10 * 60 };
        }
        return { dateStr: toIsoDate(target), minutes: total };
    }

    function setNote(msgEl, text, color, show) {
        if (!msgEl) return;
        msgEl.textContent = text || '';
        if (color) msgEl.style.color = color;
        msgEl.style.display = show ? 'block' : 'none';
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
            setNote(msgEl, msg, '#0369a1', Boolean(msg));
            return false;
        }
        dateInputEl.value = '';
        if (slotSelectEl) {
            slotSelectEl.innerHTML = `<option value="">-- ${pol.mode === 'closed' ? 'ஞாயிறு விடுமுறை (Sunday Closed)' : 'ஞாயிறு பிக்கப்/டிராப் இல்லை'} --</option>`;
            slotSelectEl.value = '';
            slotSelectEl.disabled = true;
        }
        if (msgEl) {
            setNote(msgEl, msg, '#b91c1c', true);
        } else {
            alert(msg);
        }
        return true;
    }

    async function populateOpenSlots({ dateStr, branch, selectEl, placeholder, excludeRowIndex, defaultSlots, minMinutesFilter, msgEl, forPd = true, blockSameDay = false }) {
        if (!selectEl) return [];
        const prevVal = selectEl.value || '';
        const cleanDate = String(dateStr || '').trim().slice(0, 10);
        const sun = isSundayDate(cleanDate);
        let pol = getPolicy();

        // Guard empty date: never show stale booked slots before a date is selected.
        if (!cleanDate) {
            selectEl.innerHTML = `<option value="">-- முதலில் தேதி தேர்வு செய்யவும் --</option>`;
            selectEl.value = '';
            selectEl.disabled = true;
            setNote(msgEl, '', '', false);
            return [];
        }

        const todayIso = toIsoDate(new Date());
        if (forPd && blockSameDay && cleanDate <= todayIso) {
            selectEl.innerHTML = `<option value="">-- நாளை அல்லது பிந்தைய தேதி தேர்வு செய்யவும் --</option>`;
            selectEl.value = '';
            selectEl.disabled = true;
            setNote(msgEl, '⚠️ Pickup & Drop-க்கு அதே நாள் (Same-Day) கமிட்மென்ட் கிடையாது. நாளை அல்லது அதற்குப் பிந்தைய தேதியைத் தேர்ந்தெடுக்கவும்.', '#b91c1c', true);
            return [];
        }

        // Prevent stale race conditions when user changes date/branch rapidly.
        const reqSeq = String((Number(selectEl.dataset.slotReqSeq || 0) + 1));
        selectEl.dataset.slotReqSeq = reqSeq;

        // Immediately disable & show loading state so booked/stale slots can NEVER be clicked while fetching.
        selectEl.disabled = true;
        selectEl.innerHTML = '<option value="">⏳ காலி நேரங்களைப் பார்க்கிறது...</option>';
        setNote(msgEl, '⏳ காலி நேரங்கள் (Free slots) சரிபார்க்கப்படுகிறது...', '#0369a1', true);

        let slots = Array.isArray(defaultSlots) ? defaultSlots.slice() : [];
        let bookedArr = [];
        let bookedSet = new Set();
        let blocked = sun && isSundayBlocked(forPd, pol);
        let msg = sun ? sundayMessage(forPd, pol) : '';

        const info = await fetchBookedSlots(cleanDate, branch, excludeRowIndex, forPd);
        if (selectEl.dataset.slotReqSeq !== reqSeq) {
            // A newer request superseded this one.
            return [];
        }

        if (!info.ok) {
            selectEl.innerHTML = '<option value="">⚠️ நேரங்களைப் பெற முடியவில்லை — மீண்டும் முயற்சிக்கவும்</option>';
            selectEl.value = '';
            selectEl.disabled = false;
            setNote(msgEl, `⚠️ காலி நேரங்களைச் சரிபார்க்க முடியவில்லை (${info.error || 'Server error'}). தேதியை மீண்டும் தேர்வு செய்யவும்.`, '#b91c1c', true);
            return [];
        }

        pol = info.sunday_policy || pol;
        blocked = Boolean(info.sunday_blocked);
        msg = info.message || (sun ? sundayMessage(forPd, pol) : '');
        bookedArr = Array.isArray(info.booked_slots) ? info.booked_slots : [];
        bookedSet = new Set(bookedArr);
        if (Array.isArray(info.all_slots) && info.all_slots.length) slots = info.all_slots.slice();
        if (sun && !blocked) {
            slots = filterSundaySlots(slots, forPd, pol);
        }

        if (sun && blocked) {
            setNote(msgEl, msg, '#b91c1c', true);
            selectEl.innerHTML = `<option value="">-- ${pol.mode === 'closed' ? 'ஞாயிறு விடுமுறை (Sunday Closed)' : 'ஞாயிறு பிக்கப்/டிராப் இல்லை'} --</option>`;
            selectEl.value = '';
            selectEl.disabled = true;
            return [];
        }

        let curMin = -1;
        if (cleanDate === todayIso) {
            const now = new Date();
            curMin = now.getHours() * 60 + now.getMinutes();
        }
        const openSlots = slots.filter(lbl => {
            if (forPd && bookedSet.has(lbl)) return false;
            const totM = slotToMinutes(lbl);
            if (curMin >= 0 && totM >= 0 && totM <= curMin) return false;
            if (minMinutesFilter !== null && minMinutesFilter !== undefined && totM >= 0 && totM < minMinutesFilter) return false;
            return true;
        });

        selectEl.disabled = openSlots.length === 0;
        if (openSlots.length === 0) {
            selectEl.innerHTML = '<option value="">-- காலி நேரம் இல்லை (வேறு தேதி தேர்வு செய்யவும்) --</option>';
            selectEl.value = '';
            const bookedTxt = (forPd && bookedArr.length)
                ? ` (${bookedArr.length} புக்: ${bookedArr.slice(0, 6).join(', ')}${bookedArr.length > 6 ? '...' : ''})`
                : '';
            setNote(msgEl, `⚠️ இந்த தேதியில் காலி நேரம் இல்லை${bookedTxt} — வேறு தேதியைத் தேர்வு செய்யவும்.`, '#b91c1c', true);
            return [];
        }

        selectEl.innerHTML = `<option value="">${placeholder || '-- Select Open Slot --'}</option>` +
            openSlots.map(s => `<option value="${s}" ${s === prevVal ? 'selected' : ''}>${s}</option>`).join('');
        if (prevVal && openSlots.includes(prevVal)) {
            selectEl.value = prevVal;
        } else {
            selectEl.value = '';
        }

        if (forPd) {
            const previewBooked = bookedArr.slice(0, 5).join(', ') + (bookedArr.length > 5 ? ` +${bookedArr.length - 5}` : '');
            const statusText = bookedArr.length > 0
                ? `🟢 ${openSlots.length} காலி நேரங்கள் (${bookedArr.length} புக் செய்யப்பட்டுள்ளன: ${previewBooked})`
                : `🟢 ${openSlots.length} காலி நேரங்கள் (அனைத்தும் கிடைக்கும்)`;
            setNote(msgEl, (sun && msg ? `${msg} | ` : '') + statusText, '#0f766e', true);
        } else if (sun && msg) {
            setNote(msgEl, msg, '#0369a1', true);
        } else {
            setNote(msgEl, '', '', false);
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
        computeEarliestDrop,
        toIsoDate,
        slotToMinutes,
        fetchBookedSlots,
        guardDateNotSunday,
        populateOpenSlots,
    };
})(window);
