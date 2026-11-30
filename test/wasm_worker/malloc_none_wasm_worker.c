#include <emscripten/emscripten.h>
#include <emscripten/console.h>
#include <emscripten/wasm_worker.h>
#include <assert.h>

// Tests that Wasm Workers can be used with -sMALLOC=none. The main thread TLS
// block is carved out with sbrk() at startup, so sbrk() must be available even
// when no system allocator is linked in.

_Thread_local int tls = 1;

static _Alignas(16) char stack[4096];

void do_exit() {
  // The worker writing to its own TLS copy must not affect the main thread.
  assert(tls == 42);
  emscripten_out("done");
  emscripten_terminate_all_wasm_workers();
  emscripten_force_exit(0);
}

void run_in_worker() {
  assert(emscripten_current_thread_is_wasm_worker());
  assert(tls == 1);
  tls = 123456;
  emscripten_wasm_worker_post_function_v(EMSCRIPTEN_WASM_WORKER_ID_PARENT, do_exit);
}

int main() {
  assert(!emscripten_current_thread_is_wasm_worker());
  assert(tls == 1);
  tls = 42;
  emscripten_wasm_worker_t worker = emscripten_create_wasm_worker(stack, sizeof(stack));
  assert(worker);
  emscripten_wasm_worker_post_function_v(worker, run_in_worker);
  emscripten_exit_with_live_runtime();
}
