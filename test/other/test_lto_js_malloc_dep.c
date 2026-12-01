#include <stdio.h>
#include <emscripten.h>

int main() {
  // emscripten_run_script_string() is implemented in JS, and depends on
  // realloc().  Nothing in the native code here references the allocator, so
  // the only thing that pulls the malloc library into the link is that JS
  // library dependency.
  puts(emscripten_run_script_string("'hello from JS'"));
  return 0;
}
