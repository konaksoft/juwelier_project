/* Kamerayla barkod okuma. KPBarcodeCamera.start(video, onCode) kamerayı açar, stop() kapatır.
   Tarayıcının kendi okuyucusu (BarcodeDetector) yoksa ZXing yüklenir (iPhone, iPad). */
window.KPBarcodeCamera = (function () {
    'use strict';
    var FORMATS = ['code_128', 'ean_13', 'ean_8', 'upc_a', 'upc_e', 'code_39'];
    var stream = null, timer = null, reader = null, run = 0;

    function stop() {
        run++;
        clearTimeout(timer);
        if (reader) { try { reader.reset(); } catch (e) { /* zaten kapalı */ } reader = null; }
        if (stream) stream.getTracks().forEach(function (track) { track.stop(); });
        stream = null;
    }

    function loadZxing(src) {
        if (window.ZXing) return Promise.resolve();
        return new Promise(function (resolve, reject) {
            var script = document.createElement('script');
            script.src = src; script.onload = resolve; script.onerror = reject;
            document.head.appendChild(script);
        });
    }

    async function nativeDetector() {
        if (!('BarcodeDetector' in window)) return null;
        var supported = await window.BarcodeDetector.getSupportedFormats();
        var formats = FORMATS.filter(function (f) { return supported.indexOf(f) !== -1; });
        return formats.indexOf('code_128') === -1 ? null : new window.BarcodeDetector({formats: formats});
    }

    /* onCode(kod) true dönerse okuma biter; false dönerse kamera açık kalır. */
    async function start(video, zxingSrc, onCode) {
        stop();
        var mine = run;
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error('unsupported');
        var opened = await navigator.mediaDevices.getUserMedia({
            audio: false, video: {facingMode: {ideal: 'environment'}, width: {ideal: 1280}, height: {ideal: 720}}});
        if (mine !== run) { opened.getTracks().forEach(function (track) { track.stop(); }); return; }
        stream = opened;
        var last = '', lastAt = 0;
        function found(code) {
            code = String(code || '').trim();
            if (mine !== run || !code || (code === last && Date.now() - lastAt < 2500)) return;
            last = code; lastAt = Date.now();
            if (onCode(code)) stop();
        }
        var detector = await nativeDetector().catch(function () { return null; });
        if (mine !== run) return;
        if (detector) {
            video.srcObject = stream;
            await video.play();
            (async function look() {
                if (mine !== run) return;
                try {
                    var codes = await detector.detect(video);
                    if (codes.length) found(codes[0].rawValue);
                } catch (e) { /* bu kare okunamadı */ }
                if (mine === run) timer = setTimeout(look, 150);
            })();
            return;
        }
        await loadZxing(zxingSrc);
        if (mine !== run) return;
        var Z = window.ZXing, hints = new Map();
        hints.set(Z.DecodeHintType.POSSIBLE_FORMATS, [Z.BarcodeFormat.CODE_128, Z.BarcodeFormat.EAN_13,
            Z.BarcodeFormat.EAN_8, Z.BarcodeFormat.UPC_A, Z.BarcodeFormat.UPC_E, Z.BarcodeFormat.CODE_39]);
        reader = new Z.BrowserMultiFormatReader(hints, 200);
        reader.decodeFromStream(stream, video, function (result) { if (result) found(result.getText()); });
    }

    return {start: start, stop: stop};
})();
