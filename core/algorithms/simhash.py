import hashlib
import re
import struct
from functools import lru_cache
from typing import List, Dict, Set, Tuple

# Precompiled: same semantics as re.sub(r'[^\w\s]', '', ...) but skips the
# per-call pattern lookup in the re module cache.
_RE_NON_WORD = re.compile(r"[^\w\s]")

# --- 64-bit fast path -------------------------------------------------------
# The classic implementation walks 64 bit positions for *every* feature
# (23 features x 64 iterations ~= 1500 Python iterations per message, measured
# 270 us/message on CJK text). The same fingerprint is computed below with one
# pass over the features:
#    v[i] = sum(weight * (+1 if bit i of hash else -1))
#         = 2 * sum(weight over hashes with bit i) - total_weight
# so bit i is set iff lane_i(raw) > total_weight, where raw accumulates
# 2*weight per set bit. Lanes are packed into a single big int (64 lanes x
# 32 bit) and the hash bits are spread into lanes with byte lookup tables, so
# one feature costs 8 big-int adds instead of a 64-iteration inner loop.
_LANE_BITS = 32
_LANE_MASK = (1 << _LANE_BITS) - 1
_LANE_COUNT = 64
_PACKED_BYTES = _LANE_COUNT * _LANE_BITS // 8


def _build_expand_tables():
    tables = []
    for byte_index in range(8):
        table = []
        for value in range(256):
            packed = 0
            for bit in range(8):
                if (value >> bit) & 1:
                    packed |= 1 << ((byte_index * 8 + bit) * _LANE_BITS)
            table.append(packed)
        tables.append(tuple(table))
    return tuple(tables)


_EXPAND = _build_expand_tables()
_UNPACK_LANES = struct.Struct("<%dI" % _LANE_COUNT).unpack


@lru_cache(maxsize=1 << 14)
def _md5_low64(source: str) -> int:
    """低 64 位 md5（纯函数，词表重复率很高，缓存直接命中）"""
    return int.from_bytes(hashlib.md5(source.encode("utf-8")).digest()[8:16], "big")


@lru_cache(maxsize=1 << 13)
def _packed_lane_sum(source: str) -> int:
    """令牌 → 打包好的 2*权重阶梯（缓存后一个特征只要一次大整数加法）"""
    h = _md5_low64(source)
    t0, t1, t2, t3, t4, t5, t6, t7 = _EXPAND
    return 2 * (
        t0[h & 255]
        + t1[(h >> 8) & 255]
        + t2[(h >> 16) & 255]
        + t3[(h >> 24) & 255]
        + t4[(h >> 32) & 255]
        + t5[(h >> 40) & 255]
        + t6[(h >> 48) & 255]
        + t7[(h >> 56) & 255]
    )


