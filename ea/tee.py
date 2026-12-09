"""Parses a PTY byte stream, pulling out the shell-integration markers the sandbox's bash
hooks emit and stripping them from what the browser renders.

    command start:  \\x01EAC:<command>\\x01
    command end:    \\x01EAX:<-?digits>\\x01

`consume` returns the marker-free bytes plus events: ("started", command) and
("finished", exit_code, output), where output is what the command printed between the two.
"""

SOH = 0x01
MAX_PENDING = 64 * 1024  # an unterminated "marker" this long is just binary noise


class ShellTeeParser:
    def __init__(self):
        self.buffer = bytearray()
        self.current = bytearray()

    def consume(self, data: bytes):
        self.buffer += data
        display = bytearray()
        events = []
        while True:
            i = self.buffer.find(SOH)
            if i < 0:
                display += self.buffer
                self.current += self.buffer
                self.buffer.clear()
                break
            if i > 0:
                display += self.buffer[:i]
                self.current += self.buffer[:i]
                del self.buffer[:i]
            result = self._parse_marker(self.buffer)
            if result == "incomplete" and len(self.buffer) <= MAX_PENDING:
                break  # keep the partial marker for the next read
            if isinstance(result, tuple):
                event, consumed = result
                if event[0] == "started":
                    self.current.clear()
                    events.append(event)
                else:
                    events.append(("finished", event[1], self.current.decode("utf-8", "replace")))
                    self.current.clear()
                del self.buffer[:consumed]
            else:  # invalid: a stray SOH is ordinary output
                display.append(SOH)
                self.current.append(SOH)
                del self.buffer[:1]
        return bytes(display), events

    @staticmethod
    def _parse_marker(b: bytearray):
        """`b[0]` is SOH. Returns (event, consumed), "incomplete", or "invalid"."""
        prefix_c, prefix_x = b"\x01EAC:", b"\x01EAX:"
        head = bytes(b[:5])
        if len(head) < 5:
            return "incomplete" if prefix_c.startswith(head) or prefix_x.startswith(head) else "invalid"
        if head == prefix_c:
            end = b.find(SOH, 5)
            if end < 0:
                return "incomplete"
            return ("started", b[5:end].decode("utf-8", "replace")), end + 1
        if head == prefix_x:
            idx = 5
            if idx < len(b) and b[idx] == 0x2D:
                idx += 1
            start_digits = idx
            while idx < len(b) and 0x30 <= b[idx] <= 0x39:
                idx += 1
            if idx >= len(b):
                return "incomplete"
            if b[idx] != SOH or idx == start_digits:
                return "invalid"
            return ("finished", int(b[5:idx])), idx + 1
        return "invalid"
