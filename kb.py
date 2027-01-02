#!/usr/bin/env python3
"""kb —— 轻量 llmwiki 混合检索内核（单文件、零必需依赖）。

raw 目录即事实源；索引与协议全部外置；查询即自动增量同步；支持自动向上定位库根
与会话级目录作用域。默认 feature-hashing 向量 + BM25 + RRF(k=60)，可选
sentence-transformers 语义向量。

常用命令：
  kb init <root>                     首次：外部建索引 + 生成协议，raw 内零新增
  kb ask <任意目录> "问题"             自动定位库根与作用域，混合检索带出处
  kb ask . "问题" --json              Agent 结构化调用
  kb topics <root>                   查看主题目录树
  kb lint <root>                     只读体检（分级）
  kb watch <root>                    可选常驻监听
  kb doctor [root]                   环境自检
  kb install                         安装为全局 kb 命令
"""

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
from array import array
from collections import Counter, defaultdict
from datetime import date, datetime

VERSION = "0.3.2"
DEFAULT_EXTS = (".md", ".markdown", ".txt", ".text")
DEFAULT_ST_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章：{q}"
HASH_DIM = 1024
MAX_CHUNK_CHARS = 1000
RRF_K = 60
HASH_VEC_WEIGHT = 0.3
# st 后端 hybrid 拒答门槛：词面覆盖率弱且 vec top1 余弦低于此值才拒答。
# bge-small-zh 余弦分布压缩（实测无关 0.28~0.58 / 相关 0.62~0.84），0.30 太低会漏放无关查询。
ST_REFUSE_COS = 0.58
# v0.3.0 自适应检索：查询侧停用词（只清洗查询分词，不动索引、不动守门标定）
QUERY_STOP_WORDS = ("我的", "我们", "你们", "请问", "一下", "麻烦", "是多少", "多少",
                    "什么", "怎么", "怎样", "怎么样", "哪些", "哪个", "为什么",
                    "如何", "是不是", "有没有", "是否", "应该", "可以", "需要",
                    "告诉我", "帮我", "查一下")
QUERY_STOP_CHARS = set("的吗呢吧啊嘛呀哦哟")
_QUERY_STOP_RE = re.compile("|".join(re.escape(w) for w in
                                     sorted(QUERY_STOP_WORDS, key=len, reverse=True)))
MAX_HITS_PER_PATH = 2        # 同一文档最多占据 top-k 的块数，防单文档霸榜挤掉其他文档
CHAMPION_MIN_OTHER_RANK = 8  # 冠军保护：另一路排名 ≥ 此值（或未进池）视为“看不见”
AUTO_SEM_CONF = 0.60         # auto 模式语义置信线：vec top1 余弦低于此值时语义降权
QUERY_LOG_FILE = "query_log.jsonl"
# 自适应同步：文件数超过此值时，自动改用 stat(mtime_ns+size) 预筛，只对候选文件算 sha256
AUTO_META_FILES = 2000
TOPIC_BOOST = 1.6
SKIP_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__", ".llmwiki"}
VALID_STATUS = {"active", "draft", "deprecated"}
VALID_TYPES = {"stable", "log", "reference", "index", "inbox"}
SKIP_FILES = {"AGENTS.md", "CLAUDE.md", "GEMINI.md"}
AGENTS_ENTRY_MARK = "# 文档库协议（指针"
AGENTS_ENTRY = """# 文档库协议（指针，勿手改）

本目录是 llmwiki 知识库（raw 事实源），检索与问答前先读协议：

```bash
kb protocol .                 # 打印协议全文（写作规范 + 问答协议 + 防幻觉规则）
kb locate . --json            # 查看库根、索引目录、protocol 路径与作用域
kb ask . "问题" --status active --json   # 统一检索入口，按 hits 片段作答并标注出处
# 首次使用无需 init：库根含 .obsidian/.git/本指针时，ask 会自动建库（--no-auto-init 可关）
```

协议全文在独立索引目录（见 `kb locate . --json` 的 `protocol` 字段），本文件只是发现入口。
raw 目录只读：不要直接改写文档，只输出修改建议由人 review 后入库。
"""

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")


# ------------------------------------------------------------------ front matter

