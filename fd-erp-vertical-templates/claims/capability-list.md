# ERP 对外能力清单（数据派生）

> 由 `scripts/claim_gate.py render` 从 `claims/claims.json`、`claims/planned-surfaces.json`、`publish-record.json` 与 `gaps.json` 生成，勿手改。已交付段只列有证据的能力；规划中段的条数以挂账清单为准（当前 5 条），不认文档里手写的旧数。

## 一、已交付（有证据）

- **复式事件账（agent 拟稿经确认门才成为事实；外部系统事实经导入车道按来源权威直接成为事实；事实按人工确认的过账规则派生分录，缺规则即挂待补、不猜科目；借贷必平由数据库约束强制；分录 append-only；余额确定性重算）**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/migrations/0001_baseline.sql；mcp_tool:submit_proposal；mcp_tool:confirm_proposal；mcp_tool:query_balance
- **stable_id 幂等去重（同源重推只落一次）**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/proposals.py
- **多币种：原币 + 本位币折算，汇率带 as_of 与出处，无出处拒绝**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/migrations/0005_billing_fx_provenance.sql；code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/fx.py
- **对账只读滩头：四类差异含双侧原始引用，对外部系统零写入**  
  证据：mcp_tool:run_reconciliation；mcp_tool:get_recon_report；test:test_missing_and_extra
- **四个行业模板以四件套交付（含农业溯源骨架）（连接器 pack / 舰队蓝图 / 科目映射 / 报表 preset），各件独立版本**  
  证据：asset:templates/crossborder/manifest.json；asset:templates/restaurant-chain/manifest.json；asset:templates/supply-chain/manifest.json
- **扩展件：取价规则 pack（规则带出处）+ 四端页面集 pack（壹座底座契约）**  
  证据：asset:templates/supply-chain/pricing-rules/pack.json；asset:templates/supply-chain/pagesets/pack.json
- **出网单口：商家数据只经连接器运行时读取，模板层不持端点、不发 HTTP、不读凭证**  
  证据：code:fd-erp-vertical-templates/fd_erp_vertical_templates/runtime_client.py；test:test_connector_modules_do_not_import_http_clients
- **连接器三态证据链（目录 provider / 执行器测试 / live 验收），缺一态即未接通**  
  证据：asset:connector-status.json；test:test_kingdee_has_catalog_and_executor_tests_but_no_live
- **分成只产出双方可核对的分成对账单与核对指令，零资金执行面（二清红线）**  
  证据：code:fd-erp-vertical-templates/fd_erp_vertical_templates/recon/shares.py；test:test_share_execution_denied
- **事件计费与计费规则审批（bill_event / approve_billing_rule）**  
  证据：mcp_tool:bill_event；mcp_tool:approve_billing_rule
- **双客群租户隔离：经营数据按租户（cell）隔离，查询闸强制租户列**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/tenancy.py
- **三个行业连接器包已在市场（supply-chain v3 / restaurant-chain v2 / crossborder v2）**  
  证据：release:supply-chain/connector-pack；release:restaurant-chain/connector-pack；release:crossborder/connector-pack
- **业务事件层：经营事实只追加，定型按事件自身周期（日/月/年 + 修订窗）推导而非全局秒数；定型前的修订保留旧值、修订来源与时点；定型后更正只走冲正并与原事件关联；两条车道——外部原始事实写入即是事实，agent 拟稿未过确认门不算事实。**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/migrations/0007_business_events.sql；mcp_tool:ingest_event；mcp_tool:submit_event；mcp_tool:query_events
- **数量面：库存/在途/占用等余额由事件确定性重算，物化值带水位（as_of_event_id）且可全量重算校验；余额是投影产物、不可直写；同一对象维度下单位冲突（kg 与 pcs）拒写而非静默相加。数量只在对象面，账本面只记金额。**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/migrations/0008_objects.sql；mcp_tool:query_object_balance；mcp_tool:project_event
- **过账规则：事件经版本化规则确定性映射为复式分录；规则须审批上线、同一事件类型仅一条生效、升版不重写历史分录；未命中规则的事件挂待补清单、不猜科目、余额不变。**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/migrations/0009_posting_rules.sql；mcp_tool:post_event；mcp_tool:approve_posting_rule
- **事件与分录互为两套真相，二者逐笔对齐可核：以同一 stable_id 比两侧，差异四类（缺失/多余/金额不符/状态不符）各带双侧引用；只读、对外部系统零写入。**  
  证据：code:fd-erp-ledger-mcp/fd_erp_ledger_mcp/recon/adapters.py；mcp_tool:run_reconciliation
