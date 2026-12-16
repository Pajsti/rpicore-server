"""
BME280 / BMP280 přes I2C (smbus2) – teplota, tlak, vlhkost.

Kompenzace podle datasheetu Bosch (varianta s plovoucí čárkou), měření ve „forced“ režimu:
čidlo změří jednou a usne, takže se nezahřívá a nevadí ani občasné čtení jiným skriptem.
BMP280 (chip id 0x58) vlhkost nemá → humidity = None.
"""

from __future__ import annotations

import time


def _s16(v: int) -> int:
    return v - 65536 if v > 32767 else v


def _s12(v: int) -> int:
    return v - 4096 if v > 2047 else v


class BME280:
    CHIP_BME = 0x60
    CHIP_BMP = (0x56, 0x57, 0x58)

    def __init__(self, bus: int = 3, address: int = 0x76) -> None:
        import smbus2  # type: ignore
        self._smbus = smbus2.SMBus(bus)
        self.addr = address
        # Any failure here (sensor not answering = Errno 6) must close the bus: the caller
        # retries every 2 min and an unclosed /dev/i2c-N per retry exhausted the 1024 fds
        # of the whole service (WebUI stopped accepting connections).
        try:
            chip = self._smbus.read_byte_data(address, 0xD0)
            if chip != self.CHIP_BME and chip not in self.CHIP_BMP:
                raise RuntimeError(f"Na adrese 0x{address:02x} není BME280/BMP280 (chip id 0x{chip:02x})")
            self.model = "BME280" if chip == self.CHIP_BME else "BMP280"
            self._load_calibration()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            self._smbus.close()
        except Exception:
            pass

    def _load_calibration(self) -> None:
        c = self._smbus.read_i2c_block_data(self.addr, 0x88, 26)
        u = lambda i: c[i] | (c[i + 1] << 8)
        self.T = [u(0), _s16(u(2)), _s16(u(4))]
        self.P = [u(6)] + [_s16(u(i)) for i in range(8, 24, 2)]
        self.H = None
        if self.model == "BME280":
            h = self._smbus.read_i2c_block_data(self.addr, 0xE1, 7)
            self.H = [
                c[25],                                        # H1 (0xA1)
                _s16(h[0] | (h[1] << 8)),                     # H2
                h[2],                                         # H3
                _s12((h[3] << 4) | (h[4] & 0x0F)),            # H4
                _s12((h[5] << 4) | (h[4] >> 4)),              # H5
                h[6] - 256 if h[6] > 127 else h[6],           # H6
            ]

    def read(self) -> dict:
        b = self._smbus
        if self.H is not None:
            b.write_byte_data(self.addr, 0xF2, 0x01)          # vlhkost ×1 (platí až po zápisu 0xF4)
        b.write_byte_data(self.addr, 0xF4, (1 << 5) | (1 << 2) | 0x01)   # T ×1, P ×1, forced
        deadline = time.monotonic() + 0.2
        time.sleep(0.01)
        while b.read_byte_data(self.addr, 0xF3) & 0x08 and time.monotonic() < deadline:
            time.sleep(0.003)
        d = b.read_i2c_block_data(self.addr, 0xF7, 8)
        adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        adc_h = (d[6] << 8) | d[7]
        if adc_t == 0x80000:
            raise RuntimeError("Čidlo nevrátilo měření")

        T1, T2, T3 = self.T
        v1 = (adc_t / 16384.0 - T1 / 1024.0) * T2
        v2 = ((adc_t / 131072.0 - T1 / 8192.0) ** 2) * T3
        t_fine = v1 + v2
        temperature = t_fine / 5120.0

        P1, P2, P3, P4, P5, P6, P7, P8, P9 = self.P
        v1 = t_fine / 2.0 - 64000.0
        v2 = v1 * v1 * P6 / 32768.0 + v1 * P5 * 2.0
        v2 = v2 / 4.0 + P4 * 65536.0
        v1 = (P3 * v1 * v1 / 524288.0 + P2 * v1) / 524288.0
        v1 = (1.0 + v1 / 32768.0) * P1
        pressure = None
        if v1:
            p = (1048576.0 - adc_p - v2 / 4096.0) * 6250.0 / v1
            p += (P9 * p * p / 2147483648.0 + p * P8 / 32768.0 + P7) / 16.0
            pressure = p / 100.0                                 # hPa

        humidity = None
        if self.H is not None and adc_h != 0x8000:
            H1, H2, H3, H4, H5, H6 = self.H
            h = t_fine - 76800.0
            h = (adc_h - (H4 * 64.0 + H5 / 16384.0 * h)) * (
                H2 / 65536.0 * (1.0 + H6 / 67108864.0 * h * (1.0 + H3 / 67108864.0 * h)))
            h *= 1.0 - H1 * h / 524288.0
            humidity = min(100.0, max(0.0, h))

        return {"temperature": temperature, "pressure": pressure, "humidity": humidity}