def parse_front_matter(text):
    """解析 YAML 子集 front matter，返回 (meta, body, body_start_line_1based)。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, 1
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end is None:
        return {}, text, 1

    meta = {}
    i = 1
    while i < end:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val == "":
            items = []
            j = i + 1
            while j < end and re.match(r"^\s*-\s+(.+)$", lines[j]):
                items.append(_scalar(lines[j].strip()[2:].strip()))
                j += 1
            if items:
                meta[key] = items
                i = j
                continue
            meta[key] = ""
            i += 1
        elif val.startswith("[") and val.endswith("]"):
            meta[key] = [_scalar(x) for x in val[1:-1].split(",") if x.strip()]
        else:
            meta[key] = _scalar(val)
        i += 1
    return meta, "\n".join(lines[end + 1:]), end + 2


def _scalar(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


# ------------------------------------------------------------------ 分块

def topic_path(rel):
    """由相对路径推导主题链：项目管理/架构/ADR.md → 项目管理 › 架构"""
    return " › ".join(rel.split("/")[:-1])


def chunk_markdown(rel_path, body, start_line, meta):
    """按标题层级切块，代码块不打断；过长段落按空行再拆；行号严格对齐原文件。"""
    lines = body.splitlines()
    sections = []
    heading_stack = {}
    in_fence = False
    cur = None

    for idx, line in enumerate(lines):
        lineno = start_line + idx
        if FENCE_RE.match(line):
            in_fence = not in_fence
        hm = HEADING_RE.match(line) if not in_fence else None
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            heading_stack = {k: v for k, v in heading_stack.items() if k < level}
            heading_stack[level] = title
            if cur:
                cur["end"] = lineno - 1
                sections.append(cur)
            cur = {"start": lineno, "end": lineno,
                   "heading": " › ".join(heading_stack[k] for k in sorted(heading_stack)),
                   "lines": [line]}
        else:
            if cur is None:
                cur = {"start": lineno, "end": lineno, "heading": "", "lines": []}
            cur["lines"].append(line)
            cur["end"] = lineno
    if cur:
        sections.append(cur)

    chunks = []
    for sec in sections:
        for sub in _split_long_lines(sec["lines"], sec["start"], MAX_CHUNK_CHARS):
            text = "\n".join(sub[1]).strip()
            if not text or (len(sub[1]) == 1 and HEADING_RE.match(sub[1][0])):
                continue
            chunks.append(_make_chunk(rel_path, sub[0], sub[2], sec["heading"], text, meta))
    return chunks


def chunk_plain(rel_path, body, start_line, meta):
    chunks = []
    for sub in _split_long_lines(body.splitlines(), start_line, MAX_CHUNK_CHARS):
        text = "\n".join(sub[1]).strip()
        if text:
            chunks.append(_make_chunk(rel_path, sub[0], sub[2], "", text, meta))
    return chunks


def chunk_fingerprint(chunk):
    """对向量编码输入 search_text 取内容指纹，作为块 ID 与向量缓存键的一部分。"""
    return hashlib.sha256(search_text(chunk).encode("utf-8")).hexdigest()[:12]


def _make_chunk(rel_path, line_start, line_end, heading_path, text, meta):
    chunk = {
        "path": rel_path,
        "line_start": line_start,
        "line_end": line_end,
        "heading_path": heading_path,
        "topic_path": topic_path(rel_path),
        "meta": meta,
        "text": text,
    }
    chunk["id"] = f"{rel_path}#{line_start}#{chunk_fingerprint(chunk)}"
    return chunk


def _split_long_lines(lines, start_line, limit):
    paragraphs, buf, buf_start = [], [], None
    for idx, line in enumerate(lines):
        lineno = start_line + idx
        if not line.strip():
            if buf:
                paragraphs.append((buf_start, buf, lineno - 1))
                buf, buf_start = [], None
        else:
            if buf_start is None:
                buf_start = lineno
            buf.append(line)
    if buf:
        paragraphs.append((buf_start, buf, start_line + len(lines) - 1))

    out = []
    for p_start, p_lines, p_end in paragraphs:
        cur, cur_start, cur_chars = [], p_start, 0
        for idx, line in enumerate(p_lines):
            lineno = p_start + idx
            size = len(line) + 1
            if cur and cur_chars + size > limit:
                out.append((cur_start, cur, lineno - 1))
                cur, cur_start, cur_chars = [], lineno, 0
            cur.append(line)
            cur_chars += size
        if cur:
            out.append((cur_start, cur, p_end))
    return out


def search_text(chunk):
    # 文件名（去扩展名的基名）作为主题信号参与索引与指纹：
    # 大部分文档的文件名就是主题（如《硕士毕业论文-附录(图册)》），
    # 正文不含该词时（图册类/图片为主文档）也能被「按名检索」命中。
    base = os.path.splitext(os.path.basename(chunk.get("path", "")))[0]
    head = chunk["heading_path"] + "\n" if chunk["heading_path"] else ""
    topic = chunk["topic_path"] + "\n" if chunk["topic_path"] else ""
    return topic + base + "\n" + head + chunk["text"]


# ------------------------------------------------------------------ 分词与向量

def tokenize(text):
    """中英混合分词：英文/数字词 + 中文 bigram（单字兜底）。"""
    t = text.lower()
    tokens = re.findall(r"[a-z0-9_]+", t)
    for m in re.finditer(r"[\u4e00-\u9fff]+", t):
        s = m.group()
        if len(s) == 1:
            tokens.append(s)
        else:
            tokens.extend(s[i:i + 2] for i in range(len(s) - 1))
    return tokens


_ID_TOKEN_RE = re.compile(r"[a-z0-9_]*\d[a-z0-9_]*")


def query_tokens(query):
    """查询侧清洗：去掉口语冗词（我的/多少/怎么办…），只影响 BM25 查询分词；
    索引分词与守门（仍用 tokenize(query) 原始分词）不受影响。清洗后为空则回退原始分词。"""
    raw = tokenize(query)
    q = _QUERY_STOP_RE.sub(" ", query)
    q = "".join(ch for ch in q if ch not in QUERY_STOP_CHARS)
    toks = tokenize(q) if q.strip() else []
    return toks or raw


def classify_query(query, lex, n_chunks):
    """问题预分析（策略层的“选择”依据）：按类型给两路召回定权。
    含编号/型号词，或词表内 token 以罕见词面为主 → 偏 BM25；词表内 token 以常见词为主
    或查询词根本不在词表（多为口语改写）→ 偏语义；其余均衡。
    词表外 bigram（跨字噪声，df=0）不参与罕见比——它们对 BM25 无贡献，不是词面意图的证据。"""
    toks = query_tokens(query)
    id_toks = [t for t in toks if _ID_TOKEN_RE.fullmatch(t) and len(t) >= 2]
    if id_toks:
        return 1.0, 0.35, f"含编号/型号词（{id_toks[0]}），偏词面"
    matched = [t for t in toks if lex["postings"].get(t)]
    if matched:
        rare_df = max(3, n_chunks // 1000)
        rare = [t for t in matched if len(lex["postings"][t]) <= rare_df]
        ratio = len(rare) / len(matched)
        if ratio >= 0.7:
            return 1.0, 0.35, "罕见词面锚点（精确术语查询），偏词面"
        if len(toks) >= 4 and ratio <= 0.3:
            return 0.45, 1.0, "常见词组合（口语/概念型），偏语义"
    elif toks:
        return 0.45, 1.0, "查询词不在词表（口语改写），偏语义"
    return 0.75, 0.75, "均衡融合"


def hash_embedding(text, dim=HASH_DIM):
    """确定性 feature-hashing 向量：零模型、零依赖，提供词面语义近似。"""
    vec = [0.0] * dim
    for tok, cnt in Counter(tokenize(text)).items():
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "big")
        sign = 1.0 if (h >> 63) & 1 else -1.0
        vec[h % dim] += sign * (1.0 + math.log(cnt))
    return _normalize(vec)


def _normalize(vec):
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm else list(vec)


def algo_version():
    """向量编码算法指纹：显式常量 + 固定探针编码结果。

    tokenize / hash_embedding / search_text / HASH_DIM 等任一变更都会改变探针输出，
    使旧 vec.json 自动失效，无需手工 build --reindex。
    """
    probe = {"path": "探针文档.md", "heading_path": "探针 › 标题",
             "topic_path": "主题 › 子主题",
             "text": "代理 SSO 认证 hybrid retrieval 高风险事件 24 小时"}
    vec = hash_embedding(search_text(probe))
    raw = "|".join([f"dim={HASH_DIM}", f"boost={TOPIC_BOOST}", f"rrf={RRF_K}",
                    ",".join(f"{x:.9f}" for x in vec)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


_ST_CACHE = {}


def _model_cached(name):
    """HF 本地缓存中是否已有该模型的快照（有则离线加载，跳过联网校验）。"""
    hf_home = os.environ.get("HF_HOME") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or "~/.cache", "huggingface")
    snap = os.path.join(os.path.expanduser(hf_home), "hub",
                        "models--" + name.replace("/", "--"), "snapshots")
    return os.path.isdir(snap) and bool(os.listdir(snap))


def _prefer_offline(name):
    """模型已缓存时先设离线环境变量，再触发任何 sentence-transformers 导入。
    必须在首次 import 前调用（huggingface_hub 的离线开关在导入期固化）。"""
    if name and _model_cached(name):
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


def load_st_model(name):
    if name not in _ST_CACHE:
        _prefer_offline(name)
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise RuntimeError("未安装 sentence-transformers；请 pip install sentence-transformers，"
                               "或检索时用 --mode lex 仅词面查询（ask 无 --backend 参数）")
        _ST_CACHE[name] = SentenceTransformer(name)
    return _ST_CACHE[name]


def resolve_backend(wanted):
    if wanted == "hash":
        return "hash", None
    if wanted == "st":
        return "st", os.environ.get("KB_EMB_MODEL", DEFAULT_ST_MODEL)
    try:
        _prefer_offline(os.environ.get("KB_EMB_MODEL", DEFAULT_ST_MODEL))
        import sentence_transformers  # noqa: F401
        return "st", os.environ.get("KB_EMB_MODEL", DEFAULT_ST_MODEL)
    except ImportError:
        return "hash", None


def encode_texts(texts, backend, model, is_query=False):
    if backend == "hash":
        return [hash_embedding(t) for t in texts]
    m = load_st_model(model)
    if is_query:
        tpl = os.environ.get("KB_QUERY_INSTRUCTION", DEFAULT_QUERY_INSTRUCTION)
        if tpl and tpl.lower() != "none" and "{q}" in tpl:
            texts = [tpl.format(q=t) for t in texts]
    raw = m.encode(texts, normalize_embeddings=True, show_progress_bar=False)
    return [_normalize([float(x) for x in v]) for v in raw]


class _QueryVecBox:
    """两阶段检索：后台线程预加载语义模型并编码查询向量，与词面检索并行。

    模型加载（约 2~3s）是 auto/hybrid 模式的延迟大头；先起线程再跑 BM25，
    词面先行结果即可在等待语义前输出。
    """

    def __init__(self):
        self.ev = threading.Event()
        self.qvec = None
        self.err = None

    def start(self, index, query):
        def work():
            try:
                self.qvec = encode_texts([query], index["backend"], index["model"],
                                         is_query=True)[0]
            except BaseException as e:  # 未装 sentence-transformers 等 → 走降级路径
                self.err = str(e)
            self.ev.set()

        threading.Thread(target=work, daemon=True).start()

    def wait(self):
        self.ev.wait()
        return self.qvec


# ------------------------------------------------------------------ 路径、定位与锁

def index_root():
    return os.environ.get("KB_INDEX_ROOT") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or "~/.cache", "llmwiki")


def index_base(root, explicit=None):
    """索引根目录：--index-dir > KB_INDEX_DIR > ~/.cache/llmwiki/<库名-指纹>。"""
    target = explicit or os.environ.get("KB_INDEX_DIR")
    if target:
        return os.path.abspath(os.path.expanduser(target))
    abs_root = os.path.abspath(root)
    digest = hashlib.sha256(abs_root.encode("utf-8")).hexdigest()[:10]
    name = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", os.path.basename(abs_root) or "kb")[:32]
    return os.path.join(os.path.expanduser(index_root()), f"{name}-{digest}")


def index_paths(root, explicit=None):
    d = index_base(root, explicit)
    return (d, os.path.join(d, "manifest.json"), os.path.join(d, "lex.json"),
            os.path.join(d, "vec.json"), os.path.join(d, "AGENTS.md"))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


# ------------------------------------------------------------------ 向量二进制存储
# 新格式：vec.json 只存元数据（backend/model/dim/algo/ids），浮点行走 vec.bin
# （array('f') float32 行，与 ids 顺序对齐）；旧格式为内联 "vectors" 字典，读取时兼容，
# 下次 build 自动迁移为二进制。

def vec_bin_path(v_path):
    return os.path.splitext(v_path)[0] + ".bin"


def vec_store_read(v_path):
    """返回 (meta, store)。store 为 ("dict", {id: vec})（旧格式）或
    ("bin", ids, array('f'))（新格式），不可用时为 None。"""
    meta = load_json(v_path, {})
    if not meta:
        return {}, None
    if "vectors" in meta:
        return meta, ("dict", meta["vectors"])
    ids = meta.get("ids") or []
    bp = vec_bin_path(v_path)
    dim = meta.get("dim") or 0
    if ids and dim and os.path.exists(bp):
        arr = array("f")
        with open(bp, "rb") as f:
            arr.fromfile(f, dim * len(ids))
        if len(arr) != dim * len(ids):
            return meta, None
        return meta, ("bin", ids, arr)
    return meta, None


def vec_store_write(v_path, backend, model, dim, algo, ids, get_vec):
    """按 ids 顺序写 float32 行到 vec.bin（原子替换），元数据写 vec.json。"""
    arr = array("f")
    for i in ids:
        arr.extend(get_vec(i))
    bp = vec_bin_path(v_path)
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    tmp = bp + ".tmp"
    with open(tmp, "wb") as f:
        arr.tofile(f)
    os.replace(tmp, bp)
    save_json(v_path, {"backend": backend, "model": model, "dim": dim,
                       "algo": algo, "ids": ids})


def vec_store_getter(store, dim):
    """把 store 统一成 get(id) -> 向量序列 | None。"""
    if not store:
        return lambda i: None
    if store[0] == "dict":
        return store[1].get
    _, ids, arr = store
    rows = {i: r for r, i in enumerate(ids)}
    mv = memoryview(arr)

    def get(i):
        r = rows.get(i)
        return mv[r * dim:(r + 1) * dim] if r is not None else None
    return get


def locate_root(cwd, explicit=None):
    """从 cwd 逐级向上找已 init 的库根，返回 (root, index_dir, manifest)。"""
    if explicit:
        base, m_path, _, _, _ = index_paths(cwd, explicit)
        m = load_json(m_path, None)
        return (m.get("root", os.path.abspath(cwd)) if m else None), base, m
    cur = os.path.abspath(os.path.expanduser(cwd))
    while True:
        base, m_path, _, _, _ = index_paths(cur)
        m = load_json(m_path, None)
        if m and m.get("root") == cur:
            return cur, base, m
        parent = os.path.dirname(cur)
        if parent == cur:
            return None, None, None
        cur = parent


def require_root(target, explicit=None):
    """解析入库根：若在子目录，自动向上定位；否则报错提示 init。"""
    given = os.path.abspath(os.path.expanduser(target))
    root, base, manifest = locate_root(given, explicit)
    if not root:
        die("未找到已初始化的文档库。请先在其顶层目录运行：kb.py init <顶层目录>")
    return root, base, manifest


@contextlib.contextmanager
def index_lock(base, timeout=30.0):
    """跨平台单写者文件锁（单文件 O_EXCL）；残留锁（进程已退出）自动回收。"""
    os.makedirs(base, exist_ok=True)
    lock = os.path.join(base, ".index.lock")
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            _reap_stale_lock(lock)
            if time.time() > deadline:
                raise RuntimeError("索引正被其他进程占用，请稍后重试")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def _reap_stale_lock(lock):
    try:
        with open(lock, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return
    except (OSError, ValueError):
        pass
    try:
        os.remove(lock)
    except OSError:
        pass


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


# ------------------------------------------------------------------ 扫描与 ingest

def scan_files(root, exts, follow_links=False):
    found, seen = [], set()
    root_real = os.path.realpath(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_links):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        if follow_links:
            real = os.path.realpath(dirpath)
            if real in seen and real != root_real:
                dirnames[:] = []
                continue
            seen.add(real)
        for fn in filenames:
            if fn.startswith(".") or fn in SKIP_FILES:
                continue
            if os.path.splitext(fn)[1].lower() in exts:
                found.append(os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/"))
    return sorted(found)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def do_build(root, ext_str, backend_wanted, reindex=False, explicit=None,
             follow_links=False, quiet=False, sync_mode=None):
    """增量构建核心：只重算变更文件，向量按块 ID 复用；无变更则不写盘。
    sync_mode：auto(按库规模自适应)|full(全量 sha256)|meta(先 stat 预筛, 仅候选算 sha256)。"""
    idx_dir, m_path, l_path, v_path, _ = index_paths(root, explicit)
    exts = tuple(e.strip().lower() for e in ext_str.split(",") if e.strip())
    t0 = time.time()

    with index_lock(idx_dir):
        old_manifest = load_json(m_path, None) or {}
        old_files = old_manifest.get("files", {})
        old_chunks = old_manifest.get("chunks", [])
        old_cfg = old_manifest.get("config", {})
        backend, model = resolve_backend(backend_wanted)
        if reindex:
            old_files, old_chunks = {}, {}
        req_mode = sync_mode or old_cfg.get("sync_mode", "auto")
        mode = req_mode if req_mode != "auto" else (
            "meta" if len(old_files) >= AUTO_META_FILES else "full")

        current = scan_files(root, exts, follow_links=follow_links)
        current_set = set(current)
        old_by_path = defaultdict(list)
        for c in old_chunks:
            old_by_path[c["path"]].append(c)   # 按路径归并一次，避免逐文件扫全量块表（O(N²)）
        new_files, chunks = {}, []
        reused = hashed = meta_dirty = 0
        for rel in current:
            full = os.path.join(root, rel)
            st = os.stat(full)
            prev = old_files.get(rel)
            same_exts = bool(prev) and prev.get("exts") == list(exts)
            same_meta = (mode == "meta" and same_exts
                         and prev.get("mtime_ns") == st.st_mtime_ns
                         and prev.get("size") == st.st_size)
            if same_meta:
                # stat 未变 → 直接复用，不读文件、不算 sha256
                new_files[rel] = prev
                chunks.extend(old_by_path.get(rel, ()))
                reused += 1
                continue
            digest = sha256_file(full)
            hashed += 1
            if prev and prev.get("sha256") == digest and same_exts:
                # 内容没变（可能只是 touch 过）→ 复用，但刷新 stat 记录以减少后续哈希
                if prev.get("mtime_ns") != st.st_mtime_ns or prev.get("size") != st.st_size:
                    meta_dirty += 1
                new_files[rel] = {**prev, "mtime_ns": st.st_mtime_ns, "size": st.st_size}
                chunks.extend(old_by_path.get(rel, ()))
                reused += 1
            else:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
                meta, body, start_line = parse_front_matter(text)
                ext = os.path.splitext(rel)[1].lower()
                file_chunks = (chunk_markdown if ext in (".md", ".markdown") else chunk_plain)(
                    rel, body, start_line, meta)
                new_files[rel] = {"sha256": digest, "exts": list(exts),
                                  "mtime_ns": st.st_mtime_ns, "size": st.st_size, "meta": meta}
                chunks.extend(file_chunks)

        algo = algo_version()
        old_vec_meta, old_store = vec_store_read(v_path)
        legacy_format = "vectors" in old_vec_meta
        consistent = (old_vec_meta.get("backend") == backend
                      and old_vec_meta.get("model") == model
                      and old_vec_meta.get("algo") == algo)
        if reindex or not consistent:
            old_store = None
        old_dim = old_vec_meta.get("dim") or 0

        old_get = vec_store_getter(old_store, old_dim)
        missing = [c for c in chunks if old_get(c["id"]) is None]
        new_vecs = {}
        if missing:
            dim = len(encode_texts(["维度探测"], backend, model)[0])
            if old_store and old_dim and old_dim != dim:
                old_store, missing = None, chunks  # 维度变化，全部重算
            for i in range(0, len(missing), 64):
                batch = missing[i:i + 64]
                vecs = encode_texts([search_text(c) for c in batch], backend, model)
                for c, v in zip(batch, vecs):
                    new_vecs[c["id"]] = v
        else:
            dim = old_dim or (HASH_DIM if backend == "hash" else 0)

        added = len(current_set - set(old_files))
        removed = len(set(old_files) - current_set)
        changed = len(current_set & set(old_files)) - reused
        cfg_changed = (old_cfg.get("follow_links", False) != follow_links)
        dirty = bool(reindex or added or removed or changed or missing or meta_dirty
                     or cfg_changed or legacy_format or not old_manifest)
        if dirty:
            lex = build_lex(chunks)
            save_json(m_path, {
                "version": 5,
                "updated": datetime.now().isoformat(timespec="seconds"),
                "root": root,
                "config": {"ext": ext_str, "backend": backend_wanted,
                           "follow_links": follow_links, "sync_mode": req_mode},
                "backend": backend, "model": model, "dim": dim,
                "files": new_files, "chunks": chunks,
            })
            save_json(l_path, lex)
            ids_out = [c["id"] for c in chunks]
            vec_store_write(v_path, backend, model, dim, algo, ids_out,
                            lambda i: new_vecs.get(i) if i in new_vecs else old_get(i))

    summary = {"files": len(current), "chunks": len(chunks), "added": added,
               "changed": changed, "removed": removed, "reused": reused,
               "hashed": hashed, "sync_mode": mode,
               "new_vecs": len(missing), "backend": backend, "model": model,
               "dirty": dirty, "index_dir": idx_dir, "seconds": time.time() - t0}
    if not quiet:
        print(f"build 完成：{len(current)} 文件（新增 {added} / 变更 {changed} / 删除 {removed} / 指纹复用 {reused}）")
        print(f"          {len(chunks)} 块 · 后端 {backend}{(' / ' + model) if model else ''} · 新算向量 {len(missing)} · {summary['seconds']:.2f}s")
        print(f"          索引目录 {idx_dir}")
    return summary


def sync_index(root, explicit=None, verbose=False, backend=None, ext=None,
               reindex=False, follow_links=None, sync_mode=None):
    """自动追平：沿用上次 build 的配置，仅对 sha256 变化的文件增量更新。"""
    _, m_path, _, _, _ = index_paths(root, explicit)
    old = load_json(m_path, None) or {}
    cfg = old.get("config", {})
    fl = follow_links if follow_links is not None else cfg.get("follow_links", False)
    summary = do_build(
        root,
        ext or cfg.get("ext", ",".join(DEFAULT_EXTS)),
        backend or cfg.get("backend", "auto"),
        reindex=reindex, explicit=explicit, follow_links=fl, quiet=True,
        sync_mode=sync_mode,
    )
    if verbose and summary["dirty"] and not reindex:
        print(f"自动同步[{summary['sync_mode']}]：{summary['added']} 新增 / {summary['changed']} 变更 / "
              f"{summary['removed']} 删除 · 哈希 {summary['hashed']} 文件 · 新算向量 {summary['new_vecs']} · "
              f"{summary.get('seconds', 0):.2f}s")
    return summary


def file_signature(root, exts, follow_links=False):
    sig = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_links):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if fn.startswith(".") or fn in SKIP_FILES:
                continue
            if os.path.splitext(fn)[1].lower() in exts:
                full = os.path.join(dirpath, fn)
                st = os.stat(full)
                sig[os.path.relpath(full, root).replace(os.sep, "/")] = (st.st_mtime_ns, st.st_size)
    return sig


def build_lex(chunks):
    postings = defaultdict(list)
    lengths = []
    for i, c in enumerate(chunks):
        toks = tokenize(search_text(c))
        topic_toks = set(tokenize(c.get("topic_path", "")))
        lengths.append(len(toks))
        counts = Counter(toks)
        # 目录主题词额外加权，体现「目录即主题分类」
        for tok in topic_toks:
            counts[tok] = counts.get(tok, 0) + max(1, int(round((TOPIC_BOOST - 1) * 3)))
        for tok, cnt in counts.items():
            postings[tok].append([i, cnt])
    return {"postings": dict(postings),
            "df": {k: len(v) for k, v in postings.items()},
            "lengths": lengths,
            "avgdl": (sum(lengths) / len(lengths)) if lengths else 0.0}


# ------------------------------------------------------------------ query

def bm25_rank(lex, tokens, allowed, topn):
    n = len(lex["lengths"])
    avgdl = lex["avgdl"] or 1.0
    k1, b = 1.5, 0.75
    scores = defaultdict(float)
    for tok in set(tokens):
        plist = lex["postings"].get(tok)
        if not plist:
            continue
        idf = math.log(1.0 + (n - len(plist) + 0.5) / (len(plist) + 0.5))
        for i, tf in plist:
            if i not in allowed:
                continue
            dl = lex["lengths"][i]
            scores[i] += idf * tf * (k1 + 1.0) / (tf + k1 * (1.0 - b + b * dl / avgdl))
    return sorted(((i, s) for i, s in scores.items() if s > 0), key=lambda x: -x[1])[:topn]


def vec_rank(vecs, qvec, allowed, topn):
    scores = []
    for i in allowed:
        v = vecs.get(i)
        if v is not None:
            scores.append((i, sum(a * b for a, b in zip(qvec, v))))
    return sorted(scores, key=lambda x: -x[1])[:topn]


def rrf_fuse(lex_ranked, vec_ranked, k=RRF_K, vec_weight=1.0):
    """RRF 融合；vec_weight<1 用于 hash 后端给噪声较大的语义分支降权（BM25 兜底）。"""
    scores = defaultdict(float)
    for rank, (i, _) in enumerate(lex_ranked, 1):
        scores[i] += 1.0 / (k + rank)
    for rank, (i, _) in enumerate(vec_ranked, 1):
        scores[i] += vec_weight / (k + rank)
    return sorted(scores.items(), key=lambda x: -x[1])


def adaptive_fuse(lex_ranked, vec_ranked, w_lex, w_vec, k=RRF_K):
    """加权 RRF + 冠军保护：某路第 1 名若另一路“看不见”（排名 ≥ CHAMPION_MIN_OTHER_RANK
    或未进池），补回被 RRF 平均化吃掉的领先优势，防单路强信号被平庸双命中反超。"""
    scores = defaultdict(float)
    for rank, (i, _) in enumerate(lex_ranked, 1):
        scores[i] += w_lex / (k + rank)
    for rank, (i, _) in enumerate(vec_ranked, 1):
        scores[i] += w_vec / (k + rank)
    lex_map = {i: r for r, (i, _) in enumerate(lex_ranked, 1)}
    vec_map = {i: r for r, (i, _) in enumerate(vec_ranked, 1)}
    if lex_ranked and w_lex >= 0.5 and vec_map.get(lex_ranked[0][0], k) >= CHAMPION_MIN_OTHER_RANK:
        scores[lex_ranked[0][0]] += 0.8 * w_lex / (k + 1)
    if vec_ranked and w_vec >= 0.5 and lex_map.get(vec_ranked[0][0], k) >= CHAMPION_MIN_OTHER_RANK:
        scores[vec_ranked[0][0]] += 0.8 * w_vec / (k + 1)
    return sorted(scores.items(), key=lambda x: -x[1])


# 策略层：检索能力的“搭配菜单”——同一批原语（bm25_rank / vec_rank / rrf_fuse /
# adaptive_fuse），按问题类型选择或组合；auto 为默认，由 classify_query 自动定权。
STRATEGIES = {
    "auto": "自适应（默认）：classify_query 预分析 → 加权 RRF + 冠军保护 + 限块",
    "hybrid": "等权 RRF 混合：两路兜底的经典行为",
    "lex": "纯 BM25 词面：编号/型号/代码/术语等精确 token 查询",
    "sem": "纯向量语义：口语描述/概念/同义改写查询",
}


def status_allowed(meta, wanted, strict=False):
    """默认 --status active 语义：排除 deprecated/draft，未标注视为有效。"""
    s = (meta.get("status") or "").lower()
    if not wanted:
        return True
    w = wanted.lower()
    if not strict and w == "active":
        return s not in ("deprecated", "draft")
    return s == w


def path_allowed(rel, prefix):
    if not prefix:
        return True
    p = prefix.strip().replace("\\", "/").strip("/")
    return not p or rel == p or rel.startswith(p + "/")


def as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def resolve_scope(root, given, args):
    if args.no_scope:
        return ""
    if args.path:
        return args.path
    if root != given and given.startswith(root + os.sep):
        return os.path.relpath(given, root).replace(os.sep, "/")
    return ""


def load_index(root, explicit=None):
    """把索引读进内存：manifest + lex + 向量访问器（vec.bin 经 memoryview 零拷贝）。"""
    _, m_path, l_path, v_path, _ = index_paths(root, explicit)
    manifest = load_json(m_path, None)
    if not manifest:
        return None
    lex = load_json(l_path, {})
    chunks = manifest["chunks"]
    vec_meta, store = vec_store_read(v_path)
    dim = vec_meta.get("dim") or 0
    get = vec_store_getter(store, dim)
    vecs = {i: get(c["id"]) for i, c in enumerate(chunks)}
    return {"manifest": manifest, "lex": lex, "chunks": chunks, "vecs": vecs,
            "backend": manifest.get("backend", "hash"), "model": manifest.get("model")}


def query_index(index, query, topk=5, status="active", strict_status=False,
                tag="", scope="", mode="auto", min_vec=None,
                vec_box=None, on_lex=None):
    """按策略（mode）对已加载索引执行一次检索，返回结构化结果（不含 version/root/synced）。"""
    chunks, lex, vecs = index["chunks"], index["lex"], index["vecs"]
    backend = index["backend"]

    allowed = set()
    for i, c in enumerate(chunks):
        meta = c.get("meta", {})
        if not status_allowed(meta, status, strict_status):
            continue
        if tag and tag not in as_list(meta.get("tags", [])):
            continue
        if not path_allowed(c["path"], scope):
            continue
        allowed.add(i)

    pool = max(topk * 4, 20)
    qtoks = query_tokens(query)  # BM25 用清洗后的查询词；守门仍用原始分词
    lex_ranked, vec_ranked = [], []
    if mode in ("hybrid", "lex", "auto"):
        lex_ranked = bm25_rank(lex, qtoks, allowed, pool)
        if on_lex:
            # 两阶段钩子：词面排名就绪、尚未等待语义编码时触发（词面先行结果）
            on_lex(lex_ranked)
    degrade_reason = None
    if mode in ("hybrid", "sem", "auto"):
        try:
            if vec_box is not None and mode in ("hybrid", "auto"):
                qvec = vec_box.wait()
                if qvec is None:
                    raise RuntimeError(vec_box.err or "语义查询向量预编码失败")
            else:
                qvec = encode_texts([query], backend, index["model"], is_query=True)[0]
            vec_ranked = vec_rank(vecs, qvec, allowed, pool)
        except RuntimeError as e:
            # hybrid/auto 的设计目标就是 BM25 兜底：任何语义编码失败（缺
            # sentence-transformers、预编码 box 出错等）都降级为纯词面检索继续用；
            # sem 是用户点名要语义，保持报错。
            if mode == "sem":
                raise
            if backend == "st":
                degrade_reason = ("st 后端索引但本机未安装 sentence-transformers，"
                                  "已降级为纯词面检索（等价 --mode lex）")
            else:
                degrade_reason = f"语义查询向量不可用（{e}），已降级为纯词面检索"
            vec_ranked = []
    adaptive = None
    if degrade_reason and mode in ("hybrid", "auto"):
        ranked = lex_ranked
    else:
        vec_weight = 1.0 if backend == "st" else HASH_VEC_WEIGHT
        if mode == "lex":
            ranked = lex_ranked
        elif mode == "sem":
            ranked = vec_ranked
        elif mode == "auto":
            w_lex, w_vec, why = classify_query(query, lex, len(chunks))
            if backend == "st" and vec_ranked and vec_ranked[0][1] < AUTO_SEM_CONF:
                w_vec *= 0.5
                why += "；语义置信低，语义降权"
            if backend != "st":
                w_vec *= HASH_VEC_WEIGHT
            ranked = adaptive_fuse(lex_ranked, vec_ranked, w_lex, w_vec)
            adaptive = {"w_lex": round(w_lex, 3), "w_vec": round(w_vec, 3), "reason": why}
        else:
            ranked = rrf_fuse(lex_ranked, vec_ranked, vec_weight=vec_weight)
    lex_rank_map = {i: r for r, (i, _) in enumerate(lex_ranked, 1)}
    vec_rank_map = {i: r for r, (i, _) in enumerate(vec_ranked, 1)}

    if min_vec is None:
        min_vec = 0.08 if backend == "hash" else 0.30
    empty = False
    # 语义门槛只在纯 sem 模式生效；hybrid 下不得否决 BM25 兜底结果
    if mode == "sem" and vec_ranked and min_vec > 0 and vec_ranked[0][1] < min_vec:
        empty = True
    if ranked:
        # 守门：词面支持度看 BM25 候选（词法属性，不该被融合顺序影响）；
        # 无词法命中时退回融合 top3。
        probe = lex_ranked[:5] if lex_ranked else ranked[:3]
        best, need, lex_weak = lex_coverage(query, chunks, probe, lex)
        # 唯一放行依据若来自文件名窄例外，不能将无关的语义冠军一并放行。
        if not lex_weak and best < need:
            filename_ids = {i for i, _ in lex_ranked if filename_topic_match(query, chunks[i])}
            ranked = [(i, s) for i, s in ranked if i in filename_ids]
            ranked.sort(key=lambda item: lex_rank_map.get(item[0], pool + 1))
        if backend == "hash":
            # hash 向量是噪声，只看词面覆盖率
            if lex_weak:
                empty = True
        else:
            # st 真语义：词面弱（同义改写可救）且语义也弱才拒答。
            # bge 余弦分布被压缩（实测无关 0.28~0.58 / 相关 0.62+），
            # 不能沿用 min_vec=0.30，用独立的更高拒答门槛。
            vec_weak = not vec_ranked or vec_ranked[0][1] < ST_REFUSE_COS
            if lex_weak and vec_weak:
                empty = True
    if not ranked:
        empty = True

    hits = []
    if not empty:
        # 同文档限块：排名不变，只裁剪展示集合，让 top-k 覆盖更多文档
        per_path = defaultdict(int)
        for i, score in ranked:
            c = chunks[i]
            if per_path[c["path"]] >= MAX_HITS_PER_PATH:
                continue
            per_path[c["path"]] += 1
            hits.append({
                "rank": len(hits) + 1, "path": c["path"], "line_start": c["line_start"],
                "line_end": c["line_end"], "heading_path": c["heading_path"],
                "topic_path": c["topic_path"], "text": c["text"],
                "score": round(score, 6),
                "bm25_rank": lex_rank_map.get(i), "vec_rank": vec_rank_map.get(i),
                "citation": f"[{c['path']}#L{c['line_start']}]",
            })
            if len(hits) >= topk:
                break
    return {"empty": empty, "hits": hits, "backend": backend,
            "degraded": degrade_reason, "adaptive": adaptive,
            "lex_ranked": lex_ranked, "vec_ranked": vec_ranked}


def find_vault_root(start):
    """从 start 向上找「库根候选」：最近的带 kb 指针的目录，或最近的 vault 边界
    （含 .obsidian / .git）。找不到返回 None。"""
    cur = os.path.abspath(os.path.expanduser(start))
    stop = {os.path.abspath(os.path.expanduser("~")), os.path.abspath(os.sep)}
    while True:
        for fn in ("AGENTS.md", "agents.md", "CLAUDE.md", "claude.md"):
            p = os.path.join(cur, fn)
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        if AGENTS_ENTRY_MARK in f.read(4096):
                            return cur
                except OSError:
                    pass
        if os.path.isdir(os.path.join(cur, ".obsidian")) or os.path.isdir(os.path.join(cur, ".git")):
            return None if cur in stop else cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def auto_init(root, explicit=None):
    """在库根上建首份索引 + 协议（供 ask 自动初始化/自愈用）。"""
    base, _, _, _, proto = index_paths(root, explicit)
    os.makedirs(base, exist_ok=True)
    with open(proto, "w", encoding="utf-8") as f:
        f.write(render_protocol(root, base))
    do_build(root, ",".join(DEFAULT_EXTS), "auto", reindex=True,
             explicit=explicit, quiet=True)
    return locate_root(root, explicit)


def log_query(base, query, mode, adaptive, hits, empty, scope_fallback, backend):
    """向索引目录追加一行查询日志（JSONL），用于事后重放评测与调参。"""
    path = os.path.join(base, QUERY_LOG_FILE)
    rec = {
        "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "query": query, "mode": mode, "backend": backend,
        "adaptive": adaptive, "empty": empty,
        "scope_fallback": scope_fallback,
        "top1": hits[0]["path"] if hits else None,
        "top1_score": hits[0]["score"] if hits else None,
    }
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def filename_topic_match(query, chunk):
    """文件名同时包含相邻的两个查询主题 bigram；不以正文零散词放行。"""
    stem = os.path.splitext(os.path.basename(chunk["path"]))[0]
    matched = set(query_tokens(query)) & set(tokenize(stem))
    return len(matched) >= 2 and any(
        a + b in stem for a in matched for b in matched if a != b)


def lex_coverage(query, chunks, probe, lex):
    """保留原覆盖率守门；仅对文件名中的多个主题词开放窄例外。"""
    qtok = set(tokenize(query))
    need = max(2, math.ceil(len(qtok) * 0.4)) if len(qtok) > 2 else min(2, len(qtok))
    best = max((len(qtok & set(tokenize(search_text(chunks[i])))) for i, _ in probe),
               default=0)
    if best >= need:
        return best, need, False
    # 文件名往往就是主题，但不能让正文中零星的两个词放行无关问题。
    # 文件名至少同时命中两个查询 bigram，且两者在文件名中相邻（如 毕业+论文）。
    for i, _ in probe:
        if filename_topic_match(query, chunks[i]):
            return best, need, False
    return best, need, True


def lex_gate_ok(chunks, query, lex_ranked, lex):
    """阶段一可见性门槛：与 query_index 守门共用 lex_coverage（top5 探针）。
    词面弱时不展示先行结果，避免把只靠常见词上榜的片段先推给用户。"""
    if not lex_ranked:
        return False
    _, _, weak = lex_coverage(query, chunks, lex_ranked[:5], lex)
    return not weak


def stage_hits_from_lex(chunks, lex_ranked, topk):
    """阶段一先行结果：与最终 hits 同构（vec_rank 留空），含同文档限块。"""
    per_path = defaultdict(int)
    out = []
    for r, (i, score) in enumerate(lex_ranked, 1):
        c = chunks[i]
        if per_path[c["path"]] >= MAX_HITS_PER_PATH:
            continue
        per_path[c["path"]] += 1
        out.append({
            "rank": len(out) + 1, "path": c["path"], "line_start": c["line_start"],
            "line_end": c["line_end"], "heading_path": c["heading_path"],
            "topic_path": c["topic_path"], "text": c["text"],
            "score": round(score, 6), "bm25_rank": r, "vec_rank": None,
            "citation": f"[{c['path']}#L{c['line_start']}]",
        })
        if len(out) >= topk:
            break
    return out


def print_hit(h, snippet_len):
    """文本模式单条命中输出（两阶段共用同一格式）。"""
    tags = []
    if h["bm25_rank"]:
        tags.append(f"BM25 #{h['bm25_rank']}")
    if h["vec_rank"]:
        tags.append(f"VEC #{h['vec_rank']}")
    head = f"{h['heading_path']} › " if h["heading_path"] else ""
    print(f"{h['rank']}. {h['citation']} {head}score={h['score']:.4f} ({', '.join(tags)})")
    s = h["text"].replace("\n", " ")
    if len(s) > snippet_len:
        s = s[:snippet_len] + "…"
    print(f"   {s}")


def cmd_ask(args):
    given = os.path.abspath(os.path.expanduser(args.root))
    root, base, _ = locate_root(given, args.index_dir)
    if not root and not args.no_auto_init:
        # 默认自动初始化：向上找带指针或 .obsidian/.git 的库根，建库后继续查询。
        # 无需任何开关；--no-auto-init 可关闭。找不到库根标记则不动作，避免误建。
        vault = find_vault_root(given)
        if vault:
            auto_init(vault, args.index_dir)
            root, base, _ = locate_root(given, args.index_dir)
            if root and not args.json:
                print(f"[自动初始化] 库根 {vault}，已建索引", file=sys.stderr)
    if not root:
        if args.index_dir:
            root = given
        else:
            die("未找到已初始化的文档库。请先在其顶层目录运行：kb.py init <顶层目录>"
                "（库根含 .obsidian / .git / AGENTS.md 指针时，ask 会默认自动建库）")
    if args.no_sync:
        sync = {"dirty": False}
    else:
        sync = sync_index(root, args.index_dir, verbose=(args.verbose and not args.json),
                          sync_mode=args.sync_mode)
    index = load_index(root, args.index_dir)
    if not index:
        die("索引构建失败，请运行：kb.py build " + root)
    scope = resolve_scope(root, given, args)
    auto_scoped = bool(scope) and not args.path and not args.no_scope
    two_stage = args.mode in ("auto", "hybrid")
    vec_box = None
    if two_stage and index["backend"] == "st":
        # 模型加载与查询编码进后台线程，与同步/BM25 并行；词面先行结果先出
        vec_box = _QueryVecBox()
        vec_box.start(index, args.query)
    chunks = index["chunks"]
    t0 = time.time()

    def emit_stage1(lex_ranked):
        """词面先行结果：在 query_index 等待语义编码前触发，用户立即可见。"""
        el = round(time.time() - t0, 2)
        ok = lex_gate_ok(chunks, args.query, lex_ranked, index["lex"])
        hits1 = stage_hits_from_lex(chunks, lex_ranked, args.topk) if ok else []
        if args.json:
            if getattr(args, "stream", False):
                print(json.dumps({"stage": "lex", "elapsed": el, "query": args.query,
                                  "empty": not ok, "hits": hits1},
                                 ensure_ascii=False), flush=True)
        elif ok and hits1:
            print(f"[词面结果 · {el}s]")
            for h in hits1:
                print_hit(h, args.snippet)
            print()
        else:
            print(f"[词面结果 · {el}s] 未达词面置信门槛，等待语义融合…")

    result = query_index(index, args.query, topk=args.topk, status=args.status,
                         strict_status=args.strict_status, tag=args.tag,
                         scope=scope, mode=args.mode, min_vec=args.min_vec,
                         vec_box=vec_box, on_lex=emit_stage1 if two_stage else None)
    scope_fallback = None
    if result["empty"] and auto_scoped:
        # 作用域内无结果自动放宽到全库重查一次；原作用域记入 scope_fallback 供标注来源
        scope_fallback = scope
        scope = ""
        result = query_index(index, args.query, topk=args.topk, status=args.status,
                             strict_status=args.strict_status, tag=args.tag,
                             scope="", mode=args.mode, min_vec=args.min_vec,
                             vec_box=vec_box)
    empty, hits, backend = result["empty"], result["hits"], result["backend"]
    log_query(base, args.query, args.mode, result.get("adaptive"),
              hits, empty, scope_fallback, backend)
    if result.get("degraded"):
        print("[提示] " + result["degraded"], file=sys.stderr)

    if args.explain and not args.json:
        print("[词法 BM25 top5]")
        for i, s in result["lex_ranked"][:5]:
            print(f"  {s:7.3f}  [{chunks[i]['path']}#L{chunks[i]['line_start']}] {chunks[i]['heading_path']}")
        print("[语义 top5]")
        for i, s in result["vec_ranked"][:5]:
            print(f"  {s:7.3f}  [{chunks[i]['path']}#L{chunks[i]['line_start']}] {chunks[i]['heading_path']}")
        print()

    if args.json:
        payload = {
            "version": VERSION, "query": args.query, "root": root,
            "scope": scope, "backend": backend, "synced": sync["dirty"],
            "empty": empty, "hits": hits,
            "degraded": result.get("degraded"), "adaptive": result.get("adaptive"),
            "scope_fallback": scope_fallback,
        }
        if getattr(args, "stream", False):
            # JSONL 两阶段：第 1 行 stage=lex 已先行输出，本行是最终结果
            payload["stage"] = "fused" if two_stage else "final"
            payload["elapsed"] = round(time.time() - t0, 2)
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if scope and args.verbose:
        print(f"[scope: {scope}/]")
    if scope_fallback:
        print(f"[作用域 {scope_fallback}/ 内无结果，已自动放宽到全库]")
    if empty:
        print("文档库中没有相关内容。")
        return
    if two_stage:
        print(f"[融合结果 · {round(time.time() - t0, 2)}s]")
    for h in hits:
        print_hit(h, args.snippet)


def cmd_serve(args):
    """极简 HTTP 入口（标准库）：启动时同步并加载索引一次，之后请求零同步。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs

    root, serve_base, _ = require_root(args.root, args.index_dir)
    sync_index(root, args.index_dir, verbose=False)
    state = {"index": load_index(root, args.index_dir)}
    if not state["index"]:
        die("索引构建失败，请运行：kb.py build " + root)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, payload, code=200):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if u.path == "/health":
                self._send({"ok": True, "version": VERSION, "root": root})
                return
            if u.path == "/reload":
                sync_index(root, args.index_dir, verbose=False)
                state["index"] = load_index(root, args.index_dir)
                self._send({"ok": True, "chunks": len(state["index"]["chunks"])})
                return
            if u.path == "/stats":
                m = state["index"]["manifest"]
                self._send({"version": VERSION, "root": root,
                            "files": len(m.get("files", {})),
                            "chunks": len(m.get("chunks", [])),
                            "backend": m.get("backend"), "model": m.get("model"),
                            "dim": m.get("dim"), "updated": m.get("updated")})
                return
            if u.path == "/ask":
                q = (qs.get("q") or [""])[0]
                if not q:
                    self._send({"error": "missing query param q"}, 400)
                    return
                try:
                    topk = int((qs.get("topk") or ["5"])[0])
                except ValueError:
                    topk = 5
                try:
                    result = query_index(
                        state["index"], q, topk=topk,
                        status=(qs.get("status") or ["active"])[0],
                        tag=(qs.get("tag") or [""])[0],
                        scope=(qs.get("path") or [""])[0],
                        mode=(qs.get("mode") or ["auto"])[0])
                except Exception as e:  # 请求级异常返回 JSON 错误，不让线程 traceback
                    self._send({"error": f"{type(e).__name__}: {e}"}, 500)
                    return
                result.pop("lex_ranked", None)
                result.pop("vec_ranked", None)
                log_query(serve_base, q, (qs.get("mode") or ["auto"])[0],
                          result.get("adaptive"), result.get("hits", []),
                          result.get("empty", True),
                          result.get("scope_fallback"), result.get("backend"))
                self._send({"version": VERSION, "query": q, "root": root, **result})
                return
            self._send({"error": "not found",
                        "routes": ["/ask?q=...", "/stats", "/reload", "/health"]}, 404)

        def log_message(self, fmt, *a):
            print(f"[serve] {self.address_string()} {fmt % a}", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"kb serve http://{args.host}:{args.port} · 库 {root}", flush=True)
    print("路由：GET /ask?q=问题&topk=5&mode=auto · /stats · /reload · /health（Ctrl-C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务", flush=True)


