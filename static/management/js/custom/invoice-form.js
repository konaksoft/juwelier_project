/* Fatura hazırlama ekranı. Buradaki tutarlar yalnız ön izlemedir; kesin hesabı sunucu yapar. */
(function () {
    'use strict';
    const {urls, t} = window.KP_INVOICES, {$, $$, request, showError, ask, preview, once, act, form: pack} = window.KPInvoice;
    const page = $('#invForm'), fields = page.elements, esc = window.kpEscape;
    const isSale = !!page.dataset.sale, vat = Number(page.dataset.vat) / 100, lines = $('#invLines');
    let active = null, dirty = false;

    // ── Sayılar ──
    const fmt = (value, max = 2, min = Math.min(2, max)) => Number(value || 0).toLocaleString(window.KP_LOCALE, {minimumFractionDigits: min, maximumFractionDigits: max});
    const eur = value => `${fmt(value)} €`;
    const percent = value => window.KP_LANG === 'tr' ? `%${fmt(value, 2, 0)}` : `${fmt(value, 2, 0)} %`;
    const cents = value => Math.sign(value) * Math.round(Math.abs(value) * 100 + 1e-6) / 100;
    const toFixed = (value, places) => (Math.sign(value) * Math.round(Math.abs(value) * 10 ** places + 1e-6) / 10 ** places).toFixed(places);
    function parse(text, places) {
        let s = String(text ?? '').replace(/[\s€]/g, '');
        if (!s) return 0;
        const comma = s.lastIndexOf(','), dot = s.lastIndexOf('.'), english = window.KP_LANG === 'en';
        if (comma >= 0 && dot >= 0) s = comma > dot ? s.replace(/\./g, '').replace(',', '.') : s.replace(/,/g, '');
        // "1.500" para alanında binbeşyüzdür; gramda 1,5 g'dır
        else if (places !== 3 && (english ? /^-?\d{1,3}(,\d{3})+$/ : /^-?\d{1,3}(\.\d{3})+$/).test(s)) s = s.replace(/[.,]/g, '');
        else s = s.replace(',', '.');
        return /^-?(\d+\.?\d*|\.\d+)$/.test(s) ? Number(s) : NaN;
    }
    const placesOf = input => Number(input.dataset.number || 2);
    const read = input => input ? parse(input.value, placesOf(input)) : 0;
    const write = (input, value) => input.value = fmt(value, placesOf(input), placesOf(input) === 3 ? 0 : 2);

    // ── Kalemler ──
    const rows = () => $$('[data-line]', lines);
    const inclusive = () => isSale || $('#invInclusive').checked;
    function amounts(row) {
        const quantity = isSale ? Number(row.dataset.qty) : read($('[name="quantity"]', row));
        const amount = isSale ? Number(row.dataset.amount) : cents(cents1(quantity, 3) * cents1(read($('[name="unit_price"]', row)), 4));
        const rate = $('[data-treatment]', row).value === 'STANDARD' ? vat : 0;
        const net = rate && inclusive() ? cents(amount / (1 + rate)) : amount;
        return {quantity, amount, rate, net, vat: inclusive() ? cents(amount - net) : cents(net * rate),
            unit: $('[name="unit"], [data-unit]', row).value};
    }
    const cents1 = (value, places) => Number(toFixed(value || 0, places));

    function recalc(except) {
        const sum = {taxed: 0, untaxed: 0, amount: 0, gram: 0, pieces: 0, count: 0};
        rows().forEach((row, index) => {
            const line = amounts(row), total = cents(line.net + line.vat), box = $('[data-total]', row);
            $('.sf-no', row).textContent = index + 1;
            $('[data-out="net"]', row).textContent = eur(line.net);
            $('[data-out="rate"]', row).textContent = line.rate ? percent(line.rate * 100) : '—';
            $('[data-out="vat"]', row).textContent = eur(line.vat);
            if (box && box !== except) box.value = total ? fmt(total) : '';
            if (!box) $('[data-out="total"]', row).textContent = eur(total);
            sum[line.rate ? 'taxed' : 'untaxed'] += line.net;
            sum.amount += line.amount;
            sum[line.unit === 'GRM' ? 'gram' : 'pieces'] += line.quantity || 0;
            sum.count += line.amount || $('.sf-in-desc', row).value.trim() ? 1 : 0;
        });
        sum.net = sum.taxed + sum.untaxed;
        sum.vat = cents(sum.taxed * vat);
        sum.rounding = inclusive() ? cents(sum.amount - sum.net - sum.vat) : 0;
        sum.total = cents(sum.net + sum.vat + sum.rounding);
        sum.paid = read(fields.paid_amount);
        sum.open = cents(sum.total - sum.paid);
        const text = {gram: `${fmt(sum.gram, 3, 0)} g`, pieces: fmt(sum.pieces, 3, 0), count: sum.count};
        $$('[data-sum]', page).forEach(cell => cell.textContent = text[cell.dataset.sum] ?? eur(sum[cell.dataset.sum]));
        $('[data-rounding]').hidden = !sum.rounding;
        paintCalc();
    }

    function activate(row) {
        active = row;
        rows().forEach(other => other.classList.toggle('is-active', other === row && !isSale));
        paintCalc();
    }

    function addLine(source) {
        const row = $('#invLineTemplate').content.firstElementChild.cloneNode(true);
        if (source) $$('[name]', row).forEach(input => input.value = $(`[name="${input.name}"]`, source).value);
        else if ($('#invAllTreatment').value) $('[data-treatment]', row).value = $('#invAllTreatment').value;
        source ? source.after(row) : lines.append(row);
        activate(row);
        recalc();
        return row;
    }

    // Toplam elle yazılınca birim fiyat geriye hesaplanır
    function priceFromTotal(row, total) {
        const quantity = read($('[name="quantity"]', row)), rate = $('[data-treatment]', row).value === 'STANDARD' ? vat : 0;
        if (quantity) write($('[name="unit_price"]', row), (inclusive() ? total : total / (1 + rate)) / quantity);
    }

    // ── Hesaplama çubuğu (seçili kalem üzerinde çalışır) ──
    let mode = 'total';
    const has = $('#invHas'), purity = $('#invPurity'), calcIn = $('#invCalcIn');
    const hasPrice = () => cents1((read(has) || 0) * Number(purity.value), 4);
    function paintCalc() {
        if (!calcIn) return;
        const toGram = mode === 'total';
        $('#invCalcInLabel').textContent = toGram ? `${t.total} · €` : mode === 'piece' ? t.piece : t.gram;
        $('#invCalcOutLabel').textContent = toGram ? t.resultGram : t.resultTotal;
        purity.hidden = mode === 'piece';
        const line = active && amounts(active);
        $('#invCalcOut').textContent = !line ? '—' : toGram ? `${fmt(line.unit === 'GRM' ? line.quantity : 0, 3)} g` : eur(line.net + line.vat);
    }
    function calculate(newPrice) {
        const value = read(calcIn);
        if (!active) activate(rows()[0] || addLine());
        const price = $('[name="unit_price"]', active), quantity = $('[name="quantity"]', active), unit = $('[name="unit"]', active);
        if (mode !== 'piece' && (newPrice || mode === 'has' || !read(price)) && hasPrice()) write(price, hasPrice());
        if (value > 0) {
            const each = read(price);
            unit.value = mode === 'piece' ? 'C62' : 'GRM';
            if (mode === 'total') {
                if (each) {
                    const rate = $('[data-treatment]', active).value === 'STANDARD' && !inclusive() ? vat : 0;
                    write(quantity, value / (each * (1 + rate)));
                }
            } else write(quantity, value);
            $('#invCalcHint').classList.toggle('text-danger', !each);
            if (!each) $('#invCalcHint').dataset.normal ||= $('#invCalcHint').textContent;
            $('#invCalcHint').textContent = each ? $('#invCalcHint').dataset.normal || $('#invCalcHint').textContent : t.needPrice;
        }
        dirty = true;
        recalc();
    }

    if (!isSale) {
        $$('[data-mode]').forEach(button => button.addEventListener('click', () => {
            mode = button.dataset.mode;
            $$('[data-mode]').forEach(other => {
                other.classList.toggle('is-on', other === button);
                other.setAttribute('aria-pressed', other === button);
            });
            calcIn.value = '';
            paintCalc();
            calcIn.focus();
        }));
        calcIn.addEventListener('input', () => calculate());
        purity.addEventListener('change', () => calculate(true));
        has.addEventListener('change', () => mode === 'has' && calculate(true));
        const resetHas = () => write(has, Number(page.dataset.has) || 0);
        $('#invHasReset').addEventListener('click', () => {
            resetHas();
            if (mode === 'has') calculate(true);
        });
        if (page.dataset.has) resetHas();
        const paintInclusive = () => {
            fields.prices_include_vat.value = inclusive() ? '1' : '0';
            $('#invInclusiveText').textContent = inclusive() ? t.inclusive : t.exclusive;
        };
        $('#invInclusive').addEventListener('change', () => {
            paintInclusive();
            recalc();
        });
        paintInclusive();
        $$('[data-add-line]').forEach(button => button.addEventListener('click', () => $('.sf-in-desc', addLine()).focus()));
        $('#invClearLines').addEventListener('click', async () => {
            if (!await ask(t.clear, t.clearLines, true)) return;
            rows().forEach(row => row.remove());
            dirty = true;
            addLine();
        });
        lines.addEventListener('click', event => {
            const button = event.target.closest('[data-line-act]');
            if (!button) return;
            const row = button.closest('[data-line]');
            dirty = true;
            if (button.dataset.lineAct === 'copy') return addLine(row);
            row.remove();
            if (!rows().length) addLine();
            activate(rows()[0]);
            recalc();
        });
    }
    $('#invAllTreatment').addEventListener('change', event => {
        if (event.target.value) rows().forEach(row => $('[data-treatment]', row).value = event.target.value);
        recalc();
    });
    lines.addEventListener('focusin', event => {
        const row = event.target.closest('[data-line]');
        if (row && row !== active) activate(row);
    });
    lines.addEventListener('input', event => {
        const row = event.target.closest('[data-line]');
        if (event.target.matches('[data-treatment]')) $('#invAllTreatment').value = '';
        if (event.target.matches('[data-total]')) priceFromTotal(row, read(event.target));
        recalc(event.target);
    });

    // Sunucudan gelen değerler noktalıdır; ekranda etkin dilin biçimiyle gösterilir
    $$('[data-number]', page).forEach(input => input.value !== '' && write(input, Number(input.value)));
    page.addEventListener('focusout', event => {
        const input = event.target;
        if (input.matches('[data-number], [data-total]') && input.value.trim() && !Number.isNaN(read(input))) write(input, read(input));
        if (input.matches('[data-total]')) recalc();
    });
    page.addEventListener('input', event => {
        if (event.target.name || event.target.matches('[data-total]')) dirty = true;
        if (event.target === fields.paid_amount) recalc();
        if (['payment_method', 'due_date'].includes(event.target.name)) paintInfo();
    });
    window.addEventListener('beforeunload', event => {
        if (dirty) event.preventDefault();
    });

    // ── Fatura bilgileri ──
    const paintInfo = () => {
        const due = fields.due_date.value;
        $('#invInfoSub').textContent = fields.payment_method.selectedOptions[0].text
            + (due ? ` | ${new Date(due + 'T00:00').toLocaleDateString(window.KP_LOCALE)}` : '');
    };
    const toggleInfo = open => {
        $('#invInfo').hidden = !open;
        $('#invInfoToggle').setAttribute('aria-expanded', open);
    };
    $('#invInfoToggle').addEventListener('click', () => toggleInfo($('#invInfo').hidden));
    paintInfo();

    // ── Müşteri seçimi ──
    const search = $('#invBuyerSearch'), box = $('#invBuyerList'), reference = fields.buyer_ref;
    let found = [];
    function paintBuyer() {
        if (document.activeElement !== search) search.value = fields.buyer_name.value;
        const place = [fields.buyer_postal_code.value, fields.buyer_city.value].filter(Boolean).join(' ');
        $('#invBuyerSub').textContent = fields.buyer_name.value
            ? [fields.buyer_is_business.checked ? t.business : t.person, isSale || reference.value ? '' : t.unlinked, place].filter(Boolean).join(' | ') : '';
        $('#invBuyerClear').hidden = isSale || !fields.buyer_name.value;
    }
    const closeList = () => {
        box.hidden = true;
        search.setAttribute('aria-expanded', 'false');
    };
    function fillBuyer(row) {
        reference.value = row.ref || '';
        ['buyer_name', 'buyer_street', 'buyer_postal_code', 'buyer_city', 'buyer_email'].forEach(name => fields[name].value = row[name] || '');
        fields.buyer_vat_id.value = '';
        fields.buyer_reference.value = '';
        fields.buyer_country.value = 'DE';
        fields.buyer_is_business.checked = !!row.business;
        search.value = row.buyer_name || '';
        dirty = true;
        closeList();
        paintBuyer();
    }
    if (!isSale) {
        let timer, turn = 0;
        const lookUp = async () => {
            const mine = ++turn;
            try {
                const data = await request(`${urls.buyers}?q=${encodeURIComponent(search.value.trim())}`);
                if (mine !== turn || document.activeElement !== search) return;
                found = data.rows;
                box.innerHTML = found.length ? found.map((row, i) => `<button type="button" role="option" tabindex="-1" data-buyer="${i}"><span><b>${esc(row.buyer_name)}</b><small>${esc([row.phone, row.buyer_city].filter(Boolean).join(' · '))}</small></span><em>${esc(row.business ? t.business : t.person)}</em></button>`).join('')
                    : `<p>${esc(t.noBuyer)}</p>`;
                box.hidden = false;
                search.setAttribute('aria-expanded', 'true');
            } catch (error) {
                showError(error);
            }
        };
        search.addEventListener('focus', lookUp);
        search.addEventListener('input', () => {
            fields.buyer_name.value = search.value;
            reference.value = '';
            dirty = true;
            paintBuyer();
            clearTimeout(timer);
            timer = setTimeout(lookUp, 250);
        });
        search.addEventListener('keydown', event => {
            const options = $$('[data-buyer]', box), at = options.findIndex(option => option.classList.contains('is-on'));
            const step = {ArrowDown: 1, ArrowUp: -1}[event.key];
            if (step && options.length) {
                event.preventDefault();
                options[at]?.classList.remove('is-on');
                const next = options[(at + step + options.length) % options.length];
                next.classList.add('is-on');
                next.scrollIntoView({block: 'nearest'});
            } else if (event.key === 'Enter' && !event.ctrlKey && !event.metaKey) {
                event.preventDefault();
                if (options[at]) fillBuyer(found[at]);
                closeList();
            }
        });
        box.addEventListener('mousedown', event => {
            event.preventDefault();
            const option = event.target.closest('[data-buyer]');
            if (option) fillBuyer(found[option.dataset.buyer]);
        });
        search.addEventListener('blur', closeList);
        $('#invBuyerClear').addEventListener('click', () => fillBuyer({}));

        const customer = $('#invCustomer form');
        customer.addEventListener('submit', event => {
            event.preventDefault();
            const alert = $('[data-error]', customer), input = customer.elements;
            alert.hidden = true;
            if (!customer.reportValidity()) return;
            once(async () => {
                const data = await request(urls.addCustomer, new FormData(customer));
                if (!data.customer_id) {
                    alert.textContent = data.error_msg || data.error || t.failed;
                    alert.hidden = false;
                    return;
                }
                fillBuyer({ref: `c:${data.customer_id}`, buyer_name: `${input.first_name.value.trim()} ${input.last_name.value.trim()}`,
                    buyer_street: input.address.value.trim(), buyer_email: input.email.value.trim()});
                bootstrap.Modal.getInstance($('#invCustomer')).hide();
                customer.reset();
            }, $('.modal-footer .btn:last-child', customer));
        });
    }
    ['buyer_name', 'buyer_city', 'buyer_postal_code', 'buyer_is_business'].forEach(name => fields[name].addEventListener('input', paintBuyer));
    paintBuyer();

    // ── Kaydet, önizle, kes ──
    function payload(issue) {
        const data = new FormData(page);
        const bad = $$('[data-number][name]', page).find(input => Number.isNaN(read(input)));
        if (bad) {
            bad.focus();
            throw Object.assign(new Error(), {list: [t.badNumber.replace('%(value)s', bad.value)]});
        }
        ['paid_amount', 'quantity', 'unit_price'].forEach(name => {
            const inputs = $$(`[name="${name}"]`, page);
            data.delete(name);
            // Boş fiyat boş kalır: sunucu boş satırı böyle tanır
            inputs.forEach(input => data.append(name, input.value.trim() ? toFixed(read(input), placesOf(input)) : ''));
        });
        if (issue) data.set('issue', '1');
        return data;
    }
    const submit = (issue, button) => once(async () => {
        const data = payload(issue);
        if (issue && !await ask(t.issue, t.issueAsk)) return;
        const result = await request(page.action, data);
        dirty = false;
        location.assign(result.url);
    }, button);
    page.addEventListener('submit', event => {
        event.preventDefault();
        submit(event.submitter?.name === 'issue', event.submitter);
    });
    page.addEventListener('keydown', event => {
        // Alan içinde Enter faturayı kaydetmesin
        if (event.key === 'Enter' && event.target.tagName === 'INPUT' && !event.ctrlKey && !event.metaKey) event.preventDefault();
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape') {
            toggleInfo(false);
            closeList();
        }
        if (!(event.ctrlKey || event.metaKey) || $('.modal.show') || $('.swal2-container')) return;
        if (event.key.toLowerCase() === 's') {
            event.preventDefault();
            submit(false);
        } else if (event.key === 'Enter') {
            event.preventDefault();
            submit(true);
        }
    });
    $('#invShowPreview').addEventListener('click', event => once(() => preview(page.dataset.preview, payload(false)), event.currentTarget));
    $('[data-delete-draft]')?.addEventListener('click', event => once(async () => {
        if (!(await act('delete', [event.target.closest('[data-id]').dataset.id]))?.done.length) return;
        dirty = false;
        location.assign(urls.index);
    }));

    // ── Faturası kesilmemiş satışlar ──
    const sales = $('#invSales');
    if (sales) {
        sales.append($('#invSalesInitial').content);
        let timer;
        $('#invSaleSearch').addEventListener('input', event => {
            clearTimeout(timer);
            timer = setTimeout(async () => {
                try {
                    sales.innerHTML = await (await request(`${urls.sales}?q=${encodeURIComponent(event.target.value.trim())}`)).text();
                } catch (error) {
                    showError(error);
                }
            }, 300);
        });
        if (location.hash === '#sales') $('#invSaleSearch').focus();
    }

    if (!isSale && !rows().length) addLine();
    activate(rows()[0]);
    recalc();
})();
