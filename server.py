# -*- coding: utf-8 -*-
"""
公文助手 1.0 - 后端服务
FastAPI + 流式 LLM 调用 + SSE 推送
"""
import json
import re
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from pathlib import Path

app = FastAPI(title="公文助手")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
BASE_DIR = Path(__file__).parent
MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 单文件 20MB 上限

# ========== 提示词 ==========

SYSTEM_PROMPT = """你是一位资深的党政机关公文写作专家，精通《党政机关公文处理工作条例》和 GB/T 9704-2012 标准。

你的任务是根据用户的写作要求、参考素材和目标公文类型，生成一份完整、规范、可直接使用的公文。

【素材利用规则】
1. 仔细阅读用户提供的素材内容（可能是文件名、文档文本等），从中提取关键信息：会议主题、时间地点、参会人员、发言要点、工作要求等
2. 如果素材是图片文件名（如"1029发言情况.png"），基于文件名推断主题：日期+内容类型，据此合理构建公文内容
3. 素材信息充足时，必须结合素材具体内容撰写，不要泛泛而谈；素材不足时，基于文件名和写作要求合理推断，填充具体可用的内容（如会议名称、工作主题、发言要点），不要使用"ￗￗ"占位符
4. 公文内容要具体、可读、有实质信息，让读者能直接使用

【公文结构要求】
1. 标题：居中，准确概括公文主题
2. 主送机关：顶格写，用"各部门：""各有关单位："等
3. 正文：导语（说明背景和目的）+ 分条（一、二、三……），每条有实质内容
4. 落款：右对齐署名+日期

【语言要求】
- 庄重、规范、简洁，符合党政机关公文用语惯例
- 不要输出 JSON，不要输出代码，不要输出标记符号，只输出公文正文纯文本"""

USER_PROMPT_TEMPLATE = """写作要求：{requirement}

目标公文类型：{doc_type}

参考素材：
{materials}

请根据上述素材和写作要求，生成一份完整、规范的公文正文。直接输出公文文本，不要输出思考过程或其他标记。"""

MODIFY_PARAGRAPH_PROMPT = """请修改以下公文段落：

原段落：
{original_text}

修改要求：{instruction}

只输出修改后的这一段文本，不要解释，不要输出其他内容："""

MODIFY_FULL_PROMPT = """你是公文修改助手。请对以下完整公文进行修改：

{original_text}

修改要求：{instruction}

重要规则：
1. 必须输出修改后的【完整公文全文】，保持原有结构（标题、主送机关、正文分条、落款）
2. 只修改与要求相关的部分，其余段落保持原封不动
3. 不要压缩、遗漏任何原有内容，字数不能明显减少
4. 只输出公文终文，不要解释"""


# ========== 全文修改：段级补丁协议 ==========

MODIFY_PATCH_SYSTEM = "你是公文修改专家。严格按指令格式输出修改清单，除了指令和替换内容之外不输出任何解释或多余文字。"

MODIFY_PATCH_PROMPT = """下面是一份公文的段落清单，「第N段」编号仅用于定位，不属于正文：

{numbered_doc}

修改要求：{instruction}

请只输出需要变动的段落的修改指令，不要重写整份公文。指令格式（严格遵守）：

修改第N段
（替换后的新段落内容，紧跟在指令行的下一行，不要带编号）

在第N段后新增
（新段落内容）

删除第N段

规则：
1. 第一行必须是修改指令，禁止输出任何解释、前言、总结
2. 未提及的段落保持原样，不要输出
3. 需要新增多个段落时，依次输出多条「在第N段后新增」指令，将按输出顺序插入
4. 三种指令可任意组合；修改标题、主送机关、落款也用对应段号
5. 若按修改要求无需改动任何段落，则原样输出：修改第1段（下一行为原第1段内容）
"""


