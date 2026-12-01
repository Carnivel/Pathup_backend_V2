import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


# ─── RFC 6238 TOTP & Encrypted Secret Helpers ────────────────────────────────


def _fernet_instance() -> Fernet:
    raw_secret = getattr(settings, 'CMS_MFA_KEY', '') or f"pathup-cms-mfa:{settings.SECRET_KEY}"
    digest = hashlib.sha256(raw_secret.encode('utf-8')).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_totp_secret(secret_b32: str) -> str:
    return _fernet_instance().encrypt(secret_b32.encode('utf-8')).decode('utf-8')


def decrypt_totp_secret(token: str) -> str:
    if not token:
        return ''
    try:
        return _fernet_instance().decrypt(token.encode('utf-8')).decode('utf-8')
    except InvalidToken:
        return ''


def generate_totp_secret(length_bytes: int = 20) -> str:
    raw = secrets.token_bytes(length_bytes)
    return base64.b32encode(raw).decode('ascii').rstrip('=')


def _totp_at(secret_b32: str, counter: int, digits: int = 6) -> str:
    padded = secret_b32.strip().upper().replace(' ', '')
    pad_len = (-len(padded)) % 8
    key = base64.b32decode(padded + ('=' * pad_len))
    msg = struct.pack('>Q', counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10**digits)).zfill(digits)


def verify_totp_code(secret_b32: str, code: str, *, valid_window: int = 2, interval: int = 30, now_ts: int | None = None) -> bool:
    if not secret_b32 or not code:
        return False
    clean = ''.join(ch for ch in str(code) if ch.isdigit())
    if len(clean) != 6:
        return False
    ts = int(now_ts if now_ts is not None else time.time())
    current_counter = ts // interval
    for drift in range(-valid_window, valid_window + 1):
        expected = _totp_at(secret_b32, current_counter + drift)
        if hmac.compare_digest(expected, clean):
            return True
    return False


def build_otpauth_uri(username: str, secret_b32: str, issuer: str | None = None) -> str:
    iss = issuer or getattr(settings, 'CMS_MFA_ISSUER', 'PathUp CMS Studio')
    label = f"{iss}:{username}"
    return (
        f"otpauth://totp/{quote(label)}"
        f"?secret={secret_b32}&issuer={quote(iss)}&algorithm=SHA1&digits=6&period=30"
    )


def generate_backup_codes(count: int = 8) -> tuple[list[str], list[str]]:
    """Return (plaintext_codes, salted_hashes)."""
    salt = hashlib.sha256(f"backup-salt:{settings.SECRET_KEY}".encode('utf-8')).hexdigest()[:16]
    plain = []
    hashed = []
    for _ in range(count):
        raw = f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        plain.append(raw)
        hashed.append(hash_backup_code(raw, salt=salt))
    return plain, hashed


def hash_backup_code(raw_code: str, *, salt: str | None = None) -> str:
    resolved_salt = salt or hashlib.sha256(f"backup-salt:{settings.SECRET_KEY}".encode('utf-8')).hexdigest()[:16]
    normalized = ''.join(ch for ch in str(raw_code).upper() if ch.isalnum())
    return hashlib.sha256(f"{resolved_salt}:{normalized}".encode('utf-8')).hexdigest()


# ─── Minimal ISO-18004 QR Code Generator (Byte Mode, ECC-L, Ver 1-9) ─────────

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(deg: int) -> list[int]:
    poly = [1]
    for i in range(deg):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ecc_len: int) -> list[int]:
    gen = _rs_generator_poly(ecc_len)
    res = list(data) + [0] * ecc_len
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data):]


# (version, total_data_codewords, ecc_per_block, group1_blocks, group1_data, group2_blocks, group2_data) for ECC-L
_QR_VERSION_SPECS = [
    (1, 19, 7, 1, 19, 0, 0),
    (2, 34, 10, 1, 34, 0, 0),
    (3, 55, 15, 1, 55, 0, 0),
    (4, 80, 20, 1, 80, 0, 0),
    (5, 108, 26, 1, 108, 0, 0),
    (6, 136, 18, 2, 68, 0, 0),
    (7, 156, 20, 2, 78, 0, 0),
    (8, 194, 24, 2, 97, 0, 0),
    (9, 232, 30, 2, 116, 0, 0),
]

_ALIGNMENT_LOCATIONS = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
}


def _place_finder(matrix, reserved, r: int, c: int):
    size = len(matrix)
    for dr in range(-1, 8):
        for dc in range(-1, 8):
            rr, cc = r + dr, c + dc
            if 0 <= rr < size and 0 <= cc < size:
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    matrix[rr][cc] = 1 if dark else 0
                else:
                    matrix[rr][cc] = 0
                reserved[rr][cc] = True


def _place_alignment(matrix, reserved, r: int, c: int):
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            dark = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
            matrix[r + dr][c + dc] = 1 if dark else 0
            reserved[r + dr][c + dc] = True


