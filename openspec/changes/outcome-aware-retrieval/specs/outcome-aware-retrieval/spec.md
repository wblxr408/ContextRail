## Purpose

在显式反馈模式中，查询相关的记忆依据归因结果参与排序。重复回执只计一次，失效来源不能因高分重新进入结果目标任务读者能从指定历史任务找回带原文定位的记录；无授权或撤权后拒绝，显示来源任务并遵守原有字节预算。

## ADDED Requirements

### Requirement: Scoped co-adaptation
The runtime SHALL retain the active mechanism across subsequent tasks within its authorized scope.

#### Scenario: Alternate the active learning phase
- **WHEN** the owner closes a router phase and records a memory interaction
- **THEN** the router stays fixed while terminal outcomes update the exposed memory graph.

### Requirement: 结果反馈

系统 SHALL 支持结果反馈。在显式反馈模式中，查询相关的记忆依据归因结果参与排序。重复回执只计一次，失效来源不能因高分重新进入结果。

#### Scenario: 可信宿主登记真实送达、使用和有证据的结果后重建记忆库

- **WHEN** 可信宿主登记真实送达、使用和有证据的结果后重建记忆库
- **THEN** 在显式反馈模式中，查询相关的记忆依据归因结果参与排序。重复回执只计一次，失效来源不能因高分重新进入结果。

### Requirement: 跨任务复用

系统 SHALL 支持跨任务复用。目标任务读者能从指定历史任务找回带原文定位的记录；无授权或撤权后拒绝，显示来源任务并遵守原有字节预算。

#### Scenario: 源任务所有者明确将检索授权给同租户、项目和分支的指定任务

- **WHEN** 源任务所有者明确将检索授权给同租户、项目和分支的指定任务
- **THEN** 目标任务读者能从指定历史任务找回带原文定位的记录；无授权或撤权后拒绝，显示来源任务并遵守原有字节预算。
