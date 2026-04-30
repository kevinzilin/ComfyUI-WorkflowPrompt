# ComfyUI-WorkflowPrompt

[中文](#中文使用说明) | [English](#english-documentation)

让你用“工作流文件名”来提交任务，而不是把整份 prompt JSON 塞进 `/prompt`。

它会把 **UI 版本工作流**（`nodes/links/widgets_values` 结构）自动转换成 **API 版本 prompt**（`{ nodeId: { class_type, inputs } }` 结构），并在提交前调用 ComfyUI 的 `validate_prompt` 做校验，确保**格式正确、流程能跑**。

---

## 中文使用说明

### 1. 你能用它做什么？

- 通过一个新接口提交任务：`POST /prompt_workflow`
- 只传 `workflowName`（工作流文件名/相对路径），后端自己去找工作流
- 支持对工作流里的某些节点参数做“点改”（`nodeInfoList`）
- 支持把 `extra_data` 原样传入队列（可配合回调插件等）
- 如果工作流是 UI 版，会自动转成 API prompt，并（可选）保存到插件目录做缓存

### 2. 安装方式（插件）

把本仓库放到：

`ComfyUI/custom_nodes/ComfyUI-WorkflowPrompt`

目录结构至少应包含：

- `__init__.py`
- `workflow_prompt_api.py`

然后重启 ComfyUI。

### 3. 工作流文件查找规则

接口里传入的 `workflowName` 会按下面规则找文件（只允许 `.json`）：

1. 优先：`ComfyUI/custom_nodes/ComfyUI-WorkflowPrompt/workflows/<workflowName>.json`
2. 其次：`ComfyUI/user/default/workflows/`（支持子文件夹递归查找同名文件）

如果找到的是 UI 版工作流，会转换为 API prompt，并写入插件目录 `workflows/` 作为缓存（存在同名文件会自动备份一份 `.bak.json`）。

### 4. 接口：POST /prompt_workflow

#### 4.1 请求体字段

最小请求体：

```json
{
  "workflowName": "你的工作流文件名.json"
}
```

完整字段（常用）：

```json
{
  "workflowName": "工作流名称",
  "prompt_id": "可选，不传就自动生成",
  "client_id": "可选",
  "partial_execution_targets": ["可选"],
  "nodeInfoList": [
    {
      "nodeId": "3",
      "fieldName": "seed",
      "fieldValue": 123
    }
  ]
}
```

支持额外信息，原封不动传入回调地址：

```json
{
  "workflowName": "工作流名称",
  "prompt_id": "可选，不传就自动生成",
  "client_id": "可选",
  "partial_execution_targets": ["可选"],
  "nodeInfoList": [
    {
      "nodeId": "3",
      "fieldName": "seed",
      "fieldValue": 123
    }
  ],
  "extra_data": {
    "callback_url": "http://127.0.0.1:9000/callback",
    "callback_headers": { "x-token": "abc" },
    "callback_context": { "bizId": "xxx" }
  }
}
```

#### 4.2 nodeInfoList（严格模式）

如果你传了 `nodeInfoList`，插件会做“严格检查”：

- `nodeId` 必须存在
- `fieldName` 必须是该节点 inputs 里的字段
- 否则直接返回 400，阻止入队

这能避免“改错字段导致跑出来结果不对还不报错”的情况。

#### 4.3 返回值

成功时：

```json
{
  "prompt_id": "xxxx",
  "number": 1,
  "node_errors": {},
  "nodeInfoErrors": []
}
```

失败时（例如校验失败）：

```json
{
  "error": "xxx",
  "node_errors": { },
  "nodeInfoErrors": [ ],
  "prompt_id": "xxxx"
}
```

### 5. “UI→API”转换做了哪些关键处理？

下面这些点，都是为了让转换后的 prompt 更接近 Web 端“导出(API)”的结果，并且能正确运行：

- 折叠中转节点：`Reroute` 以及 `mode=4`（旁路/禁用）节点会被当作“管道”，连线会一直追溯到真正来源
- 处理 `*seed` 控件的“额外一项”：某些节点（如 `KSampler` / `KSamplerAdvanced`）在 UI 的 `widgets_values` 里会夹一个 `fixed/randomize/...` 控制项，API prompt 不需要它，转换时会自动跳过，避免字段整体错位
- 兼容部分节点的 UI 特例：例如 `easy showAnything` 在 UI 文件里可能没有把文本标成 widget，但 `widgets_values` 有内容，转换时会补到 `inputs.text`

---

## English Documentation

### What is this?

`ComfyUI-WorkflowPrompt` adds a new endpoint so you can enqueue jobs by **workflow file name**, instead of sending the whole API prompt JSON to `/prompt`.

It can also convert a **UI workflow** JSON (`nodes/links/widgets_values`) into the **API prompt** JSON (`{ nodeId: { class_type, inputs } }`), and then calls ComfyUI `validate_prompt` before enqueueing to ensure the prompt is valid.

### Installation

Place this folder into:

`ComfyUI/custom_nodes/ComfyUI-WorkflowPrompt`

Required files:

- `__init__.py`
- `workflow_prompt_api.py`

Restart ComfyUI.

### Workflow search order

`workflowName` will be resolved in this order:

1. `ComfyUI/custom_nodes/ComfyUI-WorkflowPrompt/workflows/<workflowName>.json`
2. `ComfyUI/user/default/workflows/` (recursive search by filename)

If the file is a UI workflow, it will be converted to API prompt and saved into the plugin `workflows/` directory as a cache (existing file will be backed up as `.bak.json`).

### API: POST /prompt_workflow

Minimal body:

```json
{
  "workflowName": "your_workflow.json"
}
```

Common fields:

```json
{
  "workflowName": "your_workflow.json",
  "prompt_id": "optional",
  "client_id": "optional",
  "partial_execution_targets": ["optional"],
  "nodeInfoList": [
    { "nodeId": "3", "fieldName": "seed", "fieldValue": 123 }
  ],
  "extra_data": {
    "callback_url": "http://127.0.0.1:9000/callback",
    "callback_headers": { "x-token": "abc" },
    "callback_context": { "bizId": "xxx" }
  }
}
```

### Strict nodeInfoList

If `nodeInfoList` is provided, the plugin enforces strict checks:

- `nodeId` must exist
- `fieldName` must exist in the node inputs

Otherwise it returns HTTP 400 and will not enqueue the job.
