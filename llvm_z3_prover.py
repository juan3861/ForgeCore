#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Alive2-Style LLVM IR -> Z3 SMT Equivalence Verifier (C / C++, v2).

Compiles C/C++ functions via Clang (`-S -emit-llvm -O1` / `-O0`) into real
LLVM IR, unrolls bounded natural loops up to `max_unroll`, models symbolic
byte-addressed memory (`z3.Array`) for `ptr` arguments, `alloca`, `getelementptr`,
`load`, `store`, and constant globals, translates SSA CFGs (with `br i1`,
`switch`, `phi`, `i1`/`i8`/`i16`/`i32`/`i64`/`ptr` types, bitwise/arithmetic/
comparison/cast/select instructions, and pure LLVM intrinsics) into Z3 BitVec +
Array SMT expressions, and proves equivalence or produces concrete integer/array
counterexample witnesses.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from formal_verifier import _Z3_MAIN_CTX_LOCK  # shared C++ main_ctx guard
except Exception:
    _Z3_MAIN_CTX_LOCK = threading.RLock()

_LLVM_Z3_CACHE_LOCK = threading.Lock()
_LLVM_Z3_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_LLVM_Z3_CACHE_MAX = 512

try:
    import z3  # type: ignore
    HAS_Z3 = True
except Exception:
    z3 = None
    HAS_Z3 = False


DEFAULT_CLANGXX = r"F:\tools\llvm-mingw-20260922-ucrt-x86_64\bin\clang++.exe"

_ATTR_WORDS: Set[str] = {
    "dso_local", "dso_preemptable", "internal", "private", "external",
    "linkonce", "linkonce_odr", "weak", "weak_odr", "common", "appending",
    "extern_weak", "available_externally", "hidden", "protected", "default",
    "ccc", "fastcc", "coldcc", "win64cc", "x86_stdcallcc", "noundef",
    "signext", "zeroext", "inreg", "nonnull", "returned", "nofree", "nosync",
    "willreturn", "nounwind", "readnone", "readonly", "writeonly",
    "local_unnamed_addr", "unnamed_addr", "nsw", "nuw", "nusw", "exact", "disjoint",
    "inbounds", "nneg", "samesign", "nnan", "ninf", "nsz", "arcp",
    "contract", "afn", "reassoc", "fast", "tail", "musttail", "notail",
    "immarg", "nocapture", "nocreateundeforpoison", "speculatable",
    "writable", "dead_on_unwind", "dead_on_return", "volatile",
    "optnone", "noinline", "alwaysinline", "uwtable", "mustprogress", "nocallback",
}

_PAREN_ATTR_RE = re.compile(
    r"\b(?:range|align|dereferenceable|dereferenceable_or_null|captures|memory|allocsize|nofpclass|initializes|dead_on_return)\s*\([^()]*\)"
)
_TRAILING_MD_RE = re.compile(r"(?:,\s*![A-Za-z0-9_.-]+\s+(?:![0-9]+|!\{[^}]*\}))+\s*$")
_INT_TYPE_RE = re.compile(r"^i(\d+)$")
_SSA_TOKEN_RE = re.compile(r'%(?:"[^"]+"|[A-Za-z0-9_.$-]+)')


def _strip_paren_attrs(text: str) -> str:
    """Remove parenthesized LLVM attributes such as `range(i32 0, 10)`."""
    prev = None
    cur = text
    while prev != cur:
        prev = cur
        cur = _PAREN_ATTR_RE.sub("", cur)
    return cur


def _strip_comments(line: str) -> str:
    """Strip LLVM IR `;` line comments."""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";" and not in_quotes:
            return line[:idx]
    return line


def _split_top_level_commas(text: str) -> List[str]:
    """Split a string by commas outside parentheses, brackets, braces, and angle brackets."""
    parts: List[str] = []
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    depth_angle = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            depth_paren += 1
        elif ch == ")" and depth_paren > 0:
            depth_paren -= 1
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]" and depth_bracket > 0:
            depth_bracket -= 1
        elif ch == "{":
            depth_brace += 1
        elif ch == "}" and depth_brace > 0:
            depth_brace -= 1
        elif ch == "<":
            depth_angle += 1
        elif ch == ">" and depth_angle > 0:
            depth_angle -= 1
        elif ch == "," and depth_paren == 0 and depth_bracket == 0 and depth_brace == 0 and depth_angle == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_label(label: str) -> str:
    label = label.strip()
    if label.startswith("%"):
        label = label[1:]
    if len(label) >= 2 and label[0] == '"' and label[-1] == '"':
        label = label[1:-1]
    return label


def _demangle_itanium_name(symbol: str) -> str:
    """Extract the base C/C++ function identifier from an Itanium-mangled symbol."""
    if not symbol.startswith("_Z"):
        return symbol
    rest = symbol[2:]
    if rest.startswith("N"):
        # Nested name _ZN...E: grab first/last length-prefixed segment
        pos = 1
        segments: List[str] = []
        while pos < len(rest) and rest[pos] != "E":
            m = re.match(r"(\d+)", rest[pos:])
            if not m:
                break
            n = int(m.group(1))
            pos += len(m.group(1))
            segments.append(rest[pos:pos + n])
            pos += n
        if segments:
            return segments[-1]
    m = re.match(r"^(\d+)", rest)
    if m:
        n = int(m.group(1))
        start = len(m.group(1))
        if start + n <= len(rest):
            return rest[start:start + n]
    return symbol


def _parse_int_width(ty: str) -> Optional[int]:
    m = _INT_TYPE_RE.match(ty.strip())
    if not m:
        return None
    width = int(m.group(1))
    return width if width in (1, 8, 16, 32, 64) else width


def _parse_fp_bits(ty: str) -> Optional[int]:
    """Return bitwidth for LLVM IEEE-754 floating-point types (`float`=32, `double`=64)."""
    t = ty.strip()
    if t == "float":
        return 32
    if t == "double":
        return 64
    return None


def _parse_vector_type(ty: str) -> Optional[Tuple[int, int, bool]]:
    """Return (num_lanes, lane_bits, is_fp) for LLVM fixed vector types `<N x iM|float|double>`."""
    m = re.match(r"^<\s*(\d+)\s+x\s+(i\d+|float|double)\s*>$", ty.strip())
    if not m:
        return None
    lanes = int(m.group(1))
    if lanes <= 0 or lanes > 64:
        return None
    el_ty = m.group(2)
    if el_ty == "float":
        return lanes, 32, True
    if el_ty == "double":
        return lanes, 64, True
    w = _parse_int_width(el_ty)
    if w is not None:
        return lanes, w, False
    return None


def _parse_type_bits(ty: str) -> Optional[Tuple[int, bool]]:
    """Return (bitwidth, is_ptr) for integer, pointer, IEEE-754 scalar, or SIMD vector LLVM types."""
    t = ty.strip()
    if t == "ptr":
        return 64, True
    if t == "float":
        return 32, False
    if t == "double":
        return 64, False
    w = _parse_int_width(t)
    if w is not None:
        return w, False
    vt = _parse_vector_type(t)
    if vt is not None:
        return vt[0] * vt[1], False
    return None


