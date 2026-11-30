# 航空气象情报协作台

观测站、气象中心和签派员协同采集气象观测数据、编制航线预警报告、发布航班简报并进行情报质量评估与归档。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/recovery.py  同步失败恢复（发运批/凭证/回滚协同）接口
│   ├── app/recovery/store.py    受理结果与回滚结论的持久化仓库（原子落盘）
│   ├── app/services/recovery.py 同步恢复领域服务（幂等重试、竞态裁决、重启续办）
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          内存数据仓库与示例数据
│   └── tests/                标准库 unittest 回归测试
├── .gitignore
└── docker-compose.yml
```

## 同步失败恢复（系统集成 ↔ 数据同步）

系统集成回滚下线与数据同步重试可能在途冲突，恢复子系统把**每笔观测受理结果**与
**集成回滚结论**都持久化到 `app/recovery/data/recovery.json`（可用环境变量
`INTEGRATION_RECOVERY_DIR` 指定独立目录），重启后凭同步恢复凭证找回队列处理位置与上次结果。

关键规则：

- 每笔观测受理（含「确认接收前中断」的待确认）即时落盘，每条观测只保留一份处理结果；
- 同批重试幂等：已交付的观测标记「重复已受理」，不重复受理；
- 负责人回滚与接班人同批重试在途时，以先落盘的回滚阶段裁决：
  - **回滚中**：旧目标仍可补投，未完成观测继续交付；
  - **已下线**：在途旧批终止，未完成观测登记「待续办」并交回后续安排，
    结论绝不误记到替换配置；
- 回滚开始后即暂停开立新批次，回滚完成后彻底禁止；替换配置须「已上线」才能承接新单；
- 进程启动时自动把持久化的回滚结论恢复到内存集成表，集成页结论与续办判断保持一致。

主要接口（前缀 `/api/recovery`）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 开立发运批（回滚中/已下线配置会被拒绝） |
| GET | `/batches` | 查回全部持久化发运批，可按 `integration_id` 过滤 |
| GET | `/batches/by-token/{凭证}` | 凭凭证找回队列位置与每笔上次结果 |
| POST | `/batches/by-token/{凭证}/observations` | 单笔受理，`interrupt=true` 模拟确认前中断 |
| POST | `/batches/by-token/{凭证}/retry` | 同批恢复重试（幂等，含回滚竞态裁决） |
| POST | `/batches/by-token/{凭证}/resume` | 数据同步重入原批，判断续办/结束并对齐下线结论 |
| POST | `/integrations/{id}/rollback` | 发起回滚（进入回滚中） |
| POST | `/integrations/{id}/rollback/complete` | 完成回滚（下线，终止在途旧批） |
| GET | `/integrations/{id}/lifecycle` | 回查持久化回滚结论 |
| GET | `/integrations/{id}/replacement-status` | 替换配置是否可接新单 |

回归测试（仅用标准库，无需额外依赖）：

```bash
cd backend && .venv/bin/python -m unittest discover -s tests -v
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 观测站点 | `station` | 站点 | 站点名称、站点代码、经纬度 |
| 气象观测 | `observation` | 观测记录 | 观测站点、气温、气压 |
| 气象报告 | `report` | 报告单 | 报告类型、发布单位、有效时段 |
| 航线预警 | `route_alert` | 预警单 | 航线编号、预警类型、影响航段 |
| 航班简报 | `flight_briefing` | 简报 | 航班号、起降机场、计划时刻 |
| 仪器管理 | `instrument` | 仪器 | 仪器名称、型号规格、安装位置 |
| 数据校准 | `calibration` | 校准记录 | 校准对象、校准方法、原始数值 |
| 质量评估 | `quality` | 评估记录 | 评估对象、评估标准、数据完整率 |
| 情报归档 | `archive` | 归档记录 | 归档编号、情报类型、原始数据 |
| 交叉验证 | `com_audit` | 验证记录 | 验证对象、对比来源、偏差阈值 |
| 趋势分析 | `trend_analysis` | 分析报告 | 分析对象、分析时段、分析指标 |
| 特情记录 | `incident` | 特情 | 特情类型、发生时间、影响程度 |
| 值班日志 | `shift_log` | 日志 | 值班日期、值班人员、接班人员 |
| 设备运维 | `capacity` | 设备 | 设备名称、所属站点、上次保养 |
| 数据同步 | `data_sync` | 同步记录 | 同步来源、同步对象、同步频率 |
| 预警发布 | `notification` | 发布记录 | 预警内容、发布范围、发布渠道 |
| 人员培训 | `training` | 培训记录 | 培训主题、培训对象、培训日期 |
| 手册维护 | `regulation` | 手册 | 手册名称、版本号、修订日期 |
| 系统集成 | `integration` | 集成记录 | 集成对象、对接协议、数据格式 |
| 周期复盘 | `review_cycle` | 复盘记录 | 复盘周期、覆盖范围、数据准确率 |

## 约定

- 全部模块共享 `frontend/src/views/WorkbenchView.vue` 和一套资源路由。
- 后端各业务模块位于 `backend/app/services/`，业务字段及动作由各服务声明。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

