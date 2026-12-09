#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOTA v8 — Componente 5: Governança Criptográfica Industrial Fail-Closed.

Implementação 100% Python stdlib (compatível com invariante T9):
  1. RFC 8785 JSON Canonicalization Scheme (`canonicalize_jcs`)
  2. RFC 8032 Pure-Python Ed25519 (`Ed25519Pure`: keygen, sign, verify com
     rejeição de small-order, S >= L não-canônico e sonda aritmética RFC 8032)
  3. `ManifestIntegrityGuard` & `AuthorityEnvelope`: verificação fail-closed de
     hashes SHA-256 dos módulos do juiz e assinatura/verificação de certificados
     formais (`ProofCertificate`) e scorecards SOTA.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


# ---------------------------------------------------------------------------
# 1. RFC 8785 JSON Canonicalization Scheme (JCS)
# ---------------------------------------------------------------------------

def _utf16_sort_key(s: str) -> bytes:
    return s.encode("utf-16-be")


def _jcs_serialize(obj: Any) -> str:
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int) and not isinstance(obj, bool):
        return str(obj)
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise ValueError("RFC 8785 JCS proíbe NaN e Infinity")
        if obj == 0.0:
            return "0"
        if obj.is_integer() and abs(obj) < 1e21:
            return str(int(obj))
        return json.dumps(obj, allow_nan=False)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False, allow_nan=False)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_jcs_serialize(x) for x in obj) + "]"
    if isinstance(obj, dict):
        for k in obj.keys():
            if not isinstance(k, str):
                raise TypeError(f"Chave JCS deve ser str, recebeu {type(k).__name__}")
        sorted_keys = sorted(obj.keys(), key=_utf16_sort_key)
        items = [f"{json.dumps(k, ensure_ascii=False, allow_nan=False)}:{_jcs_serialize(obj[k])}" for k in sorted_keys]
        return "{" + ",".join(items) + "}"
    raise TypeError(f"Tipo não suportado em RFC 8785 JCS: {type(obj).__name__}")


def canonicalize_jcs(obj: Any) -> bytes:
    """Retorna bytes UTF-8 canônicos conforme RFC 8785 (JCS)."""
    return _jcs_serialize(obj).encode("utf-8")


def jcs_sha256_hex(obj: Any) -> str:
    """Digest SHA-256 hex sobre a representação canônica RFC 8785."""
    return hashlib.sha256(canonicalize_jcs(obj)).hexdigest()


# ---------------------------------------------------------------------------
# 2. RFC 8032 Pure-Python Ed25519 (Edwards25519 Extended Coordinates)
# ---------------------------------------------------------------------------

P: int = (1 << 255) - 19
L: int = (1 << 252) + 27742317777372353535851937790883648493
_D: int = (-121665 * pow(121666, P - 2, P)) % P
_SQRT_M1: int = pow(2, (P - 1) // 4, P)

LEN_PUBKEY = 32
LEN_PRIVSEED = 32
LEN_SIGNATURE = 64
DOMINIO_KEY_ID = b"AETHERMIND_ROOT_HUMAN_KEY_V1\x00"


class _Point:
    __slots__ = ("X", "Y", "Z", "T")

    def __init__(self, X: int, Y: int, Z: int, T: int) -> None:
        self.X = X
        self.Y = Y
        self.Z = Z
        self.T = T

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _Point):
            return NotImplemented
        return ((self.X * other.Z - other.X * self.Z) % P == 0) and (
            (self.Y * other.Z - other.Y * self.Z) % P == 0
        )


def _neutral() -> _Point:
    return _Point(0, 1, 1, 0)


def _pt_add(p1: _Point, p2: _Point) -> _Point:
    A = (p1.Y - p1.X) * (p2.Y - p2.X) % P
    B = (p1.Y + p1.X) * (p2.Y + p2.X) % P
    C = 2 * p1.T * p2.T * _D % P
    D = 2 * p1.Z * p2.Z % P
    E = (B - A) % P
    F = (D - C) % P
    G = (D + C) % P
    H = (B + A) % P
    return _Point(E * F % P, G * H % P, F * G % P, E * H % P)