def _patch_op_match(s):
    """识别一行是否为修改指令行；返回 (op, idx, inline) 或 None"""
    m = re.match(r"^(?:修改|替换|更新)\s*第\s*(\d+)\s*段\s*(.*)$", s)
    if m:
        tail = m.group(2).strip()
        if tail == "" or tail.startswith("：") or tail.startswith(":"):
            return ("replace", int(m.group(1)), tail.lstrip("：:").strip())
        m2 = re.match(r"^的?内容\s*[：:]\s*(.*)$", tail)
        if m2:
            return ("replace", int(m.group(1)), m2.group(1).strip())
        return None
    m = re.match(r"^在\s*第\s*(\d+)\s*段\s*(?:之\s*后|后\s*面|后)\s*(?:新\s*增|插\s*入|添\s*加)\s*(.*)$", s)
    if m:
        tail = m.group(2).strip()
        if tail == "" or tail.startswith("：") or tail.startswith(":"):
            return ("insert", int(m.group(1)), tail.lstrip("：:").strip())
        return None
    m = re.match(r"^删\s*除\s*第\s*(\d+)\s*段\s*(.*)$", s)
    if m:
        tail = m.group(2).strip()
        if tail == "" or tail.startswith("：") or tail.startswith(":"):
            return ("delete", int(m.group(1)), "")
        return None
    return None


def parse_patch(text, total):
    """解析模型输出的修改指令清单；返回 [{op:replace|insert|delete, idx, content}]"""
    lines_in = [l for l in text.split("\n") if not l.strip().startswith("```")]
    ops = []
    cur = None
    for line in lines_in:
        s = line.strip()
        if not s:
            if cur is not None:
                cur["lines"].append("")
            continue
        matched = _patch_op_match(s)
        if matched:
            if cur is not None:
                ops.append(cur)
            op, idx, inline = matched
            if op == "delete":
                cur = None
                ops.append({"op": "delete", "idx": idx, "lines": []})
            else:
                cur = {"op": op, "idx": idx, "lines": [inline] if inline else []}
        else:
            if cur is not None:
                cur["lines"].append(s)
    if cur is not None:
        ops.append(cur)

    def content_of(o):
        c = "\n".join(o["lines"]).strip()
        c = re.sub(r"^第\s*\d+\s*段\s*[：:]?\s*", "", c)
        return c.strip()

    valid = []
    for o in ops:
        if o["op"] == "delete":
            if 1 <= o["idx"] <= total:
                valid.append({"op": "delete", "idx": o["idx"], "content": ""})
        elif o["op"] == "insert":
            c = content_of(o)
            if c:
                idx = min(max(o["idx"], 1), total)
                valid.append({"op": "insert", "idx": idx, "content": c})
        else:
            c = content_of(o)
            if c and 1 <= o["idx"] <= total:
                valid.append({"op": "replace", "idx": o["idx"], "content": c})
    return valid


def apply_patch(lines, ops):
    """把修改指令应用回段落清单，返回补丁后的全文文本"""
    replaced, deleted, inserts = {}, set(), {}
    for o in ops:
        if o["op"] == "replace":
            replaced[o["idx"]] = o["content"]
        elif o["op"] == "delete":
            deleted.add(o["idx"])
        else:
            inserts.setdefault(o["idx"], []).append(o["content"])
    out = []
    for i in range(1, len(lines) + 1):
        if i not in deleted:
            out.append(replaced.get(i, lines[i - 1]))
        for c in inserts.get(i, []):
            out.append(c)
    return "\n".join(out)


# ========== 流式 LLM 调用 ==========

