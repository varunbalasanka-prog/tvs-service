(function () {
    const OVERLAY_ID = 'portalBroadcastCenterModal';
    const OVERTAKE_ID = 'cceOvertakeAlertModal';
    const LOGOUT_ID = 'portalSaveExitOverlay';
    let currentBroadcastId = null;
    let currentOvertakeId = null;
    let logoutTriggered = false;
    let lastActivityMs = Date.now();
    ['mousemove', 'mousedown', 'keydown', 'scroll', 'touchstart', 'click'].forEach(ev => {
        window.addEventListener(ev, () => { lastActivityMs = Date.now(); }, { passive: true });
    });

    if (typeof window.fetch === 'function' && !window._tvsFetch401Wrapped) {
        window._tvsFetch401Wrapped = true;
        const _origFetch = window.fetch.bind(window);
        window.fetch = async function (...args) {
            const res = await _origFetch(...args);
            try {
                const urlStr = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
                if (res.status === 401 && urlStr.includes('/api/') && !urlStr.includes('/api/login')) {
                    triggerSaveAndExitLogout('Session expired — Please login again.');
                }
            } catch (e) { /* ignore */ }
            return res;
        };
    }

    function getUserKey() {
        const role = (localStorage.getItem('userRole') || '').trim().toLowerCase();
        const lid = (localStorage.getItem('loginId') || '').trim();
        const nm = (localStorage.getItem('userName') || '').trim();
        if (!role && !lid && !nm) return '';
        return `${role}:${lid || nm}`.toLowerCase();
    }

    function playAlertChime() {
        try {
            const Ctx = window.AudioContext || window.webkitAudioContext;
            if (!Ctx) return;
            const ctx = new Ctx();
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = 'sine';
            osc.frequency.setValueAtTime(880, ctx.currentTime);
            gain.gain.setValueAtTime(0.14, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start();
            osc.stop(ctx.currentTime + 0.36);
        } catch (e) { /* ignore */ }
    }

    function saveDraftBeforeAutoLogout() {
        try {
            const draft = { path: window.location.pathname, savedAt: new Date().toISOString(), fields: {} };
            document.querySelectorAll('input[id], textarea[id], select[id]').forEach(el => {
                if (el.type === 'password' || el.type === 'file') return;
                if (el.value) draft.fields[el.id] = el.value;
            });
            localStorage.setItem('tvs_auto_saved_draft', JSON.stringify(draft));
        } catch (e) { /* ignore */ }
    }

    function triggerSaveAndExitLogout(reason) {
        if (logoutTriggered) return;
        logoutTriggered = true;
        saveDraftBeforeAutoLogout();
        let ov = document.getElementById(LOGOUT_ID);
        if (!ov) {
            ov = document.createElement('div');
            ov.id = LOGOUT_ID;
            ov.style.cssText = 'position:fixed;inset:0;z-index:10000000;background:rgba(15,23,42,0.88);display:flex;align-items:center;justify-content:center;padding:18px;color:#fff;font-family:inherit;';
            ov.innerHTML = `
                <div style="background:#fff;color:#0f172a;max-width:440px;width:100%;border-radius:12px;padding:24px;text-align:center;border-top:6px solid #dc2626;box-shadow:0 24px 48px rgba(0,0,0,0.4);">
                    <div style="font-size:36px;margin-bottom:8px;">🔐</div>
                    <h3 style="margin:0 0 8px;font-size:18px;color:#991b1b;">Security Code Rotated — Save &amp; Exit</h3>
                    <p id="pbcLogoutReason" style="font-size:13px;color:#475569;margin:0 0 12px;"></p>
                    <p style="font-size:12.5px;color:#15803d;font-weight:700;margin:0;">உங்கள் வேலை Draft-ஆக சேமிக்கப்பட்டது. Login பக்கத்திற்குச் செல்கிறது...</p>
                </div>
            `;
            document.body.appendChild(ov);
        }
        const rEl = document.getElementById('pbcLogoutReason');
        if (rEl) rEl.innerText = reason || 'Security Code மாற்றப்பட்டுள்ளது.';
        setTimeout(() => {
            ['sessionId', 'userRole', 'userName', 'loginId', 'userPermissions', 'userCceScope'].forEach(k => localStorage.removeItem(k));
            window.location.href = '/login';
        }, 3200);
    }

    async function checkSessionHeartbeat() {
        if (logoutTriggered) return;
        const sid = localStorage.getItem('sessionId');
        const role = (localStorage.getItem('userRole') || '').trim().toLowerCase();
        if (!sid || !role) return;
        const isIdle = (Date.now() - lastActivityMs) >= 60000;
        try {
            const res = await fetch('/api/session/heartbeat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    session_id: sid,
                    user_role: role,
                    is_idle: isIdle,
                    idle_delta_sec: isIdle ? 6 : 0
                })
            });
            if (!res.ok) return;
            const data = await res.json();
            if (data && data.session_expired) {
                triggerSaveAndExitLogout(data.reason);
            }
        } catch (e) { /* ignore */ }
    }

    function ensureOvertakeModal() {
        let el = document.getElementById(OVERTAKE_ID);
        if (el) return el;
        el = document.createElement('div');
        el.id = OVERTAKE_ID;
        el.style.cssText = 'display:none;position:fixed;inset:0;z-index:9999999;background:rgba(15,23,42,0.86);backdrop-filter:blur(4px);align-items:center;justify-content:center;padding:16px;';
        el.innerHTML = `
            <div style="background:#fff;border-radius:14px;max-width:520px;width:100%;box-shadow:0 24px 60px rgba(0,0,0,0.45);border-top:7px solid #dc2626;overflow:hidden;font-family:inherit;">
                <div id="cceOvHeader" style="background:#fef2f2;padding:14px 18px;border-bottom:1px solid #fecaca;display:flex;align-items:center;justify-content:space-between;">
                    <span id="cceOvTitle" style="font-size:16px;font-weight:800;color:#991b1b;">🚨 Urgent CCE Alert</span>
                    <span id="cceOvTime" style="font-size:11px;color:#475569;font-weight:600;"></span>
                </div>
                <div style="padding:18px;">
                    <div id="cceOvCustMeta" style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;margin-bottom:12px;font-size:13px;color:#0f172a;"></div>
                    <div id="cceOvMessage" style="font-size:14px;line-height:1.55;color:#1e293b;white-space:pre-wrap;margin-bottom:14px;"></div>
                    <div id="cceOvMsgBtns" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;"></div>
                    <div id="cceOvActionBtns" style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap;border-top:1px solid #e2e8f0;padding-top:12px;"></div>
                </div>
            </div>
        `;
        document.body.appendChild(el);
        return el;
    }

    async function ackOvertakeAlert(alertId, openFollowupCid) {
        const modal = document.getElementById(OVERTAKE_ID);
        if (modal) modal.style.display = 'none';
        currentOvertakeId = null;
        const ackBy = localStorage.getItem('userName') || 'CCE';
        try {
            await fetch('/api/cce/overtake_alerts/ack', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ alert_id: alertId, ack_by: ackBy })
            });
        } catch (e) { /* ignore */ }
        if (openFollowupCid) {
            if (window.location.pathname.includes('followup')) {
                if (typeof refreshSingleCardWithoutFullReload === 'function') {
                    refreshSingleCardWithoutFullReload(openFollowupCid);
                }
            } else {
                window.location.href = '/followup_dashboard';
            }
        } else {
            setTimeout(checkCceOvertakeAlerts, 300);
        }
    }

    async function checkCceOvertakeAlerts() {
        if (logoutTriggered || currentOvertakeId !== null) return;
        const role = (localStorage.getItem('userRole') || '').trim().toLowerCase();
        const cceName = (localStorage.getItem('userName') || '').trim();
        if (role !== 'cce' || !cceName) {
            const ovModal = document.getElementById(OVERTAKE_ID);
            if (ovModal) ovModal.style.display = 'none';
            return;
        }
        try {
            const res = await fetch(`/api/cce/overtake_alerts?role=cce&cce_name=${encodeURIComponent(cceName)}`);
            if (!res.ok) return;
            const data = await res.json();
            const alerts = (data && data.alerts) || [];
            if (!alerts.length) return;
            const a = alerts[0];
            currentOvertakeId = a.id;
            const modal = ensureOvertakeModal();
            const isSvcDone = a.alert_type === 'service_done';
            const hdr = document.getElementById('cceOvHeader');
            const titleEl = document.getElementById('cceOvTitle');
            hdr.style.background = isSvcDone ? '#f0fdf4' : '#fef2f2';
            hdr.style.borderBottomColor = isSvcDone ? '#bbf7d0' : '#fecaca';
            titleEl.style.color = isSvcDone ? '#166534' : '#991b1b';
            titleEl.innerText = a.title || '🚨 Alert';
            document.getElementById('cceOvTime').innerText = a.created_at || '';
            document.getElementById('cceOvCustMeta').innerHTML = `<b>Customer:</b> ${a.customer_name || 'N/A'} &nbsp;|&nbsp; <b>Vehicle:</b> ${a.reg_no || 'N/A'} &nbsp;|&nbsp; <b>Mobile:</b> ${a.mobile || 'N/A'}`;
            document.getElementById('cceOvMessage').innerText = a.message || '';

            const msgBtns = document.getElementById('cceOvMsgBtns');
            const mobClean = String(a.mobile || '').replace(/\D/g, '').slice(-10);
            if (!isSvcDone && mobClean.length >= 10) {
                const smsText = a.alert_type === 'pickup_otp_taken'
                    ? `அன்பார்ந்த ${a.customer_name || 'Customer'} அவர்களே, தங்களது வாகனம் (${a.reg_no || ''}) சர்வீஸிற்காக Pickup செய்யப்பட்டுள்ளது. நன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி.`
                    : `அன்பார்ந்த ${a.customer_name || 'Customer'} அவர்களே, தங்களது வாகனம் (${a.reg_no || ''}) Online Service Booking உறுதி செய்யப்பட்டது. நன்றி, ஸ்ரீ முருகேசன் மோட்டார் எல்எல்பி.`;
                const enc = encodeURIComponent(smsText);
                msgBtns.innerHTML = `
                    <a href="https://wa.me/91${mobClean}?text=${enc}" target="_blank" style="background:#16a34a;color:#fff;padding:7px 12px;border-radius:6px;text-decoration:none;font-size:12.5px;font-weight:700;">💬 Send WhatsApp</a>
                    <a href="sms:${mobClean}?body=${enc}" style="background:#0284c7;color:#fff;padding:7px 12px;border-radius:6px;text-decoration:none;font-size:12.5px;font-weight:700;">📱 Send SMS</a>
                `;
            } else {
                msgBtns.innerHTML = '';
            }

            const actBtns = document.getElementById('cceOvActionBtns');
            if (isSvcDone) {
                actBtns.innerHTML = `<button type="button" id="cceOvOkBtn" style="background:#16a34a;color:#fff;border:none;border-radius:8px;padding:10px 22px;font-size:14px;font-weight:700;cursor:pointer;">✅ OK (Verified)</button>`;
                document.getElementById('cceOvOkBtn').onclick = () => ackOvertakeAlert(a.id, null);
            } else {
                actBtns.innerHTML = `
                    <button type="button" id="cceOvCheckBtn" style="background:#1d4ed8;color:#fff;border:none;border-radius:8px;padding:10px 16px;font-size:13.5px;font-weight:700;cursor:pointer;">🔍 Check &amp; Update</button>
                    <button type="button" id="cceOvConfirmBtn" style="background:#15803d;color:#fff;border:none;border-radius:8px;padding:10px 18px;font-size:13.5px;font-weight:700;cursor:pointer;">✅ Confirm</button>
                `;
                document.getElementById('cceOvCheckBtn').onclick = () => ackOvertakeAlert(a.id, a.customer_id);
                document.getElementById('cceOvConfirmBtn').onclick = () => ackOvertakeAlert(a.id, null);
            }

            modal.style.display = 'flex';
            playAlertChime();
        } catch (e) { /* ignore */ }
    }

    function ensureModal() {
        let el = document.getElementById(OVERLAY_ID);
        if (el) return el;
        el = document.createElement('div');
        el.id = OVERLAY_ID;
        el.style.cssText = [
            'display:none', 'position:fixed', 'inset:0', 'z-index:999999',
            'background:rgba(15, 23, 42, 0.72)', 'backdrop-filter:blur(3px)',
            'align-items:center', 'justify-content:center', 'padding:16px'
        ].join(';');
        el.innerHTML = `
            <div style="background:#ffffff; border-radius:12px; max-width:480px; width:100%; box-shadow:0 24px 48px rgba(0,0,0,0.35); border-top:6px solid #1d4ed8; overflow:hidden; font-family:inherit;">
                <div style="background:#eff6ff; padding:14px 18px; border-bottom:1px solid #bfdbfe; display:flex; align-items:center; justify-content:space-between;">
                    <span style="font-size:15px; font-weight:800; color:#1e3a8a;">📢 Important Portal Announcement</span>
                    <span id="pbcSenderMeta" style="font-size:11px; color:#475569; font-weight:600;"></span>
                </div>
                <div id="pbcMessageBody" style="padding:20px 18px; font-size:14px; line-height:1.55; color:#0f172a; white-space:pre-wrap; max-height:55vh; overflow-y:auto;"></div>
                <div style="padding:12px 18px; background:#f8fafc; border-top:1px solid #e2e8f0; text-align:right;">
                    <button type="button" id="pbcOkBtn" style="background:#1d4ed8; color:#ffffff; border:none; border-radius:8px; padding:9px 26px; font-size:14px; font-weight:700; cursor:pointer;">OK</button>
                </div>
            </div>
        `;
        document.body.appendChild(el);
        document.getElementById('pbcOkBtn').addEventListener('click', acknowledgeBroadcast);
        return el;
    }

    async function acknowledgeBroadcast() {
        const bid = currentBroadcastId;
        const uk = getUserKey();
        const modal = document.getElementById(OVERLAY_ID);
        if (modal) modal.style.display = 'none';
        currentBroadcastId = null;
        if (!bid || !uk) return;
        try {
            await fetch('/api/broadcast/ack', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ broadcast_id: bid, user_key: uk })
            });
            setTimeout(checkPendingBroadcast, 300);
        } catch (e) { /* ignore */ }
    }

    async function checkPendingBroadcast() {
        const uk = getUserKey();
        if (!uk) return;
        if (currentBroadcastId !== null) return;
        try {
            const res = await fetch(`/api/broadcast/pending?user_key=${encodeURIComponent(uk)}`);
            if (!res.ok) return;
            const data = await res.json();
            if (data && data.broadcast && data.broadcast.id) {
                const b = data.broadcast;
                currentBroadcastId = b.id;
                const modal = ensureModal();
                document.getElementById('pbcMessageBody').innerText = b.message || '';
                document.getElementById('pbcSenderMeta').innerText = `${b.sender_name || 'Super Admin'} • ${b.created_at || ''}`;
                modal.style.display = 'flex';
            }
        } catch (e) { /* ignore */ }
    }

    window.addEventListener('DOMContentLoaded', function () {
        checkSessionHeartbeat();
        checkCceOvertakeAlerts();
        checkPendingBroadcast();
        setInterval(() => {
            checkSessionHeartbeat();
            checkCceOvertakeAlerts();
        }, 6000);
        setInterval(checkPendingBroadcast, 15000);
    });
})();