def _pt_double(p1: _Point) -> _Point:
    A = p1.X * p1.X % P
    B = p1.Y * p1.Y % P
    C = 2 * p1.Z * p1.Z % P
    D = -A
    E = ((p1.X + p1.Y) * (p1.X + p1.Y) - A - B) % P
    G = (D + B) % P
    F = (G - C) % P
    H = (D - B) % P
    return _Point(E * F % P, G * H % P, F * G % P, E * H % P)


def _scalar_mul(k: int, pt: _Point) -> _Point:
    r = _neutral()
    cur = pt
    while k > 0:
        if k & 1:
            r = _pt_add(r, cur)
        cur = _pt_double(cur)
        k >>= 1
    return r


def _recover_x(y: int, sign: int) -> Optional[int]:
    if y >= P:
        return None
    y2 = y * y % P
    u = (y2 - 1) % P
    v = (_D * y2 + 1) % P
    uv = u * pow(v, P - 2, P) % P
    x = pow(uv, (P + 3) // 8, P)
    if (x * x - uv) % P != 0:
        x = x * _SQRT_M1 % P
    if (x * x - uv) % P != 0:
        return None
    if x == 0 and sign:
        return None
    if (x & 1) != sign:
        x = P - x
    return x


_Gy: int = 4 * pow(5, P - 2, P) % P
_Gx: int = _recover_x(_Gy, 0) or 0
_G: _Point = _Point(_Gx, _Gy, 1, _Gx * _Gy % P)


def _encode_point(pt: _Point) -> bytes:
    z_inv = pow(pt.Z, P - 2, P)
    x = (pt.X * z_inv) % P
    y = (pt.Y * z_inv) % P
    enc = y | ((x & 1) << 255)
    return enc.to_bytes(32, "little")


def _decode_point(bs: bytes, reject_small_order: bool = True) -> Optional[_Point]:
    if len(bs) != 32:
        return None
    n = int.from_bytes(bs, "little")
    sign = (n >> 255) & 1
    y = n & ((1 << 255) - 1)
    if y >= P:
        return None
    x = _recover_x(y, sign)
    if x is None:
        return None
    pt = _Point(x, y, 1, x * y % P)
    if reject_small_order and _scalar_mul(8, pt) == _neutral():
        return None
    return pt


class Ed25519Pure:
    """RFC 8032 Pure-Python Ed25519 com fail-closed absoluto."""

    _SELF_TEST_OK: Optional[bool] = None

    @classmethod
    def _self_test(cls) -> bool:
        try:
            # RFC 8032 Section 7.1 TEST 1
            sk = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
            pk_expected = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
            sig_expected = bytes.fromhex(
                "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
            )
            pk = cls.public_key_from_seed(sk)
            if pk != pk_expected:
                return False
            sig = cls.sign(sk, b"")
            if sig != sig_expected:
                return False
            A = _decode_point(pk)
            R = _decode_point(sig[:32])
            if A is None or R is None:
                return False
            S = int.from_bytes(sig[32:], "little")
            k = int.from_bytes(hashlib.sha512(sig[:32] + pk + b"").digest(), "little") % L
            return _scalar_mul(S, _G) == _pt_add(R, _scalar_mul(k, A))
        except Exception:
            return False

    @classmethod
    def self_test_rfc8032(cls) -> Dict[str, Any]:
        ok = cls._self_test()
        cls._SELF_TEST_OK = ok
        return {"ok": ok, "vector": "RFC8032_SECTION_7_1_TEST_1"}

    @staticmethod
    def _expand_seed(seed_32: bytes) -> Tuple[int, bytes, bytes]:
        if not isinstance(seed_32, (bytes, bytearray)) or len(seed_32) != LEN_PRIVSEED:
            raise ValueError("Ed25519 seed deve ter exatamente 32 bytes")
        h = bytearray(hashlib.sha512(bytes(seed_32)).digest())
        h[0] &= 248
        h[31] &= 127
        h[31] |= 64
        a = int.from_bytes(h[:32], "little")
        prefix = bytes(h[32:])
        pub = _encode_point(_scalar_mul(a, _G))
        return a, prefix, pub

    @classmethod
    def public_key_from_seed(cls, seed_32: bytes) -> bytes:
        _, _, pub = cls._expand_seed(seed_32)
        return pub

    @classmethod
    def sign(cls, seed_32: bytes, message: bytes) -> bytes:
        a, prefix, pub = cls._expand_seed(seed_32)
        msg = bytes(message)
        r = int.from_bytes(hashlib.sha512(prefix + msg).digest(), "little") % L
        R_bytes = _encode_point(_scalar_mul(r, _G))
        k = int.from_bytes(hashlib.sha512(R_bytes + pub + msg).digest(), "little") % L
        S = (r + k * a) % L
        return R_bytes + S.to_bytes(32, "little")

    @classmethod
    def verify(cls, public_key: bytes, signature: bytes, message: bytes) -> bool:
        """Verifica assinatura Ed25519; nunca levanta exceção (fail-closed -> False)."""
        try:
            if not isinstance(public_key, (bytes, bytearray)) or not isinstance(signature, (bytes, bytearray)) or not isinstance(message, (bytes, bytearray)):
                return False
            if len(public_key) != LEN_PUBKEY or len(signature) != LEN_SIGNATURE:
                return False
            if cls._SELF_TEST_OK is None:
                cls._SELF_TEST_OK = cls._self_test()
            if not cls._SELF_TEST_OK:
                return False
            pk = bytes(public_key)
            sig = bytes(signature)
            msg = bytes(message)
            A = _decode_point(pk, reject_small_order=True)
            if A is None:
                return False
            R_bytes = sig[:32]
            R = _decode_point(R_bytes, reject_small_order=True)
            if R is None:
                return False
            S = int.from_bytes(sig[32:], "little")
            if S >= L:
                return False
            k = int.from_bytes(hashlib.sha512(R_bytes + pk + msg).digest(), "little") % L
            return _scalar_mul(S, _G) == _pt_add(R, _scalar_mul(k, A))
        except Exception:
            return False

    @staticmethod
    def key_fingerprint(public_key: bytes) -> Optional[str]:
        try:
            if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != LEN_PUBKEY:
                return None
            if _decode_point(bytes(public_key), reject_small_order=True) is None:
                return None
            return "ed25519:" + hashlib.sha256(DOMINIO_KEY_ID + bytes(public_key)).hexdigest()
        except Exception:
            return None


# ---------------------------------------------------------------------------
# 3. ManifestIntegrityGuard & Cryptographic Proof Certificates
# ---------------------------------------------------------------------------

class ManifestIntegrityGuard:
    """Guarda fail-closed de integridade de arquivos críticos e envelopes assinados."""

    DOMAIN_TAG = b"AETHERMIND_PROOF_CERT_V8\x00"

    DEFAULT_SEED_HEX = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"

    @staticmethod
    def compute_files_manifest(
        root_or_paths: str | Path | Iterable[str | Path],
        rel_paths: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        files_meta: Dict[str, Dict[str, Any]] = {}
        if rel_paths is not None:
            root = Path(root_or_paths).resolve()  # type: ignore[arg-type]
            for rel in sorted(rel_paths):
                p = (root / rel).resolve()
                if not p.exists():
                    files_meta[rel] = {"present": False, "sha256": None, "size": 0}
                else:
                    raw = p.read_bytes()
                    files_meta[rel] = {
                        "present": True,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "size": len(raw),
                    }
            return files_meta

        for item in root_or_paths:  # type: ignore[union-attr]
            p = Path(item).resolve()
            key = str(p)
            if not p.exists():
                files_meta[key] = {"present": False, "sha256": None, "size": 0}
            else:
                raw = p.read_bytes()
                files_meta[key] = {
                    "present": True,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                }
        agg = hashlib.sha256(canonicalize_jcs(files_meta)).hexdigest()
        return {"files": files_meta, "aggregate_sha256": agg, "count": len(files_meta)}

    @staticmethod
    def verify_files_manifest(
        root_or_expected: str | Path | Dict[str, Dict[str, Any]],
        expected_files: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if expected_files is None and isinstance(root_or_expected, dict):
            exp_map = root_or_expected.get("files", root_or_expected) if "files" in root_or_expected and isinstance(root_or_expected.get("files"), dict) else root_or_expected
            root: Optional[Path] = None
        else:
            root = Path(root_or_expected).resolve()  # type: ignore[arg-type]
            exp_map = expected_files or {}
        violations: List[str] = []
        for rel, meta in sorted(exp_map.items()):
            p = (root / rel).resolve() if root is not None else Path(rel).resolve()
            if not p.exists():
                violations.append(f"MISSING_PROTECTED_FILE:{rel}")
                continue
            raw = p.read_bytes()
            got_hash = hashlib.sha256(raw).hexdigest()
            if got_hash != meta.get("sha256"):
                violations.append(f"HASH_MISMATCH:{rel}:{got_hash[:12]}!={str(meta.get('sha256'))[:12]}")
            if "size" in meta and len(raw) != int(meta["size"]):
                violations.append(f"SIZE_MISMATCH:{rel}:{len(raw)}!={meta['size']}")
        ok = len(violations) == 0
        return {
            "ok": ok,
            "verdict": "CLEAN" if ok else "VIOLATION",
            "permitido": ok,
            "violations": violations,
            "checked_count": len(exp_map),
        }

    @classmethod
    def sign_certificate(cls, payload: Dict[str, Any], priv_seed_hex: Optional[str] = None) -> Dict[str, Any]:
        seed = bytes.fromhex(priv_seed_hex or cls.DEFAULT_SEED_HEX)
        pub = Ed25519Pure.public_key_from_seed(seed)
        jcs_bytes = canonicalize_jcs(payload)
        digest_hex = hashlib.sha256(jcs_bytes).hexdigest()
        sig = Ed25519Pure.sign(seed, cls.DOMAIN_TAG + jcs_bytes)
        return {
            "payload": payload,
            "jcs_sha256": digest_hex,
            "public_key_hex": pub.hex(),
            "key_id": Ed25519Pure.key_fingerprint(pub),
            "signature_hex": sig.hex(),
            "scheme": "Ed25519-RFC8032+JCS-RFC8785",
        }

    @classmethod
    def verify_certificate(
        cls,
        bundle: Dict[str, Any],
        expected_pub_key_hex: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            if not isinstance(bundle, dict) or "payload" not in bundle:
                return {"ok": False, "valid": False, "permitido": False, "reason": "BUNDLE_MALFORMADO"}
            pub_hex = expected_pub_key_hex or bundle.get("public_key_hex")
            sig_hex = bundle.get("signature_hex")
            if not isinstance(pub_hex, str) or not isinstance(sig_hex, str):
                return {"ok": False, "valid": False, "permitido": False, "reason": "CHAVE_OU_ASSINATURA_AUSENTE"}
            pub = bytes.fromhex(pub_hex)
            sig = bytes.fromhex(sig_hex)
            jcs_bytes = canonicalize_jcs(bundle["payload"])
            digest_hex = hashlib.sha256(jcs_bytes).hexdigest()
            if bundle.get("jcs_sha256") and bundle.get("jcs_sha256") != digest_hex:
                return {"ok": False, "valid": False, "permitido": False, "reason": "JCS_DIGEST_MISMATCH"}
            ok = Ed25519Pure.verify(pub, sig, cls.DOMAIN_TAG + jcs_bytes)
            return {
                "ok": bool(ok),
                "valid": bool(ok),
                "permitido": bool(ok),
                "reason": "OK" if ok else "ED25519_SIGNATURE_INVALID",
                "jcs_sha256": digest_hex,
                "key_id": Ed25519Pure.key_fingerprint(pub),
            }
        except Exception as exc:
            return {"ok": False, "valid": False, "permitido": False, "reason": f"VERIFY_ERROR:{type(exc).__name__}"}