def _encode_qr_matrix(text: str) -> list[list[int]]:
    raw = text.encode('utf-8')
    spec = None
    for cand in _QR_VERSION_SPECS:
        ver, data_cap = cand[0], cand[1]
        count_bits = 8 if ver < 10 else 16
        needed_bits = 4 + count_bits + len(raw) * 8
        if needed_bits <= data_cap * 8:
            spec = cand
            break
    if not spec:
        raise ValueError("Payload too long for QR SVG encoder.")

    ver, data_cap, ecc_per_blk, g1_b, g1_d, g2_b, g2_d = spec
    bits = []
    bits.extend([0, 1, 0, 0])  # Byte mode indicator 0100
    for shift in range(7, -1, -1):
        bits.append((len(raw) >> shift) & 1)
    for b in raw:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)
    for _ in range(min(4, data_cap * 8 - len(bits))):
        bits.append(0)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for j in range(8):
            val = (val << 1) | bits[i + j]
        codewords.append(val)

    pad_idx = 0
    while len(codewords) < data_cap:
        codewords.append(0xEC if pad_idx % 2 == 0 else 0x11)
        pad_idx += 1

    blocks_data = []
    blocks_ecc = []
    pos = 0
    for _ in range(g1_b):
        blk = codewords[pos : pos + g1_d]
        pos += g1_d
        blocks_data.append(blk)
        blocks_ecc.append(_rs_remainder(blk, ecc_per_blk))
    for _ in range(g2_b):
        blk = codewords[pos : pos + g2_d]
        pos += g2_d
        blocks_data.append(blk)
        blocks_ecc.append(_rs_remainder(blk, ecc_per_blk))

    interleaved = []
    max_d = max(len(b) for b in blocks_data)
    for idx in range(max_d):
        for blk in blocks_data:
            if idx < len(blk):
                interleaved.append(blk[idx])
    for idx in range(ecc_per_blk):
        for blk in blocks_ecc:
            interleaved.append(blk[idx])

    stream_bits = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)

    size = ver * 4 + 17
    matrix = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    _place_finder(matrix, reserved, 0, 0)
    _place_finder(matrix, reserved, 0, size - 7)
    _place_finder(matrix, reserved, size - 7, 0)

    centers = _ALIGNMENT_LOCATIONS[ver]
    for r in centers:
        for c in centers:
            if not reserved[r][c]:
                _place_alignment(matrix, reserved, r, c)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            matrix[6][i] = bit
            reserved[6][i] = True
        if not reserved[i][6]:
            matrix[i][6] = bit
            reserved[i][6] = True

    matrix[size - 8][8] = 1
    reserved[size - 8][8] = True

    for i in range(9):
        if not reserved[8][i]:
            reserved[8][i] = True
        if not reserved[i][8]:
            reserved[i][8] = True
    for i in range(8):
        if not reserved[8][size - 1 - i]:
            reserved[8][size - 1 - i] = True
        if not reserved[size - 1 - i][8]:
            reserved[size - 1 - i][8] = True

    if ver >= 7:
        version_bch = {7: 0x07C94, 8: 0x085BC, 9: 0x09A99}[ver]
        bit_pos = 0
        for i in range(6):
            for j in range(3):
                vbit = (version_bch >> bit_pos) & 1
                matrix[i][size - 11 + j] = vbit
                matrix[size - 11 + j][i] = vbit
                reserved[i][size - 11 + j] = True
                reserved[size - 11 + j][i] = True
                bit_pos += 1

    # Place data bits upward/downward two-column zigzag
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dx in (0, -1):
                cc = col + dx
                if not reserved[row][cc]:
                    bit = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    bit_idx += 1
                    # Apply Mask 0 ((row + col) % 2 == 0)
                    if (row + cc) % 2 == 0:
                        bit ^= 1
                    matrix[row][cc] = bit
        col -= 2
        upward = not upward

    # Format bits for ECC-L (01) + Mask 0 (000) -> BCH = 111011111000100
    fmt_bits = [int(ch) for ch in '111011111000100']
    for i in range(6):
        matrix[8][i] = fmt_bits[i]
        matrix[size - 1 - i][8] = fmt_bits[i]
    matrix[8][7] = fmt_bits[6]
    matrix[8][8] = fmt_bits[7]
    matrix[7][8] = fmt_bits[8]
    matrix[size - 7][8] = fmt_bits[6]
    for i in range(9, 15):
        matrix[14 - i][8] = fmt_bits[i]
    for i in range(7, 15):
        matrix[8][size - 15 + i] = fmt_bits[i]

    return matrix


def generate_qr_svg(uri: str, *, module_px: int = 5, quiet: int = 3) -> str:
    try:
        import segno
        qr = segno.make(uri, error='l', boost_error=False)
        return qr.svg_inline(scale=module_px, dark='#1E2B18', light='#ffffff', border=quiet)
    except ImportError:
        pass
    matrix = _encode_qr_matrix(uri)
    size = len(matrix)
    dim = (size + quiet * 2) * module_px
    rects = []
    for r, row in enumerate(matrix):
        for c, cell in enumerate(row):
            if cell:
                x = (c + quiet) * module_px
                y = (r + quiet) * module_px
                rects.append(f'<rect x="{x}" y="{y}" width="{module_px}" height="{module_px}" />')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<g fill="#1E2B18">{"".join(rects)}</g>'
        f'</svg>'
    )
