"""A simulated brake controller speaking Modbus TCP: the SUT behind the real ammio."""

import socket
import struct
import threading
import time

STATUS_DELAY = 0.15  # seconds from the request to brake_status = 1
TYPES = {"uint8": 1, "int8": 1, "uint16": 1, "int16": 1, "uint32": 2, "int32": 2, "float32": 2, "float64": 4, "bool": 1}


class BrakeController:
    """Holding registers: 0 brake_request, 10 brake_status, 12-13 brake_pressure (float32).

    Registers 100+ hold one input per type, echoed back at 200+.
    """

    def __init__(self):
        self.silent = threading.Event()  # set: stop answering, like a controller that hangs
        self._regs = [0] * 300
        self._lock = threading.Lock()
        self._requested_at: float | None = None
        self._pressure = 0.0
        self._updated = time.monotonic()
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def config(self) -> dict:
        """The ammio configuration for this controller."""
        inputs = [{"var_id": "brake_request", "address": 0, "type": "uint8"}]
        outputs = [{"var_id": "brake_status", "address": 10, "type": "uint8"},
                   {"var_id": "brake_pressure", "address": 12, "type": "float32"}]
        offset = 0
        for vtype, size in TYPES.items():
            inputs.append({"var_id": f"in_{vtype}", "address": 100 + offset, "type": vtype})
            outputs.append({"var_id": f"out_{vtype}", "address": 200 + offset, "type": vtype})
            offset += size
        return {"brake": {"protocol": "modbus", "host": "127.0.0.1", "port": self.port,
                          "inputs": inputs, "outputs": outputs}}

    def close(self) -> None:
        self._server.close()

    def _update(self) -> None:
        now = time.monotonic()
        dt, self._updated = now - self._updated, now
        if not self._regs[0]:
            self._requested_at = None
        elif self._requested_at is None:
            self._requested_at = now
        engaged = self._requested_at is not None and now - self._requested_at >= STATUS_DELAY
        self._pressure = min(100.0, self._pressure + 500 * dt) if engaged else max(0.0, self._pressure - 500 * dt)
        self._regs[10] = int(engaged)
        self._regs[12:14] = struct.unpack(">HH", struct.pack(">f", self._pressure))
        self._regs[200:300] = self._regs[100:200]

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:  # closed
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        try:
            with connection, connection.makefile("rb") as stream:
                while len(header := stream.read(7)) == 7:
                    transaction, _, length, unit = struct.unpack(">HHHB", header)
                    reply = self._handle(stream.read(length - 1))
                    if not self.silent.is_set():
                        connection.sendall(struct.pack(">HHHB", transaction, 0, len(reply) + 1, unit) + reply)
        except OSError:  # ammio went away
            pass

    def _handle(self, pdu: bytes) -> bytes:
        function, address, count = struct.unpack(">BHH", pdu[:5])
        with self._lock:
            self._update()
            if function == 3:  # read holding registers
                return struct.pack(f">BB{count}H", 3, 2 * count, *self._regs[address:address + count])
            if function == 6:  # write one register
                self._regs[address] = count
                return pdu
            if function == 16:  # write several registers
                self._regs[address:address + count] = struct.unpack(f">{count}H", pdu[6:6 + 2 * count])
                return pdu[:5]
        return bytes([function | 0x80, 1])  # illegal function