def _llvm_type_byte_size(ty: str) -> int:
    """Return byte size of a scalar, vector, array, or packed/aligned struct LLVM type."""
    t = ty.strip()
    vt = _parse_vector_type(t)
    if vt is not None:
        return max(1, (vt[0] * vt[1] + 7) // 8)
    if t in ("i1", "i8"):
        return 1
    if t == "i16":
        return 2
    if t in ("i32", "float"):
        return 4
    if t in ("i64", "ptr", "double"):
        return 8
    if t == "i128":
        return 16
    w = _parse_int_width(t)
    if w is not None:
        return max(1, (w + 7) // 8)
    m_arr = re.match(r"^\[\s*(\d+)\s+x\s+(.+)\s*\]$", t)
    if m_arr:
        return int(m_arr.group(1)) * _llvm_type_byte_size(m_arr.group(2))
    if t.startswith("{") and t.endswith("}"):
        inner = t[1:-1].strip()
        if not inner:
            return 0
        fields = _split_top_level_commas(inner)
        offset = 0
        max_align = 1
        for f_ty in fields:
            sz, al = _llvm_type_size_align(f_ty)
            max_align = max(max_align, al)
            offset = (offset + al - 1) // al * al
            offset += sz
        return (offset + max_align - 1) // max_align * max_align
    raise _IRParseError(f"Unsupported LLVM aggregate/scalar type size: '{ty}'")


def _llvm_type_size_align(ty: str) -> Tuple[int, int]:
    """Return (byte_size, abi_align) for struct layout calculations."""
    t = ty.strip()
    m_arr = re.match(r"^\[\s*(\d+)\s+x\s+(.+)\s*\]$", t)
    if m_arr:
        n = int(m_arr.group(1))
        elem_sz, elem_al = _llvm_type_size_align(m_arr.group(2))
        return n * elem_sz, elem_al
    sz = _llvm_type_byte_size(t)
    if t.startswith("{") and t.endswith("}"):
        inner = t[1:-1].strip()
        if not inner:
            return 0, 1
        al = max(_llvm_type_size_align(f)[1] for f in _split_top_level_commas(inner))
        return sz, al
    return sz, min(sz, 8) if sz > 0 else 1


def _llvm_struct_field_offset(struct_ty: str, field_idx: int) -> Tuple[int, str]:
    """Return (byte_offset, field_type) for a struct field index."""
    inner = struct_ty.strip()[1:-1].strip()
    fields = _split_top_level_commas(inner)
    if field_idx < 0 or field_idx >= len(fields):
        raise _IRParseError(f"Struct GEP field index {field_idx} out of range for {struct_ty}")
    offset = 0
    for idx, f_ty in enumerate(fields):
        sz, al = _llvm_type_size_align(f_ty)
        offset = (offset + al - 1) // al * al
        if idx == field_idx:
            return offset, f_ty
        offset += sz
    raise _IRParseError(f"Struct GEP field lookup failed for {struct_ty}")


def _parse_const_init_bytes(ty: str, val_str: str) -> Optional[List[int]]:
    """Parse constant LLVM global initializer into little-endian bytes."""
    t = ty.strip()
    v = val_str.strip()
    if v == "zeroinitializer":
        return [0] * _llvm_type_byte_size(t)
    w = _parse_int_width(t)
    if w is not None:
        nbytes = max(1, (w + 7) // 8)
        try:
            num = int(v, 0)
        except ValueError:
            return None
        return [((num >> (8 * k)) & 0xFF) for k in range(nbytes)]
    m_arr = re.match(r"^\[\s*(\d+)\s+x\s+(.+)\s*\]$", t)
    if m_arr:
        count = int(m_arr.group(1))
        elem_ty = m_arr.group(2).strip()
        if v.startswith("[") and v.endswith("]"):
            items = _split_top_level_commas(v[1:-1].strip())
            if len(items) != count:
                return None
            out: List[int] = []
            for item in items:
                if not item.startswith(elem_ty):
                    # Split type prefix from value
                    parts = item.split(None, 1)
                    if len(parts) != 2:
                        return None
                    eb = _parse_const_init_bytes(parts[0], parts[1])
                else:
                    eb = _parse_const_init_bytes(elem_ty, item[len(elem_ty):].strip())
                if eb is None:
                    return None
                out.extend(eb)
            return out
        # String constant c"...\00"
        if elem_ty == "i8" and v.startswith('c"') and v.endswith('"'):
            raw = v[2:-1]
            out = []
            idx = 0
            while idx < len(raw):
                if raw[idx] == "\\" and idx + 2 < len(raw):
                    out.append(int(raw[idx + 1:idx + 3], 16))
                    idx += 3
                else:
                    out.append(ord(raw[idx]))
                    idx += 1
            return out if len(out) == count else None
    return None


@dataclass
class _IRParam:
    name: str
    bits: int
    is_ptr: bool = False
    is_fp: bool = False


@dataclass
class _IRBlock:
    label: str
    instructions: List[Tuple[Optional[str], str]] = field(default_factory=list)
    terminator: str = ""


@dataclass
class _IRFunction:
    raw_name: str
    demangled_name: str
    ret_bits: Optional[int]  # None means void
    params: List[_IRParam]
    entry_label: str
    blocks: Dict[str, _IRBlock]
    block_order: List[str]
    ret_is_ptr: bool = False
    ret_is_fp: bool = False
    globals_bytes: Dict[str, List[int]] = field(default_factory=dict)


class _IRParseError(Exception):
    pass


class _DualMethod:
    """Allows calling a method both on an instance and directly on the class."""

    def __init__(self, func):
        self.func = func

    def __get__(self, instance, owner=None):
        target = instance if instance is not None else owner()
        return self.func.__get__(target, owner)


class LLVMZ3Prover:
    """
    Alive2-style equivalence verifier for C and C++ functions.

    Compiles C/C++ source code with Clang into LLVM IR (`-O1`), translates SSA
    instructions and acyclic multi-block CFGs into Z3 BitVec constraints, and
    checks semantic equivalence across all inputs.
    """

    def __init__(self, clang_path: Optional[str] = None):
        self.clang_path = self._resolve_clang(clang_path)

    @staticmethod
    def _resolve_clang(clang_path: Optional[str]) -> Optional[str]:
        candidates = [
            clang_path,
            os.environ.get("FORGECORE_CLANGXX"),
            DEFAULT_CLANGXX,
            shutil.which("clang++"),
            shutil.which("clang"),
        ]
        for cand in candidates:
            if cand and os.path.isfile(cand):
                return cand
        return None

    def compile_to_ir(self, code: str, lang: str = "cpp", opt_level: str = "-O1") -> Tuple[bool, str, str]:
        """Compile C or C++ source to LLVM IR text using clang++, or pass through raw LLVM IR."""
        lang_norm = (lang or "cpp").strip().lower()
        if lang_norm in ("llvm_ir", "ir", "ll") or re.search(r"^\s*define\s+", code, flags=re.MULTILINE):
            return True, code, ""
        if not self.clang_path:
            return False, "", f"clang++ not found (expected {DEFAULT_CLANGXX})"

        x_lang = "c" if lang_norm == "c" else "c++"

        cmd = [self.clang_path, "-x", x_lang, "-S", "-emit-llvm", opt_level, "-", "-o", "-"]
        try:
            proc = subprocess.run(
                cmd,
                input=code,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return True, proc.stdout, ""
            # Fallback to temp file if stdin pipe fails on any flag/driver quirk
            suffix = ".c" if x_lang == "c" else ".cpp"
            with tempfile.TemporaryDirectory(prefix="llvm_z3_") as tmpdir:
                src_path = os.path.join(tmpdir, f"unit{suffix}")
                ll_path = os.path.join(tmpdir, "unit.ll")
                with open(src_path, "w", encoding="utf-8") as fh:
                    fh.write(code)
                proc2 = subprocess.run(
                    [self.clang_path, "-x", x_lang, "-S", "-emit-llvm", opt_level, src_path, "-o", ll_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                )
                if proc2.returncode == 0 and os.path.isfile(ll_path):
                    with open(ll_path, "r", encoding="utf-8", errors="replace") as fh:
                        return True, fh.read(), ""
                err = (proc2.stderr or proc.stderr or proc2.stdout or proc.stdout).strip()
                return False, "", err
        except subprocess.TimeoutExpired:
            return False, "", "clang++ timed out while emitting LLVM IR"
        except OSError as exc:
            return False, "", f"clang++ execution failed: {exc}"

    @staticmethod
    def _extract_source_param_details(code: str, func_name: Optional[str]) -> List[Tuple[str, bool, bool, int]]:
        """
        Best-effort extraction of (param_name, is_unsigned, is_ptr, elem_bits)
        from C/C++ source so counterexamples use readable names, signs, and array elements.
        """
        cleaned = re.sub(r"//.*?$|/\*.*?\*/", " ", code, flags=re.MULTILINE | re.DOTALL)
        pattern = re.compile(
            r"\b(?:static|inline|extern|constexpr|const|\w+(?:\s+\w+)*?)\s+([A-Za-z_]\w*)\s*\(([^;{}]*)\)\s*(?:noexcept\s*)?\{"
        )
        matches = list(pattern.finditer(cleaned))
        chosen = None
        if func_name:
            for m in matches:
                if m.group(1) == func_name:
                    chosen = m
                    break
        if chosen is None and matches:
            chosen = matches[0]
        if chosen is None:
            return []

        params_raw = chosen.group(2).strip()
        if not params_raw or params_raw == "void":
            return []

        meta: List[Tuple[str, bool, bool, int]] = []
        for idx, p in enumerate(_split_top_level_commas(params_raw)):
            p_no_default = p.split("=")[0].strip()
            is_unsigned = bool(re.search(r"\b(unsigned|uint\d+_t|size_t|bool|_Bool)\b", p_no_default))
            is_ptr = ("*" in p_no_default) or ("[" in p_no_default)
            elem_bits = 32
            if re.search(r"\b(char|int8_t|uint8_t|bool|_Bool)\b", p_no_default):
                elem_bits = 8
            elif re.search(r"\b(short|int16_t|uint16_t)\b", p_no_default):
                elem_bits = 16
            elif re.search(r"\b(long\s+long|int64_t|uint64_t|size_t)\b", p_no_default):
                elem_bits = 64
            m_name = re.search(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?$", p_no_default)
            name = m_name.group(1) if m_name else f"arg{idx}"
            meta.append((name, is_unsigned, is_ptr, elem_bits))
        return meta

    @classmethod
    def _extract_source_param_meta(cls, code: str, func_name: Optional[str]) -> List[Tuple[str, bool]]:
        """Backward-compatible wrapper returning (param_name, is_unsigned)."""
        return [(n, u) for (n, u, _, _) in cls._extract_source_param_details(code, func_name)]

    @staticmethod
    def _parse_define_header(header_line: str) -> Tuple[str, Optional[int], List[_IRParam], int]:
        """Parse `define ... @fn(...) ... {` returning (name, ret_bits, params, next_unnamed_id)."""
        m = re.match(
            r'^define\s+(.*?)\s+@(?:"([^"]+)"|([^\s(]+))\((.*)\)\s*(?:[^{]*)\{?\s*$',
            header_line.strip(),
        )
        if not m:
            raise _IRParseError(f"Unsupported function header: {header_line}")

        ret_prefix = _strip_paren_attrs(m.group(1)).strip()
        fn_name = m.group(2) or m.group(3)
        params_str = m.group(4).strip()

        m_vec_ret = re.search(r"(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s*$", ret_prefix)
        if m_vec_ret:
            ret_ty = m_vec_ret.group(1).strip()
        else:
            ret_tokens = [tok for tok in ret_prefix.split() if tok not in _ATTR_WORDS]
            if not ret_tokens:
                raise _IRParseError(f"Missing return type in header: {header_line}")
            ret_ty = ret_tokens[-1]
        ret_is_fp = _parse_fp_bits(ret_ty) is not None
        if ret_ty == "void":
            ret_bits = None
        else:
            parsed_ret = _parse_type_bits(ret_ty)
            if parsed_ret is None:
                raise _IRParseError(f"Unsupported return type '{ret_ty}' in @{fn_name}")
            ret_bits = parsed_ret[0]

        params: List[_IRParam] = []
        max_unnamed = -1
        if params_str:
            for idx, raw_p in enumerate(_split_top_level_commas(params_str)):
                cleaned_p = _strip_paren_attrs(raw_p)
                m_vec_p = re.search(r"(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)", cleaned_p)
                tokens = [t for t in cleaned_p.split() if t not in _ATTR_WORDS]
                if not tokens:
                    raise _IRParseError(f"Empty parameter in @{fn_name}")
                ty_tok = m_vec_p.group(1).strip() if m_vec_p else tokens[0]
                parsed_p = _parse_type_bits(ty_tok)
                if parsed_p is None:
                    raise _IRParseError(f"Unsupported parameter type '{ty_tok}' in @{fn_name}")
                bits, is_ptr = parsed_p
                is_fp = _parse_fp_bits(ty_tok) is not None
                if len(tokens) >= 2 and tokens[-1].startswith("%"):
                    pname = tokens[-1]
                    if pname[1:].isdigit():
                        max_unnamed = max(max_unnamed, int(pname[1:]))
                else:
                    next_id = max_unnamed + 1 if max_unnamed >= 0 else idx
                    pname = f"%{next_id}"
                    max_unnamed = next_id
                params.append(_IRParam(name=pname, bits=bits, is_ptr=is_ptr, is_fp=is_fp))

        next_unnamed_id = max_unnamed + 1
        return fn_name, ret_bits, params, next_unnamed_id, ret_is_fp

    @staticmethod
    def _parse_module_globals(ir_text: str) -> Dict[str, List[int]]:
        """Extract constant/global byte initializers (`@name = ... constant ...`)."""
        globals_bytes: Dict[str, List[int]] = {}
        global_re = re.compile(
            r'^@(?:"([^"]+)"|([^\s=]+))\s*=\s*.*?\bconstant\b\s+(.+)$'
        )
        for raw in ir_text.splitlines():
            ln = _TRAILING_MD_RE.sub("", _strip_comments(raw).strip()).strip()
            m = global_re.match(ln)
            if not m:
                continue
            gname = m.group(1) or m.group(2)
            rest = re.sub(r",\s*(?:align|comdat|section|partition)\b.*$", "", m.group(3)).strip()
            if not rest:
                continue
            if rest[0] in ("[", "{"):
                open_ch = rest[0]
                close_ch = "]" if open_ch == "[" else "}"
                depth = 0
                end_pos = -1
                for pos, ch in enumerate(rest):
                    if ch == open_ch:
                        depth += 1
                    elif ch == close_ch:
                        depth -= 1
                        if depth == 0:
                            end_pos = pos
                            break
                if end_pos == -1 or end_pos + 1 >= len(rest):
                    continue
                ty_str = rest[:end_pos + 1].strip()
                init_str = rest[end_pos + 1:].strip()
            else:
                parts = rest.split(None, 1)
                if len(parts) != 2:
                    continue
                ty_str, init_str = parts[0].strip(), parts[1].strip()
            parsed = _parse_const_init_bytes(ty_str, init_str)
            if parsed is not None:
                globals_bytes[gname] = parsed
        return globals_bytes

    @classmethod
    def parse_ir_functions(cls, ir_text: str) -> List[_IRFunction]:
        """Parse all `define` SSA functions (and constant globals) from LLVM IR text."""
        globals_bytes = cls._parse_module_globals(ir_text)
        functions: List[_IRFunction] = []
        lines = ir_text.splitlines()
        i = 0
        n = len(lines)

        while i < n:
            raw_line = _strip_comments(lines[i]).strip()
            if not raw_line.startswith("define "):
                i += 1
                continue

            header_lines = [raw_line]
            while "{" not in header_lines[-1] and i + 1 < n:
                i += 1
                header_lines.append(_strip_comments(lines[i]).strip())
            header = " ".join(header_lines)
            fn_name, ret_bits, params, next_unnamed, ret_is_fp = cls._parse_define_header(header)

            body_lines: List[str] = []
            i += 1
            while i < n:
                cur = _strip_comments(lines[i]).strip()
                if cur == "}":
                    break
                if cur:
                    body_lines.append(cur)
                i += 1

            # Join multi-line switch statements
            merged_lines: List[str] = []
            idx = 0
            while idx < len(body_lines):
                ln = body_lines[idx]
                if ln.startswith("switch ") and "[" in ln and "]" not in ln:
                    chunks = [ln]
                    while "]" not in chunks[-1] and idx + 1 < len(body_lines):
                        idx += 1
                        chunks.append(body_lines[idx])
                    merged_lines.append(" ".join(chunks))
                else:
                    merged_lines.append(ln)
                idx += 1

            blocks: Dict[str, _IRBlock] = {}
            block_order: List[str] = []
            current_block: Optional[_IRBlock] = None

            label_re = re.compile(r'^([A-Za-z0-9_.$"-]+):\s*$')
            assign_re = re.compile(r"^(%[^\s=]+)\s*=\s*(.+)$")

            for ln in merged_lines:
                lm = label_re.match(ln)
                if lm:
                    lbl = _normalize_label(lm.group(1))
                    if lbl.isdigit():
                        next_unnamed = max(next_unnamed, int(lbl) + 1)
                    current_block = _IRBlock(label=lbl)
                    blocks[lbl] = current_block
                    block_order.append(lbl)
                    continue

                if current_block is None:
                    # Implicit entry block consumes the next unnamed SSA slot
                    entry_lbl = str(next_unnamed)
                    next_unnamed += 1
                    current_block = _IRBlock(label=entry_lbl)
                    blocks[entry_lbl] = current_block
                    block_order.append(entry_lbl)

                clean_ln = _TRAILING_MD_RE.sub("", ln).strip()
                am = assign_re.match(clean_ln)
                if am:
                    reg = am.group(1).strip()
                    rhs = am.group(2).strip()
                    if reg[1:].isdigit():
                        next_unnamed = max(next_unnamed, int(reg[1:]) + 1)
                    current_block.instructions.append((reg, rhs))
                else:
                    if clean_ln.startswith(("ret ", "ret", "br ", "switch ", "unreachable")):
                        current_block.terminator = clean_ln
                    else:
                        current_block.instructions.append((None, clean_ln))

            if not block_order:
                raise _IRParseError(f"Function @{fn_name} has empty body")

            functions.append(
                _IRFunction(
                    raw_name=fn_name,
                    demangled_name=_demangle_itanium_name(fn_name),
                    ret_bits=ret_bits,
                    params=params,
                    entry_label=block_order[0],
                    blocks=blocks,
                    block_order=block_order,
                    ret_is_fp=ret_is_fp,
                    globals_bytes=globals_bytes,
                )
            )
            i += 1

        return functions

    @staticmethod
    def _select_function_pair(
        base_funcs: List[_IRFunction],
        cand_funcs: List[_IRFunction],
        func_name: Optional[str],
    ) -> Tuple[_IRFunction, _IRFunction]:
        if not base_funcs or not cand_funcs:
            raise _IRParseError("No defined LLVM IR function found in base or candidate")

        if func_name:
            def find_fn(funcs: List[_IRFunction], side: str) -> _IRFunction:
                for f in funcs:
                    if f.raw_name == func_name or f.demangled_name == func_name:
                        return f
                sub = [f for f in funcs if func_name in f.raw_name or func_name in f.demangled_name]
                if len(sub) == 1:
                    return sub[0]
                raise _IRParseError(f"Function '{func_name}' not found in {side} IR")

            return find_fn(base_funcs, "base"), find_fn(cand_funcs, "candidate")

        if len(base_funcs) == 1 and len(cand_funcs) == 1:
            return base_funcs[0], cand_funcs[0]

        cand_by_demangled = {f.demangled_name: f for f in cand_funcs}
        for bf in base_funcs:
            if bf.demangled_name in cand_by_demangled:
                return bf, cand_by_demangled[bf.demangled_name]

        return base_funcs[0], cand_funcs[0]

    @staticmethod
    def _rename_ssa_tokens(text: str, reg_map: Dict[str, str]) -> str:
        if not reg_map:
            return text
        return _SSA_TOKEN_RE.sub(lambda m: reg_map.get(m.group(0), m.group(0)), text)

    @classmethod
    def _rewrite_terminator(
        cls,
        term: str,
        reg_map: Dict[str, str],
        lbl_map: Dict[str, str],
    ) -> str:
        """Rename value operands via `reg_map` and branch target labels via `lbl_map`."""
        t = term.strip()
        if t == "unreachable" or t == "ret void":
            return t
        if t.startswith("ret "):
            m_ret = re.match(r"^(ret\s+\S+\s+)(.+)$", t)
            if m_ret:
                return m_ret.group(1) + cls._rename_ssa_tokens(m_ret.group(2), reg_map)
            return cls._rename_ssa_tokens(t, reg_map)
        m_uncond = re.match(r"^br\s+label\s+(%\S+)$", t)
        if m_uncond:
            tgt = _normalize_label(m_uncond.group(1))
            new_tgt = lbl_map.get(tgt, tgt)
            return f"br label %{new_tgt}"
        m_cond = re.match(r"^br\s+i1\s+([^,]+),\s*label\s+(%[^,\s]+),\s*label\s+(%\S+)$", t)
        if m_cond:
            cond_op = cls._rename_ssa_tokens(m_cond.group(1).strip(), reg_map)
            t_lbl = _normalize_label(m_cond.group(2))
            f_lbl = _normalize_label(m_cond.group(3))
            return f"br i1 {cond_op}, label %{lbl_map.get(t_lbl, t_lbl)}, label %{lbl_map.get(f_lbl, f_lbl)}"
        m_sw = re.match(r"^switch\s+(i\d+)\s+([^,]+),\s*label\s+(%[^\s\[]+)\s*\[(.*)\]$", t)
        if m_sw:
            sw_ty = m_sw.group(1).strip()
            sw_op = cls._rename_ssa_tokens(m_sw.group(2).strip(), reg_map)
            def_lbl = _normalize_label(m_sw.group(3))
            new_def = lbl_map.get(def_lbl, def_lbl)
            cases_str = m_sw.group(4).strip()
            case_matches = re.findall(r"(i\d+)\s+([^,\s]+),\s*label\s+(%[^\s\]]+)", cases_str)
            new_cases = []
            for c_ty, c_val, c_lbl in case_matches:
                cl = _normalize_label(c_lbl)
                new_cases.append(f"{c_ty} {cls._rename_ssa_tokens(c_val, reg_map)}, label %{lbl_map.get(cl, cl)}")
            return f"switch {sw_ty} {sw_op}, label %{new_def} [ {' '.join(new_cases)} ]"
        return cls._rename_ssa_tokens(t, reg_map)

    @staticmethod
    def _infer_instr_type(rhs: str) -> str:
        """Infer the LLVM result type string (`i1`, `i32`, `i64`, `ptr`, `<N x T>`, ...) of an SSA instruction."""
        rhs_s = _strip_paren_attrs(rhs).strip()
        m_bin = re.match(
            r"^(?:add|sub|mul|shl|lshr|ashr|and|or|xor|sdiv|udiv|srem|urem|fadd|fsub|fmul|fdiv)\b.*?\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|float|double)\s+",
            rhs_s,
        )
        if m_bin:
            return m_bin.group(1).strip()
        if rhs_s.startswith("icmp ") or rhs_s.startswith("icmp\t"):
            return "i1"
        m_sel = re.match(
            r"^select\b(?:\s+[a-z]+)*\s+i1\s+[^,]+,\s*(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+",
            rhs_s,
        )
        if m_sel:
            return m_sel.group(1).strip()
        m_cast = re.match(
            r"^(?:zext|sext|trunc|bitcast|ptrtoint|inttoptr)\b.*?\s+to\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)$",
            rhs_s,
        )
        if m_cast:
            return m_cast.group(1).strip()
        m_frz = re.match(r"^freeze\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+", rhs_s)
        if m_frz:
            return m_frz.group(1).strip()
        m_phi = re.match(r"^phi\b(?:\s+[a-z]+)*\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+", rhs_s)
        if m_phi:
            return m_phi.group(1).strip()
        m_ins = re.match(r"^insertelement\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+", rhs_s)
        if m_ins:
            return m_ins.group(1).strip()
        m_ext = re.match(r"^extractelement\s+<\s*\d+\s+x\s+(i\d+|float|double)\s*>\s+", rhs_s)
        if m_ext:
            return m_ext.group(1).strip()
        m_shuf = re.match(
            r"^shufflevector\s+<\s*\d+\s+x\s+(i\d+|float|double)\s*>\s+[^,]+,\s*<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>\s+[^,]+,\s*<\s*(\d+)\s+x\s+i\d+\s*>\s+",
            rhs_s,
        )
        if m_shuf:
            return f"<{m_shuf.group(2)} x {m_shuf.group(1)}>"
        if rhs_s.startswith(("getelementptr ", "getelementptr\t", "alloca ", "alloca\t")):
            return "ptr"
        m_load = re.match(r"^load\b(?:\s+(?:volatile|atomic))*\s+([^,]+),\s*ptr\s+", rhs_s)
        if m_load:
            return m_load.group(1).strip()
        m_call = re.match(
            r"^(?:(?:tail|musttail|notail)\s+)*call\b.*?\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+@",
            rhs_s,
        )
        if m_call:
            return m_call.group(1).strip()
        raise _IRParseError(f"Cannot infer result type for loop SSA instruction: {rhs_s}")

    @classmethod
    def _compute_cfg_dom(cls, fn: _IRFunction) -> Tuple[Set[str], Dict[str, List[str]], Dict[str, List[str]], Dict[str, Set[str]]]:
        """Compute reachable blocks, succ_labels, preds, and dominators."""
        reachable: Set[str] = set()
        succ_labels: Dict[str, List[str]] = {}
        preds: Dict[str, List[str]] = {lbl: [] for lbl in fn.blocks}
        q: deque[str] = deque([fn.entry_label])
        reachable.add(fn.entry_label)
        while q:
            lbl = q.popleft()
            _, edges = cls._parse_terminator_edges(fn.blocks[lbl])
            targets: List[str] = []
            for tgt, _ in edges:
                if tgt not in fn.blocks:
                    raise _IRParseError(f"Branch target '%{tgt}' not found in @{fn.raw_name}")
                if tgt not in targets:
                    targets.append(tgt)
                if lbl not in preds[tgt]:
                    preds[tgt].append(lbl)
                if tgt not in reachable:
                    reachable.add(tgt)
                    q.append(tgt)
            succ_labels[lbl] = targets

        # Reverse post-order for fast dominator convergence
        visited: Set[str] = set()
        postorder: List[str] = []

        def dfs(u: str) -> None:
            visited.add(u)
            for v in succ_labels.get(u, []):
                if v not in visited:
                    dfs(v)
            postorder.append(u)

        dfs(fn.entry_label)
        rpo = list(reversed(postorder))

        dom: Dict[str, Set[str]] = {
            lbl: ({fn.entry_label} if lbl == fn.entry_label else set(reachable))
            for lbl in reachable
        }
        changed = True
        while changed:
            changed = False
            for b in rpo:
                if b == fn.entry_label:
                    continue
                r_preds = [p for p in preds[b] if p in reachable]
                if not r_preds:
                    new_dom = {b}
                else:
                    new_dom = set.intersection(*(dom[p] for p in r_preds)) | {b}
                if new_dom != dom[b]:
                    dom[b] = new_dom
                    changed = True

        return reachable, succ_labels, preds, dom

    @classmethod
    def _unroll_loops(cls, fn: _IRFunction, max_unroll: int) -> Tuple[_IRFunction, Set[str]]:
        """
        Bounded CFG loop unroller for natural loops.

        Unrolls innermost natural loops up to `max_unroll` iterations, redirecting
        back-edges past the bound to synthetic `__loop_exceeded_*` blocks whose
        reachability is checked soundly by Z3 before claiming `PROVED`.
        """
        cur_fn = _IRFunction(
            raw_name=fn.raw_name,
            demangled_name=fn.demangled_name,
            ret_bits=fn.ret_bits,
            params=list(fn.params),
            entry_label=fn.entry_label,
            blocks={
                lbl: _IRBlock(label=blk.label, instructions=list(blk.instructions), terminator=blk.terminator)
                for lbl, blk in fn.blocks.items()
            },
            block_order=list(fn.block_order),
            ret_is_ptr=fn.ret_is_ptr,
            globals_bytes=fn.globals_bytes,
        )
        exceeded_blocks: Set[str] = set()
        unroll_round = 0

        while True:
            reachable, succ_labels, preds, dom = cls._compute_cfg_dom(cur_fn)
            back_edges: List[Tuple[str, str]] = []
            for u in reachable:
                for h in succ_labels.get(u, []):
                    if h in dom[u]:
                        back_edges.append((u, h))

            if not back_edges:
                return cur_fn, exceeded_blocks

            if max_unroll < 1:
                raise _IRParseError(f"Cyclic CFG / loop detected in @{cur_fn.raw_name} with max_unroll={max_unroll}")

            # Build natural loops keyed by header
            loops_by_header: Dict[str, Set[str]] = {}
            for u, h in back_edges:
                lnodes = loops_by_header.setdefault(h, {h})
                if u != h and u not in lnodes:
                    stack = [u]
                    lnodes.add(u)
                    while stack:
                        cur = stack.pop()
                        for p in preds.get(cur, []):
                            if p in reachable and p not in lnodes:
                                lnodes.add(p)
                                stack.append(p)

            # Pick innermost loop (smallest node set)
            header, loop_nodes = min(loops_by_header.items(), key=lambda kv: len(kv[1]))

            # Ensure natural loop has single entry (header)
            for node in loop_nodes:
                if node == header:
                    continue
                for p in preds.get(node, []):
                    if p in reachable and p not in loop_nodes:
                        raise _IRParseError(f"Irreducible loop CFG around block '%{header}' in @{cur_fn.raw_name}")

            if len(cur_fn.blocks) + len(loop_nodes) * max_unroll > 4096:
                raise _IRParseError(f"Unrolled CFG exceeded 4096 blocks in @{cur_fn.raw_name}")

            unroll_round += 1
            tag = f"u{unroll_round}"
            bound_lbl = f"__loop_exceeded_{header}_{tag}"
            while bound_lbl in cur_fn.blocks:
                bound_lbl += "_"
            exceeded_blocks.add(bound_lbl)

            entry_preds = [p for p in preds.get(header, []) if p in reachable and p not in loop_nodes]
            exit_edges: List[Tuple[str, str]] = [
                (u, v) for u in loop_nodes for v in succ_labels.get(u, []) if v not in loop_nodes
            ]
            exit_blocks: Set[str] = {v for _, v in exit_edges}

            # Collect SSA registers defined inside loop_nodes and their defining block + LLVM type
            defined_regs: Dict[str, Tuple[str, str]] = {}
            for b in loop_nodes:
                for reg, rhs in cur_fn.blocks[b].instructions:
                    if reg is not None:
                        defined_regs[reg] = (b, cls._infer_instr_type(rhs))

            # Precompute iteration register & block label maps
            reg_maps: List[Dict[str, str]] = [
                {r: f"{r}__{tag}_{it}" for r in defined_regs} for it in range(max_unroll)
            ]
            lbl_maps: List[Dict[str, str]] = [
                {b: f"{b}__{tag}_{it}" for b in loop_nodes} for it in range(max_unroll)
            ]

            new_loop_blocks: List[_IRBlock] = []
            for it in range(max_unroll):
                rmap = reg_maps[it]
                lmap = lbl_maps[it]
                prev_rmap = reg_maps[it - 1] if it > 0 else {}
                prev_lmap = lbl_maps[it - 1] if it > 0 else {}

                # Next iteration header mapping for back-edges
                term_lbl_map = dict(lmap)
                if it + 1 < max_unroll:
                    term_lbl_map[header] = f"{header}__{tag}_{it + 1}"
                else:
                    term_lbl_map[header] = bound_lbl

                for b in cur_fn.block_order:
                    if b not in loop_nodes:
                        continue
                    orig_blk = cur_fn.blocks[b]
                    new_lbl = lmap[b]
                    new_instrs: List[Tuple[Optional[str], str]] = []

                    for reg, rhs in orig_blk.instructions:
                        new_reg = rmap[reg] if reg is not None else None
                        if rhs.startswith("phi ") or rhs.startswith("phi\t"):
                            m_phi = re.match(r"^(phi\b(?:\s+[a-z]+)*\s+(?:i\d+|ptr)\s+)(.+)$", _strip_paren_attrs(rhs))
                            if not m_phi:
                                raise _IRParseError(f"Malformed phi in loop '{b}': {rhs}")
                            phi_head = m_phi.group(1)
                            pairs = re.findall(r"\[\s*([^,\]]+?)\s*,\s*(%[^\s\]]+)\s*\]", m_phi.group(2))
                            new_pairs: List[str] = []
                            for raw_val, raw_pred in pairs:
                                p_lbl = _normalize_label(raw_pred)
                                if b == header:
                                    if it == 0 and p_lbl not in loop_nodes:
                                        new_pairs.append(f"[ {raw_val.strip()}, %{p_lbl} ]")
                                    elif it > 0 and p_lbl in loop_nodes:
                                        new_val = cls._rename_ssa_tokens(raw_val.strip(), prev_rmap)
                                        new_p = prev_lmap[p_lbl]
                                        new_pairs.append(f"[ {new_val}, %{new_p} ]")
                                else:
                                    new_val = cls._rename_ssa_tokens(raw_val.strip(), rmap)
                                    new_p = lmap.get(p_lbl, p_lbl)
                                    new_pairs.append(f"[ {new_val}, %{new_p} ]")
                            if not new_pairs:
                                raise _IRParseError(f"Phi {reg} in loop '{b}' has no valid incoming edges at iter {it}")
                            new_rhs = phi_head + ", ".join(new_pairs)
                            new_instrs.append((new_reg, new_rhs))
                        else:
                            new_rhs = cls._rename_ssa_tokens(rhs, rmap)
                            new_instrs.append((new_reg, new_rhs))

                    new_term = cls._rewrite_terminator(orig_blk.terminator, rmap, term_lbl_map)
                    new_loop_blocks.append(_IRBlock(label=new_lbl, instructions=new_instrs, terminator=new_term))

            bound_blk = _IRBlock(label=bound_lbl, instructions=[], terminator="unreachable")

            # Redirect entry predecessors to header__tag_0
            entry_lmap = {header: f"{header}__{tag}_0"}
            for p_lbl in entry_preds:
                p_blk = cur_fn.blocks[p_lbl]
                p_blk.terminator = cls._rewrite_terminator(p_blk.terminator, {}, entry_lmap)

            # Expand exit-block phis that reference predecessors inside loop_nodes
            for v in exit_blocks:
                v_blk = cur_fn.blocks[v]
                updated_instrs: List[Tuple[Optional[str], str]] = []
                for reg, rhs in v_blk.instructions:
                    if rhs.startswith("phi ") or rhs.startswith("phi\t"):
                        m_phi = re.match(r"^(phi\b(?:\s+[a-z]+)*\s+(?:i\d+|ptr)\s+)(.+)$", _strip_paren_attrs(rhs))
                        if not m_phi:
                            raise _IRParseError(f"Malformed phi in exit '{v}': {rhs}")
                        phi_head = m_phi.group(1)
                        pairs = re.findall(r"\[\s*([^,\]]+?)\s*,\s*(%[^\s\]]+)\s*\]", m_phi.group(2))
                        expanded_pairs: List[str] = []
                        for raw_val, raw_pred in pairs:
                            p_lbl = _normalize_label(raw_pred)
                            if p_lbl in loop_nodes:
                                for it in range(max_unroll):
                                    nv = cls._rename_ssa_tokens(raw_val.strip(), reg_maps[it])
                                    expanded_pairs.append(f"[ {nv}, %{lbl_maps[it][p_lbl]} ]")
                            else:
                                expanded_pairs.append(f"[ {raw_val.strip()}, %{p_lbl} ]")
                        updated_instrs.append((reg, phi_head + ", ".join(expanded_pairs)))
                    else:
                        updated_instrs.append((reg, rhs))
                v_blk.instructions = updated_instrs

            # LCSSA reconstruction for loop-defined registers still used outside loop_nodes
            ext_blocks = [b for b in cur_fn.block_order if b in reachable and b not in loop_nodes]
            used_outside: Set[str] = set()
            for eb in ext_blocks:
                blk = cur_fn.blocks[eb]
                for _, rhs in blk.instructions:
                    for tok in _SSA_TOKEN_RE.findall(rhs):
                        if tok in defined_regs:
                            used_outside.add(tok)
                for tok in _SSA_TOKEN_RE.findall(blk.terminator):
                    if tok in defined_regs:
                        used_outside.add(tok)

            for r in used_outside:
                def_blk, r_ty = defined_regs[r]
                if len(exit_blocks) == 1:
                    v = next(iter(exit_blocks))
                    lcssa_reg = f"{r}__lcssa_{tag}"
                    lcssa_pairs: List[str] = []
                    for it in range(max_unroll):
                        for u, vv in exit_edges:
                            if vv == v and def_blk in dom.get(u, set()):
                                lcssa_pairs.append(f"[ {reg_maps[it][r]}, %{lbl_maps[it][u]} ]")
                    if lcssa_pairs:
                        cur_fn.blocks[v].instructions.insert(0, (lcssa_reg, f"phi {r_ty} " + ", ".join(lcssa_pairs)))
                        repl = {r: lcssa_reg}
                        for eb in ext_blocks:
                            eblk = cur_fn.blocks[eb]
                            eblk.instructions = [(rg, cls._rename_ssa_tokens(rh, repl)) for rg, rh in eblk.instructions]
                            eblk.terminator = cls._rename_ssa_tokens(eblk.terminator, repl)
                else:
                    avail: Dict[str, str] = {}
                    for v in exit_blocks:
                        lcssa_pairs = []
                        for it in range(max_unroll):
                            for u, vv in exit_edges:
                                if vv == v and def_blk in dom.get(u, set()):
                                    lcssa_pairs.append(f"[ {reg_maps[it][r]}, %{lbl_maps[it][u]} ]")
                        if lcssa_pairs:
                            lcssa_v = f"{r}__lcssa_{tag}_{v}"
                            cur_fn.blocks[v].instructions.insert(0, (lcssa_v, f"phi {r_ty} " + ", ".join(lcssa_pairs)))
                            avail[v] = lcssa_v

                    # Propagate availability across external CFG blocks in RPO
                    ext_vis: Set[str] = set()
                    ext_post: List[str] = []

                    def ext_dfs(u: str) -> None:
                        ext_vis.add(u)
                        for nxt in succ_labels.get(u, []):
                            if nxt not in loop_nodes and nxt not in ext_vis:
                                ext_dfs(nxt)
                        ext_post.append(u)

                    for v in exit_blocks:
                        if v not in ext_vis:
                            ext_dfs(v)
                    for eb in reversed(ext_post):
                        if eb in avail:
                            continue
                        p_vals = [
                            (p, avail[p])
                            for p in preds.get(eb, [])
                            if p not in loop_nodes and p in avail
                        ]
                        if not p_vals:
                            continue
                        uniq = {nm for _, nm in p_vals}
                        if len(uniq) == 1:
                            avail[eb] = p_vals[0][1]
                        else:
                            mreg = f"{r}__merge_{tag}_{eb}"
                            mpairs = ", ".join(f"[ {nm}, %{p} ]" for p, nm in p_vals)
                            cur_fn.blocks[eb].instructions.insert(0, (mreg, f"phi {r_ty} {mpairs}"))
                            avail[eb] = mreg

                    for eb in ext_blocks:
                        if eb not in avail:
                            continue
                        repl = {r: avail[eb]}
                        eblk = cur_fn.blocks[eb]
                        eblk.instructions = [(rg, cls._rename_ssa_tokens(rh, repl)) for rg, rh in eblk.instructions]
                        eblk.terminator = cls._rename_ssa_tokens(eblk.terminator, repl)

            # Splice unrolled blocks into cur_fn
            insert_idx = min(cur_fn.block_order.index(b) for b in loop_nodes)
            for b in loop_nodes:
                cur_fn.blocks.pop(b, None)
            new_order = [b for b in cur_fn.block_order if b not in loop_nodes]
            unrolled_labels: List[str] = []
            for nb in new_loop_blocks:
                cur_fn.blocks[nb.label] = nb
                unrolled_labels.append(nb.label)
            cur_fn.blocks[bound_blk.label] = bound_blk
            unrolled_labels.append(bound_blk.label)

            cur_fn.block_order = new_order[:insert_idx] + unrolled_labels + new_order[insert_idx:]
            if cur_fn.entry_label in loop_nodes:
                cur_fn.entry_label = f"{header}__{tag}_0"

    @staticmethod
    def _parse_terminator_edges(block: _IRBlock) -> Tuple[str, List[Tuple[str, Any]]]:
        """Return (kind, [(target_label, condition_spec), ...])."""
        term = block.terminator.strip()
        if not term:
            raise _IRParseError(f"Block '{block.label}' missing terminator")
        if term == "unreachable":
            return "unreachable", []
        if term.startswith("ret"):
            return "ret", []
        m_uncond = re.match(r"^br\s+label\s+(%\S+)$", term)
        if m_uncond:
            return "br_uncond", [(_normalize_label(m_uncond.group(1)), ("always", None))]
        m_cond = re.match(r"^br\s+i1\s+([^,]+),\s*label\s+(%[^,\s]+),\s*label\s+(%\S+)$", term)
        if m_cond:
            cond_op = m_cond.group(1).strip()
            t_lbl = _normalize_label(m_cond.group(2))
            f_lbl = _normalize_label(m_cond.group(3))
            return "br_cond", [(t_lbl, ("true", cond_op)), (f_lbl, ("false", cond_op))]
        m_sw = re.match(r"^switch\s+(i\d+)\s+([^,]+),\s*label\s+(%[^\s\[]+)\s*\[(.*)\]$", term)
        if m_sw:
            sw_ty = m_sw.group(1).strip()
            sw_op = m_sw.group(2).strip()
            def_lbl = _normalize_label(m_sw.group(3))
            cases_str = m_sw.group(4).strip()
            case_matches = re.findall(r"(i\d+)\s+([^,\s]+),\s*label\s+(%[^\s\]]+)", cases_str)
            edges: List[Tuple[str, Any]] = []
            case_vals: List[str] = []
            for c_ty, c_val, c_lbl in case_matches:
                edges.append((_normalize_label(c_lbl), ("eq", sw_ty, sw_op, c_val)))
                case_vals.append(c_val)
            edges.append((def_lbl, ("default", sw_ty, sw_op, case_vals)))
            return "switch", edges

        raise _IRParseError(f"Unsupported terminator in block '{block.label}': {term}")

    @classmethod
    def _ir_to_z3(
        cls,
        fn: _IRFunction,
        sym_params: List[Any],
        prefix: str,
        max_unroll: int = 16,
    ) -> Tuple[Any, List[Any]]:
        """
        Backward-compatible wrapper returning `(z3_ret_expr, assumptions)`.
        Supports bounded loops and symbolic Z3 Array memory.
        """
        init_mem = z3.Array(f"{prefix}__mem0", z3.BitVecSort(64), z3.BitVecSort(8))
        ret_expr, assumptions, _, _ = cls._ir_to_z3_with_mem(
            fn, sym_params, init_mem, prefix=prefix, max_unroll=max_unroll
        )
        return ret_expr, assumptions

    @classmethod
    def _ir_to_z3_with_mem(
        cls,
        fn: _IRFunction,
        sym_params: List[Any],
        init_mem: Any,
        prefix: str,
        max_unroll: int = 16,
        stack_base: int = 0x7FFF000000000000,
    ) -> Tuple[Any, List[Any], List[Any], List[Tuple[Any, int]]]:
        """Backward-compatible wrapper around `_ir_to_z3_with_mem_ex`."""
        ret_expr, _, assumptions, exceeded_pcs, mem_accesses = cls._ir_to_z3_with_mem_ex(
            fn=fn,
            sym_params=sym_params,
            init_mem=init_mem,
            prefix=prefix,
            max_unroll=max_unroll,
            stack_base=stack_base,
        )
        return ret_expr, assumptions, exceeded_pcs, mem_accesses

    @classmethod
    def _ir_to_z3_with_mem_ex(
        cls,
        fn: _IRFunction,
        sym_params: List[Any],
        init_mem: Any,
        prefix: str,
        max_unroll: int = 16,
        stack_base: int = 0x7FFF000000000000,
        sibling_fns: Optional[Dict[str, _IRFunction]] = None,
        inline_depth: int = 0,
        allow_void: bool = False,
    ) -> Tuple[Optional[Any], Any, List[Any], List[Any], List[Tuple[Any, int]]]:
        """
        Symbolically execute an LLVM SSA function (unrolling bounded natural loops,
        modeling `z3.Array` memory, IEEE-754 floats, and intra-module helper inlining)
        into `(z3_ret_expr, final_mem, assumptions, exceeded_pcs, mem_accesses)`.
        """
        if fn.ret_bits is None and not allow_void:
            raise _IRParseError(f"Void return functions are not supported (@{fn.raw_name})")
        if len(fn.params) != len(sym_params):
            raise _IRParseError(
                f"Parameter count mismatch for @{fn.raw_name}: {len(fn.params)} vs {len(sym_params)}"
            )

        fn_unrolled, exceeded_blocks = cls._unroll_loops(fn, max_unroll=max_unroll)

        env: Dict[str, Any] = {}
        assumptions: List[Any] = []
        for ir_p, sym_v in zip(fn_unrolled.params, sym_params):
            if sym_v.size() != ir_p.bits:
                raise _IRParseError(
                    f"Parameter bitwidth mismatch on {ir_p.name}: {ir_p.bits} vs {sym_v.size()}"
                )
            env[ir_p.name] = sym_v
            if ir_p.is_ptr:
                # Keep symbolic caller pointers disjoint from globals (0x6000...) and stack (0x7FFF...)
                assumptions.append(z3.ULT(sym_v, z3.BitVecVal(0x5000000000000000, 64)))

        # Map constant globals to disjoint read-only addresses and populate starting memory
        start_mem = init_mem
        global_addrs: Dict[str, int] = {}
        global_cursor = 0x6000000000000000
        for gname, gbytes in fn_unrolled.globals_bytes.items():
            global_addrs[gname] = global_cursor
            for off, bval in enumerate(gbytes):
                start_mem = z3.Store(start_mem, z3.BitVecVal(global_cursor + off, 64), z3.BitVecVal(bval, 8))
            global_cursor += max(16, ((len(gbytes) + 15) // 16) * 16)

        undef_counter = 0
        inline_call_counter = 0
        stack_cursor = stack_base
        mem_accesses: List[Tuple[Any, int]] = []

        def _parse_llvm_float_bv(tok: str, bits: int) -> Optional[Any]:
            import struct as _struct

            try:
                if tok.startswith(("0x", "0X")):
                    raw_u64 = int(tok, 16)
                    if bits == 64:
                        return z3.BitVecVal(raw_u64, 64)
                    if bits == 32:
                        d_val = _struct.unpack("!d", _struct.pack("!Q", raw_u64 & 0xFFFFFFFFFFFFFFFF))[0]
                        f_u32 = _struct.unpack("!I", _struct.pack("!f", d_val))[0]
                        return z3.BitVecVal(f_u32, 32)
                fval = float(tok)
                if bits == 32:
                    f_u32 = _struct.unpack("!I", _struct.pack("!f", fval))[0]
                    return z3.BitVecVal(f_u32, 32)
                if bits == 64:
                    d_u64 = _struct.unpack("!Q", _struct.pack("!d", fval))[0]
                    return z3.BitVecVal(d_u64, 64)
            except Exception:
                return None
            return None

        def resolve_operand(op: str, bits: int, expect_fp: bool = False) -> Any:
            nonlocal undef_counter
            op = op.strip()
            if op.startswith("<") and op.endswith(">"):
                inner = op[1:-1].strip()
                items = _split_top_level_commas(inner)
                if not items:
                    raise _IRParseError(f"Empty vector literal '{op}'")
                lane_bvs: List[Any] = []
                for it in items:
                    it_toks = [t for t in _strip_paren_attrs(it).split() if t not in _ATTR_WORDS]
                    if len(it_toks) < 2:
                        raise _IRParseError(f"Malformed vector element '{it}' in '{op}'")
                    el_ty = it_toks[0]
                    el_val = " ".join(it_toks[1:])
                    el_pt = _parse_type_bits(el_ty)
                    if el_pt is None:
                        raise _IRParseError(f"Unsupported vector element type '{el_ty}' in '{op}'")
                    lane_bvs.append(resolve_operand(el_val, el_pt[0], expect_fp=_parse_fp_bits(el_ty) is not None))
                packed = lane_bvs[0] if len(lane_bvs) == 1 else z3.Concat(*reversed(lane_bvs))
                if packed.size() != bits:
                    raise _IRParseError(f"Vector literal '{op}' width {packed.size()} != expected {bits}")
                return packed
            parts = _strip_paren_attrs(op).split()
            if len(parts) > 1:
                parts = [p for p in parts if p not in _ATTR_WORDS]
                op = parts[-1] if parts else op
            if op in env:
                val = env[op]
                if val.size() != bits:
                    raise _IRParseError(f"Bitwidth mismatch for {op}: expected i{bits}, got i{val.size()}")
                return val
            if op.startswith("@"):
                gkey = op[1:]
                if len(gkey) >= 2 and gkey[0] == '"' and gkey[-1] == '"':
                    gkey = gkey[1:-1]
                if gkey in global_addrs and bits == 64:
                    return z3.BitVecVal(global_addrs[gkey], 64)
            if op == "null":
                return z3.BitVecVal(0, bits)
            if op == "zeroinitializer":
                return z3.BitVecVal(0, bits)
            if op == "true":
                if bits != 1:
                    raise _IRParseError(f"'true' used with width i{bits}")
                return z3.BitVecVal(1, 1)
            if op == "false":
                if bits != 1:
                    raise _IRParseError(f"'false' used with width i{bits}")
                return z3.BitVecVal(0, 1)
            if op in ("undef", "poison"):
                undef_counter += 1
                return z3.BitVec(f"{prefix}__undef_{undef_counter}", bits)
            if expect_fp or (bits in (32, 64) and (op.startswith(("0xH", "0x", "-")) or "." in op or "e+" in op.lower() or "e-" in op.lower())):
                if expect_fp or not op.lstrip("-").isdigit():
                    fp_bv = _parse_llvm_float_bv(op, bits)
                    if fp_bv is not None:
                        return fp_bv
            try:
                num = int(op, 0)
                return z3.BitVecVal(num, bits)
            except ValueError as exc:
                fp_bv = _parse_llvm_float_bv(op, bits)
                if fp_bv is not None:
                    return fp_bv
                raise _IRParseError(f"Unresolved operand '{op}' (expected width {bits})") from exc

        mem_var_counter = 0
        mem_origin: Dict[int, Tuple[str, Any]] = {}

        def bind_mem_proxy(mem_expr: Any, tag: str) -> Any:
            return mem_expr

        def _read_scalar_from_origin(
            mem_arr: Any, r_start: int, r_end: int, bits: int, depth: int = 0
        ) -> Optional[Any]:
            """
            Soundly resolve exact-width reads from concrete stack/global writes
            without expanding nested Array `If`/`Store` trees.
            """
            if depth > 64:
                return None
            info = mem_origin.get(id(mem_arr))
            if not info:
                return None
            kind, payload = info
            if kind == "write":
                parent_m, wr, w_pc, w_val, w_bits = payload
                if wr is not None and (wr[1] <= r_start or r_end <= wr[0]):
                    return _read_scalar_from_origin(parent_m, r_start, r_end, bits, depth + 1)
                if wr == (r_start, r_end) and w_val is not None and w_bits == bits:
                    if z3.is_true(w_pc):
                        return w_val
                    prev_v = _read_scalar_from_origin(parent_m, r_start, r_end, bits, depth + 1)
                    if prev_v is not None:
                        return z3.If(w_pc, w_val, prev_v)
                return None
            if kind == "phi":
                branch_vals: List[Any] = []
                for _, bm in payload:
                    bv = _read_scalar_from_origin(bm, r_start, r_end, bits, depth + 1)
                    if bv is None:
                        return None
                    branch_vals.append(bv)
                if branch_vals and all(v is branch_vals[0] for v in branch_vals):
                    return branch_vals[0]
                res = branch_vals[-1]
                for (e_cond_s, _), bv in reversed(list(zip(payload, branch_vals))[:-1]):
                    if not (bv is res):
                        res = z3.If(e_cond_s, bv, res)
                return res
            return None

        def _peel_mem_for_range(mem_arr: Any, r_start: int, r_end: int, depth: int = 0) -> Any:
            if depth > 96:
                return mem_arr
            info = mem_origin.get(id(mem_arr))
            if not info:
                return mem_arr
            kind, payload = info
            if kind == "write":
                parent_m, wr, _, _, _ = payload
                if wr is not None and (wr[1] <= r_start or r_end <= wr[0]):
                    return _peel_mem_for_range(parent_m, r_start, r_end, depth + 1)
                return mem_arr
            if kind == "phi":
                peeled = [_peel_mem_for_range(bm, r_start, r_end, depth + 1) for _, bm in payload]
                if peeled and all(b is peeled[0] for b in peeled):
                    return peeled[0]
                return mem_arr
            return mem_arr

        caller_ptr_ids: Set[int] = {sym_v.get_id() for ir_p, sym_v in zip(fn_unrolled.params, sym_params) if ir_p.is_ptr}

        def _is_caller_ptr_addr(addr_bv: Any) -> bool:
            if addr_bv.get_id() in caller_ptr_ids:
                return True
            if addr_bv.decl().kind() == z3.Z3_OP_BADD and addr_bv.num_args() == 2:
                a0, a1 = addr_bv.arg(0), addr_bv.arg(1)
                if a0.get_id() in caller_ptr_ids and z3.is_bv_value(a1) and a1.as_long() < 0x10000000:
                    return True
                if a1.get_id() in caller_ptr_ids and z3.is_bv_value(a0) and a0.as_long() < 0x10000000:
                    return True
            return False

        def _peel_mem_non_stack(mem_arr: Any, depth: int = 0) -> Any:
            if depth > 96:
                return mem_arr
            info = mem_origin.get(id(mem_arr))
            if not info:
                return mem_arr
            kind, payload = info
            if kind == "write":
                parent_m, wr, _, _, _ = payload
                if wr is not None and wr[0] >= 0x7FFF000000000000:
                    return _peel_mem_non_stack(parent_m, depth + 1)
                return mem_arr
            if kind == "phi":
                peeled = [_peel_mem_non_stack(bm, depth + 1) for _, bm in payload]
                if peeled and all(b is peeled[0] for b in peeled):
                    return peeled[0]
                return mem_arr
            return mem_arr

        def _is_pure_concrete_store_chain(mem_arr: Any, limit: int = 64) -> bool:
            cur = mem_arr
            steps = 0
            while steps < limit:
                kind = cur.decl().kind()
                if kind == z3.Z3_OP_UNINTERPRETED:
                    return True
                if kind == z3.Z3_OP_STORE:
                    if not z3.is_bv_value(cur.arg(1)):
                        return False
                    cur = cur.arg(0)
                    steps += 1
                    continue
                return False
            return False

        def mem_read(mem_arr: Any, addr_bv: Any, bits: int) -> Any:
            nbytes = max(1, bits // 8)
            eff_mem = mem_arr
            is_conc = z3.is_bv_value(addr_bv)
            if is_conc:
                r_start = addr_bv.as_long()
                r_end = r_start + nbytes
                direct = _read_scalar_from_origin(mem_arr, r_start, r_end, bits)
                if direct is not None:
                    return direct
                eff_mem = _peel_mem_for_range(mem_arr, r_start, r_end)
            elif _is_caller_ptr_addr(addr_bv):
                eff_mem = _peel_mem_non_stack(mem_arr)
            if bits == 1:
                return z3.Extract(0, 0, z3.Select(eff_mem, addr_bv))
            if nbytes == 1:
                val = z3.Select(eff_mem, addr_bv)
            else:
                slices = [z3.Select(eff_mem, addr_bv + z3.BitVecVal(k, 64)) for k in range(nbytes - 1, -1, -1)]
                val = z3.Concat(*slices)
            if is_conc and _is_pure_concrete_store_chain(eff_mem):
                return z3.simplify(val)
            return val

        def mem_write(mem_arr: Any, addr_bv: Any, val_bv: Any, bits: int) -> Any:
            if bits == 1:
                return z3.Store(mem_arr, addr_bv, z3.ZeroExt(7, val_bv))
            nbytes = max(1, bits // 8)
            if nbytes == 1:
                return z3.Store(mem_arr, addr_bv, val_bv)
            m = mem_arr
            for k in range(nbytes):
                byte_k = z3.Extract(8 * k + 7, 8 * k, val_bv)
                m = z3.Store(m, addr_bv + z3.BitVecVal(k, 64), byte_k)
            return m

        # Build reachable CFG & topological order on unrolled acyclic function
        reachable: Set[str] = set()
        succs: Dict[str, List[Tuple[str, Any]]] = {}
        preds: Dict[str, List[str]] = {lbl: [] for lbl in fn_unrolled.blocks}
        q: deque[str] = deque([fn_unrolled.entry_label])
        reachable.add(fn_unrolled.entry_label)

        while q:
            lbl = q.popleft()
            blk = fn_unrolled.blocks[lbl]
            _, edges = cls._parse_terminator_edges(blk)
            succs[lbl] = edges
            for tgt, _ in edges:
                if tgt not in fn_unrolled.blocks:
                    raise _IRParseError(f"Branch target '%{tgt}' not found in @{fn_unrolled.raw_name}")
                preds[tgt].append(lbl)
                if tgt not in reachable:
                    reachable.add(tgt)
                    q.append(tgt)

        indeg: Dict[str, int] = {lbl: 0 for lbl in reachable}
        for lbl in reachable:
            seen_targets: Set[str] = set()
            for tgt, _ in succs[lbl]:
                if tgt not in seen_targets:
                    indeg[tgt] += 1
                    seen_targets.add(tgt)

        topo_q: deque[str] = deque([lbl for lbl in fn_unrolled.block_order if lbl in reachable and indeg[lbl] == 0])
        topo_order: List[str] = []
        while topo_q:
            lbl = topo_q.popleft()
            topo_order.append(lbl)
            seen_targets = set()
            for tgt, _ in succs[lbl]:
                if tgt not in seen_targets:
                    seen_targets.add(tgt)
                    indeg[tgt] -= 1
                    if indeg[tgt] == 0:
                        topo_q.append(tgt)

        if len(topo_order) != len(reachable):
            raise _IRParseError(f"Cyclic CFG / unbounded loop detected in @{fn_unrolled.raw_name}")

        block_pc: Dict[str, Any] = {fn_unrolled.entry_label: z3.BoolVal(True)}
        edge_pc: Dict[Tuple[str, str], List[Any]] = {}
        mem_out: Dict[str, Any] = {}
        returns: List[Tuple[Any, Any]] = []
        exceeded_pcs: List[Any] = []

        def eval_instruction(rhs: str, pc: Any, cur_mem: Any) -> Tuple[Optional[Any], Any]:
            nonlocal stack_cursor
            rhs_s = _strip_paren_attrs(rhs).strip()

            # 1. Binary integer instructions
            m_bin = re.match(
                r"^(add|sub|mul|shl|lshr|ashr|and|or|xor|sdiv|udiv|srem|urem)\b(.*?)\s+(i\d+)\s+([^,]+),\s*(.+)$",
                rhs_s,
            )
            if m_bin:
                op = m_bin.group(1)
                flags_str = m_bin.group(2).strip()
                if flags_str:
                    bad_flags = [f for f in flags_str.split() if f not in _ATTR_WORDS]
                    if bad_flags:
                        raise _IRParseError(f"Unexpected flags '{bad_flags}' in '{rhs_s}'")
                bits = _parse_int_width(m_bin.group(3))
                if bits is None:
                    raise _IRParseError(f"Unsupported type in '{rhs_s}'")
                a = resolve_operand(m_bin.group(4), bits)
                b = resolve_operand(m_bin.group(5), bits)

                if op == "add":
                    return a + b, cur_mem
                if op == "sub":
                    return a - b, cur_mem
                if op == "mul":
                    return a * b, cur_mem
                if op == "shl":
                    return a << b, cur_mem
                if op == "lshr":
                    return z3.LShR(a, b), cur_mem
                if op == "ashr":
                    return a >> b, cur_mem
                if op == "and":
                    return a & b, cur_mem
                if op == "or":
                    return a | b, cur_mem
                if op == "xor":
                    return a ^ b, cur_mem
                if op == "udiv":
                    assumptions.append(z3.Implies(pc, b != z3.BitVecVal(0, bits)))
                    return z3.UDiv(a, b), cur_mem
                if op == "urem":
                    assumptions.append(z3.Implies(pc, b != z3.BitVecVal(0, bits)))
                    return z3.URem(a, b), cur_mem
                if op == "sdiv":
                    min_signed = z3.BitVecVal(-(1 << (bits - 1)), bits)
                    neg_one = z3.BitVecVal(-1, bits)
                    assumptions.append(z3.Implies(pc, b != z3.BitVecVal(0, bits)))
                    assumptions.append(z3.Implies(pc, z3.Not(z3.And(a == min_signed, b == neg_one))))
                    return a / b, cur_mem
                if op == "srem":
                    min_signed = z3.BitVecVal(-(1 << (bits - 1)), bits)
                    neg_one = z3.BitVecVal(-1, bits)
                    assumptions.append(z3.Implies(pc, b != z3.BitVecVal(0, bits)))
                    assumptions.append(z3.Implies(pc, z3.Not(z3.And(a == min_signed, b == neg_one))))
                    return z3.SRem(a, b), cur_mem

            # 2. icmp (supports iN and ptr)
            m_icmp = re.match(
                r"^icmp\b(?:\s+samesign)?\s+(eq|ne|ugt|uge|ult|ule|sgt|sge|slt|sle)\s+(i\d+|ptr)\s+([^,]+),\s*(.+)$",
                rhs_s,
            )
            if m_icmp:
                pred = m_icmp.group(1)
                parsed_t = _parse_type_bits(m_icmp.group(2))
                if parsed_t is None:
                    raise _IRParseError(f"Unsupported type in '{rhs_s}'")
                bits = parsed_t[0]
                a = resolve_operand(m_icmp.group(3), bits)
                b = resolve_operand(m_icmp.group(4), bits)
                cond_map = {
                    "eq": a == b,
                    "ne": a != b,
                    "ugt": z3.UGT(a, b),
                    "uge": z3.UGE(a, b),
                    "ult": z3.ULT(a, b),
                    "ule": z3.ULE(a, b),
                    "sgt": a > b,
                    "sge": a >= b,
                    "slt": a < b,
                    "sle": a <= b,
                }
                return z3.If(cond_map[pred], z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)), cur_mem

            # 2b. IEEE-754 Floating-Point Arithmetic, FNeg, Fcmp, and FP Casts (float=32, double=64)
            m_fneg = re.match(r"^fneg\b(?:\s+[a-z]+)*\s+(float|double)\s+(\S+)$", rhs_s)
            if m_fneg:
                fb = 32 if m_fneg.group(1) == "float" else 64
                fsort = z3.FPSort(8, 24) if fb == 32 else z3.FPSort(11, 53)
                a = z3.fpBVToFP(resolve_operand(m_fneg.group(2), fb, expect_fp=True), fsort)
                return z3.fpToIEEEBV(z3.fpNeg(a)), cur_mem

            m_fbin = re.match(
                r"^(fadd|fsub|fmul|fdiv)\b(?:\s+[a-z]+)*\s+(float|double)\s+([^,]+),\s*(.+)$",
                rhs_s,
            )
            if m_fbin:
                fop = m_fbin.group(1)
                fb = 32 if m_fbin.group(2) == "float" else 64
                fsort = z3.FPSort(8, 24) if fb == 32 else z3.FPSort(11, 53)
                rm = z3.RNE()
                a = z3.fpBVToFP(resolve_operand(m_fbin.group(3), fb, expect_fp=True), fsort)
                b = z3.fpBVToFP(resolve_operand(m_fbin.group(4), fb, expect_fp=True), fsort)
                if fop == "fadd":
                    res_fp = z3.fpAdd(rm, a, b)
                elif fop == "fsub":
                    res_fp = z3.fpSub(rm, a, b)
                elif fop == "fmul":
                    res_fp = z3.fpMul(rm, a, b)
                else:
                    res_fp = z3.fpDiv(rm, a, b)
                return z3.fpToIEEEBV(res_fp), cur_mem

            # 2c. SIMD Fixed-Vector Arithmetic, Extract/InsertElement, ShuffleVector
            m_vbin = re.match(
                r"^(add|sub|mul|shl|lshr|ashr|and|or|xor|sdiv|udiv|srem|urem|fadd|fsub|fmul|fdiv)\b(.*?)\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$",
                rhs_s,
            )
            if m_vbin:
                vop = m_vbin.group(1)
                vt = _parse_vector_type(m_vbin.group(3))
                if vt is None:
                    raise _IRParseError(f"Unsupported vector type in '{rhs_s}'")
                n_lanes, l_bits, is_vfp = vt
                tot_bits = n_lanes * l_bits
                ops_pair = _split_top_level_commas(m_vbin.group(4))
                if len(ops_pair) != 2:
                    raise _IRParseError(f"Malformed vector binary operands in '{rhs_s}'")
                va = resolve_operand(ops_pair[0], tot_bits)
                vb = resolve_operand(ops_pair[1], tot_bits)
                out_lanes: List[Any] = []
                for k in range(n_lanes):
                    la = z3.Extract((k + 1) * l_bits - 1, k * l_bits, va)
                    lb = z3.Extract((k + 1) * l_bits - 1, k * l_bits, vb)
                    if is_vfp:
                        fsort = z3.FPSort(8, 24) if l_bits == 32 else z3.FPSort(11, 53)
                        rm = z3.RNE()
                        fa = z3.fpBVToFP(la, fsort)
                        fb_l = z3.fpBVToFP(lb, fsort)
                        if vop == "fadd":
                            fr = z3.fpAdd(rm, fa, fb_l)
                        elif vop == "fsub":
                            fr = z3.fpSub(rm, fa, fb_l)
                        elif vop == "fmul":
                            fr = z3.fpMul(rm, fa, fb_l)
                        elif vop == "fdiv":
                            fr = z3.fpDiv(rm, fa, fb_l)
                        else:
                            raise _IRParseError(f"Unsupported FP vector op '{vop}' in '{rhs_s}'")
                        out_lanes.append(z3.fpToIEEEBV(fr))
                    else:
                        if vop == "add":
                            out_lanes.append(la + lb)
                        elif vop == "sub":
                            out_lanes.append(la - lb)
                        elif vop == "mul":
                            out_lanes.append(la * lb)
                        elif vop == "shl":
                            out_lanes.append(la << lb)
                        elif vop == "lshr":
                            out_lanes.append(z3.LShR(la, lb))
                        elif vop == "ashr":
                            out_lanes.append(la >> lb)
                        elif vop == "and":
                            out_lanes.append(la & lb)
                        elif vop == "or":
                            out_lanes.append(la | lb)
                        elif vop == "xor":
                            out_lanes.append(la ^ lb)
                        elif vop == "udiv":
                            assumptions.append(z3.Implies(pc, lb != z3.BitVecVal(0, l_bits)))
                            out_lanes.append(z3.UDiv(la, lb))
                        elif vop == "urem":
                            assumptions.append(z3.Implies(pc, lb != z3.BitVecVal(0, l_bits)))
                            out_lanes.append(z3.URem(la, lb))
                        elif vop == "sdiv":
                            min_s = z3.BitVecVal(-(1 << (l_bits - 1)), l_bits)
                            neg_1 = z3.BitVecVal(-1, l_bits)
                            assumptions.append(z3.Implies(pc, lb != z3.BitVecVal(0, l_bits)))
                            assumptions.append(z3.Implies(pc, z3.Not(z3.And(la == min_s, lb == neg_1))))
                            out_lanes.append(la / lb)
                        elif vop == "srem":
                            min_s = z3.BitVecVal(-(1 << (l_bits - 1)), l_bits)
                            neg_1 = z3.BitVecVal(-1, l_bits)
                            assumptions.append(z3.Implies(pc, lb != z3.BitVecVal(0, l_bits)))
                            assumptions.append(z3.Implies(pc, z3.Not(z3.And(la == min_s, lb == neg_1))))
                            out_lanes.append(z3.SRem(la, lb))
                        else:
                            raise _IRParseError(f"Unsupported integer vector op '{vop}' in '{rhs_s}'")
                packed_out = out_lanes[0] if len(out_lanes) == 1 else z3.Concat(*reversed(out_lanes))
                return packed_out, cur_mem

            m_ext_el = re.match(
                r"^extractelement\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$",
                rhs_s,
            )
            if m_ext_el:
                vt = _parse_vector_type(m_ext_el.group(1))
                if vt is None:
                    raise _IRParseError(f"Unsupported vector type in '{rhs_s}'")
                n_lanes, l_bits, _ = vt
                parts_e = _split_top_level_commas(m_ext_el.group(2))
                if len(parts_e) != 2:
                    raise _IRParseError(f"Malformed extractelement: {rhs_s}")
                vec_bv = resolve_operand(parts_e[0], n_lanes * l_bits)
                idx_toks = [t for t in parts_e[1].strip().split() if t not in _ATTR_WORDS]
                idx_w = _parse_int_width(idx_toks[0]) or 32
                idx_bv = resolve_operand(idx_toks[-1], idx_w)
                res_el = z3.Extract(l_bits - 1, 0, vec_bv)
                for k in range(1, n_lanes):
                    lane_k = z3.Extract((k + 1) * l_bits - 1, k * l_bits, vec_bv)
                    res_el = z3.If(idx_bv == z3.BitVecVal(k, idx_w), lane_k, res_el)
                return res_el, cur_mem

            m_ins_el = re.match(
                r"^insertelement\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$",
                rhs_s,
            )
            if m_ins_el:
                vt = _parse_vector_type(m_ins_el.group(1))
                if vt is None:
                    raise _IRParseError(f"Unsupported vector type in '{rhs_s}'")
                n_lanes, l_bits, is_vfp = vt
                parts_i = _split_top_level_commas(m_ins_el.group(2))
                if len(parts_i) != 3:
                    raise _IRParseError(f"Malformed insertelement: {rhs_s}")
                vec_bv = resolve_operand(parts_i[0], n_lanes * l_bits)
                el_toks = [t for t in parts_i[1].strip().split() if t not in _ATTR_WORDS]
                el_bv = resolve_operand(el_toks[-1], l_bits, expect_fp=is_vfp)
                idx_toks = [t for t in parts_i[2].strip().split() if t not in _ATTR_WORDS]
                idx_w = _parse_int_width(idx_toks[0]) or 32
                idx_bv = resolve_operand(idx_toks[-1], idx_w)
                out_lanes_i: List[Any] = []
                for k in range(n_lanes):
                    orig_k = z3.Extract((k + 1) * l_bits - 1, k * l_bits, vec_bv)
                    out_lanes_i.append(z3.If(idx_bv == z3.BitVecVal(k, idx_w), el_bv, orig_k))
                packed_i = out_lanes_i[0] if len(out_lanes_i) == 1 else z3.Concat(*reversed(out_lanes_i))
                return packed_i, cur_mem

            m_shuf = re.match(
                r"^shufflevector\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$",
                rhs_s,
            )
            if m_shuf:
                vt = _parse_vector_type(m_shuf.group(1))
                if vt is None:
                    raise _IRParseError(f"Unsupported vector type in '{rhs_s}'")
                n_lanes, l_bits, _ = vt
                parts_s = _split_top_level_commas(m_shuf.group(2))
                if len(parts_s) != 3:
                    raise _IRParseError(f"Malformed shufflevector: {rhs_s}")
                v1_bv = resolve_operand(parts_s[0], n_lanes * l_bits)
                m_v2 = re.match(r"^<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>\s+(.+)$", parts_s[1].strip())
                v2_op_str = m_v2.group(1).strip() if m_v2 else parts_s[1].strip()
                v2_bv = resolve_operand(v2_op_str, n_lanes * l_bits)
                m_mask = re.match(r"^<\s*(\d+)\s+x\s+i\d+\s*>\s+(.+)$", parts_s[2].strip())
                if not m_mask:
                    raise _IRParseError(f"Malformed shufflevector mask in '{rhs_s}'")
                m_lanes = int(m_mask.group(1))
                mask_op = m_mask.group(2).strip()
                mask_indices: List[int] = []
                if mask_op == "zeroinitializer":
                    mask_indices = [0] * m_lanes
                elif mask_op.startswith("<") and mask_op.endswith(">"):
                    for mit in _split_top_level_commas(mask_op[1:-1]):
                        mtoks = mit.strip().split()
                        mval_s = mtoks[-1]
                        mask_indices.append(0 if mval_s in ("undef", "poison") else int(mval_s, 0))
                else:
                    raise _IRParseError(f"Unsupported non-literal shufflevector mask '{mask_op}' in '{rhs_s}'")
                pool = [z3.Extract((k + 1) * l_bits - 1, k * l_bits, v1_bv) for k in range(n_lanes)] + [
                    z3.Extract((k + 1) * l_bits - 1, k * l_bits, v2_bv) for k in range(n_lanes)
                ]
                shuf_lanes = [pool[idx_m % len(pool)] for idx_m in mask_indices]
                packed_s = shuf_lanes[0] if len(shuf_lanes) == 1 else z3.Concat(*reversed(shuf_lanes))
                return packed_s, cur_mem

            m_fcmp = re.match(
                r"^fcmp\b(?:\s+[a-z]+)*\s+(false|oeq|ogt|oge|olt|ole|one|ord|uno|ueq|ugt|uge|ult|ule|une|true)\s+(float|double)\s+([^,]+),\s*(.+)$",
                rhs_s,
            )
            if m_fcmp:
                fpred = m_fcmp.group(1)
                fb = 32 if m_fcmp.group(2) == "float" else 64
                fsort = z3.FPSort(8, 24) if fb == 32 else z3.FPSort(11, 53)
                a = z3.fpBVToFP(resolve_operand(m_fcmp.group(3), fb, expect_fp=True), fsort)
                b = z3.fpBVToFP(resolve_operand(m_fcmp.group(4), fb, expect_fp=True), fsort)
                ord_both = z3.And(z3.Not(z3.fpIsNaN(a)), z3.Not(z3.fpIsNaN(b)))
                uno_either = z3.Or(z3.fpIsNaN(a), z3.fpIsNaN(b))
                if fpred == "false":
                    cond = z3.BoolVal(False)
                elif fpred == "true":
                    cond = z3.BoolVal(True)
                elif fpred == "ord":
                    cond = ord_both
                elif fpred == "uno":
                    cond = uno_either
                elif fpred == "oeq":
                    cond = z3.And(ord_both, z3.fpEQ(a, b))
                elif fpred == "ueq":
                    cond = z3.Or(uno_either, z3.fpEQ(a, b))
                elif fpred == "one":
                    cond = z3.And(ord_both, z3.Not(z3.fpEQ(a, b)))
                elif fpred == "une":
                    cond = z3.Or(uno_either, z3.Not(z3.fpEQ(a, b)))
                elif fpred == "olt":
                    cond = z3.And(ord_both, z3.fpLT(a, b))
                elif fpred == "ult":
                    cond = z3.Or(uno_either, z3.fpLT(a, b))
                elif fpred == "ole":
                    cond = z3.And(ord_both, z3.fpLEQ(a, b))
                elif fpred == "ule":
                    cond = z3.Or(uno_either, z3.fpLEQ(a, b))
                elif fpred == "ogt":
                    cond = z3.And(ord_both, z3.fpGT(a, b))
                elif fpred == "ugt":
                    cond = z3.Or(uno_either, z3.fpGT(a, b))
                elif fpred == "oge":
                    cond = z3.And(ord_both, z3.fpGEQ(a, b))
                else:  # uge
                    cond = z3.Or(uno_either, z3.fpGEQ(a, b))
                return z3.If(cond, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1)), cur_mem

            m_fcast = re.match(
                r"^(sitofp|uitofp|fptosi|fptoui|fpext|fptrunc)\b(?:\s+[a-z]+)*\s+(i\d+|float|double)\s+(\S+)\s+to\s+(i\d+|float|double)$",
                rhs_s,
            )
            if m_fcast:
                fckind = m_fcast.group(1)
                st = _parse_type_bits(m_fcast.group(2))
                dt = _parse_type_bits(m_fcast.group(4))
                if st is None or dt is None:
                    raise _IRParseError(f"Unsupported FP cast '{rhs_s}'")
                rm = z3.RNE()
                if fckind in ("sitofp", "uitofp"):
                    dsort = z3.FPSort(8, 24) if dt[0] == 32 else z3.FPSort(11, 53)
                    iv = resolve_operand(m_fcast.group(3), st[0])
                    fpv = z3.fpSignedToFP(rm, iv, dsort) if fckind == "sitofp" else z3.fpUnsignedToFP(rm, iv, dsort)
                    return z3.fpToIEEEBV(fpv), cur_mem
                ssort = z3.FPSort(8, 24) if st[0] == 32 else z3.FPSort(11, 53)
                fpv = z3.fpBVToFP(resolve_operand(m_fcast.group(3), st[0], expect_fp=True), ssort)
                if fckind == "fptosi":
                    return z3.fpToSBV(rm, fpv, z3.BitVecSort(dt[0])), cur_mem
                if fckind == "fptoui":
                    return z3.fpToUBV(rm, fpv, z3.BitVecSort(dt[0])), cur_mem
                dsort = z3.FPSort(8, 24) if dt[0] == 32 else z3.FPSort(11, 53)
                return z3.fpToIEEEBV(z3.fpFPToFP(rm, fpv, dsort)), cur_mem

            # 3. select (supports iN, ptr, float, double)
            m_sel = re.match(
                r"^select\b(?:\s+[a-z]+)*\s+(i1)\s+([^,]+),\s*(i\d+|ptr|float|double)\s+([^,]+),\s*(i\d+|ptr|float|double)\s+(.+)$",
                rhs_s,
            )
            if m_sel:
                c_expr = resolve_operand(m_sel.group(2), 1)
                t1 = _parse_type_bits(m_sel.group(3))
                t2 = _parse_type_bits(m_sel.group(5))
                if t1 is None or t2 is None or t1[0] != t2[0]:
                    raise _IRParseError(f"Unsupported select types in '{rhs_s}'")
                v1 = resolve_operand(m_sel.group(4), t1[0])
                v2 = resolve_operand(m_sel.group(6), t2[0])
                return z3.If(c_expr == z3.BitVecVal(1, 1), v1, v2), cur_mem

            # 4. Casts: zext / sext / trunc / bitcast / ptrtoint / inttoptr
            m_cast = re.match(
                r"^(zext|sext|trunc|bitcast|ptrtoint|inttoptr)\b(.*?)\s+(i\d+|ptr)\s+(\S+)\s+to\s+(i\d+|ptr)$",
                rhs_s,
            )
            if m_cast:
                kind = m_cast.group(1)
                flags_str = m_cast.group(2).strip()
                if flags_str:
                    bad_flags = [f for f in flags_str.split() if f not in _ATTR_WORDS]
                    if bad_flags:
                        raise _IRParseError(f"Unexpected cast flags '{bad_flags}' in '{rhs_s}'")
                src_t = _parse_type_bits(m_cast.group(3))
                dst_t = _parse_type_bits(m_cast.group(5))
                if src_t is None or dst_t is None:
                    raise _IRParseError(f"Unsupported cast width in '{rhs_s}'")
                src_b, dst_b = src_t[0], dst_t[0]
                val = resolve_operand(m_cast.group(4), src_b)
                if kind == "zext":
                    return (z3.ZeroExt(dst_b - src_b, val) if dst_b > src_b else val), cur_mem
                if kind == "sext":
                    return (z3.SignExt(dst_b - src_b, val) if dst_b > src_b else val), cur_mem
                if kind == "trunc":
                    return (z3.Extract(dst_b - 1, 0, val) if dst_b < src_b else val), cur_mem
                if kind in ("ptrtoint", "inttoptr"):
                    if dst_b > src_b:
                        return z3.ZeroExt(dst_b - src_b, val), cur_mem
                    if dst_b < src_b:
                        return z3.Extract(dst_b - 1, 0, val), cur_mem
                    return val, cur_mem
                return val, cur_mem

            # 5. freeze
            m_frz = re.match(r"^freeze\s+(i\d+|ptr)\s+(.+)$", rhs_s)
            if m_frz:
                pt = _parse_type_bits(m_frz.group(1))
                if pt is None:
                    raise _IRParseError(f"Unsupported freeze type in '{rhs_s}'")
                return resolve_operand(m_frz.group(2), pt[0]), cur_mem

            # 6. alloca
            if rhs_s.startswith("alloca ") or rhs_s.startswith("alloca\t"):
                rest = rhs_s[len("alloca"):].strip()
                parts = _split_top_level_commas(rest)
                if not parts:
                    raise _IRParseError(f"Malformed alloca: {rhs_s}")
                ty_part = parts[0].strip()
                ty_toks = [t for t in ty_part.split() if t not in ("inalloca", "swiftasync")]
                alloc_ty = " ".join(ty_toks)
                count = 1
                if len(parts) >= 2:
                    p1 = parts[1].strip()
                    m_cnt = re.match(r"^i\d+\s+(\d+)$", p1)
                    if m_cnt:
                        count = int(m_cnt.group(1))
                    elif not p1.startswith(("align ", "addrspace")):
                        raise _IRParseError(f"Dynamic alloca count not supported: {rhs_s}")
                total_bytes = max(1, _llvm_type_byte_size(alloc_ty) * count)
                stack_cursor = (stack_cursor + 15) // 16 * 16
                addr = stack_cursor
                stack_cursor += ((total_bytes + 15) // 16) * 16
                return z3.BitVecVal(addr, 64), cur_mem

            # 7. getelementptr
            if rhs_s.startswith("getelementptr ") or rhs_s.startswith("getelementptr\t"):
                rest = rhs_s[len("getelementptr"):].strip()
                while True:
                    matched = False
                    for fw in ("inbounds", "nuw", "nusw"):
                        if rest.startswith(fw + " ") or rest.startswith(fw + "\t"):
                            rest = rest[len(fw):].strip()
                            matched = True
                    if not matched:
                        break
                parts = _split_top_level_commas(rest)
                if len(parts) < 2:
                    raise _IRParseError(f"Malformed getelementptr: {rhs_s}")
                cur_ty = parts[0].strip()
                base_toks = [t for t in parts[1].strip().split() if t not in _ATTR_WORDS]
                if len(base_toks) < 2 or base_toks[0] != "ptr":
                    raise _IRParseError(f"Malformed GEP base pointer in '{rhs_s}'")
                base_bv = resolve_operand(base_toks[-1], 64)
                total_off = z3.BitVecVal(0, 64)

                for idx_pos, idx_item in enumerate(parts[2:]):
                    itoks = [t for t in idx_item.strip().split() if t not in _ATTR_WORDS]
                    if len(itoks) < 2:
                        raise _IRParseError(f"Malformed GEP index '{idx_item}' in '{rhs_s}'")
                    ibits = _parse_int_width(itoks[0])
                    if ibits is None:
                        raise _IRParseError(f"Unsupported GEP index type '{itoks[0]}' in '{rhs_s}'")
                    idx_raw = itoks[-1]
                    idx_bv = resolve_operand(idx_raw, ibits)
                    if ibits < 64:
                        idx64 = z3.SignExt(64 - ibits, idx_bv)
                    elif ibits > 64:
                        idx64 = z3.Extract(63, 0, idx_bv)
                    else:
                        idx64 = idx_bv

                    if idx_pos == 0:
                        stride = _llvm_type_byte_size(cur_ty)
                        total_off = total_off + idx64 * z3.BitVecVal(stride, 64)
                    else:
                        m_arr = re.match(r"^\[\s*\d+\s+x\s+(.+)\s*\]$", cur_ty.strip())
                        if m_arr:
                            cur_ty = m_arr.group(1).strip()
                            stride = _llvm_type_byte_size(cur_ty)
                            total_off = total_off + idx64 * z3.BitVecVal(stride, 64)
                        elif cur_ty.strip().startswith("{"):
                            try:
                                fidx = int(idx_raw, 0)
                            except ValueError as exc:
                                raise _IRParseError(f"Non-constant struct GEP index '{idx_raw}'") from exc
                            foff, fty = _llvm_struct_field_offset(cur_ty, fidx)
                            total_off = total_off + z3.BitVecVal(foff, 64)
                            cur_ty = fty
                        else:
                            raise _IRParseError(f"GEP cannot index into scalar type '{cur_ty}'")

                total_off_s = z3.simplify(total_off)
                if z3.is_bv_value(total_off_s) and total_off_s.as_long() == 0:
                    return base_bv, cur_mem
                res_ptr = base_bv + total_off_s
                return (z3.simplify(res_ptr) if z3.is_bv_value(res_ptr) else res_ptr), cur_mem

            # 8. load
            if rhs_s.startswith("load ") or rhs_s.startswith("load\t"):
                rest = rhs_s[len("load"):].strip()
                for qword in ("volatile", "atomic"):
                    if rest.startswith(qword + " "):
                        rest = rest[len(qword):].strip()
                parts = _split_top_level_commas(rest)
                if len(parts) < 2:
                    raise _IRParseError(f"Malformed load: {rhs_s}")
                load_ty = parts[0].strip()
                parsed_t = _parse_type_bits(load_ty)
                if parsed_t is None:
                    raise _IRParseError(f"Unsupported load type '{load_ty}' in '{rhs_s}'")
                lbits = parsed_t[0]
                ptr_toks = [t for t in parts[1].strip().split() if t not in _ATTR_WORDS]
                if len(ptr_toks) < 2 or ptr_toks[0] != "ptr":
                    raise _IRParseError(f"Malformed load address in '{rhs_s}'")
                addr_bv = resolve_operand(ptr_toks[-1], 64)
                mem_accesses.append((addr_bv, lbits))
                return mem_read(cur_mem, addr_bv, lbits), cur_mem

            # 9. store
            if rhs_s.startswith("store ") or rhs_s.startswith("store\t"):
                rest = rhs_s[len("store"):].strip()
                for qword in ("volatile", "atomic"):
                    if rest.startswith(qword + " "):
                        rest = rest[len(qword):].strip()
                parts = _split_top_level_commas(rest)
                if len(parts) < 2:
                    raise _IRParseError(f"Malformed store: {rhs_s}")
                p0_s = parts[0].strip()
                m_vec_st = re.match(r"^(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$", p0_s)
                ptr_toks = [t for t in parts[1].strip().split() if t not in _ATTR_WORDS]
                if len(ptr_toks) < 2 or ptr_toks[0] != "ptr":
                    raise _IRParseError(f"Malformed store operands in '{rhs_s}'")
                if m_vec_st:
                    st_ty_str = m_vec_st.group(1).strip()
                    st_val_str = m_vec_st.group(2).strip()
                else:
                    val_toks = [t for t in p0_s.split() if t not in _ATTR_WORDS]
                    if len(val_toks) < 2:
                        raise _IRParseError(f"Malformed store operands in '{rhs_s}'")
                    st_ty_str = val_toks[0]
                    st_val_str = val_toks[-1]
                parsed_t = _parse_type_bits(st_ty_str)
                if parsed_t is None:
                    raise _IRParseError(f"Unsupported store type '{st_ty_str}' in '{rhs_s}'")
                sbits = parsed_t[0]
                val_bv = resolve_operand(st_val_str, sbits)
                addr_bv = resolve_operand(ptr_toks[-1], 64)
                mem_accesses.append((addr_bv, sbits))
                updated_mem = mem_write(cur_mem, addr_bv, val_bv, sbits)
                next_mem = updated_mem if z3.is_true(pc) else bind_mem_proxy(z3.If(pc, updated_mem, cur_mem), "store")
                w_range = (
                    (addr_bv.as_long(), addr_bv.as_long() + max(1, sbits // 8))
                    if z3.is_bv_value(addr_bv)
                    else None
                )
                mem_origin[id(next_mem)] = ("write", (cur_mem, w_range, pc, val_bv, sbits))
                return None, next_mem

            # 10. LLVM intrinsics & intra-module helper call inlining
            m_call = re.match(
                r"^(?:(?:tail|musttail|notail)\s+)*call\b(.*?)\s+(void|<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+@([^\s(]+)\(([^)]*)\).*$",
                rhs_s,
            )
            if m_call:
                nonlocal inline_call_counter
                ret_ty_str = m_call.group(2).strip()
                callee = m_call.group(3).strip().strip('"')
                raw_args = _split_top_level_commas(m_call.group(4).strip()) if m_call.group(4).strip() else []

                def _resolve_sibling(name: str) -> Optional[_IRFunction]:
                    if not sibling_fns:
                        return None
                    if name in sibling_fns:
                        return sibling_fns[name]
                    dm = _demangle_itanium_name(name)
                    if dm in sibling_fns:
                        return sibling_fns[dm]
                    return None

                if ret_ty_str == "void":
                    if callee.startswith(("llvm.lifetime.", "llvm.dbg.", "llvm.experimental.")):
                        return None, cur_mem
                    if callee == "llvm.assume" and len(raw_args) == 1:
                        toks = [t for t in raw_args[0].split() if t not in _ATTR_WORDS]
                        assumptions.append(z3.Implies(pc, resolve_operand(toks[-1], 1) == z3.BitVecVal(1, 1)))
                        return None, cur_mem
                    if callee.startswith("llvm.memset.") and len(raw_args) >= 3:
                        dst_toks = [t for t in raw_args[0].split() if t not in _ATTR_WORDS]
                        val_toks = [t for t in raw_args[1].split() if t not in _ATTR_WORDS]
                        len_toks = [t for t in raw_args[2].split() if t not in _ATTR_WORDS]
                        dst_bv = resolve_operand(dst_toks[-1], 64)
                        val_bv = resolve_operand(val_toks[-1], 8)
                        lbits = _parse_int_width(len_toks[0]) or 64
                        len_bv = z3.simplify(resolve_operand(len_toks[-1], lbits))
                        if not z3.is_bv_value(len_bv):
                            raise _IRParseError(f"Symbolic llvm.memset length unsupported in @{callee}")
                        nbytes = len_bv.as_long()
                        if nbytes > 256:
                            raise _IRParseError(f"llvm.memset length {nbytes} > 256 unsupported")
                        m = cur_mem
                        for k in range(nbytes):
                            m = z3.Store(m, dst_bv + z3.BitVecVal(k, 64), val_bv)
                        next_mem = m if z3.is_true(pc) else bind_mem_proxy(z3.If(pc, m, cur_mem), "memset")
                        w_range = (dst_bv.as_long(), dst_bv.as_long() + nbytes) if z3.is_bv_value(dst_bv) else None
                        mem_origin[id(next_mem)] = ("write", (cur_mem, w_range, pc, None, 0))
                        return None, next_mem
                    if callee.startswith("llvm.memcpy.") and len(raw_args) >= 3:
                        dst_toks = [t for t in raw_args[0].split() if t not in _ATTR_WORDS]
                        src_toks = [t for t in raw_args[1].split() if t not in _ATTR_WORDS]
                        len_toks = [t for t in raw_args[2].split() if t not in _ATTR_WORDS]
                        dst_bv = resolve_operand(dst_toks[-1], 64)
                        src_bv = resolve_operand(src_toks[-1], 64)
                        lbits = _parse_int_width(len_toks[0]) or 64
                        len_bv = z3.simplify(resolve_operand(len_toks[-1], lbits))
                        if not z3.is_bv_value(len_bv):
                            raise _IRParseError(f"Symbolic llvm.memcpy length unsupported in @{callee}")
                        nbytes = len_bv.as_long()
                        if nbytes > 256:
                            raise _IRParseError(f"llvm.memcpy length {nbytes} > 256 unsupported")
                        m = cur_mem
                        for k in range(nbytes):
                            off_bv = z3.BitVecVal(k, 64)
                            m = z3.Store(m, dst_bv + off_bv, z3.Select(cur_mem, src_bv + off_bv))
                        next_mem = m if z3.is_true(pc) else bind_mem_proxy(z3.If(pc, m, cur_mem), "memcpy")
                        w_range = (dst_bv.as_long(), dst_bv.as_long() + nbytes) if z3.is_bv_value(dst_bv) else None
                        mem_origin[id(next_mem)] = ("write", (cur_mem, w_range, pc, None, 0))
                        return None, next_mem
                    sib = _resolve_sibling(callee)
                    if sib is not None and inline_depth < 3 and len(raw_args) == len(sib.params):
                        inline_call_counter += 1
                        parsed_args_v: List[Any] = []
                        for arg_item in raw_args:
                            toks = [t for t in arg_item.split() if t not in _ATTR_WORDS]
                            pt = _parse_type_bits(toks[0]) if len(toks) >= 2 else None
                            if pt is None:
                                raise _IRParseError(f"Unsupported helper arg in @{callee}")
                            parsed_args_v.append(resolve_operand(toks[-1], pt[0], expect_fp=_parse_fp_bits(toks[0]) is not None))
                        _, sub_mem, sub_assump, sub_exc, sub_acc = cls._ir_to_z3_with_mem_ex(
                            sib,
                            parsed_args_v,
                            cur_mem,
                            prefix=f"{prefix}_inl_{inline_call_counter}",
                            max_unroll=max_unroll,
                            stack_base=stack_base + inline_call_counter * 0x100000,
                            sibling_fns=sibling_fns,
                            inline_depth=inline_depth + 1,
                            allow_void=True,
                        )
                        assumptions.extend([z3.Implies(pc, a) for a in sub_assump])
                        exceeded_pcs.extend([z3.And(pc, e) for e in sub_exc])
                        mem_accesses.extend(sub_acc)
                        next_mem = sub_mem if z3.is_true(pc) else bind_mem_proxy(z3.If(pc, sub_mem, cur_mem), "inline_void")
                        mem_origin[id(next_mem)] = ("write", (cur_mem, None, pc, None, 0))
                        return None, next_mem
                    raise _IRParseError(f"Unsupported void call to '@{callee}'")

                parsed_ret = _parse_type_bits(ret_ty_str)
                if parsed_ret is None:
                    raise _IRParseError(f"Unsupported intrinsic return type '{ret_ty_str}' in @{callee}")
                ret_b = parsed_ret[0]
                parsed_args: List[Any] = []
                for arg_item in raw_args:
                    arg_s = _strip_paren_attrs(arg_item).strip()
                    m_vec_arg = re.match(r"^(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>)\s+(.+)$", arg_s)
                    if m_vec_arg:
                        arg_ty_s = m_vec_arg.group(1).strip()
                        arg_op_s = m_vec_arg.group(2).strip()
                    else:
                        toks = [t for t in arg_s.split() if t not in _ATTR_WORDS]
                        if len(toks) < 2:
                            raise _IRParseError(f"Malformed call argument '{arg_item}' in @{callee}")
                        arg_ty_s = toks[0]
                        arg_op_s = toks[-1]
                    pt = _parse_type_bits(arg_ty_s)
                    if pt is None:
                        raise _IRParseError(f"Unsupported call arg type '{arg_ty_s}' in @{callee}")
                    parsed_args.append(resolve_operand(arg_op_s, pt[0], expect_fp=_parse_fp_bits(arg_ty_s) is not None))

                if callee.startswith("llvm.vector.reduce.") and len(parsed_args) == 1:
                    vec_bv = parsed_args[0]
                    n_lanes_r = max(1, vec_bv.size() // ret_b)
                    lanes_r = [z3.Extract((k + 1) * ret_b - 1, k * ret_b, vec_bv) for k in range(n_lanes_r)]
                    acc = lanes_r[0]
                    for lk in lanes_r[1:]:
                        if callee.startswith("llvm.vector.reduce.add."):
                            acc = acc + lk
                        elif callee.startswith("llvm.vector.reduce.mul."):
                            acc = acc * lk
                        elif callee.startswith("llvm.vector.reduce.and."):
                            acc = acc & lk
                        elif callee.startswith("llvm.vector.reduce.or."):
                            acc = acc | lk
                        elif callee.startswith("llvm.vector.reduce.xor."):
                            acc = acc ^ lk
                        elif callee.startswith("llvm.vector.reduce.smax."):
                            acc = z3.If(acc >= lk, acc, lk)
                        elif callee.startswith("llvm.vector.reduce.smin."):
                            acc = z3.If(acc <= lk, acc, lk)
                        elif callee.startswith("llvm.vector.reduce.umax."):
                            acc = z3.If(z3.UGE(acc, lk), acc, lk)
                        elif callee.startswith("llvm.vector.reduce.umin."):
                            acc = z3.If(z3.ULE(acc, lk), acc, lk)
                        else:
                            raise _IRParseError(f"Unsupported vector reduction '@{callee}'")
                    return acc, cur_mem

                if callee.startswith("llvm.abs.") and len(parsed_args) >= 1:
                    x = parsed_args[0]
                    return z3.If(x < z3.BitVecVal(0, ret_b), -x, x), cur_mem
                if callee.startswith("llvm.smax.") and len(parsed_args) == 2:
                    a, b = parsed_args
                    return z3.If(a >= b, a, b), cur_mem
                if callee.startswith("llvm.smin.") and len(parsed_args) == 2:
                    a, b = parsed_args
                    return z3.If(a <= b, a, b), cur_mem
                if callee.startswith("llvm.umax.") and len(parsed_args) == 2:
                    a, b = parsed_args
                    return z3.If(z3.UGE(a, b), a, b), cur_mem
                if callee.startswith("llvm.umin.") and len(parsed_args) == 2:
                    a, b = parsed_args
                    return z3.If(z3.ULE(a, b), a, b), cur_mem
                if callee.startswith("llvm.fshl.") and len(parsed_args) == 3:
                    a, b, c = parsed_args
                    amt = z3.ZeroExt(ret_b, z3.URem(c, z3.BitVecVal(ret_b, ret_b)))
                    wide = z3.Concat(a, b) << amt
                    return z3.Extract(2 * ret_b - 1, ret_b, wide), cur_mem
                if callee.startswith("llvm.fshr.") and len(parsed_args) == 3:
                    a, b, c = parsed_args
                    amt = z3.ZeroExt(ret_b, z3.URem(c, z3.BitVecVal(ret_b, ret_b)))
                    wide = z3.LShR(z3.Concat(a, b), amt)
                    return z3.Extract(ret_b - 1, 0, wide), cur_mem
                if callee.startswith("llvm.bswap.") and len(parsed_args) == 1 and ret_b % 8 == 0:
                    x = parsed_args[0]
                    nbytes = ret_b // 8
                    if nbytes == 1:
                        return x, cur_mem
                    slices = [z3.Extract(8 * (k + 1) - 1, 8 * k, x) for k in range(nbytes)]
                    return z3.Concat(*slices), cur_mem
                if callee.startswith("llvm.bitreverse.") and len(parsed_args) == 1:
                    x = parsed_args[0]
                    if ret_b == 1:
                        return x, cur_mem
                    bits_list = [z3.Extract(k, k, x) for k in range(ret_b)]
                    return z3.Concat(*bits_list), cur_mem
                if callee.startswith(("llvm.sadd.sat.", "llvm.ssub.sat.")) and len(parsed_args) == 2:
                    a, b = parsed_args
                    ext_a = z3.SignExt(1, a)
                    ext_b = z3.SignExt(1, b)
                    ext_res = ext_a + ext_b if "sadd" in callee else ext_a - ext_b
                    max_s = z3.BitVecVal((1 << (ret_b - 1)) - 1, ret_b + 1)
                    min_s = z3.BitVecVal(-(1 << (ret_b - 1)), ret_b + 1)
                    clamped = z3.If(ext_res > max_s, max_s, z3.If(ext_res < min_s, min_s, ext_res))
                    return z3.Extract(ret_b - 1, 0, clamped), cur_mem
                if callee.startswith(("llvm.uadd.sat.", "llvm.usub.sat.")) and len(parsed_args) == 2:
                    a, b = parsed_args
                    ext_a = z3.ZeroExt(1, a)
                    ext_b = z3.ZeroExt(1, b)
                    if "uadd" in callee:
                        ext_res = ext_a + ext_b
                        max_u = z3.BitVecVal((1 << ret_b) - 1, ret_b + 1)
                        clamped = z3.If(z3.UGT(ext_res, max_u), max_u, ext_res)
                    else:
                        ext_res = ext_a - ext_b
                        clamped = z3.If(z3.ULT(ext_a, ext_b), z3.BitVecVal(0, ret_b + 1), ext_res)
                    return z3.Extract(ret_b - 1, 0, clamped), cur_mem

                if callee.startswith(("llvm.fmuladd.", "llvm.fma.")) and len(parsed_args) == 3 and ret_b in (32, 64):
                    fsort = z3.FPSort(8, 24) if ret_b == 32 else z3.FPSort(11, 53)
                    rm = z3.RNE()
                    a_fp = z3.fpBVToFP(parsed_args[0], fsort)
                    b_fp = z3.fpBVToFP(parsed_args[1], fsort)
                    c_fp = z3.fpBVToFP(parsed_args[2], fsort)
                    res_fp = z3.fpFMA(rm, a_fp, b_fp, c_fp) if callee.startswith("llvm.fma.") else z3.fpAdd(rm, z3.fpMul(rm, a_fp, b_fp), c_fp)
                    return z3.fpToIEEEBV(res_fp), cur_mem

                if callee.startswith("llvm.fabs.") and len(parsed_args) >= 1 and ret_b in (32, 64):
                    fsort = z3.FPSort(8, 24) if ret_b == 32 else z3.FPSort(11, 53)
                    return z3.fpToIEEEBV(z3.fpAbs(z3.fpBVToFP(parsed_args[0], fsort))), cur_mem

                # Intra-module non-intrinsic helper function call inlining (max depth 3)
                sib = _resolve_sibling(callee)
                if sib is not None and inline_depth < 3 and len(parsed_args) == len(sib.params):
                    inline_call_counter += 1
                    sub_ret, sub_mem, sub_assump, sub_exc, sub_acc = cls._ir_to_z3_with_mem_ex(
                        sib,
                        parsed_args,
                        cur_mem,
                        prefix=f"{prefix}_inl_{inline_call_counter}",
                        max_unroll=max_unroll,
                        stack_base=stack_base + inline_call_counter * 0x100000,
                        sibling_fns=sibling_fns,
                        inline_depth=inline_depth + 1,
                        allow_void=False,
                    )
                    assumptions.extend([z3.Implies(pc, a) for a in sub_assump])
                    exceeded_pcs.extend([z3.And(pc, e) for e in sub_exc])
                    mem_accesses.extend(sub_acc)
                    next_mem = sub_mem if z3.is_true(pc) else bind_mem_proxy(z3.If(pc, sub_mem, cur_mem), "inline")
                    mem_origin[id(next_mem)] = ("write", (cur_mem, None, pc, None, 0))
                    return sub_ret, next_mem

                raise _IRParseError(f"Unsupported call to '@{callee}'")

            raise _IRParseError(f"Unsupported LLVM IR instruction: {rhs_s}")

        for lbl in topo_order:
            blk = fn_unrolled.blocks[lbl]
            if lbl == fn_unrolled.entry_label:
                pc = block_pc[lbl]
                cur_mem = start_mem
            else:
                inc_conds: List[Any] = []
                inc_mems: List[Tuple[Any, Any]] = []
                for p_lbl in preds[lbl]:
                    conds = edge_pc.get((p_lbl, lbl), [])
                    if not conds:
                        continue
                    e_cond = conds[0] if len(conds) == 1 else z3.Or(*conds)
                    e_cond_s = z3.simplify(e_cond)
                    if z3.is_false(e_cond_s):
                        continue
                    inc_conds.append(e_cond_s)
                    if p_lbl in mem_out:
                        inc_mems.append((e_cond_s, mem_out[p_lbl]))

                if not inc_conds:
                    pc = z3.BoolVal(False)
                    block_pc[lbl] = pc
                elif len(inc_conds) == 1:
                    pc = inc_conds[0]
                    block_pc[lbl] = pc
                else:
                    pc = z3.simplify(z3.Or(*inc_conds))
                    block_pc[lbl] = pc

                if not inc_mems:
                    cur_mem = start_mem
                elif len(inc_mems) == 1 or all(m is inc_mems[0][1] for _, m in inc_mems):
                    cur_mem = inc_mems[0][1]
                else:
                    merged_mem = inc_mems[-1][1]
                    for e_cond_s, m_expr in reversed(inc_mems[:-1]):
                        if not (m_expr is merged_mem):
                            merged_mem = z3.If(e_cond_s, m_expr, merged_mem)
                    cur_mem = bind_mem_proxy(merged_mem, f"phi_{lbl}")
                    mem_origin[id(cur_mem)] = ("phi", inc_mems)

            if z3.is_false(pc):
                mem_out[lbl] = cur_mem
                continue

            if lbl in exceeded_blocks:
                exceeded_pcs.append(pc)
                mem_out[lbl] = cur_mem
                continue

            # Evaluate phi nodes first, then remaining instructions
            phi_instrs: List[Tuple[Optional[str], str]] = []
            body_instrs: List[Tuple[Optional[str], str]] = []
            for reg, rhs in blk.instructions:
                if rhs.startswith("phi ") or rhs.startswith("phi\t"):
                    phi_instrs.append((reg, rhs))
                else:
                    body_instrs.append((reg, rhs))

            for reg, rhs in phi_instrs:
                if not reg:
                    raise _IRParseError(f"phi instruction missing destination register in '{lbl}'")
                m_phi = re.match(r"^phi\b(?:\s+[a-z]+)*\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+(.+)$", _strip_paren_attrs(rhs))
                if not m_phi:
                    raise _IRParseError(f"Malformed phi instruction: {rhs}")
                parsed_pt = _parse_type_bits(m_phi.group(1))
                if parsed_pt is None:
                    raise _IRParseError(f"Unsupported phi type in: {rhs}")
                bits = parsed_pt[0]
                is_fp_phi = _parse_fp_bits(m_phi.group(1)) is not None
                pairs = re.findall(r"\[\s*([^,\]]+?)\s*,\s*(%[^\s\]]+)\s*\]", m_phi.group(2))
                valid_entries: List[Tuple[Any, Any]] = []
                for raw_val, raw_pred in pairs:
                    p_lbl = _normalize_label(raw_pred)
                    if (p_lbl, lbl) not in edge_pc:
                        continue
                    conds = edge_pc[(p_lbl, lbl)]
                    e_cond = z3.simplify(conds[0] if len(conds) == 1 else z3.Or(*conds))
                    if z3.is_false(e_cond):
                        continue
                    val_expr = resolve_operand(raw_val, bits, expect_fp=is_fp_phi)
                    valid_entries.append((e_cond, val_expr))
                if not valid_entries:
                    raise _IRParseError(f"No reachable incoming edge for phi {reg} in '{lbl}'")
                phi_expr = valid_entries[-1][1]
                for e_cond, v_expr in reversed(valid_entries[:-1]):
                    phi_expr = z3.If(e_cond, v_expr, phi_expr)
                env[reg] = phi_expr

            for reg, rhs in body_instrs:
                val, cur_mem = eval_instruction(rhs, pc, cur_mem)
                if reg is not None and val is not None:
                    env[reg] = val

            mem_out[lbl] = cur_mem

            term_kind, edges = cls._parse_terminator_edges(blk)
            if term_kind == "ret":
                if allow_void and blk.terminator.strip() == "ret void":
                    returns.append((pc, z3.BitVecVal(0, 1)))
                else:
                    m_ret = re.match(r"^ret\s+(<\s*\d+\s+x\s+(?:i\d+|float|double)\s*>|i\d+|ptr|float|double)\s+(.+)$", blk.terminator.strip())
                    if not m_ret:
                        raise _IRParseError(f"Malformed ret in '{lbl}': {blk.terminator}")
                    parsed_rt = _parse_type_bits(m_ret.group(1))
                    if parsed_rt is None or parsed_rt[0] != fn_unrolled.ret_bits:
                        raise _IRParseError(f"Return bitwidth mismatch in '{lbl}'")
                    rval = resolve_operand(
                        m_ret.group(2),
                        parsed_rt[0],
                        expect_fp=_parse_fp_bits(m_ret.group(1)) is not None,
                    )
                    returns.append((pc, rval))
            elif term_kind == "unreachable":
                continue
            else:
                for tgt, spec in edges:
                    kind_s = spec[0]
                    if kind_s == "always":
                        cond = pc
                    elif kind_s == "true":
                        c_bv = resolve_operand(spec[1], 1)
                        cond = z3.simplify(z3.And(pc, c_bv == z3.BitVecVal(1, 1)))
                    elif kind_s == "false":
                        c_bv = resolve_operand(spec[1], 1)
                        cond = z3.simplify(z3.And(pc, c_bv == z3.BitVecVal(0, 1)))
                    elif kind_s == "eq":
                        sw_bits = _parse_int_width(spec[1])
                        if sw_bits is None:
                            raise _IRParseError(f"Unsupported switch type {spec[1]}")
                        sw_bv = resolve_operand(spec[2], sw_bits)
                        c_bv = resolve_operand(spec[3], sw_bits)
                        cond = z3.simplify(z3.And(pc, sw_bv == c_bv))
                    elif kind_s == "default":
                        sw_bits = _parse_int_width(spec[1])
                        if sw_bits is None:
                            raise _IRParseError(f"Unsupported switch type {spec[1]}")
                        sw_bv = resolve_operand(spec[2], sw_bits)
                        neqs = [sw_bv != resolve_operand(cv, sw_bits) for cv in spec[3]]
                        cond = z3.simplify(z3.And(pc, *neqs) if neqs else pc)
                    else:
                        raise _IRParseError(f"Unknown edge spec {spec}")
                    if not z3.is_false(cond):
                        edge_pc.setdefault((lbl, tgt), []).append(cond)

        if not returns:
            if allow_void and fn_unrolled.ret_bits is None:
                final_mem = mem_out.get(topo_order[-1], start_mem) if topo_order else start_mem
                return None, final_mem, assumptions, exceeded_pcs, mem_accesses
            raise _IRParseError(f"Function @{fn_unrolled.raw_name} has no reachable return instruction")

        ret_expr = returns[-1][1]
        for r_pc, r_val in reversed(returns[:-1]):
            ret_expr = z3.If(r_pc, r_val, ret_expr)
        final_mem = mem_out.get(topo_order[-1], start_mem) if topo_order else start_mem
        return ret_expr, final_mem, assumptions, exceeded_pcs, mem_accesses

    @_DualMethod
    def prove_ir_equivalence(
        self,
        base_ir: str,
        cand_ir: str,
        func_name: Optional[str] = None,
        timeout_ms: int = 3000,
        max_unroll: int = 16,
        fp_tolerance: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Prove semantic equivalence directly between two LLVM IR modules (`lang='llvm_ir'`)."""
        res = self.prove_cpp_equivalence(
            base_code=base_ir,
            cand_code=cand_ir,
            lang="llvm_ir",
            func_name=func_name,
            timeout_ms=timeout_ms,
            max_unroll=max_unroll,
            fp_tolerance=fp_tolerance,
        )
        res["equivalent"] = res.get("status") == "PROVED"
        return res

    @_DualMethod
    def prove_cpp_equivalence(
        self,
        base_code: str,
        cand_code: str,
        lang: str = "cpp",
        func_name: Optional[str] = None,
        timeout_ms: int = 3000,
        max_unroll: int = 16,
        opt_level: str = "-O1",
        fp_tolerance: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Compile `base_code` and `cand_code` via Clang to LLVM IR and prove
        functional equivalence via Z3 BitVec + Array SMT solving (with bounded
        loop unrolling up to `max_unroll`).

        Returns:
            {
                "status": "PROVED" | "COUNTEREXAMPLE" | "INCONCLUSIVE",
                "counterexample": Optional[Dict[str, Any]],
                "func_name": str,
                "base_ir": str,
                "cand_ir": str,
                "detail": str,
            }
        """
        if not HAS_Z3:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": func_name or "",
                "base_ir": "",
                "cand_ir": "",
                "detail": "z3-solver is not installed in this Python environment.",
            }

        ok_base, base_ir, err_base = self.compile_to_ir(base_code, lang=lang, opt_level=opt_level)
        if not ok_base:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": func_name or "",
                "base_ir": base_ir,
                "cand_ir": "",
                "detail": f"Base compilation failed: {err_base}",
            }

        ok_cand, cand_ir, err_cand = self.compile_to_ir(cand_code, lang=lang, opt_level=opt_level)
        if not ok_cand:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": func_name or "",
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": f"Candidate compilation failed: {err_cand}",
            }

        try:
            base_funcs = self.parse_ir_functions(base_ir)
            cand_funcs = self.parse_ir_functions(cand_ir)
            base_fn, cand_fn = self._select_function_pair(base_funcs, cand_funcs, func_name)
        except _IRParseError as exc:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": func_name or "",
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": f"LLVM IR parse error: {exc}",
            }

        resolved_name = func_name or base_fn.demangled_name or base_fn.raw_name

        if len(base_fn.params) != len(cand_fn.params):
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": resolved_name,
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": f"Signature parameter count mismatch: {len(base_fn.params)} vs {len(cand_fn.params)}",
            }

        for idx, (bp, cp) in enumerate(zip(base_fn.params, cand_fn.params)):
            if bp.bits != cp.bits or bp.is_ptr != cp.is_ptr:
                return {
                    "status": "INCONCLUSIVE",
                    "counterexample": None,
                    "func_name": resolved_name,
                    "base_ir": base_ir,
                    "cand_ir": cand_ir,
                    "detail": f"Parameter {idx} type mismatch: i{bp.bits}(ptr={bp.is_ptr}) vs i{cp.bits}(ptr={cp.is_ptr})",
                }

        if base_fn.ret_bits != cand_fn.ret_bits:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": resolved_name,
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": f"Return bitwidth mismatch: i{base_fn.ret_bits} vs i{cand_fn.ret_bits}",
            }

        ir_key = hashlib.sha256(
            f"{base_ir}\n===\n{cand_ir}\n==={resolved_name}|{max_unroll}|{fp_tolerance}".encode("utf-8")
        ).hexdigest()
        with _LLVM_Z3_CACHE_LOCK:
            ir_hit = _LLVM_Z3_CACHE.get(ir_key)
            if ir_hit is not None:
                _LLVM_Z3_CACHE.move_to_end(ir_key)
                return dict(ir_hit)

        with _Z3_MAIN_CTX_LOCK:
            out_res = self._prove_ir_with_z3_unlocked(
                base_code=base_code,
                base_ir=base_ir,
                cand_ir=cand_ir,
                base_funcs=base_funcs,
                cand_funcs=cand_funcs,
                base_fn=base_fn,
                cand_fn=cand_fn,
                resolved_name=resolved_name,
                timeout_ms=timeout_ms,
                max_unroll=max_unroll,
                fp_tolerance=fp_tolerance,
            )
        with _LLVM_Z3_CACHE_LOCK:
            _LLVM_Z3_CACHE[ir_key] = dict(out_res)
            if len(_LLVM_Z3_CACHE) > _LLVM_Z3_CACHE_MAX:
                _LLVM_Z3_CACHE.popitem(last=False)
        return out_res

    def _prove_ir_with_z3_unlocked(
        self,
        *,
        base_code: str,
        base_ir: str,
        cand_ir: str,
        base_funcs: List[_IRFunction],
        cand_funcs: List[_IRFunction],
        base_fn: _IRFunction,
        cand_fn: _IRFunction,
        resolved_name: str,
        timeout_ms: int,
        max_unroll: int,
        fp_tolerance: Optional[float],
    ) -> Dict[str, Any]:
        param_details = self._extract_source_param_details(base_code, resolved_name)
        sym_params: List[Any] = []
        param_names: List[str] = []
        param_unsigned: List[bool] = []
        param_elem_bits: List[int] = []
        for idx, bp in enumerate(base_fn.params):
            if idx < len(param_details):
                pname, is_uns, _, ebits = param_details[idx]
            else:
                pname = bp.name.lstrip("%") if not bp.name.lstrip("%").isdigit() else f"arg{idx}"
                is_uns = bp.bits == 1
                ebits = 32
            sym_params.append(z3.BitVec(f"arg_{idx}_{pname}", bp.bits))
            param_names.append(pname)
            param_unsigned.append(is_uns)
            param_elem_bits.append(ebits)

        init_mem = z3.Array("mem_init", z3.BitVecSort(64), z3.BitVecSort(8))

        base_siblings: Dict[str, _IRFunction] = {}
        for fn in base_funcs:
            base_siblings[fn.raw_name] = fn
            base_siblings[fn.raw_name.strip('"')] = fn
            base_siblings[fn.demangled_name] = fn
        cand_siblings: Dict[str, _IRFunction] = {}
        for fn in cand_funcs:
            cand_siblings[fn.raw_name] = fn
            cand_siblings[fn.raw_name.strip('"')] = fn
            cand_siblings[fn.demangled_name] = fn

        try:
            base_expr, _, base_assumptions, base_exceeded, base_accesses = self._ir_to_z3_with_mem_ex(
                base_fn,
                sym_params,
                init_mem,
                prefix="base",
                max_unroll=max_unroll,
                stack_base=0x7FFF000000000000,
                sibling_fns=base_siblings,
            )
            cand_expr, _, cand_assumptions, cand_exceeded, cand_accesses = self._ir_to_z3_with_mem_ex(
                cand_fn,
                sym_params,
                init_mem,
                prefix="cand",
                max_unroll=max_unroll,
                stack_base=0x7FFF100000000000,
                sibling_fns=cand_siblings,
            )
        except _IRParseError as exc:
            return {
                "status": "INCONCLUSIVE",
                "counterexample": None,
                "func_name": resolved_name,
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": f"LLVM->Z3 translation unsupported: {exc}",
            }

        all_assumptions = base_assumptions + cand_assumptions
        for bp, sym_v in zip(base_fn.params, sym_params):
            if getattr(bp, "is_fp", False):
                fsort = z3.FPSort(8, 24) if bp.bits == 32 else z3.FPSort(11, 53)
                fpv = z3.fpBVToFP(sym_v, fsort)
                all_assumptions.append(z3.Not(z3.fpIsNaN(fpv)))
                all_assumptions.append(z3.Not(z3.fpIsInf(fpv)))
                if fp_tolerance is not None:
                    all_assumptions.append(z3.fpLEQ(z3.fpAbs(fpv), z3.FPVal(1.0e5, fsort)))
        all_exceeded = base_exceeded + cand_exceeded
        any_exceeded = z3.Or(*all_exceeded) if all_exceeded else None

        solver = z3.Solver()
        solver.set("timeout", int(timeout_ms))
        for assumption in all_assumptions:
            solver.add(assumption)
        if any_exceeded is not None:
            solver.add(z3.Not(any_exceeded))
        if getattr(base_fn, "ret_is_fp", False) and base_fn.ret_bits in (32, 64):
            rsort = z3.FPSort(8, 24) if base_fn.ret_bits == 32 else z3.FPSort(11, 53)
            bfp = z3.fpBVToFP(base_expr, rsort)
            cfp = z3.fpBVToFP(cand_expr, rsort)
            if fp_tolerance is not None:
                solver.add(z3.Or(
                    z3.fpIsNaN(bfp),
                    z3.fpIsNaN(cfp),
                    z3.fpGT(z3.fpAbs(z3.fpSub(z3.RNE(), bfp, cfp)), z3.FPVal(float(fp_tolerance), rsort)),
                ))
            else:
                solver.add(z3.Not(z3.fpEQ(bfp, cfp)))
        else:
            solver.add(base_expr != cand_expr)

        res = solver.check()
        if res == z3.sat:
            model = solver.model()
            cex: Dict[str, Any] = {}
            all_accesses = base_accesses + cand_accesses
            for pname, sym_v, is_uns, bp, ebits in zip(
                param_names, sym_params, param_unsigned, base_fn.params, param_elem_bits
            ):
                if not bp.is_ptr:
                    ev = model.eval(sym_v, model_completion=True)
                    if getattr(bp, "is_fp", False) and bp.bits in (32, 64):
                        import struct as _struct

                        raw_u = ev.as_long()
                        fmt = "!f" if bp.bits == 32 else "!d"
                        ufmt = "!I" if bp.bits == 32 else "!Q"
                        cex[pname] = float(_struct.unpack(fmt, _struct.pack(ufmt, raw_u))[0])
                    else:
                        cex[pname] = int(ev.as_long() if is_uns else ev.as_signed_long())
                else:
                    base_addr = model.eval(sym_v, model_completion=True).as_long()
                    offsets: List[int] = []
                    acc_widths: List[int] = []
                    for acc_bv, acc_bits in all_accesses:
                        acc_addr = model.eval(acc_bv, model_completion=True).as_long()
                        off = acc_addr - base_addr
                        if 0 <= off < 4096:
                            offsets.append(off)
                            acc_widths.append(acc_bits)
                    stride_bits = acc_widths[0] if acc_widths else ebits
                    stride_bytes = max(1, stride_bits // 8)
                    max_off = max(offsets) if offsets else 0
                    num_elems = min(64, (max_off // stride_bytes) + 1)
                    elems: List[int] = []
                    for k in range(num_elems):
                        elem_addr = base_addr + k * stride_bytes
                        if stride_bytes == 1:
                            elem_expr = z3.Select(init_mem, z3.BitVecVal(elem_addr, 64))
                        else:
                            elem_expr = z3.Concat(*[
                                z3.Select(init_mem, z3.BitVecVal(elem_addr + b, 64))
                                for b in range(stride_bytes - 1, -1, -1)
                            ])
                        ev_elem = model.eval(elem_expr, model_completion=True)
                        elems.append(int(ev_elem.as_long() if is_uns else ev_elem.as_signed_long()))
                    cex[pname] = elems
            base_out = model.eval(base_expr, model_completion=True).as_signed_long()
            cand_out = model.eval(cand_expr, model_completion=True).as_signed_long()
            return {
                "status": "COUNTEREXAMPLE",
                "counterexample": cex,
                "func_name": resolved_name,
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": (
                    f"Counterexample found for @{base_fn.raw_name} vs @{cand_fn.raw_name}: "
                    f"inputs={cex}, base_ret={base_out}, cand_ret={cand_out}"
                ),
            }

        if res == z3.unsat:
            if any_exceeded is not None:
                bound_solver = z3.Solver()
                bound_solver.set("timeout", int(timeout_ms))
                for assumption in all_assumptions:
                    bound_solver.add(assumption)
                bound_solver.add(any_exceeded)
                bres = bound_solver.check()
                if bres != z3.unsat:
                    return {
                        "status": "INCONCLUSIVE",
                        "counterexample": None,
                        "func_name": resolved_name,
                        "base_ir": base_ir,
                        "cand_ir": cand_ir,
                        "detail": f"Loop bound exceeded max_unroll={max_unroll} (check={bres})",
                    }
            return {
                "status": "PROVED",
                "counterexample": None,
                "func_name": resolved_name,
                "base_ir": base_ir,
                "cand_ir": cand_ir,
                "detail": (
                    f"Alive2-style LLVM IR -> Z3 BitVec/Array equivalence PROVED for "
                    f"@{base_fn.raw_name} vs @{cand_fn.raw_name} ({len(sym_params)} args, max_unroll={max_unroll})."
                ),
            }

        return {
            "status": "INCONCLUSIVE",
            "counterexample": None,
            "func_name": resolved_name,
            "base_ir": base_ir,
            "cand_ir": cand_ir,
            "detail": f"Z3 returned {res} (timeout={timeout_ms}ms)",
        }


if __name__ == "__main__":
    import json

    prover = LLVMZ3Prover()
    print(f"[llvm_z3_prover] clang++={prover.clang_path}")
    assert prover.clang_path, "clang++ binary must be resolved"

    # 1. Bitwise equivalence with conditional: (x * 8) ^ 5 vs (x << 3) ^ 5
    cpp_base = """
    int transform(int x) {
        if (x > 10) {
            return (x * 8) ^ 5;
        }
        return x + 1;
    }
    """
    cpp_cand_equiv = """
    int transform(int x) {
        if (x > 10) {
            return (x << 3) ^ 5;
        }
        return x + 1;
    }
    """
    res_equiv = prover.prove_cpp_equivalence(cpp_base, cpp_cand_equiv, lang="cpp", func_name="transform")
    print("[TEST 1 - EQUIVALENCE]", res_equiv["status"], "|", res_equiv["detail"])
    assert res_equiv["status"] == "PROVED", f"Expected PROVED, got {res_equiv}"
    assert "define" in res_equiv["base_ir"] and "define" in res_equiv["cand_ir"]

    # 2. Subtle bug: (x << 2) ^ 5 instead of (x << 3) ^ 5
    cpp_cand_bug = """
    int transform(int x) {
        if (x > 10) {
            return (x << 2) ^ 5;
        }
        return x + 1;
    }
    """
    res_bug = prover.prove_cpp_equivalence(cpp_base, cpp_cand_bug, lang="cpp", func_name="transform")
    print("[TEST 2 - COUNTEREXAMPLE]", res_bug["status"], "| cex=", res_bug["counterexample"], "|", res_bug["detail"])
    assert res_bug["status"] == "COUNTEREXAMPLE", f"Expected COUNTEREXAMPLE, got {res_bug}"
    assert isinstance(res_bug["counterexample"], dict) and isinstance(res_bug["counterexample"].get("x"), int)
    x_witness = res_bug["counterexample"]["x"]
    assert x_witness > 10 and ((x_witness * 8) ^ 5) != ((x_witness << 2) ^ 5)

    # 3. Multi-block CFG (br i1 + phi + sdiv) with safe non-zero divisor handling
    cpp_phi_base = """
    int safe_div_mix(int a, int b) {
        if (b == 0) {
            return a + 7;
        }
        return (a / b) + (a * 2);
    }
    """
    cpp_phi_cand = """
    int safe_div_mix(int a, int b) {
        if (b != 0) {
            return (a / b) + (a << 1);
        }
        return a + 7;
    }
    """
    res_phi = prover.prove_cpp_equivalence(cpp_phi_base, cpp_phi_cand, lang="cpp", func_name="safe_div_mix")
    print("[TEST 3 - MULTI-BLOCK PHI+SDIV]", res_phi["status"], "|", res_phi["detail"])
    assert res_phi["status"] == "PROVED", f"Expected PROVED for phi+sdiv, got {res_phi}"

    # 4. Unguarded division-by-zero avoidance check (must NOT report b=0 spurious counterexample)
    cpp_div_base = "int raw_div(int a, int b) { return (a / b) + (b * 4); }"
    cpp_div_cand = "int raw_div(int a, int b) { return (a / b) + (b << 2); }"
    res_div = prover.prove_cpp_equivalence(cpp_div_base, cpp_div_cand, lang="cpp", func_name="raw_div")
    print("[TEST 4 - UNGUARDED SDIV]", res_div["status"], "|", res_div["detail"])
    assert res_div["status"] == "PROVED", f"Expected PROVED for unguarded div, got {res_div}"

    # 5. Lean4TheoremProver honesty check
    ure_root = r"F:\AetherMind_Universal_Reasoning_Engine"
    if ure_root not in sys.path:
        sys.path.insert(0, ure_root)
    from verifier.lean4_prover import Lean4TheoremProver

    lean_prover = Lean4TheoremProver()
    lean_rec = lean_prover.formalize_conjecture(
        theorem_name="add_comm_check",
        premises=["n : Nat", "m : Nat"],
        conclusion="n + m = m + n",
        tactics=["omega"],
    )
    print(
        "[TEST 5 - LEAN4 HONESTY]",
        json.dumps(
            {
                "verified": lean_rec["verified"],
                "backend": lean_rec["backend"],
                "syntax_check_only": lean_rec["syntax_check_only"],
            }
        ),
    )
    if shutil.which("lean") is None and shutil.which("lake") is None:
        assert lean_rec["verified"] is False, "Must NOT claim verified=True when lean is missing"
        assert lean_rec["backend"] == "lean_binary_missing"
        assert lean_rec["syntax_check_only"] is True

    # 6. Bounded Loop C++ Equivalence vs Off-By-One Bug (tested at both -O1 and -O0 CFG unrolling)
    cpp_loop_base = """
    int bounded_sum(int x) {
        int s = 0;
        for (int i = 0; i < 8; ++i) {
            s += x + i;
        }
        return s;
    }
    """
    cpp_loop_equiv = """
    int bounded_sum(int x) {
        return 8 * x + 28;
    }
    """
    cpp_loop_bug = """
    int bounded_sum(int x) {
        return 8 * x + 27;
    }
    """
    res_loop_o1 = prover.prove_cpp_equivalence(
        cpp_loop_base, cpp_loop_equiv, lang="cpp", func_name="bounded_sum", max_unroll=16
    )
    print("[TEST 6a - BOUNDED LOOP O1 EQUIV]", res_loop_o1["status"], "|", res_loop_o1["detail"])
    assert res_loop_o1["status"] == "PROVED", f"Expected PROVED, got {res_loop_o1}"

    res_loop_o0 = prover.prove_cpp_equivalence(
        cpp_loop_base, cpp_loop_equiv, lang="cpp", func_name="bounded_sum", max_unroll=16, opt_level="-O0"
    )
    print("[TEST 6b - BOUNDED LOOP O0 UNROLL EQUIV]", res_loop_o0["status"], "|", res_loop_o0["detail"])
    assert res_loop_o0["status"] == "PROVED", f"Expected PROVED at -O0, got {res_loop_o0}"

    res_loop_bug = prover.prove_cpp_equivalence(
        cpp_loop_base, cpp_loop_bug, lang="cpp", func_name="bounded_sum", max_unroll=16, opt_level="-O0"
    )
    print("[TEST 6c - BOUNDED LOOP OFF-BY-ONE BUG]", res_loop_bug["status"], "| cex=", res_loop_bug["counterexample"], "|", res_loop_bug["detail"])
    assert res_loop_bug["status"] == "COUNTEREXAMPLE", f"Expected COUNTEREXAMPLE, got {res_loop_bug}"
    assert isinstance(res_loop_bug["counterexample"], dict) and isinstance(res_loop_bug["counterexample"].get("x"), int)

    # 7. Symbolic Array GEP + Load + Loop Equivalence vs Wrong-Index Bug
    cpp_arr_base = """
    int sum4(const int* a) {
        int s = 0;
        for (int i = 0; i < 4; ++i) {
            s += a[i];
        }
        return s;
    }
    """
    cpp_arr_equiv = """
    int sum4(const int* a) {
        return a[0] + a[1] + a[2] + a[3];
    }
    """
    cpp_arr_bug = """
    int sum4(const int* a) {
        return a[0] + a[1] + a[2] + a[2];
    }
    """
    res_arr_equiv = prover.prove_cpp_equivalence(
        cpp_arr_base, cpp_arr_equiv, lang="cpp", func_name="sum4", max_unroll=16
    )
    print("[TEST 7a - SYMBOLIC ARRAY LOOP EQUIV]", res_arr_equiv["status"], "|", res_arr_equiv["detail"])
    assert res_arr_equiv["status"] == "PROVED", f"Expected PROVED for sum4, got {res_arr_equiv}"

    res_arr_bug = prover.prove_cpp_equivalence(
        cpp_arr_base, cpp_arr_bug, lang="cpp", func_name="sum4", max_unroll=16
    )
    print("[TEST 7b - SYMBOLIC ARRAY WRONG-INDEX BUG]", res_arr_bug["status"], "| cex=", res_arr_bug["counterexample"], "|", res_arr_bug["detail"])
    assert res_arr_bug["status"] == "COUNTEREXAMPLE", f"Expected COUNTEREXAMPLE for sum4 bug, got {res_arr_bug}"
    arr_cex = res_arr_bug["counterexample"].get("a")
    assert isinstance(arr_cex, list) and len(arr_cex) == 4 and arr_cex[3] != arr_cex[2], (
        f"Expected 4 concrete array elements with a[3] != a[2], got {res_arr_bug['counterexample']}"
    )

    print("ALL LLVM-Z3 v2 (LOOP UNROLL + SYMBOLIC ARRAY) & LEAN4 HONESTY TESTS PASSED (EXIT 0)")
