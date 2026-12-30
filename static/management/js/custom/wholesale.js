/* Toptan işlem ekranı. Tutar kuralları sunucudadır; buradaki hesaplar yalnız ön izlemedir. */
(function () {
    'use strict';
    const cfg = window.WS_CONFIG, T = cfg.t, esc = window.kpEscape;
    const $ = (selector, root = document) => root.querySelector(selector);
    const main = $('#wsMain'), dialog = $('#wsDialog');
    const CASH = ['EUR', 'USD', 'GBP', 'CHF'];
    const S = {suppliers: [], accounts: [], drafts: [], rates: {}, axes: [], base: 'EUR', can: {},
        supplier: null, draft: null, tab: 'IN', page: 1};

    // ── Sayı ve metin ──
    const places = unit => (unit === 'HS' ? 3 : 2);
    const unitName = unit => (unit === 'HS' ? T.has : unit);
    function fmt(value, unit) {
        return Number(value || 0).toLocaleString(window.KP_LOCALE, {
            minimumFractionDigits: 2, maximumFractionDigits: unit === undefined ? 6 : places(unit)});
    }
    const money = (value, unit) => `<span class="ws-num">${fmt(value, unit)} ${esc(unitName(unit))}</span>`;
    /** Kullanıcının yazdığı sayı → "1234.5"; bozuksa ''. Tek noktalı değer ondalık sayılır. */
    function raw(text) {
        let s = String(text ?? '').replace(/\s/g, '');
        const comma = s.lastIndexOf(','), dot = s.lastIndexOf('.');
        if (comma >= 0 && dot >= 0) s = comma > dot ? s.replace(/\./g, '').replace(',', '.') : s.replace(/,/g, '');
        else if (comma >= 0) s = window.KP_LANG === 'en' && /^\d{1,3}(,\d{3})+$/.test(s) ? s.replace(/,/g, '') : s.replace(',', '.');
        else if ((s.match(/\./g) || []).length > 1) s = s.replace(/\./g, '');
        return /^\d+(\.\d+)?$/.test(s) ? s : '';
    }
    const input = value => (value === '' || value == null ? '' : String(value).replace('.', window.KP_LANG === 'en' ? '.' : ','));
    const round = (value, unit) => Number(value).toFixed(places(unit));
    const key = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now() + '-' + Math.random().toString(36).slice(2));
    const entries = nets => Object.entries(nets || {}).filter(([, v]) => Number(v));
    const signed = nets => entries(nets).map(([u, v]) =>
        `<div class="${v < 0 ? 'ws-debt' : 'ws-credit'}">${Number(v) > 0 ? '+' : ''}${money(v, u)}</div>`).join('') || '–';
    const plain = nets => entries(nets).map(([u, v]) => `<div>${money(v, u)}</div>`).join('') || '–';
    const byId = id => S.suppliers.find(s => s.id === id);

    // ── Sunucu ──
    async function answer(response) {
        const body = await response.json().catch(() => null);
        // JSON yerine sayfa dönmesi: oturum kapanmış, giriş ekranına yönlendirilmiş demektir.
        if (!body) throw new Error(response.redirected || response.status === 403 ? T.expired : T.failed);
        if (!response.ok || !body.result) throw new Error(body.error_msg || T.failed);
        return body;
    }
    async function read(url, query) {
        const response = await fetch(url + (query ? '?' + new URLSearchParams(query) : ''), {headers: {'X-Requested-With': 'XMLHttpRequest'}});
        return answer(response);
    }
    async function act(name, data) {
        const response = await fetch(cfg.urls.action.replace('__name__', name), {
            method: 'POST', body: JSON.stringify(data),
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': cfg.csrf, 'X-Requested-With': 'XMLHttpRequest'}});
        const body = await answer(response);
        if (body.state) Object.assign(S, body.state);
        return body;
    }
    /** Düğmeyi kilitler, hatayı formun içinde gösterir. */
    async function run(root, work) {
        const buttons = [...root.querySelectorAll('button')].filter(b => !b.disabled), box = $('.ws-error', root);
        buttons.forEach(b => { b.disabled = true; });
        if (box) box.textContent = '';
        try {
            return await work();
        } catch (error) {
            if (box) box.textContent = error.message;
            else Swal.fire({icon: 'error', text: error.message, confirmButtonText: T.ok});
            return null;
        } finally {
            buttons.forEach(b => { b.disabled = false; });
        }
    }
    const confirmAsk = async (text, yes) => (await Swal.fire({
        text, icon: 'question', showCancelButton: true, confirmButtonText: yes, cancelButtonText: T.back})).isConfirmed;
    const done = text => Swal.fire({toast: true, position: 'top-end', icon: 'success', title: text, timer: 2500, showConfirmButton: false});

    // ── Form parçaları ──
    const field = (label, name, value = '', extra = '') =>
        `<label class="ws-field"><span>${esc(label)}</span><input name="${name}" value="${esc(value)}" autocomplete="off" ${extra}></label>`;
    const number = (label, name, value = '', extra = '') => field(label, name, input(value), `inputmode="decimal" ${extra}`);
    const select = (label, name, options, value) =>
        `<label class="ws-field"><span>${esc(label)}</span><select name="${name}">${options.map(([v, t]) =>
            `<option value="${esc(v)}"${v === value ? ' selected' : ''}>${esc(t)}</option>`).join('')}</select></label>`;
    const units = (withHas = true) => S.axes.filter(u => withHas || u !== 'HS').map(u => [u, unitName(u)]);
    const val = (form, name) => (form.elements[name] ? form.elements[name].value : '');
    const numberOf = (form, name) => raw(val(form, name));
    const accountOptions = currency => S.accounts.filter(a => currency in a.balances)
        .map(a => [a.id, `${a.name} (${fmt(a.balances[currency], currency)} ${currency})`]);
    function fillAccounts(form, currency, name = 'account_id') {
        const box = form.elements[name], old = box.value, options = accountOptions(currency);
        box.innerHTML = options.length ? options.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join('')
            : `<option value="">${esc(T.noAccount)}</option>`;
        if (options.some(([v]) => v === old)) box.value = old;
    }

    // ── Kur alanı: HAS varsa fiyat gram ya da kilo üzerinden yazılır ──
    const rateHtml = () => `<div class="ws-grid" data-rate>
        ${number(T.rate, 'rate')}
        <label class="ws-field" data-gold><span>${esc(T.rateUnit)}</span><select name="unit"><option value="g">${esc(T.perGram)}</option><option value="kg">${esc(T.perKilo)}</option></select></label>
        <label class="ws-check" data-gold><input type="checkbox" name="factor"> ${esc(T.factor)}</label></div>`;
    function suggested(from, to, unit) {
        const a = S.rates[from], b = S.rates[to];
        if (!a || !b || !Number(a.buy) || !Number(b.buy)) return '';
        const gold = from === 'HS' || to === 'HS';
        // HAS'ta kur her zaman 1 HAS'ın para karşılığıdır.
        const value = to === 'HS' ? b.buy / a.buy : a.buy / b.buy;
        return (value * (gold && unit === 'kg' ? 1000 : 1)).toFixed(gold ? 2 : 6).replace(/0+$/, '').replace(/\.$/, '');
    }
    function setupRate(form, from, to, reset) {
        const same = from === to, gold = !same && (from === 'HS' || to === 'HS');
        $('[data-rate]', form).hidden = same;
        form.querySelectorAll('[data-gold]').forEach(el => { el.hidden = !gold; });
        const label = $('[name=rate]', form).previousElementSibling, cash = from === 'HS' ? to : from;
        label.textContent = gold ? `1 ${form.elements.unit.value === 'kg' ? 'kg' : 'g'} ${T.has} = … ${cash}` : `1 ${from} = … ${to}`;
        if (reset) {
            if (!gold) { form.elements.unit.value = 'g'; form.elements.factor.checked = false; }
            form.elements.rate.value = same ? '1' : input(suggested(from, to, form.elements.unit.value));
        }
    }
    const rateData = form => ({rate: numberOf(form, 'rate'), unit: val(form, 'unit'), factor: form.elements.factor.checked ? '0.995' : '1'});
    function converted(form, from, to, amount, fixed) {
        const r = rateData(form), rate = Number(r.rate);
        if (from === to) return [Number(amount), Number(amount)];
        if (!rate || !Number(amount)) return null;
        let multiplier = rate;
        if (from === 'HS' || to === 'HS') {
            const perHas = rate / (r.unit === 'kg' ? 1000 : 1) / Number(r.factor);
            multiplier = from === 'HS' ? perHas : 1 / perHas;
        }
        return fixed === 'to' ? [amount / multiplier, Number(amount)] : [Number(amount), amount * multiplier];
    }

    // ── Tedarikçi listesi ──
    function renderSuppliers() {
        const query = $('#wsSupplierSearch').value.trim().toLocaleLowerCase(window.KP_LOCALE);
        const rows = S.suppliers.filter(s => `${s.name} ${s.person} ${s.phone}`.toLocaleLowerCase(window.KP_LOCALE).includes(query));
        const current = S.supplier || '';
        $('#wsSuppliers').innerHTML = `<li><button type="button" data-supplier="" aria-current="${!current}"><strong>${esc(T.allSuppliers)}</strong></button></li>`
            + rows.map(s => `<li><button type="button" data-supplier="${s.id}" aria-current="${s.id === current}">
                <strong>${esc(s.name)}</strong>${entries(s.nets).length ? signed(s.nets) : `<span class="ws-dim">${esc(T.noBalance)}</span>`}</button></li>`).join('')
            + (rows.length ? '' : `<li class="ws-empty">${esc(T.noSupplier)}</li>`);
    }

    // ── Hesap ekranı ──
    function renderHome() {
        S.draft = null;
        const s = byId(S.supplier);
        const drafts = S.drafts.filter(d => !s || d.supplier_id === s.id);
        const canSettle = s && S.can.settle;
        const debts = entries(s && s.nets).filter(([, v]) => v < 0), credits = entries(s && s.nets).filter(([, v]) => v > 0);
        const group = (title, rows, cls) => rows.length ? `<div><span class="ws-dim">${esc(title)}</span>${rows.map(([u, v]) =>
            `<b class="${cls}">${money(Math.abs(v), u)}</b>`).join('')}</div>` : '';
        main.innerHTML = `
          <div class="ws-row between"><h2>${esc(s ? s.name : T.allSuppliers)}</h2>
            <button type="button" class="ws-btn primary" data-do="open">${esc(T.newDeal)}</button></div>
          ${s ? `<div class="ws-balances">${group(T.weOwe, debts, 'ws-debt')}${group(T.theyOwe, credits, 'ws-credit')}
              ${debts.length + credits.length ? '' : `<p class="ws-dim">${esc(T.noBalance)}</p>`}</div>
            <div class="ws-row">
              ${canSettle ? `<button type="button" class="ws-btn" data-do="pay" ${debts.length ? '' : 'disabled'}>${esc(T.pay)}</button>
              <button type="button" class="ws-btn" data-do="collect" ${credits.length ? '' : 'disabled'}>${esc(T.collect)}</button>` : ''}
              <button type="button" class="ws-btn" data-do="convert" ${entries(s.nets).length ? '' : 'disabled'}>${esc(T.convert)}</button>
              <button type="button" class="ws-btn" data-do="binding">${esc(T.binding)}</button>
              <button type="button" class="ws-btn" data-do="virman" ${entries(s.nets).length ? '' : 'disabled'}>${esc(T.virman)}</button>
              ${S.can.adjust ? `<button type="button" class="ws-btn" data-do="adjust">${esc(T.adjust)}</button>` : ''}
            </div>` : ''}
          ${drafts.length ? `<section><h3>${esc(T.drafts)}</h3><div class="ws-row">${drafts.map(d =>
            `<button type="button" class="ws-btn small" data-draft="${d.id}">${esc(d.supplier || T.noSupplierYet)} · ${esc(d.at)}</button>`).join('')}</div></section>` : ''}
          <form class="ws-grid" id="wsFilter">
            ${field(T.search, 'q', '', `placeholder="${esc(T.searchHint)}"`)}
            ${select(T.kind, 'kind', [['', T.all], ...cfg.kinds], '')}
            ${select(T.status, 'status', [['', T.all], ...cfg.statuses], '')}
            <label class="ws-field"><span>${esc(T.from)}</span><input type="date" name="from"></label>
            <label class="ws-field"><span>${esc(T.to)}</span><input type="date" name="to"></label>
            <button type="button" class="ws-btn" data-do="export">${esc(T.excel)}</button>
          </form>
          <div class="ws-summary" id="wsSummary"></div>
          <div class="ws-scroll"><table class="ws-table"><thead><tr><th>${esc(T.date)}</th><th>${esc(T.kind)}</th>
            <th>${esc(T.supplier)}</th><th class="opt">${esc(T.note)}</th><th class="r">${esc(T.effect)}</th><th class="opt">${esc(T.status)}</th></tr></thead>
            <tbody id="wsRows"><tr><td colspan="6" class="ws-empty">${esc(T.loading)}</td></tr></tbody></table></div>
          <button type="button" class="ws-btn" data-do="more" id="wsMore" hidden>${esc(T.more)}</button>`;
        S.page = 1;
        loadRows();
    }
    const filters = () => {
        const data = Object.fromEntries(new FormData($('#wsFilter')));
        if (S.supplier) data.supplier = S.supplier;
        return Object.fromEntries(Object.entries(data).filter(([, v]) => v));
    };
    let loading = 0;
    async function loadRows() {
        const ticket = ++loading, first = S.page === 1;
        try {
            const body = await read(cfg.urls.receipts, {...filters(), page: S.page});
            if (ticket !== loading || !$('#wsRows')) return;
            const html = body.data.map(r => `<tr data-open="${r.id}" class="${r.status === 'CANCELED' ? 'off' : ''}">
                <td class="ws-num">${esc(r.at)}</td><td><button type="button" class="ws-btn small" data-open="${r.id}">${esc(r.kind_label)}</button></td>
                <td>${esc(r.supplier)}${r.target ? ` → ${esc(r.target)}` : ''}<div class="ws-dim">${esc(r.no)}</div></td>
                <td class="opt">${esc(r.note)}</td><td class="r">${signed(r.effect)}</td><td class="opt">${esc(r.status_label)}</td></tr>`).join('');
            if (first) {
                $('#wsRows').innerHTML = html || `<tr><td colspan="6" class="ws-empty">${esc(T.noRows)}</td></tr>`;
                const box = (title, nets, show) => `<div><span>${esc(title)}</span>${show(nets)}</div>`;
                $('#wsSummary').innerHTML = box(T.received, body.summary.received, plain) + box(T.given, body.summary.given, plain)
                    + box(T.other, body.summary.other, signed) + box(T.net, body.summary.net, signed);
            } else $('#wsRows').insertAdjacentHTML('beforeend', html);
            $('#wsMore').hidden = !body.more;
        } catch (error) {
            if (ticket === loading && $('#wsRows')) $('#wsRows').innerHTML = `<tr><td colspan="6" class="ws-empty">${esc(error.message)}</td></tr>`;
        }
    }

    // ── Pencereler ──
    function open(title, html) {
        dialog.innerHTML = `<header><h2>${esc(title)}</h2><button type="button" class="ws-btn small" data-close>${esc(T.close)}</button></header>${html}`;
        if (!dialog.open) dialog.showModal();
        return $('form', dialog);
    }
    const foot = label => `<div class="ws-error" role="alert"></div><div><button type="submit" class="ws-btn primary">${esc(label)}</button></div>`;
    function finish(text) {
        dialog.close();
        renderSuppliers();
        renderHome();
        done(text);
    }
    function onForm(form, update, submit) {
        form.addEventListener('input', event => update(event.target.name));
        form.addEventListener('submit', event => { event.preventDefault(); run(form, submit); });
        update('');
    }

    /** Ödeme / tahsilat alanları; hem pencerede hem fiş içinde kullanılır. */
    const settleHtml = nets => `<div class="ws-grid">
        ${select(T.balance, 'axis', nets.map(([u, v]) => [u, `${unitName(u)}: ${fmt(Math.abs(v), u)}`]), nets[0][0])}
        ${select(T.cashCurrency, 'currency', units(false), S.base)}${select(T.account, 'account_id', [], '')}</div>${rateHtml()}
        <div class="ws-grid">${number(T.balancePart, 'axis_amount', Math.abs(nets[0][1]))}${number(T.cashAmount, 'cash_amount')}</div>`;
    function settleUpdate(form, nets, changed) {
        const axis = val(form, 'axis'), currency = val(form, 'currency');
        if (['', 'axis', 'currency', 'unit'].includes(changed)) setupRate(form, axis, currency, true);
        if (['', 'currency'].includes(changed)) fillAccounts(form, currency);
        if (changed === 'axis') { form.elements.axis_amount.value = input(Math.abs(nets.find(([u]) => u === axis)[1])); form.dataset.fixed = 'from'; }
        if (changed === 'cash_amount') form.dataset.fixed = 'to';
        if (changed === 'axis_amount') form.dataset.fixed = 'from';
        const fixed = form.dataset.fixed || 'from';
        const pair = converted(form, axis, currency, numberOf(form, fixed === 'to' ? 'cash_amount' : 'axis_amount'), fixed);
        if (fixed === 'to') form.elements.axis_amount.value = pair ? input(round(pair[0], axis)) : '';
        else form.elements.cash_amount.value = pair ? input(round(pair[1], currency)) : '';
    }
    const settleData = form => {
        const fixed = form.dataset.fixed || 'from';
        return {axis: val(form, 'axis'), currency: val(form, 'currency'), account_id: val(form, 'account_id'), fixed,
            amount: numberOf(form, fixed === 'to' ? 'cash_amount' : 'axis_amount'), ...rateData(form)};
    };

    const dialogs = {
        settle(out) {
            const s = byId(S.supplier), nets = entries(s.nets).filter(([, v]) => (out ? v < 0 : v > 0)), id = key();
            const form = open(out ? T.pay : T.collect, `<form class="ws-form">${settleHtml(nets)}${field(T.note, 'note')}${foot(out ? T.pay : T.collect)}</form>`);
            onForm(form, changed => settleUpdate(form, nets, changed), async () => {
                await act('settle', {...settleData(form), supplier_id: s.id, direction: out ? 'OUT' : 'IN', note: val(form, 'note'), key: id});
                finish(out ? T.paid : T.collected);
            });
        },
        exchange(limited) {
            const s = byId(S.supplier), nets = entries(s.nets), id = key();
            const from = limited ? nets.map(([u, v]) => [u, `${v < 0 ? T.weOwe : T.theyOwe}: ${fmt(Math.abs(v), u)} ${unitName(u)}`]) : units();
            const start = limited ? nets[0][0] : S.base;
            const form = open(limited ? T.convert : T.binding, `<form class="ws-form">${limited ? '' : `<p class="ws-dim">${esc(T.bindingHint)}</p>`}
                <div class="ws-grid">${select(limited ? T.convertFrom : T.bindGive, 'from', from, start)}
                ${select(limited ? T.convertTo : T.bindTake, 'to', units(), start === 'HS' ? S.base : 'HS')}</div>${rateHtml()}
                <div class="ws-grid">${number(T.amount, 'from_amount', limited ? Math.abs(nets[0][1]) : '')}${number(T.equals, 'to_amount')}</div>
                ${field(T.note, 'note')}${foot(limited ? T.convert : T.bind)}</form>`);
            const net = unit => Number(s.nets[unit] || 0);
            onForm(form, changed => {
                if (val(form, 'from') === val(form, 'to')) {
                    // Aynı birim çevrilemez; kullanıcının değiştirmediği taraf kayar.
                    const other = changed === 'to' ? 'from' : 'to', current = val(form, changed === 'to' ? 'to' : 'from');
                    const free = [...form.elements[other].options].map(o => o.value).filter(u => u !== current);
                    form.elements[other].value = free.includes(S.base) ? S.base : free[0] || current;
                }
                const a = val(form, 'from'), b = val(form, 'to');
                if (changed === 'from' && limited) { form.elements.from_amount.value = input(Math.abs(net(a))); form.dataset.fixed = 'from'; }
                if (['', 'from', 'to', 'unit'].includes(changed)) setupRate(form, a, b, true);
                if (changed === 'unit') form.elements.factor.checked = val(form, 'unit') === 'kg';
                $('[name=from_amount]', form).previousElementSibling.textContent = `${T.amount} (${unitName(a)})`;
                $('[name=to_amount]', form).previousElementSibling.textContent = `${T.equals} (${unitName(b)})`;
                if (changed === 'from_amount') form.dataset.fixed = 'from';
                if (changed === 'to_amount') form.dataset.fixed = 'to';
                const fixed = form.dataset.fixed || 'from';
                const pair = a === b ? null : converted(form, a, b, numberOf(form, fixed === 'to' ? 'to_amount' : 'from_amount'), fixed);
                if (fixed === 'to') form.elements.from_amount.value = pair ? input(round(pair[0], a)) : '';
                else form.elements.to_amount.value = pair ? input(round(pair[1], b)) : '';
            }, async () => {
                const fixed = form.dataset.fixed || 'from', a = val(form, 'from');
                await act('exchange', {supplier_id: s.id, from: a, to: val(form, 'to'), fixed, limited,
                    side: !limited || net(a) < 0 ? 'PAYABLE' : 'RECEIVABLE', note: val(form, 'note'), key: id,
                    amount: numberOf(form, fixed === 'to' ? 'to_amount' : 'from_amount'), ...rateData(form)});
                finish(limited ? T.converted : T.bound);
            });
        },
        virman() {
            const s = byId(S.supplier), nets = entries(s.nets), id = key();
            const form = open(T.virman, `<form class="ws-form"><p class="ws-dim">${esc(T.virmanHint)}</p>
                ${select(T.targetSupplier, 'target_id', S.suppliers.filter(x => x.id !== s.id).map(x => [x.id, x.name]), '')}
                <div class="ws-grid">${nets.map(([u, v]) => number(`${v < 0 ? T.weOwe : T.theyOwe} (${unitName(u)}: ${fmt(Math.abs(v), u)})`, `n_${u}`)).join('')}</div>
                <div class="ws-result" data-preview></div>${field(T.note, 'note')}${foot(T.transfer)}</form>`);
            const items = () => nets.map(([u]) => ({currency: u, amount: numberOf(form, `n_${u}`)})).filter(i => Number(i.amount));
            onForm(form, () => {
                const target = byId(val(form, 'target_id'));
                $('[data-preview]', form).innerHTML = target && items().length ? items().map(i => {
                    const sign = Number(s.nets[i.currency]) < 0 ? -1 : 1;
                    return `<div>${esc(s.name)}: ${money(s.nets[i.currency] - sign * i.amount, i.currency)} · ${esc(target.name)}: ${money(Number(target.nets[i.currency] || 0) + sign * i.amount, i.currency)}</div>`;
                }).join('') : '';
            }, async () => {
                await act('virman', {supplier_id: s.id, target_id: val(form, 'target_id'), items: items(), note: val(form, 'note'), key: id});
                finish(T.transferred);
            });
        },
        adjust() {
            const s = byId(S.supplier), id = key();
            const form = open(T.adjust, `<form class="ws-form"><p class="ws-dim">${esc(T.adjustHint)}</p><div class="ws-grid">
                ${select(T.unit, 'currency', units(), 'HS')}${select(T.side, 'side', [['PAYABLE', T.weOwe], ['RECEIVABLE', T.theyOwe]], 'PAYABLE')}
                ${number(T.newBalance, 'target')}</div><div class="ws-result" data-preview></div>${field(T.reason, 'note', '', 'required minlength="3"')}${foot(T.save)}</form>`);
            onForm(form, () => {
                const unit = val(form, 'currency');
                $('[data-preview]', form).innerHTML = `${esc(T.currentBalance)}: ${money(s.nets[unit] || 0, unit)}`;
            }, async () => {
                await act('adjust', {supplier_id: s.id, currency: val(form, 'currency'), side: val(form, 'side'),
                    target: numberOf(form, 'target') || '0', note: val(form, 'note'), key: id});
                finish(T.saved);
            });
        },
        newSupplier() {
            const form = open(T.newSupplier, `<form class="ws-form"><div class="ws-grid">${field(T.company, 'company_name', '', 'required')}
                ${field(T.firstName, 'person_name')}${field(T.lastName, 'person_surname')}${field(T.phone, 'phone', '', 'type="tel"')}</div>${foot(T.save)}</form>`);
            onForm(form, () => {}, async () => {
                const response = await fetch(cfg.urls.supplierAdd, {method: 'POST', body: new FormData(form),
                    headers: {'X-CSRFToken': cfg.csrf, 'X-Requested-With': 'XMLHttpRequest'}});
                const body = await answer(response);
                Object.assign(S, await read(cfg.urls.state));
                S.supplier = body.supplier_id;
                finish(T.saved);
            });
        },
    };

    // ── Fiş ayrıntısı ──
    const effectLine = l => `<span class="ws-num ${l.effect < 0 ? 'ws-debt' : 'ws-credit'}">${Number(l.effect) > 0 ? '+' : ''}${fmt(l.effect, l.effect_unit)} ${esc(unitName(l.effect_unit))}</span>`;
    function lineInfo(l) {
        if (l.cash) return `${fmt(l.cash_amount, l.cash_currency)} ${esc(l.cash_currency)}`;
        return [Number(l.piece) && !(Number(l.gram) && l.piece === 1) ? `${l.piece} ${esc(T.pcs)}` : '', Number(l.gram) ? `${fmt(l.gram, 'HS')} g` : '',
            Number(l.mileage) ? `${fmt(l.mileage)} ‰` : '', Number(l.labor_mileage) ? `+${fmt(l.labor_mileage)} ‰` : ''].filter(Boolean).join(' · ');
    }
    async function showReceipt(id) {
        let r;
        try {
            r = (await read(cfg.urls.receipt.replace(cfg.zero, id))).receipt;
        } catch (error) {
            Swal.fire({icon: 'error', text: error.message, confirmButtonText: T.ok});
            return;
        }
        const x = r.meta.exchange, balances = Object.entries(r.meta.balances || {});
        open(`${r.kind_label} · ${r.no}`, `<div class="ws-form">
            <div>${esc(r.supplier)}${r.target ? ` → ${esc(r.target)}` : ''}<div class="ws-dim">${esc(r.at)} · ${esc(r.employee)} · ${esc(r.status_label)}</div>
            ${r.note ? `<div>${esc(r.note)}</div>` : ''}${r.canceled_at ? `<div class="ws-debt">${esc(r.canceled_at)} ${esc(r.cancel_reason)}</div>` : ''}</div>
            ${r.lines.length ? `<ul class="ws-lines">${r.lines.map(l => `<li><div><strong>${esc(l.name)}</strong> <span class="ws-dim">${esc(l.label)}${l.canceled ? ' · ' + esc(T.canceled) : ''}</span>
                <div class="ws-dim">${lineInfo(l)}${l.note ? ' · ' + esc(l.note) : ''}</div>
                ${l.bound ? `<div>${esc(T.boundFor)}: ${money(l.bound.amount, l.bound.currency)} (${fmt(l.bound.rate)})</div>` : ''}
                ${!l.cash && !l.canceled && l.effect_unit === 'HS' ? `<button type="button" class="ws-btn small" data-bind="${l.id}" data-hs="${l.hs}">${esc(l.bound ? T.unbindPrice : T.bindPrice)}</button>` : ''}</div>
                <div>${effectLine(l)}</div></li>`).join('')}</ul>`
            : `<ul class="ws-lines">${r.moves.map(m => `<li><div>${esc(m.supplier)}</div>${effectLine({effect: m.amount, effect_unit: m.unit})}</li>`).join('')}</ul>`}
            ${x ? `<div>${money(x.from_amount, x.from)} = ${money(x.to_amount, x.to)} <span class="ws-dim">(${esc(T.rate)} ${fmt(x.rate)}${x.unit === 'kg' ? ' / kg' : ''}${x.factor !== '1' ? ' × 0,995' : ''})</span></div>` : ''}
            ${balances.length ? `<table class="ws-table"><thead><tr><th>${esc(T.unit)}</th><th class="r">${esc(T.before)}</th><th class="r">${esc(T.after)}</th></tr></thead><tbody>${balances.map(([u, [b, a]]) =>
                `<tr><td>${esc(unitName(u))}</td><td class="r ws-num">${fmt(b, u)}</td><td class="r ws-num">${fmt(a, u)}</td></tr>`).join('')}</tbody></table>` : ''}
            <div class="ws-row"><a class="ws-btn" target="_blank" rel="noopener" href="${cfg.urls.print.replace(cfg.zero, r.id)}">${esc(T.print)}</a>
            <a class="ws-btn" target="_blank" rel="noopener noreferrer" href="${esc(r.whatsapp)}">WhatsApp</a>
            ${S.can.cancel && !r.blocked ? `<button type="button" class="ws-btn danger" data-cancel="${r.id}">${esc(T.cancelReceipt)}</button>` : ''}</div>
            ${r.blocked && r.status !== 'CANCELED' ? `<p class="ws-dim">${esc(r.blocked)}</p>` : ''}</div>`);
        dialog.dataset.receipt = r.id;
    }
    async function bindPrice(button) {
        const receipt = dialog.dataset.receipt;
        if (button.textContent === T.unbindPrice) {
            await run(dialog, () => act('bind', {line_id: button.dataset.bind, clear: true}));
            return showReceipt(receipt);
        }
        const hs = Number(button.dataset.hs);
        const form = open(T.bindPrice, `<form class="ws-form"><p class="ws-dim">${esc(T.bindPriceHint)}</p><div class="ws-grid">${select(T.cashCurrency, 'currency', units(false), S.base)}
            ${number(T.rate, 'rate')}</div><div class="ws-result" data-preview></div>${foot(T.save)}</form>`);
        onForm(form, changed => {
            const currency = val(form, 'currency');
            if (['', 'currency'].includes(changed)) form.elements.rate.value = input(suggested('HS', currency, 'g'));
            $('[data-preview]', form).innerHTML = `${money(hs, 'HS')} = ${money(hs * numberOf(form, 'rate'), currency)}`;
        }, async () => {
            await act('bind', {line_id: button.dataset.bind, currency: val(form, 'currency'), rate: numberOf(form, 'rate')});
            showReceipt(receipt);
        });
        return null;
    }
    async function cancelReceipt(id) {
        const asked = await Swal.fire({target: dialog, text: T.cancelAsk, input: 'text', inputPlaceholder: T.reason, icon: 'warning',
            showCancelButton: true, confirmButtonText: T.cancelReceipt, cancelButtonText: T.back});
        if (!asked.isConfirmed) return;
        try {
            await act('cancel', {receipt_id: id, reason: asked.value});
            finish(T.canceled);
        } catch (error) {
            Swal.fire({target: dialog, icon: 'error', text: error.message, confirmButtonText: T.ok});
        }
    }

    // ── İşlem Yap ──
    const TABS = [['IN', T.tabIn], ['OUT', T.tabOut], ['POOL', T.tabPool], ['RETURN', T.tabReturn], ['CASH', T.tabCash], ['SETTLE', T.tabSettle]];
    function renderWork() {
        main.innerHTML = `<div class="ws-row between"><h2>${esc(T.newDeal)}</h2><button type="button" class="ws-btn" data-do="home">${esc(T.backToList)}</button></div>
          <div class="ws-work"><div class="ws-form"><div class="ws-seg" role="group">${TABS.map(([id, label]) =>
            `<button type="button" data-tab="${id}" aria-pressed="${S.tab === id}">${esc(label)}</button>`).join('')}</div><div id="wsTab"></div></div>
          <aside class="ws-slip" id="wsSlip"></aside></div>`;
        renderSlip();
        renderTab();
    }
    function renderSlip() {
        const d = S.draft, box = $('#wsSlip');
        if (!box) return;
        const changed = [...new Set([...Object.keys(d.before || {}), ...Object.keys(d.after || {})])];
        box.innerHTML = `<div class="ws-row between"><h3>${esc(T.slip)}</h3><span class="ws-dim ws-num">${esc(d.no)}</span></div>
            ${select(T.supplier, 'slip_supplier', [['', T.chooseSupplier], ...S.suppliers.map(s => [s.id, s.name])], d.supplier_id)}
            ${d.lines.length ? `<ul class="ws-lines">${d.lines.map(l => `<li><div><strong>${esc(l.name)}</strong> <span class="ws-dim">${esc(l.label)}</span>
                <div class="ws-dim">${lineInfo(l)}${l.note ? ' · ' + esc(l.note) : ''}</div></div>
                <div>${effectLine(l)}<div style="text-align:right"><button type="button" class="ws-btn small danger" data-remove="${l.id}" aria-label="${esc(T.remove)}: ${esc(l.name)}">${esc(T.remove)}</button></div></div></li>`).join('')}</ul>`
            : `<p class="ws-dim">${esc(T.emptySlip)}</p>`}
            ${d.supplier_id && changed.length ? `<table class="ws-table"><thead><tr><th>${esc(T.unit)}</th><th class="r">${esc(T.before)}</th><th class="r">${esc(T.after)}</th></tr></thead><tbody>${changed.map(u =>
                `<tr><td>${esc(unitName(u))}</td><td class="r ws-num">${fmt((d.before || {})[u], u)}</td><td class="r ws-num">${fmt((d.after || {})[u], u)}</td></tr>`).join('')}</tbody></table>` : ''}
            ${field(T.note, 'slip_note', d.note)}<div class="ws-error" role="alert"></div>
            <div class="ws-row"><button type="button" class="ws-btn primary" data-do="complete" ${d.lines.length && d.supplier_id ? '' : 'disabled'}>${esc(T.complete)}</button>
            <button type="button" class="ws-btn danger" data-do="discard">${esc(T.discard)}</button></div>`;
    }
    async function addLine(form, action, data) {
        const body = await act(action, {...data, receipt_id: S.draft.id});
        S.draft = body.receipt;
        renderSlip();
        renderTab();
    }
    const needSupplier = box => {
        if (S.draft.supplier_id) return false;
        box.innerHTML = `<p class="ws-empty">${esc(T.chooseSupplierFirst)}</p>`;
        return true;
    };
    const pricing = () => `<div class="ws-grid">${select(T.pricedIn, 'price_currency', units(), 'HS')}${number(T.totalPrice, 'price')}</div>`;

    function renderTab() {
        const box = $('#wsTab');
        ({IN: () => goodsTab(box, 'IN'), OUT: () => goodsTab(box, 'OUT'), POOL: () => poolTab(box), RETURN: () => returnTab(box),
            CASH: () => cashTab(box), SETTLE: () => settleTab(box)})[S.tab]();
    }
    function goodsTab(box, direction) {
        box.innerHTML = `<div class="ws-form">${field(T.productSearch, 'pq', '', `placeholder="${esc(T.productHint)}"`)}
            <div class="ws-picks" id="wsPicks"></div><div id="wsGoods"></div></div>`;
        const search = $('[name=pq]', box), picks = $('#wsPicks', box);
        let rows = [], timer, ticket = 0;
        const pick = p => {
            picks.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', b.dataset.pick === p.id));
            goodsForm($('#wsGoods', box), p, direction);
        };
        const load = async enter => {
            const mine = ++ticket;
            try {
                const body = await read(cfg.urls.products, {q: search.value.trim(), direction});
                if (mine !== ticket) return;
                rows = body.data;
                picks.innerHTML = rows.map(p => `<button type="button" data-pick="${p.id}" aria-pressed="false"><span><strong>${esc(p.name)}</strong>
                    <span class="ws-dim">${esc([p.category, p.barcode].filter(Boolean).join(' · '))}</span></span>
                    <span class="ws-num ws-dim">${p.mode === 'GRAM' ? `${fmt(p.stock_gram, 'HS')} g` : `${p.stock_piece} ${esc(T.pcs)}`}</span></button>`).join('')
                    || `<p class="ws-empty">${esc(T.noProduct)}</p>`;
                if (rows.length && (body.exact || enter)) pick(rows[0]);
            } catch (error) {
                picks.innerHTML = `<p class="ws-empty">${esc(error.message)}</p>`;
            }
        };
        search.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(load, 250); });
        search.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); clearTimeout(timer); load(true); } });
        picks.addEventListener('click', event => {
            const button = event.target.closest('[data-pick]');
            if (button) pick(rows.find(p => p.id === button.dataset.pick));
        });
        load();
        search.focus();
    }
    function goodsForm(box, p, direction) {
        const gram = p.mode === 'GRAM', priced = p.mode === 'PRICED';
        box.innerHTML = `<form class="ws-form"><h3>${esc(p.name)}</h3><div class="ws-grid">
            ${gram ? number(T.gram, 'gram') + number(T.mileage, 'mileage', p.mileage) + number(T.laborMileage, 'labor_mileage') + number(T.laborHas, 'labor_hs')
            : number(T.piece, 'piece', '1', p.barcode ? 'readonly' : '') + (priced ? '' : number(T.unitHas, 'unit_hs', p.unit_hs))}</div>
            ${pricing()}<div class="ws-result" data-preview></div>${field(T.lineNote, 'note')}${foot(direction === 'IN' ? T.addIn : T.addOut)}</form>`;
        const form = $('form', box), currency = form.elements.price_currency;
        if (priced) { currency.value = S.base; currency.querySelector('[value=HS]').remove(); }
        onForm(form, () => {
            const has = currency.value === 'HS';
            form.elements.price.closest('.ws-field').hidden = has;
            const n = name => Number(numberOf(form, name));
            const total = gram ? n('gram') * (n('mileage') + n('labor_mileage')) / 1000 + n('labor_hs') : priced ? 0 : n('piece') * n('unit_hs');
            $('[data-preview]', form).innerHTML = has ? `${esc(T.total)}: ${money(total, 'HS')}` : `${esc(T.total)}: ${money(n('price'), currency.value)}`;
        }, () => addLine(form, 'goods', {product_id: p.id, direction, gram: numberOf(form, 'gram'), piece: numberOf(form, 'piece'),
            mileage: numberOf(form, 'mileage'), labor_mileage: numberOf(form, 'labor_mileage'), labor_hs: numberOf(form, 'labor_hs'),
            unit_hs: numberOf(form, 'unit_hs'), price_currency: currency.value, price: numberOf(form, 'price'), note: val(form, 'note')}));
        (form.elements.gram || form.elements.piece).focus();
    }
    function poolTab(box) {
        const karats = [['8 Ayar', '333'], ['9 Ayar', '375'], ['14 Ayar', '585'], ['18 Ayar', '750'], ['21 Ayar', '875'], ['22 Ayar', '916'], ['24 Ayar', '999.9']];
        box.innerHTML = `<form class="ws-form"><p class="ws-dim">${esc(T.poolHint)}</p><div class="ws-grid">
            ${select(T.poolKind, 'pool', [['SCRAP', T.scrap], ['BRACELET', T.bracelet]], 'SCRAP')}
            ${select(T.karat, 'karat', karats.map(([name, m]) => [name, `${name.split(' ')[0]} ${T.karatUnit} (${m})`]), '14 Ayar')}
            ${field(T.name, 'name')}${select(T.entryMode, 'entry_mode', [['GRAM', T.byGram], ['PIECE', T.byPiece]], 'GRAM')}
            ${number(T.piece, 'piece', '1')}${number(T.gram, 'gram')}${number(T.mileage, 'mileage', '585')}${number(T.laborMileage, 'labor_mileage')}${number(T.laborHas, 'labor_hs')}</div>
            ${pricing()}<div class="ws-result" data-preview></div>${field(T.lineNote, 'note')}${foot(T.addIn)}</form>`;
        const form = $('form', box), cell = name => form.elements[name].closest('.ws-field');
        onForm(form, changed => {
            const scrap = val(form, 'pool') === 'SCRAP', pieces = !scrap && val(form, 'entry_mode') === 'PIECE', has = val(form, 'price_currency') === 'HS';
            cell('karat').hidden = !scrap; cell('name').hidden = scrap; cell('entry_mode').hidden = scrap; cell('piece').hidden = !pieces; cell('price').hidden = has;
            if (changed === 'karat') form.elements.mileage.value = input(karats.find(([name]) => name === val(form, 'karat'))[1]);
            const n = name => Number(numberOf(form, name));
            const total = n('gram') * (pieces ? n('piece') : 1) * (n('mileage') + n('labor_mileage')) / 1000 + n('labor_hs');
            $('[name=gram]', form).previousElementSibling.textContent = pieces ? T.gramEach : T.gram;
            $('[data-preview]', form).innerHTML = `${esc(T.total)}: ${has ? money(total, 'HS') : money(n('price'), val(form, 'price_currency'))}`;
        }, () => addLine(form, 'pool', {pool: val(form, 'pool'), name: val(form, 'pool') === 'SCRAP' ? val(form, 'karat') : val(form, 'name') || T.bracelet,
            entry_mode: val(form, 'pool') === 'SCRAP' ? 'GRAM' : val(form, 'entry_mode'), piece: numberOf(form, 'piece'), gram: numberOf(form, 'gram'),
            mileage: numberOf(form, 'mileage'), labor_mileage: numberOf(form, 'labor_mileage'), labor_hs: numberOf(form, 'labor_hs'),
            price_currency: val(form, 'price_currency'), price: numberOf(form, 'price'), note: val(form, 'note')}));
    }
    async function returnTab(box) {
        if (needSupplier(box)) return;
        box.innerHTML = `<p class="ws-dim">${esc(T.loading)}</p>`;
        let rows;
        try {
            rows = (await read(cfg.urls.returnable, {supplier: S.draft.supplier_id})).data;
        } catch (error) {
            box.innerHTML = `<p class="ws-empty">${esc(error.message)}</p>`;
            return;
        }
        if (S.tab !== 'RETURN') return;
        if (!rows.length) { box.innerHTML = `<p class="ws-empty">${esc(T.nothingToReturn)}</p>`; return; }
        const label = r => `${r.name} · ${r.at} · ${fmt(r.left, 'HS')} ${r.unit === 'g' ? 'g' : T.pcs}`;
        box.innerHTML = `<form class="ws-form"><p class="ws-dim">${esc(T.returnHint)}</p>${select(T.returnFrom, 'origin_id', rows.map(r => [r.id, label(r)]), rows[0].id)}
            <div class="ws-grid">${number(T.returnQuantity, 'quantity')}</div><div class="ws-result" data-preview></div>${field(T.lineNote, 'note')}${foot(T.addReturn)}</form>`;
        const form = $('form', box);
        onForm(form, changed => {
            const r = rows.find(x => x.id === val(form, 'origin_id'));
            if (['', 'origin_id'].includes(changed)) form.elements.quantity.value = input(r.left);
            const share = Number(numberOf(form, 'quantity')) / Number(r.unit === 'g' ? r.gram : r.piece);
            $('[data-preview]', form).innerHTML = `${esc(T.total)}: ${money(Math.abs(r.effect) * share, r.effect_unit)}`;
        }, () => addLine(form, 'return', {origin_id: val(form, 'origin_id'), quantity: numberOf(form, 'quantity'), note: val(form, 'note')}));
    }
    function cashTab(box) {
        if (needSupplier(box)) return;
        box.innerHTML = `<form class="ws-form"><div class="ws-grid">${select(T.direction, 'direction', [['OUT', T.weGive], ['IN', T.weTake]], 'OUT')}
            ${select(T.cashCurrency, 'currency', units(false), S.base)}${select(T.account, 'account_id', [], '')}${number(T.amount, 'amount')}</div>
            <label class="ws-check"><input type="checkbox" name="collect"> <span data-collect></span></label>
            <div class="ws-grid" data-back>${select(T.counterCurrency, 'back_currency', units(false), S.base === 'EUR' ? 'USD' : 'EUR')}${number(T.rate, 'back_rate')}${select(T.account, 'back_account', [], '')}</div>
            <div class="ws-result" data-preview></div>${field(T.lineNote, 'note')}${foot(T.addCash)}</form>`;
        const form = $('form', box);
        onForm(form, changed => {
            const out = val(form, 'direction') === 'OUT', currency = val(form, 'currency'), back = val(form, 'back_currency'), collect = form.elements.collect.checked;
            $('[data-collect]', form).textContent = out ? T.collectNow : T.payNow;
            $('[data-back]', form).hidden = !collect;
            if (['', 'currency'].includes(changed)) fillAccounts(form, currency);
            if (['', 'currency', 'back_currency'].includes(changed)) {
                fillAccounts(form, back, 'back_account');
                form.elements.back_rate.value = currency === back ? '1' : input(suggested(currency, back, 'g'));
                $('[name=back_rate]', form).previousElementSibling.textContent = `1 ${currency} = … ${back}`;
            }
            const amount = Number(numberOf(form, 'amount'));
            $('[data-preview]', form).innerHTML = collect ? `${money(amount, currency)} = ${money(amount * numberOf(form, 'back_rate'), back)}` : '';
        }, () => addLine(form, 'cash', {direction: val(form, 'direction'), currency: val(form, 'currency'), account_id: val(form, 'account_id'),
            amount: numberOf(form, 'amount'), note: val(form, 'note'), collect: form.elements.collect.checked
                ? {currency: val(form, 'back_currency'), rate: numberOf(form, 'back_rate'), account_id: val(form, 'back_account')} : null}));
    }
    function settleTab(box) {
        if (needSupplier(box)) return;
        const nets = entries(S.draft.after);
        if (!nets.length) { box.innerHTML = `<p class="ws-empty">${esc(T.nothingToSettle)}</p>`; return; }
        box.innerHTML = `<form class="ws-form"><p class="ws-dim">${esc(T.settleHint)}</p>${settleHtml(nets)}${field(T.lineNote, 'note')}<div class="ws-result" data-side></div>${foot(T.addCash)}</form>`;
        const form = $('form', box), owed = () => Number(nets.find(([u]) => u === val(form, 'axis'))[1]) < 0;
        onForm(form, changed => {
            settleUpdate(form, nets, changed);
            $('[data-side]', form).textContent = owed() ? T.willPay : T.willCollect;
        }, () => addLine(form, 'cash', {...settleData(form), settle: true, direction: owed() ? 'OUT' : 'IN', note: val(form, 'note')}));
    }

    // ── Olaylar ──
    async function resume(id) {
        try {
            S.draft = (await read(cfg.urls.receipt.replace(cfg.zero, id))).receipt;
            renderWork();
        } catch (error) {
            Swal.fire({icon: 'error', text: error.message, confirmButtonText: T.ok});
        }
    }
    const commands = {
        home: async () => { Object.assign(S, await read(cfg.urls.state)); renderSuppliers(); renderHome(); },
        open: async () => { S.draft = (await act('open', {supplier_id: S.supplier})).receipt; S.tab = 'IN'; renderWork(); },
        pay: () => dialogs.settle(true),
        collect: () => dialogs.settle(false),
        convert: () => dialogs.exchange(true),
        binding: () => dialogs.exchange(false),
        virman: () => dialogs.virman(),
        adjust: () => dialogs.adjust(),
        more: () => { S.page += 1; return loadRows(); },
        export: () => { window.location.href = cfg.urls.export + '?' + new URLSearchParams(filters()); },
        complete: () => run($('#wsSlip'), async () => {
            const id = S.draft.id, supplier = S.draft.supplier_id;
            await saveNote();
            await act('complete', {receipt_id: id});
            S.supplier = supplier;
            renderSuppliers();
            renderHome();
            done(T.completed);
            showReceipt(id);
        }),
        discard: async () => {
            if (S.draft.lines.length && !await confirmAsk(T.discardAsk, T.discard)) return;
            await act('discard', {receipt_id: S.draft.id});
            renderHome();
        },
    };
    const saveNote = async () => {
        const note = $('[name=slip_note]').value;
        if (note !== S.draft.note) S.draft = (await act('set', {receipt_id: S.draft.id, note})).receipt;
    };
    main.addEventListener('click', async event => {
        const button = event.target.closest('button, tr[data-open]');
        if (!button) return;
        const data = button.dataset;
        if (data.do) {
            try { await commands[data.do](); } catch (error) { Swal.fire({icon: 'error', text: error.message, confirmButtonText: T.ok}); }
        } else if (data.open) showReceipt(data.open);
        else if (data.draft) resume(data.draft);
        else if (data.tab) {
            S.tab = data.tab;
            main.querySelectorAll('[data-tab]').forEach(b => b.setAttribute('aria-pressed', b.dataset.tab === S.tab));
            renderTab();
        } else if (data.remove) {
            const body = await run($('#wsSlip'), () => act('remove', {line_id: data.remove}));
            if (body) { S.draft = body.receipt; renderSlip(); if (S.tab === 'SETTLE' || S.tab === 'RETURN') renderTab(); }
        }
    });
    let filterTimer;
    main.addEventListener('input', event => {
        if (!event.target.closest('#wsFilter')) return;
        clearTimeout(filterTimer);
        filterTimer = setTimeout(() => { S.page = 1; loadRows(); }, 250);
    });
    main.addEventListener('submit', event => { if (event.target.id === 'wsFilter') event.preventDefault(); });
    main.addEventListener('change', async event => {
        const {name, value} = event.target;
        if (name === 'slip_supplier' && value) {
            const body = await run($('#wsSlip'), () => act('set', {receipt_id: S.draft.id, supplier_id: value}));
            if (body) { S.draft = body.receipt; renderTab(); renderSlip(); } else event.target.value = S.draft.supplier_id;
        } else if (name === 'slip_note') await run($('#wsSlip'), saveNote);
    });
    dialog.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        if ('close' in button.dataset) dialog.close();
        else if (button.dataset.cancel) cancelReceipt(button.dataset.cancel);
        else if (button.dataset.bind) bindPrice(button);
    });
    $('#wsSuppliers').addEventListener('click', event => {
        const button = event.target.closest('[data-supplier]');
        if (!button) return;
        S.supplier = button.dataset.supplier || null;
        renderSuppliers();
        renderHome();
    });
    $('#wsSupplierSearch').addEventListener('input', renderSuppliers);
    const adder = $('#wsNewSupplier');
    if (adder) adder.addEventListener('click', dialogs.newSupplier);

    read(cfg.urls.state).then(body => {
        Object.assign(S, body);
        const wanted = new URLSearchParams(window.location.search).get('supplier');
        if (byId(wanted)) S.supplier = wanted;
        renderSuppliers();
        renderHome();
    }).catch(error => { main.innerHTML = `<p class="ws-empty">${esc(error.message)}</p>`; });
})();
