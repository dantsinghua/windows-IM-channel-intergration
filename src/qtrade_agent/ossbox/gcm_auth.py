"""Authentication of the ciphertext and its bit length for the existing GCM envelope."""
from __future__ import annotations

def _gmul(left: int, right: int) -> int:
    """GF(2^128) 乘法。约简多项式为 x^128 + x^7 + x^2 + x + 1。"""
    acc = 0
    value = left
    for bit in range(128):
        if (right >> (127 - bit)) & 1:
            acc ^= value
        if value & 1:
            value = (value >> 1) ^ 0xE1000000000000000000000000000000
        else:
            value >>= 1
    return acc


def _ghash(h: bytes, ciphertext: bytes) -> bytes:
    """无关联数据的 GHASH。长度按真实比特数，填充只用于分块。"""
    h_int = int.from_bytes(h, "big")
    state = 0
    padded = ciphertext + b"\x00" * ((-len(ciphertext)) % 16)
    for offset in range(0, len(padded), 16):
        block = int.from_bytes(padded[offset:offset + 16], "big")
        state = _gmul(state ^ block, h_int)
    length = len(ciphertext) * 8
    state = _gmul(state ^ length, h_int)
    return state.to_bytes(16, "big")