# ------------------------------------------------------------------ 命令实现

def write_agent_entry(root):
    """在 raw 根目录生成 AGENTS.md 发现入口；已存在非本工具文件时不覆盖。"""
    path = os.path.join(root, "AGENTS.md")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                head = f.read(256)
        except OSError:
            head = ""
        if AGENTS_ENTRY_MARK not in head:
            print(f"跳过：{path} 已存在且非 kb 生成的指针；请手动合并或删除后重试。")
            return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(AGENTS_ENTRY)
    print(f"发现入口：{path}")
    return True


def cmd_init(args):
    given = os.path.abspath(os.path.expanduser(args.root))
    root = given
    if not args.standalone:
        found, _, manifest = locate_root(given, args.index_dir)
        if found and found != given:
            root = found
        elif found:
            if args.agent_entry:
                write_agent_entry(root)
                print("库已初始化，仅刷新发现入口；索引未重建。")
                return
            die("该库已初始化；如需重建请运行：kb.py build " + found)
    base, m_path, l_path, v_path, proto = index_paths(root, args.index_dir)
    os.makedirs(base, exist_ok=True)
    with open(proto, "w", encoding="utf-8") as f:
        f.write(render_protocol(root, base))
    s = sync_index(root, args.index_dir, verbose=False, backend=args.backend,
                   ext=args.ext, reindex=True, follow_links=args.follow_links)
    entry_ok = write_agent_entry(root) if args.agent_entry else False
    print(f"索引：{s['files']} 文件 · {s['chunks']} 块 · 后端 {s['backend']}{(' / ' + s['model']) if s['model'] else ''}")
    print(f"位置：{base}")
    print(f"协议：{proto}")
    if entry_ok:
        print("raw 目录内仅新增 AGENTS.md 指针（已排除索引）；agent 会话开始先读协议文件。")
    elif args.agent_entry:
        print("发现入口未生成（已存在同名手工文件）；agent 会话开始先读上述协议文件。")
    else:
        print("raw 目录内零新增文件；agent 会话开始先读上述协议文件。")