class SimHash:
    """
    SimHash 算法实现 (纯 Python)
    用于文本相似度检测。
    """

    def __init__(self, f: int = 64):
        """
        Args:
            f: 指纹位数，通常为 64
        """
        self.f = f

    def build_fingerprint(self, text: str) -> int:
        """从文本生成 SimHash 指纹"""
        if not text:
            return 0

        # 1. 分词与权重复现 (这里使用简单的 n-gram 或分词)
        features = self._extract_features(text)
        if not features:
            return 0
        if self.f == _LANE_COUNT:
            return self._build_fingerprint64(features)

        # 2. 累加权重位 (非 64 位的兜底实现)
        v = [0] * self.f
        for feature, weight in features.items():
            h = self._hash(feature)
            for i in range(self.f):
                if (h >> i) & 1:
                    v[i] += weight
                else:
                    v[i] -= weight

        # 3. 降维
        fingerprint = 0
        for i in range(self.f):
            if v[i] > 0:
                fingerprint |= (1 << i)

        return fingerprint

    def _build_fingerprint64(self, features: dict) -> int:
        """64 位快路径：所有特征一次过，位向量打包进一个大整数"""
        raw = 0
        total = 0
        for feature, weight in features.items():
            packed = _packed_lane_sum(feature)
            raw += packed if weight == 1 else weight * packed
            total += weight

        lanes = _UNPACK_LANES(raw.to_bytes(_PACKED_BYTES, "little"))
        fingerprint = 0
        for i, lane in enumerate(lanes):
            if lane > total:
                fingerprint |= 1 << i
        return fingerprint

    def _hash(self, source: str) -> int:
        """将特征字符串映射为 f 位整数"""
        if source == "":
            return 0
        if self.f == 64:
            # low 64 bit of int(hexdigest, 16) == the last 8 digest bytes
            return _md5_low64(source)
        digest = hashlib.md5(source.encode("utf-8")).digest()
        return int(digest.hex(), 16) & ((1 << self.f) - 1)

    def _extract_features(self, text: str) -> dict:
        """提取特征及其权重"""
        # 移除非字母数字字符
        tokens = _RE_NON_WORD.sub("", text.lower()).split()
        if not tokens:
            return {}

        # 使用 1-gram 和 2-gram 结合以提高短文本稳定性
        features: dict = {}
        get = features.get
        # 1-grams
        for token in tokens:
            features[token] = get(token, 0) + 1
        # 2-grams
        prev = tokens[0]
        for token in tokens[1:]:
            gram = prev + " " + token
            features[gram] = get(gram, 0) + 1
            prev = token

        return features

    @staticmethod
    def hamming_distance(f1: int, f2: int) -> int:
        """计算两个指纹之间的汉明距离"""
        x = f1 ^ f2
        return x.bit_count() if hasattr(int, "bit_count") else _popcount(x)

    def similarity(self, f1: int, f2: int) -> float:
        """计算相似度 (基于汉明距离)"""
        dist = self.hamming_distance(f1, f2)
        return 1.0 - (dist / self.f)


def _popcount(x: int) -> int:
    dist = 0
    while x:
        dist += 1
        x &= x - 1
    return dist


class SimHashIndex:
    """
    SimHash 索引优化
    使用分段搜索法加速海明距离匹配 (64位分为4段)
    """

    def __init__(self, k: int = 3, f: int = 64):
        """
        Args:
            k: 最大容忍海明距离 (默认 3 为高度相似)
            f: 指纹位数
        """
        self.k = k
        self.f = f
        self.bucket_size = k + 1
        self.buckets: List[Dict[int, Set[Tuple[str, int]]]] = [{} for _ in range(self.bucket_size)]

    def _get_keys(self, val: int) -> List[int]:
        """将指纹分为 k+1 段作为搜索键"""
        keys = []
        bits_per_segment = self.f // self.bucket_size
        mask = (1 << bits_per_segment) - 1
        for i in range(self.bucket_size):
            shift = i * bits_per_segment
            keys.append((val >> shift) & mask)
        return keys

    def add(self, obj_id: str, val: int) -> None:
        """添加指纹到索引"""
        keys = self._get_keys(val)
        for i, key in enumerate(keys):
            if key not in self.buckets[i]:
                self.buckets[i][key] = set()
            self.buckets[i][key].add((obj_id, val))

    def search(self, val: int) -> List[str]:
        """搜索相似的内容"""
        keys = self._get_keys(val)
        candidates = set()
        for i, key in enumerate(keys):
            if key in self.buckets[i]:
                candidates.update(self.buckets[i][key])

        results = []
        for obj_id, other_val in candidates:
            dist = SimHash.hamming_distance(val, other_val)
            if dist <= self.k:
                results.append(obj_id)
        return results

    def remove(self, obj_id: str, val: int) -> None:
        """从索引中移除"""
        keys = self._get_keys(val)
        for i, key in enumerate(keys):
            if key in self.buckets[i]:
                self.buckets[i][key].discard((obj_id, val))
                if not self.buckets[i][key]:
                    del self.buckets[i][key]


_DEFAULT_SIMHASH = SimHash(64)


# Helper function for backward compatibility and ease of use
def compute_simhash(text: str, f: int = 64) -> int:
    """计算 SimHash 指纹 (快捷函数)"""
    if f == _LANE_COUNT:
        return _DEFAULT_SIMHASH.build_fingerprint(text)
    return SimHash(f).build_fingerprint(text)
