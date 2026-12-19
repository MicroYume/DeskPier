/* Browser-selected sources only. The caller owns any long-lived capture session. */
(() => {
  'use strict';

  const PREFIX = 'data:image/png;base64,';
  const BINARY_LIMIT = 2 * 1024 * 1024;
  const WIDTH_LIMIT = 1600;
  const HEIGHT_LIMIT = 1200;
  const TIMEOUT = 30000;
  const ERROR = '无法完成本次截屏，请重试。';

  function pngBytes(value) {
    const encoded = value.slice(PREFIX.length);
    const padding = encoded.endsWith('==') ? 2 : encoded.endsWith('=') ? 1 : 0;
    return Math.floor(encoded.length * 3 / 4) - padding;
  }

  function render(frame, preview) {
    const width = frame?.videoWidth || frame?.width;
    const height = frame?.videoHeight || frame?.height;
    if (!width || !height) throw new Error(ERROR);
    const canvas = document.createElement('canvas');
    try {
      const maxBytes = preview ? 128 * 1024 : BINARY_LIMIT;
      let scale = Math.min(1, (preview ? 512 : WIDTH_LIMIT) / width, (preview ? 384 : HEIGHT_LIMIT) / height);
      for (let attempt = 0; attempt < 24; attempt += 1) {
        canvas.width = Math.max(1, Math.round(width * scale));
        canvas.height = Math.max(1, Math.round(height * scale));
        const context = canvas.getContext('2d', { alpha: false });
        if (!context) throw new Error(ERROR);
        context.drawImage(frame, 0, 0, canvas.width, canvas.height);
        const value = canvas.toDataURL('image/png');
        if (!value.startsWith(PREFIX)) throw new Error(ERROR);
        if (pngBytes(value) <= maxBytes) return value;
        scale *= 0.75;
      }
      throw new Error(ERROR);
    } finally {
      canvas.width = 0;
      canvas.height = 0;
    }
  }

  function captureFrame(signal, source, preview = false) {
    if (signal?.aborted) return Promise.reject(new Error(ERROR));

    let choice;
    try {
      // This call must stay in the click's synchronous stack to preserve user activation.
      choice = source || navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
    } catch {
      return Promise.reject(new Error(ERROR));
    }

    let stream = null;
    let frame = null;
    let video = null;
    let videoReady = null;
    let videoError = null;
    let settled = false;
    let timer = null;

    function stopTracks() {
      if (!stream || source) return;
      const current = stream;
      stream = null;
      try {
        for (const track of current.getTracks()) {
          try { track.stop(); } catch { /* Best-effort cleanup continues. */ }
        }
      } catch { /* A malformed/late stream still cannot produce a result. */ }
    }

    function closeBitmap(value) {
      if (!value || typeof value.close !== 'function') return;
      try { value.close(); } catch { /* ImageBitmap cleanup is best-effort. */ }
    }

    function closeFrame() {
      const current = frame;
      frame = null;
      closeBitmap(current);
    }

    function clearVideo() {
      const current = video;
      video = null;
      if (!current) return;
      current.removeEventListener('loadeddata', videoReady);
      current.removeEventListener('error', videoError);
      videoReady = null;
      videoError = null;
      try { current.pause(); } catch { /* Continue releasing the selected stream. */ }
      try { current.srcObject = null; } catch { /* Track cleanup below is authoritative. */ }
    }

    function cleanup() {
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      if (signal) signal.removeEventListener('abort', cancelled);
      clearVideo();
      stopTracks();
      closeFrame();
    }

    function succeed(resolve, value) {
      if (settled) return;
      settled = true;
      cleanup();
      resolve(value);
    }

    function fail(reject) {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(ERROR));
    }

    function cancelled() {
      // Replaced below with the active promise's rejection handler.
    }

    function firstVideoFrame() {
      return new Promise((resolveFrame, rejectFrame) => {
        const element = document.createElement('video');
        video = element;
        videoReady = () => {
          if (!element.videoWidth || !element.videoHeight) {
            rejectFrame(new Error(ERROR));
            return;
          }
          resolveFrame(element);
        };
        videoError = () => rejectFrame(new Error(ERROR));
        element.addEventListener('loadeddata', videoReady, { once: true });
        element.addEventListener('error', videoError, { once: true });
        element.muted = true;
        element.defaultMuted = true;
        element.playsInline = true;
        element.autoplay = true;
        element.srcObject = stream;
        try {
          const playing = element.play();
          if (playing && typeof playing.catch === 'function') playing.catch(videoError);
        } catch {
          videoError();
        }
      });
    }

    return new Promise((resolve, reject) => {
      cancelled = () => fail(reject);
      if (signal) signal.addEventListener('abort', cancelled, { once: true });
      timer = window.setTimeout(() => fail(reject), source ? 8000 : TIMEOUT);

      Promise.resolve(choice).then((selected) => {
        stream = selected;
        if (settled) {
          stopTracks();
          return null;
        }
        const track = stream.getVideoTracks()[0];
        if (!track) throw new Error(ERROR);
        if (typeof window.ImageCapture === 'function') {
          return new window.ImageCapture(track).grabFrame();
        }
        return firstVideoFrame();
      }).then((captured) => {
        if (!captured) {
          fail(reject);
          return;
        }
        if (settled) {
          closeBitmap(captured);
          return;
        }
        frame = captured;
        try {
          const value = render(captured, preview);
          succeed(resolve, value);
        } catch {
          fail(reject);
        }
      }, () => fail(reject));
    });
  }

  window.captureWorkspaceFrame = (signal) => captureFrame(signal);

  window.openWorkspaceShare = async (signal, onEnded) => {
    if (signal.aborted) throw new Error(ERROR);
    // Do not retry a cancelled picker or silently widen the selected surface.
    const source = await navigator.mediaDevices.getDisplayMedia({
      video: true, audio: false, monitorTypeSurfaces: 'exclude',
      selfBrowserSurface: 'exclude', surfaceSwitching: 'exclude',
    });
    const [track] = source.getVideoTracks();
    function stop() {
      signal.removeEventListener('abort', stop);
      track?.removeEventListener('ended', onEnded);
      for (const t of source.getTracks()) t.stop();
    }
    function checkSource() {
      const surface = track?.getSettings().displaySurface;
      if (signal.aborted || source.getTracks().length !== 1 || track?.readyState !== 'live' ||
          !['window', 'browser'].includes(surface)) {
        stop();
        throw new Error(ERROR);
      }
    }
    checkSource();
    signal.addEventListener('abort', stop, { once: true });
    track.addEventListener('ended', onEnded, { once: true });
    return async (preview = false) => {
      checkSource();
      const image = await captureFrame(signal, source, preview);
      checkSource();
      return image;
    };
  };
})();