def cmd_build(args):
    root, _, _ = require_root(args.root, args.index_dir)
    do_build(root, args.ext, args.backend, reindex=args.reindex,
             explicit=args.index_dir, follow_links=args.follow_links)


def cmd_locate(args):
    given = os.path.abspath(os.path.expanduser(args.root))
    root, base, manifest = locate_root(given, args.index_dir)
    if not root:
        die("未找到已初始化的文档库；请先运行：kb.py init <顶层目录>")
    scope = resolve_scope(root, given, args)
    result = {"root": root, "index_dir": base,
              "protocol": os.path.join(base, "AGENTS.md"), "scope": scope,
              "backend": manifest.get("backend"), "updated": manifest.get("updated")}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for k, v in result.items():
            print(f"{k}: {v}")


def cmd_protocol(args):
    root, base, _ = require_root(args.root, args.index_dir)
    proto = os.path.join(base, "AGENTS.md")
    if not os.path.exists(proto):
        with open(proto, "w", encoding="utf-8") as f:
            f.write(render_protocol(root, base))
    with open(proto, "r", encoding="utf-8") as f:
        sys.stdout.write(f.read())


def cmd_topics(args):
    root, _, _ = require_root(args.root, args.index_dir)
    sync_index(root, args.index_dir, verbose=args.verbose)
    _, m_path, _, _, _ = index_paths(root, args.index_dir)
    m = load_json(m_path, None) or {}
    tree = defaultdict(lambda: {"files": set(), "chunks": 0})
    for c in m.get("chunks", []):
        parts = c["path"].split("/")[:-1]
        keys = ["(根目录)"] if not parts else ["/".join(parts[:d]) for d in range(1, len(parts) + 1)]
        for key in keys:
            tree[key]["files"].add(c["path"])
            tree[key]["chunks"] += 1
    if not tree:
        print("暂无文档。")
        return
    for key in sorted(tree):
        indent = "" if key == "(根目录)" else "  " * key.count("/")
        t = tree[key]
        print(f"{indent}{key}/  {len(t['files'])} 文件 · {t['chunks']} 块")


