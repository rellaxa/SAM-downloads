(() => {
  'use strict';

  const pendingStates = [];
  const pendingCalls = [];
  let facade = null;

  function invoke(name, ...args) {
    const bridge = window.samNative;
    if (bridge && typeof bridge[name] === 'function') {
      try { bridge[name](...args); } catch (error) { console.warn('[SAM/MPV] bridge call failed:', name, error); }
    } else {
      pendingCalls.push([name, args]);
    }
  }

  function pushState(payload) {
    if (facade) facade.applyState(payload);
    else pendingStates.push(payload);
  }

  window.__samNativePushState = pushState;
  window.__samNativeInvoke = invoke;
  window.addEventListener('sam-native-ready', () => { if (window.__samNativeFlushCalls) window.__samNativeFlushCalls(); });

  window.SAMNativeMediaFacade = {
    create(element) {
      const listeners = new Map();
      const state = {
        src: '', lastOpenedSource: '', currentTime: 0, duration: NaN, paused: true, ended: false,
        seeking: false, readyState: 0, videoWidth: 0, videoHeight: 0,
        volume: 1, muted: false, seekable: false, fallback: false
      };

      const dispatch = (type) => {
        const callbacks = listeners.get(type);
        if (!callbacks) return;
        const event = new Event(type);
        for (const [listener, entry] of [...callbacks]) {
          try { entry.wrapped(event); } catch (error) { console.error(error); }
        }
      };
      let nativeVolumeFrame = 0;
      let pendingVolumeValue = null;
      let pendingMutedValue = null;
      let volumeChangeFrame = 0;
      function queueNativeVolumeCommand(kind, value) {
        if (kind === 'volume') pendingVolumeValue = value;
        else pendingMutedValue = value;
        if (nativeVolumeFrame) return;
        nativeVolumeFrame = window.requestAnimationFrame(() => {
          nativeVolumeFrame = 0;
          const volume = pendingVolumeValue;
          const muted = pendingMutedValue;
          pendingVolumeValue = null;
          pendingMutedValue = null;
          if (volume !== null) invoke('setVolume', volume);
          if (muted !== null) invoke('setMuted', muted);
        });
      }
      function queueVolumeChange() {
        if (volumeChangeFrame) return;
        volumeChangeFrame = window.requestAnimationFrame(() => {
          volumeChangeFrame = 0;
          dispatch('volumechange');
        });
      }
      const readSeekable = () => ({
        get length() { return state.seekable && Number.isFinite(state.duration) && state.duration > 0 ? 1 : 0; },
        start(index) { if (index !== 0 || !state.seekable) throw new DOMException('Invalid TimeRange index', 'IndexSizeError'); return 0; },
        end(index) { if (index !== 0 || !state.seekable) throw new DOMException('Invalid TimeRange index', 'IndexSizeError'); return Math.max(0, state.duration || 0); }
      });
      const fallbackProperty = (name) => {
        try { return element[name]; } catch { return undefined; }
      };
      const switchToHtmlFallback = (reason) => {
        if (state.fallback || !state.src) return;
        const source = state.src;
        const resumePlaying = !state.paused;
        const resumeAt = Math.max(0, Number(state.currentTime) || 0);
        state.fallback = true;
        state.lastOpenedSource = source;
        state.seeking = false;
        state.readyState = 0;
        try { invoke('stop'); } catch (error) { console.warn('[SAM/MPV] stop before fallback failed', error); }
        element.classList.add('sam-native-fallback');
        document.getElementById('videoPanel')?.classList.add('sam-native-fallback');
        try { element.src = new URL(source, location.href).href; }
        catch { element.src = source; }
        for (const [type, callbacks] of listeners) {
          for (const entry of callbacks.values()) element.addEventListener(type, entry.wrapped);
        }
        const restorePlayback = () => {
          if (resumeAt > 0) {
            try { element.currentTime = resumeAt; } catch (error) { console.warn('[SAM/MPV] fallback seek failed', error); }
          }
          if (resumePlaying) {
            const promise = element.play();
            if (promise && typeof promise.catch === 'function') {
              promise.catch(error => console.warn('[SAM/MPV] HTML5 fallback needs a user Play action', error));
            }
          }
        };
        element.addEventListener('loadedmetadata', restorePlayback, {once: true});
        element.load();
        console.warn('[SAM/MPV] switched to HTML5 fallback:', reason || 'libmpv video output unavailable');
      };
      window.__SAMNativeFallback = switchToHtmlFallback;

      const facadeObject = {
        addEventListener(type, listener, options) {
          if (typeof listener !== 'function' && typeof listener?.handleEvent !== 'function') return;
          if (!listeners.has(type)) listeners.set(type, new Map());
          if (listeners.get(type).has(listener)) return;
          const once = !!(options && typeof options === 'object' && options.once);
          const wrapped = (event) => {
            if (once) facadeObject.removeEventListener(type, listener);
            if (typeof listener === 'function') listener.call(facadeObject, event);
            else listener.handleEvent(event);
          };
          listeners.get(type).set(listener, {wrapped, once});
          if (state.fallback) element.addEventListener(type, wrapped, options);
        },
        removeEventListener(type, listener, options) {
          const entry = listeners.get(type)?.get(listener);
          if (entry) {
            listeners.get(type).delete(listener);
            if (state.fallback) element.removeEventListener(type, entry.wrapped, options);
          }
        },
        load() {
          if (state.fallback) { element.load(); return; }
          if (state.src) {
            const resolved = new URL(state.src, location.href).href;
            if (resolved !== state.lastOpenedSource) {
              state.lastOpenedSource = resolved;
              invoke('openMedia', resolved);
            }
          } else {
            state.lastOpenedSource = '';
            invoke('stop');
          }
        },
        play() {
          if (state.fallback) return element.play();
          invoke('play');
          state.paused = false;
          dispatch('play');
          return Promise.resolve();
        },
        pause() {
          if (state.fallback) { element.pause(); return; }
          invoke('pause');
          state.paused = true;
          dispatch('pause');
        },
        beginScrub() {
          if (!state.fallback) invoke('beginScrub');
        },
        finishScrub(resumePlaying) {
          if (!state.fallback) invoke('finishScrub', !!resumePlaying);
        },
        fastSeek(value) { this._seek(value, true); },
        _seek(value, fast) {
          if (state.fallback) { element.currentTime = Number(value); return; }
          const target = Math.max(0, Number(value) || 0);
          state.currentTime = target;
          state.seeking = true;
          invoke('seek', target, !!fast);
          dispatch('seeking');
          // fast seeks are pointer-driven; the timeline paints locally per RAF.
          // Let the regular native state stream publish timeupdate after release.
          if (!fast) dispatch('timeupdate');
        },
        removeAttribute(name) {
          if (String(name).toLowerCase() !== 'src') { element.removeAttribute(name); return; }
          if (state.fallback) element.removeAttribute(name);
          state.src = '';
          state.lastOpenedSource = '';
          state.readyState = 0;
          state.duration = NaN;
          state.currentTime = 0;
          state.seekable = false;
          if (!state.fallback) invoke('stop');
        },
        applyState(payload) {
          if (!payload || typeof payload !== 'object' || state.fallback) return;
          const old = {...state};
          const nextTime = Number(payload.currentTime);
          const nextDuration = Number(payload.duration);
          if (Number.isFinite(nextTime) && !(state.seeking && Math.abs(nextTime - state.currentTime) > 1.6)) state.currentTime = nextTime;
          state.duration = Number.isFinite(nextDuration) && nextDuration > 0 ? nextDuration : NaN;
          state.paused = !!payload.paused;
          state.ended = !!payload.ended;
          state.seeking = !!payload.seeking;
          state.readyState = Number(payload.readyState) || 0;
          state.videoWidth = Number(payload.videoWidth) || 0;
          state.videoHeight = Number(payload.videoHeight) || 0;
          state.seekable = !!payload.seekable;
          if (Number.isFinite(Number(payload.volume))) state.volume = Math.max(0, Math.min(1, Number(payload.volume)));
          state.muted = !!payload.muted;
          if (!old.readyState && state.readyState) dispatch('loadedmetadata');
          if (old.duration !== state.duration) dispatch('durationchange');
          if (old.seeking && !state.seeking) dispatch('seeked');
          if (old.paused !== state.paused) dispatch(state.paused ? 'pause' : 'play');
          if (old.ended !== state.ended && state.ended) dispatch('ended');
          if (old.currentTime !== state.currentTime) dispatch('timeupdate');
          if (old.volume !== state.volume || old.muted !== state.muted) dispatch('volumechange');
        }
      };

      const properties = {
        src: {get: () => state.fallback ? element.src : state.src, set: value => {
          const text = String(value || '');
          if (text.startsWith('blob:') || text.startsWith('file:')) {
            if (!state.fallback) invoke('stop');
            state.fallback = true;
            state.src = text;
            element.classList.add('sam-native-fallback');
            document.getElementById('videoPanel')?.classList.add('sam-native-fallback');
            element.src = text;
            for (const [type, callbacks] of listeners) for (const entry of callbacks.values()) element.addEventListener(type, entry.wrapped);
            element.load();
            return;
          }
          if (state.fallback) {
            try { element.pause(); } catch {}
            for (const [type, callbacks] of listeners) {
              for (const entry of callbacks.values()) element.removeEventListener(type, entry.wrapped);
            }
            element.removeAttribute('src');
            element.load();
          }
          state.fallback = false;
          element.classList.remove('sam-native-fallback');
          document.getElementById('videoPanel')?.classList.remove('sam-native-fallback');
          if (state.src !== text) {
            state.readyState = 0;
            state.duration = NaN;
            state.currentTime = 0;
            state.ended = false;
            state.seeking = false;
            state.seekable = false;
          }
          state.src = text;
          if (!text) { state.readyState = 0; invoke('stop'); }
          else facadeObject.load();
        }},
        currentTime: {get: () => state.fallback ? element.currentTime : state.currentTime, set: value => facadeObject._seek(value, false)},
        duration: {get: () => state.fallback ? element.duration : state.duration},
        paused: {get: () => state.fallback ? element.paused : state.paused},
        ended: {get: () => state.fallback ? element.ended : state.ended},
        seeking: {get: () => state.fallback ? element.seeking : state.seeking},
        readyState: {get: () => state.fallback ? element.readyState : state.readyState},
        videoWidth: {get: () => state.fallback ? element.videoWidth : state.videoWidth},
        videoHeight: {get: () => state.fallback ? element.videoHeight : state.videoHeight},
        volume: {get: () => state.fallback ? element.volume : state.volume, set: value => {
          const next = Math.max(0, Math.min(1, Number(value) || 0));
          if (state.fallback) {
            if (Math.abs(element.volume - next) < 0.0005) return;
            element.volume = next;
            return;
          }
          if (Math.abs(state.volume - next) < 0.0005) return;
          state.volume = next;
          queueNativeVolumeCommand('volume', next);
          queueVolumeChange();
        }},
        muted: {get: () => state.fallback ? element.muted : state.muted, set: value => {
          const next = !!value;
          if (state.fallback) {
            if (element.muted === next) return;
            element.muted = next;
            return;
          }
          if (state.muted === next) return;
          state.muted = next;
          queueNativeVolumeCommand('muted', next);
          queueVolumeChange();
        }},
        seekable: {get: () => state.fallback ? element.seekable : readSeekable()},
        buffered: {get: () => state.fallback ? element.buffered : readSeekable()}
      };
      Object.defineProperties(facadeObject, properties);
      facade = facadeObject;
      window.__samNativeFacade = facadeObject;
      for (const queued of pendingStates.splice(0)) facadeObject.applyState(queued);
      for (const queued of (window.__samNativeStates || []).splice(0)) facadeObject.applyState(queued);
      window.__samNativeFlushCalls = () => {
        for (const [name, args] of pendingCalls.splice(0)) invoke(name, ...args);
      };
      return facadeObject;
    }
  };
})();
