# Copyright 2026 The Emscripten Authors.  All rights reserved.
# Emscripten is available under two separate licenses, the MIT license and the
# University of Illinois/NCSA Open Source License.  Both these licenses can be
# found in the LICENSE file.

import io
import select
import sys


class BlockingFileIO(io.FileIO):
  """A file that waits until all data is written, even if it is in non-blocking mode."""

  def write(self, data):
    data = memoryview(data).cast('B')
    size = len(data)
    while data:
      written = super().write(data)
      if written is None:
        # The pipe is full, so wait until there is space in it. Use a timeout, since
        # select() might not notice if the mode of the pipe changes in the meanwhile.
        select.select([], [self], [], 1)
      else:
        data = data[written:]
    return size


def make_blocking(stream):
  file = BlockingFileIO(stream.fileno(), 'w', closefd=False)
  # With `python -u` there is no buffering.
  buffer = file if isinstance(stream.buffer, io.RawIOBase) else io.BufferedWriter(file)
  return io.TextIOWrapper(buffer, encoding=stream.encoding, errors=stream.errors,
                          line_buffering=stream.line_buffering, write_through=stream.write_through)


def init():
  """Make stdout and stderr work also if they are switched to non-blocking mode.

  When Node.js starts, it switches the pipes that it inherits as its stdout and
  stderr to non-blocking mode, and does not switch them back if it is killed. The
  mode is shared by all processes that use the pipe, so if whoever reads our output
  is slow, printing would fail with a BlockingIOError.
  """
  if sys.platform == 'win32':
    return
  sys.stdout.flush()
  sys.stderr.flush()
  sys.stdout = make_blocking(sys.stdout)
  sys.stderr = make_blocking(sys.stderr)