def cmd_stats(args):
    root, base, _ = require_root(args.root, args.index_dir)
    if not args.no_sync:
        sync_index(root, args.index_dir, verbose=args.verbose)
    _, m_path, _, _, _ = index_paths(root, args.index_dir)
    m = load_json(m_path, None)
    if not m:
        print("尚未建立索引。")
        return
    status = Counter((c.get("meta", {}).get("status") or "未标注") for c in m["chunks"])
    print(f"raw: {m.get('root', root)}")
    print(f"索引: {base}")
    print(f"文件 {len(m.get('files', {}))} · 块 {len(m.get('chunks', []))} · 后端 {m.get('backend')} / {m.get('model') or '-'} · 维度 {m.get('dim')}")
    print("status 分布（按块）:", dict(status))
    cfgm = m.get("config", {}).get("sync_mode", "auto")
    print(f"同步策略: {cfgm}（auto 时 ≥{AUTO_META_FILES} 文件切 meta 预筛）")
    print("最近构建:", m.get("updated"))


def cmd_lint(args):
    root, _, _ = require_root(args.root, args.index_dir)
    exts = tuple(e.strip().lower() for e in args.ext.split(",") if e.strip())
    files = scan_files(root, exts, follow_links=args.follow_links)
    issues = []
    titles, ids, link_targets = defaultdict(list), defaultdict(list), set()
    today = date.today()

    def add(level, rel, msg):
        issues.append((level, f"[{level}] {rel}: {msg}"))

    for rel in files:
        with open(os.path.join(root, rel), "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        meta, body, _ = parse_front_matter(text)
        in_inbox = rel.startswith("inbox/")
        if not meta:
            if not in_inbox:
                add("INFO", rel, "缺少 front matter（建议补 title/status/updated）")
        else:
            for key in ("title", "status", "updated"):
                if key not in meta:
                    add("ERROR", rel, f"front matter 缺少必填字段 {key}")
            status = meta.get("status", "")
            if status and status not in VALID_STATUS:
                add("ERROR", rel, f"status 非法值 {status}")
            doc_type = meta.get("type", "")
            if doc_type and doc_type not in VALID_TYPES:
                add("ERROR", rel, f"type 非法值 {doc_type}（允许：{', '.join(sorted(VALID_TYPES))}）")
            if doc_type == "log" and status == "active" and "updated" not in meta:
                add("WARN", rel, "type=log 建议填写 updated，便于判断日志新鲜度")
            updated = str(meta.get("updated", ""))
            try:
                d = date.fromisoformat(updated)
                if (today - d).days > 180 and status == "active":
                    add("WARN", rel, f"active 但已 {(today - d).days} 天未更新")
            except ValueError:
                if updated:
                    add("ERROR", rel, f"updated 非 YYYY-MM-DD 格式 ({updated})")
        if meta.get("id"):
            ids[meta["id"]].append(rel)
        for line in body.splitlines():
            hm = HEADING_RE.match(line)
            if hm and len(hm.group(1)) == 1:
                titles[hm.group(2).strip()].append(rel)
            for target in WIKILINK_RE.findall(line):
                link_targets.add((rel, target.strip()))

    for v, paths in ids.items():
        if len(paths) > 1:
            add("ERROR", paths[0], f"重复 id {v}: {', '.join(paths)}")
    for v, paths in titles.items():
        if len(paths) > 1:
            add("WARN", paths[0], f"重复 H1 {v}: {', '.join(paths)}")
    stems = {os.path.splitext(p)[0].lower() for p in files}
    basenames = {os.path.basename(p).lower() for p in files}
    for rel, target in link_targets:
        t = target.lower()
        if t not in stems and t not in basenames and (t + ".md") not in basenames:
            add("WARN", rel, f"[[{target}]] 断链")
    inbox_cnt = sum(1 for p in files if p.startswith("inbox/"))
    if inbox_cnt > 20:
        add("INFO", "inbox/", f"堆积 {inbox_cnt} 篇，建议整理归类")

    min_level = {"ERROR": 0, "WARN": 1, "INFO": 2}[args.level]
    rank = {"ERROR": 0, "WARN": 1, "INFO": 2}
    shown = [(lv, line) for lv, line in issues if rank[lv] <= min_level]
    counts = Counter(lv for lv, _ in issues)
    if not issues:
        print(f"lint 通过：{len(files)} 个文件，无问题。")
    else:
        print(f"lint 发现 {len(issues)} 项（只读建议，不修改 raw）：ERROR {counts['ERROR']} · WARN {counts['WARN']} · INFO {counts['INFO']}")
        if len(shown) < len(issues):
            print(f"  （--level {args.level}：已隐藏 {len(issues) - len(shown)} 项更低级别）")
        for level, line in shown[:args.limit]:
            print("  " + line)
        if len(shown) > args.limit:
            print(f"  … 其余 {len(shown) - args.limit} 项已省略（--limit 调整）")
    if counts["ERROR"]:
        sys.exit(1)


def cmd_hook(args):
    """安装可选 Git hook：提交前审计，提交后增量刷新索引。"""
    root, _, _ = require_root(args.root, args.index_dir)
    git_dir = os.path.join(root, ".git")
    if not os.path.isdir(git_dir):
        die(f"不是 Git 仓库：{root}")
    hooks = os.path.join(git_dir, "hooks")
    os.makedirs(hooks, exist_ok=True)
    lint_hook = os.path.join(hooks, "pre-commit")
    refresh_hook = os.path.join(hooks, "post-commit")
    lint_body = f'''#!/bin/sh
# llmwiki-kb: 提交前质量门禁（保留已有 hook 内容由用户自行合并）
exec kb lint "{root}" --index-dir "{args.index_dir or ''}" --level ERROR
'''
    refresh_body = f'''#!/bin/sh
# llmwiki-kb: 提交后增量刷新派生索引；raw 文件仍是唯一事实源
kb build "{root}" --index-dir "{args.index_dir or ''}" --sync-mode meta >/dev/null 2>&1 || true
'''
    for path, body in ((lint_hook, lint_body), (refresh_hook, refresh_body)):
        if os.path.exists(path) and not args.force:
            print(f"跳过：{path} 已存在（使用 --force 覆盖）")
            continue
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, 0o755)
        print(f"已安装：{path}")


