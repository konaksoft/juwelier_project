"""Çeviri dosyaları: gettext araçları (xgettext/msgfmt) olmadan çalışır.

    python manage.py kp_i18n extract   → şablonlardaki {% trans %} / {% translate %} / {% tjs %}
                                          metinlerini locale/<dil>/LC_MESSAGES/django.po dosyalarına
                                          ekler (var olan çeviriler korunur), eksikleri listeler
    python manage.py kp_i18n compile   → .po dosyalarını .mo'ya derler
    python manage.py kp_i18n check     → eksik çeviri sayısını gösterir (hiçbir dosyayı yazmaz)

Kaynak dil Türkçedir (msgid = Türkçe metin). `tr` kataloğu birebir aynıdır; böylece Türkçe
seçiliyken Django'nun kendi kataloglarından gelebilecek çakışmalar engellenir.
"""
import ast
import os
import re
import struct
from collections import OrderedDict

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

LANGS = ('de', 'en', 'tr')
PY_RE = re.compile(r"""(?<![\w.])(?:_|_kpt|_lazy)\(\s*('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\s*\)""")
TAG_RE = re.compile(r"""\{%\s*(?:trans|translate|tjs)\s+("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')(?:\s+context\s+("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'))?""")
CTX_SEP = '\x04'  # GNU gettext: msgctxt + EOT + msgid


def _locale_dir():
    return os.path.join(settings.BASE_DIR, 'locale')


def _po_path(lang):
    return os.path.join(_locale_dir(), lang, 'LC_MESSAGES', 'django.po')


def _unq(s):
    return ast.literal_eval(s)


def _esc(s):
    return s.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\t', '\\t')


def read_po(path):
    """{msgid: msgstr} — yalnız basit girdiler (plural/context yok)."""
    out = OrderedDict()
    if not os.path.exists(path):
        return out
    cur, key, buf = None, None, {}
    for raw in open(path, encoding='utf-8'):
        line = raw.strip()
        if line.startswith('#') or not line:
            if 'msgid' in buf:
                out[buf.get('ctx', '') + buf['msgid']] = buf.get('msgstr', '')
                buf = {}
            continue
        if line.startswith('msgctxt '):
            if 'msgid' in buf:
                out[buf.get('ctx', '') + buf['msgid']] = buf.get('msgstr', '')
                buf = {}
            key = 'ctx'
            buf[key] = _unq(line[8:])
            continue
        if line.startswith('msgid '):
            if 'msgid' in buf:
                out[buf.get('ctx', '') + buf['msgid']] = buf.get('msgstr', '')
                buf = {}
            ctx = buf.pop('ctx', None)
            buf = {}
            if ctx is not None:
                buf['ctx'] = ctx + CTX_SEP
            key = 'msgid'
            buf[key] = _unq(line[6:])
        elif line.startswith('msgstr '):
            key = 'msgstr'
            buf[key] = _unq(line[7:])
        elif line.startswith('"') and key:
            buf[key] += _unq(line)
    if 'msgid' in buf:
        out[buf.get('ctx', '') + buf['msgid']] = buf.get('msgstr', '')
    return out


def write_po(path, lang, entries, sources):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [
        '# KuyumPlus arayüz çevirileri. Kaynak dil: Türkçe.',
        '# Bu dosya `python manage.py kp_i18n extract` ile güncellenir; çeviriler elle yazılır.',
        'msgid ""',
        'msgstr ""',
        '"Content-Type: text/plain; charset=UTF-8\\n"',
        f'"Language: {lang}\\n"',
        '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"',
        '',
    ]
    for mid, mstr in entries.items():
        if not mid:
            continue
        for src in sorted(sources.get(mid, ()))[:3]:
            lines.append(f'#: {src}')
        if CTX_SEP in mid:
            ctx, mid = mid.split(CTX_SEP, 1)
            lines.append(f'msgctxt "{_esc(ctx)}"')
        lines.append(f'msgid "{_esc(mid)}"')
        lines.append(f'msgstr "{_esc(mstr)}"')
        lines.append('')
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines))


