/**
 * Müşteri telefonu: Almanya ve Türkiye numaraları.
 *
 * Türkiye cep numarası eskisi gibi 10 haneli saklanır (5XXXXXXXXX); diğer
 * numaralar ülke koduyla (+49...) saklanır.
 */
window.KpPhone = (function () {
    function normalize(value) {
        var raw = String(value || '').trim();
        var digits = raw.replace(/\D/g, '');
        if (!digits || /[^\d\s()+\-.\/]/.test(raw)) return '';

        var international = raw.charAt(0) === '+';
        if (!international && digits.indexOf('00') === 0) {
            international = true;
            digits = digits.substring(2);
        }
        // Türkiye: 5XX..., 05XX..., 90 5XX..., +90 5XX...
        var turkish = digits.match(international ? /^90(5\d{9})$/ : /^(?:90|0)?(5\d{9})$/);
        if (turkish) return turkish[1];
        // +49 (0)152... yazımındaki fazladan 0
        if (international) return '+' + digits.replace(/^490/, '49');
        // Başında 0 olan yerel numara: Almanya
        if (digits.charAt(0) === '0') return '+49' + digits.substring(1);
        if (digits.indexOf('49') === 0 && digits.length >= 11) return '+' + digits;
        return '';
    }

    function isValid(normalized) {
        return /^5\d{9}$/.test(normalized) || /^\+[1-9]\d{7,14}$/.test(normalized);
    }

    return {
        normalize: normalize,
        isValid: isValid,
        error: (window.kpT || String)('Lütfen geçerli bir telefon numarası girin. Örnek: +49 152 12345678 veya 5XX XXX XX XX')
    };
})();
