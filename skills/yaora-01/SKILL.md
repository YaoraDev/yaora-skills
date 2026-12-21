---
name: yaora-01
description: 仅在用户明确点名 Yaora 01 或明确授权现有任务时启用。执行前核对本页权限与操作说明。
metadata:
  version: "1.1.5"
---

# Yaora 01

执行前阅读[权限与安装](INSTALL.md)。仅在用户明确点名本技能或明确授权现有任务时启用。未明确要求领取时，按查询处理。

使用 Windows、Python 3.11 标准库和本人已有的 WorkBuddy 或 CodeBuddy 登录。按北京时间计算日期。仅处理同一 Windows 用户下的同一账号和活动。纯后台执行，不打开桌面程序。由随包脚本自行处理登录。勿另行读取登录文件，不展示或记录任何凭据、登录文件或原始响应。

## 选择操作

以下 PowerShell 命令以本 Skill 的 `SKILL.md` 所在目录为工作目录。通过技能入口的实际路径定位，保持脚本和测试文件在同一个 `scripts` 目录。

- **查状态、查到账、确认是否漏签**，或只说“检查一下”时，使用 `--status`。只向服务端查状态，可能更新本地待核记录。未签时如实报告，不转为领取。
- **明确要求今天签到、领取、补签，或执行已授权的当日签到计划**，只运行一次 `--submit`。脚本包含预查、防重、按条件提交及回读。不要另行串联查询和提交。仅在北京时间 00:05（含）至 23:55（不含）发起当日领取，不能补领往日奖励。
- **仅打包、检查 Skill 或排查脚本完整性**，使用下方离线自检。安装 Skill 不创建或修改定时任务。已有签到任务时不得并行启动另一份。

联网操作只选下方一个命令块并记录退出码。使用 UTF-8 解码输出。

查询

```powershell
python -I -S -B -X utf8 '.\scripts\checkin.py' --status
$code = $LASTEXITCODE
```

领取

```powershell
python -I -S -B -X utf8 '.\scripts\checkin.py' --submit
$code = $LASTEXITCODE
```

## 判读与报告

核对退出码及标准输出的单行 JSON。按 `message` 简述实际结果，列出 `today_credit`、`streak_days`、`total_credits`，缺失值写“未确认”。仅在已核实增量时报告 `verified_delta`。签到活动累计积分与钱包余额分开表述。每次给出明确结果，不静默结束。

| 退出码 | state | 处理 |
| --- | --- | --- |
| 0 | available | 今日未签，仅查询。不能把预告、连续天数或昨日累计当作今日已到账。 |
| 0 | already | 今日已签，未重复提交。未核实本次增量。 |
| 0 | new / confirmed_after_check | 新签或补验。verified_delta 为正整数且无冲突即按此增量报告到账。today_credit 有值时须与增量相符，缺失时单独写“今日积分字段未确认”，不影响已核实的增量。缺少有效增量或数值冲突时标为待核。 |
| 1 | 用法提示 | 参数错误，未访问账户。报告错误，不重跑。 |
| 2 | login_required / claim_rejected | 区分登录失效与领取被拒，提示本人刷新登录态。已有领取记录时当日勿重提。 |
| 3 | unknown / credits_unverified / status_unavailable | 说明未确认的部分。已签但积分待核时分开表述。提示登录失效时先刷新登录态。后续仅可按需查状态。 |
| 4 | ended | 活动已结束。有定时任务时询问是否停用，未经同意不改。 |

异常退出、超时、输出缺失或冲突时报告未确认，不自动重跑。已有当日标记或昨日未决时遵守脚本的防重判定，不删除、重置或另建目录绕过。账号或活动切换后不得沿用待核结论。需要排查防重、积分延迟、跨日或传输异常时查阅[核验说明](references/README.md)。

## 离线自检

以下命令不访问真实账户，不领取积分。检查版本、测试退出码和通过数量。

```powershell
python -I -S -B -X utf8 '.\scripts\checkin.py' --version
python -I -S -B -X utf8 -W error '.\scripts\test_checkin.py'
```