- **库存作业车道：入库/出库/调拨/盘点的提交与查询走内核拟稿车道——提交只落 pending 事实、不投影不过账，拍板（确认门 + 投影 + 过账）是独立权限档；出库与调拨先整单核可用量，不足整单拒绝并点名行号与缺口，一行都不写；调拨同单两笔事实（源仓出 + 目的仓入，数量守恒），只拍一侧时整单状态不推进；盘点只对有差异的行出调整事实（盘盈正、盘亏负），账面数读本板块数量面、不接受调用方递来的账面数；单张读面给逐行当前状态（内核车道，不是提交时快照）与按侧汇总，调拨的「半边已确认」看得见。数量面余额是唯一出处，本面不回写外部 WMS。**  
  证据：endpoint:POST /erp/supply-chain/v1/wh/receipts；endpoint:POST /erp/supply-chain/v1/wh/issues；endpoint:POST /erp/supply-chain/v1/wh/transfers；endpoint:POST /erp/supply-chain/v1/wh/stocktakes；endpoint:GET /erp/supply-chain/v1/wh/documents/{ref}；endpoint:POST /erp/supply-chain/v1/wh/documents/{ref}/confirm；code:fd-erp-vertical-api/fd_erp_vertical_api/faces.py；code:fd-erp-vertical-api/fd_erp_vertical_api/pagesets.py
- **售后处置：运营侧接单/审核/完成/驳回，状态只由处置方推进；完成态绑定已确认的库存单据，退货入库/换货出库经库存作业车道产生数量事实；申请与处置动作不直接产生分录**  
  证据：code:fd-erp-vertical-templates/fd_erp_vertical_templates/orchestration.py；endpoint:POST /erp/supply-chain/v1/se/aftersale-requests/{requestId}/complete；test:test_complete_requires_confirmed_matching_inventory
- **农业溯源台账：基地/地块/品种/投入品档案、播种/施肥/打药/采收/加工/出入库记录（修订留痕、作废不删除）、批次与不可枚举公开令牌、匿名溯源页（白名单字段）、安全间隔期硬门与提醒、Excel 导出与二维码**  
  证据：code:fd-erp-vertical-templates/fd_erp_vertical_templates/agriculture.py；code:fd-erp-vertical-api/fd_erp_vertical_api/agriculture_face.py；code:fd-erp-vertical-api/fd_erp_vertical_api/app.py；test:test_safety_interval_blocks_early_harvest
- **餐饮五域切片：中央厨房配方（出成率/逐层工单）、采购三方匹配（只读）、门店排班（工时事实）、会员与储值/积分；明确不提供薪资发放、资金执行、退款/提现、MRP 自动运算**  
  证据：code:fd-erp-vertical-templates/fd_erp_vertical_templates/manufacturing.py；code:fd-erp-vertical-templates/fd_erp_vertical_templates/procurement_match.py；code:fd-erp-vertical-templates/fd_erp_vertical_templates/labor.py；code:fd-erp-vertical-templates/fd_erp_vertical_templates/membership.py；test:test_recipe_yield_expands_requirements；test:test_clean_match_has_no_diffs；test:test_overlapping_assignment_is_rejected；test:test_member_identifier_is_unique

## 二、规划中（5 条，全部来自挂账清单）

| 能力面 | 域 | 端点 | 规划车道 |
| --- | --- | --- | --- |
| supply-chain.cp | dock-slots | `GET /erp/supply-chain/v1/cp/dock-slots` | 仓库作业编排月台资源建模（时段目录 + 占用计算） |
| supply-chain.sp | settlements | `GET /erp/supply-chain/v1/sp/settlements` | 金蝶付款/结算回写 read 面（只读，无任何支付/账户操作） |
| supply-chain.sp | statements | `GET /erp/supply-chain/v1/sp/statements` | 金蝶 provider 往来面拉取（live 验收后同一入口可用）→ 账本内核计算应付 → 单据级对账单派生 + 确认门（内核自平核对 proposal，同 UE 契约） |
| supply-chain.sp | statements | `GET /erp/supply-chain/v1/sp/statements/{statement_id}` | 同 GET /sp/statements |
| supply-chain.sp | statements | `POST /erp/supply-chain/v1/sp/statements/{statement_id}/confirm` | 金额同源到位后确认门=内核自平核对 proposal（超时/失败不假报成功）；异议进处置车道 |

## 三、当前不可用（缺口登记 4 条）

- **银联收款渠道（结算流水只读）**：目录无 unionpay provider；模板层只能声明角色/真 id，不得以自建 HTTP 适配补齐（ADR 0002）（责任仓 open-connector-mt）
- **客户 WMS（库存快照只读，角色绑定 wms）**：目录无任何可映射到角色 wms 的 provider，角色候选集为空 → 安装该角色绑定被阻断（bindings.py）（责任仓 open-connector-mt）
- **客服会话事实回流（Chatwoot 会话关闭 → 事件层 marketing.desk.conversation_closed）**：有真实实例（desk.finddatatech.cloud，crm-desk-bridge 只读五件套）与事件类型登记，但没有把它变成事件层事实的适配器：类型只存在于注册表，仓内零生产代码——不接就是「登记了没人填」的形状（责任仓 paas）
- **渠道订单付款事实回流（Shopify admin / 国内电商只读面 → 事件层 marketing.channel.order_paid）**：连接器目录已有只读面（shopify_admin.orders 等），事件类型也已登记，但没有消费方把付款事实写成事件；本 change 只出契约（类型 + 载荷 + 幂等键约定）（责任仓 open-connector-mt）
