/* Faturalar: liste ekranı ile liste, form ve belge detayının ortak yardımcıları (window.KPInvoice). */
(function () {
    'use strict';
    const {urls, csrf, t} = window.KP_INVOICES, esc = window.kpEscape;
    const $ = (selector, root = document) => root.querySelector(selector);
    const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
    const docUrl = (id, part) => urls.index.replace(/index$/, `${id}/${part}`);

    async function request(url, body) {
        let response;
        try {
            response = await fetch(url, {
                method: body ? 'POST' : 'GET', body, credentials: 'same-origin',
                headers: {'X-Requested-With': 'XMLHttpRequest', ...(body ? {'X-CSRFToken': csrf} : {})}
            });
        } catch (_) {
            throw new Error(t.failed);
        }
        const isJson = (response.headers.get('Content-Type') || '').includes('json');
        if (response.ok && !response.redirected) return isJson ? response.json() : response;
        const error = isJson ? await response.json().catch(() => ({})) : {};
        throw Object.assign(new Error(t.failed), {list: error.errors});
    }

    const list = errors => `<ul class="text-start mb-0">${errors.map(e => `<li>${esc(e)}</li>`).join('')}</ul>`;
    const swal = options => Swal.fire({buttonsStyling: false, confirmButtonText: t.ok, cancelButtonText: t.cancel,
        customClass: {confirmButton: 'btn btn-primary', cancelButton: 'btn btn-light'}, ...options});
    const showError = error => swal({icon: 'error', title: t.error, html: error.list ? list(error.list) : esc(error.message)});
    const ask = (title, text, danger) => swal({
        icon: danger ? 'warning' : 'question', title, text, showCancelButton: true, confirmButtonText: title, reverseButtons: true,
        focusCancel: !!danger, customClass: {confirmButton: `btn ${danger ? 'btn-danger' : 'btn-primary'}`, cancelButton: 'btn btn-light'}
    }).then(result => result.isConfirmed);

    function save(blob, name) {
        const link = Object.assign(document.createElement('a'), {href: URL.createObjectURL(blob), download: name});
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    }

    async function getFile(url, body) {
        const response = await request(url, body);
        const name = /filename="?([^";]+)/.exec(response.headers.get('Content-Disposition') || '');
        return {blob: await response.blob(), name: name ? name[1] : 'Rechnung.pdf'};
    }

    const download = async (url, body) => {
        const file = await getFile(url, body);
        save(file.blob, file.name);
    };

    let shownUrl = '';
    async function preview(url, body) {
        const file = await getFile(url, body), modal = $('#invPreview');
        if (shownUrl) URL.revokeObjectURL(shownUrl);
        shownUrl = URL.createObjectURL(file.blob);
        $('iframe', modal).src = shownUrl;
        Object.assign($('[data-preview="download"]', modal), {href: shownUrl, download: file.name});
        $('[data-preview="open"]', modal).href = shownUrl;
        bootstrap.Modal.getOrCreateInstance(modal).show();
    }

    // Pencere tıklama anında açılır; sonradan açılan pencereyi tarayıcı engeller
    async function print(url, body) {
        const page = window.open('', '_blank');
        if (!page) throw new Error(t.popup);
        try {
            page.location = URL.createObjectURL((await getFile(url, body)).blob);
        } catch (error) {
            page.close();
            throw error;
        }
    }

    const form = values => {
        const data = new FormData();
        Object.entries(values).forEach(([key, value]) => [].concat(value).forEach(v => data.append(key, v)));
        return data;
    };

    // Aynı işlem bitmeden ikinci kez başlatılmaz (çift tıklama)
    let busy = false;
    async function once(work, button) {
        if (busy) return;
        busy = true;
        if (button) button.disabled = true;
        try {
            return await work();
        } catch (error) {
            showError(error);
        } finally {
            busy = false;
            if (button) button.disabled = false;
        }
    }

    // true: en az bir fatura işlendi
    async function act(name, ids) {
        const many = ids.length > 1, text = {
            issue: [t.issue, many ? t.issueMany : t.issueAsk], cancel: [t.storno, t.stornoAsk],
            delete: [t.del, many ? t.delMany : t.delAsk]
        }[name];
        if (!await ask(text[0], text[1].replace('{n}', ids.length), name !== 'issue')) return null;
        const result = await request(urls.action.replace('NAME', name), form({ids}));
        if (result.failed.length) {
            const failed = result.failed.map(row => `${row.label}: ${row.errors.join(' ')}`);
            await swal({icon: result.done.length ? 'warning' : 'error', title: result.done.length ? t.partly : t.error, html: list(failed)});
        } else {
            swal({icon: 'success', title: t.done, text: name === 'delete' ? '' : result.done.join(', '), timer: 2200, showConfirmButton: false});
        }
        return result;
    }

    window.KPInvoice = {$, $$, request, swal, showError, ask, preview, form, once, act, docUrl};

    $('[data-preview="print"]')?.addEventListener('click', () => {
        try {
            $('#invPreview iframe').contentWindow.print();
        } catch (_) {
            window.open(shownUrl, '_blank');
        }
    });
    document.addEventListener('click', event => {
        const opener = event.target.closest('[data-menu]');
        $$('[data-menu]').forEach(button => {
            const menu = $(button.dataset.menu), open = button === opener && menu.hidden;
            menu.hidden = !open;
            button.setAttribute('aria-expanded', open);
        });
    });

    // ── Belge detayı ──
    const detail = $('#invDetail');
    detail?.addEventListener('click', event => {
        const button = event.target.closest('[data-doc]');
        if (!button) return;
        const id = detail.dataset.id, kind = button.dataset.doc;
        once(async () => {
            if (kind === 'view') await preview(docUrl(id, 'pdf'));
            else if (kind === 'print') await print(docUrl(id, 'pdf'));
            else if (kind === 'cancel') {
                if ((await act('cancel', [id]))?.done.length) location.reload();
            } else await download(docUrl(id, kind === 'xml' ? 'xrechnung' : 'pdf'));
        }, button);
    });

    // ── Liste ──
    const table = $('#invTable');
    if (!table) return;
    const start = new URLSearchParams(location.search);
    const state = {tab: 'draft', page: 1, size: 25, sort: '-date', date: '', from: '', to: '', store: '', status: '', kind: '', buyer: '', payment: '', q: ''};
    Object.keys(state).forEach(key => start.has(key) && (state[key] = start.get(key)));
    const query = extra => {
        const values = {...state, ...extra};
        return new URLSearchParams(Object.entries(values).filter(([, value]) => value !== '' && value != null)).toString();
    };
    const showDate = iso => iso ? new Date(iso + 'T00:00').toLocaleDateString(window.KP_LOCALE) : '…';
    const periodText = s => !s.date ? t.allTime : s.date === 'custom' ? `${showDate(s.from)} – ${showDate(s.to)}` : t[s.date];
    const checked = () => $$('.row-check:checked', table).map(box => box.value);

    let turn = 0;
    async function load(keepPage) {
        if (!keepPage) state.page = 1;
        const mine = ++turn;
        paintControls();
        table.classList.add('is-loading');
        try {
            const data = await request(`${urls.data}?${query()}`);
            if (mine !== turn) return;
            state.page = data.page;
            $('tbody', table).innerHTML = data.count ? data.rows : emptyRow();
            paintSummary(data.summary);
            paintPager(data);
        } catch (error) {
            if (mine === turn) showError(error);
        } finally {
            if (mine === turn) {
                table.classList.remove('is-loading');
                paintBulk();
            }
        }
    }

    const isFiltered = () => ['date', 'store', 'status', 'kind', 'buyer', 'payment', 'q'].some(key => state[key]);
    const emptyRow = () => `<tr><td colspan="10"><div class="kp-inv-empty"><i class="fa-solid fa-file-circle-xmark"></i><b>${esc(isFiltered() ? t.emptyFiltered : t.empty)}</b>${isFiltered()
        ? `${esc(t.emptyHint)}<br><button type="button" data-clear>${esc(t.clearFilters)}</button>` : ''}</div></td></tr>`;

    function paintSummary(summary) {
        const put = (key, value, meta) => {
            const card = $(`[data-kpi="${key}"]`);
            card.classList.remove('is-loading');
            $('.kp-inv-kpi-value', card).textContent = value;
            if (meta) $('.kp-inv-kpi-meta', card).textContent = meta;
        };
        put('total', summary.total);
        ['issued', 'draft', 'cancelled'].forEach(key => put(key, summary[key], summary[`${key}_share`]));
        put('amount', summary.amount, periodText(state) + (isFiltered() ? ` · ${t.filtered}` : ''));
        $('[data-kpi="amount"]').title = summary.amount_note;
        Object.entries(summary.tabs).forEach(([tab, count]) => $(`[data-count="${tab}"]`).textContent = count);
    }

    function paintPager({count, page, pages}) {
        $('#invTotal').textContent = count;
        const around = [...new Set([1, page - 1, page, page + 1, pages])].filter(n => n >= 1 && n <= pages);
        const nav = (target, icon, label, off) => `<button type="button" class="kp-page kp-page--nav" data-page="${target}" aria-label="${esc(label)}" ${off ? 'disabled' : ''}><i class="fa-solid ${icon}"></i></button>`;
        $('#invPages').innerHTML = nav(page - 1, 'fa-chevron-left', t.previous, page <= 1)
            + around.map((n, i) => (i && n - around[i - 1] > 1 ? '<span class="kp-page kp-page--gap">…</span>' : '')
                + `<button type="button" class="kp-page ${n === page ? 'is-active" aria-current="page' : ''}" data-page="${n}">${n}</button>`).join('')
            + nav(page + 1, 'fa-chevron-right', t.next, page >= pages);
        $('#invGotoInput').max = pages;
        $('#invGotoInput').value = page;
    }

    function paintControls() {
        $$('[data-tab]').forEach(button => {
            button.classList.toggle('active', button.dataset.tab === state.tab);
            button.setAttribute('aria-selected', button.dataset.tab === state.tab);
        });
        $$('.kp-inv-chip[data-date]').forEach(chip => chip.classList.toggle('active', chip.dataset.date === state.date));
        const range = $('#invRangeBtn');
        range.classList.toggle('active', state.date === 'custom');
        $('span', range).textContent = state.date === 'custom' ? periodText(state) : t.custom;
        $('#invFrom').value = state.from;
        $('#invTo').value = state.to;
        $$('[data-filter]').forEach(select => select.value = state[select.dataset.filter]);
        if ($('#invSearch') !== document.activeElement) $('#invSearch').value = state.q;
        $('#invPageSize').value = state.size;
        $$('th[data-sort]', table).forEach(th => {
            if (state.sort.replace('-', '') === th.dataset.sort) th.setAttribute('aria-sort', state.sort[0] === '-' ? 'descending' : 'ascending');
            else th.removeAttribute('aria-sort');
        });
    }

    function paintBulk() {
        const boxes = $$('.row-check', table), chosen = boxes.filter(box => box.checked);
        boxes.forEach(box => box.closest('tr').classList.toggle('is-selected', box.checked));
        const all = $('#invCheckAll');
        all.checked = !!boxes.length && chosen.length === boxes.length;
        all.indeterminate = !!chosen.length && !all.checked;
        $('#invBulk').hidden = !chosen.length;
        $('#invBulk b').textContent = chosen.length;
        $$('[data-draft-only]').forEach(button => button.hidden = state.tab !== 'draft');
    }

    // İptal ve iade faturasının taslağı olmaz
    const issuedOnly = kind => kind === 'CANCELLATION' || kind === 'CORRECTION';
    const setTab = tab => {
        state.tab = tab;
        // Öteki sekmeye ait süzgeç bu sekmeyi hep boş gösterirdi
        if (state.status && (state.status === 'DRAFT') !== (tab === 'draft')) state.status = '';
        if (tab === 'draft' && issuedOnly(state.kind)) state.kind = '';
        load();
    };
    const clear = () => {
        Object.assign(state, {date: '', from: '', to: '', store: '', status: '', kind: '', buyer: '', payment: '', q: ''});
        $('#invSearch').value = '';
        load();
        paintReport();
    };

    $$('[data-tab]').forEach(button => button.addEventListener('click', () => setTab(button.dataset.tab)));
    $$('.kp-inv-chip[data-date]').forEach(chip => chip.addEventListener('click', () => {
        Object.assign(state, {date: chip.dataset.date, from: '', to: ''});
        load();
    }));
    $$('[data-filter]').forEach(select => select.addEventListener('change', () => {
        state[select.dataset.filter] = select.value;
        if (state.status) state.tab = state.status === 'DRAFT' ? 'draft' : 'issued';
        if (issuedOnly(state.kind)) {
            state.tab = 'issued';
            if (state.status === 'DRAFT') state.status = '';
        }
        load();
    }));
    let typing;
    $('#invSearch').addEventListener('input', event => {
        clearTimeout(typing);
        typing = setTimeout(() => {
            state.q = event.target.value.trim();
            load();
        }, 300);
    });
    const rangeError = (from, to) => !from && !to ? t.pickDate : from && to && from > to ? t.badRange : '';
    const closeRange = () => bootstrap.Dropdown.getOrCreateInstance($('#invRangeBtn')).hide();
    $('#invRangeApply').addEventListener('click', () => {
        const from = $('#invFrom').value, to = $('#invTo').value, problem = rangeError(from, to);
        $('#invRangeErr').textContent = problem;
        $('#invRangeErr').classList.toggle('is-on', !!problem);
        if (problem) return;
        Object.assign(state, {date: 'custom', from, to});
        closeRange();
        load();
    });
    $('#invRangeClear').addEventListener('click', () => {
        Object.assign(state, {date: '', from: '', to: ''});
        $('#invRangeErr').classList.remove('is-on');
        closeRange();
        load();
    });
    document.addEventListener('click', event => event.target.closest('[data-clear]') && clear());
    $('#invRefresh').addEventListener('click', () => load(true));
    $('#invPageSize').addEventListener('change', event => {
        state.size = event.target.value;
        load();
    });
    const goTo = page => {
        state.page = Math.max(1, Number(page) || 1);
        load(true);
    };
    $('#invPages').addEventListener('click', event => {
        const button = event.target.closest('[data-page]');
        if (button) goTo(button.dataset.page);
    });
    $('#invGoto').addEventListener('submit', event => {
        event.preventDefault();
        goTo($('#invGotoInput').value);
    });
    $$('th[data-sort]', table).forEach(th => {
        th.insertAdjacentHTML('beforeend', '<i class="fa-solid fa-chevron-down kp-sort-ico" aria-hidden="true"></i>');
        th.tabIndex = 0;
        const sort = () => {
            const key = th.dataset.sort;
            state.sort = state.sort === `-${key}` ? key : state.sort === key ? `-${key}` : ['date', 'total', 'number'].includes(key) ? `-${key}` : key;
            load();
        };
        th.addEventListener('click', sort);
        th.addEventListener('keydown', event => ['Enter', ' '].includes(event.key) && (event.preventDefault(), sort()));
    });

    // Satır işlemleri ve ⋮ menüsü
    const menu = $('#invRowMenu');
    let menuRow = null;
    function closeMenu() {
        menu.hidden = true;
        $('[data-act="more"]', menuRow || table)?.setAttribute('aria-expanded', 'false');
    }
    function openMenu(row, button) {
        menuRow = row;
        menu.innerHTML = $('.inv-menu', row).innerHTML;
        menu.hidden = false;
        button.setAttribute('aria-expanded', 'true');
        const box = button.getBoundingClientRect();
        menu.style.left = `${Math.max(8, box.right - menu.offsetWidth)}px`;
        menu.style.top = `${box.bottom + menu.offsetHeight + 8 > innerHeight ? Math.max(8, box.top - menu.offsetHeight - 6) : box.bottom + 6}px`;
        $('.kp-inv-menu-item', menu)?.focus();
    }
    async function rowAction(name, row, button) {
        const id = row.dataset.id;
        if (name === 'more') return !menu.hidden && menuRow === row ? closeMenu() : openMenu(row, button);
        closeMenu();
        if (name === 'missing') return swal({icon: 'info', title: t.missing, html: `<ul class="text-start mb-0">${$('.inv-missing', row).innerHTML}</ul>`});
        await once(async () => {
            if (name === 'view') await preview(docUrl(id, 'pdf'));
            else if (name === 'pdf') await download(docUrl(id, 'pdf'));
            else if (name === 'xml') await download(docUrl(id, 'xrechnung'));
            else if (await act(name, [id])) load(true);
        });
    }
    table.addEventListener('click', event => {
        const button = event.target.closest('[data-act]');
        if (button) rowAction(button.dataset.act, button.closest('tr'), button);
    });
    menu.addEventListener('click', event => {
        const item = event.target.closest('[data-act]');
        if (item) rowAction(item.dataset.act, menuRow, item);
    });
    menu.addEventListener('keydown', event => {
        const items = $$('.kp-inv-menu-item', menu), step = {ArrowDown: 1, ArrowUp: -1}[event.key];
        if (step) {
            event.preventDefault();
            items[(items.indexOf(document.activeElement) + step + items.length) % items.length].focus();
        }
    });
    document.addEventListener('click', event => {
        if (!menu.hidden && !menu.contains(event.target) && !event.target.closest('[data-act="more"]')) closeMenu();
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !menu.hidden) {
            closeMenu();
            $('[data-act="more"]', menuRow)?.focus();
        }
    });
    ['scroll', 'resize'].forEach(name => window.addEventListener(name, () => menu.hidden || closeMenu(), true));

    // Toplu işlemler
    table.addEventListener('change', event => {
        if (event.target.id === 'invCheckAll') $$('.row-check', table).forEach(box => box.checked = event.target.checked);
        paintBulk();
    });
    $('#invBulk').addEventListener('click', event => {
        const button = event.target.closest('[data-bulk]'), ids = checked();
        if (!button) return;
        const name = button.dataset.bulk;
        if (name === 'clear') {
            $$('.row-check', table).forEach(box => box.checked = false);
            return paintBulk();
        }
        once(async () => {
            if (name === 'print') await print(urls.bulkPdf, form({ids, mode: 'print'}));
            else if (name === 'download') await download(urls.bulkPdf, form({ids, mode: 'download'}));
            else if (await act(name, ids)) load(true);
        }, button);
    });

    // Rapor çekmecesi: tarih ve sekme burada seçilir, öteki süzgeçler listeden gelir
    const drawer = $('#invReport'), report = {};
    function paintReport() {
        Object.assign(report, {tab: state.tab, date: state.date, from: state.from, to: state.to});
        drawReport();
    }
    function drawReport() {
        $$('[name="invReportTab"]').forEach(radio => {
            radio.checked = radio.value === report.tab;
            radio.closest('label').classList.toggle('active', radio.checked);
        });
        $$('[data-report-date]').forEach(button => button.classList.toggle('active', button.dataset.reportDate === report.date));
        $('#invReportFrom').value = report.from;
        $('#invReportTo').value = report.to;
        $('#invReportName').textContent = report.tab === 'draft' ? t.drafts : t.issued;
        $('#invReportPeriod').textContent = periodText(report);
        $('#invLineReports').hidden = report.tab !== 'issued';
        $('#invLineReports').classList.toggle('d-grid', report.tab === 'issued');
    }
    const reportReady = () => {
        const problem = report.date === 'custom' && rangeError(report.from, report.to);
        if (problem) showError(new Error(problem));
        return !problem;
    };
    drawer.addEventListener('show.bs.offcanvas', paintReport);
    drawer.addEventListener('change', event => {
        if (event.target.name === 'invReportTab') report.tab = event.target.value;
        else Object.assign(report, {from: $('#invReportFrom').value, to: $('#invReportTo').value,
            date: $('#invReportFrom').value || $('#invReportTo').value ? 'custom' : ''});
        drawReport();
    });
    drawer.addEventListener('click', event => {
        const day = event.target.closest('[data-report-date]'), file = event.target.closest('[data-export]');
        if (day) {
            Object.assign(report, {date: day.dataset.reportDate, from: '', to: ''});
            drawReport();
        }
        if (file && reportReady()) once(() => download(`${urls.export.replace('WHAT.OUTPUT', file.dataset.export)}?${query({...report, page: '', size: ''})}`), file);
    });
    $('#invReportApply').addEventListener('click', () => {
        if (!reportReady()) return;
        const tab = report.tab;
        Object.assign(state, report);
        bootstrap.Offcanvas.getOrCreateInstance(drawer).hide();
        setTab(tab);
    });

    load();
})();