def cmd_watch(args):
    root, base, _ = require_root(args.root, args.index_dir)
    exts = tuple(e.strip().lower() for e in (args.ext or ",".join(DEFAULT_EXTS)).split(",") if e.strip())
    print(f"监听 {root}", flush=True)
    print(f"索引 {base} · 每 {args.interval}s 检查一次（Ctrl-C 退出）", flush=True)
    sync_index(root, args.index_dir, verbose=True, ext=args.ext or None)
    sys.stdout.flush()
    last = file_signature(root, exts)
    try:
        while True:
            time.sleep(args.interval)
            sig = file_signature(root, exts)
            if sig != last:
                sync_index(root, args.index_dir, verbose=True, ext=args.ext or None)
                sys.stdout.flush()
                last = sig
    except KeyboardInterrupt:
        print("\n已停止监听", flush=True)


def cmd_doctor(args):
    print(f"kb {VERSION} · Python {sys.version.split()[0]}")
    try:
        import sentence_transformers  # noqa: F401
        print("sentence-transformers: 已安装（可使用语义后端）")
    except ImportError:
        print("sentence-transformers: 未安装（哈希后端可用，零依赖）")
    target = args.root or os.getcwd()
    root, base, manifest = locate_root(os.path.abspath(os.path.expanduser(target)), args.index_dir)
    if not root:
        print("文档库: 未找到已初始化库（可运行 kb.py init <顶层目录>）")
        return
    lock = os.path.join(base, ".index.lock")
    if os.path.exists(lock):
        _reap_stale_lock(lock)
        print("文件锁: 已清理残留锁" if not os.path.exists(lock) else "文件锁: 存在活动锁")
    else:
        print("文件锁: 正常")
    s = sync_index(root, args.index_dir, verbose=False)
    print(f"文档库: {root}")
    print(f"索引: {base} · {s['files']} 文件 / {s['chunks']} 块 · 后端 {s['backend']} / {s['model'] or '-'}")
    print(f"协议: {os.path.join(base, 'AGENTS.md')} {'存在' if os.path.exists(os.path.join(base, 'AGENTS.md')) else '缺失'}")
    print("健康检查: 通过")


