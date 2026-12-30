#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""共享模型服务：单实例加载 embedding + reranker，所有 my-kb 会话进程经 HTTP 复用。

为什么存在：stdio 模式下每个 ZCode 会话 spawn 一个独立 server 进程，各自把
bge-large + bge-reranker 加载进 GPU（单进程 ~2.6GB 显存），多会话并发时显存
翻倍且推理互相争抢导致超时。本服务把模型收敛为单实例：

- 生命周期：SessionStart hook / 首次使用时被拉起（detached，不随会话退出），
  空闲 MODEL_SERVICE_IDLE_EXIT_SEC 自动退出释放显存
- 端点（只监听 127.0.0.1）：
    GET  /ping    → {"ready": bool, "vector": bool}（ready=模型加载+warmup 完成；
                    vector=向量检索端点可用，客户端据此决定转发还是本地降级）
    POST /embed   {"texts": [...]}        → {"embeddings": [[...], ...]}
    POST /rerank  {"pairs": [[q, d], ..]} → {"scores": [...]}
    POST /vector_query {"kb_id","embedding","k","where"} → {"hits": [[content, meta, distance], ..]}
    POST /vector_get   {"kb_id"}           → {"ids","documents","metadatas"}（全量拉取）
    POST /vector_write {"kb_id","action":"add"/"delete",...} → 写 chroma 并失效 BM25 缓存
    POST /bm25         {"kb_id","query","k"} → {"docs": [{content, metadata}, ...]}
- 2026-08-31 向量检索上移：chroma 实例与 BM25 索引收敛到本服务单进程持有
  （此前每个会话进程 import langchain_chroma，安全软件拦 DLL 冷启动实测 179s 顶满
  180s 客户端超时；上移后服务常驻导入一次，会话进程零 chroma/torch 导入，
  同时消除多进程并发开同一 chroma 的锁竞争）。chroma 打开失败不致命：
  /vector_* /bm25 返回 503，客户端自动回退本地慢路径（即旧行为）。
- 降级：reranker 加载失败时服务继续运行（/rerank 返回 503，调用方降级规则重排），
  与原 get_reranker 的降级哲学一致
