# 公文助手（gongwen-assistant）

面向党政机关的对话式公文写作工作台：说要求、传素材，按《党政机关公文处理工作条例》与 GB/T 9704-2012 标准生成可直接使用的公文成稿。

## 功能

- **对话式生成**：输入写作要求 + 可选参考模板 / 写作素材，选择文种（通知、报告、请示、纪要、函、方案、总结、讲话稿等 9 类），流式生成全文
- **附件解析**：支持 txt / docx / doc / wps（模板限 1 份、素材限 3 份；.doc/.wps 老格式做了 OLE 结构化提取与多层兼容）
- **思考过程可视**：兼容思考模型（reasoning / reasoning_content 双字段），思考流实时展示
- **段落级修改**：点选任意段落发起修改 / 删除；对话修改携带任务级上下文
- **国标导出**：GB/T 9704-2012 排版 Word 导出，红头可选
- **历史任务**：浏览器本地保存最近 20 条，可恢复继续编辑
- **模型即插即用**：任意 OpenAI 兼容 API（endpoint / key / model / 温度 / 最大 Token 在设置页配置，存于浏览器 localStorage，服务端不落任何用户数据）

## 技术栈

- 后端：Python + FastAPI + Uvicorn（SSE 流式，代理调用 OpenAI 兼容接口；python-docx 导出；olefile 解析 OLE 老格式）
- 前端：单文件 HTML / CSS / JS（无构建依赖，党政机关视觉风格）

## 本地运行

```bash
pip install -r requirements.txt
python -m uvicorn server:app --host 0.0.0.0 --port 8000
# 浏览器打开 http://127.0.0.1:8000，右上角配置 API 后即可使用
```

Windows 用户可直接双击 `start.bat`。

## 目录结构

```
├── server.py          # FastAPI 后端：附件解析 / SSE 生成代理 / Word 导出
├── index.html         # 单文件前端（首页 + 工作台）
├── requirements.txt   # Python 依赖
└── start.bat          # Windows 一键启动
```

## 说明

- API Key 仅保存在使用者自己浏览器的 localStorage，不上传、不落盘
- 生成质量取决于所配置的大模型，建议配置质量较好的模型用于正式公文场景

## License

Apache License 2.0