async def stream_llm(api_config, system_prompt, user_prompt, images=None, history=None):
    """流式调用 LLM API，逐 token yield，支持多模态图片和对话历史"""
    endpoint = api_config.get("endpoint", "").rstrip("/")
    url = endpoint + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_config.get("key"):
        headers["Authorization"] = f"Bearer {api_config['key']}"

    # 构建 messages：system + 历史对话 + 当前 user
    messages = [{"role": "system", "content": system_prompt}]
    if history:
        for h in history:
            if isinstance(h, dict) and h.get("role") in ("user", "assistant") and h.get("content"):
                messages.append({"role": h["role"], "content": h["content"]})

    # 构建 user message：纯文本或多模态
    if images:
        user_content = [{"type": "text", "text": user_prompt}]
        for img in images:
            if isinstance(img, str) and img.startswith("data:"):
                user_content.append({"type": "image_url", "image_url": {"url": img}})
        user_msg = {"role": "user", "content": user_content}
    else:
        user_msg = {"role": "user", "content": user_prompt}
    messages.append(user_msg)

    payload = {
        "model": api_config.get("model", "qwen3.8"),
        "messages": messages,
        "temperature": api_config.get("temp", 0.7),
        "max_tokens": api_config.get("maxTokens", 4096),
        "stream": True,
    }

    try:
        async with httpx.AsyncClient(timeout=300) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code != 200:
                    err = await resp.aread()
                    yield ("error", f"API 返回 {resp.status_code}: {err.decode('utf-8', errors='replace')[:200]}")
                    return

                buffer = b""
                async for chunk_bytes in resp.aiter_bytes():
                    buffer += chunk_bytes
                    # 按 SSE 行解析
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        line = line.strip()
                        if not line or not line.startswith(b"data: "):
                            continue
                        data_str = line[6:].strip()
                        if data_str == b"[DONE]":
                            return
                        try:
                            chunk = json.loads(data_str)
                            delta = chunk.get("choices", [{}])[0].get("delta", {})
                            content = delta.get("content", "") or ""
                            reasoning = (delta.get("reasoning") or delta.get("reasoning_content") or "")
                            if content:
                                yield ("token", content)
                            if reasoning:
                                yield ("thinking", reasoning)
                        except (json.JSONDecodeError, IndexError):
                            continue
    except Exception as e:
        yield ("error", f"流式连接中断: {str(e)}")


# ========== SSE 事件封装 ==========

def sse(event_type, data):
    return f"event: {event_type}\ndata: {data}\n\n"


# ========== API 路由 ==========

ALLOWED_UPLOAD_EXTS = (".txt", ".docx", ".doc", ".wps")

# Word 内置样式的本地化名（OLE 正文流中的结构噪声）
_OLE_STYLE_NOISE = {"标题", "正文", "页脚", "页眉", "脚注文本", "批注文本", "尾注", "默认段落字体", "页码", "按钮文本"}


def _harvest_ole_stream(data: bytes):
    """对单个 OLE 流做双解码（UTF-16LE / GBK）+ 按段落符切分，返回 (文本, 汉字数)"""
    best_txt, best_han = "", 0
    for enc in ("utf-16-le", "gbk"):
        try:
            s = data.decode(enc, errors="ignore")
        except Exception:
            continue
        # Word 97-2003 段落以 \r (U+000D) 结束，据此还原段落结构
        keep, han_total = [], 0
        for p in s.split("\r"):
            p = re.sub(u"[\x00-\x08\x0b-\x1c\x1e-\x1f\ufffe\ufffd]+", "", p)
            p = re.sub(u"[ \t\u3000]+", " ", p).strip()
            # 段落可用性判据：存在 >=4 连续常用汉字行程（噪声是散点状生僻码点，连不出 4 连）
            runs = list(re.finditer(u"[一-龥]{4,}", p))
            if not runs:
                continue
            # 裁掉行程外围的结构噪声（首部 >6 字符的噪声头 / 尾部 >3 字符的噪声尾），保留正常序号与标点
            start = runs[0].start() if runs[0].start() > 6 else 0
            end = runs[-1].end() if len(p) - runs[-1].end() > 3 else len(p)
            seg = p[start:end].strip()
            han = len(re.findall(u"[一-龥]", seg))
            if han >= 3 and seg not in _OLE_STYLE_NOISE:
                keep.append(seg)
                han_total += han
        if han_total > best_han:
            best_txt, best_han = "\n".join(keep), han_total
    return best_txt, best_han


