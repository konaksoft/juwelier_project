/* Toptan işlem ekranı. Tutar kuralları sunucudadır; buradaki hesaplar yalnız ön izlemedir. */
(function () {
    'use strict';
    const cfg = window.WS_CONFIG, esc = window.kpEscape;
    const $id = id => document.getElementById(id);
    const NONE = '00000000-0000-0000-0000-000000000000';
    const S = {suppliers: [], accounts: [], drafts: [], rates: {}, axes: [], base: 'EUR', can: {},
        supplier: '', all: false, rows: [], page: 1, group: 'all', draft: null, last: null,
        op: 'mal-aldik', cat: '', product: null, rowType: 'piece', stage: [], bindLine: null};

    /** Ekran metni: anahtar Türkçe metindir, çevirisi WS_CONFIG.t içindedir; {ad} yerleri doldurulur. */
    function _(text, values) {
        let out = cfg.t[text] || text;
        Object.entries(values || {}).forEach(([k, v]) => { out = out.split(`{${k}}`).join(v); });
        return out;
    }
    const e_ = (text, values) => esc(_(text, values));

    // ── Sayı ve metin ──
    const places = unit => (unit === 'HS' ? 3 : 2);
    const unitName = unit => (unit === 'HS' ? _('HAS') : unit);
    const lower = text => String(text || '').toLocaleLowerCase(window.KP_LOCALE);
    function fmt(value, unit) {
        return Number(value || 0).toLocaleString(window.KP_LOCALE, {
            minimumFractionDigits: 2, maximumFractionDigits: unit === undefined ? 6 : places(unit)});
    }
    const text = (value, unit) => `${fmt(value, unit)} ${unitName(unit)}`;
    const plusMinus = (value, unit) => `${Number(value) < 0 ? '−' : '+'}${fmt(Math.abs(value), unit)}`;
    /** Kullanıcının yazdığı sayı → "1234.5"; bozuksa ''. Tek noktalı değer ondalık sayılır. */
    function raw(value) {
        let s = String(value ?? '').replace(/\s/g, '');
        const comma = s.lastIndexOf(','), dot = s.lastIndexOf('.');
        if (comma >= 0 && dot >= 0) s = comma > dot ? s.replace(/\./g, '').replace(',', '.') : s.replace(/,/g, '');
        else if (comma >= 0) s = window.KP_LANG === 'en' && /^\d{1,3}(,\d{3})+$/.test(s) ? s.replace(/,/g, '') : s.replace(',', '.');
        else if ((s.match(/\./g) || []).length > 1) s = s.replace(/\./g, '');
        return /^\d+(\.\d+)?$/.test(s) ? s : '';
    }
    const rawOf = id => raw($id(id).value);
    const numOf = id => Number(rawOf(id));
    const input = value => (value === '' || value == null ? '' : String(value).replace('.', window.KP_LANG === 'en' ? '.' : ','));
    const round = (value, unit) => Number(value).toFixed(places(unit));
    const put = (el, value) => { if (el && document.activeElement !== el) el.value = value; };
    const key = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now() + '-' + Math.random().toString(36).slice(2));
    /** Sıfır olmayan bakiyeler; HAS önde. */
    const entries = nets => Object.entries(nets || {}).map(([u, v]) => [u, Number(v)]).filter(([, v]) => v)
        .sort((a, b) => (b[0] === 'HS') - (a[0] === 'HS'));
    const total = (rows, pick) => rows.reduce((out, row) => {
        const [unit, value] = pick(row);
        if (unit && Number(value)) out[unit] = (out[unit] || 0) + Number(value);
        return out;
    }, {});
    const listText = (nets, sign) => entries(nets).map(([u, v]) =>
        `${sign ? plusMinus(v, u) : fmt(Math.abs(v), u)} ${unitName(u)}`).join(' · ');
    const supplierOf = id => S.suppliers.find(s => s.id === id);
    const current = () => supplierOf(S.supplier);
    const nets = () => (current() ? current().nets : {});
    const netOf = unit => Number(nets()[unit] || 0);
    const today = () => { const d = new Date(); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
    const show = (id, on, mode = '') => { const el = $id(id); if (el) el.style.display = on ? mode : 'none'; };
    const html = (id, value) => { const el = $id(id); if (el) el.innerHTML = value; };
    const label = (id, value) => { const el = $id(id); if (el) el.textContent = value; };
    const on = (id, type, work) => { const el = $id(id); if (el) el.addEventListener(type, work); };
    const icon = name => `<i class="fa-solid ${name}"></i>`;
    const count = n => _('{n} kalem', {n});

    // ── Sunucu ──
    async function answer(response) {
        const body = await response.json().catch(() => null);
        // JSON yerine sayfa dönmesi: oturum kapanmış, giriş ekranına yönlendirilmiş demektir.
        if (!body) throw new Error(response.redirected || response.status === 403
            ? _('Oturum sona ermiş. Sayfayı yenileyip tekrar giriş yapın.') : _('Sunucuya ulaşılamadı. Tekrar deneyin.'));
        if (!response.ok || !body.result) throw new Error(body.error_msg || _('Sunucuya ulaşılamadı. Tekrar deneyin.'));
        return body;
    }
    const read = async (url, query) => answer(await fetch(url + (query ? '?' + new URLSearchParams(query) : ''),
        {headers: {'X-Requested-With': 'XMLHttpRequest'}}));
    const receiptUrl = (url, id) => url.replace(NONE, id);
    async function act(name, data) {
        const body = await answer(await fetch(cfg.urls.action.replace('__name__', name), {
            method: 'POST', body: JSON.stringify(data),
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': cfg.csrf, 'X-Requested-With': 'XMLHttpRequest'}}));
        if (body.state) Object.assign(S, body.state);
        return body;
    }
    const failure = (error, title) => Swal.fire({icon: 'error', title: title || '', text: error.message, confirmButtonText: _('Tamam')});
    /** Düğmeyi kilitler; hatayı pencerede gösterir. Başarıda sonucu, hatada null döner. */
    async function run(button, work, title) {
        if (button && button.dataset.busy) return null;
        if (button) { button.dataset.busy = '1'; button.disabled = true; }
        try {
            return await work();
        } catch (error) {
            failure(error, title);
            return null;
        } finally {
            if (button) { delete button.dataset.busy; button.disabled = false; }
        }
    }
    const ask = async (title, body, yes) => (await Swal.fire({icon: 'warning', title, text: body, showCancelButton: true,
        focusCancel: true, confirmButtonText: yes, cancelButtonText: _('Vazgeç')})).isConfirmed;
    const toast = message => Swal.fire({toast: true, position: 'top-end', icon: 'success', title: message, timer: 2500, showConfirmButton: false});

    // ── Pencereler ──
    const modal = id => bootstrap.Modal.getOrCreateInstance($id(id));
    /** Üst üste açılan pencerede arka plan da bir kat yukarı çıkar. */
    document.addEventListener('show.bs.modal', event => {
        if (!event.target.classList.contains('ws-root')) return;
        const before = new Set(document.querySelectorAll('.modal-backdrop'));
        const level = 1055 + 20 * document.querySelectorAll('.modal.show').length;
        event.target.style.zIndex = level;
        setTimeout(() => document.querySelectorAll('.modal-backdrop').forEach(el => { if (!before.has(el)) el.style.zIndex = level - 5; }));
    });
    document.addEventListener('hidden.bs.modal', () => {
        if (document.querySelector('.modal.show')) document.body.classList.add('modal-open');
    });

    // ── Seçim kutuları ──
    const options = (el, rows, value) => {
        el.innerHTML = rows.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join('');
        if (value !== undefined && rows.some(([v]) => v === value)) el.value = value;
    };
    const units = (withHas = true) => S.axes.filter(u => withHas || u !== 'HS').map(u => [u, unitName(u)]);
    const accountRows = currency => S.accounts.filter(a => !currency || currency in a.balances).map(a => [a.id,
        `${a.name} (${(currency ? [currency] : Object.keys(a.balances)).map(c => `${fmt(a.balances[c], c)} ${c}`).join(' · ')})`]);
    function fillAccounts(el, currency) {
        const old = el.value, rows = accountRows(currency);
        options(el, rows.length ? rows : [['', _('Bu para biriminde kasa yok')]], old);
    }
    const accountOf = id => S.accounts.find(a => a.id === id);

    // ── Kur ──
    const baseRate = unit => (unit === S.base ? 1 : Number((S.rates[unit] || {}).buy || 0));
    const trim = (value, digits) => String(Number(Number(value).toFixed(digits)));
    function suggested(from, to, kilo) {
        const a = baseRate(from), b = baseRate(to);
        if (!a || !b) return '';
        const gold = from === 'HS' || to === 'HS';
        // HAS'ta kur her zaman 1 HAS'ın para karşılığıdır.
        return trim((to === 'HS' ? b / a : a / b) * (gold && kilo ? 1000 : 1), gold ? 2 : 6);
    }
    /** İki tutar ve iki kur (1 birim = … ana para). Son yazılan tutar sabit kalır, diğeri hesaplanır. */
    function pairing(o) {
        const P = {fixed: 'from'}, el = {a: $id(o.a), ra: $id(o.ra), b: $id(o.b), rb: o.rb ? $id(o.rb) : null};
        P.rate = () => {
            const [from, to] = o.cur(), x = Number(raw(el.ra.value)), y = el.rb ? Number(raw(el.rb.value)) : 1;
            if (from === to) return 1;
            return x && y ? Number((to === 'HS' ? y / x : x / y).toFixed(6)) : 0;
        };
        P.recalc = () => {
            const [from, to] = o.cur(), rate = P.rate(), multiplier = from !== to && to === 'HS' && rate ? 1 / rate : rate;
            const known = Number(raw(P.fixed === 'from' ? el.a.value : el.b.value));
            const other = P.fixed === 'from' ? el.b : el.a, unit = P.fixed === 'from' ? to : from;
            other.value = known && multiplier ? input(round(P.fixed === 'from' ? known * multiplier : known / multiplier, unit)) : '';
            if (o.after) o.after(P);
        };
        P.reset = () => {
            const [from, to] = o.cur();
            const fill = (field, unit) => { field.value = input(trim(baseRate(unit), unit === 'HS' ? 2 : 6)); field.readOnly = unit === S.base; };
            if (el.rb) { fill(el.ra, from); fill(el.rb, to); } else {
                el.ra.value = from === to ? '1' : input(suggested(from, to));
                el.ra.readOnly = from === to;
            }
            P.recalc();
        };
        P.values = () => ({a: Number(raw(el.a.value)), b: Number(raw(el.b.value))});
        P.data = () => ({fixed: P.fixed, amount: raw(P.fixed === 'from' ? el.a.value : el.b.value),
            rate: String(P.rate()), unit: 'g', factor: '1'});
        el.a.addEventListener('input', () => { P.fixed = 'from'; P.recalc(); });
        el.b.addEventListener('input', () => { P.fixed = 'to'; P.recalc(); });
        [el.ra, el.rb].forEach(field => field && field.addEventListener('input', P.recalc));
        return P;
    }

    // ═════════════════════════ ANA SAYFA ═════════════════════════
    const OPS = {
        'mal-aldik': [_('Mal Aldık'), _('Stok artar, borç oluşur'), 'fa-circle-arrow-down', _('Tedarikçiden mal (ürün/bilezik) aldık')],
        'mal-verdik': [_('Mal Verdik'), _('Stok azalır, alacak oluşur'), 'fa-circle-arrow-up', _('Tedarikçiye mal (ürün/bilezik) verdik')],
        'hurda-bilezik': [_('Ürün / Bilezik'), _('Ürün veya bilezik girişi'), 'fa-layer-group', _('Birden çok hurda ya da bilezik kalemini birlikte alın')],
        'nakit-doviz': [_('Nakit / Döviz'), _('Tahsilat veya ödeme'), 'fa-coins', _('Kasadan ödeme ya da kasaya tahsilat')],
        'cari-islemler': [_('Cari İşlemler'), _('Cari borç/alacak işlemleri'), 'fa-book', _('Açıkta bağlama ve borç/alacak çevirme işlemleri')],
    };
    const side = value => (value < 0 ? 'is-debt' : value > 0 ? 'is-credit' : 'is-idle');
    const SIGNS = {EUR: '€', USD: '$', GBP: '£', TRY: '₺', CHF: 'Fr', HS: 'HS'};

    function fillSuppliers() {
        const box = $id('balance_supplier_select');
        box.innerHTML = '<option></option>' + S.suppliers.map(s =>
            `<option value="${s.id}" data-find="${esc(lower(`${s.name} ${s.person} ${s.phone}`))}">${esc(s.name)}</option>`).join('');
        box.value = S.supplier;
        const $box = window.jQuery(box);
        if ($box.data('select2')) $box.select2('destroy');
        $box.select2({placeholder: _('Tedarikçi seçin veya arayın'), allowClear: true, width: '100%',
            language: {noResults: () => _('Tedarikçi bulunamadı.')},
            matcher: (params, data) => (!params.term || (data.element && (data.element.dataset.find || '').includes(lower(params.term.trim()))) ? data : null)});
    }

    function renderHead() {
        const s = current();
        label('twCrumbSupplier', s ? s.name : _('Tedarikçi seçin'));
        label('twSupplierName', s ? s.name : _('Tedarikçi seçilmedi'));
        $id('twSupplierStatus').hidden = !(s && s.active);
        html('twSupplierMeta', s ? [[_('Yetkili'), s.person], [_('Telefon'), s.phone]].filter(([, v]) => v)
            .map(([k, v]) => `<span class="tw-meta-i"><b>${esc(k)}:</b> ${esc(v)}</span>`).join('') : '');
        ['twEditCariBtn', 'twNewTxBtn', 'twNewTxCaret'].forEach(id => { $id(id).disabled = !s; });
        $id('wsCariDuzeltBtn').disabled = !s || !(S.can.adjust || S.can.opening);
        show('balancePlaceholder', !s);
        renderCari();
    }

    function renderCari() {
        const s = current(), open = entries(nets());
        label('wsCariPanoSub', s ? _('{n} aktif para birimi', {n: open.length}) : _('Tedarikçi seçildiğinde bakiye gösterilir'));
        const [unit, value] = open[0] || ['HS', 0], cls = side(value);
        const hero = (id, base, content) => { $id(id).className = `${base} ${s ? cls : ''}`; label(id, content); };
        hero('twHeroValue', 'tw-hero-v', s ? text(Math.abs(value), unit) : '—');
        hero('twHeroDir', 'tw-hero-dir', !s ? _('TEDARİKÇİ SEÇİN') : value < 0 ? _('BORÇLUYUZ') : value > 0 ? _('ALACAKLIYIZ') : _('DENGEDE'));
        hero('twHeroState', 'tw-hero-state', !s ? '—' : open.length ? _('Cari açık') : _('Cari kapalı'));
        const last = S.rows[0] && S.rows[0].at;
        label('twHeroNote', s ? [last && _('Son hareket: {at}', {at: last}), open.length ? _('{n} para biriminde açık bakiye', {n: open.length})
            : _('Açık bakiye yok')].filter(Boolean).join(' · ') : '');
        const main = ['HS', S.base, ...S.axes.filter(u => u !== 'HS' && u !== S.base)].slice(0, 4);
        const other = open.filter(([u]) => !main.includes(u));
        const row = (k, v, extra = '') => `<div${extra}><span>${esc(k)}</span><b>${v}</b></div>`;
        const cards = main.map(u => {
            const net = s ? netOf(u) : 0, tag = net < 0 ? _('BORÇLUYUZ') : net > 0 ? _('ALACAKLIYIZ') : _('DENGEDE');
            return `<div class="tw-cur-card ws-cari-card ${side(net)}" data-cur="${u}"><div class="tw-cur-h">
                <span class="tw-cur-chip" aria-hidden="true">${esc(SIGNS[u] || u)}</span><span class="tw-cur-code">${esc(unitName(u))}</span>
                <span class="tw-cur-v">${fmt(Math.abs(net), u)}</span></div><div class="tw-cur-tag">${esc(tag)}</div><div class="tw-cur-rows">
                ${row(_('Alacak'), fmt(Math.max(net, 0), u))}${row(_('Borç'), fmt(Math.max(-net, 0), u))}
                ${row(_('Denge'), (net < 0 ? '−' : '') + fmt(Math.abs(net), u), ' class="tw-cur-net"')}</div></div>`;
        });
        cards.push(`<div class="tw-cur-card tw-cur-other ${other.length ? 'is-active' : ''}" data-cur="OTHER"><div class="tw-cur-h">
            <span class="tw-cur-code">${e_('Diğer Dövizler')}</span><span class="tw-cur-v">${other.length || '—'}</span></div>
            <div class="tw-cur-tag">${other.length ? e_('BAKİYE VAR') : '—'}</div><div class="tw-cur-rows">${other.map(([u, v]) =>
            `<div><span>${esc(u)}</span><b class="${v < 0 ? 'neg' : 'pos'}">${v < 0 ? '−' : ''}${fmt(Math.abs(v), u)}</b></div>`).join('')}</div></div>`);
        html('wsCariPanel', cards.join(''));
    }

    // ── İşlem listesi ──
    const GROUPS = {alis: [_('Alış'), 'g-buy'], satis: [_('Satış'), 'g-sell'], cari: [_('Cari İşlem'), 'g-cari'],
        bagla: [_('Açıkta Bağlama'), 'g-bind'], iade: [_('Tedarikçiye İade'), 'g-return'], karisik: [_('Karışık İşlem'), 'g-mix']};
    const HEADS = [['', 'c-exp'], [_('Tarih / Saat'), 'c-date'], [_('Fiş No'), 'c-no'], [_('Fiş Özeti'), 'c-name'],
        [_('Net Değer'), 'c-num c-value'], [_('Cari Etkisi'), 'c-num c-total'], [_('Sonraki Bakiye'), 'c-num c-after prio-md'],
        [_('Durum'), 'c-durum'], [_('İşlem'), 'c-act']];
    const dim = '<span class="tw-dim">—</span>';
    const tw = (value, unit) => `${fmt(Math.abs(value), unit)} <em>${esc(unitName(unit))}</em>`;
    const effChips = effect => entries(effect).map(([u, v]) =>
        `<span class="tw-eff ${v > 0 ? 'pos' : 'neg'}">${v > 0 ? '+' : '−'}${tw(v, u)}</span>`).join(' ') || dim;
    const balChips = balances => entries(balances).map(([u, v]) =>
        `<span class="tw-bal ${v > 0 ? 'pos' : 'neg'}">${tw(v, u)} <i>${v > 0 ? e_('Alacak') : e_('Borç')}</i></span>`).join('') || `<span class="tw-dim">${e_('Bakiye yok')}</span>`;
    /** Fişten önceki / sonraki bakiyelerin tamamı: değişenler ve değişmeyen açık bakiyeler. */
    const balancesOf = (r, index) => ({...(r.others || {}), ...Object.fromEntries(Object.entries(r.balances || {}).map(([u, pair]) => [u, pair[index]]))});
    const isPiece = line => !line.cash && line.unit === 'pcs';
    const quantityOf = line => (line.cash ? [fmt(line.cash_amount, line.cash_currency), line.cash_currency]
        : isPiece(line) ? [String(line.piece), _('adet')] : [fmt(line.gram, 'HS'), _('gr')]);
    /** Fişin hareketleri; malsız fişlerde cari bacakları gösterilir. */
    function legsOf(r) {
        const legs = r.lines.map(l => {
            const [quantity, unit] = quantityOf(l), size = isPiece(l) ? l.piece : Number(l.gram);
            return {icon: l.cash ? 'fa-wallet' : l.type === 'SUPPLIER_RETURN' ? 'fa-rotate-left' : l.out ? 'fa-arrow-up' : 'fa-arrow-down',
                kind: l.cash ? 'cash' : 'goods', label: l.label, desc: l.name,
                meta: [l.barcode, !l.cash && Number(l.mileage) ? `${_('Milyem')}: ${fmt(l.mileage)}` : '', boundText(l), l.note, l.canceled ? _('İptal') : ''].filter(Boolean).join(' · '),
                quantity: l.cash ? '—' : quantity, unit: l.cash ? '—' : unit,
                price: l.cash ? (Number(l.rate) && l.effect_unit !== l.cash_currency ? `${fmt(l.rate)} ${l.cash_currency}/${unitName(l.effect_unit)}` : '—')
                    : size ? text(Math.abs(l.effect) / size, l.effect_unit) : '—',
                amount: l.cash ? l.cash_amount : Math.abs(l.effect), cur: l.cash ? l.cash_currency : l.effect_unit, effect: {[l.effect_unit]: l.effect}};
        });
        if (!legs.length) entries(r.effect).forEach(([u, v]) => legs.push({icon: 'fa-book', kind: 'cari', label: r.kind_label,
            desc: v > 0 ? _('Borç azalır / alacak artar') : _('Borç artar / alacak azalır'), meta: r.target ? `→ ${r.target}` : r.note,
            quantity: '—', unit: '—', price: '—', amount: Math.abs(v), cur: u, effect: {[u]: v}}));
        return legs;
    }
    function summaryOf(r) {
        const goods = r.lines.filter(l => !l.cash), cash = r.lines.filter(l => l.cash), head = GROUPS[r.group][0];
        const names = [...new Set(goods.map(l => l.name))];
        let detail = r.kind_label, sub = r.note;
        if (goods.length && !cash.length) {
            detail = goods.length === 1 ? names[0] : _('{n} kalem ürün', {n: goods.length});
            sub = goods.length === 1 ? quantityOf(goods[0]).join(' ') : names.slice(0, 3).join(', ');
        } else if (goods.length) {
            detail = _('{a} mal + {b} ödeme hareketi', {a: goods.length, b: cash.length});
            sub = [...names, ...cash.map(l => text(l.cash_amount, l.cash_currency))].slice(0, 4).join(', ');
        } else if (r.exchange) {
            detail = `${text(r.exchange.from_amount, r.exchange.from)} → ${text(r.exchange.to_amount, r.exchange.to)}`;
            sub = r.note || r.kind_label;
        } else if (cash.length) sub = [...new Set(cash.map(l => l.name))].join(' · ');
        else if (r.target) sub = `${r.supplier} → ${r.target}`;
        return [detail === head ? head : `${head} · ${detail}`, [S.supplier ? '' : r.supplier, sub].filter(Boolean).join(' · ')];
    }
    function valueOf(r) {
        const goods = r.lines.filter(l => !l.cash), cash = r.lines.filter(l => l.cash);
        if (goods.length) return total(goods, l => [l.effect_unit, l.effect]);
        if (cash.length) return total(cash, l => [l.cash_currency, l.cash_amount]);
        return r.exchange ? {[r.exchange.from]: r.exchange.from_amount} : r.effect;
    }
    const statusClass = status => ({COMPLETED: 'is-ok', CANCELED: 'is-cancel', DRAFT: 'is-rev'}[status] || 'is-rev');

    function rowHtml(r) {
        const off = r.status === 'CANCELED', [title, sub] = summaryOf(r), value = entries(valueOf(r)), after = entries(balancesOf(r, 1));
        const valueHtml = off || !value.length ? dim : `<span class="tw-val-main">${tw(value[0][1], value[0][0])}</span>`
            + (value.length > 1 ? `<span class="tw-val-sub">(${value.slice(1, 3).map(([u, v]) => text(Math.abs(v), u)).map(esc).join(' · ')})</span>` : '');
        const afterHtml = off || !after.length ? dim : `<span class="tw-after-main">${tw(after[0][1], after[0][0])}</span>
            <span class="tw-after-dir ${after[0][1] > 0 ? 'pos' : 'neg'}">${after[0][1] > 0 ? e_('Alacaklıyız') : e_('Borçluyuz')}</span>`
            + (after.length > 1 ? `<span class="tw-after-more">${e_('+{n} para birimi', {n: after.length - 1})}</span>` : '');
        const button = (cls, name, tip) => `<button type="button" class="tw-icon-act ${cls}" title="${esc(tip)}" aria-label="${esc(tip)}">${icon(name)}</button>`;
        const tip = _('Fiş içindeki işlemleri aç/kapat');
        return `<tr class="ws-fis-row tw-row tw-grp-${r.group}${off ? ' is-canceled' : ''}" data-id="${r.id}" tabindex="0">
            <td class="c-exp"><button type="button" class="tw-chev" tabindex="-1" aria-expanded="false" title="${esc(tip)}" aria-label="${esc(tip)}">${icon('fa-chevron-right')}</button>
                <span class="tw-fis-badge">${e_('FİŞ')}</span></td>
            <td class="c-date">${esc(r.at)}</td><td class="c-no"><span class="tw-no">${esc(r.no)}</span></td>
            <td class="c-name" title="${esc(title)}"><span class="tw-sum-t"><span class="tw-dot ${GROUPS[r.group][1]}"></span>${esc(title)}</span>
                ${sub ? `<span class="tw-sum-s">${esc(sub)}</span>` : ''}</td>
            <td class="c-num c-value">${valueHtml}</td><td class="c-num c-total">${off ? dim : effChips(r.effect)}</td>
            <td class="c-num c-after prio-md">${afterHtml}</td>
            <td class="c-durum"><span class="tw-durum ${statusClass(r.status)}">${esc(r.status_label)}</span></td>
            <td class="c-act">${button('tw-eye-btn', 'fa-eye', _('Detaylı Görüntüle'))}${button('tw-print-btn', 'fa-print', _('Fişi yazdır'))}${button('tw-more-btn', 'fa-ellipsis-vertical', _('Hızlı detayı aç/kapat'))}</td></tr>`;
    }
    function expandHtml(r) {
        const legs = legsOf(r), off = r.status === 'CANCELED';
        const head = [['#', 's-no'], [_('İşlem Türü'), 's-type'], [_('Açıklama'), 's-desc'], [_('Miktar'), 's-num'], [_('Birim'), 's-unit'],
            [_('Birim Fiyat'), 's-num'], [_('Tutar'), 's-num'], [_('Cari Etkisi'), 's-num']];
        const table = legs.length ? `<div class="tw-sub-wrap"><table class="tw-sub-table"><thead><tr>${head.map(([t, c]) => `<th class="${c}">${esc(t)}</th>`).join('')}</tr></thead><tbody>
            ${legs.map((l, i) => `<tr class="tw-sub-row is-${l.kind}"><td class="s-no">${i + 1}</td><td class="s-type"><span class="tw-sub-ic">${icon(l.icon)}</span><span class="tw-sub-lbl">${esc(l.label)}</span></td>
            <td class="s-desc">${esc(l.desc)}${l.meta ? `<span class="tw-sub-meta">${esc(l.meta)}</span>` : ''}</td><td class="s-num">${esc(l.quantity)}</td><td class="s-unit">${esc(l.unit)}</td>
            <td class="s-num">${esc(l.price)}</td><td class="s-num s-amt">${tw(l.amount, l.cur)}</td><td class="s-num s-eff">${effChips(l.effect)}</td></tr>`).join('')}</tbody></table></div>`
            : `<div class="tw-sub-empty">${icon('fa-circle-info')} ${e_('Bu fişe bağlı hareket kaydı bulunamadı.')}</div>`;
        const cr = (cls, k, v) => `<div class="tw-cr-row ${cls}"><span class="tw-cr-k">${esc(k)}</span><span class="tw-cr-v">${v}</span></div>`;
        const known = Object.keys(r.balances || {}).length;
        return `<tr class="tw-exp-row"><td colspan="${HEADS.length}"><div class="tw-exp"><section class="tw-sub"><div class="tw-sub-head">${icon('fa-arrow-turn-down')}
            <h6>${e_('Fiş İçindeki İşlemler')}</h6><span class="tw-sub-count">${e_('{n} işlem', {n: legs.length})}</span><span class="tw-sub-spacer"></span>
            <button type="button" class="tw-sub-detail tw-eye-btn" data-id="${r.id}">${icon('fa-eye')} ${e_('Detaylı Görüntüle')}</button></div>${table}</section>
            <aside class="tw-cari-result"><h6 class="tw-cr-h">${icon('fa-chart-simple')} ${e_('Cari Sonuç')}</h6>
            ${cr('is-before', _('Önceki Bakiye'), known ? balChips(balancesOf(r, 0)) : dim)}${cr('is-effect', _('İşlem Etkisi'), effChips(r.effect))}
            ${cr('is-after', _('Sonraki Bakiye'), known ? balChips(balancesOf(r, 1)) : dim)}
            ${r.employee ? `<div class="tw-cr-by">${icon('fa-user')} ${esc(r.employee)}</div>` : ''}
            ${off ? `<div class="tw-cr-note">${e_('İptal edildi — aktif bakiyeye dahil değildir.')}</div>` : ''}</aside></div></td></tr>`;
    }
    const filters = () => Object.fromEntries(Object.entries({supplier: S.supplier, group: S.group === 'all' ? '' : S.group,
        q: $id('kpwSearchInput').value.trim(), from: $id('kpwDateFrom').value, to: $id('kpwDateTo').value}).filter(([, v]) => v));
    let ticket = 0;
    async function loadRows(more) {
        const mine = ++ticket, active = S.supplier || S.all;
        show('recentMovementsEmpty', !active);
        show('recentMovementsTableWrap', active);
        $id('kpwExcelBtn').disabled = !active;
        if (!active) {
            S.rows = [];
            label('recentMovementsCount', '—');
            show('twPeriodSummary', false);
            $id('wsMore').hidden = true;
            return renderCari();
        }
        S.page = more ? S.page + 1 : 1;
        try {
            const body = await read(cfg.urls.receipts, {...filters(), page: S.page});
            if (mine !== ticket) return null;
            S.rows = more ? S.rows.concat(body.data) : body.data;
            if (more) $id('wsBody').insertAdjacentHTML('beforeend', body.data.map(rowHtml).join(''));
            else {
                html('recentFisList', body.data.length ? `<div class="tw-table-wrap"><table class="tw-table kpw-table"><thead><tr>
                    ${HEADS.map(([t, c]) => `<th class="${c}">${esc(t)}</th>`).join('')}</tr></thead><tbody id="wsBody">${body.data.map(rowHtml).join('')}</tbody></table></div>` : '');
                show('twNoMatch', !body.data.length);
                label('recentMovementsCount', _('Toplam {n} işlem', {n: body.total}));
                show('twPeriodSummary', body.data.length);
                label('twPeriodRange', [$id('kpwDateFrom').value, $id('kpwDateTo').value].some(Boolean)
                    ? `(${[$id('kpwDateFrom').value, $id('kpwDateTo').value].map(d => (d ? d.split('-').reverse().join('.') : '…')).join(' – ')})` : `(${_('Tüm tarihler')})`);
                label('twPeriodBuy', listText(body.summary.received) || '—');
                label('twPeriodSell', listText(body.summary.given) || '—');
                label('twPeriodCari', listText(body.summary.other, true) || '—');
                label('twPeriodNet', listText(body.summary.net, true) || '—');
                show('twPeriodReport', Boolean(S.supplier));
            }
            $id('wsMore').hidden = !body.more;
        } catch (error) {
            if (mine === ticket) html('recentFisList', `<div class="tw-nomatch">${icon('fa-triangle-exclamation')}<span>${esc(error.message)}</span></div>`);
        }
        return renderCari();
    }
    function selectSupplier(id) {
        S.supplier = id || '';
        if (id) S.all = false;
        renderHead();
        return loadRows();
    }
    async function refresh(reload = true) {
        if (reload) Object.assign(S, await read(cfg.urls.state));
        fillSuppliers();
        renderHead();
        await loadRows();
    }
    const openPrint = id => window.open(receiptUrl(cfg.urls.print, id), '_blank', 'noopener');

    function bindPage() {
        window.jQuery('#balance_supplier_select').on('change', event => { if (event.target.value !== S.supplier) selectSupplier(event.target.value); });
        html('twNewTxMenu', Object.entries(OPS).map(([op, [main, sub, name]]) => `<button type="button" class="tw-cta-item" role="menuitem" data-op="${op}">
            ${icon(name)}<span>${esc(main)}<small>${esc(sub)}</small></span></button>`).join(''));
        const menu = $id('twNewTxMenu'), toggle = open => { menu.classList.toggle('is-open', open); $id('twNewTxCaret').setAttribute('aria-expanded', open); };
        on('twNewTxCaret', 'click', event => { event.stopPropagation(); toggle(!menu.classList.contains('is-open')); });
        document.addEventListener('click', () => toggle(false));
        menu.addEventListener('click', event => { const item = event.target.closest('[data-op]'); if (item) openWorkspace(item.dataset.op); });
        on('twNewTxBtn', 'click', () => openWorkspace('mal-aldik'));
        on('twEditCariBtn', 'click', () => { window.location.href = receiptUrl(cfg.urls.supplier, S.supplier); });
        on('twVirmanBtn', 'click', openVirman);
        on('wsCariDuzeltBtn', 'click', openAdjust);
        on('kpwCariRefreshBtn', 'click', event => run(event.currentTarget, () => refresh()));
        on('kpwAllTxLink', 'click', event => {
            event.preventDefault();
            if (S.supplier) window.location.href = receiptUrl(cfg.urls.supplier, S.supplier);
            else { S.all = true; loadRows(); }
        });
        on('kpwFilterPills', 'click', event => {
            const pill = event.target.closest('[data-kpwf]');
            if (!pill) return;
            document.querySelectorAll('#kpwFilterPills .tw-pill').forEach(p => p.classList.toggle('is-active', p === pill));
            S.group = pill.dataset.kpwf;
            loadRows();
        });
        let timer;
        on('kpwSearchInput', 'input', () => {
            show('twSearchClear', $id('kpwSearchInput').value);
            clearTimeout(timer);
            timer = setTimeout(() => loadRows(), 350);
        });
        on('twSearchClear', 'click', () => { $id('kpwSearchInput').value = ''; show('twSearchClear', false); loadRows(); });
        on('kpwSearchBtn', 'click', () => loadRows());
        on('kpwDateClear', 'click', () => {
            ['kpwSearchInput', 'kpwDateFrom', 'kpwDateTo'].forEach(id => { $id(id).value = ''; });
            show('twSearchClear', false);
            document.querySelector('#kpwFilterPills [data-kpwf=all]').click();
        });
        on('kpwExcelBtn', 'click', () => { window.location.href = cfg.urls.export + '?' + new URLSearchParams(filters()); });
        on('twPeriodReport', 'click', () => { window.location.href = receiptUrl(cfg.urls.report, S.supplier); });
        on('wsMore', 'click', event => run(event.currentTarget, () => loadRows(true)));
        const list = $id('recentFisList'), expand = tr => {
            const chevron = tr.querySelector('.tw-chev'), next = tr.nextElementSibling, open = next && next.classList.contains('tw-exp-row');
            if (open) next.remove();
            else tr.insertAdjacentHTML('afterend', expandHtml(S.rows.find(r => r.id === tr.dataset.id)));
            tr.classList.toggle('is-open', !open);
            chevron.setAttribute('aria-expanded', !open);
        };
        list.addEventListener('click', event => {
            const eye = event.target.closest('.tw-eye-btn'), tr = event.target.closest('tr.tw-row');
            if (eye) return openDetail(eye.dataset.id || tr.dataset.id);
            if (!tr) return null;
            return event.target.closest('.tw-print-btn') ? openPrint(tr.dataset.id) : expand(tr);
        });
        list.addEventListener('keydown', event => { if (event.key === 'Enter' && event.target.matches('tr.tw-row')) expand(event.target); });
        on('wsNewSupplier', 'click', () => modal('wsNewSupplierModal').show());
        on('wsNewSupplierForm', 'submit', event => {
            event.preventDefault();
            const form = event.target;
            run(form.querySelector('[type=submit]'), async () => {
                const known = new Set(S.suppliers.map(s => s.id));
                await answer(await fetch(cfg.urls.supplierAdd, {method: 'POST', body: new FormData(form),
                    headers: {'X-CSRFToken': cfg.csrf, 'X-Requested-With': 'XMLHttpRequest'}}));
                Object.assign(S, await read(cfg.urls.state));
                const added = S.suppliers.find(s => !known.has(s.id));
                if (added) S.supplier = added.id;
                modal('wsNewSupplierModal').hide();
                form.reset();
                await refresh(false);
                toast(_('Kaydedildi.'));
            });
        });
    }

    // ═════════════════════════ CARİ DÜZELT ═════════════════════════
    const adj = {mode: 'etki', dir: 'PAYABLE', target: 'RECEIVABLE', ob: 'PAYABLE', key: ''};
    const signedText = (value, unit) => `${text(Math.abs(value), unit)}${value ? ' ' + (value < 0 ? _('Borç') : _('Alacak')) : ''}`;
    function adjustPreview() {
        const unit = $id('wscdCur').value, before = netOf(unit), sign = s => (s === 'PAYABLE' ? -1 : 1);
        const effect = adj.mode === 'etki' ? sign(adj.dir) * numOf('wscdAmt') : adj.mode === 'sifirla' ? -before
            : adj.mode === 'acilis' ? sign(adj.ob) * numOf('wscdObAmt')
                : (adj.target === 'denge' ? 0 : sign(adj.target) * numOf('wscdTargetAmt')) - before;
        label('wscdBefore', signedText(before, unit));
        label('wscdAfter', signedText(before + effect, unit));
        label('wscdEffect', effect ? `${plusMinus(effect, unit)} ${unitName(unit)}` : '—');
        show('wscdTargetAmtWrap', adj.target !== 'denge');
        show('wscdDescReq', adj.mode !== 'acilis', 'inline');
    }
    function adjustMode(mode) {
        adj.mode = mode;
        document.querySelectorAll('.wscd-tab').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
        document.querySelectorAll('.wscd-panel').forEach(p => p.classList.toggle('d-none', p.dataset.mode !== mode));
        adjustPreview();
    }
    function openAdjust() {
        adj.key = key();
        label('wscdSupplier', current().name);
        options($id('wscdCur'), units(), (entries(nets())[0] || ['HS'])[0]);
        ['wscdAmt', 'wscdTargetAmt', 'wscdObAmt', 'wscdDesc'].forEach(id => { $id(id).value = ''; });
        document.querySelectorAll('.wscd-tab').forEach(b => { b.disabled = b.dataset.mode === 'acilis' ? !S.can.opening : !S.can.adjust; });
        adjustMode(S.can.adjust ? 'etki' : 'acilis');
        modal('wsCariDuzeltModal').show();
    }
    function bindAdjust() {
        const pick = (cls, field, name, map) => document.querySelectorAll(cls).forEach(button => button.addEventListener('click', () => {
            document.querySelectorAll(cls).forEach(b => b.classList.toggle('active', b === button));
            adj[name] = map[button.dataset[field]];
            adjustPreview();
        }));
        document.querySelectorAll('.wscd-tab').forEach(b => b.addEventListener('click', () => adjustMode(b.dataset.mode)));
        pick('.wscd-dir-btn', 'adj', 'dir', {borc_ekle: 'PAYABLE', alacak_ekle: 'RECEIVABLE'});
        pick('.wscd-target-btn', 'side', 'target', {borc: 'PAYABLE', alacak: 'RECEIVABLE', denge: 'denge'});
        pick('.wscd-ob-btn', 'ob', 'ob', {borcumuz: 'PAYABLE', alacagimiz: 'RECEIVABLE'});
        $id('wsCariDuzeltModal').addEventListener('input', adjustPreview);
        on('wscdSave', 'click', event => run(event.currentTarget, async () => {
            const data = {supplier_id: S.supplier, currency: $id('wscdCur').value, note: $id('wscdDesc').value, key: adj.key};
            if (adj.mode === 'acilis') await act('opening', {...data, amount: rawOf('wscdObAmt'), side: adj.ob});
            else if (adj.mode === 'etki') await act('adjust', {...data, mode: 'effect', amount: rawOf('wscdAmt'), side: adj.dir});
            else if (adj.mode === 'sifirla' || adj.target === 'denge') await act('adjust', {...data, mode: 'zero'});
            else await act('adjust', {...data, mode: 'target', target: rawOf('wscdTargetAmt'), side: adj.target});
            modal('wsCariDuzeltModal').hide();
            await refresh(false);
            toast(_('Kaydedildi.'));
        }));
    }

    // ═════════════════════════ BORÇ ÖDEME / ALACAK TAHSİLATI ═════════════════════════
    function settleModal(o) {
        const id = name => o.p + name, K = o.k, box = $id(id('Cashbox')), cur = $id(id('PayCurrency')), pick = $id(id(K + 'Pick'));
        let axis = 'HS', token = '';
        const P = pairing({a: id(K + 'Input'), ra: id(K + 'Rate'), b: id('PayAmount'), rb: id('PayRate'), cur: () => [axis, cur.value || S.base], after: preview});
        const rows = () => entries(nets()).filter(([, v]) => (o.out ? v < 0 : v > 0));
        function preview(link) {
            const {a, b} = link.values(), have = Math.abs(netOf(axis)), account = accountOf(box.value), unit = cur.value;
            const held = account && unit ? Number(account.balances[unit]) : 0, over = a > have + 0.0005;
            label(id('Pv' + K + 'Before'), text(have, axis));
            label(id('Pv' + K + 'After'), text(have - a, axis));
            label(id(o.out ? 'PvCashOut' : 'PvCashIn'), unit && b ? text(b, unit) : '—');
            label(id('PvTlHint'), unit && unit !== S.base && b ? `≈ ${text(b * Number(rawOf(id('PayRate'))), S.base)}` : '');
            label(id('PvBoxBefore'), unit ? text(held, unit) : '—');
            label(id('PvBoxAfter'), unit ? text(held + (o.out ? -b : b), unit) : '—');
            const short = o.out && unit && b > held + 0.005;
            const warning = over ? _('Tutar mevcut bakiyeyi aşıyor.') : short ? _('Kasada yeterli bakiye yok.') : '';
            label(o.warn, warning);
            show(o.warn, warning);
            show(id('TotalLock'), link.fixed === 'to');
            $id(o.submit).disabled = !(a && b && unit && box.value && !warning);
        }
        function setAxis(unit) {
            axis = unit;
            label(id(K + 'Amount'), text(Math.abs(netOf(axis)), axis));
            label(id(K + 'Unit'), unitName(axis));
            $id(id(K + 'RateField')).style.visibility = axis === S.base ? 'hidden' : '';
            fill();
            P.reset();
        }
        function fill() { P.fixed = 'from'; $id(id(K + 'Input')).value = input(round(Math.abs(netOf(axis)), axis)); }
        function setAccount() {
            const account = accountOf(box.value), list = account ? Object.keys(account.balances) : [];
            options(cur, list.length ? list.map(c => [c, c]) : [['', _('— Önce kasa seçin —')]], list.includes(axis) ? axis : list.includes(S.base) ? S.base : list[0]);
            cur.disabled = list.length < 2;
            setCurrency();
        }
        function setCurrency() {
            label(id('PayUnit'), cur.value || '—');
            $id(id('PayRateField')).style.visibility = cur.value && cur.value !== S.base ? '' : 'hidden';
            P.reset();
        }
        pick.addEventListener('change', () => setAxis(pick.value));
        box.addEventListener('change', setAccount);
        cur.addEventListener('change', setCurrency);
        on(id('FillAll'), 'click', () => { fill(); P.recalc(); });
        on(o.form, 'submit', event => {
            event.preventDefault();
            run($id(o.submit), async () => {
                const body = await act('settle', {...P.data(), supplier_id: S.supplier, direction: o.out ? 'OUT' : 'IN', axis, currency: cur.value,
                    account_id: box.value, note: $id(id('Notes')).value, key: token});
                modal(o.modal).hide();
                await afterBalance(body.receipt);
            });
        });
        return unit => {
            const list = rows();
            if (!list.length) return failure(new Error(o.out ? _('Ödenecek cari borcunuz bulunmuyor.') : _('Tahsil edilecek cari alacağınız bulunmuyor.')));
            if (!S.can.settle) return failure(new Error(_('Bu işlem için yetkiniz yok.')));
            token = key();
            label(id('SupplierName'), current().name);
            label(id('Today'), new Date().toLocaleDateString(window.KP_LOCALE));
            $id(id('Notes')).value = '';
            const start = list.some(([u]) => u === unit) ? unit : list[0][0];
            options(pick, list.map(([u]) => [u, unitName(u)]), start);
            show(id(K + 'Pick'), list.length > 1);
            options(box, [['', _('— Kasa seçin —')], ...accountRows()], '');
            axis = start;
            setAccount();
            setAxis(start);
            return modal(o.modal).show();
        };
    }
    let openPay, openCollect;
    /** Bakiyeyi değiştiren işlemden sonra: sayfa ve açık işlem penceresi yenilenir, sonuç gösterilir. */
    async function afterBalance(receipt) {
        await refresh(false);
        if ($id('wholesaleWorkspaceModal').classList.contains('show')) {
            if (S.draft) S.draft = (await read(receiptUrl(cfg.urls.receipt, S.draft.id))).receipt;
            renderSlip();
        }
        if (receipt) openResult(receipt.id);
    }

    // ═════════════════════════ VİRMAN ═════════════════════════
    let vrmKey = '';
    const vrmBadge = (value, unit) => `<span class="badge ms-2" style="background:rgba(${value < 0 ? '255,180,0' : '61,220,151'},.18);color:${value < 0 ? '#a06800' : '#127a4a'};">${esc(signedText(value, unit))}</span>`;
    function vrmList(id, search, skip, first) {
        const query = lower($id(search).value.trim()), old = $id(id).value;
        options($id(id), [['', first], ...S.suppliers.filter(s => s.id !== skip && lower(`${s.name} ${s.person}`).includes(query)).map(s => [s.id, s.name])], old);
    }
    function vrmSource() {
        vrmList('vrmTarget', 'vrmTargetSearch', $id('vrmSource').value, $id('vrmSource').value ? _('— Hedef toptancı seçin —') : _('— Önce kaynak seçin —'));
        const s = supplierOf($id('vrmSource').value), rows = entries(s && s.nets);
        html('vrmBalancesContainer', rows.map(([u, v], i) => `<div class="vrm-asset-row d-flex flex-wrap align-items-center gap-2 p-2 mb-2 rounded" data-currency="${u}" data-net="${v}">
            <div class="form-check me-1"><input class="form-check-input vrm-asset-check" type="checkbox" id="vrmChk${i}"></div>
            <label for="vrmChk${i}" class="flex-grow-1 mb-0" style="cursor:pointer;min-width:150px;"><span class="fw-bolder text-gray-900">${esc(unitName(u))}</span>${vrmBadge(v, u)}</label>
            <div class="input-group input-group-sm" style="width:190px;"><input type="text" class="form-control vrm-amount" inputmode="decimal" placeholder="0,00" aria-label="${e_('Tutar')}" disabled>
            <button type="button" class="btn btn-light-primary vrm-all" disabled>${e_('Tümü')}</button></div></div>`).join('')
            || `<div class="text-muted fs-8 py-4 text-center">${s ? e_('Bu carinin devredilebilir bakiyesi yok.') : e_('Kaynak cari seçtiğinizde devredilebilir bakiyeler listelenir.')}</div>`);
        $id('vrmHistoryPanel').classList.toggle('d-none', !s);
        if (s) vrmHistory();
        vrmChanged();
    }
    const vrmItems = () => [...document.querySelectorAll('.vrm-asset-row')].filter(r => r.querySelector('.vrm-asset-check').checked)
        .map(r => ({currency: r.dataset.currency, net: Number(r.dataset.net), amount: raw(r.querySelector('.vrm-amount').value)}));
    function vrmChanged() {
        $id('vrmPreviewPanel').classList.add('d-none');
        $id('vrmSubmitBtn').disabled = true;
        const items = vrmItems();
        $id('vrmPreviewBtn').disabled = !($id('vrmSource').value && $id('vrmTarget').value && items.length && items.every(i => Number(i.amount) > 0));
    }
    function vrmPreview() {
        const from = supplierOf($id('vrmSource').value), to = supplierOf($id('vrmTarget').value), items = vrmItems();
        const bad = items.find(i => Number(i.amount) > Math.abs(i.net));
        if (bad) return failure(new Error(_('Tutar mevcut bakiyeyi aşıyor.')));
        const cell = (title, before, after, unit) => `<div class="col-6"><div class="text-muted text-uppercase fs-9 mb-1">${esc(title)}</div>
            <div><span class="text-muted">${e_('Önce')}:</span> <span class="fw-bold">${esc(signedText(before, unit))}</span></div>
            <div><span class="text-muted">${e_('Sonra')}:</span> <span class="fw-bolder text-gray-900">${esc(signedText(after, unit))}</span></div></div>`;
        html('vrmPreviewBody', items.map(i => {
            const move = Math.sign(i.net) * Number(i.amount), target = Number(to.nets[i.currency] || 0);
            return `<div class="p-3 mb-2 rounded" style="background:rgba(94,129,244,.06);border:1px solid rgba(94,129,244,.18);"><div class="d-flex justify-content-between align-items-center mb-2">
                <span class="fw-bolder text-gray-900">${esc(unitName(i.currency))} · ${i.net < 0 ? e_('Borç') : e_('Alacak')}</span><span class="badge" style="background:rgba(94,129,244,.2);color:#3b4fa8;">${esc(text(i.amount, i.currency))}</span></div>
                <div class="row g-2 fs-8">${cell(`${_('Kaynak')}: ${from.name}`, i.net, i.net - move, i.currency)}${cell(`${_('Hedef')}: ${to.name}`, target, target + move, i.currency)}</div></div>`;
        }).join(''));
        $id('vrmPreviewPanel').classList.remove('d-none');
        $id('vrmSubmitBtn').disabled = false;
        return $id('vrmPreviewPanel').scrollIntoView({block: 'nearest', behavior: 'smooth'});
    }
    async function vrmHistory() {
        const source = $id('vrmSource').value;
        try {
            const body = await read(cfg.urls.receipts, {supplier: source, kind: 'VIRMAN'});
            if (source !== $id('vrmSource').value) return;
            html('virmanHistoryBody', body.data.map(r => {
                const out = r.supplier_id === source;
                return `<div class="vrm-hist-row"><span class="text-muted fs-9">${esc(r.at)}</span><span class="badge badge-light-primary">${esc(r.no)}</span>
                    <span class="badge" style="background:rgba(${out ? '255,180,0' : '61,220,151'},.18);color:${out ? '#a06800' : '#127a4a'};">${icon(out ? 'fa-arrow-up-from-bracket' : 'fa-arrow-down-to-bracket')} ${out ? e_('Virman Çıkışı') : e_('Virman Girişi')}</span>
                    <span class="fw-bold text-gray-900">${esc(out ? r.target : r.supplier)}</span>
                    <span>${entries(r.effect).map(([u, v]) => `<span class="badge badge-light me-1">${esc(text(Math.abs(v), u))}</span>`).join('')}</span>
                    <span class="badge ${r.status === 'CANCELED' ? 'badge-light-danger' : 'badge-light-success'}">${r.status === 'CANCELED' ? e_('İptal Edildi') : e_('Aktif')}</span>
                    <button type="button" class="btn btn-sm btn-light py-1 px-2 ms-auto" data-vrm="${r.id}">${icon('fa-eye')} ${e_('Detay')}</button></div>`;
            }).join('') || `<div class="text-muted fs-8 py-3 text-center" style="border:1px dashed #d8e2ef;border-radius:8px;">${e_('Bu cariye ait virman hareketi bulunmuyor.')}</div>`);
        } catch (error) { html('virmanHistoryBody', `<div class="text-danger fs-8 py-3 text-center">${esc(error.message)}</div>`); }
    }
    async function vrmDetail(id) {
        const r = (await read(receiptUrl(cfg.urls.receipt, id))).receipt;
        label('vrmDetailSub', `${r.no} · ${r.at} · ${r.status_label}`);
        const table = (name, balances) => `<div class="col-md-6"><div class="fw-bolder mb-2">${esc(name)}</div>${Object.entries(balances || {}).map(([u, [b, a]]) =>
            `<div class="p-3 mb-2 rounded" style="background:rgba(94,129,244,.06);border:1px solid rgba(94,129,244,.18);"><b>${esc(unitName(u))}</b>
            <div>${e_('Önce')}: ${esc(signedText(Number(b), u))}</div><div>${e_('Sonra')}: <b>${esc(signedText(Number(a), u))}</b></div></div>`).join('')}</div>`;
        html('vrmDetailBody', `<div class="row g-3">${table(`${_('Kaynak')}: ${r.supplier}`, r.meta.balances)}${table(`${_('Hedef')}: ${r.target}`, r.meta.target_balances)}</div>
            ${r.note ? `<div class="mt-3"><span class="text-muted">${e_('Açıklama')}:</span> ${esc(r.note)}</div>` : ''}<div class="mt-2 text-muted">${esc(r.employee)}</div>
            ${r.cancel_reason ? `<div class="mt-2 text-danger">${e_('İptal Sebebi')}: ${esc(r.cancel_reason)}</div>` : ''}`);
        const button = $id('vrmDetailCancelBtn');
        button.classList.toggle('d-none', !S.can.cancel || Boolean(r.blocked));
        button.onclick = () => { modal('virmanDetailModal').hide(); openCancel(r); };
        modal('virmanDetailModal').show();
    }
    function openVirman() {
        vrmKey = key();
        ['vrmSourceSearch', 'vrmTargetSearch', 'vrmDescription'].forEach(id => { $id(id).value = ''; });
        $id('vrmSource').innerHTML = $id('vrmTarget').innerHTML = '';
        vrmList('vrmSource', 'vrmSourceSearch', '', _('— Kaynak toptancı seçin —'));
        $id('vrmSource').value = S.supplier;
        vrmSource();
        modal('virmanModal').show();
    }
    function bindVirman() {
        on('vrmSourceSearch', 'input', () => vrmList('vrmSource', 'vrmSourceSearch', '', _('— Kaynak toptancı seçin —')));
        on('vrmTargetSearch', 'input', () => vrmList('vrmTarget', 'vrmTargetSearch', $id('vrmSource').value, _('— Hedef toptancı seçin —')));
        on('vrmSource', 'change', vrmSource);
        on('vrmTarget', 'change', vrmChanged);
        const box = $id('vrmBalancesContainer');
        box.addEventListener('input', event => {
            const row = event.target.closest('.vrm-asset-row'), check = row && row.querySelector('.vrm-asset-check');
            if (check && event.target === check) {
                row.querySelector('.vrm-amount').disabled = row.querySelector('.vrm-all').disabled = !check.checked;
                row.querySelector('.vrm-amount').value = check.checked ? input(Math.abs(row.dataset.net)) : '';
            }
            vrmChanged();
        });
        box.addEventListener('click', event => {
            const row = event.target.closest('.vrm-all') && event.target.closest('.vrm-asset-row');
            if (row) { row.querySelector('.vrm-amount').value = input(Math.abs(row.dataset.net)); vrmChanged(); }
        });
        on('virmanForm', 'submit', event => event.preventDefault());
        on('vrmPreviewBtn', 'click', vrmPreview);
        on('vrmHistoryRefresh', 'click', vrmHistory);
        on('virmanHistoryBody', 'click', event => { const b = event.target.closest('[data-vrm]'); if (b) run(b, () => vrmDetail(b.dataset.vrm)); });
        on('vrmSubmitBtn', 'click', event => run(event.currentTarget, async () => {
            const body = await act('virman', {supplier_id: $id('vrmSource').value, target_id: $id('vrmTarget').value, key: vrmKey,
                items: vrmItems().map(({currency, amount}) => ({currency, amount})), note: $id('vrmDescription').value});
            modal('virmanModal').hide();
            await refresh(false);
            toast(_('Virman tamamlandı.'));
            return body;
        }));
    }

    // ═════════════════════════ İPTAL, DETAY VE SONUÇ ═════════════════════════
    let cancelling = null;
    function openCancel(r) {
        if (r.blocked) return failure(new Error(r.blocked));
        cancelling = r;
        label('hsdcProcessNo', r.no);
        label('hsdcTarih', r.at);
        label('hsdcSupplierName', r.supplier + (r.target ? ` → ${r.target}` : ''));
        label('hsdcTip', r.kind_label);
        label('hsdcMiktar', listText(r.effect, true) || '—');
        label('hsdcTutar', r.lines.filter(l => l.cash).map(l => `${l.out ? '−' : '+'}${text(l.cash_amount, l.cash_currency)}`).join(' · ') || '—');
        $id('hsdcReason').value = '';
        return modal('hsDebtCancelModal').show();
    }
    const paper = (frame, id) => (frame.dataset.id = id) && fetch(receiptUrl(cfg.urls.print, id), {credentials: 'same-origin'}).then(r => r.text()).then(page => {
        const doc = frame.contentWindow.document;
        doc.open();
        doc.write(page.replace('</head>', '<style>.noprint,.no-print{display:none!important}body{padding:6px 2px}</style></head>'));
        doc.close();
    });
    const printFrame = id => { const w = $id(id).contentWindow; w.focus(); w.print(); };
    const cariRows = r => {
        const pairs = Object.entries((r.meta || {}).balances || {}).map(([u, [b, a]]) => [u, Number(b), Number(a)]);
        Object.entries((r.meta || {}).others || {}).forEach(([u, v]) => pairs.push([u, Number(v), Number(v)]));
        return pairs.sort((x, y) => (y[1] !== y[2]) - (x[1] !== x[2]) || (y[0] === 'HS') - (x[0] === 'HS'));
    };
    const tone = value => (value < 0 ? 'wtd-tone-debt' : value > 0 ? 'wtd-tone-credit' : 'wtd-tone-idle');
    const boundText = l => (l.bound ? `${_('Karşılığı')}: ${text(l.bound.amount, l.bound.currency)} (${_('kur')} ${fmt(l.bound.rate)})` : '');
    /** Verdiğimiz malın kârı; yetki yoksa ya da maliyet bilinmiyorsa boş. */
    const profitText = l => (l.profit ? `${l.profit.estimate ? _('Tahmini kâr') : _('Kâr')}: ${text(l.profit.amount, l.profit.unit)}` : '');
    const stockSign = l => (l.out ? '−' : '+');
    function detailTab(invoice) {
        [['wtdTabReceipt', 'wtdPaneReceipt', !invoice], ['wtdTabInvoice', 'wtdPaneInvoice', invoice]].forEach(([tab, pane, active]) => {
            $id(tab).classList.toggle('is-active', active);
            $id(tab).setAttribute('aria-selected', active);
            $id(pane).classList.toggle('is-active', active);
        });
    }
    function detailInvoice(r) {
        const inv = r.invoice || {state: 'NONE'}, tab = $id('wtdTabInvoice');
        tab.disabled = inv.state !== 'READY';
        tab.title = inv.state === 'NONE' ? _('Bu kayıt türünde fatura kesilmez; fatura yalnız verdiğimiz mal içindir.') : inv.state === 'DENIED' ? _('Fatura için yetkiniz yok.') : '';
        detailTab(false);
        if (tab.disabled) return html('wtdInvoice', '');
        const row = (k, v) => (v ? `<div class="wtd-inv-row"><span>${esc(k)}</span><b>${esc(v)}</b></div>` : '');
        const link = (url, name, title) => `<a class="wtd-inv-link" href="${esc(url)}" target="_blank" rel="noopener">${icon(name)} ${esc(title)}</a>`;
        const info = message => `<div class="wtd-empty" style="padding:.4rem 0">${esc(message)}</div>`;
        let box = inv.documents.map(d => `<div class="wtd-inv-doc">${row(_('Belge'), d.label)}${row(_('Belge No'), d.no)}${row(_('Tarih'), d.at)}${row(_('Durum'), d.status)}${row(_('Tutar'), text(d.total, 'EUR'))}
            ${d.stale ? info(_('Satış iptal edilmiş; faturanın da iptal edilmesi gerekir.')) : ''}${link(d.url, 'fa-arrow-up-right-from-square', _('Belgeyi Aç'))}</div>`).join('');
        if (!inv.documents.length) box += info(_('Bu fiş için henüz fatura düzenlenmemiş.'));
        if (inv.can_draft) box += `<form method="post" action="${esc(cfg.urls.invoiceFromSale)}" target="_blank"><input type="hidden" name="csrfmiddlewaretoken" value="${esc(cfg.csrf)}"><input type="hidden" name="process_no" value="${esc(r.no)}"><button class="wtd-inv-link">${icon('fa-file-signature')} ${e_('Fatura Hazırla')}</button></form>`;
        if (inv.unpriced) box += info(_('Fişte hasla fiyatlanmış satır var; para tutarı olmadığı için fatura otomatik hazırlanamaz. Tutarı serbest faturada siz yazın.')) + link(cfg.urls.invoiceNew, 'fa-file-circle-plus', _('Serbest Fatura'));
        return html('wtdInvoice', box);
    }
    async function openDetail(id) {
        const r = (await run(null, () => read(receiptUrl(cfg.urls.receipt, id))) || {}).receipt;
        if (!r) return;
        S.detail = r;
        const s = supplierOf(r.supplier_id) || {}, group = GROUPS[r.group][0];
        label('wtdSub', `${_('Fiş')} ${r.no}  •  ${r.kind === 'GOODS' ? group : r.kind_label}  •  ${r.at}`);
        label('wtdPartyName', r.supplier + (r.target ? ` → ${r.target}` : ''));
        show('wtdPartyPill', s.active);
        html('wtdPartyMeta', [[_('Yetkili'), s.person], [_('Telefon'), s.phone]].filter(([, v]) => v).map(([k, v]) => `<span><b>${esc(k)}:</b> ${esc(v)}</span>`).join(''));
        html('wtdStatus', `${icon(r.status === 'CANCELED' ? 'fa-ban' : 'fa-circle-check')}${esc(r.status_label)}`);
        const cell = (k, v, d, cls) => `<div class="wtd-cari-cell"><span class="wtd-k">${esc(k)}</span><span class="wtd-cari-v ${cls}">${esc(v)}</span><span class="wtd-cari-d ${cls}">${esc(d)}</span></div>`;
        const way = v => (v < 0 ? _('Borçluyuz') : v > 0 ? _('Alacaklıyız') : _('Dengede')), arrow = '<i class="fa-solid fa-chevron-right wtd-cari-arrow"></i>';
        html('wtdCari', cariRows(r).map(([u, b, a], i) => `<div class="wtd-cari-row ${i ? 'is-sub' : ''}">${cell(_('Fiş Öncesi Cari'), text(Math.abs(b), u), way(b), tone(b))}${arrow}
            ${cell(_('Bu İşlemin Etkisi'), a === b ? text(0, u) : `${plusMinus(a - b, u)} ${unitName(u)}`, a === b ? _('Cari değişmedi') : a > b ? (b < 0 ? _('Borç Azaldı') : _('Alacak Arttı')) : (b > 0 ? _('Alacak Azaldı') : _('Borç Arttı')), tone(a - b))}${arrow}
            ${cell(_('Fiş Sonrası Cari'), text(Math.abs(a), u), way(a), tone(a))}</div>`).join(''));
        const meta = (name, k, v) => (v ? `<div class="wtd-meta-cell">${icon(name)}<div style="min-width:0"><span class="wtd-k">${esc(k)}</span><span class="wtd-v" title="${esc(v)}">${esc(v)}</span></div></div>` : '');
        html('wtdMeta', meta('fa-tag', _('İşlem Türü'), r.kind === 'GOODS' ? group : r.kind_label) + meta('fa-file-lines', _('Fiş No'), r.no) + meta('fa-calendar-days', _('Tarih / Saat'), r.at)
            + meta('fa-calendar-check', _('Fiş Tarihi'), r.slip_date) + meta('fa-user', _('İşlemi Yapan'), r.employee) + meta('fa-clock-rotate-left', _('İptal'), r.canceled_at));
        const goods = r.lines.filter(l => !l.cash), table = (heads, rows) => `<div class="wtd-scroll"><table class="wtd-tbl"><thead><tr>${heads.map(([t, c]) => `<th class="${c}">${esc(t)}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table></div>`;
        const half = (list, out) => (list.length ? table([[_('Ürün'), ''], [_('Milyem'), 'r'], [_('Miktar'), 'r'], [_('Birim'), ''], [_('Birim Fiyat'), 'r'], [_('Toplam'), 'r']], list.map(l => {
            const [quantity, unit] = quantityOf(l), size = isPiece(l) ? l.piece : Number(l.gram);
            return `<tr><td>${esc(l.name)}${[l.barcode, l.note, boundText(l), profitText(l), l.canceled ? _('İptal') : ''].filter(Boolean).map(t => `<div style="opacity:.7;font-size:.85em">${esc(t)}</div>`).join('')}</td><td class="r">${Number(l.mileage) ? fmt(l.mileage) : '—'}</td>
                <td class="r">${esc(quantity)}</td><td>${esc(unit)}</td><td class="r">${size ? fmt(Math.abs(l.effect) / size, l.effect_unit) : '—'}</td><td class="r strong ${out ? 'wtd-tone-credit' : 'wtd-tone-debt'}">${esc(text(Math.abs(l.effect), l.effect_unit))}</td></tr>`;
        }).join('')) + `<div class="wtd-tfoot ${out ? 'is-give' : 'is-recv'}"><span class="lbl">${out ? e_('Toplam Verilen') : e_('Toplam Alınan')}</span><span class="val">${esc(listText(total(list, l => [l.effect_unit, Math.abs(l.effect)])))}</span></div>`
            : `<div class="wtd-empty">${out ? e_('Bu işlemde verdiğimiz kalem yok.') : e_('Bu işlemde aldığımız kalem yok.')}</div>`);
        html('wtdRecv', half(goods.filter(l => !l.out), false));
        html('wtdGive', half(goods.filter(l => l.out), true));
        const cash = r.lines.filter(l => l.cash);
        show('wtdPaySec', cash.length || r.meta.exchange);
        html('wtdPay', cash.length ? table([[_('Kasa'), ''], [_('Tutar'), 'r'], [_('Cari Etkisi'), 'r']], cash.map(l => `<tr><td>${esc(l.name)}<div style="opacity:.7;font-size:.85em">${esc(l.label)}</div></td>
            <td class="r">${l.out ? '−' : '+'}${esc(text(l.cash_amount, l.cash_currency))}</td><td class="r strong">${esc(plusMinus(l.effect, l.effect_unit))} ${esc(unitName(l.effect_unit))}</td></tr>`).join(''))
            : r.meta.exchange ? table([[_('Çevrilen'), ''], [_('Karşılığı'), 'r'], [_('Kur'), 'r']], `<tr><td>${esc(text(r.meta.exchange.from_amount, r.meta.exchange.from))}</td><td class="r">${esc(text(r.meta.exchange.to_amount, r.meta.exchange.to))}</td><td class="r">${fmt(r.meta.exchange.rate)}</td></tr>`) : '');
        show('wtdStockSec', goods.length);
        html('wtdStock', table([[_('Ürün'), ''], [_('Değişim'), 'r'], [_('Birim'), '']], goods.map(l => { const [q, u] = quantityOf(l); return `<tr><td>${esc(l.name)}</td><td class="r"><span class="wtd-chg ${l.out ? 'is-out' : 'is-in'}">${stockSign(l)}${esc(q)}</span></td><td>${esc(u)}</td></tr>`; }).join('')));
        const states = {active: _('Geçerli'), replaced: _('Düzeltildi'), cleared: _('Çözüldü')};
        show('wtdBindSec', r.bindings.length);
        html('wtdBind', r.bindings.length ? table([[_('Ürün'), ''], [_('Durum'), ''], [_('Bağlanan HAS'), 'r'], [_('Kur'), 'r'], [_('Tutar'), 'r']], r.bindings.map(b => `<tr style="${b.state === 'active' ? '' : 'opacity:.65'}">
            <td>${esc(b.name)}<div style="opacity:.7;font-size:.85em">${esc(b.at)} · ${esc(b.by)}</div></td><td>${esc(states[b.state])}<div style="opacity:.7;font-size:.85em">Rev. ${b.number}</div></td>
            <td class="r">${b.currency ? fmt(b.hs, 'HS') : '—'}</td><td class="r">${b.currency ? fmt(b.rate) : '—'}</td><td class="r strong">${b.currency ? esc(text(b.amount, b.currency)) : '—'}</td></tr>`).join('')) : '');
        const note = [r.note, r.cancel_reason && `${_('İptal Sebebi')}: ${r.cancel_reason}`].filter(Boolean).join(' · ');
        show('wtdNoteBox', note);
        label('wtdNote', note);
        show('wtdBtnUndo', S.can.cancel && !r.blocked && r.status !== 'DRAFT');
        html('wtdAudit', `${icon('fa-lock')} ${e_('Bu işlem {at} tarihinde {who} tarafından oluşturuldu.', {at: r.at, who: r.employee || '—'})}`);
        detailInvoice(r);
        $id('wtdBackdrop').classList.add('is-open');
        paper($id('wtdPaper'), r.id);
    }
    async function openResult(id) {
        const r = (await run(null, () => read(receiptUrl(cfg.urls.receipt, id))) || {}).receipt;
        if (!r) return;
        S.result = r;
        const meta = (name, k, v, cls = '') => `<div class="wstr-meta-cell">${icon(name)}<div style="min-width:0"><span class="wstr-k">${esc(k)}</span><span class="wstr-v ${cls}" title="${esc(v)}">${esc(v)}</span></div></div>`;
        html('wstrMeta', meta('fa-cart-shopping', _('İşlem Türü'), r.kind === 'GOODS' ? GROUPS[r.group][0] : r.kind_label) + meta('fa-file-lines', _('Fiş No'), r.no, 'green')
            + meta('fa-calendar-days', _('Tarih / Saat'), r.at) + meta('fa-user', _('Tedarikçi'), r.supplier));
        const pairs = cariRows(r).filter(([, b, a]) => a !== b), step = (k, v) => `<div class="wstr-cari-step"><span class="wstr-k">${esc(k)}</span><div class="wstr-cari-v">${esc(v || '—')}</div></div>`;
        const arrow = '<i class="fa-solid fa-chevron-right wstr-cari-arrow"></i>';
        html('wstrCari', step(_('Fiş Öncesi Cari'), pairs.map(([u, b]) => signedText(b, u)).join(' · ')) + arrow
            + step(_('Bu İşlemin Etkisi'), listText(r.effect, true)) + arrow + step(_('Fiş Sonrası Cari'), pairs.map(([u, , a]) => signedText(a, u)).join(' · ')));
        const goods = r.lines.filter(l => !l.cash), cash = r.lines.filter(l => l.cash), sum = f => goods.reduce((n, l) => n + Number(f(l)), 0);
        const card = (cls, name, k, v) => `<div class="wstr-card"><div class="wstr-card-ico ${cls}">${icon(name)}</div><div class="wstr-card-b"><div class="wstr-k">${esc(k)}</div><div class="wstr-card-v ${cls === 'gram' || cls === 'labor' ? '' : cls}">${esc(v)}</div></div></div>`;
        html('wstrCards', card('gram', 'fa-weight-hanging', _('Toplam Gram'), `${fmt(sum(l => l.gram), 'HS')} ${_('gr')}`) + card('has', 'fa-gem', _('Toplam HAS'), text(sum(l => l.hs), 'HS'))
            + card('labor', 'fa-screwdriver-wrench', _('İşçilik'), sum(l => l.labor_hs) ? text(sum(l => l.labor_hs), 'HS') : '—')
            + card('money', 'fa-wallet', _('İşlem Tutarı'), listText(total(cash, l => [l.cash_currency, l.cash_amount])) || '—'));
        label('wstrItemsTitle', `${_('Ürün Kalemleri')} (${goods.length})`);
        const table = (heads, rows) => `<table class="wstr-tbl"><thead><tr>${heads.map((t, i) => `<th class="${i ? 'num' : ''}">${esc(t)}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table>`;
        html('wstrItems', goods.length ? table([_('Ürün / Açıklama'), _('Miktar'), _('Milyem'), _('Has'), _('Stok'), _('Toplam')], goods.map(l => { const q = quantityOf(l).join(' '); return `<tr><td>${esc(l.name)}${[l.barcode, l.note, boundText(l)].filter(Boolean).map(t => `<span class="wstr-sm">${esc(t)}</span>`).join('')}</td>
            <td class="num">${esc(q)}</td><td class="num">${Number(l.mileage) ? fmt(l.mileage) : '—'}</td><td class="num">${fmt(l.hs, 'HS')}</td><td class="num"><span class="wstr-chip ${l.out ? 'out' : 'in'}">${stockSign(l)}${esc(q)}</span></td><td class="num">${esc(text(Math.abs(l.effect), l.effect_unit))}</td></tr>`; }).join(''))
            : `<div class="wstr-empty">${e_('Kalem yok.')}</div>`);
        html('wstrPayments', cash.length ? table([_('Kasa'), _('Cari Etkisi')], cash.map(l => `<tr><td>${esc(l.label)}</td><td class="num">${esc(plusMinus(l.effect, l.effect_unit))} ${esc(unitName(l.effect_unit))}</td></tr>`).join(''))
            : `<div class="wstr-empty">${e_('Bu fişte ödeme kaydı yok (cariye işlendi).')}</div>`);
        html('wstrCashbox', cash.length ? table([_('Kasa'), _('Tutar')], cash.map(l => `<tr><td>${esc(l.name)}</td><td class="num ${l.out ? 'wstr-neg' : 'wstr-pos'}">${l.out ? '−' : '+'}${esc(text(l.cash_amount, l.cash_currency))}</td></tr>`).join(''))
            : `<div class="wstr-empty">${e_('Bu fiş kasaya hareket yazmadı.')}</div>`);
        show('wstrBtnUndo', S.can.cancel && !r.blocked);
        $id('wstrBackdrop').classList.add('is-open');
        paper($id('wstrPaper'), r.id);
    }
    function bindResults() {
        const closeAll = () => ['wtdBackdrop', 'wstrBackdrop'].forEach(id => $id(id).classList.remove('is-open'));
        ['wtdBtnX', 'wtdBtnClose', 'wstrBtnX', 'wstrBtnClose'].forEach(id => on(id, 'click', closeAll));
        ['wtdBackdrop', 'wstrBackdrop'].forEach(id => on(id, 'click', event => { if (event.target.id === id) closeAll(); }));
        document.addEventListener('keydown', event => { if (event.key === 'Escape' && document.querySelector('.wtd-backdrop.is-open,.wstr-backdrop.is-open')) { event.stopPropagation(); closeAll(); } }, true);
        on('wtdTabReceipt', 'click', () => detailTab(false));
        on('wtdTabInvoice', 'click', () => detailTab(true));
        on('wtdBtnPrint', 'click', () => printFrame('wtdPaper'));
        on('wtdBtnPrint80', 'click', () => window.open(`${receiptUrl(cfg.urls.print, $id('wtdPaper').dataset.id)}?w=80`, '_blank', 'noopener'));
        on('wstrBtnPrint', 'click', () => printFrame('wstrPaper'));
        on('wstrBtnWa', 'click', () => window.open(S.result.whatsapp, '_blank', 'noopener'));
        const again = async r => {
            closeAll();
            if (r.supplier_id && r.supplier_id !== S.supplier) { await selectSupplier(r.supplier_id); fillSuppliers(); }
            openWorkspace('mal-aldik');
        };
        on('wtdBtnNew', 'click', () => again(S.detail));
        on('wstrBtnNew', 'click', () => again(S.result));
        on('wtdBtnUndo', 'click', () => { closeAll(); openCancel(S.detail); });
        on('wstrBtnUndo', 'click', () => { closeAll(); openCancel(S.result); });
        on('hsDebtCancelForm', 'submit', event => {
            event.preventDefault();
            run($id('btnHsDebtCancelSubmit'), async () => {
                await act('cancel', {receipt_id: cancelling.id, reason: $id('hsdcReason').value});
                modal('hsDebtCancelModal').hide();
                if (S.last && S.last.id === cancelling.id) S.last = null;
                await afterBalance();
                if (cancelling.kind === 'VIRMAN' && $id('virmanModal').classList.contains('show')) vrmSource();
                toast(_('Fiş iptal edildi.'));
            });
        });
    }

    // ═════════════════════════ İŞLEM PENCERESİ ═════════════════════════
    const CATS = {
        'mal-aldik': [['BRACELET', _('Bilezik')], ['PLAIN', _('Barkodsuz Ürünler')], ['COIN', _('Ziynet')], ['FX', _('Döviz')], ['SCRAPIN', _('Hurda Alımı')]],
        'mal-verdik': [['BRACELET', _('Bilezik')], ['PLAIN', _('Barkodsuz Ürünler')], ['COIN', _('Ziynet')], ['SCRAP', _('Hurda Havuzları')], ['BARCODED', _('Barkodlu Ürünler')], ['RETURN', _('Tedarikçiye İade')]],
    };
    const lines = () => (S.draft ? S.draft.lines : []);
    const buying = () => S.op !== 'mal-verdik';
    async function openWorkspace(op) {
        if (!current()) return;
        S.draft = S.last = null;
        const waiting = S.drafts.filter(d => d.supplier_id === S.supplier);
        for (const d of waiting) {
            const body = await run(null, () => read(receiptUrl(cfg.urls.receipt, d.id)));
            if (!body) return;
            const r = body.receipt;
            if (r.lines.length) {
                const choice = await askDraft(r, waiting.length);
                if (choice.isDismissed) return;
                if (choice.isDenied) { if (!await run(null, () => act('discard', {receipt_id: r.id}))) return; continue; }
            }
            S.draft = r;
            break;
        }
        startSlip(op);
        modal('wholesaleWorkspaceModal').show();
    }
    const askDraft = (r, n) => Swal.fire({
        html: `<div class="kp-md-content"><div class="kp-md-halo"><div class="kp-md-icon">${icon('fa-file-circle-exclamation')}</div></div><div class="kp-md-eyebrow">${e_('Toptan · Taslak Fiş')}</div>
            <h2 class="kp-md-title">${e_('Tamamlanmamış fişiniz var')}</h2><p class="kp-md-lead">${e_('Bu fişteki satırlar henüz tamamlanmadı. Kaldığınız yerden devam edebilir ya da taslağı iptal edip yeni fiş açabilirsiniz.')}</p>
            <div class="kp-md-card">${[[_('Fiş No'), r.no], [_('Tedarikçi'), r.supplier], [_('Kalem'), r.lines.length], [_('Net Etki'), listText(r.effect, true) || '—'], [_('Tarih'), r.at], ...(n > 1 ? [[_('Açık Taslaklar'), n]] : [])]
            .map(([k, v]) => `<div class="kp-md-line"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('')}</div></div>`,
        showDenyButton: true, showCancelButton: true, confirmButtonText: _('Fişe Devam Et'), denyButtonText: _('Taslağı İptal Et ve Yeni Fiş Aç'), cancelButtonText: _('Vazgeç'),
        buttonsStyling: false, customClass: {popup: 'ws-root kp-masak-dialog kp-masak-dialog--stack', confirmButton: 'kp-md-btn kp-md-btn--primary', denyButton: 'kp-md-btn kp-md-btn--danger-soft', cancelButton: 'kp-md-btn kp-md-btn--ghost'}});
    function startSlip(op) {
        S.stage = [];
        S.product = S.bindLine = null;
        $id('wsFisDate').max = today();
        $id('wsFisDate').value = S.draft && S.draft.slip_date ? S.draft.slip_date.split('.').reverse().join('-') : today();
        document.querySelectorAll('#wholesaleWorkspaceModal details').forEach(d => { d.open = false; });
        $id('productToptanSearch').value = '';
        renderStage();
        setOp(op || S.op);
        renderSlip();
    }
    const draftId = async () => {
        if (!S.draft) {
            const date = $id('wsFisDate').value;
            S.last = null;
            S.draft = (await act('open', {supplier_id: S.supplier, ...(date && date !== today() ? {date} : {})})).receipt;
        }
        return S.draft.id;
    };
    /** Fişe satır ekleyen istek; yanıt yeni fiş durumudur. */
    const addLine = (button, name, data) => run(button, async () => {
        const body = await act(name, {...data, receipt_id: await draftId()});
        S.draft = body.receipt;
        renderSlip();
        return body;
    }, _('Satır eklenemedi'));

    function setOp(op) {
        S.op = op;
        const box = $id('wholesaleWorkspaceModal'), [title, , name, sub] = OPS[op], goods = Boolean(CATS[op]);
        box.dataset.op = op;
        document.querySelectorAll('.ws-optype-btn').forEach(b => b.classList.toggle('active', b.dataset.optype === op));
        label('wsStepHeadBadge', Object.keys(OPS).indexOf(op) + 1);
        label('wsStepHeadTitle', title);
        label('wsStepHeadSub', sub);
        html('wsStepHeadIcon', icon(name));
        show('wsLeftProductsWrap', goods, 'grid');
        show('wsOpHurdaPanel', op === 'hurda-bilezik');
        show('wsOpCashPanel', op === 'nakit-doviz');
        show('wsOpBindPanel', op === 'cari-islemler');
        show('wsHurdaStageWrap', op === 'hurda-bilezik');
        if (goods) {
            html('categoryToptanList', CATS[op].map(([c, t]) => `<li class="category-item" data-cat="${c}" tabindex="0" role="button">${c === 'SCRAPIN' ? '<i class="fa-solid fa-recycle me-1 text-warning"></i>' : ''}${esc(t)}</li>`).join(''));
            setCat(CATS[op][0][0]);
        } else { ['wsLeftFormTitle', 'wsLeftFormHint', 'wsLeftPanelMount', 'wsCustomerScrapPoolEntry', 'wsSupplierScrapEntry'].forEach(id => show(id, false)); }
        if (op === 'nakit-doviz') setupCash();
        if (op === 'cari-islemler') setupBind();
        if (op === 'hurda-bilezik') stageCalc();
        renderImpact();
    }

    // ── Ürün seçimi ──
    let productTicket = 0;
    function setCat(cat) {
        S.cat = cat;
        document.querySelectorAll('#categoryToptanList .category-item').forEach(li => li.classList.toggle('selected', li.dataset.cat === cat));
        show('wsProductMount', cat !== 'SCRAPIN');
        show('wsSupplierScrapEntry', cat === 'SCRAPIN');
        show('wsCustomerScrapPoolEntry', false);
        const form = !['SCRAPIN', 'SCRAP', 'FX'].includes(cat);
        ['wsLeftFormTitle', 'wsLeftFormHint', 'wsLeftPanelMount'].forEach(id => show(id, form));
        document.querySelector('label[for=wsOnlyInStock]').style.display = ['FX', 'RETURN', 'SCRAP'].includes(cat) ? 'none' : '';
        S.products = [];
        html('productToptanList', '');
        show('wsProductFilterEmpty', false);
        selectProduct(null);
        if (cat === 'SCRAPIN') scrapIn();
        else loadProducts();
    }
    async function loadProducts() {
        const mine = ++productTicket, q = $id('productToptanSearch').value.trim();
        if (S.cat === 'FX') return renderProducts(units(false).map(([u]) => ({id: u, name: u, fx: true})).filter(p => lower(p.name).includes(lower(q))));
        try {
            const query = {q, direction: buying() ? 'IN' : 'OUT', group: S.cat, ...($id('wsOnlyInStock').checked || S.cat === 'SCRAP' ? {stock: '1'} : {})};
            const body = S.cat === 'RETURN' ? await read(cfg.urls.returnable, {supplier: S.supplier, q}) : await read(cfg.urls.products, query);
            if (mine !== productTicket) return null;
            renderProducts(body.data);
            // Barkod okutulunca ürün doğrudan seçilir.
            if (body.exact) selectProduct(body.data[0]);
        } catch (error) { if (mine === productTicket) html('productToptanList', `<li class="ws-filter-empty">${esc(error.message)}</li>`); }
        return null;
    }
    function stockText(p) {
        if (p.fx) return `${_('Kasa')}: ${fmt(S.accounts.reduce((n, a) => n + Number(a.balances[p.id] || 0), 0), p.id)}`;
        if (S.cat === 'RETURN') return `${_('Kalan')}: ${fmt(p.left)} ${p.unit === 'g' ? _('gr') : _('adet')} · ${p.at}`;
        return `${_('Stok')}: ${p.mode === 'GRAM' ? `${fmt(p.stock_gram, 'HS')} ${_('gr')}` : `${p.stock_piece} ${_('adet')}`}${p.barcode ? ` · ${p.barcode}` : ''}`;
    }
    function renderProducts(rows) {
        S.products = rows;
        show('wsProductFilterEmpty', !rows.length);
        html('productToptanList', rows.map(p => `<li class="product-item" data-id="${p.id}" tabindex="0" role="button"><span class="product-name">${esc(p.name)}</span><span class="stock-info">${esc(stockText(p))}</span></li>`).join(''));
    }
    function selectProduct(p) {
        if (p && p.fx) { S.cashCurrency = p.id; return setOp('nakit-doviz'); }
        S.product = p;
        document.querySelectorAll('#productToptanList .product-item').forEach(li => li.classList.toggle('selected', Boolean(p) && li.dataset.id === p.id));
        if (S.cat === 'SCRAP') {
            show('wsCustomerScrapPoolEntry', p);
            if (p) {
                label('wsCsPoolSelLabel', p.name);
                $id('wsCsPoolGram').value = '';
                $id('wsCsPoolMileage').value = input(p.mileage);
                label('wsCsPoolMeta', stockText(p));
                poolCalc();
                $id('wsCsPoolGram').focus();
            }
            return renderImpact();
        }
        $id('wsSelectedProductCard').classList.toggle('has-product', Boolean(p));
        html('toptan_title', p ? esc(p.name) : `${icon('fa-circle-arrow-up')} ${e_('Önce ürün seçin')}`);
        label('wsSpcMeta', p ? stockText(p) : '');
        $id('btnComplete').disabled = !p;
        ['qty', 'weight', 'product_mileage', 'price_hs', 'total_has', 'workmanship_quantity', 'workmanship_unit_value', 'metal_has_preview', 'workmanship_total_hs', 'line_price', 'line_note'].forEach(id => { $id(id).value = ''; });
        const gram = p && (S.cat === 'RETURN' ? p.unit === 'g' : p.mode === 'GRAM');
        if (p && S.cat !== 'RETURN') {
            $id('qty').value = p.mode === 'GRAM' ? '' : '1';
            $id('qty').readOnly = Boolean(p.barcode);
            $id('product_mileage').value = input(p.mileage);
            $id('price_hs').value = input(p.unit_hs);
            options($id('price_currency'), units(p.mode !== 'PRICED'), p.mode === 'PRICED' ? S.base : 'HS');
        } else {
            $id('qty').readOnly = false;
            options($id('price_currency'), units());
        }
        setRowType(gram ? 'gram' : 'piece');
        if (p) $id(gram ? 'weight' : 'qty').focus({preventScroll: false});
        return null;
    }
    const grp = (id, visible) => $id(id).classList.toggle('d-none', !visible);
    function setRowType(type) {
        S.rowType = type;
        const p = S.product, back = S.cat === 'RETURN', gram = p && !back && p.mode === 'GRAM', labor = type === 'workmanship', priced = p && p.mode === 'PRICED';
        document.querySelectorAll('.ws-row-type-btn').forEach(b => {
            b.classList.toggle('active', b.dataset.rowType === type);
            b.disabled = Boolean(p) && (b.dataset.rowType === 'piece' ? (back ? p.unit === 'g' : gram) : back ? p.unit !== 'g' || b.dataset.rowType === 'workmanship' : !gram);
        });
        grp('grpQty', type === 'piece');
        grp('grpWeight', type !== 'piece');
        grp('grpMileage', type !== 'piece' && !back);
        grp('grpUnitHas', type === 'piece' && !back && !priced);
        grp('grpTotalHas', !back && !priced);
        ['grpWmHint', 'grpWmType', 'grpWmUnit', 'grpMetalHas', 'grpWmHas'].forEach(id => grp(id, labor));
        grp('grpWmQty', labor && $id('workmanship_type').value !== 'MILEAGE');
        grp('grpPriceCur', !back);
        $id('total_has').readOnly = type !== 'piece';
        rowCalc();
    }
    const moneyPrice = () => S.cat !== 'RETURN' && $id('price_currency').value !== 'HS';
    /** Satır formu → has değeri; ekrandaki hesap alanlarını da doldurur. */
    function rowCalc(source) {
        const p = S.product, type = S.rowType, out = {has: 0, labor: 0, laborMileage: 0, line: ''};
        grp('grpPrice', moneyPrice());
        if (type === 'piece') {
            const quantity = numOf('qty');
            if (source === 'total_has' && quantity) $id('price_hs').value = input(trim(numOf('total_has') / quantity, 6));
            out.has = quantity * numOf('price_hs');
            if (source !== 'total_has') $id('total_has').value = out.has ? input(round(out.has, 'HS')) : '';
            if (quantity && out.has) out.line = `${fmt(quantity)} ${_('adet')} × ${fmt(numOf('price_hs'))} = ${text(out.has, 'HS')}`;
        } else {
            const gram = numOf('weight'), mileage = numOf('product_mileage'), metal = gram * mileage / 1000;
            if (type === 'workmanship') {
                const kind = $id('workmanship_type').value, unit = numOf('workmanship_unit_value'), size = kind.endsWith('GRAM') ? gram : numOf('workmanship_quantity');
                grp('grpWmQty', kind.endsWith('PIECE'));
                if (kind === 'MILEAGE') { out.laborMileage = unit; out.labor = gram * unit / 1000; } else {
                    out.labor = size * unit;
                    if (kind.startsWith('TL')) out.labor = baseRate('HS') ? out.labor / baseRate('HS') : 0;
                }
                $id('metal_has_preview').value = input(round(metal, 'HS'));
                $id('workmanship_total_hs').value = input(round(out.labor, 'HS'));
            }
            out.has = metal + out.labor;
            $id('total_has').value = out.has ? input(round(out.has, 'HS')) : '';
            if (gram && out.has) out.line = `${fmt(gram, 'HS')} ${_('gr')} × ${fmt(mileage)} / 1000${out.labor ? ` + ${fmt(out.labor, 'HS')}` : ''} = ${text(out.has, 'HS')}`;
        }
        if (p && S.cat === 'RETURN') out.line = _('İade, alıştaki has ve fiyat oranıyla yazılır.');
        else if (moneyPrice() && numOf('line_price')) out.line = `${_('Cariye işlenecek')}: ${text(numOf('line_price'), $id('price_currency').value)}`;
        label('wsRowCalcLine', out.line);
        show('wsRowCalcLine', out.line);
        renderImpact();
        return out;
    }
    async function addRow() {
        const p = S.product, button = $id('btnComplete');
        if (!p) return failure(new Error(_('Önce ürün seçin')));
        const calc = rowCalc(), quantity = S.rowType === 'piece' ? rawOf('qty') : rawOf('weight');
        if (!Number(quantity)) return failure(new Error(S.rowType === 'piece' ? _('Adet girin.') : _('Gram girin.')));
        const note = $id('line_note').value;
        const done = S.cat === 'RETURN' ? await addLine(button, 'return', {origin_id: p.id, quantity, note}) : await addLine(button, 'goods', {
            product_id: p.id, direction: buying() ? 'IN' : 'OUT', piece: S.rowType === 'piece' ? quantity : '', gram: S.rowType === 'piece' ? '' : quantity,
            mileage: rawOf('product_mileage'), unit_hs: rawOf('price_hs'), labor_mileage: String(calc.laborMileage), labor_hs: calc.laborMileage ? '0' : calc.labor.toFixed(3),
            price_currency: $id('price_currency').value || 'HS', price: moneyPrice() ? rawOf('line_price') : '', note});
        if (done) { selectProduct(null); loadProducts(); }
        return null;
    }
    // Hurda havuzundan satış
    const poolCalc = () => { $id('wsCsPoolHas').value = input(round(numOf('wsCsPoolGram') * numOf('wsCsPoolMileage') / 1000, 'HS')); };
    async function addPoolRow() {
        const done = await addLine($id('wsCsPoolAddBtn'), 'goods', {product_id: S.product.id, direction: 'OUT', gram: rawOf('wsCsPoolGram'), mileage: rawOf('wsCsPoolMileage'), price_currency: 'HS'});
        if (done) { selectProduct(null); loadProducts(); }
    }
    // Toptancıdan hurda alımı
    function scrapIn() {
        const box = $id('wsSsKarat');
        if (!box.value) box.selectedIndex = 0;
        $id('wsSsMileage').value = input(box.selectedOptions[0].dataset.mil);
        ['wsSsGram', 'wsSsAmount', 'wsSsHas'].forEach(id => { $id(id).value = ''; });
    }
    async function addScrap() {
        const amount = rawOf('wsSsAmount');
        const done = await addLine($id('wsSsAddBtn'), 'pool', {pool: 'SCRAP', name: $id('wsSsKarat').value, gram: rawOf('wsSsGram'), mileage: rawOf('wsSsMileage'), labor_mileage: '0', piece: 1,
            entry_mode: 'GRAM', labor_hs: '0', price_currency: amount ? S.base : 'HS', price: amount});
        if (done) scrapIn();
    }

    // ── Ürün / bilezik: hazırlanan kalemler ──
    const stageKind = () => $id('ue_entry_type').value;
    function stageItem() {
        const scrap = stageKind() === 'hurda', p = scrap ? 'ue_scrap_' : 'ue_bracelet_', mileage = numOf(p + 'mileage'), karat = $id(scrap ? 'ue_scrap_name' : 'ue_bracelet_rate').selectedOptions[0];
        const item = {pool: scrap ? 'SCRAP' : 'BRACELET', name: scrap ? $id('ue_scrap_name').value : $id('ue_bracelet_name').value.trim(), karat: karat && karat.value ? karat.textContent.trim() : '',
            mileage, labor_mileage: numOf(p + 'iscilik'), piece: 1, entry_mode: 'GRAM', gram: numOf(p + 'gram'), total: numOf(p + 'gram'), labor_hs: 0, note: $id(p + 'item_note').value};
        if (scrap && $id('ue_scrap_qty_toggle').checked) {
            const whole = $id('ue_gram_mode_total').checked;
            item.piece = Math.trunc(numOf('ue_scrap_qty_count'));
            item.entry_mode = whole ? 'GRAM' : 'PIECE';
            item.gram = whole ? numOf('ue_scrap_total_gram') : numOf('ue_scrap_unit_gram');
            item.total = whole ? item.gram : item.gram * item.piece;
            item.labor_mileage = 0;
            item.labor_hs = item.piece * numOf('ue_scrap_qty_wm_unit');
            item.note = [item.piece ? `${item.piece} ${_('adet')} × ${fmt(whole ? item.total / item.piece : item.gram, 'HS')} ${_('gr')}` : '', item.note].filter(Boolean).join(' · ');
        } else if (!scrap && $id('ue_bracelet_wm_toggle').checked) {
            item.labor_mileage = 0;
            item.labor_hs = numOf('ue_bracelet_wm_qty') * numOf('ue_bracelet_wm_unit');
        }
        item.metal = item.total * mileage / 1000;
        item.labor = item.labor_hs + item.total * item.labor_mileage / 1000;
        item.has = item.metal + item.labor;
        return item;
    }
    function stageCalc() {
        const scrap = stageKind() === 'hurda', pieces = scrap && $id('ue_scrap_qty_toggle').checked, wm = !scrap && $id('ue_bracelet_wm_toggle').checked, whole = $id('ue_gram_mode_total').checked;
        document.querySelectorAll('#ueTypeSeg .ws-seg-btn').forEach(b => { const active = b.dataset.ueType === stageKind(); b.classList.toggle('is-active', active); b.setAttribute('aria-pressed', active); });
        grp('ue_scrap_fields', scrap); grp('ue_bracelet_fields', !scrap); grp('ue_scrap_note_wrap', scrap); grp('ue_bracelet_note_wrap', !scrap);
        grp('ue_scrap_qty_fields', pieces); grp('ue_bracelet_wm_fields', wm);
        grp('ue_scrap_unit_gram_wrap', !whole); grp('ue_scrap_total_gram_wrap', whole); grp('ue_scrap_avg_gram_wrap', whole);
        $id('ue_scrap_gram').disabled = $id('ue_scrap_iscilik').disabled = pieces;
        $id('ue_bracelet_iscilik').disabled = wm;
        const item = stageItem();
        $id('ue_scrap_avg_gram').value = item.piece && whole ? input(round(item.total / item.piece, 'HS')) : '—';
        $id('ue_scrap_qty_metal').value = $id('ue_bracelet_wm_metal').value = input(round(item.metal, 'HS'));
        $id('ue_scrap_qty_isc').value = $id('ue_bracelet_wm_total_isc').value = input(round(item.labor, 'HS'));
        label('ue_calc_has', fmt(item.has, 'HS'));
        label('ueCalcExpr', item.has ? `${fmt(item.total, 'HS')} ${_('gr')} × ${fmt(item.mileage)} / 1000${item.labor ? ` + ${fmt(item.labor, 'HS')}` : ''}` : _('Ayar ve gram girin'));
        label('ueCalcMeta', item.has ? `${_('Metal HAS')}: ${fmt(item.metal, 'HS')} · ${_('İşçilik HAS')}: ${fmt(item.labor, 'HS')}` : '');
    }
    function stageAdd() {
        const item = stageItem();
        const error = !item.name ? (item.pool === 'SCRAP' ? _('Altın ayarını seçin.') : _('Ürün adını yazın.')) : !item.mileage ? _('Milyem girin.') : !item.piece ? _('Adet girin.') : !item.total ? _('Gram girin.') : '';
        if (error) return failure(new Error(error));
        S.stage.push(item);
        ['ue_scrap_gram', 'ue_scrap_iscilik', 'ue_scrap_item_note', 'ue_scrap_qty_count', 'ue_scrap_unit_gram', 'ue_scrap_total_gram', 'ue_scrap_qty_wm_unit', 'ue_bracelet_name', 'ue_bracelet_gram', 'ue_bracelet_iscilik',
            'ue_bracelet_item_note', 'ue_bracelet_wm_qty', 'ue_bracelet_wm_unit'].forEach(id => { $id(id).value = ''; });
        stageCalc();
        return renderStage();
    }
    function renderStage() {
        const sum = f => S.stage.reduce((n, i) => n + f(i), 0);
        html('ue_pending_rows', S.stage.map((i, n) => `<tr title="${esc(`${_('Metal HAS')}: ${fmt(i.metal, 'HS')} · ${_('İşçilik HAS')}: ${fmt(i.labor, 'HS')}`)}"><td class="c-idx">${n + 1}</td>
            <td class="c-tip"><span class="ue-tip ${i.pool === 'SCRAP' ? 'is-urun' : 'is-bilezik'}">${i.pool === 'SCRAP' ? e_('Ürün') : e_('Bilezik')}</span></td><td class="c-name">${esc(i.pool === 'SCRAP' ? i.karat : i.name)}${i.piece > 1 ? ` × ${i.piece}` : ''}</td>
            <td class="c-ayar">${esc(i.karat || '—')}</td><td class="c-num">${fmt(i.total, 'HS')}</td><td class="c-num">${fmt(i.mileage)}</td><td class="c-num">${i.labor ? fmt(i.labor, 'HS') : '—'}</td><td class="c-num c-has">${fmt(i.has, 'HS')}</td>
            <td class="c-act"><button type="button" class="ue-remove-row" data-n="${n}" title="${e_('Kalemi sil')}" aria-label="${e_('Kalemi sil')}">${icon('fa-trash')}</button></td></tr>`).join('')
            || `<tr><td colspan="9" class="text-center text-muted small py-2">${e_('Liste boş — soldan kalem ekleyin.')}</td></tr>`);
        label('ueStageCount', count(S.stage.length));
        label('ue_total_gram', fmt(sum(i => i.total), 'HS'));
        label('ue_total_metal_has', fmt(sum(i => i.metal), 'HS'));
        label('ue_total_iscilik_has', fmt(sum(i => i.labor), 'HS'));
        label('ue_total_has', fmt(sum(i => i.has), 'HS'));
        label('ueSaveAllLbl', S.stage.length ? _('Listeyi Fişe Aktar ({n} kalem)', {n: S.stage.length}) : _('Listeyi Fişe Aktar'));
        $id('btnUnifiedSaveAll').disabled = !S.stage.length;
    }
    async function stageSave() {
        const items = S.stage.map(i => ({pool: i.pool, name: i.name, gram: String(i.gram), mileage: String(i.mileage), labor_mileage: String(i.labor_mileage), piece: i.piece, entry_mode: i.entry_mode,
            labor_hs: i.labor_hs.toFixed(3), price_currency: 'HS', note: i.note}));
        const done = await addLine($id('btnUnifiedSaveAll'), 'pools', {items});
        if (done) S.stage = [];
        renderStage();
    }

    // ── Nakit / döviz ──
    let cashOut = false, collect;
    function setupCash() {
        const wanted = S.cashCurrency, box = $id('wsCashAccount');
        S.cashCurrency = null;
        options(box, [['', _('— Kasa seçin —')], ...accountRows()], box.value);
        if (wanted) box.value = (S.accounts.find(a => wanted in a.balances) || {id: ''}).id;
        cashAccount(wanted);
        fillAccounts($id('wsCollectAccount'));
        collectAccount();
        cashChanged();
    }
    function cashAccount(wanted) {
        const account = accountOf($id('wsCashAccount').value), list = account ? Object.keys(account.balances) : [], box = $id('wsCashCurrencyDisplay');
        options(box, list.length ? list.map(c => [c, c]) : [['', _('Kasa seçilince gelir')]], wanted || box.value);
        box.disabled = list.length < 2;
    }
    function collectAccount() {
        const account = accountOf($id('wsCollectAccount').value), list = account ? Object.keys(account.balances) : [], box = $id('wsCollectPayCur');
        options(box, list.length ? list.map(c => [c, c]) : [['', '—']], box.value);
        box.disabled = list.length < 2;
    }
    const collecting = () => $id('wsCollectNow').checked;
    function cashChanged(reset) {
        const currency = $id('wsCashCurrencyDisplay').value, account = accountOf($id('wsCashAccount').value), pay = $id('wsCollectPayCur').value;
        document.querySelectorAll('.ws-cash-dir-btn').forEach(b => b.classList.toggle('active', (b.dataset.dir === 'give') === cashOut));
        show('wsCashAccountInfo', account && currency);
        label('wsCashAccountInfo', account && currency ? `${_('Kasa bakiyesi')}: ${text(account.balances[currency], currency)}` : '');
        label('wsCashAmountLabel', cashOut ? _('Ödenecek Tutar') : _('Tahsil Edilecek Tutar'));
        show('wsCollectWrap', numOf('wsCashAmount') && currency);
        show('wsCollectBody', collecting());
        label('wsCollectLabel', cashOut ? _('Karşılığını şimdi tahsil et') : _('Karşılığını şimdi öde'));
        label('wsCollectDebtRateLabel', `${_('{cur} Kuru', {cur: currency || '—'})} (${S.base})`);
        show('wsCollectPayRateCol', pay && pay !== S.base);
        if (collecting() && currency && pay) { if (reset !== false) collect.reset(); else collect.recalc(); }
        const amount = numOf('wsCashAmount'), held = account && currency ? Number(account.balances[currency]) : 0;
        $id('wsBtnCashAddRow').disabled = !(amount && currency && $id('wsCashAccount').value);
        if (cashOut && account && amount > held) label('wsCashAccountInfo', `${_('Kasa bakiyesi')}: ${text(held, currency)} · ${_('Kasada yeterli bakiye yok.')}`);
        $id('wsCashAccountInfo').classList.toggle('text-danger', cashOut && Boolean(account) && amount > held);
        renderImpact();
    }
    async function addCash() {
        const data = {direction: cashOut ? 'OUT' : 'IN', currency: $id('wsCashCurrencyDisplay').value, account_id: $id('wsCashAccount').value, amount: rawOf('wsCashAmount'), note: $id('wsCashNote').value};
        if (collecting()) data.collect = {currency: $id('wsCollectPayCur').value, account_id: $id('wsCollectAccount').value, rate: String(collectRate())};
        const done = await addLine($id('wsBtnCashAddRow'), 'cash', data);
        if (done) {
            ['wsCashAmount', 'wsCashNote'].forEach(id => { $id(id).value = ''; });
            $id('wsCollectNow').checked = false;
            cashChanged();
        }
    }
    /** Karşılık tutarı elle yazıldıysa kur ondan türer. */
    function collectRate() {
        const amount = numOf('wsCashAmount'), pay = numOf('wsCollectPayAmount');
        return collect.fixed === 'to' && amount ? Number((pay / amount).toFixed(6)) : collect.rate();
    }

    // ── Cari işlemler: açıkta bağlama, çevirme, çevir ve öde ──
    const ob = {fixed: 'rate', live: true, last: 'from', key: ''};
    const obGold = () => [$id('ob_from_cur').value, $id('ob_to_cur').value].includes('HS');
    const obFactor = () => (obGold() && $id('ob_factor').checked ? 0.995 : 1);
    /** Bağlanan değerin 1 biriminin karşılığı. */
    function obMultiplier(rate) {
        if (!rate) return 0;
        if (!obGold()) return rate;
        const per = rate / ($id('ob_unit').value === 'kg' ? 1000 : 1) / obFactor();
        return $id('ob_from_cur').value === 'HS' ? per : 1 / per;
    }
    function obRate(multiplier) {
        if (!obGold()) return multiplier;
        const per = $id('ob_from_cur').value === 'HS' ? multiplier : 1 / multiplier;
        return per * ($id('ob_unit').value === 'kg' ? 1000 : 1) * obFactor();
    }
    function setupBind() {
        ob.key = key();
        const open = entries(nets()), first = (open[0] || [S.base])[0];
        options($id('ob_from_cur'), units(), first);
        options($id('ob_to_cur'), units(), first === 'HS' ? S.base : 'HS');
        ['ob_from_amount', 'ob_to_amount', 'ob_description'].forEach(id => { $id(id).value = ''; });
        obCurrency();
        const chip = ([u, v]) => `<button type="button" class="ws-conv-chip ${side(v)}" data-cur="${u}"><span class="ws-conv-chip-cur">${esc(unitName(u))}</span><span class="ws-conv-chip-dir">${v < 0 ? e_('Borç') : e_('Alacak')}</span><span class="ws-conv-chip-amt">${fmt(Math.abs(v), u)}</span></button>`;
        html('wsConvBalanceList', open.map(chip).join(''));
        const status = (id, ok, message) => { $id(id).className = `ws-conv-status small mb-2 ws-conv-status-${ok ? 'ok' : 'muted'}`; html(id, `${icon(ok ? 'fa-circle-check' : 'fa-circle-info')} ${esc(message)}`); };
        status('wsConvStatus', open.length, open.length ? _('{n} para biriminde bakiye mevcut — çevirmek için seçin.', {n: open.length}) : _('Çevrilecek açık bakiye yok.'));
        const debts = open.filter(([, v]) => v < 0);
        status('wsConvPayStatus', debts.length, debts.length ? `${_('Ödenebilir borç')}: ${debts.map(([u, v]) => text(-v, u)).join(' · ')}` : _('Ödenecek cari borcunuz bulunmuyor.'));
        $id('wsConvBtn').disabled = !open.length;
        $id('wsConvPayBtn').disabled = !debts.length || !S.can.settle;
    }
    function obCurrency(changed) {
        const from = $id('ob_from_cur'), to = $id('ob_to_cur');
        if (from.value === to.value) {
            // Aynı birim bağlanamaz; kullanıcının değiştirmediği taraf kayar.
            const other = changed === to ? from : to, free = [...other.options].map(o => o.value).filter(u => u !== from.value);
            other.value = free.includes(S.base) ? S.base : free[0];
        }
        show('ob_gold_opts', obGold());
        $id('ob_to_rate').value = input(suggested(from.value, to.value, $id('ob_unit').value === 'kg'));
        ob.live = true;
        obCalc('rate');
    }
    function obCalc(source) {
        const from = $id('ob_from_cur').value, to = $id('ob_to_cur').value, a = numOf('ob_from_amount'), b = numOf('ob_to_amount'), rate = numOf('ob_to_rate');
        if (source === 'from' || source === 'to') ob.last = source;
        if (source === 'manual') ob.live = false;
        const rateFromAmounts = (source === 'from' && ob.fixed === 'total' && b) || (source === 'to' && ob.fixed === 'qty' && a);
        if (rateFromAmounts) { if (a && b) { $id('ob_to_rate').value = input(trim(obRate(b / a), 6)); ob.live = false; } } else {
            const m = obMultiplier(rate), keepTo = source === 'to' || (source !== 'from' && (ob.fixed === 'total' || (ob.fixed !== 'qty' && ob.last === 'to')));
            if (m && keepTo) $id('ob_from_amount').value = b ? input(round(b / m, from)) : '';
            else if (m) $id('ob_to_amount').value = a ? input(round(a * m, to)) : '';
        }
        const x = numOf('ob_from_amount'), y = numOf('ob_to_amount'), per = numOf('ob_to_rate'), cash = from === 'HS' ? to : from, has = from === 'HS' ? x : y;
        label('ob_rate_mode_text', ob.live ? _('canlı kur') : _('elle'));
        label('ob_to_hint', obGold() ? `1 ${$id('ob_unit').value === 'kg' ? 'kg' : _('gr')} ${_('HAS')} = ${per ? fmt(per) : '…'} ${cash}` : `1 ${from} = ${per ? fmt(per) : '…'} ${to}`);
        label('ob_from_hint', _('Kasa hareketi oluşmaz.'));
        document.querySelectorAll('.ob-fixed-btn').forEach(button => { const active = button.dataset.obFixed === ob.fixed; button.classList.toggle('is-active', active); button.setAttribute('aria-pressed', active); });
        label('ob_fixed_hint', {qty: _('Tutar yazılırsa birim fiyat hesaplanır.'), rate: _('Miktar ya da tutar yazılırsa diğeri hesaplanır.'), total: _('Miktar yazılırsa birim fiyat hesaplanır.')}[ob.fixed]);
        show('ob_effect', x && y);
        if (x && y) {
            label('ob_eff_given', text(from === 'HS' ? y : x, cash));
            label('ob_eff_gross', obGold() ? text(has / obFactor(), 'HS') : '—');
            label('ob_eff_coef', obGold() ? fmt(obFactor()) : '—');
            label('ob_eff_net_lbl', obGold() ? _('Net HAS') : _('Karşılık Değer'));
            label('ob_eff_net', obGold() ? text(has, 'HS') : text(y, to));
            show('ob_eff_balance_wrap', true);
            html('ob_eff_balance_wrap', [[from, x], [to, -y]].map(([u, move]) => `<div class="ob-effect-row"><span class="ob-effect-lbl">${e_('{cur} bakiyesi', {cur: unitName(u)})}</span><span class="ob-effect-val">${esc(signedText(netOf(u), u))}</span></div>
                <div class="ob-effect-row"><span class="ob-effect-lbl">${e_('Bu İşlem')}</span><span class="ob-effect-val">${esc(plusMinus(move, u))} ${esc(unitName(u))}</span></div>
                <div class="ob-effect-row ob-effect-after"><span class="ob-effect-lbl">${e_('İşlem Sonrası')}</span><span class="ob-effect-val">${esc(signedText(netOf(u) + move, u))}</span></div>`).join(''));
        }
        const live = Number(suggested(from, to, $id('ob_unit').value === 'kg')), far = live && per && Math.abs(per / live - 1) > 0.1;
        show('ob_rate_warn', far);
        label('ob_rate_warn', far ? _('Kur, canlı kurdan %10’dan fazla farklı.') : '');
        $id('btnSaveOpenBind').disabled = !(x && y && per);
    }
    async function saveBind() {
        const keepTo = ob.fixed === 'total' || (ob.fixed === 'rate' && ob.last === 'to');
        const body = await run($id('btnSaveOpenBind'), () => act('exchange', {supplier_id: S.supplier, from: $id('ob_from_cur').value, to: $id('ob_to_cur').value, limited: false, side: 'PAYABLE',
            fixed: keepTo ? 'to' : 'from', amount: rawOf(keepTo ? 'ob_to_amount' : 'ob_from_amount'), rate: rawOf('ob_to_rate'), unit: obGold() ? $id('ob_unit').value : 'g', factor: String(obFactor()),
            note: $id('ob_description').value, key: ob.key}));
        if (body) { await afterBalance(body.receipt); setupBind(); }
    }
    let conv, convKey, cp, cpKey;
    function convCurrency(changed) {
        const from = $id('conv_from_cur').value, to = $id('conv_to_cur'), have = netOf(from);
        options(to, units().filter(([u]) => u !== from), to.value === from ? undefined : to.value || (from === 'HS' ? S.base : 'HS'));
        label('conv_balance_hint', `${_('Açık bakiye')}: ${signedText(have, from)}`);
        if (changed !== 'to') { $id('conv_from_amt').value = input(round(Math.abs(have), from)); conv.fixed = 'from'; }
        conv.reset();
    }
    function openConvert(unit) {
        const open = entries(nets());
        if (!open.length) return failure(new Error(_('Çevrilecek açık bakiye yok.')));
        convKey = key();
        options($id('conv_from_cur'), open.map(([u, v]) => [u, `${unitName(u)} · ${signedText(v, u)}`]), unit || open[0][0]);
        options($id('conv_to_cur'), units(), $id('conv_from_cur').value === 'HS' ? S.base : 'HS');
        $id('conv_note').value = '';
        convCurrency();
        return modal('convertModal').show();
    }
    function cpCurrency() {
        const axis = $id('cp_source_cur').value;
        label('cp_source_max', `${_('Açık borç')}: ${text(-netOf(axis), axis)}`);
        $id('cp_source_amt').value = input(round(-netOf(axis), axis));
        cp.fixed = 'from';
        cp.reset();
    }
    function openConvertPay() {
        const debts = entries(nets()).filter(([, v]) => v < 0), money = units(false).filter(([u]) => S.accounts.some(a => u in a.balances));
        if (!debts.length) return failure(new Error(_('Ödenecek cari borcunuz bulunmuyor.')));
        cpKey = key();
        options($id('cp_source_cur'), debts.map(([u, v]) => [u, `${unitName(u)} · ${text(-v, u)}`]), debts[0][0]);
        options($id('cp_pay_cur'), money, S.base);
        fillAccounts($id('cp_cashbox'), $id('cp_pay_cur').value);
        $id('cp_description').value = '';
        cpCurrency();
        return modal('convertPayModal').show();
    }
    function bindBind() {
        ['ob_from_cur', 'ob_to_cur'].forEach(id => on(id, 'change', event => obCurrency(event.target)));
        on('ob_unit', 'change', () => { $id('ob_factor').checked = true; obCurrency(); });
        on('ob_factor', 'change', () => obCalc('rate'));
        on('ob_from_amount', 'input', () => obCalc('from'));
        on('ob_to_amount', 'input', () => obCalc('to'));
        on('ob_to_rate', 'input', () => obCalc('manual'));
        document.querySelectorAll('.ob-fixed-btn').forEach(b => b.addEventListener('click', () => { ob.fixed = b.dataset.obFixed; obCalc('rate'); }));
        on('openBindForm', 'submit', event => { event.preventDefault(); saveBind(); });
        conv = pairing({a: 'conv_from_amt', ra: 'conv_from_rate', b: 'conv_to_amt', rb: 'conv_to_rate', cur: () => [$id('conv_from_cur').value, $id('conv_to_cur').value], after: P => {
            const {a, b} = P.values(), from = $id('conv_from_cur').value;
            label('conv_total_hint', a && b ? `${text(a, from)} → ${text(b, $id('conv_to_cur').value)}` : '');
            $id('btnConvert').disabled = !(a && b) || a > Math.abs(netOf(from)) + 0.0005;
        }});
        on('conv_from_cur', 'change', () => convCurrency('from'));
        on('conv_to_cur', 'change', () => convCurrency('to'));
        on('wsConvBtn', 'click', () => openConvert());
        on('wsConvBalanceList', 'click', event => { const chip = event.target.closest('[data-cur]'); if (chip) openConvert(chip.dataset.cur); });
        on('btnConvert', 'click', event => run(event.currentTarget, async () => {
            const from = $id('conv_from_cur').value;
            const body = await act('exchange', {...conv.data(), supplier_id: S.supplier, from, to: $id('conv_to_cur').value, limited: true, side: netOf(from) < 0 ? 'PAYABLE' : 'RECEIVABLE', note: $id('conv_note').value, key: convKey});
            modal('convertModal').hide();
            await afterBalance(body.receipt);
            if (S.op === 'cari-islemler') setupBind();
        }));
        cp = pairing({a: 'cp_source_amt', ra: 'cp_source_rate', b: 'cp_pay_amt', rb: 'cp_pay_rate', cur: () => [$id('cp_source_cur').value, $id('cp_pay_cur').value], after: P => {
            const {a, b} = P.values(), axis = $id('cp_source_cur').value, unit = $id('cp_pay_cur').value, have = -netOf(axis);
            const row = (k, v, cls = '') => `<div class="cp-sum-row"><span>${esc(k)}</span><span class="cp-sum-strong ${cls}">${esc(v)}</span></div>`;
            html('cp_summary', a && b ? row(_('Kapanacak Borç'), text(a, axis), 'cp-sum-debt') + row(_('Kasa Çıkışı'), text(b, unit), 'cp-sum-cash') + row(_('Kalan Cari Borç'), text(have - a, axis)) : '');
            $id('btnConvertPay').disabled = !(a && b && $id('cp_cashbox').value) || a > have + 0.0005;
        }});
        on('cp_source_cur', 'change', cpCurrency);
        on('cp_pay_cur', 'change', () => { fillAccounts($id('cp_cashbox'), $id('cp_pay_cur').value); cp.reset(); });
        on('cp_cashbox', 'change', () => cp.recalc());
        on('wsConvPayBtn', 'click', openConvertPay);
        on('btnConvertPay', 'click', event => run(event.currentTarget, async () => {
            const body = await act('settle', {...cp.data(), supplier_id: S.supplier, direction: 'OUT', axis: $id('cp_source_cur').value, currency: $id('cp_pay_cur').value, account_id: $id('cp_cashbox').value, note: $id('cp_description').value, key: cpKey});
            modal('convertPayModal').hide();
            await afterBalance(body.receipt);
            if (S.op === 'cari-islemler') setupBind();
        }));
    }

    // ── Fiş satırları, toplamlar, cari sonucu ──
    const after = () => (S.draft ? S.draft.after || {} : nets());
    function renderSlip() {
        const s = current(), rows = lines(), done = S.last, mine = rows.length > 0;
        label('wsHeaderSupplier', s ? s.name : _('Tedarikçi seçilmedi'));
        label('wsCariCardName', s ? s.name : _('Tedarikçi seçilmedi'));
        const open = entries(nets());
        html('wsHeaderChips', open.map(([u, v]) => `<span class="ws-chip ${side(v)}" data-cur="${u}"><span class="ws-chip-cur">${esc(unitName(u))}</span><span class="ws-chip-amt">${fmt(Math.abs(v), u)}</span><span class="ws-chip-tag">${v < 0 ? e_('BORÇ') : e_('ALACAK')}</span></span>`).join('')
            || `<span class="ws-chip is-idle"><span class="ws-chip-cur">${e_('DENGE')}</span><span class="ws-chip-tag">${e_('BAKİYE YOK')}</span></span>`);
        html('wsCariBalances', open.map(([u, v]) => `<div class="ws-cari-bal ${side(v)}"><span class="cur">${esc(unitName(u))}</span><span class="amt">${fmt(Math.abs(v), u)}</span><span class="dir">${v < 0 ? e_('Borçluyuz') : e_('Alacaklıyız')}</span>
            ${S.can.settle ? `<button type="button" class="ws-cari-bal-pay" data-cur="${u}" data-out="${v < 0 ? 1 : ''}">${icon(v < 0 ? 'fa-money-bill-transfer' : 'fa-hand-holding-dollar')} ${v < 0 ? e_('Kasadan Öde') : e_('Kasaya Tahsil Et')}</button>` : ''}</div>`).join('')
            || `<div class="ws-cari-bal-empty">${e_('Açık borç/alacak bakiyesi yok.')}</div>`);
        label('wsBindSub', open.length ? `${_('Açık bakiye')}: ${open.map(([u]) => unitName(u)).join(' · ')}` : '');
        renderRows(rows);
        renderTotals(rows);
        renderPay(rows);
        renderMath();
        renderPreview(rows);
        const debts = open.filter(([, v]) => v < 0), credits = open.filter(([, v]) => v > 0);
        const card = (id, amount, desc, button, list, idle, busy) => {
            $id(id).classList.toggle('is-idle', !list.length);
            label(amount, list.length ? listText(Object.fromEntries(list)) : '');
            label(desc, list.length ? busy : idle);
            $id(button).disabled = !list.length || !S.can.settle;
            $id(button).setAttribute('aria-disabled', $id(button).disabled);
        };
        card('hsDebtPayCard', 'hsDebtPayActiveAmount', 'hsDebtPayDesc', 'btnHsDebtPay', debts, _('Ödenecek cari borcunuz bulunmuyor.'), _('Cari borcunuzu kasadan kısmen veya tamamen ödeyebilirsiniz.'));
        show('supCollectCard', credits.length);
        card('supCollectCard', 'supCollectActiveAmount', 'supCollectDesc', 'btnSupCollect', credits, _('Tahsil edilecek cari alacağınız bulunmuyor.'), _('Cari alacağınızı kasaya kısmen veya tamamen tahsil edebilirsiniz.'));
        ['wsBtnPrint', 'wsBtnDetail'].forEach(id => { $id(id).disabled = !done; $id(id).setAttribute('aria-disabled', !done); $id(id).title = done ? '' : _('Önce fişi tamamlayın'); });
        show('wsFooterHint', !done);
        $id('wsBtnFinalizeFis').disabled = !mine;
        $id('wsBtnFinalizeFis').setAttribute('aria-disabled', !mine);
        $id('wsBtnFinalizeFis').title = mine ? '' : _('Fişe satır ekleyince aktif olur');
        wizard();
        if (S.op === 'cari-islemler' && !$id('ob_from_amount').value && !$id('ob_to_amount').value) setupBind();
        if (S.op === 'nakit-doviz') setupCash();
        renderImpact();
    }
    function wizard() {
        const step = S.last ? 4 : $id('wsIspCard').style.display !== 'none' && lines().length ? 3 : lines().length ? 2 : 1;
        document.querySelectorAll('#wsWizard .ws-wz-step').forEach(b => { b.classList.toggle('is-active', Number(b.dataset.wz) === step); b.classList.toggle('is-done', Number(b.dataset.wz) < step); });
    }
    const bindable = l => !l.cash && Number(l.hs) > 0 && l.effect_unit === 'HS';
    function renderRows(rows) {
        const group = (list, give) => {
            if (!list.length) return '';
            return `<li class="ws-frow-group-title ${give ? 'is-give' : 'is-recv'}"><span>${icon(give ? 'fa-circle-arrow-up' : 'fa-circle-arrow-down')} ${give ? e_('VERDİĞİMİZ') : e_('ALDIĞIMIZ')}</span><span class="count">${esc(count(list.length))}</span></li>`
                + list.map((l, i) => {
                    const [quantity, unit] = quantityOf(l), size = l.cash ? 0 : isPiece(l) ? l.piece : Number(l.gram);
                    const sub = [l.cash ? l.label : '', l.type === 'SUPPLIER_RETURN' ? _('Tedarikçiye İade') : '', !l.cash && Number(l.mileage) ? `${_('Milyem')}: ${fmt(l.mileage)}` : '', Number(l.labor_hs) ? `${_('İşçilik')}: ${fmt(l.labor_hs, 'HS')}` : '', l.barcode, l.note, profitText(l)].filter(Boolean).join(' · ');
                    return `<li class="ws-frow ${give ? 'ws-frow-give' : 'ws-frow-recv'}" data-row-id="${l.id}"><span class="frow-cell frow-idx">${i + 1}</span><span class="frow-cell frow-name">${esc(l.name)}${sub ? `<span class="frow-sub">${esc(sub)}</span>` : ''}
                        ${l.bound ? `<span class="frow-sub" style="color:#7c3aed;font-weight:600;">${icon('fa-link')} ${esc(boundText(l))}</span>` : ''}</span><span class="frow-cell frow-num">${esc(quantity)} ${esc(unit)}</span>
                        <span class="frow-cell frow-num">${size ? fmt(Math.abs(l.effect) / size, l.effect_unit) : l.cash && Number(l.rate) && l.effect_unit !== l.cash_currency ? fmt(l.rate) : '—'}</span><span class="frow-cell frow-num frow-total">${esc(text(Math.abs(l.effect), l.effect_unit))}</span>
                        <span class="frow-cell frow-action">${bindable(l) ? `<a href="#" role="button" data-bind="${l.id}" title="${e_('Karşılığı Bağla')}" aria-label="${e_('Karşılığı Bağla')}">${icon('fa-scale-balanced')}</a>` : ''}
                        <a href="#" role="button" data-remove="${l.id}" title="${e_('Satırı sil')}" aria-label="${e_('Satırı sil')}">${icon('fa-trash')}</a></span></li>`;
                }).join('') + `<li class="ws-frow-subtotal ${give ? 'is-give' : 'is-recv'}"><span>${give ? e_('Toplam Verdiğimiz') : e_('Toplam Aldığımız')}</span><span>${esc(listText(total(list, l => [l.effect_unit, Math.abs(l.effect)])))}</span></li>`;
        };
        html('sessionStepsList', rows.length ? `<li class="ws-frow-header"><span>#</span><span>${e_('Ürün')}</span><span>${e_('Miktar')}</span><span>${e_('Birim')}</span><span>${e_('Toplam')}</span><span></span></li>`
            + group(rows.filter(l => !l.out), false) + group(rows.filter(l => l.out), true) + `<li class="ws-frow-net"><span>${e_('Net Etki')}</span><span>${esc(listText(S.draft.effect, true) || '0,00')}</span></li>` : '');
        show('sessionStepsEmpty', !rows.length);
        label('wsRowsCount', count(rows.length));
        if (S.bindLine && !rows.some(l => l.id === S.bindLine)) closeBindCard();
    }
    function renderTotals(rows) {
        const take = rows.filter(l => !l.out), give = rows.filter(l => l.out), has = list => total(list, l => [l.effect_unit, Math.abs(l.effect)]);
        const a = has(take), b = has(give), effect = S.draft ? S.draft.effect : {}, net = Number(effect.HS || 0), some = rows.length > 0;
        $id('wsTotalsCard').classList.toggle('is-empty', !some);
        show('wsReconSummary', some);
        show('wsTotalsPlaceholder', !some);
        label('wsReconRecv', fmt(a.HS, 'HS'));
        label('wsReconGive', fmt(b.HS, 'HS'));
        label('wsReconNet', net ? plusMinus(net, 'HS') : fmt(0, 'HS'));
        label('wsReconRecvSub', `${count(take.length)} · ${_('Borç artırır')}`);
        label('wsReconGiveSub', `${count(give.length)} · ${_('Alacak artırır')}`);
        label('wsReconNetSub', net < 0 ? _('Tedarikçiye HAS borcu doğdu') : net > 0 ? _('Tedarikçiden HAS alacağı doğdu') : _('HAS bakiyesi değişmez'));
        const cell = document.querySelector('#wsReconSummary .is-net');
        cell.classList.toggle('is-credit-mod', net > 0);
        cell.classList.toggle('is-debt-mod', net < 0);
        const others = [...new Set([...Object.keys(a), ...Object.keys(b)])].filter(u => u !== 'HS');
        show('wsReconFxGrid', others.length);
        html('wsReconFxGrid', others.map(u => `<span class="ws-recon-fx-pill"><strong>${esc(u)}</strong> ${e_('Aldık')}: ${fmt(a[u], u)} · ${e_('Verdik')}: ${fmt(b[u], u)} · ${e_('Net')}: ${plusMinus(Number(effect[u] || 0), u)}</span>`).join(''));
        const result = entries(effect), line = $id('wsReconResultLine');
        show('wsReconResultLine', some);
        line.className = `ws-recon-result-line is-prominent ${!result.length ? 'is-neutral' : result[0][1] < 0 ? 'is-debt' : 'is-credit'}`;
        label('wsReconResultText', result.length ? result.map(([u, v]) => `${v < 0 ? _('Borcumuz artar / alacağımız azalır') : _('Borcumuz azalır / alacağımız artar')}: ${text(Math.abs(v), u)}`).join(' · ') : _('Bakiye dengede'));
        label('wsTotalsFootCount', count(rows.length));
        show('sessionStepsFooter', some, 'block');
        label('sessionStepsRemaining', entries(after()).map(([u, v]) => `${text(Math.abs(v), u)} ${v < 0 ? _('borç') : _('alacak')}`).join(' · ') || _('Bakiye dengede'));
    }
    // Fiş içinde ödeme
    let isp;
    const settled = l => l.cash && Number(l.rate) > 0;
    function renderPay(rows) {
        const open = rows.length ? entries(after()) : [], paid = rows.filter(settled), old = $id('wsIspAxis').value;
        const can = open.length > 0;
        show('wsPayState', rows.length);
        const state = !can && !paid.length ? 'none' : paid.length && !can ? 'full' : paid.length ? 'partial' : 'none';
        $id('wsPayState').dataset.state = state;
        label('wsPayStateTxt', state === 'full' ? _('Tam ödeme yapıldı') : state === 'partial' ? _('Kısmi ödeme yapıldı') : can ? _('Ödeme eklenmedi') : _('Ödeme gerekmiyor'));
        label('wsPayStateHint', state === 'full' ? _('{n} ödeme kalemi eklendi · cariye yansıyacak tutar yok.', {n: paid.length}) : state === 'partial' ? _('{n} ödeme kalemi eklendi · kalan tutar cariye yansıyacak.', {n: paid.length})
            : can ? _('Fiş tutarı tedarikçi cari bakiyesine bırakılacak.') : _('Fişin sonunda açık bakiye kalmıyor.'));
        show('wsIspCtaWrap', can || paid.length);
        if (!can && !paid.length) show('wsIspCard', false);
        show('wsIspStatus', !can);
        html('wsIspStatus', `${icon('fa-circle-check')} ${e_('Fişin sonunda açık bakiye kalmıyor.')}`);
        show('wsIspForm', can);
        show('wsIspSummary', can);
        html('wsIspSummary', open.map(([u, v]) => `<div class="d-flex justify-content-between"><span>${e_('Fiş sonrası bakiye')} (${esc(unitName(u))})</span><strong>${esc(signedText(v, u))}</strong></div>`).join(''));
        options($id('wsIspAxis'), open.map(([u, v]) => [u, `${unitName(u)} · ${v < 0 ? _('Borç') : _('Alacak')}`]), old);
        const money = units(false).filter(([u]) => S.accounts.some(a => u in a.balances));
        options($id('wsIspPayCur'), money, $id('wsIspPayCur').value || S.base);
        if (can) ispAxis();
        show('wsIspListWrap', paid.length);
        html('wsIspList', paid.map(l => `<li class="d-flex justify-content-between align-items-center py-1 border-bottom"><span class="small">${esc(text(Math.abs(l.effect), l.effect_unit))} → ${esc(text(l.cash_amount, l.cash_currency))} · ${esc(l.name)}</span>
            <button type="button" class="btn btn-sm btn-link text-danger p-0" data-remove="${l.id}" title="${e_('Sil')}" aria-label="${e_('Sil')}">${icon('fa-trash')}</button></li>`).join(''));
    }
    const ispNet = () => Number(after()[$id('wsIspAxis').value] || 0);
    function ispAxis() {
        const axis = $id('wsIspAxis').value, out = ispNet() < 0;
        label('wsIspHsLbl', _('Kapatılacak {cur}', {cur: unitName(axis)}));
        document.querySelector('.ws-isp-cta-main').textContent = out ? _('Ödeme Yap') : _('Tahsilat Al');
        $id('wsIspHs').value = input(round(Math.abs(ispNet()), axis));
        fillAccounts($id('wsIspCashbox'), $id('wsIspPayCur').value);
        isp.fixed = 'from';
        isp.reset();
    }
    // Ürün karşılığı bağlama
    function closeBindCard() { S.bindLine = null; show('wsKrsCard', false); }
    function openBindCard(id) {
        const l = lines().find(x => x.id === id);
        S.bindLine = id;
        S.bindSide = 'rate';
        $id('wsKrsScope').value = 'row';
        options($id('wsKrsCur'), units(false), l.bound ? l.bound.currency : S.base);
        $id('wsKrsHs').value = input(l.bound ? round(l.bound.amount / l.bound.rate, 'HS') : l.hs);
        $id('wsKrsRate').value = input(l.bound ? l.bound.rate : suggested('HS', $id('wsKrsCur').value));
        show('wsKrsCard', true);
        bindCalc();
        $id('wsKrsCard').scrollIntoView({block: 'nearest', behavior: 'smooth'});
    }
    const bindRows = () => ($id('wsKrsScope').value === 'all' ? lines().filter(bindable) : lines().filter(l => l.id === S.bindLine));
    function bindCalc(source) {
        const rows = bindRows(), whole = rows.reduce((n, l) => n + Number(l.hs), 0), all = $id('wsKrsScope').value === 'all', cur = $id('wsKrsCur').value;
        if (source === 'scope') $id('wsKrsHs').value = input(round(whole, 'HS'));
        $id('wsKrsHs').readOnly = all;
        const hs = numOf('wsKrsHs');
        if (source === 'total') $id('wsKrsRate').value = hs && numOf('wsKrsTl') ? input(trim(numOf('wsKrsTl') / hs, 6)) : '';
        else $id('wsKrsTl').value = hs && numOf('wsKrsRate') ? input(round(hs * numOf('wsKrsRate'), cur)) : '';
        html('wsKrsRowInfo', rows.map(l => `<div class="d-flex justify-content-between"><span>${esc(l.name)}</span><strong>${esc(text(l.hs, 'HS'))}</strong></div>`).join(''));
        const live = suggested('HS', cur);
        label('wsKrsLiveRate', live ? `${fmt(live)} ${cur}` : '—');
        const sum = numOf('wsKrsTl');
        show('wsKrsPreview', sum);
        label('wsKrsPreview', sum ? `${_('Bağlanan')}: ${text(hs, 'HS')} ↔ ${text(sum, cur)}${whole - hs > 0.0005 ? ` · ${_('Kalan')}: ${text(whole - hs, 'HS')}` : ''}` : '');
        $id('wsKrsSaveBtn').disabled = !(sum && hs <= whole + 0.0005);
        show('wsKrsClearBtn', rows.some(l => l.bound));
    }
    const saveBound = (button, clear) => run(button, async () => {
        const all = $id('wsKrsScope').value === 'all';
        const body = await act('bind', {...(all ? {receipt_id: S.draft.id} : {line_id: S.bindLine, hs: rawOf('wsKrsHs')}), ...(clear ? {clear: true} : {currency: $id('wsKrsCur').value, rate: rawOf('wsKrsRate')})});
        S.draft = body.receipt;
        closeBindCard();
        renderSlip();
    });
    // Sağ panel
    function renderMath() {
        const effect = S.draft ? S.draft.effect : {}, open = entries(nets()), unit = (entries(effect)[0] || open[0] || ['HS'])[0];
        const before = S.draft && S.draft.before ? Number(S.draft.before[unit] || 0) : netOf(unit), delta = Number(effect[unit] || 0), result = before + delta, debt = before < 0 || (!before && result < 0);
        $id('wsBalMath').className = `ws-balmath ${before || result ? debt ? 'is-debt' : 'is-credit' : ''} ${delta ? delta < 0 ? 'is-delta-debt' : 'is-delta-credit' : ''}`;
        label('wsBalMathTtl', `${!before && !result ? _('Cari Bakiyesi') : debt ? _('Borç Bakiyesi') : _('Alacak Bakiyesi')} (${unitName(unit)})`);
        label('wsBalPreLbl', before < 0 ? _('Mevcut Borç') : before > 0 ? _('Mevcut Alacak') : _('Mevcut Bakiye'));
        label('wsBalPre', fmt(Math.abs(before), unit));
        label('wsBalOp', (debt ? -delta : delta) < 0 ? '−' : '+');
        label('wsBalDelta', fmt(Math.abs(delta), unit));
        label('wsBalNewLbl', result < 0 ? _('Yeni Borç') : result > 0 ? _('Yeni Alacak') : _('Yeni Bakiye'));
        label('wsBalNew', fmt(Math.abs(result), unit));
        const banner = $id('wsStatusBanner'), top = entries(after());
        show('wsStatusBanner', current());
        banner.className = `ws-status-banner ${top.length ? side(top[0][1]) : 'is-neutral'}`;
        banner.textContent = top.length ? `${top[0][1] < 0 ? _('BORÇLUYUZ') : _('ALACAKLIYIZ')} — ${top.map(([u, v]) => `${unitName(u)}: ${fmt(Math.abs(v), u)}`).join(' · ')}` : _('DENGEDE');
        html('wsReconMount', reconTable('table table-sm mb-0'));
    }
    function reconTable(cls) {
        const body = reconRows();
        return body ? `<table class="${cls}"><thead><tr><th>${e_('Para Birimi')}</th><th class="text-end">${e_('İşlem Öncesi')}</th><th class="text-end">${e_('Bu İşlemin Etkisi')}</th><th class="text-end">${e_('Tahmini Sonrası')}</th></tr></thead><tbody>${body}</tbody></table>`
            : `<div class="text-muted small text-center py-2">${e_('Bakiye kaydı bulunmuyor.')}</div>`;
    }
    function reconRows() {
        const effect = S.draft ? S.draft.effect : {}, before = S.draft && S.draft.before ? S.draft.before : nets();
        return [...new Set([...entries(effect), ...entries(before)].map(([u]) => u))].map(u => {
            const b = Number(before[u] || 0), d = Number(effect[u] || 0);
            return `<tr><td>${esc(unitName(u))}</td><td class="text-end">${esc(signedText(b, u))}</td><td class="text-end ${d < 0 ? 'text-danger' : d > 0 ? 'text-success' : ''}">${d ? esc(plusMinus(d, u)) : '—'}</td><td class="text-end fw-bold">${esc(signedText(b + d, u))}</td></tr>`;
        }).join('');
    }
    /** Yazılmakta olan satırın stok ve cari etkisi. */
    function renderImpact() {
        const p = S.product, goods = CATS[S.op] && p && !p.fx, back = S.cat === 'RETURN', inward = buying();
        let quantity = 0, unit = '', effect = [], held = 0;
        if (goods) {
            const pool = S.cat === 'SCRAP', gram = pool || S.rowType !== 'piece';
            quantity = numOf(pool ? 'wsCsPoolGram' : gram ? 'weight' : 'qty');
            unit = gram ? _('gr') : _('adet');
            held = Number(back ? 0 : gram ? p.stock_gram : p.stock_piece);
            const size = back ? Number(p.left) : 0;
            if (back) effect = quantity && size ? [[p.effect_unit, Math.abs(p.effect) * quantity / (gram ? Number(p.gram) : p.piece)]] : [];
            else effect = moneyPrice() && !pool ? [[$id('price_currency').value, numOf('line_price')]] : [['HS', numOf(pool ? 'wsCsPoolHas' : 'total_has')]];
        } else if (S.op === 'nakit-doviz' && !collecting()) effect = [[$id('wsCashCurrencyDisplay').value, numOf('wsCashAmount')]];
        effect = effect.filter(([u, v]) => u && v);
        const some = Boolean(goods || effect.length);
        $id('wsRowImpact').style.setProperty('display', some ? '' : 'none', some ? '' : 'important');
        show('wsReconEmptyState', !some && !lines().length);
        if (!some) return;
        const plus = inward && goods, sign = S.op === 'nakit-doviz' ? (cashOut ? 1 : -1) : inward ? -1 : 1;
        $id('wsRowImpact').className = `ws-row-impact ${sign < 0 ? 'is-recv' : 'is-give'}`;
        label('wsStockEffectDir', goods ? (plus ? _('Stok artışı') : _('Stok azalışı')) : _('Stok hareketi yok'));
        label('wsStockEffectFlow', goods && quantity && !back ? `${fmt(held)} ${unit} → ${fmt(held + (plus ? quantity : -quantity))} ${unit}` : '');
        label('wsStockEffectDelta', goods && quantity ? `${plus ? '+' : '−'}${fmt(quantity)} ${unit}` : '—');
        $id('wsStockEffectDelta').className = `ws-result-delta ${goods && quantity ? (plus ? 'pos' : 'neg') : ''}`;
        show('wsCariEffectRow', effect.length);
        label('wsCariEffectVal', sign < 0 ? _('Borç artar / alacak azalır') : _('Borç azalır / alacak artar'));
        label('wsCariEffectDelta', effect.map(([u, v]) => `${sign < 0 ? '−' : '+'}${text(v, u)}`).join(' · '));
        $id('wsCariEffectDelta').className = `ws-result-delta ${sign < 0 ? 'neg' : 'pos'}`;
    }
    function renderPreview(rows) {
        show('wsFisPreviewEmpty', !rows.length);
        show('wsFisPreviewCard', rows.length);
        if (!rows.length) return;
        label('fpCompanyName', current().name);
        label('fpFisDate', $id('wsFisDate').value.split('-').reverse().join('.'));
        label('fpProcNo', S.draft.no);
        const part = (list, id, sum) => {
            html(id, list.map(l => `<div class="fp-row"><span class="fp-name">${esc(l.name)} <small class="text-muted">${esc(quantityOf(l).join(' '))}</small></span><span class="fp-amt">${esc(text(Math.abs(l.effect), l.effect_unit))}</span></div>`).join('') || '<div class="fp-row"><span class="fp-name">—</span></div>');
            label(sum, listText(total(list, l => [l.effect_unit, Math.abs(l.effect)])) || '—');
        };
        part(rows.filter(l => !l.out), 'fpRecvRows', 'fpRecvSubtotal');
        part(rows.filter(l => l.out), 'fpGiveRows', 'fpGiveSubtotal');
        const net = entries(S.draft.effect);
        $id('fpNetBox').className = `fp-net ${!net.length ? 'is-neutral' : net[0][1] < 0 ? 'is-debt' : 'is-credit'}`;
        label('fpNetValue', listText(S.draft.effect, true) || '0,00');
    }

    // ── Geçmiş ──
    const hist = {page: 1, id: ''};
    const historyUrl = () => Object.fromEntries(Object.entries({supplier: $id('wshOnlySupplier').checked ? S.supplier : '', status: $id('wshStatus').value, group: {IN: 'alis', OUT: 'satis', MIXED: 'karisik'}[$id('wshDirection').value],
        q: $id('wshSearch').value.trim(), from: $id('wshDateFrom').value, to: $id('wshDateTo').value, page: hist.page}).filter(([, v]) => v));
    function historyCard(r) {
        const draft = r.status === 'DRAFT', goods = (r.lines || []).filter(l => !l.cash), take = goods.filter(l => !l.out).length, give = goods.length - take, chip = (t, cls = '') => `<span class="wsh-chip ${cls}">${esc(t)}</span>`;
        const badge = {COMPLETED: ['success', 'fa-circle-check'], DRAFT: ['warning', 'fa-triangle-exclamation'], CANCELED: ['danger', 'fa-ban']}[r.status] || ['info', 'fa-circle-info'], later = draft ? [] : entries(balancesOf(r, 1));
        return `<div class="wsh-card ${draft ? 'is-draft' : r.status === 'CANCELED' ? 'is-canceled' : 'is-completed'}" data-id="${r.id}"><div class="wsh-card-top"><div><div class="wsh-no">${esc(r.no)}</div>
            <div class="wsh-sup">${esc(r.supplier || '—')} · <span class="text-muted">${esc(r.group ? GROUPS[r.group][0] : r.kind_label)}</span></div><div class="wsh-date">${esc(r.at)} · ${esc(r.employee)}</div></div>
            <div class="text-end"><span class="badge badge-light-${badge[0]} fw-bold"><i class="fa-solid ${badge[1]} me-1"></i>${esc(r.status_label)}</span></div></div>
            ${draft ? '' : `<div class="wsh-chips">${(r.lines || []).length ? chip(count(r.lines.length)) : ''}${take ? chip(`↓ ${take}`, 'pos') : ''}${give ? chip(`↑ ${give}`, 'neg') : ''}${chip(`${_('Net')}: ${listText(r.effect, true) || '—'}`)}</div>`}
            ${later.length ? `<div class="wsh-chips wsh-cari">${e_('Fiş sonrası')}: ${later.map(([u, v]) => chip(`${text(Math.abs(v), u)} ${v < 0 ? _('Borç') : _('Alacak')}`, v < 0 ? 'neg' : 'pos')).join('')}</div>` : ''}
            <div class="wsh-card-actions">${draft ? `<button type="button" class="btn btn-sm btn-light" data-resume="${r.id}">${icon('fa-arrow-right')} ${e_('Fişe Devam Et')}</button><button type="button" class="btn btn-sm btn-outline-danger" data-discard="${r.id}">${icon('fa-trash-can')} ${e_('Taslağı İptal Et')}</button>`
                : `<button type="button" class="btn btn-sm btn-light wsh-detail-btn" data-detail="${r.id}">${icon('fa-eye')} ${e_('Detay')}</button><button type="button" class="btn btn-sm btn-outline-warning wsh-print-btn" data-print="${r.id}">${icon('fa-print')} ${e_('Yazdır')}</button>`}</div></div>`;
    }
    async function loadHistory() {
        const query = historyUrl(), wantDrafts = !query.status || query.status === 'DRAFT';
        show('wshLoading', true);
        show('wshEmpty', false);
        try {
            const drafts = wantDrafts ? S.drafts.filter(d => (!query.supplier || d.supplier_id === query.supplier) && (!query.q || lower(d.no + d.supplier).includes(lower(query.q)))) : [];
            const body = query.status === 'DRAFT' ? {data: [], more: false, total: 0} : await read(cfg.urls.receipts, query);
            show('wshDraftsSec', drafts.length && hist.page === 1);
            label('wshDraftsCount', drafts.length);
            html('wshDrafts', drafts.map(historyCard).join(''));
            show('wshDoneSec', body.data.length);
            html('wshList', body.data.map(historyCard).join(''));
            show('wshPager', hist.page > 1 || body.more);
            $id('wshPrev').disabled = hist.page === 1;
            $id('wshNext').disabled = !body.more;
            label('wshPageInfo', _('Sayfa {n}', {n: hist.page}));
            show('wshEmpty', !drafts.length && !body.data.length);
            label('wshEmpty', _('Süzgeçlerle eşleşen işlem bulunamadı.'));
        } catch (error) { show('wshEmpty', true); label('wshEmpty', error.message); } finally { show('wshLoading', false); }
    }
    async function supplierHistory() {
        const s = current();
        show('wsFisEmpty', false);
        show('wsFisLoading', true);
        const body = await run(null, () => read(cfg.urls.receipts, {supplier: s.id}));
        show('wsFisLoading', false);
        if (!body) return;
        show('wsFisContent', true);
        label('wsFisCompanyName', s.name);
        label('wsFisContactInfo', [s.person, s.phone].filter(Boolean).join(' · '));
        label('wsFisFisNo', S.draft ? S.draft.no : '');
        label('wsFisTarih', new Date().toLocaleDateString(window.KP_LOCALE));
        const row = (a, b, c = '') => `<div class="d-flex justify-content-between align-items-center border-bottom py-1 small"><span>${a}</span><span class="fw-bold ${c}">${b}</span></div>`;
        show('wsFisPendingSection', lines().length);
        html('wsFisPendingTotals', lines().map(l => row(esc(l.name), esc(`${plusMinus(l.effect, l.effect_unit)} ${unitName(l.effect_unit)}`), l.effect < 0 ? 'text-danger' : 'text-success')).join(''));
        const open = entries(s.nets);
        html('wsFisBalances', open.map(([u, v]) => row(esc(unitName(u)), esc(signedText(v, u)), v < 0 ? 'text-danger' : 'text-success')).join(''));
        show('wsFisNoBalance', !open.length);
        html('wsFisMovements', body.data.slice(0, 20).map(r => row(`${esc(r.at)}<br><b>${esc(summaryOf(r)[0])}</b>`, esc(listText(r.effect, true) || '—'), r.status === 'CANCELED' ? 'text-muted text-decoration-line-through' : '')).join(''));
        show('wsFisNoMovements', !body.data.length);
    }

    // ── Fişi bitirme ──
    function openConfirm() {
        const rows = lines(), sum = list => listText(total(list, l => [l.effect_unit, l.effect]), true) || '—';
        label('confSupplierName', current().name);
        label('confMovementSummary', sum(rows.filter(l => !l.cash)));
        label('confCashSummary', rows.filter(l => l.cash).map(l => `${l.out ? '−' : '+'}${text(l.cash_amount, l.cash_currency)}`).join(' · ') || '—');
        label('confAfterSummary', entries(after()).map(([u, v]) => signedText(v, u)).join(' · ') || _('Bakiye dengede'));
        html('confReconBody', reconRows());
        modal('wholesaleConfirmModal').show();
    }
    async function complete() {
        const button = $id('btnConfirmComplete');
        button.disabled = true;
        try {
            const body = await act('complete', {receipt_id: S.draft.id});
            S.last = body.receipt;
            S.draft = null;
            modal('wholesaleConfirmModal').hide();
            $id('wsFisDate').value = today();
            await refresh(false);
            setOp(S.op);
            renderSlip();
            openResult(S.last.id);
        } catch (error) {
            modal('wholesaleConfirmModal').hide();
            failure(error, _('Fiş Tamamlanamadı'));
        } finally { button.disabled = false; }
    }
    async function clearSlip() {
        if (S.stage.length || lines().length) {
            if (!await ask(_('Fiş temizlensin mi?'), _('Fişteki satırlar silinir ve yeni boş bir fiş başlar.'), _('Fişi Temizle'))) return;
        }
        if (S.draft && !await run($id('wsBtnFisRefresh'), () => act('discard', {receipt_id: S.draft.id}))) return;
        S.draft = S.last = null;
        startSlip();
    }

    function bindWorkspace() {
        const box = $id('wholesaleWorkspaceModal');
        document.querySelectorAll('.ws-optype-btn').forEach(b => b.addEventListener('click', () => setOp(b.dataset.optype)));
        const press = (id, work) => { on(id, 'click', work); on(id, 'keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); event.stopPropagation(); work(event); } }); };
        press('categoryToptanList', event => { const li = event.target.closest('[data-cat]'); if (li) { $id('productToptanSearch').value = ''; setCat(li.dataset.cat); } });
        press('productToptanList', event => { const li = event.target.closest('.product-item'); if (li) selectProduct(S.products.find(p => p.id === li.dataset.id)); });
        let timer;
        on('productToptanSearch', 'input', () => { clearTimeout(timer); timer = setTimeout(loadProducts, 250); });
        on('productToptanSearch', 'keydown', event => { if (event.key === 'Enter') { event.preventDefault(); clearTimeout(timer); loadProducts(); } });
        on('wsOnlyInStock', 'change', loadProducts);
        document.querySelectorAll('.ws-row-type-btn').forEach(b => b.addEventListener('click', () => setRowType(b.dataset.rowType)));
        on('add-form', 'input', event => rowCalc(event.target.id));
        on('add-form', 'submit', event => { event.preventDefault(); addRow(); });
        on('add-form', 'keydown', event => { if (event.key === 'Enter' && event.target.tagName === 'INPUT') { event.preventDefault(); addRow(); } });
        on('btnComplete', 'click', addRow);
        on('btnOpenBind', 'click', () => setOp('cari-islemler'));
        on('wsCariCardEdit', 'click', () => setOp('cari-islemler'));
        const enter = (ids, work) => ids.forEach(id => on(id, 'keydown', event => { if (event.key === 'Enter') { event.preventDefault(); work(); } }));
        ['wsCsPoolGram', 'wsCsPoolMileage'].forEach(id => on(id, 'input', () => { poolCalc(); renderImpact(); }));
        enter(['wsCsPoolGram', 'wsCsPoolMileage'], addPoolRow);
        on('wsCsPoolAddBtn', 'click', addPoolRow);
        on('wsCsPoolClear', 'click', event => { event.preventDefault(); selectProduct(null); });
        const scrapHas = () => { $id('wsSsHas').value = input(round(numOf('wsSsGram') * numOf('wsSsMileage') / 1000, 'HS')); };
        on('wsSsKarat', 'change', event => { $id('wsSsMileage').value = input(event.target.selectedOptions[0].dataset.mil); scrapHas(); });
        ['wsSsGram', 'wsSsMileage'].forEach(id => on(id, 'input', scrapHas));
        enter(['wsSsGram', 'wsSsMileage', 'wsSsAmount'], addScrap);
        on('wsSsAddBtn', 'click', addScrap);
        // Hazırlanan kalemler
        document.querySelectorAll('#ueTypeSeg .ws-seg-btn').forEach(b => b.addEventListener('click', () => { $id('ue_entry_type').value = b.dataset.ueType; stageCalc(); }));
        [['ue_scrap_name', 'ue_scrap_mileage'], ['ue_bracelet_rate', 'ue_bracelet_mileage']].forEach(([a, b]) => on(a, 'change', event => { $id(b).value = input(event.target.selectedOptions[0].dataset.mil); stageCalc(); }));
        $id('wsOpHurdaPanel').addEventListener('input', stageCalc);
        $id('wsOpHurdaPanel').addEventListener('keydown', event => { if (event.key === 'Enter' && event.target.tagName === 'INPUT') { event.preventDefault(); stageAdd(); } });
        on('btnUnifiedAddRow', 'click', stageAdd);
        on('btnUnifiedSaveAll', 'click', stageSave);
        on('ue_pending_rows', 'click', event => { const b = event.target.closest('.ue-remove-row'); if (b) { S.stage.splice(Number(b.dataset.n), 1); renderStage(); } });
        // Nakit
        collect = pairing({a: 'wsCashAmount', ra: 'wsCollectDebtRate', b: 'wsCollectPayAmount', rb: 'wsCollectPayRate', cur: () => [$id('wsCashCurrencyDisplay').value || S.base, $id('wsCollectPayCur').value || S.base],
            after: P => { const {a, b} = P.values(); label('wsCollectPreview', a && b ? `${text(a, $id('wsCashCurrencyDisplay').value)} → ${text(b, $id('wsCollectPayCur').value)} · ${_('Cari değişmez')}` : ''); }});
        // Karşılık tutarı yazılınca asıl tutar değil kur değişir.
        const recalc = collect.recalc;
        collect.recalc = () => { if (collect.fixed === 'from') recalc(); };
        document.querySelectorAll('.ws-cash-dir-btn').forEach(b => b.addEventListener('click', () => { cashOut = b.dataset.dir === 'give'; cashChanged(false); }));
        on('wsCashAccount', 'change', () => { cashAccount(); cashChanged(); });
        on('wsCashCurrencyDisplay', 'change', () => cashChanged());
        on('wsCashAmount', 'input', () => cashChanged(false));
        on('wsCollectNow', 'change', () => { collect.fixed = 'from'; cashChanged(); });
        on('wsCollectAccount', 'change', () => { collectAccount(); collect.fixed = 'from'; cashChanged(); });
        on('wsCollectPayCur', 'change', () => { collect.fixed = 'from'; cashChanged(); });
        enter(['wsCashAmount', 'wsCashNote'], () => { if (!$id('wsBtnCashAddRow').disabled) addCash(); });
        on('wsBtnCashAddRow', 'click', addCash);
        // Fiş satırları ve ödeme
        const remove = event => {
            const target = event.target.closest('[data-remove],[data-bind]');
            if (!target) return;
            event.preventDefault();
            if (target.dataset.bind) openBindCard(target.dataset.bind);
            else run(target.tagName === 'BUTTON' ? target : null, async () => { S.draft = (await act('remove', {line_id: target.dataset.remove})).receipt; renderSlip(); });
        };
        on('sessionStepsList', 'click', remove);
        on('wsIspList', 'click', remove);
        on('wsIspCta', 'click', event => {
            const open = $id('wsIspCard').style.display === 'none';
            show('wsIspCard', open);
            event.currentTarget.setAttribute('aria-expanded', open);
            event.currentTarget.classList.toggle('is-open', open);
            wizard();
        });
        isp = pairing({a: 'wsIspHs', ra: 'wsIspRate', b: 'wsIspPayAmt', cur: () => [$id('wsIspAxis').value, $id('wsIspPayCur').value], after: P => {
            const {a, b} = P.values(), axis = $id('wsIspAxis').value, over = a > Math.abs(ispNet()) + 0.0005;
            label('wsIspHint', over ? _('Tutar mevcut bakiyeyi aşıyor.') : a ? `${_('Kalan')}: ${text(Math.abs(ispNet()) - a, axis)}` : '');
            $id('wsIspAddBtn').disabled = !(a && b && $id('wsIspCashbox').value) || over;
        }});
        on('wsIspAxis', 'change', ispAxis);
        on('wsIspPayCur', 'change', () => { fillAccounts($id('wsIspCashbox'), $id('wsIspPayCur').value); isp.reset(); });
        on('wsIspAddBtn', 'click', event => addLine(event.currentTarget, 'cash', {...isp.data(), settle: true, direction: ispNet() < 0 ? 'OUT' : 'IN', axis: $id('wsIspAxis').value, currency: $id('wsIspPayCur').value, account_id: $id('wsIspCashbox').value}));
        // Ürün karşılığı
        on('wsKrsScope', 'change', () => bindCalc('scope'));
        on('wsKrsHs', 'input', () => bindCalc());
        on('wsKrsRate', 'input', () => bindCalc());
        on('wsKrsTl', 'input', () => bindCalc('total'));
        const live = () => { $id('wsKrsRate').value = input(suggested('HS', $id('wsKrsCur').value)); bindCalc(); };
        on('wsKrsCur', 'change', live);
        on('wsKrsUseLive', 'click', event => { event.preventDefault(); live(); });
        on('wsKrsCancelBtn', 'click', closeBindCard);
        on('wsKrsSaveBtn', 'click', event => saveBound(event.currentTarget));
        on('wsKrsClearBtn', 'click', event => saveBound(event.currentTarget, true));
        // Sağ panel
        openPay = settleModal({p: 'dp', k: 'Debt', out: true, modal: 'hsDebtPayModal', form: 'hsDebtPayForm', submit: 'btnHsDebtPaySubmit', warn: 'hsdpFrontWarn'});
        openCollect = settleModal({p: 'sc', k: 'Recv', out: false, modal: 'supCollectModal', form: 'supCollectForm', submit: 'btnSupCollectSubmit', warn: 'scFrontWarn'});
        on('btnHsDebtPay', 'click', () => openPay());
        on('btnSupCollect', 'click', () => openCollect());
        on('wsCariBalances', 'click', event => { const b = event.target.closest('[data-cur]'); if (b) (b.dataset.out ? openPay : openCollect)(b.dataset.cur); });
        on('wsHeaderChips', 'click', event => { const chip = event.target.closest('[data-cur]'); if (chip) openConvert(chip.dataset.cur); });
        on('wsTotalsDetailsBtn', 'click', () => { $id('wsDetayGrp').open = true; $id('wsDetayGrp').querySelector('.ws-acc').open = true; $id('wsDetayGrp').scrollIntoView({block: 'nearest'}); });
        on('wsWizard', 'click', event => { const step = event.target.closest('[data-wz-target]'); if (step) $id(step.dataset.wzTarget).scrollIntoView({behavior: 'smooth', block: 'nearest'}); });
        on('wsFisDate', 'change', event => {
            if (S.draft) run(null, async () => { S.draft = (await act('set', {receipt_id: S.draft.id, date: event.target.value || today()})).receipt; renderSlip(); });
        });
        // Geçmiş çekmecesi
        const drawers = ['wsHistAcc', 'wsFisPreviewAcc', 'wsSupplierHistoryAcc'].map($id);
        const drawer = () => { $id('wsDrawerBackdrop').hidden = !(window.matchMedia('(min-width: 992px)').matches && drawers.some(d => d.open)); };
        const closeDrawers = () => { drawers.forEach(d => { d.open = false; }); drawer(); };
        drawers.forEach(d => d.addEventListener('toggle', () => {
            if (d.open) {
                drawers.forEach(x => { if (x !== d) x.open = false; });
                if (d.id === 'wsHistAcc') { hist.page = 1; loadHistory(); }
                if (d.id === 'wsSupplierHistoryAcc') supplierHistory();
            }
            drawer();
        }));
        on('wsDrawerBackdrop', 'click', closeDrawers);
        box.addEventListener('keydown', event => { if (event.key === 'Escape' && !$id('wsDrawerBackdrop').hidden) { event.stopPropagation(); closeDrawers(); } }, true);
        ['wshDateFrom', 'wshDateTo', 'wshStatus', 'wshDirection', 'wshOnlySupplier'].forEach(id => on(id, 'change', () => { hist.page = 1; loadHistory(); }));
        let wait;
        on('wshSearch', 'input', () => { clearTimeout(wait); wait = setTimeout(() => { hist.page = 1; loadHistory(); }, 300); });
        on('wshPrev', 'click', () => { hist.page -= 1; loadHistory(); });
        on('wshNext', 'click', () => { hist.page += 1; loadHistory(); });
        on('wsHistAcc', 'click', event => {
            const target = event.target.closest('[data-detail],[data-print],[data-resume],[data-discard]');
            if (!target) return;
            const d = target.dataset;
            if (d.detail) openDetail(d.detail);
            else if (d.print) openPrint(d.print);
            else if (d.discard) run(target, async () => {
                if (!await ask(_('Taslak iptal edilsin mi?'), _('Taslaktaki satırlar silinir.'), _('Taslağı İptal Et'))) return;
                await act('discard', {receipt_id: d.discard});
                if (S.draft && S.draft.id === d.discard) { S.draft = null; renderSlip(); }
                loadHistory();
            });
            else run(target, async () => {
                const r = (await read(receiptUrl(cfg.urls.receipt, d.resume))).receipt;
                if (r.supplier_id && r.supplier_id !== S.supplier) { await selectSupplier(r.supplier_id); fillSuppliers(); }
                S.draft = r;
                S.last = null;
                closeDrawers();
                startSlip('mal-aldik');
            });
        });
        // Alt çubuk
        on('wsBtnFisRefresh', 'click', clearSlip);
        on('wsBtnFinalizeFis', 'click', openConfirm);
        on('btnConfirmComplete', 'click', complete);
        on('wsBtnPrint', 'click', () => openPrint(S.last.id));
        on('wsBtnDetail', 'click', () => openDetail(S.last.id));
        box.addEventListener('hidden.bs.modal', event => { if (event.target === box) run(null, () => refresh()); });
    }

    // ── Başlangıç ──
    (async function start() {
        bindPage();
        bindAdjust();
        bindVirman();
        bindResults();
        bindBind();
        bindWorkspace();
        const query = new URLSearchParams(window.location.search);
        await run(null, async () => {
            Object.assign(S, await read(cfg.urls.state));
            if (supplierOf(query.get('supplier'))) S.supplier = query.get('supplier');
            await refresh(false);
        });
        if (query.get('receipt')) openDetail(query.get('receipt'));
        else if (Object.hasOwn(OPS, query.get('op')) && current()) openWorkspace(query.get('op'));
    }());
}());
