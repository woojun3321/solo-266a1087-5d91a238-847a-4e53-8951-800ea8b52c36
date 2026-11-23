# Census Archive Service

四叉树普查档案的最小读取取数服务。FastAPI + SQLite，`docker compose up` 即可启动。

## 启动

```bash
docker compose up --build
# 文档: http://localhost:8000/docs
```

数据卷 `census-data` 挂在 `/data/archive.sqlite3`；可用 `CENSUS_PORT` 改端口。

本地开发：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
pytest -q
```

## 数据模型

网格逐层四分：根格号为空串 `""`，子格在父格后追加一位 `0`–`3`，最多 12 位。
例如 `""` → `"3"` → `"31"` → `"310"`。格号只含 `0`–`3`，长度即层级。

每个统计期只有一批档案。订正人数时仍要重新提交该期的**完整清单**，
服务只写入与当时生效档案的差异：

- 不带 `replace` 提交已存在的统计期 → `409`，原批不动；
- 带 `replace=true` → 以**落库时实际生效**的档案为基准，只插入新增格、
  删除清单上撤下的格、更新人数有变的格（一次 `BEGIN IMMEDIATE` 事务）；
- 换交成功后整期档案与本次清单完全一致；写入失败自动回滚，原批不动；
- 校验失败（重复格号、非法数字、>12 位、负数人数）→ `422`，原批不动。

`replace=true` 也可用于建立新期。旧库无需迁移脚本：新增的 `version`
列在首次连接时自动补齐（旧期从 1 开始），且所有并发判定都不依赖时间戳。

### 并发换交

- 比对整期清单时只占读快照，**同一期仍可完成另一笔换交**；
- 写出前会在写事务内重新读取当时生效的档案：若另一笔先落库，
  本次按新批重新确定差异并完成换交；
- 并发判定用单调递增的 `version` 而不是时间戳，因此**两笔在同一秒落库**
  也按同样规则处理。每次成功写入都会校验整期档案等于本次清单。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/archive` | 整批交存/换交 |
| `GET` | `/archive/{period}` | 批次元数据 |
| `POST` | `/census/query` | 求覆盖并集人数 + 最简算式 |
| `GET` | `/healthz` | 健康检查 |

### 交存

```bash
curl -X POST localhost:8000/archive -H 'content-type: application/json' -d '{
  "period": "2024",
  "cells": [{"cell": "0", "population": 120}, {"cell": "01", "population": 45}]
}'
```

换交同一统计期时加 `"replace": true`，请求与响应格式不变。
响应中的 `cell_count` / `total_population` 反映换交后的整期档案；
`created_at` 是本次换交的时间。

### 取数

```bash
curl -X POST localhost:8000/census/query -H 'content-type: application/json' -d '{
  "period": "2024",
  "cells": ["00", "02", "03"]
}'
```

```json
{
  "period": "2024",
  "cells": ["00", "02", "03"],
  "expression": "pop(\"0\") - pop(\"01\")",
  "terms": [
    {"cell": "0", "coefficient": 1},
    {"cell": "01", "coefficient": -1}
  ],
  "retrieved_cells": 2,
  "total_population": 75
}
```

- 查询是一组格号，结果按**覆盖并集**计算，重叠格不会重复计数。
- 算式系数可正可负，且只对目录中存在的格取数；返回的 `terms` 就是需要读取的格，
  `retrieved_cells` 为其个数。
- 算式**与人口分布无关**：对任意把人数分配到最细格的方案，算式恒等于目标区域人数。
- 目录与人数读自同一 SQLite 读事务（`snapshot`），一次取数只读**完整的一批**；
  并发换交也不会混批，换交写入失败时仍可查询最近一次成功的档案。
- 无解（请求区域没有可覆盖的档案）时返回 `422` 并列出 `missing_blocks`，提示缺档。

## 求解器

`app/solver.py` 在格号的**前缀树**上做两状态 DP，只在交存的格号与查询格号及其前缀处展开，
绝不枚举 `4^12` 个细格，也不需要读取任何人数即可确定算式。

设 `X(v)` 为根到 `v` 路径上的系数前缀和，则格 `v` 的系数为 `X(v) - X(parent)`，
细格约束为：目标区域内 `X=1`，区域外 `X=0`。任意整数标号钳到 `{0,1}` 不会增加系数非零的格，
故最优解的系数都在 `{-1,0,1}`，DP 每个节点只需记"进入标号"这一位状态，代价为非零系数个数。
无档案可用的子树会被 O(1) 折叠，并作为缺档块报告。