def write_mo(path, entries):
    """GNU .mo yazar (Python Tools/i18n/msgfmt.py ile aynı biçim)."""
    items = {'': 'Content-Type: text/plain; charset=UTF-8\nPlural-Forms: nplurals=2; plural=(n != 1);\n'}
    # Django {% trans %} yüzde işaretini iki katıyla arar; yalnız {% tjs %} ve Python tek haliyle
    items.update({k.replace('%', '%%'): v.replace('%', '%%') for k, v in entries.items() if v and '%' in k})
    items.update({k: v for k, v in entries.items() if k and v})
    keys = sorted(items.keys())
    ids = strs = b''
    offsets = []
    for k in keys:
        kb, vb = k.encode('utf-8'), items[k].encode('utf-8')
        offsets.append((len(ids), len(kb), len(strs), len(vb)))
        ids += kb + b'\0'
        strs += vb + b'\0'
    n = len(keys)
    keystart = 7 * 4 + 16 * n
    valuestart = keystart + len(ids)
    koffsets, voffsets = [], []
    for o1, l1, o2, l2 in offsets:
        koffsets += [l1, o1 + keystart]
        voffsets += [l2, o2 + valuestart]
    data = struct.pack('Iiiiiii', 0x950412de, 0, n, 7 * 4, 7 * 4 + n * 8, 0, 0)
    data += struct.pack('%di' % len(koffsets), *koffsets)
    data += struct.pack('%di' % len(voffsets), *voffsets)
    data += ids + strs
    with open(path, 'wb') as f:
        f.write(data)


def extract():
    found = OrderedDict()
    roots = [os.path.join(settings.BASE_DIR, 'templates')]
    for root in roots:
        for d, _, files in os.walk(root):
            for fn in sorted(files):
                if not fn.endswith(('.html', '.txt', '.js')):
                    continue
                p = os.path.join(d, fn)
                rel = os.path.relpath(p, settings.BASE_DIR).replace('\\', '/')
                text = open(p, encoding='utf-8', errors='ignore').read()
                for m in TAG_RE.finditer(text):
                    s = _unq(m.group(1))
                    if m.group(2):
                        s = _unq(m.group(2)) + CTX_SEP + s
                    line = text.count('\n', 0, m.start()) + 1
                    found.setdefault(s, set()).add(f'{rel}:{line}')
    # Python: yalnız `gettext as _` içe aktaran uygulama dosyaları
    for d, dirs, files in os.walk(os.path.join(settings.BASE_DIR, 'apps')):
        dirs[:] = [x for x in dirs if x not in ('migrations', '__pycache__')]
        for fn in sorted(files):
            if not fn.endswith('.py'):
                continue
            p = os.path.join(d, fn)
            text = open(p, encoding='utf-8', errors='ignore').read()
            if not re.search(r'gettext(?:_lazy)?\s+as\s+_(?:kpt|lazy)?\b', text):
                continue
            rel = os.path.relpath(p, settings.BASE_DIR).replace('\\', '/')
            for m in PY_RE.finditer(text):
                s = _unq(m.group(1))
                line = text.count('\n', 0, m.start()) + 1
                found.setdefault(s, set()).add(f'{rel}:{line}')
    return found


class Command(BaseCommand):
    help = 'Çeviri dosyalarını günceller / derler (gettext araçları gerekmez).'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['extract', 'compile', 'check'])

    def handle(self, *args, **opts):
        action = opts['action']
        if action in ('extract', 'check'):
            found = extract()
            for lang in LANGS:
                path = _po_path(lang)
                old = read_po(path)
                merged = OrderedDict()
                for mid in found:
                    if lang == 'tr':
                        merged[mid] = mid.split(CTX_SEP)[-1]
                    else:
                        merged[mid] = old.get(mid, '')
                # Şablondan kalkmış ama çevirisi olan girdiler korunur (sonradan geri gelebilir)
                for mid, s in old.items():
                    if mid and mid not in merged and s:
                        merged[mid] = s
                missing = [m for m in found if not merged.get(m)]
                if action == 'extract':
                    write_po(path, lang, merged, found)
                self.stdout.write(f'{lang}: {len(found)} metin, {len(missing)} eksik çeviri')
                if missing and lang != 'tr':
                    for m in missing[:40]:
                        self.stdout.write(f'   - {m}')
            return
        if action == 'compile':
            n = 0
            for lang in LANGS:
                path = _po_path(lang)
                if not os.path.exists(path):
                    continue
                entries = read_po(path)
                write_mo(path[:-3] + '.mo', entries)
                n += 1
                self.stdout.write(f'{lang}: {sum(1 for k, v in entries.items() if k and v)} çeviri derlendi')
            if not n:
                raise CommandError('Derlenecek .po dosyası yok; önce `kp_i18n extract` çalıştırın.')