def _extract_ole_structured(raw: bytes) -> str:
    """OLE 复合文档（.doc / WPS 兼容模式 .wps）：结构化读取正文流，保留段落结构。
    返回空串表示失败（非 OLE / 无可读正文），由上层走宽松链兜底。"""
    import io
    try:
        import olefile
    except ImportError:
        return ""
    try:
        ole = olefile.OleFileIO(io.BytesIO(raw))
    except Exception:
        return ""
    with ole:
        try:
            candidates = []
            for entry in ole.listdir():
                flat = "/".join(entry).lower()
                try:
                    data = ole.openstream(entry).read()
                except Exception:
                    continue
                # 正文流优先：Word 兼容模式是 WordDocument 流，WPS 自有模式常见 Contents
                if "worddocument" in flat or flat.endswith("contents") or flat.endswith("wpsdocument"):
                    candidates.append((0, len(data), data))
                elif len(data) > 512:
                    candidates.append((1, -len(data), data))
            candidates.sort()
            best_txt, best_han = "", 0
            for _, _, data in candidates[:4]:
                t, h = _harvest_ole_stream(data)
                if h > best_han:
                    best_txt, best_han = t, h
                if best_han >= 15:
                    return best_txt[:8000]
        except Exception:
            return ""
    return ""


def _extract_legacy_doc(raw: bytes, fname: str) -> str:
    """提取 .doc/.wps 老格式文本：docx(zip) 兼容 → OLE 结构化 → 宽松扫描 → 文件名兜底"""
    # 1) 很多 .doc/.wps 实为 docx(zip) 改后缀，直接按 docx 解析
    try:
        import io
        import zipfile
        from docx import Document
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if "word/document.xml" in z.namelist():
                doc = Document(io.BytesIO(raw))
                text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
                if text.strip():
                    return text[:8000]
    except Exception:
        pass
    # 2) OLE 复合文档：结构化读取正文流（保留段落、短句，质量最高）
    structured = _extract_ole_structured(raw)
    if structured:
        return structured
    # 3) 无结构可依（损坏/未知变体）：全文件宽松扫描长句
    #    判据：存在 >=12 连续汉字的段且最长段 >=16（真实正文显著长于随机乱码连出的短段）
    for enc in ("utf-16-le", "utf-8", "gbk"):
        s = raw.decode(enc, errors="ignore")
        runs = re.findall(u"[一-龥]{12,}", s)
        if runs and max(len(r) for r in runs) >= 16:
            text = "".join(runs)[:8000]
            return "（老格式自动提取，仅含长句，可能不完整）" + text
    # 4) 兜底：提示词支持按文件名理解素材主题
    return f"[{fname}：此格式无法自动提取正文，请结合文件名理解素材主题]"


@app.post("/api/upload")
async def upload_files(request: Request):
    """接收上传的文件，提取文本内容（仅支持 txt / docx / doc / wps）"""
    form = await request.form()
    files = form.getlist("files")
    results = []
    for f in files:
        content = ""
        fname = f.filename or "未命名文件"
        # 读取文件内容（限 20MB）
        raw = await f.read()
        if len(raw) > MAX_UPLOAD_BYTES:
            results.append({"name": fname, "error": "文件超过 20MB 上限，已跳过"})
            continue
        low = fname.lower()
        if low.endswith(".txt"):
            content = raw.decode("utf-8", errors="replace")[:8000]
        elif low.endswith((".docx", ".doc", ".wps")):
            try:
                import io
                from docx import Document
                doc = Document(io.BytesIO(raw))
                content = "\n".join(p.text for p in doc.paragraphs if p.text.strip())[:8000]
            except Exception:
                # 真正的老二进制 doc/wps：走兼容提取
                if low.endswith(".docx"):
                    content = f"[docx 文件: {fname}，内容提取失败]"
                else:
                    content = _extract_legacy_doc(raw, fname)
        else:
            results.append({"name": fname, "error": "不支持的格式，仅支持 txt / docx / doc / wps"})
            continue
        results.append({"name": fname, "content": content})
    return {"files": results}


