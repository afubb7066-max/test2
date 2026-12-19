# -*- coding: utf-8 -*-
"""Small, Range-friendly GGUF metadata reader.

GGUF stores its metadata before tensor data.  We only need the header and
metadata key/value pairs, so a downloader can fetch a bounded prefix instead
of downloading a multi-gigabyte model just to estimate its KV cache.

The three values used for the KV estimate are ``n_layer``, ``n_head_kv`` and
``head_dim``.  Common GGUF writer names are accepted as aliases as well:
``llm.block_count``, ``attention.head_count_kv`` and
``attention.key_length``/``attention.value_length``.
"""

from __future__ import annotations

import struct
from typing import Callable

GB = 1024 ** 3
DEFAULT_RANGE_BYTES = 64 * 1024
MAX_METADATA_RANGE_BYTES = 4 * 1024 * 1024


class GGUFError(ValueError):
    """The GGUF prefix is invalid or does not contain usable metadata."""


class GGUFIncomplete(GGUFError):
    """More bytes are needed to finish the current metadata value."""


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.pos + count > len(self.data):
            raise GGUFIncomplete("truncated GGUF metadata")
        out = self.data[self.pos:self.pos + count]
        self.pos += count
        return out

    def unpack(self, fmt: str):
        size = struct.calcsize(fmt)
        return struct.unpack(fmt, self.take(size))[0]

    def u8(self) -> int:
        return self.unpack("<B")

    def u32(self) -> int:
        return self.unpack("<I")

    def u64(self) -> int:
        return self.unpack("<Q")

    def string(self) -> str:
        length = self.u64()
        # A corrupt length must not cause a huge allocation or a long loop.
        if length > len(self.data):
            raise GGUFIncomplete("GGUF string extends beyond the fetched prefix")
        raw = self.take(int(length))
        return raw.rstrip(b"\x00").decode("utf-8", errors="replace")


# GGUF metadata value type IDs from the GGUF specification.
_SCALARS = {
    0: "<B",       # uint8
    1: "<b",       # int8
    2: "<H",       # uint16
    3: "<h",       # int16
    4: "<I",       # uint32
    5: "<i",       # int32
    6: "<f",       # float32
    10: "<Q",      # uint64
    11: "<q",      # int64
    12: "<d",      # float64
}


def _read_value(reader: _Reader, value_type: int):
    if value_type == 7:                 # bool
        return bool(reader.u8())
    if value_type == 8:                 # string
        return reader.string()
    if value_type == 9:                 # array
        element_type = reader.u32()
        count = reader.u64()
        if count > 10_000_000:
            raise GGUFError("unreasonable GGUF array length")
        return [_read_value(reader, element_type) for _ in range(int(count))]
    if value_type in _SCALARS:
        return reader.unpack(_SCALARS[value_type])
    raise GGUFError("unknown GGUF metadata value type %s" % value_type)


def _number(values: dict, names: tuple, default: int = 0) -> int:
    """Read an exact key, then a matching hierarchical GGUF key suffix."""
    for name in names:
        if name not in values:
            continue
        value = values[name]
        if value is None or isinstance(value, (list, dict)):
            continue
        try:
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            continue
    for name in names:
        suffix = name if name.startswith(".") else "." + name
        for key in sorted(values):
            if not key.endswith(suffix):
                continue
            value = values[key]
            if value is None or isinstance(value, (list, dict)):
                continue
            try:
                return max(0, int(value))
            except (TypeError, ValueError, OverflowError):
                continue
    return default


def _kv_dtype_bytes(values: dict) -> int:
    value = values.get("kv_cache_dtype", values.get("llm.kv_cache_dtype", ""))
    text = str(value).lower()
    if "32" in text or "float32" in text:
        return 4
    if "8" in text and "16" not in text:
        return 1
    # llama.cpp's usual KV cache is FP16.  Keeping this explicit is safer than
    # guessing from the quantized weight dtype (Q4 weights do not imply Q4 KV).
    return 2


def _normalize(values: dict, version: int, tensor_count: int) -> dict:
    n_layer = _number(values, (
        "n_layer", "llm.block_count", "llm.n_layer", "block_count"))
    n_head_kv = _number(values, (
        "n_head_kv", "attention.head_count_kv", "llm.attention.head_count_kv"))
    if not n_head_kv:
        # MHA files sometimes omit head_count_kv; head_count is then the safe
        # conventional fallback.  GQA files normally provide the explicit key.
        n_head_kv = _number(values, ("attention.head_count", "n_head"))
    head_dim_k = _number(values, (
        "head_dim", "attention.key_length", "rope.dimension_count"))
    head_dim_v = _number(values, (
        "head_dim", "attention.value_length", "llm.attention.value_length",
        "attention.key_length"), default=head_dim_k)
    head_dim = head_dim_k or head_dim_v
    context = _number(values, (
        "context_tokens", "context_length", "n_ctx"))
    expert_count = _number(values, (
        "expert_count", "moe.expert_count"))
    expert_used = _number(values, (
        "expert_used_count", "moe.expert_used_count"))
    architecture = str(values.get("general.architecture", "")).lower()
    moe = expert_count > 0 or "moe" in architecture
    return {
        "version": version,
        "tensor_count": tensor_count,
        "n_layer": n_layer,
        "n_head_kv": n_head_kv,
        "head_dim": head_dim,
        "head_dim_k": head_dim_k,
        "head_dim_v": head_dim_v,
        "context_tokens": context,
        "expert_count": expert_count,
        "expert_used_count": expert_used,
        "moe": moe,
        "kv_dtype_bytes": _kv_dtype_bytes(values),
        "metadata": values,
    }


