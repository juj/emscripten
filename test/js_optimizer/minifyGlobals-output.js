function instantiate(N) {
  function c(d) {
    d.set = function(a, b) {
      this[a] = b;
    };
    d.get = function(a) {
      return this[a];
    };
    return d;
  }
  function L(M) {
    var e = M.a;
    var f = e.buffer;
    var g = new Int8Array(f);
    var h = new Int16Array(f);
    var i = new Int32Array(f);
    var j = new Uint8Array(f);
    var k = new Uint16Array(f);
    var l = new Uint32Array(f);
    var m = new Float32Array(f);
    var n = new Float64Array(f);
    var o = Math.imul;
    var p = Math.fround;
    var q = Math.abs;
    var r = Math.clz32;
    var s = Math.min;
    var t = Math.max;
    var u = Math.floor;
    var v = Math.ceil;
    var w = Math.trunc;
    var x = Math.sqrt;
    var y = M.abort;
    var z = NaN;
    var A = Infinity;
    var B = M.b;
    var C = M.c;
    var D = 5245136;
    EMSCRIPTEN_FUNCS();
    var E = c([ null, U, V, T ]);
    function F() {
      return f.byteLength / 65536 | 0;
    }
    function G(H, I, J) {
      j.fill(I, H, H + J);
    }
    return {
      d: Q,
      e: Z,
      f: E,
      g: {
        get value() {
          return D;
        },
        set value(K) {
          D = K;
        }
      }
    };
  }
  return L(N);
}
// EXTRA_INFO:{"i":"a","func":"b","Table":"c","ret":"d","memory":"e","buffer":"f","HEAP8":"g","HEAP16":"h","HEAP32":"i","HEAPU8":"j","HEAPU16":"k","HEAPU32":"l","HEAPF32":"m","HEAPF64":"n","Math_imul":"o","Math_fround":"p","Math_abs":"q","Math_clz32":"r","Math_min":"s","Math_max":"t","Math_floor":"u","Math_ceil":"v","Math_trunc":"w","Math_sqrt":"x","abort":"y","nan":"z","infinity":"A","fimport$0":"B","fimport$1":"C","global$0":"D","FUNCTION_TABLE":"E","__wasm_memory_size":"F","wasm2js_memory_fill":"G","dest":"H","value":"I","size":"J","_global$0":"K","asmFunc":"L","env":"M","wasmImports":"N","$0":"O","$1":"P","$2":"Q","$3":"R","$4":"S","$5":"T","$6":"U","$7":"V","$8":"W","$9":"X","$10":"Y","$11":"Z"}