- 手动调试：python model_service.py（日志到 stderr）
"""

import os

# 与 ZCode config.json my-kb env 保持一致：模型已全在本地缓存，跳过在线检查
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import hashlib
import json
import os
import pickle
import contextlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from config import (
    MODEL_NAME, RERANKER_MODEL, detect_device,
    MODEL_SERVICE_HOST, MODEL_SERVICE_PORT, MODEL_SERVICE_IDLE_EXIT_SEC,
    BM25_POOL_K,
)
from utils import log, validate_kb_id, kb_vectordb_path

# 与 models.py 会话端同一把跨进程开库互斥锁（S2：滚动升级窗口期与新/旧进程互斥）
_CHROMA_OPEN_LOCK_PATH = Path(__file__).resolve().parent / "chroma_open.lock"

_state = {"ready": False, "started_at": time.time(), "last_request": time.time()}
_infer_lock = threading.Lock()  # torch 推理串行化（GPU 本就串行，避免并发内部状态问题)
# B1（2026-11-09 第二步，MiMo r1 定稿）：向量写-写互斥专用锁——接管 _infer_lock 原兼职的
# "同文件并发写串行化为后写者整版覆盖"角色；add+prune 的原子性与写序由本锁保证，
# _infer_lock 退回纯推理串行化本职。锁序恒为 _write_lock → _infer_lock（无反序路径）。
_write_lock = threading.Lock()

# B2'（2026-11-17 第三步，MiMo r3 定稿）：块级复用辅助
_EMB_DIM = 1024  # Qwen3-Embedding-0.6B 输出维度；换模型由 emb_model 指纹门 fail-closed
                 # 兜住，此常量仅作同代脏向量的二道保险丝


def _chunk_hash(text):
    """复用键=块文本 sha256（分块只吃剥离 frontmatter 的 body，updated-only 重存
    天然全命中——MiMo r3 b 实证，无需文档级排除 updated 的复杂化）。"""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _as_list(vec):
    # chroma get 返回 numpy 数组、新嵌入是 list——upsert 前归一防 dtype 混用（MiMo r3 e-3）
    return vec.tolist() if hasattr(vec, "tolist") else list(vec)


def _gpu_watermark():
    """GPU 显存水位（驱动级读数，含全部进程占用）；21.11 尖峰归因用（sysmem 回退与水位强相关）。"""
    try:
        import torch
        free, total = torch.cuda.mem_get_info()
        return f"{(total - free) // 1048576}/{total // 1048576}MiB"
    except Exception:
        return "n/a"


def _gpu_free_cache():
    """释放 torch 显存分配器缓存块，降水位缓解长序列嵌入 sysmem 回退（21.11 坑，陛下拍板②）。"""
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
_embeddings_model = None
_reranker_model = None

# ---- 向量库 / BM25（2026-08-31 上移到服务进程单点持有）----
_stores = {}            # {kb_id: Chroma 实例}
# RLock（CC 审查 B1 修复）：_get_bm25 持锁内会调 _open_store 再取同一把锁，
# threading.Lock 非重入曾致 /bm25 首调即永久死锁（复现脚本 6s 卡死实测）
_store_open_lock = threading.RLock()     # 串行化 chroma 打开/BM25 重建
_bm25_retrievers = {}   # {kb_id: BM25Retriever}（vector_write 后失效重建）
_bm25_gen = {}          # {kb_id: int} 写入代际（S1：构建期间有写则丢弃重建，防陈旧索引）
_chroma_import_ok = None  # None=未试 True/False=导入结果（失败则 /vector_* 持续 503）
_bm25_build_lock = threading.Lock()  # S1 single-flight：并发缓存未命中只放一个构建者（此前预热线程与首查双构建各 ~63s）
_bm25_tokens = {}       # {kb_id: {chunk_id: (文本哈希, 分词串)}} 分词缓存，命中零分词（S1）


def _invalidate_bm25(kb_id):
    """写后失效 BM25 缓存：pop 与代际自增同持锁，与 _get_bm25 构建临界区互斥。"""
    with _store_open_lock:
        _bm25_gen[kb_id] = _bm25_gen.get(kb_id, 0) + 1
        _bm25_retrievers.pop(kb_id, None)


@contextlib.contextmanager
def _cross_process_chroma_lock(timeout=120):
    """与 models.py 会话端共用的 chroma_open.lock 文件锁（CC 审查 S2 补齐）。

    滚动升级窗口内，旧代码会话进程（本地开 chroma、走此锁）与新服务同时开库，
    复刻 2026-08-27 双进程并发开库卡 161s 的事故条件；等锁超时则放弃串行化
    直接打开（与会话端同哲学：绝不死锁）。
    """
    fh = open(_CHROMA_OPEN_LOCK_PATH, "a+b")
    locked = False
    try:
        deadline = time.time() + timeout
        try:
            import msvcrt
            while time.time() < deadline:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.5)
        except ImportError:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            locked = True
        if not locked:
            log("[model-service] 等跨进程 chroma 锁超时，放弃串行化直接打开")
        yield locked
    finally:
        if locked:
            try:
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except (ImportError, OSError):
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _load_models():
    """后台线程：加载 embedding + reranker 并 warmup，成功后置 ready。

    2026-09-04 fp16 定案：4060 8GB 上 Qwen3-Embedding(2.4GB fp32) + reranker
    fp32 顶满显存触发 NVIDIA sysmem 回退，长文档 rerank 实测 49ms→2100ms；
    双 fp16 后参数 3.5→1.75GB。加载后显式验证参数 dtype，防 transformers
    4.56 起 torch_dtype→dtype 更名导致的 fp16 静默失效。
    """
    global _embeddings_model, _reranker_model
    import torch
    device = detect_device()
    use_fp16 = device == "cuda"
    try:
        from sentence_transformers import SentenceTransformer
        log(f"[model-service] 加载嵌入模型 {MODEL_NAME} (device={device}, fp16={use_fp16})...")
        st_kwargs = {"model_kwargs": {"dtype": torch.float16}} if use_fp16 else {}
        st = SentenceTransformer(MODEL_NAME, device=device, **st_kwargs)
        actual = next(st[0].auto_model.parameters()).dtype
        if use_fp16 and actual != torch.float16:
            raise RuntimeError(f"fp16 未生效（实际 {actual}），检查 transformers 版本")

        class _STEmbeddings:
            """SentenceTransformer 薄包装：langchain Embeddings duck-typing 接口。
            langchain_huggingface.HuggingFaceEmbeddings 不支持 client= 注入，
            而 model_kwargs 嵌套传 dtype 在其透传链路上有静默失效风险，故自包装。"""

            def __init__(self, st):
                self._st = st

            def embed_documents(self, texts):
                return self._st.encode([str(t) for t in texts],
                                       normalize_embeddings=True).tolist()

            def embed_query(self, text):
                # Qwen3-Embedding 官方要求：查询侧加 instruct 前缀（模型 prompts
                # 配置里的 "query" 项），文档侧不加——故仅此方法带 prompt_name，
                # 索引向量（embed_documents）不受影响，改前缀无需重建索引
                return self._st.encode(str(text), normalize_embeddings=True,
                                       prompt_name="query").tolist()

        _embeddings_model = _STEmbeddings(st)
    except Exception as e:
        # embedding 是向量检索的根基，加载失败则服务无意义
        log(f"[model-service] 嵌入模型加载失败，服务退出: {e}")
        os._exit(1)

    try:
        log(f"[model-service] 加载 reranker {RERANKER_MODEL} ...")
        if RERANKER_MODEL.startswith("Qwen/Qwen3-Reranker"):
            # Qwen3-Reranker 是因果语言模型，不能走 CrossEncoder；包装类
            # predict(pairs) 接口与 CrossEncoder 兼容，其余调用方零改动
            from qwen3_reranker import Qwen3Reranker
            _reranker_model = Qwen3Reranker(RERANKER_MODEL, device=device)
        else:
            from sentence_transformers import CrossEncoder
            ce_kwargs = {"automodel_args": {"dtype": torch.float16}} if use_fp16 else {}
            _reranker_model = CrossEncoder(RERANKER_MODEL, device=device, **ce_kwargs)
            actual = next(_reranker_model.model.parameters()).dtype
            if use_fp16 and actual != torch.float16:
                # CC 审查问题④修复：fp32 reranker 正是 2100ms sysmem 事故形态，
                # 慢跑比 503 降级（走规则重排）更有害——与嵌入路径同哲学，硬失败
                raise RuntimeError(f"CrossEncoder fp16 未生效（实际 {actual}）")
    except Exception as e:
        # reranker 失败可降级（调用方走规则重排），服务继续提供 embed
        log(f"[model-service] reranker 加载失败（/rerank 将返回 503）: {e}")
        _reranker_model = None

    try:
        with _infer_lock:
            _embeddings_model.embed_query("预热")
            if _reranker_model is not None:
                _reranker_model.predict([("预热", "预热")])
        log("[model-service] warmup 完成")
    except Exception as e:
        log(f"[model-service] warmup 出错（忽略）: {e}")

    _state["ready"] = True
    log("[model-service] 就绪，等待请求")


def _idle_watchdog():
    """空闲自动退出：释放 GPU 显存，下次使用时由调用方自动重新拉起。
    2026-11-09：每 5min 心跳存活戳——服务被外部终止（job 随会话退出/外部安全软件）时
    无告别消失，死后窗口可凭最后心跳界定到分钟级。"""
    last_beat = time.time()
    while True:
        time.sleep(60)
        idle = time.time() - _state["last_request"]
        if time.time() - last_beat >= 300:
            last_beat = time.time()
            log(f"[model-service] 心跳存活 idle={int(idle)}s")
        if idle > MODEL_SERVICE_IDLE_EXIT_SEC:
            log(f"[model-service] 空闲 {int(idle)}s 超过 {MODEL_SERVICE_IDLE_EXIT_SEC}s，自动退出")
            os._exit(0)


# ============================================================================
# 向量库 / BM25（与模型推理共用本进程，chroma 单写者）
# ============================================================================

def _open_store(kb_id, collection="main"):
    """打开（含首次 import langchain_chroma）指定库的 Chroma；失败返回 None。

    collection="main"：默认 collection（langchain 默认名，存量向量都在此，不可改名）；
    collection="sections"：H2 章节级粗索引，同一 persist 目录下的 <kb>_sections collection。
    导入失败（安全软件拦 DLL 等）标记粘性失败，后续 /vector_* 快速 503，
    客户端回退本地路径；重启服务可重试。
    """
    global _chroma_import_ok
    cache_key = f"{kb_id}:{collection}"
    if cache_key in _stores:
        return _stores[cache_key]
    if _chroma_import_ok is False:
        return None
    with _store_open_lock:
        if cache_key in _stores:
            return _stores[cache_key]
        try:
            t0 = time.perf_counter()
            from langchain_chroma import Chroma
            if _chroma_import_ok is None:
                _chroma_import_ok = True
                log(f"[model-service] import langchain_chroma 耗时 {time.perf_counter() - t0:.1f}s（服务常驻，仅此一次）")
            with _cross_process_chroma_lock():
                if collection == "sections":
                    # sections 粗索引：同目录命名 collection，与主库互不干扰
                    store = Chroma(
                        persist_directory=str(kb_vectordb_path(kb_id)),
                        collection_name=f"{kb_id}_sections",
                        embedding_function=_embeddings_model,
                    )
                else:
                    # 主库：不传 collection_name（langchain 默认名），存量向量在此
                    store = Chroma(
                        persist_directory=str(kb_vectordb_path(kb_id)),
                        embedding_function=_embeddings_model,
                    )
        except ImportError as e:
            _chroma_import_ok = False
            log(f"[model-service] langchain_chroma 导入失败（/vector_* 持续 503，重启服务可重试）: {e}")
            return None
        except Exception as e:
            log(f"[model-service] chroma 打开失败（/vector_* 将 503）: {e}")
            return None
        _stores[cache_key] = store
        log(f"[model-service] 已加载库 {cache_key}（服务进程常驻）")
        return store


def _payload_collection(payload):
    """解析请求里的可选 collection 字段（main|sections 白名单），返回 (collection, err)。"""
    col = payload.get("collection") or "main"
    if col not in ("main", "sections"):
        return None, "collection 仅支持 main/sections"
    return col, None


def _jieba_tokenize(text):
    """BM25 preprocess_func：与 bm25_manager 保持一致（jieba 分词，中文必须分词）。"""
    import jieba
    return [w for w in jieba.lcut(text) if w.strip()]


_BM25_TOKEN_SEP = "\x00"  # 分词缓存串的分隔符（jieba 词元不含 NUL）


def _bm25_tokens_for(kb_id, pairs):
    """S1 分词缓存（2026-12-30）：{chunk_id: (文本哈希, 分词串)}，命中零分词。

    P0 实测建索引 35s 里 jieba 分词占 ~96%、BM25Okapi 构造仅 ~1.4s——按块缓存后
    写后重建只对新增/改动块分词。键用 chunk_id + 文本哈希双校验（同位置改文本
    id 不变，靠哈希识别），任何绕过本进程的写入最多造成 miss 重分，不会用错旧分词。
    顺带剔除已删块的旧条目。
    """
    cache = _bm25_tokens.setdefault(kb_id, {})
    fresh, tokens, misses = {}, [], 0
    t0 = time.perf_counter()
    for cid, text, _ in pairs:
        h = hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()
        hit = cache.get(cid)
        if hit and hit[0] == h:
            tok = hit[1].split(_BM25_TOKEN_SEP) if hit[1] else []
        else:
            tok = _jieba_tokenize(text)
            misses += 1
            hit = (h, _BM25_TOKEN_SEP.join(tok))
        fresh[cid] = hit
        tokens.append(tok)
    _bm25_tokens[kb_id] = fresh
    return tokens, misses, time.perf_counter() - t0


def _bm25_tokens_path(kb_id):
    return kb_vectordb_path(kb_id) / "bm25_tokens.pkl"  # vectordb 目录已 gitignore


def _load_bm25_tokens(kb_id):
    """进程内首次构建时从磁盘加载分词缓存（冷启动免 ~35s 全量分词）；损坏/缺失则空缓存。"""
    if kb_id in _bm25_tokens:
        return
    _bm25_tokens[kb_id] = {}
    p = _bm25_tokens_path(kb_id)
    if not p.exists():
        return
    try:
        with open(p, "rb") as f:
            data = pickle.load(f)
        if isinstance(data, dict):
            _bm25_tokens[kb_id] = data
            log(f"[model-service] BM25 分词缓存已加载: {kb_id} ({len(data)} 块)")
    except Exception as e:
        log(f"[model-service] BM25 分词缓存加载失败（忽略，全量分词）: {e}")


def _save_bm25_tokens(kb_id, misses):
    """有新分词才落盘（原子替换）；失败只记日志，不影响检索。"""
    if not misses:
        return
    p = _bm25_tokens_path(kb_id)
    try:
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "wb") as f:
            pickle.dump(_bm25_tokens.get(kb_id, {}), f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, p)
    except Exception as e:
        log(f"[model-service] BM25 分词缓存落盘失败（忽略）: {e}")


def _get_bm25(kb_id):
    """获取服务端 BM25 索引：缓存命中即返回；未命中 single-flight 交给 _build_bm25。"""
    if kb_id in _bm25_retrievers:
        return _bm25_retrievers[kb_id]
    with _bm25_build_lock:  # 并发未命中只放一个构建者，其余等它落缓存（S1）
        if kb_id in _bm25_retrievers:
            return _bm25_retrievers[kb_id]
        return _build_bm25(kb_id)


def _build_bm25(kb_id):
    """从 chroma 全量拉取构建 BM25 索引（vector_write 后失效重建）。

    与 bm25_manager._build_bm25_for_kb 同构；此处不能复用 bm25_manager（它
    import models 会在服务进程内再开一份 chroma）。
    S1 代际护栏：构建读快照期间若有写入（gen 变化），丢弃本次构建重试一轮，
    防止"旧快照索引在写失效之后落缓存"造成的永久陈旧。
    2026-11-09 BM25 出锁（性能治理第一步）：jieba 分词/建索引（~4s 大头）挪出
    _store_open_lock，"gen 检查+落缓存"留在小临界区与 _invalidate_bm25 互斥——
    护栏从冗余保险变承重结构，末段这两步若也出锁会自造"旧索引在 pop 后落缓存"
    的永久陈旧事故。重试 2→3：持续写入期减少假降级。
    2026-12-30 S1/S2：_get_bm25 以 _bm25_build_lock single-flight，并发未命中不再
    重复构建（实测预热线程与首查双构建各 ~63s）；分词结果按块缓存
    （_bm25_tokens_for，建索引 35s 里分词占 ~96%），只对新增/改动块分词；
    失败路径不再缓存 None（此前一次瞬时失败即粘性关闭到下次写入），仅空库判定缓存 None。
    """
    if kb_id in _bm25_retrievers:
        return _bm25_retrievers[kb_id]
    docs = []
    misses = 0
    t_begin = time.perf_counter()  # P0 分段计时（2026-12-30）：等锁/快照/分词/建索引逐次入账
    _load_bm25_tokens(kb_id)       # S1：分词缓存（磁盘→内存），冷启动免全量分词
    for _attempt in range(3):
        t_a = time.perf_counter()
        with _store_open_lock:
            t_lock = time.perf_counter() - t_a
            if kb_id in _bm25_retrievers:
                return _bm25_retrievers[kb_id]
            store = _open_store(kb_id)  # RLock 可重入（B1 修复）
            if store is None:
                return None  # S2：不缓存 None，下次请求再试（此前粘性关闭到下次写入）
            try:
                gen_before = _bm25_gen.get(kb_id, 0)
                t_s = time.perf_counter()
                results = store.get()
                t_snap = time.perf_counter() - t_s
            except Exception as e:
                log(f"[model-service] BM25 快照拉取失败（该库本次 BM25 不可用，下次重试）: {e}")
                return None  # S2：同上，不缓存 None
        # ↑ 小临界区①结束：gen 读 + 快照 get + 开库
        # 锁外重活：构造 Document 列表 + 分词（S1 缓存命中零分词）+ 建索引
        t_b = time.perf_counter()
        try:
            from langchain_community.retrievers import BM25Retriever
            from langchain_core.documents import Document
            from rank_bm25 import BM25Okapi
            pairs = [(i, t, m or {}) for i, t, m in zip(results.get("ids", []), results.get("documents", []),
                                                         results.get("metadatas", [])) if t]
            docs = [Document(page_content=t, metadata=m) for _, t, m in pairs]
            if not docs:
                # 空库判定也要与失效互斥（小临界区②）：gen 未变才缓存 None
                with _store_open_lock:
                    if _bm25_gen.get(kb_id, 0) == gen_before:
                        _bm25_retrievers[kb_id] = None  # 空库：缓存 None 是正确语义
                        return None
                continue  # 构建期间有写，重试
            tokens, misses, t_tok = _bm25_tokens_for(kb_id, pairs)
            # 与 BM25Retriever.from_documents 等价：它内部同样是对分词结果建 BM25Okapi
            retriever = BM25Retriever(vectorizer=BM25Okapi(tokens), docs=docs, k=BM25_POOL_K,
                                     preprocess_func=_jieba_tokenize)
        except Exception as e:
            log(f"[model-service] BM25 构建失败（该库本次 BM25 不可用，下次重试）: {e}")
            return None  # S2：不缓存 None
        t_build = time.perf_counter() - t_b
        # 小临界区②：代际检查+落缓存，与 _invalidate_bm25 的 gen++/pop 互斥
        t_c = time.perf_counter()
        with _store_open_lock:
            t_lock2 = time.perf_counter() - t_c
            if _bm25_gen.get(kb_id, 0) != gen_before:
                log(f"[perf] /bm25 build kb={kb_id} 第{_attempt + 1}次被写打断: 等锁={(t_lock + t_lock2) * 1000:.0f}ms "
                    f"快照={t_snap * 1000:.0f}ms 建索引={t_build * 1000:.0f}ms 块={len(docs)}")
                continue  # 构建期间有写，丢弃本次索引重建
            _bm25_retrievers[kb_id] = retriever
            break
    else:
        log(f"[model-service] BM25 构建 3 次均被写入打断，该库本次 BM25 不可用（下次检索重建）")
        return None
    log(f"[model-service] 已构建 BM25 索引: {kb_id} ({len(docs)} 块，服务常驻)")
    log(f"[perf] /bm25 build kb={kb_id} 第{_attempt + 1}次成功: 等锁={(t_lock + t_lock2) * 1000:.0f}ms "
        f"快照={t_snap * 1000:.0f}ms 分词={t_tok * 1000:.0f}ms(miss={misses}/{len(docs)}) "
        f"建索引={t_build * 1000:.0f}ms 总耗时={(time.perf_counter() - t_begin) * 1000:.0f}ms")
    _save_bm25_tokens(kb_id, misses)
    return retriever


def _preopen_stores():
    """模型就绪后后台预开默认库：首次 import 保温 DLL 缓存 + 首查免开库延迟。

    等待 ready 是因为 Chroma 构造要挂 embedding_function（add_documents 用），
    且预开本身不急——不阻塞任何请求路径。
    """
    deadline = time.time() + 600
    while not _state["ready"] and time.time() < deadline:
        time.sleep(2.0)
    try:
        from config import DEFAULT_SEARCH_KB_IDS, ALLOWED_KB_IDS
        for kb_id in DEFAULT_SEARCH_KB_IDS:
            if kb_id in ALLOWED_KB_IDS and kb_vectordb_path(kb_id).exists():
                _open_store(kb_id)
                _get_bm25(kb_id)
    except Exception as e:
        log(f"[model-service] 预开库失败（忽略，按需懒开）: {e}")


class _Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ping":
            # vector 标志：客户端据此决定向量检索走转发还是本地降级（老服务无此字段）
            self._json({"ready": _state["ready"], "vector": _chroma_import_ok is not False})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        _state["last_request"] = time.time()
        if not _state["ready"]:
            self._json({"error": "model not ready"}, 503)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self._json({"error": f"bad request: {e}"}, 400)
            return

        try:
            if self.path == "/embed":
                texts = [str(t) for t in payload.get("texts", [])]
                if not texts:
                    self._json({"error": "texts 为空"}, 400)
                    return
                t_w0 = time.perf_counter()
                wm = _gpu_watermark()
                with _infer_lock:
                    t_wait = time.perf_counter() - t_w0
                    t_h0 = time.perf_counter()
                    # 服务端分批编码（批 32→8，21.11 缓解①：小批缩激活足迹，防长序列
                    # 在显存高位触发 sysmem 回退），防止直连调用方一次塞超大列表撑爆内存
                    embs = []
                    for i in range(0, len(texts), 8):
                        embs.extend(_embeddings_model.embed_documents(texts[i:i + 8]))
                    t_hold = time.perf_counter() - t_h0
                if len(texts) > 8:
                    _gpu_free_cache()  # 锁外释放缓存块降水位（缓解②）
                # A 埋点（2026-11-09）：锁外打日志（utils.log 带文件 IO，锁内只记 perf_counter）
                log(f"[perf] /embed caller={payload.get('caller', 'unknown')} n={len(texts)} "
                    f"等锁={t_wait * 1000:.0f}ms 持锁={t_hold * 1000:.0f}ms 水位={wm}")
                self._json({"embeddings": embs})
            elif self.path == "/split":
                # 文档切分上移（2026-08-23）：服务端 splitter 常驻热加载，
                # 会话进程写库不再 import torch（冷机实测本地首切 torch 达 122s 超时）。
                # 纯正则 CPU 工作，不占 _infer_lock；必须调 _split_local 防回环。
                body = str(payload.get("body", ""))
                if not body:
                    self._json({"error": "body 为空"}, 400)
                    return
                from preprocessing import _split_local
                chunks = _split_local(body)
                self._json({"chunks": [{"page_content": c.page_content,
                                        "metadata": c.metadata} for c in chunks]})
            elif self.path == "/rerank":
                if _reranker_model is None:
                    self._json({"error": "reranker unavailable"}, 503)
                    return
                pairs = [(str(p[0]), str(p[1])) for p in payload.get("pairs", []) if len(p) >= 2]
                if not pairs:
                    self._json({"error": "pairs 为空"}, 400)
                    return
                t_w0 = time.perf_counter()
                with _infer_lock:
                    t_wait = time.perf_counter() - t_w0
                    t_h0 = time.perf_counter()
                    scores = [float(s) for s in _reranker_model.predict(pairs)]
                    t_hold = time.perf_counter() - t_h0
                log(f"[perf] /rerank caller={payload.get('caller', 'unknown')} n={len(pairs)} "
                    f"等锁={t_wait * 1000:.0f}ms 持锁={t_hold * 1000:.0f}ms 水位={_gpu_watermark()}")
                self._json({"scores": scores})
            elif self.path == "/vector_query":
                t_vq0 = time.perf_counter()  # P0：向量查询耗时入账（此前无埋点）
                kb_id = validate_kb_id(payload.get("kb_id", ""))
                collection, col_err = _payload_collection(payload)
                if collection is None:
                    self._json({"error": col_err}, 400)
                    return
                store = _open_store(kb_id, collection)
                if store is None:
                    self._json({"error": "vector store unavailable"}, 503)
                    return
                emb = payload.get("embedding")
                k = int(payload.get("k", 10))
                where = payload.get("where")
                if not isinstance(emb, list) or not emb:
                    self._json({"error": "embedding 非法"}, 400)
                    return
                try:
                    hits = store.similarity_search_by_vector_with_relevance_scores(emb, k=k, filter=where)
                except TypeError:
                    # 与会话端旧代码同构：老版本 langchain_chroma 不认 filter 关键字
                    hits = store.similarity_search_by_vector_with_relevance_scores(emb, k=k)
                log(f"[perf] /vector_query caller={payload.get('caller', 'unknown')} kb={kb_id} k={k} "
                    f"耗时={(time.perf_counter() - t_vq0) * 1000:.0f}ms n={len(hits)}")
                self._json({"hits": [[d.page_content, d.metadata, float(s)] for d, s in hits]})
            elif self.path == "/vector_get":
                kb_id = validate_kb_id(payload.get("kb_id", ""))
                collection, col_err = _payload_collection(payload)
                if collection is None:
                    self._json({"error": col_err}, 400)
                    return
                store = _open_store(kb_id, collection)
                if store is None:
                    self._json({"error": "vector store unavailable"}, 503)
                    return
                where = payload.get("where")
                results = store.get(where=where) if where else store.get()
                self._json({"ids": results.get("ids", []),
                            "documents": results.get("documents", []),
                            "metadatas": results.get("metadatas", [])})
            elif self.path == "/vector_write":
                kb_id = validate_kb_id(payload.get("kb_id", ""))
                collection, col_err = _payload_collection(payload)
                if collection is None:
                    self._json({"error": col_err}, 400)
                    return
                action = payload.get("action")
                if action not in ("add", "delete"):
                    self._json({"error": "action 仅支持 add/delete"}, 400)
                    return
                if not kb_vectordb_path(kb_id).exists():
                    kb_vectordb_path(kb_id).mkdir(parents=True, exist_ok=True)
                t_open0 = time.perf_counter()
                store = _open_store(kb_id, collection)
                # A 埋点：开库等待单列相位（首开含 msvcrt 跨进程锁，勿并入等推理锁）
                t_open = time.perf_counter() - t_open0
                if store is None:
                    self._json({"error": "vector store unavailable"}, 503)
                    return
                if action == "add":
                    docs_in = payload.get("documents", [])
                    if not docs_in:
                        self._json({"error": "documents 为空"}, 400)
                        return
                    texts = [str(d.get("page_content", "")) for d in docs_in]
                    metas = [d.get("metadata") or {} for d in docs_in]
                    # B2' 代际指纹（MiMo r3 e-2）：服务端单点盖章，所有 add 路径（含无
                    # ids 老客户端）都盖。复用门 fail-closed 前提：指纹缺失/不匹配一律当
                    # miss 全量重嵌——换嵌入模型（哪怕同维，bge→Qwen3 1024 维即史实）
                    # 不静默混代；换模型后每源首写自愈并盖新章
                    for m in metas:
                        m["emb_model"] = MODEL_NAME
                    # S4 幂等：客户端传确定性 uuid5 ids（source+序号）；add_texts 三分支
                    # 实为 collection.upsert（同号覆写），重试幂等天然成立
                    ids = [str(i) for i in payload.get("ids", []) if i]
                    # add-then-prune（2026-10-30 换序防消失）：先写后剪，中断在任何时点
                    # 文档不消失（断在写前=旧内容完整可搜；断在写后=新旧混杂，下次成功
                    # 索引自愈）；单源守卫：全部块同一非空 source 才剪，防误删他源
                    srcs = {m.get("source") for m in metas if m.get("source")}
                    pruned = 0
                    src = None
                    wm = _gpu_watermark()
                    t_wl0 = time.perf_counter()
                    t_wait = t_embed = t_add = t_pget = t_pdel = 0.0
                    reused = -1  # -1=无复用通道（多源/无 ids 老客户端），perf 行不打复用
                    with _write_lock:
                        t_wwait = time.perf_counter() - t_wl0
                        if ids and len(ids) == len(texts):
                            # B2'（MiMo r3 c/e-1）：嵌入前一次 get 取旧块（embeddings+
                            # documents+metadatas），同时产出复用映射与 prune 基线——顶替
                            # 原 upsert 后的 prune_get，写锁内无交错，集合严格等价
                            # （stale = 旧ids − 新ids）。多源写跳过复用与 prune（单源守卫
                            # 同风格，零新逻辑）
                            old_ids = set()
                            old_map = {}
                            if len(srcs) == 1:
                                src = next(iter(srcs))
                                t_g0 = time.perf_counter()
                                got = store.get(where={"source": src}, include=[
                                    "embeddings", "documents", "metadatas"])
                                t_pget = time.perf_counter() - t_g0
                                old_ids = set(got.get("ids", []))
                                # chroma 无命中时 embeddings 返回空 numpy 数组而非
                                # None——`or []` 触发 ndarray 布尔歧义，须显式判 None
                                _emb_rows = got.get("embeddings")
                                if _emb_rows is None:
                                    _emb_rows = []
                                for otext, oemb, ometa in zip(
                                        got.get("documents") or [],
                                        _emb_rows,
                                        got.get("metadatas") or []):
                                    # fail-closed：指纹不匹配或向量异常（维度保险丝）不当复用
                                    if (ometa or {}).get("emb_model") != MODEL_NAME:
                                        continue
                                    if oemb is None or len(oemb) != _EMB_DIM:
                                        continue
                                    old_map[_chunk_hash(otext)] = oemb
                            # 分流：哈希命中复用旧向量零 GPU，miss 才进推理锁批 8 嵌入。
                            # 嵌入是文本纯函数 + 同代指纹门，复用即正确（MiMo r3 c）
                            hs = [_chunk_hash(t) for t in texts]
                            miss = [i for i in range(len(texts)) if hs[i] not in old_map]
                            reused = len(texts) - len(miss)
                            embs = [None] * len(texts)
                            t_il0 = time.perf_counter()
                            if miss:
                                # B1（2026-11-09 第二步）：嵌入仍走 _infer_lock（torch 推理
                                # 串行化不变量），chroma 写出推理锁；写-写互斥由外层
                                # _write_lock 提供，add+prune 原子。S4 幂等不变。
                                with _infer_lock:
                                    t_wait = time.perf_counter() - t_il0
                                    t_e0 = time.perf_counter()
                                    # 批 32→8（21.11 缓解①）：小批缩激活足迹防 sysmem 回退
                                    for j in range(0, len(miss), 8):
                                        batch = miss[j:j + 8]
                                        vecs = _embeddings_model.embed_documents(
                                            [texts[i] for i in batch])
                                        for i, v in zip(batch, vecs):
                                            embs[i] = v
                                    t_embed = time.perf_counter() - t_e0
                                _gpu_free_cache()  # 大写后释放缓存块降水位（缓解②）
                            else:
                                t_wait = time.perf_counter() - t_il0
                            for i in range(len(texts)):
                                if embs[i] is None:
                                    # 命中块回填旧向量（np→list 归一，MiMo r3 e-3）
                                    embs[i] = _as_list(old_map[hs[i]])
                            t_a0 = time.perf_counter()
                            store._collection.upsert(ids=ids, embeddings=embs,
                                                     documents=texts, metadatas=metas)
                            t_add = time.perf_counter() - t_a0
                            if old_ids:
                                stale = [i for i in old_ids if i not in set(ids)]
                                if stale:
                                    t_d0 = time.perf_counter()
                                    store.delete(ids=stale)
                                    t_pdel = time.perf_counter() - t_d0
                                    pruned = len(stale)
                        else:
                            # 无 ids（老客户端）：add_texts 内部生成随机 id，无法集合差剪旧，
                            # 维持纯 add（调用方自行 delete）；仍整段推理锁（保守无拆分收益）
                            t_il0 = time.perf_counter()
                            with _infer_lock:
                                t_wait = time.perf_counter() - t_il0
                                t_a0 = time.perf_counter()
                                store.add_texts(texts, metadatas=metas)
                                t_add = time.perf_counter() - t_a0
                    if pruned:
                        log(f"[model-service] add-then-prune 剪除 {pruned} 旧块 (source={src})")
                    # A 埋点（第一步）+ B1 分相 + 21.11 水位 + B2' 复用率（k/n，miss=进 GPU 块数）
                    _reuse = f" 复用={reused}/{len(texts)}" if reused >= 0 else ""
                    log(f"[perf] /vector_write caller={payload.get('caller', 'unknown')} kb={kb_id} "
                        f"n={len(texts)}{_reuse} 水位={wm} 开库={t_open * 1000:.0f}ms 等写锁={t_wwait * 1000:.0f}ms "
                        f"等锁={t_wait * 1000:.0f}ms 嵌入={t_embed * 1000:.0f}ms "
                        f"upsert={t_add * 1000:.0f}ms prune_get={t_pget * 1000:.0f}ms "
                        f"prune_del={t_pdel * 1000:.0f}ms pruned={pruned}")
                    # BM25 只建在主库上；sections 写入不触发主库 BM25 重建
                    if collection == "main":
                        _invalidate_bm25(kb_id)
                    self._json({"added": len(texts), "pruned": pruned})
                else:
                    ids = [str(i) for i in payload.get("ids", [])]
                    if not ids:
                        self._json({"error": "ids 为空"}, 400)
                        return
                    with _write_lock:  # B1：与 add 同写序，delete 不再与同源 add 竞态交错
                        store.delete(ids=ids)  # 公开 API；会话端已统一 delete(ids=)，同风格
                    if collection == "main":
                        _invalidate_bm25(kb_id)
                    self._json({"deleted": len(ids)})
            elif self.path == "/bm25":
                kb_id = validate_kb_id(payload.get("kb_id", ""))
                query = str(payload.get("query", ""))
                k = int(payload.get("k", 20))
                if not query:
                    self._json({"error": "query 为空"}, 400)
                    return
                t0 = time.perf_counter()
                retriever = _get_bm25(kb_id)
                t1 = time.perf_counter()
                if retriever is None:
                    log(f"[perf] /bm25 caller={payload.get('caller', 'unknown')} kb={kb_id} 503 通道不可用 "
                        f"取索引={(t1 - t0) * 1000:.0f}ms")
                    self._json({"error": "bm25 unavailable"}, 503)
                    return
                docs = retriever.invoke(query)[:k]
                log(f"[perf] /bm25 caller={payload.get('caller', 'unknown')} kb={kb_id} k={k} "
                    f"取索引={(t1 - t0) * 1000:.0f}ms 查询={(time.perf_counter() - t1) * 1000:.0f}ms")
                self._json({"docs": [{"page_content": d.page_content,
                                      "metadata": d.metadata} for d in docs]})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            log(f"[model-service] 处理 {self.path} 出错: {e}")
            self._json({"error": str(e)}, 500)

    def log_message(self, fmt, *args):
        # 静默默认访问日志（stderr 留给生命周期日志）
        pass


class _ModelHTTPServer(ThreadingHTTPServer):
    # HTTPServer 默认 allow_reuse_address=1，Windows 的 SO_REUSEADDR 允许多进程
    # 绑同一端口（曾因此 3 实例并存、各占一份 GPU/显存）。显式关闭后，
    # 第二个实例 bind 即报 WSAEADDRINUSE，端口绑定本身成为跨进程互斥锁
    allow_reuse_address = False


def _opt_out_power_throttling():
    """显式退出 Windows 电源节流（EcoQoS）。S4（2026-12-30，诊断见手册 24.3）。

    看门狗计划任务链拉起的后台进程被系统判为后台负载，线程降到能效核低频运行，
    CPU 侧内核发射开销放大约 5 倍（embed 32→158ms）；节流会被子进程继承，懒重拉
    的 model_service 同样中招（12-30 实测仍 131~135ms）。进程级状态接口读不到
    生效态，验收靠 [perf] /embed 的持锁中位回到 <60ms。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        class _State(ctypes.Structure):
            _fields_ = [("Version", ctypes.c_uint32), ("ControlMask", ctypes.c_uint32),
                        ("StateMask", ctypes.c_uint32)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetProcessInformation.restype = wintypes.BOOL
        state = _State(1, 0x1, 0)  # Version=1；ControlMask=EXECUTION_SPEED；StateMask=0 即关闭节流
        if not k32.SetProcessInformation(wintypes.HANDLE(-1), 4,  # 4 = ProcessPowerThrottling
                                         ctypes.byref(state), ctypes.sizeof(state)):
            raise ctypes.WinError(ctypes.get_last_error())
        log("[model-service] 已退出电源节流（EcoQoS off）")
    except Exception as e:
        log(f"[model-service] 退出电源节流失败（忽略，embed 维持节流态）: {e}")


def main():
    # A0（2026-10-30）：原生崩溃（访问违例等）时打线程栈；stderr 已由 _spawn_service
    # 重定向进 model_service.log。卡死型不归它管（handler 已有异常 log 兜底）
    import faulthandler
    faulthandler.enable()
    _opt_out_power_throttling()  # S4：进程最早处调用，所有线程（含 jieba 分词）受益
    log(f"[model-service] 启动 {MODEL_SERVICE_HOST}:{MODEL_SERVICE_PORT}")
    httpd = None
    # 绑定失败重试：要么另一实例已在跑（重试耗尽后退出，调用方 ping 命中先来者），
    # 要么上一实例刚退出、端口短暂未释放（等一下就能绑上）
    for attempt in range(15):
        try:
            httpd = _ModelHTTPServer((MODEL_SERVICE_HOST, MODEL_SERVICE_PORT), _Handler)
            break
        except OSError as e:
            log(f"[model-service] 端口绑定失败（第 {attempt + 1}/15 次，2s 后重试）: {e}")
            time.sleep(2)
    if httpd is None:
        log("[model-service] 端口持续被占，判定已有实例在跑，本实例退出")
        os._exit(0)
    httpd.daemon_threads = True

    threading.Thread(target=_load_models, daemon=True, name="model-load").start()
    threading.Thread(target=_idle_watchdog, daemon=True, name="idle-watchdog").start()
    threading.Thread(target=_preopen_stores, daemon=True, name="preopen-stores").start()

    log("[model-service] 监听中，后台加载模型...")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