def cmd_install(args):
    target_dir = os.path.join(os.path.expanduser("~"), ".local", "bin")
    os.makedirs(target_dir, exist_ok=True)
    src = os.path.abspath(__file__)
    if os.name == "nt":
        dest = os.path.join(target_dir, "kb.cmd")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(f'@echo off\r\npython "{src}" %*\r\n')
    else:
        dest = os.path.join(target_dir, "kb")
        if os.path.realpath(src) != os.path.realpath(dest):
            if os.path.lexists(dest):
                os.remove(dest)
            try:
                os.symlink(src, dest)  # 软链：仓库更新即生效，无需重装
            except OSError:
                shutil.copy2(src, dest)
        os.chmod(dest, 0o755)
    print(f"已安装：{dest}")
    print(f"若终端找不到 kb，请将 {target_dir} 加入 PATH：export PATH=\"{target_dir}:$PATH\"")


AGENTS_TEMPLATE = """# 文档库协议（轻量 llmwiki）v{version}

> 本文件由 `kb.py init` 生成于独立索引目录，**不在 raw 事实源内**；agent 会话开始先读本文件。
> raw 事实源：{root}
> 派生索引：{index}

## 三层约定

| 层 | 位置 | 规则 |
| --- | --- | --- |
| raw | 事实源文件夹与 `.md` / `.txt` 等纯文本 | 唯一事实源；由人或经人 review 后修改，索引脚本只读不写 |
| derived | 上述独立索引目录（`manifest.json` / `lex.json` / `vec.json`） | 由 `kb.py` 自动生成与增量同步，不手改、不备份、不在 raw 内 |
| schema | 本文件 | 写作规范与问答协议 |

不做 LLM 编译的 wiki 层：主题分类由目录树承载，资料由自己整理。

## 工作流（自动增量 + 自动定位）

```bash
kb init <顶层目录>                       # 首次：外部建索引 + 生成本协议，raw 内零新增
kb ask <任意目录> "问题" --status active  # 自动向上定位库根与目录作用域，自适应检索
kb ask . "问题" --json                   # Agent 结构化调用（推荐）
kb ask . "问题" --json --stream          # 两阶段流式：第 1 行词面先行结果（约 0.5s），
                                         # 第 2 行语义融合最终结果；先读第 1 行即可开始作答
kb topics <root>                         # 查看主题目录树
kb lint <root>                           # 只读体检（分级）
kb watch <root>                          # 可选常驻监听
```

- `ask` / `stats` 每次先按 sha256 指纹追平变更，未变文件与向量复用，无变更零写盘。
- 在子目录执行 `kb ask . "问题"` 时，内核自动定位顶层库根，并把当前目录设为 `--path` 作用域；
  可用 `--no-scope` 或 `--path /` 放宽到全库，或 `kb locate .` 查看解析结果。
- `--status active` 默认语义为「排除 `deprecated`/`draft`，未标注视为有效」；严格匹配用 `--strict-status`。
- `--index-dir` 或 `KB_INDEX_DIR` 覆盖索引位置；`KB_EMB_MODEL` 覆盖语义模型；换模型须 `build --reindex`。

## 问题预分析与检索适配（v0.3.0）

内核把检索能力拆成可独立调用的原语：BM25 词面（`bm25_rank`）、向量语义（`vec_rank`）、
等权 RRF 混合（`rrf_fuse`）、加权 RRF + 冠军保护（`adaptive_fuse`）、同文档限块、
作用域自动放宽。`--mode auto`（默认）先做查询侧停用词清洗与类型预分析，自动定权与组合。
agent 侧再按下表做二次适配——预分析问题类型 → 选方法与参数 → 语义化回答：

| 场景 | 识别信号 | 建议调用 | 回答策略 |
| --- | --- | --- | --- |
| 精确字段/术语 | 编号、型号、药名、代码等硬 token | `--mode auto --topk 3`；query 只留术语，不带「我的/多少」等冗词 | 命中即答，直接引用行 |
| 口语/概念/因果 | 「为什么/怎么/是不是」、长问句 | `--mode auto --topk 8` | 融合 top-k 多片段作答，逐条标注出处 |
| 我的/个人档案 | 「我的」+ 个人数据 | 先 `--path 个人`，再不行 `--no-scope` | 区分个人文档与公开资料，注明来源主题 |
| 跨主题对比 | 「A 和 B 对比/哪个/演进」 | 每个主题目录各查一次 `--path <主题>` | 并列对比，各自标注出处 |
| 验证/辟谣 | 「有没有/是否取消/是否存在」 | `--mode auto --topk 8` | `empty=true` 就如实答无，禁止推测补全 |
| 多跳推理 | 需串联两条以上事实 | 拆成 2–3 个子查询分别 ask | 汇总证据链，各标出处 |

语义化回答规则：只基于 `hits`；`scope_fallback` 非空说明原作用域内无结果、命中来自其他主题；
`adaptive` 字段给出本次两路权重与预分析理由，可据此解释排序依据。

## 主题分类与写作规范

- **目录即主题**：一级目录即主题，支持任意深度嵌套；不要另设 `category` 字段，避免双源漂移。
- `tags` 只表达跨主题横向关联；`status` 控制生命周期；`heading_path` 与 `topic_path` 由路径自动推导。
- `type` 可选：`stable`（稳定知识）/ `log`（日期流水）/ `reference`（配置与摘录）/
  `index`（导航）/ `inbox`（速记）；供 lint 审计与回答时辨别资料性质，不改变检索排序。
  日志变更按块增量更新，无需禁用向量缓存。
- front matter 可选，零元数据也能被索引与引用；正式文档建议补最小集：

```markdown
---
title:  Japan visa
summary: 单次旅游签证材料与流程
tags: [签证, 旅行]
status: active        # active | draft | deprecated
type: reference       # 可选；log / stable / index / inbox
owner: me
updated: 2026-12-20
---
```

- 一篇文档讲清一个主题，标题即问题，先结论后细节。
- 过时内容不删，标 `status: deprecated` 并写明替代文档；`inbox/` 放速记，定期整理归类。

## 问答协议（防幻觉）

1. 会话开始读本文件；检索固定执行 `kb ask <当前目录> "问题" --status active --json`，不要临时写检索代码。
2. 只基于 `hits` 中的片段作答；每个结论后标注 `[相对路径#L起始行-L结束行]`（行区间用
   `line_start`~`line_end`），行号必须指向原文件真实存在的行，便于读者直接打开核对。
3. `empty=true` 或片段不足时回答「文档库中没有相关内容」，禁止推测或补全。
4. 若会话已选定子目录作用域，先在该范围内检索；内核在作用域内无结果时会自动放宽到全库重查
   （JSON `scope_fallback` 记录原作用域），回答时标注结果来自其他主题。
5. 冲突处理：不同资料说法不一致时，把各自说法与出处**并列列出**，不替读者裁决；
   需要取舍时按 `status=active` 优先 → `updated` 最新 → 有明确 `owner` 优先，并注明依据。
6. 证据边界：区分「原文明确写了」「基于多段材料归纳」「尚不能确定」三档；引用与结论
   对不上时降级表述或撤回，不为显得完整而补写原文没有的内容。
7. 答后自检：逐条重读被引片段，确认原文确实支持该结论；不支持的删掉或改写。
   回答结构建议：3–5 条要点（各带出处）→ 仍待核实事项 → 可沉淀的笔记草稿。
8. 不直接修改 raw 文件；只输出修改建议，由人 review 后手工入库。

## 体检项

`lint` 分级报告：ERROR（front matter 必填字段/字段非法/重复 id）、WARN（断链/重复 H1/过期）、
INFO（正式目录缺 front matter/inbox 堆积）。只报告，不改写；`inbox/` 免 front matter 检查。
"""