def parse_gguf_metadata(data: bytes) -> dict:
    """Parse a GGUF header/metadata prefix.

    ``GGUFIncomplete`` is raised when the prefix ends in the middle of a
    value; :func:`read_gguf_metadata` uses that signal to issue a larger Range
    request.  Tensor descriptors and tensor data are deliberately not read.
    """
    reader = _Reader(data)
    if reader.take(4) != b"GGUF":
        raise GGUFError("not a GGUF file (bad magic)")
    version = reader.u32()
    if version not in (1, 2, 3):
        raise GGUFError("unsupported GGUF version %s" % version)
    tensor_count = reader.u64()
    metadata_count = reader.u64()
    if metadata_count > 1_000_000:
        raise GGUFError("unreasonable GGUF metadata count")
    values = {}
    for _ in range(int(metadata_count)):
        key = reader.string()
        value_type = reader.u32()
        values[key] = _read_value(reader, value_type)
    return _normalize(values, version, tensor_count)


def kv_bytes_per_token(info: dict | None, dtype_bytes: int | None = None) -> int:
    """Return bytes for one token of K+V cache for all layers.

    Each layer has one K and one V tensor.  With separate key/value dimensions
    the formula is ``layers * kv_heads * (dim_k + dim_v) * dtype_bytes``.
    """
    if not info:
        return 0
    layers = int(info.get("n_layer", 0) or 0)
    heads = int(info.get("n_head_kv", 0) or 0)
    dim_k = int(info.get("head_dim_k", 0) or info.get("head_dim", 0) or 0)
    dim_v = int(info.get("head_dim_v", 0) or info.get("head_dim", 0) or 0)
    if min(layers, heads, dim_k, dim_v) <= 0:
        return 0
    dtype = int(dtype_bytes or info.get("kv_dtype_bytes", 2) or 2)
    return max(0, layers * heads * (dim_k + dim_v) * dtype)


def read_gguf_metadata(read_range: Callable[[int, int], bytes],
                       file_size: int | None = None,
                       initial_bytes: int = DEFAULT_RANGE_BYTES,
                       max_bytes: int = MAX_METADATA_RANGE_BYTES) -> dict:
    """Read only the GGUF prefix, growing the Range window if necessary.

    ``read_range(start, end)`` must return at most ``end-start+1`` bytes.  A
    server that ignores Range should reject the request; silently downloading
    a whole model here would defeat the purpose of this reader.
    """
    if file_size is not None and file_size <= 0:
        raise GGUFError("empty GGUF file")
    limit = max(1, int(max_bytes))
    requested = max(1, int(initial_bytes))
    if file_size is not None:
        requested = min(requested, int(file_size))
    requested = min(requested, limit)
    while True:
        data = read_range(0, requested - 1)
        if not data:
            raise GGUFError("empty response to GGUF Range request")
        try:
            return parse_gguf_metadata(data)
        except GGUFIncomplete as exc:
            # A short response means EOF or a broken server, not a reason to
            # keep asking for the same bytes with a larger range.
            if len(data) < requested or requested >= limit:
                raise GGUFError("GGUF metadata is incomplete") from exc
            next_size = min(limit, requested * 2)
            if file_size is not None:
                next_size = min(next_size, int(file_size))
            if next_size <= requested:
                raise GGUFError("GGUF metadata is incomplete") from exc
            requested = next_size


def attach_gguf_metadata(groups: list, client, repo_id: str,
                         repo_type: str = "model", revision: str = "main",
                         proxy: str = "") -> list:
    """Attach best-effort KV/MoE metadata to model GGUF groups.

    Metadata failure is non-fatal: repository listing and downloading still
    work, and the fit module can use its legacy fallback with an explicit
    source marker.  Only base-model/other GGUF groups are sampled; mmproj,
    LoRA and auxiliary draft/calibration files do not get a model KV cache.
    """
    for group in groups:
        kind = group.get("kind", "other")
        label = str(group.get("base_label", group.get("label", "")))
        if kind not in ("quant", "other") or label.lower().startswith("lora"):
            continue
        candidates = [f for f in group.get("files", [])
                      if str(f.get("path", "")).lower().endswith(".gguf")]
        if not candidates:
            continue
        # Every shard of a GGUF model carries the same header/metadata.  Use
        # the lexically first shard and never fetch tensor payload bytes.
        spec = sorted(candidates, key=lambda f: f.get("path", ""))[0]
        path = spec.get("path", "")
        size = int(spec.get("size", 0) or 0)
        if size <= 0:
            continue

        def read_range(start: int, end: int, _path=path):
            return client.read_range(
                repo_id, _path, repo_type=repo_type, revision=revision,
                start=start, end=end, proxy=proxy)

        try:
            info = read_gguf_metadata(read_range, file_size=size)
            per_token = kv_bytes_per_token(info)
            if per_token <= 0:
                raise GGUFError("GGUF metadata lacks KV dimensions")
        except Exception as exc:
            group["gguf_metadata_error"] = str(exc)[:300]
            continue
        group["gguf_metadata"] = info
        group["kv_bytes_per_token"] = per_token
        group["kv_estimate_source"] = "gguf"
        group["moe"] = bool(info.get("moe"))
    return groups