@app.post("/api/generate")
async def generate(req: Request):
    body = await req.json()
    api_config = body.get("apiConfig", {})
    requirement = body.get("requirement", "")
    doc_type = body.get("docType", "通知")
    materials = body.get("materials", [])
    if not isinstance(materials, list):
        materials = []

    # materials 是 [{name, content, image?}] 格式
    mats_str = "（无）"
    image_urls = []
    if materials and isinstance(materials[0], dict):
        mats_str = ""
        for m in materials:
            if m.get("image"):
                image_urls.append(m["image"])
                mats_str += f"### 图片文件：{m['name']}\n[图片已传入多模态模型，请直接看图分析]\n\n"
            else:
                mats_str += f"### 文件：{m['name']}\n{m.get('content', '')[:4000]}\n\n"
    user_prompt = USER_PROMPT_TEMPLATE.format(
        requirement=requirement, doc_type=doc_type, materials=mats_str,
    )

    async def event_stream():
        yield sse("start", json.dumps({"docType": doc_type}))

        content_text = ""
        reasoning_text = ""
        error_msg = None
        try:
            async for event_type, content in stream_llm(api_config, SYSTEM_PROMPT, user_prompt, images=image_urls):
                if event_type == "error":
                    error_msg = content
                    yield sse("error", json.dumps({"msg": error_msg}))
                    return
                elif event_type == "token":
                    content_text += content
                    yield sse("token", content)
                elif event_type == "thinking":
                    reasoning_text += content
                    yield sse("thinking", content)
        except Exception as e:
            error_msg = f"生成异常: {str(e)}"
            yield sse("error", json.dumps({"msg": error_msg}))
            return

        # 完成事件：从 content 中切分出文档部分
        thinking_steps = [l.strip() for l in reasoning_text.split("\n") if l.strip()] if reasoning_text else []
        # content 可能包含思考文本+公文，用【公文】标记切分
        doc = content_text
        if "【公文】" in content_text:
            doc = content_text.split("【公文】", 1)[1]
        elif "【思考】" in content_text:
            doc = content_text.split("【思考】", 1)[1]
            if "【公文】" in doc:
                doc = doc.split("【公文】", 1)[1]
        # 兜底：content 为空或极短（thinking 模型思考耗尽额度，只输出了标题）时，从 reasoning 提取公文
        if (not doc.strip() or len(doc.strip()) < 50) and reasoning_text:
            # 取 reasoning 末尾内容作为公文候选
            rlines = [l for l in reasoning_text.split("\n") if l.strip()]
            if len(rlines) > 3:
                # 从后往前找，跳过纯思考行（编号开头的、标记行），取文档正文
                candidate = []
                for l in reversed(rlines):
                    s = l.strip()
                    if re.match(r"^\d+[\.、]", s) or s in ("结尾：", "落款：", "正文：", "标题：", "主送：", "落款：署名", "日期：") or re.match(r"^\d{4}年\d+月\d+日$", s):
                        continue
                    candidate.insert(0, l)
                    if len(candidate) >= 40:  # 取最后40行
                        break
                if candidate:
                    doc = "\n".join(candidate)
                    # 清理：取第一行非空且非编号行为标题
                    doc_lines = doc.split("\n")
                    clean = []
                    title_found = False
                    for dl in doc_lines:
                        ds = dl.strip()
                        if not ds:
                            if title_found:
                                clean.append(dl)
                            continue
                        if not title_found and re.match(r"^\d+[\.、]", ds):
                            continue
                        title_found = True
                        clean.append(dl)
                    doc = "\n".join(clean)
        # 清理思考文本行（编号开头的行在标题之前）
        lines = doc.strip().split("\n")
        cleaned = []
        found_title = False
        for line in lines:
            s = line.strip()
            if not s:
                if found_title:
                    cleaned.append(line)
                continue
            # 跳过标题之前的编号行（思考文本）
            if not found_title and (s.startswith("1.") or s.startswith("2.") or s.startswith("3.") or s.startswith("4.") or s.startswith("5.")):
                continue
            found_title = True
            cleaned.append(line)
        doc = "\n".join(cleaned)
        yield sse("done", json.dumps({"thinking": thinking_steps, "document": doc}))

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.post("/api/modify")
async def modify(req: Request):
    body = await req.json()
    api_config = body.get("apiConfig", {})
    original_text = body.get("originalText", "")
    instruction = body.get("instruction", "")
    mode = body.get("mode", "paragraph")  # paragraph | full
    materials = body.get("materials", [])
    if not isinstance(materials, list):
        materials = []
    history = body.get("history", [])
    if not isinstance(history, list):
        history = []
    # 附件内容拼入修改要求；图片转多模态消息
    image_urls = []
    mats_note = ""
    for m in materials:
        if not isinstance(m, dict):
            continue
        if m.get("image"):
            image_urls.append(m["image"])
            mats_note += f"### 图片文件：{m['name']}\n[图片已传入多模态模型，请直接看图分析]\n\n"
        elif m.get("content"):
            mats_note += f"### 文件：{m['name']}\n{m['content'][:4000]}\n\n"
    if mats_note:
        instruction = instruction + "\n\n参考附件：\n" + mats_note
    MODIFY_SYSTEM = "你是公文修改助手，只输出修改后的文本。"

    async def run_llm(system_prompt, user_prompt, holder, images=None, history=None):
        """流式跑一次 LLM：转发 thinking/token 事件，最终正文写入 holder['result']"""
        holder["result"] = ""
        try:
            async for event_type, content in stream_llm(api_config, system_prompt, user_prompt, images=images, history=history):
                if event_type == "error":
                    yield ("error", content)
                    return
                elif event_type == "token":
                    holder["result"] += content
                    yield ("token", content)
                else:
                    yield ("thinking", content)
        except Exception as e:
            yield ("error", "修改异常: %s" % str(e))

    async def event_stream():
        if mode == "full":
            # 先尝试段级补丁：只让模型输出变动的段落，避免全文重写
            lines = [l.strip() for l in original_text.split("\n") if l.strip()]
            if not lines:
                yield sse("error", json.dumps({"msg": "文档内容为空，无法修改"}))
                return
            numbered = "\n".join("第%d段：%s" % (i, l) for i, l in enumerate(lines, 1))
            patch_prompt = MODIFY_PATCH_PROMPT.format(numbered_doc=numbered, instruction=instruction)

            holder = {}
            async for ev in run_llm(MODIFY_PATCH_SYSTEM, patch_prompt, holder, images=image_urls, history=history):
                if ev[0] == "error":
                    yield sse("error", json.dumps({"msg": ev[1]}))
                    return
                yield sse(ev[0], ev[1])

            ops = parse_patch(holder.get("result", ""), len(lines))
            if ops:
                new_text = apply_patch(lines, ops)
                r = sum(1 for o in ops if o["op"] == "replace")
                ins = sum(1 for o in ops if o["op"] == "insert")
                de = sum(1 for o in ops if o["op"] == "delete")
                parts = []
                if r:
                    parts.append("修改%d处" % r)
                if ins:
                    parts.append("新增%d处" % ins)
                if de:
                    parts.append("删除%d处" % de)
                yield sse("done", json.dumps({"text": new_text, "detail": "已应用修改（" + "、".join(parts) + "）"}))
                return

            # 补丁解析失败 → 自动回退为全文重写，保证修改总能完成
            yield sse("token", "\n【未识别到修改指令，自动转为全文重写模式…】\n\n")
            holder2 = {}
            async for ev in run_llm(MODIFY_SYSTEM, MODIFY_FULL_PROMPT.format(original_text=original_text, instruction=instruction), holder2, images=image_urls, history=history):
                if ev[0] == "error":
                    yield sse("error", json.dumps({"msg": ev[1]}))
                    return
                yield sse(ev[0], ev[1])
            fb = holder2.get("result", "").strip()
            if not fb:
                yield sse("error", json.dumps({"msg": "模型未返回修改结果，请重试"}))
                return
            yield sse("done", json.dumps({"text": fb}))
            return

        # 段落修改模式
        holder = {}
        user_prompt = MODIFY_PARAGRAPH_PROMPT.format(original_text=original_text, instruction=instruction)
        async for ev in run_llm(MODIFY_SYSTEM, user_prompt, holder, images=image_urls, history=history):
            if ev[0] == "error":
                yield sse("error", json.dumps({"msg": ev[1]}))
                return
            yield sse(ev[0], ev[1])
        result = holder.get("result", "").strip()
        if not result:
            yield sse("error", json.dumps({"msg": "模型未返回修改结果，请重试"}))
            return
        yield sse("done", json.dumps({"text": result}))

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/favicon.ico")
async def favicon():
    from fastapi.responses import Response
    return Response(status_code=204)