def render_protocol(root, index):
    return AGENTS_TEMPLATE.format(version=VERSION, root=root, index=index)


# ------------------------------------------------------------------ CLI

def main():
    p = argparse.ArgumentParser(
        prog="kb", description="轻量 llmwiki 混合检索内核（单文件、零侵入、自动同步）",
        epilog="示例：kb init ~/Vault/Notebook  |  kb ask . \"高风险多久升级\" --json")
    p.add_argument("--version", action="version", version=f"kb {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_index_dir(q):
        q.add_argument("--index-dir", default=None, help="独立索引目录（默认 ~/.cache/llmwiki/<库名-指纹>）")

    i = sub.add_parser("init", help="首次：外部建索引 + 生成协议，raw 内零新增")
    i.add_argument("root")
    add_index_dir(i)
    i.add_argument("--ext", default=None)
    i.add_argument("--backend", choices=("auto", "hash", "st"), default="auto")
    i.add_argument("--follow-links", action="store_true", help="跟随符号链接目录（带环检测）")
    i.add_argument("--standalone", action="store_true", help="强制把该目录作为独立库，不向上定位")
    i.add_argument("--agent-entry", action="store_true",
                   help="在 raw 根目录生成 AGENTS.md 发现入口（默认关闭以保持零侵入；已初始化时仅刷新指针）")
    i.set_defaults(func=cmd_init)

    b = sub.add_parser("build", help="增量建索引（通常 ask 会自动完成）")
    b.add_argument("root")
    add_index_dir(b)
    b.add_argument("--ext", default=",".join(DEFAULT_EXTS))
    b.add_argument("--backend", choices=("auto", "hash", "st"), default="auto")
    b.add_argument("--follow-links", action="store_true")
    b.add_argument("--reindex", action="store_true", help="忽略指纹全量重建")
    b.set_defaults(func=cmd_build)

    a = sub.add_parser("ask", help="自动定位 + 自动同步 + 自适应检索")
    a.add_argument("root", help="顶层库根或任意子目录（传 . 即当前目录）")
    a.add_argument("query")
    add_index_dir(a)
    a.add_argument("--topk", type=int, default=5)
    a.add_argument("--status", default="active", help="默认排除 deprecated/draft，未标注视为有效")
    a.add_argument("--strict-status", action="store_true", help="严格按 status 值匹配")
    a.add_argument("--tag", default="")
    a.add_argument("--path", default="", help="限定目录前缀（含递归子目录），覆盖自动作用域")
    a.add_argument("--no-scope", action="store_true", help="关闭自动目录作用域，全库检索")
    a.add_argument("--mode", choices=tuple(STRATEGIES), default="auto",
                   help="检索策略：auto(默认,预分析自适应)/hybrid(等权RRF)/lex(纯BM25)/sem(纯语义)")
    a.add_argument("--snippet", type=int, default=220)
    a.add_argument("--min-vec", type=float, default=None, help="语义余弦门槛，0 关闭")
    a.add_argument("--explain", action="store_true", help="打印两路召回明细")
    a.add_argument("--json", action="store_true", help="Agent 结构化输出")
    a.add_argument("--stream", action="store_true",
                   help="两阶段流式输出：文本模式分段打印；配合 --json 为 JSONL"
                        "（第 1 行 stage=lex 词面先行结果，第 2 行 stage=fused 最终结果）")
    a.add_argument("--no-sync", action="store_true", help="跳过自动增量同步")
    a.add_argument("--no-auto-init", action="store_true",
                   help="关闭默认的自动初始化（库根含 .obsidian/.git 或 AGENTS.md 指针时，未建库会自动建）")
    a.add_argument("--sync-mode", choices=("auto", "full", "meta"), default=None,
                   help="增量同步策略：auto(默认,按库规模自适应) / full(全量 sha256) / meta(stat 预筛)")
    a.add_argument("--verbose", action="store_true")
    a.set_defaults(func=cmd_ask)

    loc = sub.add_parser("locate", help="查看当前目录对应的库根、索引、协议与作用域")
    loc.add_argument("root", nargs="?", default=".")
    add_index_dir(loc)
    loc.add_argument("--json", action="store_true")
    loc.add_argument("--no-scope", action="store_true")
    loc.add_argument("--path", default="")
    loc.set_defaults(func=cmd_locate)

    pr = sub.add_parser("protocol", help="打印协议正文（AGENTS.md）")
    pr.add_argument("root", nargs="?", default=".")
    add_index_dir(pr)
    pr.set_defaults(func=cmd_protocol)

    t = sub.add_parser("topics", help="查看主题目录树与文档数")
    t.add_argument("root", nargs="?", default=".")
    add_index_dir(t)
    t.add_argument("--verbose", action="store_true")
    t.set_defaults(func=cmd_topics)

    l = sub.add_parser("lint", help="只读体检（ERROR / WARN / INFO 分级）")
    l.add_argument("root", nargs="?", default=".")
    add_index_dir(l)
    l.add_argument("--ext", default=",".join(DEFAULT_EXTS))
    l.add_argument("--follow-links", action="store_true")
    l.add_argument("--level", choices=("ERROR", "WARN", "INFO"), default="INFO",
                   help="最低显示级别：WARN 会隐藏 INFO 噪音")
    l.add_argument("--limit", type=int, default=100, help="最多打印条数")
    l.set_defaults(func=cmd_lint)

    hk = sub.add_parser("hook", help="安装可选 Git 提交审计与索引刷新 hook")
    hk.add_argument("root", nargs="?", default=".")
    add_index_dir(hk)
    hk.add_argument("--force", action="store_true", help="覆盖已有 pre-commit/post-commit hook")
    hk.set_defaults(func=cmd_hook)

    sv = sub.add_parser("serve", help="极简 HTTP 服务（标准库）：/ask /stats /reload /health")
    sv.add_argument("root", nargs="?", default=".")
    add_index_dir(sv)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8399)
    sv.set_defaults(func=cmd_serve)

    s = sub.add_parser("stats", help="索引统计（自动同步）")
    s.add_argument("root", nargs="?", default=".")
    add_index_dir(s)
    s.add_argument("--no-sync", action="store_true")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_stats)

    w = sub.add_parser("watch", help="常驻监听 raw 变动并自动增量同步")
    w.add_argument("root", nargs="?", default=".")
    add_index_dir(w)
    w.add_argument("--interval", type=float, default=3.0)
    w.add_argument("--ext", default=None)
    w.set_defaults(func=cmd_watch)

    d = sub.add_parser("doctor", help="环境与索引自检")
    d.add_argument("root", nargs="?", default=None)
    add_index_dir(d)
    d.set_defaults(func=cmd_doctor)

    ins = sub.add_parser("install", help="安装为全局 kb 命令（~/.local/bin/kb）")
    ins.set_defaults(func=cmd_install)

    args = p.parse_args()
    try:
        args.func(args)
    except (RuntimeError, OSError) as exc:
        die(f"错误：{exc}")


if __name__ == "__main__":
    main()
