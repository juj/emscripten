/**
 * @license
 * Copyright 2026 The Emscripten Authors
 * SPDX-License-Identifier: MIT
 */

// Some browsers (e.g. Firefox 163.0a1 and later) expose performance.now() in
// the AudioWorkletGlobalScope, but not performance.timeOrigin() (the
// AudioWorklet scope only partially implements the Performance interface,
// see https://github.com/WebAudio/web-audio-api/issues/2527).
//
// The runtime's pthreads performance-based clock in the worklet scope is
// epoch-based and relies on performance.timeOrigin (see emscripten_get_now()
// in libcore.js), so without timeOrigin it degenerates to NaN.  This library
// is only linked in -sAUDIO_WORKLET builds, and its __postset hook runs at
// script startup in every scope the script runs in.  In the AudioWorklet
// scope (ENVIRONMENT_IS_AUDIO_WORKLET), it initializes the missing
// performance.timeOrigin to 0, and re-initializes _emscripten_get_now() if
// the libcore.js snippet had captured the previously-missing timeOrigin
// (postset code is emitted after the library items, so after that snippet).
// The page scope is left untouched: its performance.timeOrigin already
// exists and is the page's real (epoch-based) time origin.

addToLibrary({
  // Initializes the missing performance.timeOrigin (if any) to 0 in the
  // AudioWorklet scope.  Called from the __postset hook below, at script
  // startup.
  $initializeAudioWorkletTimeOrigin__internal: true,
  $initializeAudioWorkletTimeOrigin: () => {
    if (typeof performance?.now === 'function' && typeof performance.timeOrigin !== 'number') {
      try {
        Object.defineProperty(performance, 'timeOrigin', { value: 0 });
      } catch (e) {
        // performance.timeOrigin was not redefinable; keep the previous
        // (Date.now-based) behavior.
      }
#if PTHREADS
      // The emscripten_get_now() initializer in libcore.js (which runs
      // before this postset) may have captured the previously-missing
      // timeOrigin, which would make _emscripten_get_now() return NaN;
      // re-initialize the clock now that timeOrigin exists.
      if (typeof performance.timeOrigin === 'number') {
        _emscripten_get_now = () => performance.timeOrigin + performance.now();
      }
#endif
    }
  },
  $initializeAudioWorkletTimeOrigin__postset:
    'if (ENVIRONMENT_IS_AUDIO_WORKLET) initializeAudioWorkletTimeOrigin();',
});
