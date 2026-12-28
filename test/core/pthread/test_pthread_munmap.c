// Copyright 2026 The Emscripten Authors.  All rights reserved.
// Emscripten is available under two separate licenses, the MIT license and the
// University of Illinois/NCSA Open Source License.  Both these licenses can be
// found in the LICENSE file.

#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

// Unmap memory while other threads immediately reuse and overwrite the memory
// that was freed. munmap() must not access the freed memory.

#define NUM_THREADS 4
#define NUM_ITERATIONS 20000
#define MAP_SIZE 64

void* map_thread(void* arg) {
  for (int i = 0; i < NUM_ITERATIONS; ++i) {
    void* p = mmap(NULL, MAP_SIZE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    assert(p != MAP_FAILED);
    int rtn = munmap(p, MAP_SIZE);
    assert(rtn == 0);
  }
  return NULL;
}

void* malloc_thread(void* arg) {
  for (int i = 0; i < NUM_ITERATIONS; ++i) {
    // Allocate like mmap() does, to get the memory that munmap() just freed. The size
    // also covers the bookkeeping data at the end of the mapping.
    void* p;
    int rtn = posix_memalign(&p, 65536, MAP_SIZE + 32);
    assert(rtn == 0);
    // With this value, the overwritten data looks like a non-anonymous mapping, and
    // the debug version of dlmalloc aborts if it is freed.
    memset(p, 0x11, MAP_SIZE + 32);
    free(p);
  }
  return NULL;
}

int main() {
  pthread_t threads[NUM_THREADS * 2];
  for (int i = 0; i < NUM_THREADS * 2; ++i) {
    int rtn = pthread_create(&threads[i], NULL, i % 2 ? malloc_thread : map_thread, NULL);
    assert(rtn == 0);
  }
  for (int i = 0; i < NUM_THREADS * 2; ++i) {
    pthread_join(threads[i], NULL);
  }
  printf("done\n");
  return 0;
}