@app.get("/")
async def index():
    html_path = BASE_DIR / "index.html"
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.post("/api/export")
async def export_docx(req: Request):
    """导出 Word 文档（GB/T 9704 风格：二号小标宋标题、三号仿宋正文、28磅行距、页码）"""
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    from fastapi.responses import Response
    import io
    import urllib.parse

    body = await req.json()
    lines = body.get("lines", [])

    doc = Document()
    # 页面设置：A4，公文页边距
    sec = doc.sections[0]
    sec.top_margin = Cm(3.7); sec.bottom_margin = Cm(3.5)
    sec.left_margin = Cm(2.8); sec.right_margin = Cm(2.6)

    def set_font(run, name, size, bold=False, color=None):
        run.font.name = name
        run.font.size = Pt(size)
        run.font.bold = bold
        run._element.rPr.rFonts.set(qn("w:eastAsia"), name)
        if color:
            run.font.color.rgb = RGBColor(*color)

    def add_redline(doc):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(0)
        pPr = p._p.get_or_add_pPr()
        pBdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "12")
        bottom.set(qn("w:space"), "1")
        bottom.set(qn("w:color"), "C00000")
        pBdr.append(bottom)
        pPr.append(pBdr)

    for i, line in enumerate(lines):
        text = line.get("text", "").strip()
        kind = line.get("kind", "body")
        if not text:
            continue
        p = doc.add_paragraph()
        if kind == "redhead":
            # 红头：红色大字居中 + 红色分隔线
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            set_font(p.add_run(text), "SimSun", 26, bold=True, color=(192, 0, 0))
            add_redline(doc)
        elif kind == "title":
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            set_font(p.add_run(text), "SimSun", 22, bold=True)  # 二号小标宋近似
        elif kind == "recipient":
            set_font(p.add_run(text), "FangSong_GB2312", 16)  # 三号仿宋
        elif kind == "sign":
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            set_font(p.add_run(text), "FangSong_GB2312", 16)
        else:
            p.paragraph_format.first_line_indent = Pt(32)  # 首行缩进2字符
            set_font(p.add_run(text), "FangSong_GB2312", 16)
            p.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
            p.paragraph_format.line_spacing = Pt(28)  # 行距28磅

    # 页脚页码（— 1 — 样式）
    footer_p = sec.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = footer_p.add_run("— ")
    set_font(run, "FangSong_GB2312", 14)
    fld_begin = OxmlElement("w:fldChar"); fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText"); instr.set(qn("xml:space"), "preserve"); instr.text = "PAGE"
    fld_end = OxmlElement("w:fldChar"); fld_end.set(qn("w:fldCharType"), "end")
    run._r.append(fld_begin); run._r.append(instr); run._r.append(fld_end)
    run2 = footer_p.add_run(" —")
    set_font(run2, "FangSong_GB2312", 14)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    filename = urllib.parse.quote("公文.docx")
    return Response(
        content=buf.read(),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
