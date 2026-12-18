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
                <div id="cceOvHeader" style="background:#fef2f2;padding:14px 18px;border-bottom:1px solid #fecaca;display:flex;align-items:center;justify-content:space-between;gap:8px;">
                    <span id="cceOvTitle" style="font-size:16px;font-weight:800;color:#991b1b;">🚨 Urgent CCE Alert</span>
                    <div style="display:flex;align-items:center;gap:8px;">
                        <span id="cceOvTime" style="font-size:11px;color:#475569;font-weight:600;"></span>
                        <button type="button" id="cceOvCloseBtn" title="Close Popup" style="background:#fee2e2;color:#991b1b;border:1px solid #fca5a5;border-radius:6px;padding:2px 8px;font-size:12px;font-weight:800;cursor:pointer;">✕</button>
                    </div>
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
        const ovClose = document.getElementById('cceOvCloseBtn');
        if (ovClose) {
            ovClose.onclick = () => {
                el.style.display = 'none';
                try { sessionStorage.setItem(`tvs_snooze_ov_${currentOvertakeId}`, String(Date.now() + 300000)); } catch (e) {}
                currentOvertakeId = null;
            };
        }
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
            const alerts = ((data && data.alerts) || []).filter(al => {
                try {
                    const until = Number(sessionStorage.getItem(`tvs_snooze_ov_${al.id}`) || 0);
                    return !until || Date.now() > until;
                } catch (e) { return true; }
            });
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

    const GUIDE_NOTICE_ID = 'portalGuideUpdateNoticeModal';
    const FULL_GUIDE_ID = 'portalFullGuideViewerModal';
    let currentGuideUpdateVersion = null;
    let guideNoticeShownInTab = false;

    function escGuideHtml(s) {
        return String(s || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function ensureGuideNoticeModal() {
        let el = document.getElementById(GUIDE_NOTICE_ID);
        if (el) return el;
        el = document.createElement('div');
        el.id = GUIDE_NOTICE_ID;
        el.style.cssText = [
            'display:none', 'position:fixed', 'inset:0', 'z-index:999992',
            'background:rgba(15, 23, 42, 0.78)', 'backdrop-filter:blur(3px)',
            'align-items:center', 'justify-content:center', 'padding:16px'
        ].join(';');
        el.innerHTML = `
            <div style="background:#ffffff; border-radius:14px; max-width:600px; width:100%; box-shadow:0 24px 60px rgba(0,0,0,0.42); border-top:7px solid #d97706; overflow:hidden; font-family:inherit;">
                <div style="background:linear-gradient(135deg,#fffbeb 0%,#fef3c7 100%); padding:14px 18px; border-bottom:1px solid #fde68a; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap;">
                    <span style="font-size:15.5px; font-weight:800; color:#92400e;">🆕 போர்ட்டல் வழிகாட்டி (Guide) அப்டேட் செய்யப்பட்டுள்ளது!</span>
                    <div style="display:flex;align-items:center;gap:8px;">
                        <span id="pgnUpdatedDate" style="background:#d97706; color:#fff; font-size:11px; font-weight:800; padding:3px 9px; border-radius:12px;"></span>
                        <button type="button" id="pgnDismissLaterBtn" title="Close" style="background:#fff;border:1px solid #d97706;color:#92400e;border-radius:6px;padding:3px 9px;font-size:12px;font-weight:800;cursor:pointer;">✕ Close</button>
                    </div>
                </div>
                <div style="padding:16px 18px;">
                    <div style="font-size:13px; color:#334155; line-height:1.55; margin-bottom:10px;">
                        போர்ட்டலில் புதிய விதிகள் &amp; மாற்றங்கள் வழிகாட்டியில் சேர்க்கப்பட்டுள்ளன. கீழே உள்ள <b>சமீபத்திய அப்டேட்கள்</b> அனைத்தையும் முழுமையாகப் பார்க்க, கீழே உள்ள பொத்தானை கிளிக் செய்யவும் (ஒருமுறை மட்டும் காண்பிக்கப்படும்):
                    </div>
                    <div id="pgnHighlightsList" style="display:flex; flex-direction:column; gap:8px; max-height:44vh; overflow-y:auto; margin-bottom:14px;"></div>
                    <div style="display:flex; justify-content:flex-end; align-items:center; gap:10px; border-top:1px solid #e2e8f0; padding-top:12px;">
                        <button type="button" id="pgnOpenFullGuideBtn" style="background:linear-gradient(135deg,#0f766e 0%,#1e3a8a 100%); color:#ffffff; border:none; border-radius:8px; padding:11px 20px; font-size:13.5px; font-weight:800; cursor:pointer; box-shadow:0 4px 12px rgba(15,118,110,0.3); width:100%;">
                            📖 அப்டேட் பாயிண்ட்ஸ் &amp; முழு கைடு வியூ திற (Open Full Guide)
                        </button>
                    </div>
                </div>
            </div>
        `;
        document.body.appendChild(el);
        const pgnLater = document.getElementById('pgnDismissLaterBtn');
        if (pgnLater) {
            pgnLater.onclick = () => { el.style.display = 'none'; };
        }
        return el;
    }

    function ensureFullGuideViewerModal() {
        let el = document.getElementById(FULL_GUIDE_ID);
        if (el) return el;
        el = document.createElement('div');
        el.id = FULL_GUIDE_ID;
        el.style.cssText = [
            'display:none', 'position:fixed', 'inset:0', 'z-index:999995',
            'background:rgba(15, 23, 42, 0.88)', 'backdrop-filter:blur(4px)',
            'align-items:center', 'justify-content:center', 'padding:12px'
        ].join(';');
        el.innerHTML = `
            <div style="background:#ffffff; border-radius:12px; width:97vw; max-width:1440px; height:94vh; display:flex; flex-direction:column; overflow:hidden; box-shadow:0 28px 64px rgba(0,0,0,0.5);">
                <div style="background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%); color:#fff; padding:10px 16px; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap;">
                    <div style="display:flex; align-items:center; gap:8px;">
                        <span style="font-size:15px; font-weight:800;">📖 போர்ட்டல் வழிகாட்டி — முழு வியூ &amp; புதிய அப்டேட்கள் (Full Guide)</span>
                    </div>
                    <div style="display:flex; align-items:center; gap:8px;">
                        <a href="/guide?updated=1" target="_blank" style="background:#2563eb; color:#fff; text-decoration:none; padding:6px 12px; border-radius:6px; font-size:12px; font-weight:700;">↗️ புதிய Tab-ல் திற</a>
                        <button type="button" id="pfgCloseBtn" style="background:#16a34a; color:#fff; border:none; border-radius:6px; padding:7px 16px; font-size:12.5px; font-weight:800; cursor:pointer;">✅ படித்துவிட்டேன் — போர்ட்டலுக்குத் திரும்பு</button>
                    </div>
                </div>
                <iframe id="pfgIframe" src="about:blank" style="flex:1; width:100%; height:100%; border:0; background:#f1f5f9;"></iframe>
            </div>
        `;
        document.body.appendChild(el);
        document.getElementById('pfgCloseBtn').onclick = () => {
            el.style.display = 'none';
            const ifr = document.getElementById('pfgIframe');
            if (ifr) ifr.src = 'about:blank';
        };
        return el;
    }

    async function acknowledgeAndOpenFullGuide(guideVersion, sectionId) {
        const uk = getUserKey();
        const noticeEl = document.getElementById(GUIDE_NOTICE_ID);
        if (noticeEl) noticeEl.style.display = 'none';
        if (uk && guideVersion) {
            try { localStorage.setItem(`tvs_seen_guide_${uk}`, guideVersion); } catch (e) {}
        }
        try {
            fetch('/api/portal/guide_update_ack', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ guide_version: guideVersion })
            }).catch(() => {});
        } catch (e) {}

        const fullEl = ensureFullGuideViewerModal();
        const ifr = document.getElementById('pfgIframe');
        const hash = sectionId ? `#${encodeURIComponent(sectionId)}` : '#guide-whats-new';
        if (ifr) {
            ifr.src = `/guide?updated=1&t=${Date.now()}${hash}`;
        }
        fullEl.style.display = 'flex';
    }

    async function checkGuideUpdateNotice() {
        const uk = getUserKey();
        if (!uk || guideNoticeShownInTab) return;
        try {
            const res = await fetch('/api/portal/guide_update_status');
            if (!res.ok) return;
            const data = await res.json();
            if (!data || data.status !== 'success' || !data.guide_version) return;
            const gv = data.guide_version;
            const seenKey = `tvs_seen_guide_${uk}`;
            if (!data.has_update) {
                try { localStorage.setItem(seenKey, gv); } catch (e) {}
                return;
            }
            let localSeen = '';
            try { localSeen = localStorage.getItem(seenKey) || ''; } catch (e) {}
            if (localSeen === gv) {
                fetch('/api/portal/guide_update_ack', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ guide_version: gv })
                }).catch(() => {});
                return;
            }
            guideNoticeShownInTab = true;
            currentGuideUpdateVersion = gv;
            const modal = ensureGuideNoticeModal();
            const dtEl = document.getElementById('pgnUpdatedDate');
            if (dtEl) dtEl.innerText = data.updated_at ? `Update: ${data.updated_at}` : 'New Update';
            const listEl = document.getElementById('pgnHighlightsList');
            const userRole = (data.role || localStorage.getItem('userRole') || '').trim().toLowerCase();
            const highlights = Array.isArray(data.highlights) ? data.highlights : [];
            if (listEl) {
                if (highlights.length) {
                    listEl.innerHTML = highlights.map(h => {
                        const rolesArr = Array.isArray(h.roles) ? h.roles.map(r => String(r).toLowerCase()) : ['all'];
                        const forMe = userRole && rolesArr.includes(userRole) && !rolesArr.every(r => r === 'all');
                        const secId = escGuideHtml(h.section_id || '');
                        return `
                            <div class="pgn-hl-item" data-sec="${secId}" style="background:${forMe ? '#fffbeb' : '#f8fafc'}; border:1px solid ${forMe ? '#fcd34d' : '#cbd5e1'}; border-left:4px solid ${forMe ? '#d97706' : '#1d4ed8'}; border-radius:8px; padding:9px 11px; cursor:pointer;" title="கிளிக் செய்து முழு கைடு வியூவில் பார்க்கவும்">
                                <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; margin-bottom:3px; flex-wrap:wrap;">
                                    <span style="font-size:12px; font-weight:800; color:#0f172a;">${escGuideHtml(h.badge || 'Update')}</span>
                                    ${forMe ? '<span style="background:#d97706; color:#fff; font-size:10px; font-weight:800; padding:1px 7px; border-radius:10px;">⭐ உங்கள் பணிக்குரியது</span>' : ''}
                                </div>
                                <div style="font-size:12px; color:#334155; line-height:1.45;">${escGuideHtml(h.summary || '')}</div>
                            </div>
                        `;
                    }).join('');
                    listEl.querySelectorAll('.pgn-hl-item').forEach(card => {
                        card.onclick = () => acknowledgeAndOpenFullGuide(currentGuideUpdateVersion, card.getAttribute('data-sec') || 'guide-whats-new');
                    });
                } else {
                    listEl.innerHTML = '<div style="font-size:12.5px; color:#475569; padding:8px; background:#f8fafc; border-radius:6px;">புதிய விதிகள் மற்றும் செயல்பாட்டு வழிகாட்டிகள் சேர்க்கப்பட்டுள்ளன.</div>';
                }
            }
            const openBtn = document.getElementById('pgnOpenFullGuideBtn');
            if (openBtn) {
                openBtn.onclick = () => acknowledgeAndOpenFullGuide(currentGuideUpdateVersion, 'guide-whats-new');
            }
            modal.style.display = 'flex';
            playAlertChime();
        } catch (e) { /* ignore */ }
    }

    window.addEventListener('message', function (ev) {
        if (ev && ev.data === 'tvs_close_full_guide') {
            const fullEl = document.getElementById(FULL_GUIDE_ID);
            if (fullEl) fullEl.style.display = 'none';
            const ifr = document.getElementById('pfgIframe');
            if (ifr) ifr.src = 'about:blank';
        }
    });

    function detectClientDeviceHint() {
        try {
            const ua = (navigator.userAgent || '').toLowerCase();
            if (/mobile|android|iphone|ipad|ipod/.test(ua)) return 'Mobile';
            if ((navigator.maxTouchPoints || 0) > 1 && window.innerWidth <= 920) return 'Mobile';
        } catch (e) {}
        return 'Desktop';
    }

    function inferTelemetryContext(anchorEl) {
        let cid = anchorEl.getAttribute('data-cid') || '';
        let reg = anchorEl.getAttribute('data-reg') || '';
        const cardEl = anchorEl.closest && anchorEl.closest('[id^="cust_card_"]');
        if (!cid && cardEl && cardEl.id) {
            cid = cardEl.id.replace('cust_card_', '');
        }
        if (!cid && typeof window.rowIndex !== 'undefined' && window.rowIndex) {
            cid = String(window.rowIndex);
        }
        if (!cid && typeof window.activeRowIndex !== 'undefined' && window.activeRowIndex) {
            cid = String(window.activeRowIndex);
        }
        if (!cid && window.activeCustomerObj && window.activeCustomerObj.row_index) {
            cid = String(window.activeCustomerObj.row_index);
            reg = reg || window.activeCustomerObj.reg_no || window.activeCustomerObj.frame_no || '';
        }
        if (!reg && window.customerData) {
            reg = window.customerData['Regn. No'] || window.customerData['Frame Number'] || '';
        }
        const path = (window.location.pathname || '').toLowerCase();
        let pageType = 'portal';
        if (path.includes('calling')) pageType = 'calling';
        else if (path.includes('callback')) pageType = 'callback';
        else if (path.includes('complaint')) pageType = 'complaint';
        else if (path.includes('followup')) pageType = 'followup';
        return { customer_id: cid, reg_no: reg, page_type: pageType };
    }

    document.addEventListener('click', function (ev) {
        const a = ev.target && ev.target.closest ? ev.target.closest('a[href^="tel:"]') : null;
        if (!a) return;
        const rawHref = a.getAttribute('href') || '';
        const phone = rawHref.replace(/^tel:/i, '').trim();
        if (!phone || phone === '#') return;
        const ctx = inferTelemetryContext(a);
        const devHint = detectClientDeviceHint();
        const payload = {
            customer_id: ctx.customer_id || null,
            reg_no: ctx.reg_no || '',
            phone_number: phone,
            page_type: ctx.page_type,
            source_btn: (a.className || 'tel').slice(0, 60),
            device_hint: devHint,
            user_name: (localStorage.getItem('userName') || '').trim(),
            login_id: (localStorage.getItem('loginId') || '').trim(),
            user_role: (localStorage.getItem('userRole') || '').trim().toLowerCase()
        };
        const clickedAtMs = Date.now();
        try {
            fetch('/api/telemetry/call_click', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                keepalive: true,
                body: JSON.stringify(payload)
            }).then(r => r.json()).then(d => {
                if (d && d.click_id && devHint === 'Mobile') {
                    let hiddenAt = 0;
                    let reported = false;
                    const onVis = () => {
                        if (reported) return;
                        if (document.hidden) {
                            hiddenAt = Date.now();
                        } else if (hiddenAt && (Date.now() - clickedAtMs) < 90000) {
                            const dur = (Date.now() - hiddenAt) / 1000;
                            if (dur >= 1.5) {
                                reported = true;
                                document.removeEventListener('visibilitychange', onVis);
                                fetch('/api/telemetry/call_click_handoff', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    keepalive: true,
                                    body: JSON.stringify({ click_id: d.click_id, handoff_secs: dur })
                                }).catch(() => {});
                            }
                        }
                    };
                    document.addEventListener('visibilitychange', onVis);
                    setTimeout(() => document.removeEventListener('visibilitychange', onVis), 90000);
                }
            }).catch(() => {});
        } catch (e) {}
    }, true);

    async function checkUnallocatedPickupAlert() {
        const role = (localStorage.getItem('userRole') || '').trim().toLowerCase();
        const cceName = (localStorage.getItem('userName') || '').trim();
        if (role !== 'cce' || !cceName) return;
        const UNALLOC_ID = 'cceUnallocatedPickupOverrideModal';
        try {
            const res = await fetch(`/api/cce/unallocated_pickup_alert?cce_name=${encodeURIComponent(cceName)}`);
            if (!res.ok) return;
            const d = await res.json();
            let modal = document.getElementById(UNALLOC_ID);
            if (!d || !d.show_alert) {
                if (modal) modal.remove();
                return;
            }
            if (!modal) {
                modal = document.createElement('div');
                modal.id = UNALLOC_ID;
                modal.style.cssText = 'position:fixed;inset:0;z-index:9999998;background:rgba(127,29,29,0.82);display:flex;align-items:center;justify-content:center;padding:18px;font-family:inherit;';
                document.body.appendChild(modal);
                playAlertChime();
            }
            const itemsHtml = (d.items || []).map(it => `
                <li style="margin-bottom:4px;"><b>${it.when}</b> — ${it.reg_no} (${it.customer_name}) · ${it.branch}</li>
            `).join('');
            const waBtns = (d.admin_contacts || []).map(a => `
                <a href="${a.wa_url}" target="_blank" style="display:inline-block;padding:7px 12px;background:#15803d;color:#fff;border-radius:6px;text-decoration:none;font-weight:700;font-size:12px;">📲 Inform ${a.name} (WA)</a>
            `).join(' ');
            modal.innerHTML = `
                <div style="background:#fff;color:#0f172a;max-width:480px;width:100%;border-radius:12px;padding:22px;border-top:6px solid #dc2626;box-shadow:0 24px 50px rgba(0,0,0,0.45);">
                    <div style="font-size:32px;margin-bottom:6px;">🚨</div>
                    <h3 style="margin:0 0 8px;color:#991b1b;font-size:17px;">Unallocated Pickup Alert (${d.count || 1})</h3>
                    <p style="margin:0 0 12px;font-size:13.5px;font-weight:700;color:#7f1d1d;">${d.message}</p>
                    <ul style="margin:0 0 14px;padding-left:18px;font-size:12px;color:#334155;max-height:140px;overflow-y:auto;">${itemsHtml}</ul>
                    <div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;align-items:center;">
                        ${waBtns}
                        <button type="button" onclick="document.getElementById('${UNALLOC_ID}').remove()" style="padding:7px 14px;background:#dc2626;color:#fff;border:none;border-radius:6px;font-weight:700;cursor:pointer;">Acknowledge</button>
                    </div>
                </div>
            `;
        } catch (e) { /* ignore */ }
    }

    window.addEventListener('DOMContentLoaded', function () {
        checkSessionHeartbeat();
        checkCceOvertakeAlerts();
        checkPendingBroadcast();
        checkGuideUpdateNotice();
        checkUnallocatedPickupAlert();
        setInterval(() => {
            checkSessionHeartbeat();
            checkCceOvertakeAlerts();
        }, 6000);
        setInterval(() => {
            checkPendingBroadcast();
            checkUnallocatedPickupAlert();
        }, 15000);
    });
})();
