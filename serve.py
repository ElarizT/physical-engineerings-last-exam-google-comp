# Copyright 2026 The plumbline authors
# SPDX-License-Identifier: Apache-2.0
"""Entry point: a WebSocket server on $PORT that runs one task per connection.

The protocol side is the competition kit's `taskbridge.py`, unchanged. The
harness itself is `harness.py`.
"""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
